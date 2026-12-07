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


# A product card's link text, read live from the page (negations are not stripped there): a promo line said what not
# to pay, and the brake ended the run as DONE on a product listing.
@pytest.mark.parametrize(
    "text",
    ["CARSON 2.05kW Portable Air Conditioner, with Fan & Dehumidifier Mode $ 291 .65 Don't Pay $499 Sponsored",
     "Wireless Speaker $129 Don\u2019t pay $199", "Desk Lamp $45 or pay $11.25 per fortnight",
     "Ergonomic Chair $299 or 4 interest-free payments, pay $74.75 today", "Kettle $60 pay $15 x 4",
     "Toaster $80 pay $20 fortnightly"],
)  # fmt: skip
def test_a_price_line_in_a_product_card_is_not_a_payment(text: str) -> None:
    assert final_purchase_match(text, strip_negations=False) is None


@pytest.mark.parametrize("text", ["Pay $42.49", "PAY $4", "Pay $1,299.00 now", "Confirm and pay"])
def test_a_pay_amount_button_still_brakes(text: str) -> None:
    assert final_purchase_match(text, strip_negations=False) is not None


# A category page's product cards are buttons whose text carries prices: 'Don't Pay $499', 'SRP'. Five different
# amounts counted as five payment actions and ended the run as DONE on a listing.
def test_product_card_price_buttons_are_not_payment_actions() -> None:
    cards = ["Air Conditioner $ 269 SRP $499.99 Don't Pay $499", "Heater $ 389 Pay $416.99", "Fan $ 49 Pay $469",
             "Dehumidifier $ 199 Pay $649", "Purifier $ 299 Pay $699"]  # fmt: skip
    controls = [{"tag": "button", "text": text} for text in cards]
    signals = checkout_signals([], Observation(dom={"controls": controls}))
    assert signals.action_signals == () and not signals.at_checkout, signals.summary()


def test_one_pay_amount_button_is_still_a_payment_action() -> None:
    signals = checkout_signals([], Observation(dom={"controls": [{"tag": "button", "text": "Pay $42.49"}]}))
    assert signals.action_signals == ("pay $42.49",)
