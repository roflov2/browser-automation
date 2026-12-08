"""A closed payment section under a contact step is not the payment step (Phase 5 #1(b)). A guest checkout's 'Order
details' step (no `required` on its fields) had a 'Continue to payment' button and, further down, a closed 'Payment'
heading with four kinds of payment; a one-page 'delivery and payment' form had empty starred delivery fields and a
'Gift Card Number' field read as a card number. Both ended DONE on the DOM signals."""

from __future__ import annotations

from pathlib import Path

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import CheckoutSignals, checkout_signals

URL = "https://shop.example/checkout"
CONTACT = """<label>First name <input id="f" value="{v}"></label><label>Last name <input value="{v}"></label>
<label>Email address <input type="email" value="{e}"></label><label>Mobile number <input type="tel"></label>"""
PAYMENT = """<h2>Payment</h2><div class="payment"><label><input type="radio" name="pm">Credit card</label>
<label><input type="radio" name="pm">PayPal</label><label><input type="radio" name="pm">Afterpay</label>
<label><input type="radio" name="pm">Zip</label></div>"""
GUEST = """<!doctype html><html><body><main><h1>Order details</h1>{contact}{button}{payment}</main>
<aside><h2>Order summary</h2><p>Total $13.99</p></aside></body></html>"""
BUTTON = "<button>Continue to payment</button>"


def _signals(html: str, tmp: Path) -> CheckoutSignals:
    return checkout_signals([], Observation(dom=on_page(html, tmp, scan_dom, viewport=(1280, 2000)), url=URL), URL)


@needs_chrome
@pytest.mark.parametrize("filled", [False, True])
def test_a_contact_step_with_continue_to_payment_is_not_the_payment_step(tmp_path: Path, filled: bool) -> None:
    contact = CONTACT.format(v="Alex" if filled else "", e="a@example.test" if filled else "")
    assert not _signals(GUEST.format(contact=contact, button=BUTTON, payment=PAYMENT), tmp_path).at_checkout


@needs_chrome
def test_a_real_payment_step_with_payment_choices_still_counts(tmp_path: Path) -> None:
    html = GUEST.format(contact="", button="<button>Place order</button>", payment=PAYMENT)
    assert _signals(html, tmp_path).at_checkout


ONE_PAGE = """<!doctype html><html><body><main><h1>Delivery and payment</h1>
<label>Phone Number * <input></label><label>First Name * <input value="{v}"></label>
<label>Last Name * <input value="{v}"></label><label>Address * <input value="{a}"></label>
<label>EMAIL * <input type="email" value="a@example.test"></label>
<h2>Payment</h2><div class="payment"><a href="#cc">Credit Card</a><a href="#ap">Apple Pay</a>
<a href="#af">Afterpay Pay Over Time</a><a href="#zip">ZIP Pay Over Time</a><a href="#k">Klarna</a></div>
<label>Gift Card Number <input></label><label>Pin Number <input></label>{card}</main></body></html>"""


@needs_chrome
def test_a_gift_card_number_is_not_a_card_and_starred_fields_are_required(tmp_path: Path) -> None:
    signals = _signals(ONE_PAGE.format(v="", a="", card=""), tmp_path)
    assert "card_number" not in signals.input_signals and not signals.at_checkout


@needs_chrome
def test_filled_with_a_real_card_field_it_is_the_payment_step(tmp_path: Path) -> None:
    card = '<label>Card number <input autocomplete="cc-number"></label><label>Expiry date <input></label>'
    signals = _signals(ONE_PAGE.format(v="Alex", a="1 Example St", card=card), tmp_path)
    assert "card_number" in signals.input_signals and signals.at_checkout


def test_one_empty_phone_field_does_not_block_a_payment_step() -> None:
    controls = [{"tag": "input", "type": "tel", "label": "Mobile number", "value": ""},
                {"tag": "input", "type": "text", "label": "First name", "value": "Alex"}]
    for kind in ("Credit card", "PayPal", "Afterpay"):
        controls.append({"tag": "input", "type": "radio", "label": kind})
    dom = {"controls": controls, "headings": ["Payment"]}
    signals = checkout_signals([], Observation(dom=dom, url=URL), URL)
    assert "payment_choices" in signals.input_signals
    dom["controls"][1]["value"] = ""
    assert "payment_choices" not in checkout_signals([], Observation(dom=dom, url=URL), URL).input_signals
