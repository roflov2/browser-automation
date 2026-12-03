"""The payment wall is not a product page with instalment offers (classifier.checkout_signals)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import PAYMENT_ACTION, checkout_signals


@pytest.mark.parametrize("text", ["Pay $42.49", "PAY $9.95 NOW", "Pay now", "Place order", "Confirm & pay"])
def test_payment_buttons_match(text: str) -> None:
    assert PAYMENT_ACTION.search(text)


@pytest.mark.parametrize(
    "text",
    ["or pay $5.31 per fortnight", "Pay $10.62 x 4 interest-free", "pay $7 a week", "pay $5.31 in 4 instalments",
     "Pay $21/month", "pay $4.25 fortnightly"],
)  # fmt: skip
def test_instalment_offers_do_not(text: str) -> None:
    assert not PAYMENT_ACTION.search(text)


def test_a_product_page_with_instalment_links_is_not_checkout() -> None:
    controls = [{"tag": "a", "text": "Pay $5 with Afterpay"}, {"tag": "a", "text": "Pay $7 with Zip"}]
    link = SimpleNamespace(description="'Pay $9 today' link", method="click")
    observed = Observation(actions=[link], dom={"controls": controls})
    assert not checkout_signals([], observed).at_checkout


def test_the_payment_wall_still_is() -> None:
    controls = [{"tag": "input", "type": "text", "label": "Card number"}, {"tag": "button", "text": "Pay $42.49"}]
    assert checkout_signals([], Observation(dom={"controls": controls})).at_checkout


CHOOSER = {
    "headings": ["Secure checkout", "Payment method", "Credit and debit cards"],
    "controls": [
        {"tag": "a", "text": "Add a credit or debit card"},
        {"tag": "a", "text": "Add your Afterpay account"},
        {"tag": "a", "text": "Add PayTo"},
        {"tag": "input", "type": "submit", "label": "Use this payment method", "disabled": True},
    ],
}


def test_a_payment_method_chooser_is_the_payment_wall() -> None:
    signals = checkout_signals([], Observation(dom=CHOOSER))
    assert signals.at_checkout and "payment_options" in signals.input_signals


def test_a_product_page_mentioning_zip_and_afterpay_is_not() -> None:
    dom = {"headings": ["Ailun Screen Protector", "Product details"],
           "controls": [{"tag": "a", "text": "Pay with Zip"}, {"tag": "a", "text": "Afterpay available"},
                        {"tag": "a", "text": "Add a credit or debit card"}]}  # fmt: skip
    assert not checkout_signals([], Observation(dom=dom)).at_checkout


def test_the_chooser_beside_an_unfinished_form_is_one_signal_only() -> None:
    """A one-page checkout shows its payment choices beside the address form still to fill."""
    postcode = {"tag": "input", "type": "text", "label": "Postcode", "required": True, "value": ""}
    dom = {**CHOOSER, "controls": [*CHOOSER["controls"][:3], postcode]}
    assert not checkout_signals([], Observation(dom=dom)).at_checkout
    assert checkout_signals([], Observation(dom={**CHOOSER, "controls": CHOOSER["controls"][:3]})).at_checkout


ACCORDION = """<!doctype html><html><body><main><div class="steps">
<div class="step"><div class="head">2. DELIVERY OPTIONS</div><div>Alex Testbooking 1 Jeffcott Pl Latham ACT 2615</div></div>
<div class="step"><div class="head">5. PAYMENT METHODS</div><div class="body" style="display: {shown}">
<p>Select your payment:</p><div class="tile">Google Pay</div><div class="tile">Credit / Debit Card</div>
<div class="tile">PayPal</div><div class="tile">Afterpay</div></div></div></div>
<aside><p>We accept Afterpay, PayPal and Google Pay</p><button disabled>PLACE ORDER</button></aside></main></body></html>"""


@needs_chrome
@pytest.mark.parametrize(("shown", "at_checkout"), [("block", True), ("none", False)])
def test_an_open_payment_step_with_a_styled_heading_is_the_payment_wall(
    tmp_path: Path, shown: str, at_checkout: bool
) -> None:
    """A checkout accordion's '5. PAYMENT METHODS' (a <div>, not a heading) opened with tiles the scan does not list;
    the run went back to the delivery step. Collapsed, the same step is not the wall."""
    dom = on_page(ACCORDION.replace("{shown}", shown), tmp_path, scan_dom)
    assert bool(dom.get("payment_section")) is at_checkout
    assert checkout_signals([], Observation(dom=dom)).at_checkout is at_checkout


def test_three_kinds_of_payment_under_a_payment_heading_are_the_wall() -> None:
    """A checkout's payment step listed Apple Pay, cards, PayPal, Afterpay and Zip as buttons with no 'Pay' button."""
    controls = [{"tag": "button", "text": t} for t in ("Apple Pay", "Credit Cards", "PayPal", "Afterpay", "Zip Pay")]
    dom = {"headings": ["Payment"], "controls": controls}
    assert checkout_signals([], Observation(dom=dom)).at_checkout


@pytest.mark.parametrize(
    "dom",
    [
        # A cart's express checkout buttons: no payment heading.
        {"headings": ["Your cart"], "controls": [{"tag": "button", "text": t} for t in ("PayPal", "Apple Pay", "Afterpay")]},
        # Two kinds under a payment heading, nothing else: not enough on their own.
        {"headings": ["Payment"], "controls": [{"tag": "button", "text": t} for t in ("PayPal", "Afterpay")]},
    ],
)  # fmt: skip
def test_express_buttons_or_two_kinds_alone_are_not(dom: dict[str, Any]) -> None:
    assert not checkout_signals([], Observation(dom=dom)).at_checkout
