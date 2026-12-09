"""With the item in the bag and the run off the checkout, the way back to the bag (Phase 6 #5). After a checkout was
reached, a click took the run to a product page, and every Add to Cart there was refused with "Go on with the
checkout's next field", on a page with no checkout fields; the header's cart was listed and never named (13 and 17
refusals). A quick-view panel's add covered the header, and the run never went to the bag."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.navigator import AddressFollowUp, CartAdds, refuse_leaving_checkout

RETAIL = SiteArchetype.CATALOG_RETAIL
HEADER_CART = {"tag": "button", "text": "1 Cart", "region": "nav", "xpath": "/html[1]/body[1]/header[1]/button[1]"}
PRODUCT = {"controls": [HEADER_CART, {"tag": "button", "text": "Add to Cart", "xpath": "/html[1]/body[1]/main[1]/button[1]"}]}
PRODUCT_URL = "https://shop.example/p/hose-12345"


def _run(monkeypatch: pytest.MonkeyPatch, url: str, dom: dict[str, Any], context: dict[str, Any],
         history: list[str]) -> tuple[bool, list[str]]:  # fmt: skip
    done: list[str] = []

    class FakePage:
        async def goto(self, to: str) -> None:
            done.append(f"goto {to}")

        async def evaluate(self, expression: str) -> bool:
            done.append(expression.rsplit("(", 1)[-1].rstrip(")"))
            return True

    async def scan(_page: Any) -> dict[str, Any]:
        return dom

    async def page_url(_page: Any) -> str:
        return url

    async def arrive(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", scan)
    monkeypatch.setattr(navigator, "_url", page_url)
    monkeypatch.setattr(navigator, "_arrive", arrive)
    context.setdefault("archetype", RETAIL)
    moved = asyncio.run(navigator._to_cart_after_add(FakePage(), 9, context, AddressFollowUp(), history))
    return moved, done


def test_off_the_checkout_the_refusal_names_the_cart(monkeypatch: pytest.MonkeyPatch) -> None:
    adds = CartAdds(url="shop.example/p/other", count=1, at_checkout=True, cart_url="https://shop.example/cart")
    refusal = adds.refusal("Click the 'Add to Cart' button", None, PRODUCT, PRODUCT_URL, False)
    assert refusal is not None and "Open the cart ('1 Cart')" in refusal and "next field" not in refusal
    assert adds.refusal("Click the 'Add to Cart' button", None, PRODUCT, PRODUCT_URL, False) == refusal
    # The third attempt does not reach the model: the cart is opened first.
    context: dict[str, Any] = {"cart_adds": adds, "cart_seen_after_add": True}
    history: list[str] = []
    moved, done = _run(monkeypatch, PRODUCT_URL, {**PRODUCT, "cart_badge": 1}, context, history)
    assert moved and done == ["goto https://shop.example/cart"] and "no model call" in history[-1]


def test_on_the_checkout_the_refusal_is_unchanged() -> None:
    adds = CartAdds(url="shop.example/p/other", count=1, at_checkout=True)
    checkout = {"controls": [{"tag": "input", "label": "Email"}, {"tag": "input", "label": "Phone"},
                             {"tag": "button", "text": "Add to Cart"}]}  # fmt: skip
    refusal = adds.refusal("Click the 'Add to Cart' button", None, checkout, "https://shop.example/checkout", False)
    assert refusal is not None and "next field" in refusal


def test_a_quick_view_add_with_the_header_covered_goes_to_the_cart(monkeypatch: pytest.MonkeyPatch) -> None:
    dom = {"added_to_cart": "1 Added to bag", "overlay": True, "cart_href": "https://shop.example/bag",
           "controls": [{"tag": "a", "text": "Checkout", "region": "nav", "xpath": "/html[1]/body[1]/header[1]/a[1]"},
                        {"tag": "button", "text": "Size 0", "in_dialog": True, "xpath": "/html[1]/body[1]/div[1]/b[1]"}]}  # fmt: skip
    moved, done = _run(monkeypatch, "https://shop.example/c/baby", dom, {}, [])
    assert moved and done == ["goto https://shop.example/bag"]


def test_an_order_line_link_on_the_cart_page_is_refused() -> None:
    line = {"tag": "a", "text": "Garden hose 15m", "href": "/p/hose-12345", "xpath": "/html[1]/body[1]/main[1]/a[1]"}
    observed = Observation(dom={"controls": [line]}, url="https://shop.example/cart")
    with pytest.raises(SelfExplainedRefusal, match="leaves"):
        refuse_leaving_checkout("Click the 'Garden hose 15m' link", None, observed, RETAIL)
