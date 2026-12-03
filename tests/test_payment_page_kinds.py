"""Payment steps the wall check missed (classifier.payment_options, checkout_signals).

- A one-page checkout titled its step 'Secure payment methods', offered Credit Card, PayPal, 'Latitude Interest Free
  Installment', 'Direct Debit / Bank Transfer' and a bare 'Zip', and took the card in one processor frame titled
  'Secure payment input frame'. Logged 'not enough yet' 26 times.
- A checkout's payment step showed its options as text-less tiles: an <a> with no href around a logo image.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import PAYMENT_HEADING, checkout_signals, payment_options

SECURE_METHODS = """<!doctype html><html><body><form>
<fieldset id="payment-section"><div class="section-title"><h2 class="title-small"> Secure payment methods </h2></div>
 <div id="payment-methods"><ol id="payment-method-list"><div class="payment-group">
 {options}
 </div></ol></div></fieldset>
<iframe title="Secure payment input frame" src="about:blank" style="width:400px;height:200px"></iframe>
<button type="button" class="header-button">Back to cart</button>
</form></body></html>"""
OPTION = """<li class="payment-method"><input type="radio" id="pm-{n}" name="payment-method-option" value="{n}"{checked}>
 <label for="pm-{n}"><div><span>{label}</span></div></label></li>"""
LABELS = ["Credit Card", "PayPal", "Latitude Interest Free Installment", "Direct Debit / Bank Transfer", "Zip"]


def _secure_page() -> str:
    options = "".join(
        OPTION.format(n=i, label=label, checked=" checked" if i == 0 else "") for i, label in enumerate(LABELS)
    )
    return SECURE_METHODS.replace("{options}", options)


def test_a_secure_payment_heading_is_a_payment_heading() -> None:
    assert PAYMENT_HEADING.search(" Secure payment methods ")


def test_bare_zip_and_latitude_count_under_a_payment_heading() -> None:
    controls = [{"tag": "input", "type": "radio", "label": "payment-method-option", "option": t} for t in LABELS]
    kinds = payment_options({"headings": ["Secure payment methods"], "controls": controls})
    assert kinds >= {"card", "paypal", "klarna", "bank", "zip"}


@pytest.mark.parametrize("label", ["Zip code", "Postcode / Zip", "ZIP/Postal code"])
def test_a_zip_code_field_is_not_zip(label: str) -> None:
    controls = [{"tag": "input", "type": "text", "label": label}]
    assert "zip" not in payment_options({"headings": ["Payment"], "controls": controls})


def test_a_single_payment_input_frame_is_card_input() -> None:
    frames = ["https://js.stripe.com/v3/elements-inner-payment.html  Secure payment input frame"]
    assert "card_input" in checkout_signals(frames, Observation()).input_signals


@needs_chrome
def test_the_secure_payment_methods_step_is_the_payment_wall(tmp_path: Path) -> None:
    dom = on_page(_secure_page(), tmp_path, scan_dom)
    frames = ["https://js.stripe.com/v3/elements-inner-payment.html  Secure payment input frame"]
    signals = checkout_signals(frames, Observation(dom=dom))
    assert signals.at_checkout, signals.summary()


TILE = """<srg-payment-option><div class="payment-option payment-option--{mod}">
 <div class="payment-option__details"><a class="payment-option__link"><div class="payment-option__inner">
 <div class="payment-option__icon"><img class="payment-option__image" src="/medias/{file}" alt="{alt}" width="80" height="30">
 </div></div></a></div></div></srg-payment-option>"""
TILES = [("braintree", "braintree-aunz-logos.svg", "BrainTree"), ("paypalbraintree", "PayPalBrainTree-logo.svg", "Pay Now"),
         ("payin4braintree", "PayIn4BrainTree-logo.svg", "Pay In 4"), ("googlepay", "googlepay-logo.svg", "GooglePay"),
         ("zippay", "zip-logo-payment.png", "Zip"), ("afterpay", "afterpay-logo-checkout.png", "AfterPay")]  # fmt: skip
LOGO_STEP = """<!doctype html><html><body><main><h2>Payment</h2>
<p>Billing address: 1 Example Pl Latham ACT 2615 Australia</p><div class="payment-options">{tiles}</div>
<label><input type="checkbox" id="tac" name="tac"> I have read and agree to the Terms and Conditions</label>
</main></body></html>"""


@needs_chrome
def test_payment_tiles_shown_only_as_logos_are_the_payment_wall(tmp_path: Path) -> None:
    tiles = "".join(TILE.format(mod=m, file=f, alt=a) for m, f, a in TILES)
    dom = on_page(LOGO_STEP.replace("{tiles}", tiles), tmp_path, scan_dom)
    assert {"paypal", "wallet", "zip", "afterpay"} <= payment_options(dom)
    signals = checkout_signals([], Observation(dom=dom))
    assert "payment_choices" in signals.input_signals and signals.at_checkout, signals.summary()


@needs_chrome
def test_a_text_less_tile_is_named_from_its_image(tmp_path: Path) -> None:
    tiles = "".join(TILE.format(mod=m, file=f, alt=a) for m, f, a in TILES)
    dom = on_page(LOGO_STEP.replace("{tiles}", tiles), tmp_path, scan_dom)
    names = [str(c.get("text") or "") for c in dom["controls"] if c.get("tag") == "a"]
    assert any("GooglePay" in n for n in names), names
    assert any("paypal" in n.lower() for n in names if n.startswith("Pay Now")), names
