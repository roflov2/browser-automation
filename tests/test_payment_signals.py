"""The payment wall is not a product page with instalment offers (classifier.checkout_signals)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import PAYMENT_ACTION, checkout_signals
from checkout_navigator.engine.dom_elements import dom_actions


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


# A guest-details step (EB Games): the order summary's 'CONFIRM & PAY' is a <button disabled> until the form is done,
# and a 'Pay Now | Instalments' radio toggle sits further down. Counted as two payment actions, they ended the run as
# DONE with every field empty and no payment form on the page.
GUEST_DETAILS = [
    {"tag": "input", "type": "text", "label": "First name", "required": True, "xpath": "/html[1]/body[1]/input[1]"},
    {"tag": "button", "text": "DONE", "xpath": "/html[1]/body[1]/button[1]"},
    {"tag": "input", "type": "radio", "text": "Pay Now", "label": "payment-when-toggle | Pay Now",
     "choice": True, "group": "payment-when-toggle", "option": "Pay Now", "xpath": "/html[1]/body[1]/label[1]"},
    {"tag": "input", "type": "radio", "text": "Instalments", "label": "payment-when-toggle | Instalments",
     "choice": True, "group": "payment-when-toggle", "option": "Instalments", "xpath": "/html[1]/body[1]/label[2]"},
    {"tag": "button", "text": "CONFIRM & PAY", "disabled": True, "unavailable": "disabled",
     "xpath": "/html[1]/body[1]/button[2]"},
]


def test_a_disabled_pay_button_and_a_pay_now_choice_are_not_the_payment_wall() -> None:
    dom = {"controls": GUEST_DETAILS}
    signals = checkout_signals([], Observation(actions=dom_actions(dom), dom=dom))
    assert not signals.action_signals and not signals.at_checkout


def test_an_observed_pay_button_flagged_unavailable_is_not_a_payment_action() -> None:
    actions = [SimpleNamespace(description="'Confirm & pay' button", method="click"),
               SimpleNamespace(description="'Place order' button", method="click")]
    observed = Observation(actions=actions, unavailable={0: "greyed out", 1: "disabled"})
    assert not checkout_signals([], observed).action_signals


def test_an_enabled_pay_button_still_counts() -> None:
    controls = [{"tag": "input", "type": "text", "label": "Card number"}, {"tag": "button", "text": "Confirm & pay"}]
    signals = checkout_signals([], Observation(dom={"controls": controls}))
    assert signals.at_checkout and signals.action_signals == ("confirm & pay",)


# A checkout's contact step (Bunnings, twice): 'Express checkout' Apple Pay and PayPal buttons, then 'Sign in or sign up'
# and 'Continue as guest', with the closed '3. Payment' heading below and a PayPal frame for the express button. The
# wallet buttons under that heading read as a payment chooser and ended both runs as DONE before any detail was given.
CONTACT_GATE = {
    "headings": ["2. Contact details", "Express checkout", "3. Payment", "Order summary"],
    "controls": [
        {"tag": "button", "text": "Apple Pay", "xpath": "/html[1]/body[1]/button[1]"},
        {"tag": "button", "text": "PayPal", "xpath": "/html[1]/body[1]/button[2]"},
        {"tag": "button", "text": "Sign in or sign up", "xpath": "/html[1]/body[1]/button[3]"},
        {"tag": "button", "text": "Sign in with OnePass", "xpath": "/html[1]/body[1]/button[4]"},
        {"tag": "button", "text": "Continue as guest", "xpath": "/html[1]/body[1]/button[5]"},
        {"tag": "a", "text": "Pay in 4 with Afterpay", "xpath": "/html[1]/body[1]/a[1]"},
    ],
}


def test_a_contact_step_offering_guest_checkout_is_not_the_payment_wall() -> None:
    frames = ["https://www.paypal.com/smart/buttons paypal"]
    signals = checkout_signals(frames, Observation(actions=dom_actions(CONTACT_GATE), dom=CONTACT_GATE))
    assert not signals.at_checkout


def test_card_fields_beside_a_guest_link_still_are() -> None:
    """A one-page checkout can keep its 'Continue as guest' link above the card form: card fields still count."""
    controls = [*CONTACT_GATE["controls"],
                {"tag": "input", "type": "text", "label": "Card number"},
                {"tag": "input", "type": "text", "label": "Expiry date (MM/YY)"},
                {"tag": "input", "type": "text", "label": "Security code (CVV)"}]  # fmt: skip
    assert checkout_signals([], Observation(dom={**CONTACT_GATE, "controls": controls})).at_checkout


# A checkout's login step (Cotton On, twice): 'Log in to get started', 'Continue as guest', and the payment step's
# Adyen card frames already loaded but hidden ('Iframe for card number', 'Iframe for expiry date', 'Iframe for security
# code'). Their titles read as card fields and ended both runs as DONE before any detail was given.
HIDDEN_CARD_FRAMES = """<!doctype html><html><body>
<h1>Checkout</h1><p>Log in to get started.</p>
<input type="email" aria-label="Email"><button>Log in</button><button>Continue as guest</button>
<div id="payment" style="display:none">
  <iframe title="Iframe for card number" src="about:blank#checkoutshopper-live.adyen.com"></iframe>
  <iframe title="Iframe for expiry date" src="about:blank#checkoutshopper-live.adyen.com"></iframe>
  <iframe title="Iframe for security code" src="about:blank#checkoutshopper-live.adyen.com"></iframe>
</div>
<div style="visibility:hidden"><iframe title="Iframe for card number" src="about:blank#adyen"></iframe></div>
</body></html>"""

SHOWN_CARD_FRAMES = HIDDEN_CARD_FRAMES.replace('style="display:none"', "")


async def _signals(page: Any) -> Any:
    from checkout_navigator.engine.classifier import page_frames

    dom = await scan_dom(page)
    return checkout_signals(await page_frames(page, dom), Observation(dom=dom))


@needs_chrome
def test_hidden_card_frames_are_not_the_payment_wall(tmp_path: Path) -> None:
    signals = on_page(HIDDEN_CARD_FRAMES, tmp_path, _signals)
    assert not signals.at_checkout, signals.summary()


@needs_chrome
def test_shown_card_frames_still_are(tmp_path: Path) -> None:
    signals = on_page(SHOWN_CARD_FRAMES, tmp_path, _signals)
    assert signals.at_checkout, signals.summary()
