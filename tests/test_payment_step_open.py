"""An open 'Select your payment:' section is the payment step, a click on a checkout gets a second look before it
counts as doing nothing, and a 'no guest path' block after a guest checkout is not accepted.

A checkout's 'SAVE AND CONTINUE' opened '5. PAYMENT METHODS' ('Select your payment:', Google Pay, Klarna and card
rows, 'ADD NEW CARD', a disabled 'PLACE ORDER'). The heading did not match, the scan 0.4 s after the click saw only
the step tabs, and the run went back to re-enter its address; another run ended BLOCKED claiming a sign-in was
required with no guest checkout, after 'Continue as guest' had worked.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from test_decision_call import NoStagehand, fake_llm

from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import Observation
from checkout_navigator.engine.classifier import (
    PAYMENT_HEADING,
    NextAction,
    checkout_signals,
    determine_next_step,
    payment_options,
)

PAYMENT_SECTION = "Google Pay Klarna Pay in 4 interest-free payments Credit or debit card ADD NEW CARD"


@pytest.mark.parametrize(
    "heading", ["Select your payment:", "Select your payment", "Choose a payment method:", "5. PAYMENT METHODS",
                "Payment", "Select payment:"],
)  # fmt: skip
def test_payment_headings(heading: str) -> None:
    assert PAYMENT_HEADING.search(heading)


@pytest.mark.parametrize("heading", ["Select your payment plan for this TV", "Payment options available at checkout"])
def test_not_payment_headings(heading: str) -> None:
    assert not PAYMENT_HEADING.search(heading)


def _payment_step() -> dict[str, Any]:
    tabs = [{"tag": "div", "role": "tab", "text": t} for t in ("1. SIGN IN", "2. DELIVERY OPTIONS", "5. PAYMENT METHODS")]
    rows = [{"tag": "button", "text": "Google Pay"}, {"tag": "button", "text": "Klarna"},
            {"tag": "button", "text": "ADD NEW CARD"}, {"tag": "button", "text": "PLACE ORDER", "disabled": True}]  # fmt: skip
    return {"headings": ["Checkout", "Select your payment:"], "controls": [*tabs, *rows]}


def test_the_open_payment_list_offers_three_kinds() -> None:
    assert payment_options(_payment_step()) >= {"wallet", "klarna", "card"}


def test_the_open_payment_list_is_the_wall() -> None:
    signals = checkout_signals([], Observation(dom=_payment_step()))
    assert signals.at_checkout, signals.summary()


def test_a_styled_payment_heading_with_its_block_is_the_wall_too() -> None:
    """The heading is a styled <div> (not in `headings`): the scan's payment_section carries the rows' text."""
    dom = {"headings": ["Checkout"], "payment_section": PAYMENT_SECTION, "controls": []}
    assert checkout_signals([], Observation(dom=dom)).at_checkout


GUEST_DONE = "step 4: Click the 'Continue as guest' button -> ok (new page)"


def _decide(blocked_reason: str, history: list[str], *controls: dict[str, Any]) -> NextAction:
    reply = {"target_index": None, "instruction": None, "blocked_reason": blocked_reason, "reason": "no way on"}
    llm, _ = fake_llm([json.dumps(reply)])
    observed = Observation(dom={"controls": list(controls)}, url="https://shop.example/checkout")
    return asyncio.run(determine_next_step(NoStagehand(), observed, history, {"llm": llm}))


NO_GUEST = "The page is not permitting progression due to a sign-in requirement with no guest checkout available."


def test_no_guest_path_after_a_guest_checkout_is_stuck_not_blocked() -> None:
    decision = _decide(NO_GUEST, ["step 2: Click 'Checkout' -> ok (new page)", GUEST_DONE])
    assert decision.stuck and decision.blocked_reason is None
    assert "already continued as a guest" in decision.reason


def test_without_a_guest_click_or_with_a_password_field_the_block_stands() -> None:
    assert _decide(NO_GUEST, ["step 2: Click 'Checkout' -> ok (new page)"]).blocked_reason
    refused = "step 4: Click the 'Continue as guest' button refused: it was pressed 2 times"
    assert _decide(NO_GUEST, [refused]).blocked_reason
    password = {"tag": "input", "type": "password", "label": "Password"}
    assert _decide("Sign in is required to continue", [GUEST_DONE], password).blocked_reason


def test_a_captcha_after_a_guest_checkout_is_still_a_block() -> None:
    assert _decide("CAPTCHA: verify you are human to sign in", [GUEST_DONE]).blocked_reason


class _Page:
    """A checkout whose next section renders a moment after the click: the first scan shows only the tabs."""

    def __init__(self, scans: list[dict[str, Any]], url: str = "https://shop.example/checkout") -> None:
        self.scans, self.address = scans, url

    async def url(self) -> str:
        return self.address

    async def evaluate(self, _expression: str) -> Any:
        return self.scans.pop(0) if len(self.scans) > 1 else self.scans[0]


def test_a_checkout_click_gets_a_second_look_before_it_counts_as_no_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(navigator, "LATE_RENDER_S", 0.0)
    tabs = {"controls": [{"tag": "div", "role": "tab", "text": "5. PAYMENT METHODS"}], "headings": ["Checkout"]}
    before = Observation(dom=tabs, url="https://shop.example/checkout")
    decision = NextAction(instruction="Click the 'SAVE AND CONTINUE' button")
    page = _Page([tabs, _payment_step()])
    assert asyncio.run(navigator._step_note(page, True, before, decision, {})) == "ok"
    unchanged = _Page([tabs])
    assert asyncio.run(navigator._step_note(unchanged, True, before, decision, {})) == navigator.NO_VISIBLE_EFFECT


def test_off_a_checkout_there_is_no_second_look(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(navigator, "LATE_RENDER_S", 0.0)
    dom = {"controls": [{"tag": "button", "text": "Load more"}], "headings": ["Shoes"]}
    before = Observation(dom=dom, url="https://shop.example/shoes")
    page = _Page([dom, {**dom, "headings": ["Shoes", "More"]}], url=before.url)
    assert asyncio.run(navigator._step_note(page, True, before, NextAction(instruction="Click 'Load more'"), {})) \
        == navigator.NO_VISIBLE_EFFECT
