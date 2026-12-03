"""A bot-check interstitial is waited out, solved by the operator (headed), or ends the run BLOCKED (cdp_guard.py)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import cdp_guard
from checkout_navigator.engine.cdp_guard import LoginWallBlocked, bot_check, wait_out_bot_check

CHECKING = """<!doctype html><html><body><h1>Just a moment...</h1>
<p>We're checking your browser. This page will load automatically.</p>
<p>Still here after a few seconds? <a href="#">Contact us</a>.</p></body></html>"""
SLIDER = """<!doctype html><html><body><h2>Verification Required</h2><p>Slide right to secure your access</p>
<div role="slider" aria-label="slider"></div></body></html>"""
CHALLENGE = (
    "<!doctype html><html><body><h1>Checkout</h1>"
    + "<p>Enter your email address. Next.</p>" * 80
    + '<div style="position: absolute; top: 0; left: 100px"><iframe title="recaptcha challenge expires in two minutes"'
    + ' width="400" height="580"></iframe></div></body></html>'
)
HIDDEN_CHALLENGE = CHALLENGE.replace('<div style="', '<div style="visibility: hidden; ')
STORE = (
    "<!doctype html><html><body><h1>Socks</h1>"
    + "<p>3 pack ankle socks $2.75. Add to cart.</p>" * 60
    + ("<footer>Shop safely: every payment passes a security check.</footer></body></html>")
)


@needs_chrome
@pytest.mark.parametrize(
    ("html", "seen"), [(CHECKING, True), (SLIDER, True), (CHALLENGE, True), (HIDDEN_CHALLENGE, False), (STORE, False)]
)
def test_a_bot_check_page_is_recognised(tmp_path: Path, html: str, seen: bool) -> None:
    assert bool(on_page(html, tmp_path, bot_check)) is seen


class FakePage:
    """Shows a bot check for `polls` checks, then the real page."""

    def __init__(self, polls: int) -> None:
        self.polls = polls

    async def evaluate(self, script: str) -> Any:
        if "checking (?:your|the) browser" not in script:
            return None
        self.polls -= 1
        return "Just a moment... checking your browser" if self.polls >= 0 else ""

    async def wait_for_load_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def wait_for_function(self, *_args: Any, **_kwargs: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(cdp_guard.asyncio, "sleep", instant)


def test_a_check_that_clears_on_its_own_is_waited_out() -> None:
    asyncio.run(wait_out_bot_check(FakePage(polls=3), headless=True, seconds=60))


def test_a_check_that_stays_blocks_a_headless_run() -> None:
    with pytest.raises(LoginWallBlocked, match="did not clear"):
        asyncio.run(wait_out_bot_check(FakePage(polls=10**6), headless=True, seconds=0.01))


def test_a_headed_run_gives_the_operator_time_then_blocks() -> None:
    asyncio.run(wait_out_bot_check(FakePage(polls=3), headless=False, seconds=0, operator_seconds=60))
    with pytest.raises(LoginWallBlocked, match="not solved in time"):
        asyncio.run(wait_out_bot_check(FakePage(polls=10**6), headless=False, seconds=0, operator_seconds=0.01))
