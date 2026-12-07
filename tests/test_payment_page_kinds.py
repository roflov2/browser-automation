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


# A home page's footer says how you can pay: a 'Payment Options' link in its link columns and a row of payment logos.
# Read as a payment step, it ended two runs as DONE before their first step.
FOOTER_LOGOS = (
    '<footer><nav><ul><li><p><a href="/help/payment-options">Payment Options</a></p></li>'
    '<li><p><a href="/help/delivery">Delivery</a></p></li></ul></nav><div class="payment-logos">'
    + "".join(f'<div class="logo-sm"><img alt="{a}" src="/{a}.svg" width="40" height="24"></div>'
              for a in ["Visa", "Mastercard", "Amex", "PayPal", "Afterpay", "Apple Pay", "Google pay", "Humm"])
    + "</div></footer>"
)
HOME = '<!doctype html><html><body><header><a href="/cart">Cart</a></header><main>{main}</main>{footer}</body></html>'
PRODUCTS = '<h2>Gifts for everyone</h2>' + '<a href="/p/1">Wireless Speaker $129</a>' * 6


@needs_chrome
@pytest.mark.parametrize(
    "main",
    [PRODUCTS,
     PRODUCTS + '<div class="services-card"><a href="/payment-options"><h3>Payment options</h3></a>'
     "<p>See all the ways you can pay when you shop online or in-store.</p></div>"],
    ids=["footer-link-and-logos", "content-card-and-footer-logos"],
)  # fmt: skip
def test_a_home_pages_ways_to_pay_are_not_a_payment_step(main: str, tmp_path: Path) -> None:
    dom = on_page(HOME.format(main=main, footer=FOOTER_LOGOS), tmp_path, scan_dom)
    assert payment_options(dom) == set(), (dom.get("payment_section"), dom.get("payment_logos"))
    assert not checkout_signals([], Observation(dom=dom)).at_checkout


# The same 'ways to pay' row in a footer built from divs (a basket page's checkout-style footer), not a <footer>.
DIV_FOOTER = (
    '<div class="inner-footer"><div class="footer-payments"><h2>Payment options</h2><div class="payment-icons">'
    + "".join(f'<img alt="{a}" src="/{a}.svg" width="40" height="24">'
              for a in ["Visa", "Mastercard", "Amex", "Apple Pay", "Afterpay", "PayPal", "Zip"])
    + "</div></div></div>"
)


@needs_chrome
def test_a_ways_to_pay_row_in_a_div_footer_is_not_a_payment_step(tmp_path: Path) -> None:
    basket = "<h1>Basket</h1><p>Your basket is empty</p><a href='/'>Continue shopping</a>"
    dom = on_page(HOME.format(main=basket, footer=DIV_FOOTER), tmp_path, scan_dom)
    assert payment_options(dom) == set(), (dom.get("payment_section"), dom.get("payment_logos"))
    assert not checkout_signals([], Observation(dom=dom)).at_checkout
