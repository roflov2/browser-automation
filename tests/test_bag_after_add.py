"""After an add to cart, the way to the bag is listed first, and the same add is not pressed again.

- A bag panel with no dialog role ('Added to your Bag', 'Qty 24', 'View your Bag') never made the 40-element list:
  the add was pressed 25 times.
- A header mini-bag ("It's in the bag", VIEW BAG, CHECKOUT) opened after the add; neither button was listed, and the
  add was pressed 7 more times.
- 'You already have the maximum quantity of this item in your bag.' with no bag control on the page at all.
- Covered and off-screen carousel cards took 20 of the 40 places.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import cap_flagged, scan_dom
from checkout_navigator.engine.classifier import repeat_add_refusal
from checkout_navigator.engine.dom_elements import added_to_cart, cart_fallback_href, dom_actions

RETAIL = SiteArchetype.CATALOG_RETAIL


def _others(n: int) -> list[dict[str, Any]]:
    return [{"tag": "a", "text": f"Another bikini set {i} $39.99", "href": f"/p/{i}", "xpath": f"/html/body/a[{i}]",
             "y": 900 + i, "in_view": i < 10} for i in range(n)]  # fmt: skip


def test_view_your_bag_is_listed_first_once_added() -> None:
    controls = [{"tag": "button", "text": "Add To Bag", "xpath": "/html/body/button[1]", "y": 400, "in_view": True},
                *_others(60),
                {"tag": "button", "text": "View your Bag", "xpath": "/html/body/div/button", "y": 80, "in_view": True}]  # fmt: skip
    actions = dom_actions({"controls": controls, "added_to_cart": "Added to your Bag"})
    assert actions[0].description.startswith("'View your Bag' button")


def test_the_header_mini_bag_checkout_is_listed_first() -> None:
    controls = [{"tag": "button", "text": "✓ ADDED", "xpath": "/b[1]", "y": 500, "in_view": True},
                *[{"tag": "button", "text": "Save for later", "xpath": f"/s[{i}]", "y": 600 + i, "in_view": True}
                  for i in range(50)],
                {"tag": "a", "text": "VIEW BAG", "href": "/bag", "region": "nav", "xpath": "/h/a[1]", "y": 60},
                {"tag": "a", "text": "CHECKOUT", "href": "/checkout", "region": "nav", "xpath": "/h/a[2]", "y": 60}]  # fmt: skip
    dom = {"controls": controls}
    assert added_to_cart(dom)
    names = [a.description for a in dom_actions(dom)[:2]]
    assert {n.split("'")[1] for n in names} == {"VIEW BAG", "CHECKOUT"}


@pytest.mark.parametrize(
    "text",
    ["Added to your Bag", "It's in the bag - We'll hold it for an hour", "Item successfully added",
     "You already have the maximum quantity of this item in your bag."],
)  # fmt: skip
def test_the_page_saying_the_item_went_in_is_the_added_state(text: str) -> None:
    assert added_to_cart({"added_to_cart": text, "controls": []}) or added_to_cart({"page_errors": [text]})


def test_no_bag_control_falls_back_to_the_cart_link() -> None:
    dom = {"added_to_cart": "maximum quantity of this item in your bag", "cart_href": "https://shop.example/cart",
           "controls": [{"tag": "button", "text": "Add to bag", "disabled": True, "xpath": "/b"}]}  # fmt: skip
    assert cart_fallback_href(dom) == "https://shop.example/cart"
    with_way = {**dom, "controls": [{"tag": "a", "text": "Checkout now", "href": "/checkout", "xpath": "/a"}]}
    assert cart_fallback_href(with_way) is None
    assert cart_fallback_href({**dom, "added_to_cart": ""}) is None


def test_another_add_is_refused_once_the_item_is_in() -> None:
    dom = {"added_to_cart": "Added to your Bag",
           "controls": [{"tag": "button", "text": "View your Bag", "xpath": "/v"}]}  # fmt: skip
    target = SimpleNamespace(description="'Add To Bag' button", method="click")
    message = repeat_add_refusal("Click the 'Add To Bag' button", target, dom, RETAIL)
    assert message and "View your Bag" in message
    assert repeat_add_refusal("Click the 'View your Bag' button", None, dom, RETAIL) is None
    assert repeat_add_refusal("Click the 'Add To Bag' button", target, {"controls": []}, RETAIL) is None
    assert repeat_add_refusal("Click the 'Add To Bag' button", target, dom, SiteArchetype.DATE_BOOKING) is None


def test_flagged_entries_are_capped() -> None:
    actions = list(range(60))
    blocked = {i: "off-screen in a carousel" for i in range(0, 50, 2)}  # 25 flagged among the first 50
    kept, unavailable, kept_blocked, twins = cap_flagged(actions, {3: "sold out"}, blocked, {5: "/x"}, 40, 5)
    assert len(kept) == 40 and len(kept_blocked) == 5
    assert all(kept[i] in blocked for i in kept_blocked)
    assert kept[next(iter(unavailable))] == 3 and kept[next(iter(twins))] == 5


PANEL = """<div class="product-bag" style="position:fixed;top:10px;right:10px;width:320px;background:#fff">
 <div class="bag-heading"><h2 id="bag-popup-heading" tabindex="-1">Added to your Bag</h2>
  <button type="button" aria-label="Close" class="close">x</button></div>
 <div class="bag-body"><div class="product-content"><p><b>Brand</b></p><p>Girls' Triangle Bikini Set</p><p>Qty 24</p>
  <div class="price"><p>A$959.76</p></div></div>
 <div class="bag-to-cart"><button class="btn btn-primary btn-block" role="button"> View your Bag </button></div></div></div>"""


@needs_chrome
def test_the_bag_panel_on_a_busy_product_page(tmp_path: Path) -> None:
    cards = "".join(f'<div class="card"><a href="/p/{i}">Bikini set {i}</a><span>$39.99</span></div>' for i in range(60))
    html = (f"<!doctype html><html><body><main><h1>Triangle Bikini Set</h1><p>$39.99</p><button>Add To Bag</button>"
            f"{cards}</main>{PANEL}</body></html>")  # fmt: skip
    dom = on_page(html, tmp_path, scan_dom)
    assert added_to_cart(dom)
    assert dom_actions(dom)[0].description.startswith("'View your Bag'")
