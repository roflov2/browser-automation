"""Fix 1: the decision call goes straight to the Azure deployment, without Stagehand's accessibility snapshot."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from stagehand._generated.models import Action

from checkout_navigator.config import SYSTEM_PROMPT
from checkout_navigator.engine.azure_llm import AzureLLM
from checkout_navigator.engine.cdp_guard import Observation
from checkout_navigator.engine.classifier import NextAction, NextActionModel, _fallback, determine_next_step


def _response(text: str) -> Any:
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=20, total_tokens=120)
    message = SimpleNamespace(content=text, refusal=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=usage)


class FakeCompletions:
    """A fake `client.chat.completions` that replays canned replies and records every request."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.with_raw_response = self

    async def create(self, **request: Any) -> Any:
        self.requests.append(request)
        reply = _response(self.replies.pop(0))
        return SimpleNamespace(parse=lambda: reply)


def fake_llm(replies: list[str]) -> tuple[AzureLLM, FakeCompletions]:
    completions = FakeCompletions(replies)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return AzureLLM(client, "gpt-4o"), completions


class NoStagehand:
    async def extract(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("extract must not run when an AzureLLM is available")


def observation() -> Observation:
    button = SimpleNamespace(description="'Continue' button", method="click", selector="xpath=/html/body/button")
    return Observation(actions=[button], dom={"controls": []}, url="https://shop.example/cart")


def test_decision_uses_the_azure_llm_directly() -> None:
    reply = {"target_index": 0, "instruction": "Click the 'Continue' button", "blocked_reason": None, "reason": "cart"}
    llm, completions = fake_llm([json.dumps(reply)])
    observed = observation()
    decision = asyncio.run(determine_next_step(NoStagehand(), observed, [], {"llm": llm}))
    assert decision == NextAction(instruction="Click the 'Continue' button", target=observed.actions[0], reason="cart")
    [request] = completions.requests
    assert request["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert "Observed elements" in request["messages"][1]["content"]
    assert request["response_format"]["json_schema"]["name"] == "next_action"
    assert request["response_format"]["json_schema"]["strict"] is False
    assert llm.calls == 1 and llm.total_tokens == 120


def test_schema_mismatch_is_asked_again_once() -> None:
    wrong = json.dumps({"target_index": "first", "instruction": "Click 'Continue'"})  # no reason, index not an int
    right = json.dumps({"target_index": None, "instruction": "Click the 'Continue' button", "reason": "cart"})
    llm, completions = fake_llm([wrong, right])
    decision = asyncio.run(determine_next_step(NoStagehand(), observation(), [], {"llm": llm}))
    assert decision.instruction == "Click the 'Continue' button"
    assert len(completions.requests) == 2
    retry = completions.requests[1]["messages"]
    assert retry[-2] == {"role": "assistant", "content": wrong}
    assert "did not match the schema" in retry[-1]["content"]


def test_structured_returns_the_model() -> None:
    llm, _ = fake_llm([json.dumps({"instruction": "Click 'Next'", "reason": "form done"})])
    answer = asyncio.run(llm.structured("system", "user", NextActionModel, "next_action"))
    assert answer == NextActionModel(instruction="Click 'Next'", reason="form done")


def test_a_second_bad_answer_falls_back() -> None:
    llm, completions = fake_llm(["{}", "{}"])  # 'reason' is required
    observed = observation()
    decision = asyncio.run(determine_next_step(NoStagehand(), observed, [], {"llm": llm}))
    assert len(completions.requests) == 2
    assert decision.target is observed.actions[0]  # _fallback: the first observed element
    assert decision.reason.startswith("decision failed")


def test_without_an_llm_stagehand_extract_is_used() -> None:
    calls: list[tuple[str, Any]] = []

    class Stagehand:
        async def extract(self, prompt: str, schema: Any, **_kwargs: Any) -> Any:
            calls.append((prompt, schema))
            return SimpleNamespace(data=NextActionModel(instruction="Click the 'Continue' button", reason="cart"))

    decision = asyncio.run(determine_next_step(Stagehand(), observation(), [], {}))
    assert decision.instruction == "Click the 'Continue' button"
    assert len(calls) == 1 and calls[0][1] is NextActionModel


def _actions(*descriptions: str) -> list[Action]:
    return [Action(selector=f"xpath=//b[{i}]", description=d, method="click", arguments=[]) for i, d in
            enumerate(descriptions, 1)]  # fmt: skip


def test_the_fallback_skips_covered_and_unavailable_elements() -> None:
    actions = _actions("Cookie banner close button", "Size XL", "Navigate to checkout button available")
    observed = Observation(actions=actions, blocked={0: "covered by 'Item added to your cart!'"},
                           unavailable={1: "sold out"})  # fmt: skip
    decision = _fallback(observed, "decision failed")
    assert decision.target is actions[2] and not decision.stuck


def test_the_fallback_is_stuck_when_every_element_is_flagged() -> None:
    observed = Observation(actions=_actions("Cookie banner close button"), blocked={0: "covered by 'x'"})
    decision = _fallback(observed, "decision failed: TimeoutError")
    assert decision.stuck and decision.target is None and decision.instruction is None


def test_a_failed_decision_logs_the_error_type(caplog: pytest.LogCaptureFixture) -> None:
    class Slow:
        async def structured(self, *_args: Any) -> Any:
            raise TimeoutError

    with caplog.at_level(logging.WARNING):
        asyncio.run(determine_next_step(NoStagehand(), observation(), [], {"llm": Slow()}))
    assert "Decision call failed (TimeoutError: )" in caplog.text


def test_a_decision_without_an_instruction_is_asked_again() -> None:
    # Some models on Together drop `instruction` and only describes the action in `reason`; clicking the target
    # instead would loop on a search box that needs typing.
    first = {"target_index": 0, "reason": "The search box needs text; type a product name into it"}
    second = {"target_index": 0, "instruction": "Type 'socks' into the 'Search' field", "reason": "search"}
    llm, completions = fake_llm([json.dumps(first), json.dumps(second)])
    decision = asyncio.run(determine_next_step(NoStagehand(), observation(), [], {"llm": llm}))
    assert decision.instruction == "Type 'socks' into the 'Search' field"
    assert len(completions.requests) == 2
    assert "left `instruction` out" in completions.requests[1]["messages"][-1]["content"]


def test_an_async_raw_response_is_awaited() -> None:
    # Together's AsyncAPIResponse.parse() is a coroutine; openai's is not.
    reply = _response(json.dumps({"instruction": "Click 'Next'", "reason": "form done"}))

    class AsyncRaw:
        async def parse(self) -> Any:
            return reply

    class Completions:
        def __init__(self) -> None:
            self.with_raw_response = self

        async def create(self, **_request: Any) -> Any:
            return AsyncRaw()

    llm = AzureLLM(SimpleNamespace(chat=SimpleNamespace(completions=Completions())), "open-model")
    answer = asyncio.run(llm.structured("system", "user", NextActionModel, "next_action"))
    assert answer.instruction == "Click 'Next'" and llm.total_tokens == 120


def test_the_schema_requires_an_instruction() -> None:
    # Optional, some models leave it out; required (and nullable, for a block), it answers it.
    schema = NextActionModel.model_json_schema()
    assert "instruction" in schema["required"]
    assert NextActionModel.model_validate({"instruction": None, "reason": "blocked"}).instruction is None


@pytest.mark.parametrize("bad", ["<html>bad gateway</html>", SimpleNamespace(choices=None, usage=None)])
def test_a_reply_that_is_not_a_completion_is_retried(bad: Any) -> None:
    """A 200 whose body the SDK cannot read as JSON comes back as a str, or as a completion with no choices; the call
    is tried again, not failed."""
    reply = _response(json.dumps({"instruction": "Click 'Next'", "reason": "form done"}))
    bodies: list[Any] = [bad, reply]

    class Completions:
        def __init__(self) -> None:
            self.with_raw_response = self

        async def create(self, **_request: Any) -> Any:
            body = bodies.pop(0)
            return SimpleNamespace(parse=lambda: body)

    async def no_sleep(_seconds: float) -> None:
        return None

    llm = AzureLLM(SimpleNamespace(chat=SimpleNamespace(completions=Completions())), "open-model", sleep=no_sleep)
    answer = asyncio.run(llm.structured("system", "user", NextActionModel, "next_action"))
    assert answer.instruction == "Click 'Next'" and not bodies
