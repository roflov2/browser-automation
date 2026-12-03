"""'Confirm order' is the final purchase: the brake refuses it, and the payment wall counts it as a payment action.

A one-page checkout's payment step had a 'CONFIRM ORDER' button in its fixed header; the model said the click would
complete the purchase, then clicked it. Nothing was charged only because no card details had been typed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from checkout_navigator.engine.cdp_guard import Observation, final_purchase_match
from checkout_navigator.engine.classifier import PAYMENT_ACTION, NextActionModel, _blocked_outcome, checkout_signals


@pytest.mark.parametrize(
    "instruction",
    ["Click the 'CONFIRM ORDER' button.", "Click 'Confirm order'", "Click the 'Confirm your order' button",
     "Click the 'Confirm my order' button"],
)  # fmt: skip
def test_the_brake_refuses_confirm_order(instruction: str) -> None:
    assert final_purchase_match(instruction) is not None


@pytest.mark.parametrize("label", ["Confirm order details below", "Confirm delivery address", "Order confirmation"])
def test_other_confirmations_are_not_a_purchase(label: str) -> None:
    assert final_purchase_match(f"Click the '{label}' heading") is None


def test_confirm_order_button_is_a_payment_action() -> None:
    assert PAYMENT_ACTION.search("CONFIRM ORDER")
    controls = [{"tag": "button", "text": "CONFIRM ORDER"}]
    signals = checkout_signals(["https://js.stripe.com/v3/elements-inner-payment.html Secure payment input frame"],
                               Observation(dom={"controls": controls}))  # fmt: skip
    assert signals.action_signals == ("confirm order",)
    assert signals.at_checkout


def _decision(reason: str) -> NextActionModel:
    return NextActionModel(instruction=None, blocked_reason=reason, reason="the next click would pay")


HEADER_BUTTON = SimpleNamespace(description="'CONFIRM ORDER' button (in the header / navigation)", method="click")


def test_a_block_saying_the_next_click_purchases_ends_at_the_payment_wall() -> None:
    reason = ("The flow requires clicking on the 'CONFIRM ORDER' button to proceed, which constitutes a purchase "
              "action, and is not allowed under the testing conditions.")  # fmt: skip
    outcome = _blocked_outcome(_decision(reason), Observation(actions=[HEADER_BUTTON]), {})
    assert outcome is not None and outcome.purchase_next and outcome.instruction is None


def test_without_a_purchase_button_on_the_page_it_is_only_stuck() -> None:
    reason = "The next step would complete the purchase, which is not allowed."
    link = SimpleNamespace(description="'Continue' button", method="click")
    outcome = _blocked_outcome(_decision(reason), Observation(actions=[link]), {})
    assert outcome is not None and outcome.stuck and not outcome.purchase_next
