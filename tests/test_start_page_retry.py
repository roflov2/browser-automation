"""A start page whose first load times out is tried once more after a pause, and the retry is recorded (Phase 5,
smaller items). A run ended ERROR at once on 'TimeoutError: RPC response timed out after 25s: page.goto', with
0 tokens spent, while the next site's run started normally."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.engine import navigator


class SlowOnce:
    def __init__(self, failures: int) -> None:
        self.failures, self.calls = failures, 0

    async def goto(self, url: str) -> None:
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError(f"RPC response timed out after 25s: page.goto {url}")


def open_start(page: SlowOnce, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], list[float]]:
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(navigator.asyncio, "sleep", pause)
    context: dict[str, Any] = {}
    asyncio.run(navigator._open_start_page(None, page, "https://shop.example/", context))
    return context, pauses


def test_a_first_load_that_times_out_is_tried_once_more(monkeypatch: pytest.MonkeyPatch) -> None:
    page = SlowOnce(failures=1)
    context, pauses = open_start(page, monkeypatch)
    assert page.calls == 2 and pauses == [navigator.GOTO_RETRY_S] and context["start_page_retried"]


def test_a_second_timeout_still_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(TimeoutError):
        open_start(SlowOnce(failures=2), monkeypatch)


def test_a_normal_load_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    page = SlowOnce(failures=0)
    context, pauses = open_start(page, monkeypatch)
    assert page.calls == 1 and pauses == [] and "start_page_retried" not in context
