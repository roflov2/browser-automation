"""A popup is classified by what it does: a cart panel to go on from, an empty bag that says the add to cart did not
work (back to the product), or an obstacle to close."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import (
    EMPTY_PANEL_LINE,
    NextAction,
    cart_is_empty,
    is_cart_panel,
    overlay_line,
    panel_line,
    popup_kind,
)
from checkout_navigator.engine.navigator import AddressFollowUp, refuse_closing_cart_panel
from checkout_navigator.engine.stages import StageTracker


def popup(text: str, *buttons: str) -> dict[str, Any]:
    return {"overlay": True, "overlay_text": text[:60], "overlay_long": text,
            "popup_controls": [{"text": b, "label": "", "xpath": f"/b[{i}]"} for i, b in enumerate(buttons, 1)]}  # fmt: skip


@pytest.mark.parametrize(
    ("dom", "kind"),
    [
        (popup("Item added to your cart! Dell 15 $799", "Close", "Review cart", "Checkout"), "progress"),
        (popup("Added to bag", "Continue"), "progress"),
        (popup("My Bag (0) Your Bag is empty", "Close", "Continue shopping"), "empty"),
        (popup("Shopping cart 0 items", "Close", "View bag"), "empty"),
        (popup("PERKS Join & get $10 off your first order", "Close", "Join now"), "obstacle"),
        (popup("We use cookies", "Accept all", "Settings"), "obstacle"),
        ({"overlay": False}, ""),
    ],
)
def test_popup_kinds(dom: dict[str, Any], kind: str) -> None:
    assert popup_kind(dom) == kind


def test_an_empty_bag_is_not_a_cart_panel_to_check_out_from() -> None:
    observed = Observation(dom=popup("Your Bag is empty", "Close", "View bag"))
    assert not is_cart_panel(observed)
    assert panel_line(observed) == EMPTY_PANEL_LINE
    assert "the add to cart did not work" in overlay_line(observed.dom)
    # Closing it is not refused, though it has a 'View bag' button.
    refuse_closing_cart_panel("Click the 'Close' button", None, observed)


def test_an_empty_cart_page() -> None:
    assert cart_is_empty({"headings": ["Your cart is empty"]}, "https://shop.example/cart")
    assert not cart_is_empty({"headings": ["Your cart is empty"]}, "https://shop.example/blog/empty-carts")
    assert not cart_is_empty({"headings": ["Your cart (1)"]}, "https://shop.example/cart")


def test_a_checkout_with_an_empty_collection_group_is_not_an_empty_cart() -> None:
    """Anaconda's delivery step: 'CLICK AND COLLECT 0 items' beside 'HOME DELIVERY 1 item'."""
    headings = ["WELCOME", "ORDER SUMMARY", "CLICK AND COLLECT 0 items", "HOME DELIVERY 1 item"]
    assert not cart_is_empty({"headings": headings}, "https://shop.example/en-au/checkout/spc")
    assert cart_is_empty({"headings": ["Your bag", "0 items"]}, "https://shop.example/cart")


EMPTY_DRAWER = """<!doctype html><html><body style="margin:0">
  <main><h1>Bath Towel</h1><button>Add to Bag</button></main>
  <div style="position:fixed; top:0; right:0; width:420px; height:100vh; background:#fff; z-index:50">
    <button data-automation="slide-panel-close-button"><svg width="16" height="16"></svg></button>
    <h2>My Bag (0)</h2><p>Your Bag is empty</p><a href="/">Continue shopping</a>
  </div></body></html>"""


@needs_chrome
def test_an_empty_bag_drawer_is_read_as_empty(tmp_path: Path) -> None:
    dom = on_page(EMPTY_DRAWER, tmp_path, scan_dom, viewport=(1200, 800))
    assert "Your Bag is empty" in dom["overlay_long"]
    assert popup_kind(dom) == "empty"


class Page:
    def __init__(self, url: str) -> None:
        self.current, self.visited = url, []

    async def url(self) -> str:
        return self.current

    async def goto(self, url: str) -> None:
        self.current = url
        self.visited.append(url)


def back_to_product(
    page: Page, dom: dict[str, Any], follow: AddressFollowUp, monkeypatch: Any
) -> tuple[bool, list[str]]:
    async def fake_scan(_page: Any) -> dict[str, Any]:
        return dom

    async def arrived(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", fake_scan)
    monkeypatch.setattr(navigator, "_arrive", arrived)
    context = NavigatorConfig().context()
    context["stages"] = StageTracker(product_url="https://shop.example/p/towel")
    history: list[str] = []
    went = asyncio.run(navigator._back_to_product(page, 12, context, follow, history))
    return went, history


def test_an_empty_bag_sends_the_run_back_to_the_product(monkeypatch: Any) -> None:
    page, follow = Page("https://shop.example/bag"), AddressFollowUp()
    went, history = back_to_product(page, popup("Your Bag is empty", "Close"), follow, monkeypatch)
    assert went and page.visited == ["https://shop.example/p/towel"]
    assert history == [f"step 12: {navigator.BACK_TO_PRODUCT}"]
    page.current = "https://shop.example/bag"
    assert back_to_product(page, popup("Your Bag is empty", "Close"), follow, monkeypatch)[0]
    page.current = "https://shop.example/bag"
    assert not back_to_product(page, popup("Your Bag is empty", "Close"), follow, monkeypatch)[0]  # twice at most


def test_on_the_product_page_itself_the_model_is_told_instead(monkeypatch: Any) -> None:
    page = Page("https://shop.example/p/towel")
    assert back_to_product(page, popup("Your Bag is empty", "Close"), AddressFollowUp(), monkeypatch) == (False, [])


def test_a_bag_with_items_is_left_alone(monkeypatch: Any) -> None:
    page = Page("https://shop.example/bag")
    dom = popup("Added to bag: Bath Towel", "Checkout")
    assert back_to_product(page, dom, AddressFollowUp(), monkeypatch) == (False, [])


def test_a_close_click_on_an_empty_bag_drawer_goes_ahead() -> None:
    decision = NextAction(instruction="Click the 'Close' button")
    observed = Observation(dom=popup("Your Bag is empty", "Close", "View bag"))
    refuse_closing_cart_panel(decision.instruction or "", decision.target, observed)


def test_a_bag_emptied_on_purpose_asks_for_a_different_product(monkeypatch: Any) -> None:
    """The run removed an item that could not be delivered; going back to it re-added the same item."""
    page = Page("https://shop.example/bag")

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return popup("Your Bag is empty", "Close")

    async def arrived(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", fake_scan)
    monkeypatch.setattr(navigator, "_arrive", arrived)
    context = NavigatorConfig().context()
    context["stages"] = StageTracker(product_url="https://shop.example/p/towel")
    history = ["step 8: Click the 'REMOVE' button for the towel, it cannot be delivered -> ok"]
    went = asyncio.run(navigator._back_to_product(page, 9, context, AddressFollowUp(), history))
    assert not went and page.visited == []
    assert "DIFFERENT product" in history[-1] and "https://shop.example/p/towel" in history[-1]
