"""'Scroll down one screen' scrolls the window itself, without observe() or a target the never-click list can refuse."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.engine import navigator
from checkout_navigator.engine.classifier import NextAction


class FakePage:
    def __init__(self) -> None:
        self.scrolled: list[float] = []

    async def evaluate(self, script: str) -> Any:
        return 1000 if script == "window.innerHeight" else None

    async def scroll(self, _x: float, _y: float, _dx: float, dy: float) -> None:
        self.scrolled.append(dy)


@pytest.fixture(autouse=True)
def no_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "settle", instant)


@pytest.mark.parametrize(
    ("instruction", "scrolled"),
    [
        ("Scroll down one screen on the product page.", [800]),
        ("scroll up to the size picker", [-800]),
        ("Click the 'Scroll down' arrow", []),
        ("Click the 'Checkout' button", []),
    ],
)
def test_a_page_scroll_is_done_directly(instruction: str, scrolled: list[float]) -> None:
    page, history = FakePage(), []
    decision = NextAction(instruction=instruction, reason="r")
    done = asyncio.run(navigator._scroll_page(page, 7, decision, {}, history))
    assert done is bool(scrolled) and page.scrolled == scrolled
    assert history == ([f"step 7: {instruction} -> ok (scrolled the page)"] if scrolled else [])
