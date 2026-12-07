"""A recommendation block's options ('Often Bought Together' with its own size dropdowns) are another product's: the
listing says so and ranks them below the product's own controls (cdp_guard.py, dom_elements.py)."""

from __future__ import annotations

from pathlib import Path

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import scan_dom
from checkout_navigator.engine.classifier import form_state
from checkout_navigator.engine.dom_elements import dom_actions

# Target's product page: size buttons, then a bundle widget whose dropdowns read 'Select Size 5-8 9-12 ...'.
PRODUCT = """<!doctype html><html><body><main><h1>Maxx 2 Pack Kids Casual Crew Socks</h1><p>$2</p>
<div role="radiogroup" aria-label="Size"><button role="radio" aria-checked="false">5-8</button>
<button role="radio" aria-checked="false">9-12</button></div><button>Select Size</button>
<section><h2>Often Bought Together</h2>
<div><p>Maxx 2 Pack Kids Casual Quarter Crew Socks $2</p><select><option>Select Size</option><option>5-8</option>
<option>9-12</option></select></div><button>Add 2 Items To Basket</button></section></main></body></html>"""


@needs_chrome
def test_a_bundle_widgets_dropdown_is_not_the_products_size(tmp_path: Path) -> None:
    dom = on_page(PRODUCT, tmp_path, scan_dom)
    bundle = next(c for c in dom["controls"] if c.get("tag") == "select")
    assert bundle.get("cross_sell") == "Often Bought Together"
    assert not any(c.get("cross_sell") for c in dom["controls"] if c.get("text") in ("5-8", "9-12"))
    names = [a.description for a in dom_actions(dom)]
    first_size = next(i for i, n in enumerate(names) if "5-8" in n and "dropdown" not in n)
    dropdown = next(i for i, n in enumerate(names) if "dropdown" in n)
    assert first_size < dropdown
    assert "another product's option" in names[dropdown]
    assert "Select Size 5-8" not in form_state(dom, url="https://shop.example/p/socks")


# Kogan's product page: a two-column grid whose left column (the gallery, then 'You May Also Like') comes before the
# right column (the title and 'Add to Cart') in the page. The grid's first heading is 'You May Also Like', so the
# product's own Add to Cart was called another product's, and refused, for 30 steps.
TWO_COLUMNS = """<!doctype html><html><body><main><div class="grid">
<div class="left"><div class="gallery"><img alt="fan" width="300" height="300"></div>
<section><h2>You May Also Like</h2><div class="card"><p class="name">Neck Fan</p><p>$37</p>
<button>Add to Cart</button></div></section></div>
<div class="right"><h1>Handheld Portable Fan</h1><p>$34.99</p><form><button>Add to Cart</button></form></div>
</div></main></body></html>"""


@needs_chrome
def test_the_products_own_button_beside_a_recommendation_column_is_its_own(tmp_path: Path) -> None:
    controls = [c for c in on_page(TWO_COLUMNS, tmp_path, scan_dom)["controls"] if c.get("text") == "Add to Cart"]
    assert sorted(c.get("cross_sell") or "" for c in controls) == ["", "You May Also Like"]


# A utility-class button: 'disabled:cursor-not-allowed disabled:bg-...-disabled' style the button only while it is
# disabled. Read as a 'disabled' class, every button on Kogan's page (Add to Cart, Cart, Sign in) was greyed out.
UTILITY_CLASSES = """<!doctype html><html><body><main><h1>Fan</h1><p>$11.99</p>
<button class="branded-button cursor-pointer transition disabled:cursor-not-allowed disabled:border-border-button-disabled
 disabled:bg-bg-button-solid-disabled bg-bg-button-primary-solid">Add to Cart</button>
<button class="btn disabled">Buy now</button></main></body></html>"""


@needs_chrome
def test_a_disabled_state_variant_class_is_not_a_greyed_out_button(tmp_path: Path) -> None:
    controls = {c.get("text"): c for c in on_page(UTILITY_CLASSES, tmp_path, scan_dom)["controls"]}
    assert not controls["Add to Cart"].get("unavailable")
    assert controls["Buy now"].get("unavailable") == "greyed out"
