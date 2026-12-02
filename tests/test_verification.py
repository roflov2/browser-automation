"""A one-time code sent to the shopper: detected, entered by the operator, the site remembered (verification.py)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import verification
from checkout_navigator.engine.cdp_guard import LoginWallBlocked
from checkout_navigator.engine.verification import code_requested, remember, remembered, wait_for_code

CODE_PAGE = """<!doctype html><html><body><h1>Authentication required</h1>
<p>We've sent a One Time Password (OTP) to the email tester@example.com. Please enter it below.</p>
<label for="c">Enter security code</label><input id="c" type="text"><button>Verify email</button>
<a href="#">Resend code</a></body></html>"""
AUTOCOMPLETE_PAGE = """<!doctype html><html><body><p>Check your phone</p>
<input autocomplete="one-time-code" inputmode="numeric"><button>Continue</button></body></html>"""
CARD_PAGE = """<!doctype html><html><body><h2>Payment</h2><p>Enter the security code on the back of your card.</p>
<input autocomplete="cc-number" aria-label="Card number"><input aria-label="Security code"></body></html>"""
# BCF's checkout login: a password form that also offers a one-time passcode; no code was sent.
LOGIN_OFFERING_OTP = """<!doctype html><html><body><h2>Login</h2><input type="email" aria-label="Email">
<input type="password" aria-label="Password"><a href="#">Forgot Password?</a><button>LOGIN</button>
<p>OR</p><button>LOGIN WITH ONE TIME PASSCODE</button><p>Login via mobile number with one time passcode.</p>
<p>Not a member? Continue as guest</p></body></html>"""
GUEST_PAGE = """<!doctype html><html><body><h2>Contact details</h2>
<input type="email" aria-label="Email"><input type="text" aria-label="First name"><button>Continue</button></body></html>"""


@needs_chrome
@pytest.mark.parametrize(("html", "asked"), [(CODE_PAGE, True), (AUTOCOMPLETE_PAGE, True), (CARD_PAGE, False),
                                             (GUEST_PAGE, False), (LOGIN_OFFERING_OTP, False)])  # fmt: skip
def test_a_code_prompt_is_detected(tmp_path: Path, html: str, asked: bool) -> None:
    assert bool(on_page(html, tmp_path, code_requested)) is asked


class FakePage:
    """Asks for a code until `entered_after` polls have passed."""

    def __init__(self, entered_after: int) -> None:
        self.polls = entered_after

    async def evaluate(self, _script: str) -> str:
        self.polls -= 1
        return "" if self.polls < 0 else "We've sent a One Time Password"


def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(verification.asyncio, "sleep", instant)


def test_a_headed_run_waits_for_the_operator_and_remembers_the_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_sleep(monkeypatch)
    context: dict[str, Any] = {"headless": False, "profile_dir": str(tmp_path)}
    asyncio.run(wait_for_code(FakePage(entered_after=3), "OTP sent", context, "https://www.shop.example/"))
    assert remembered(tmp_path, "https://shop.example/cart")


def test_a_headless_run_is_blocked(tmp_path: Path) -> None:
    with pytest.raises(LoginWallBlocked, match="one-time code"):
        asyncio.run(wait_for_code(FakePage(1), "OTP sent", {"headless": True}, "https://shop.example/"))
    assert not remembered(tmp_path, "https://shop.example/")


def test_a_code_never_entered_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_sleep(monkeypatch)
    context = {"headless": False, "hints": {"code_wait_s": 0.01}}
    with pytest.raises(LoginWallBlocked, match="not entered in time"):
        asyncio.run(wait_for_code(FakePage(10**6), "OTP sent", context, "https://shop.example/"))


def test_remembered_sites_are_per_domain(tmp_path: Path) -> None:
    remember(tmp_path, "https://www.shop.example/")
    remember(tmp_path, "https://www.other.example/")
    assert remembered(tmp_path, "https://shop.example/checkout") and not remembered(tmp_path, "https://third.example/")
    assert not remembered(None, "https://shop.example/")
