"""A cart page that keeps its own 'Checkout' hidden (visibility: hidden, no size) but links to its checkout: the run
opens the checkout by its address, once per cart page. The bag drawer's 'Checkout' did nothing, the cart page listed
no way on, and the run re-added the item until the token cap."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import scan_dom
from checkout_navigator.engine.dom_elements import checkout_fallback_href
from checkout_navigator.engine.navigator import AddressFollowUp

CART_PAGE = """<!doctype html><html><body><h1>Your bag (1 items)</h1><p>Rib Tee $29.99</p>
<a href="/shop">Go back to shopping</a>
<div class="checkout" style="visibility: hidden"><a class="btn checkout-btn" href="/au/checkout">Checkout</a></div>
</body></html>"""


@needs_chrome
def test_the_scan_reads_a_hidden_checkout_link(tmp_path: Path) -> None:
    dom = on_page(CART_PAGE, tmp_path, scan_dom)
    assert str(dom.get("checkout_href") or "").endswith("/au/checkout")
    assert not any("Checkout" in str(c.get("text")) for c in dom["controls"])


@pytest.mark.parametrize(
    ("url", "controls", "opened"),
    [("https://shop.example/au/cart", [], True),
     ("https://shop.example/au/cart", [{"tag": "a", "text": "Checkout", "xpath": "/a"}], False),  # one is listed
     ("https://shop.example/au/product/1", [], False)],  # not the cart page
)  # fmt: skip
def test_only_on_a_cart_page_with_no_usable_checkout(url: str, controls: list[dict[str, Any]], opened: bool) -> None:
    dom = {"checkout_href": "https://shop.example/au/checkout", "controls": controls}
    assert (checkout_fallback_href(dom, url) is not None) is opened


class Page:
    def __init__(self, url: str) -> None:
        self.current = url
        self.visited: list[str] = []

    async def url(self) -> str:
        return self.current

    async def goto(self, url: str) -> None:
        self.visited.append(url)


def test_the_cart_page_opens_its_checkout_once(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_scan(_page: Any) -> dict[str, Any]:
        return {"checkout_href": "https://shop.example/au/checkout", "controls": []}

    async def nothing(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", fake_scan)
    monkeypatch.setattr(navigator, "_arrive", nothing)
    page = Page("https://shop.example/au/cart")
    context: dict[str, Any] = {"archetype": SiteArchetype.CATALOG_RETAIL}
    history: list[str] = []

    def move() -> bool:
        return asyncio.run(navigator._to_checkout_from_cart(page, 3, context, AddressFollowUp(), history))

    assert move() and page.visited == ["https://shop.example/au/checkout"] and "checkout" in history[-1]
    assert not move()  # once per cart page
