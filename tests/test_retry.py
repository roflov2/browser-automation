"""Fix 6: a throttle (429) waits what the endpoint asks (Retry-After), retries within a time budget, and makes every
call wait, not only the one that failed."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.engine import azure_llm
from checkout_navigator.engine.azure_llm import RATE_LIMIT_BUDGET_SECONDS, AzureLLM, RateLimiter, retry_after


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [
        ({"retry-after-ms": "164", "retry-after": "30"}, 30.0),
        ({"retry-after-ms": "45000", "retry-after": "30"}, 45.0),
        ({"retry-after": "30"}, 30.0),
        ({"retry-after-ms": "1677"}, 1.677),
        ({}, None),
        (None, None),
        ({"retry-after": "soon"}, None),
    ],
)
def test_retry_after(headers: dict[str, str] | None, seconds: float | None) -> None:
    assert retry_after(headers) == seconds


def test_retry_after_as_an_http_date() -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=20), usegmt=True)
    assert 18 <= (retry_after({"retry-after": when}) or 0) <= 20


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class Throttled(Exception):
    def __init__(self, retry: str = "30") -> None:
        super().__init__("429")
        self.status_code = 429
        self.response = SimpleNamespace(headers={"retry-after": retry, "retry-after-ms": "164"})
        self.body = {"error": {"code": "rate_limit_exceeded", "message": "exceeded token rate limit"}}


def _reply() -> Any:
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    message = SimpleNamespace(content="ok", refusal=None)
    response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=usage)
    return SimpleNamespace(parse=lambda: response)


class Completions:
    """Fails the first `throttles` requests with a 429, then answers; records the clock at each request."""

    def __init__(self, clock: Clock, throttles: int) -> None:
        self.clock, self.throttles = clock, throttles
        self.at: list[float] = []
        self.with_raw_response = self

    async def create(self, **_request: Any) -> Any:
        self.at.append(self.clock.now)
        if len(self.at) <= self.throttles:
            raise Throttled()
        return _reply()


def llm(throttles: int, limiter: bool = False) -> tuple[AzureLLM, Completions, Clock]:
    clock = Clock()
    completions = Completions(clock, throttles)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    pacer = RateLimiter(150_000, 900, sleep=clock.sleep, clock=clock) if limiter else None
    return AzureLLM(client, "gpt-4o", sleep=clock.sleep, limiter=pacer, clock=clock), completions, clock


def call(model: AzureLLM) -> Any:
    return model._complete([{"role": "user", "content": "hi"}], {})


def test_a_throttle_waits_what_the_endpoint_asks() -> None:
    model, completions, clock = llm(throttles=2)
    asyncio.run(call(model))
    assert len(completions.at) == 3
    assert len(clock.slept) == 2 and all(30 <= s <= 31 for s in clock.slept)


def test_throttles_are_retried_until_the_time_budget(caplog: pytest.LogCaptureFixture) -> None:
    model, completions, _clock = llm(throttles=100)
    with caplog.at_level(logging.WARNING), pytest.raises(Throttled):
        asyncio.run(call(model))
    assert completions.at[-1] >= RATE_LIMIT_BUDGET_SECONDS
    assert len(completions.at) == 4  # 0, ~30, ~60, ~90 s
    assert caplog.records[-1].getMessage().endswith("giving up")


def test_other_errors_keep_max_attempts() -> None:
    clock = Clock()

    class Failing:
        with_raw_response = None
        tries = 0

        async def create(self, **_request: Any) -> Any:
            self.tries += 1
            raise type("APIConnectionError", (Exception,), {})("dropped")

    failing = Failing()
    failing.with_raw_response = failing  # type: ignore[assignment]
    model = AzureLLM(SimpleNamespace(chat=SimpleNamespace(completions=failing)), "gpt-4o", sleep=clock.sleep)
    with pytest.raises(Exception, match="dropped"):
        asyncio.run(call(model))
    assert failing.tries == azure_llm.MAX_ATTEMPTS


def test_the_cooldown_is_shared(caplog: pytest.LogCaptureFixture) -> None:
    model, completions, _clock = llm(throttles=1, limiter=True)

    async def both() -> None:
        await asyncio.gather(call(model), call(model))

    with caplog.at_level(logging.WARNING):
        asyncio.run(both())
    assert completions.at[0] == 0.0
    assert len(completions.at) == 3
    assert all(at >= 30 for at in completions.at[1:])  # the other call waited too, not just the throttled one
    warnings = [r.getMessage() for r in caplog.records if "throttling at" in r.getMessage()]
    assert len(warnings) == 1  # once, however many throttles
    assert re.fullmatch(
        r"  The endpoint is throttling at [\d,]+ tokens in the last minute, below the configured "
        r"AZURE_OPENAI_TPM_LIMIT=150000; the quota may be shared or lower than configured\. Set "
        r"AZURE_OPENAI_TPM_LIMIT just under [\d,]+ so calls are paced before the endpoint refuses them",
        warnings[0],
    )


def test_cool_down_delays_acquire() -> None:
    clock = Clock()
    limiter = RateLimiter(0, 0, sleep=clock.sleep, clock=clock)
    limiter.cool_down(30)
    asyncio.run(limiter.acquire(100, 1))
    assert clock.now == 30
