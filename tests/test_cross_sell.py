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
