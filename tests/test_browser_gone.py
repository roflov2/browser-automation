"""A browser that closed is an ERROR ('browser closed'), never a Microsoft sign-in left undone."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import EntryClassification
from checkout_navigator.engine.cdp_guard import BrowserGone, Observation, wait_out_microsoft_login
from checkout_navigator.engine.classifier import NextAction


class ClosedPage:
    async def url(self) -> str:
        raise RuntimeError("RPC client is closed")


class LoginPage:
    async def url(self) -> str:
        return "https://login.microsoftonline.com/common/oauth2/authorize?client_id=x"

    async def wait_for_function(self, *_args: Any, **_kwargs: Any) -> None:
        raise TimeoutError("waiting failed: timeout 50ms exceeded")


def test_a_closed_browser_is_not_a_sign_in(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO), pytest.raises(BrowserGone, match="RPC client is closed"):
        asyncio.run(wait_out_microsoft_login(ClosedPage(), 50))
    assert "sign-in page" not in caplog.text


def test_a_real_sign_in_page_still_times_out(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        assert asyncio.run(wait_out_microsoft_login(LoginPage(), 50)) is False
    assert "On a Microsoft (Azure) sign-in page" in caplog.text


def test_an_unreadable_url_for_another_reason_is_not_a_sign_in() -> None:
    class Flaky:
        async def url(self) -> str:
            raise RuntimeError("Execution context was destroyed")

    assert asyncio.run(wait_out_microsoft_login(Flaky(), 50)) is True


def test_a_browser_closed_after_a_click_ends_the_run_as_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The run's step 26: a click, the connection closes, and the navigation check reads no URL."""

    async def clicked(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(navigator, "do_step", clicked)
    history: list[str] = []
    before = Observation(url="https://www.shop.example/cart")
    decision = NextAction(instruction="Click the product link for 'SanDisk Extreme PLUS microSDXC 128GB'")
    context = NavigatorConfig().context()
    with caplog.at_level(logging.INFO):
        result = asyncio.run(
            navigator._act(None, ClosedPage(), 26, decision, before, context, EntryClassification(None), history)
        )
    assert result is not None
    assert result["status"] == "ERROR" and result["reason"] == "browser closed"
    assert result["last_url"] == "https://www.shop.example/cart"
    assert "SIGN-IN REQUIRED" not in caplog.text and "sign-in page" not in caplog.text
    assert "last known URL: https://www.shop.example/cart" in caplog.text
