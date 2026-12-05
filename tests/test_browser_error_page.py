"""The browser's own error page (chrome-error://, 'HTTP ERROR 404' with only a Reload button): the run goes back once
to the last page that loaded, and the second time ends as an infra ERROR, without asking the model.

A cart panel's 'Checkout' link led to such a page; the model pressed Reload for 19 steps, three of them 90 s
timeouts, and the run only ended because its reason happened to mention signing in."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import EntryClassification

CART = "https://shop.example/cart"
ERROR_PAGE = "chrome-error://chromewebdata/"


class Page:
    def __init__(self, url: str) -> None:
        self.current = url
        self.visited: list[str] = []

    async def url(self) -> str:
        return self.current

    async def goto(self, url: str) -> None:
        self.visited.append(url)
        self.current = url

    async def evaluate(self, _expression: str) -> object:
        return "This shop.example page can't be found | HTTP ERROR 404"


@pytest.fixture(autouse=True)
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "_arrive", nothing)
    monkeypatch.setattr(navigator, "snapshot", nothing)


def check(page: Page, context: dict[str, Any], history: list[str]) -> Any:
    return asyncio.run(navigator._browser_error_page(page, 4, context, EntryClassification(None), history))


def test_back_once_then_an_infra_error() -> None:
    context: dict[str, Any] = {}
    history: list[str] = []
    page = Page(CART)
    assert check(page, context, history) is None  # a page that loaded is remembered
    page.current = ERROR_PAGE
    assert check(page, context, history) == (True, None)
    assert page.visited == [CART] and "error page" in history[-1] and "HTTP ERROR 404" in history[-1]
    page.current = ERROR_PAGE  # the same link failed again
    acted, result = check(page, context, history)
    assert not acted and result["status"] == "ERROR" and result["failure_stage"] == "infra"
    assert "HTTP ERROR 404" in result["error"]


def test_an_error_page_with_nowhere_to_go_back_ends_the_run() -> None:
    acted, result = check(Page(ERROR_PAGE), {}, [])
    assert not acted and result["status"] == "ERROR"
