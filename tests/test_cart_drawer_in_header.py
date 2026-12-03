"""A full-height cart drawer that sits inside the site's <header> is an open cart panel, not header chrome.

After 'View Cart' a drawer fixed to the right edge ('SHOPPING CART', 'Proceed to Checkout') covered the page. Its
controls were tagged '(in the header / navigation)', no cart-panel line named its checkout, and the model tried to
close it for 9 steps.
"""

from __future__ import annotations

from pathlib import Path

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import panel_line
from checkout_navigator.engine.dom_elements import describe

PAGE = """<!doctype html><html><body>
<header style="position:fixed;top:0;left:0;right:0;height:80px;background:#eee;z-index:50">
 <a href="/">Home</a> <a href="/cart">Cart (1)</a> <input type="search" aria-label="Search products">
 <div id="shop-overlay" class="w-100" style="position:fixed;top:0;left:0;width:100%;height:100vh;background:rgba(0,0,0,.4)">
  <div id="shop-overlay-container" class="shop-sidenav-right shop-cart-container"
       style="position:absolute;top:0;right:0;width:380px;height:100vh;background:#fff">
   <div id="miniCart" class="minicart minicart--cart"><div class="minicart-wrapper pt-4">
    <div class="header row minicart-component"><div class="col-8"><h2 class="title order-summary">SHOPPING CART</h2>
      <span class="cart-id">Cart ID:&nbsp;1547319172</span></div>
     <div class="col-4"><div><a href="javascript:void(0)" class="minicart-btn-close">×</a></div></div></div>
    <p>Order total AUD (1 item) $4.00</p>
    <a href="/en-au/checkout/spc" class="btn btn-large btn-solid-primary mx-100"><span>Proceed to Checkout<i></i></span></a>
   </div></div></div></div>
</header>
<main style="padding-top:100px"><h1>Craft glue</h1><p>$4.00</p><button>Add to Cart</button></main></body></html>"""


@needs_chrome
def test_a_fixed_cart_drawer_in_the_header_is_an_open_panel(tmp_path: Path) -> None:
    dom = on_page(PAGE, tmp_path, scan_dom, viewport=(1200, 800))
    checkout = next(c for c in dom["controls"] if "Proceed to Checkout" in str(c.get("text")))
    assert checkout.get("region") is None and checkout.get("in_popup")
    assert "header" not in describe(checkout)
    line = panel_line(Observation(dom=dom))
    assert "cart panel" in line and "Proceed to Checkout" in line
