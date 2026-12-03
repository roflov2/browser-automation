"""A forward button is never a pick-one choice (JS_CHOICE isChoice).

- A bag page's main Checkout was '<a href=... role="button" aria-pressed="true">': listed as a selected option, while
  a promo form's 'Submit' got 'Checkout' as its nearby text. The model clicked Submit.
- A product's 'add to cart' <button> sat in its add-to-cart form's <fieldset>: listed as an option of 'Add to cart
  options', not as a button.
"""

from __future__ import annotations

from pathlib import Path

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import scan_dom

BAG_PAGE = """<!doctype html><html><body><main><h1>Your bag</h1>
<form class="promo"><input type="text" name="couponCode" aria-label="Promo code"><button type="submit">Submit</button></form>
<div class="totals"><p>Total (excluding delivery) AU$28.99</p>
<a href="/en_AU/Checkout-Login" class="open-flyout btn btn-primary btn-block checkout-btn " role="button" aria-pressed="true"> Checkout </a>
</div></main></body></html>"""

ADD_FORM = """<!doctype html><html><body><main><h1>Running shoe</h1><p>$129.99</p>
<form id="dwfrm_product_addtocart" class="pdpForm"><fieldset><h2 class="visually-hidden">Add to cart options</h2>
 <div class="product-add-to-cart"><input type="tel" name="Quantity" id="Quantity" value="1" role="spinbutton">
  <input type="hidden" name="cartAction" id="cartAction" value="add">
  <button id="add-to-cart" type="button" title="Select Colour and Size" value="Select Colour and Size" class="button-fancy-large add-to-cart valid"> add to cart </button>
  <div class="product-actions"><a class="simple btn-wishlist" href="/Wishlist-Add" title="Add this product to your Wishlist"></a></div>
</div></fieldset></form></main></body></html>"""

SIZES = """<!doctype html><html><body><fieldset><legend>Size</legend>
<button class="size">S</button><button class="size">M</button><button class="size">L</button></fieldset>
<fieldset><legend>Delivery</legend><button class="opt" aria-pressed="true">Standard</button>
<button class="opt" aria-pressed="false">Express</button></fieldset></body></html>"""


def _control(dom: dict, text: str) -> dict:
    return next(c for c in dom["controls"] if str(c.get("text") or "").strip().lower() == text.lower())


@needs_chrome
def test_a_checkout_link_with_aria_pressed_is_not_an_option(tmp_path: Path) -> None:
    checkout = _control(on_page(BAG_PAGE, tmp_path, scan_dom), "Checkout")
    assert not checkout.get("choice") and not checkout.get("checked")


@needs_chrome
def test_add_to_cart_in_a_fieldset_is_a_button(tmp_path: Path) -> None:
    add = _control(on_page(ADD_FORM, tmp_path, scan_dom), "add to cart")
    assert not add.get("choice")


@needs_chrome
def test_buttons_of_one_kind_in_a_fieldset_are_still_choices(tmp_path: Path) -> None:
    dom = on_page(SIZES, tmp_path, scan_dom)
    assert all(_control(dom, t).get("choice") for t in ("S", "M", "L", "Standard", "Express"))
    assert _control(dom, "Standard").get("checked")
