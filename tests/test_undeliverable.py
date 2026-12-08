"""An item the page says cannot be delivered: the item changes, not the address (classifier.Undeliverable)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation
from checkout_navigator.engine.classifier import NOT_DELIVERABLE, Undeliverable, _form_state_text

RETAIL = SiteArchetype.CATALOG_RETAIL
PRODUCT_URL = "https://shop.example/p/tyre-gauge-123?colour=red"
PRODUCT = {
    "headings": ["Pocket Tyre Gauge", "Details"],
    "controls": [{"tag": "button", "text": "Add to cart", "xpath": "/html[1]/body[1]/button[1]"}],
}
SAID = "Unfortunately, we are unable to deliver to this address, please try another address."
CHECKOUT = {"page_errors": [SAID], "controls": [{"tag": "button", "text": "Remove"}]}


@pytest.mark.parametrize(
    "text",
    [SAID, "Your order cannot be shipped to the selected address", "This item is not available for delivery"],
)
def test_the_page_wording_matches(text: str) -> None:
    assert NOT_DELIVERABLE.search(text)


@pytest.mark.parametrize("text", ["Unable to load delivery options", "We deliver to this address in 2-3 days"])
def test_other_wording_does_not(text: str) -> None:
    assert not NOT_DELIVERABLE.search(text)


def _seen() -> Undeliverable:
    items = Undeliverable()
    items.see(PRODUCT, PRODUCT_URL, PRODUCT_URL)
    items.see(CHECKOUT, "https://shop.example/checkout", PRODUCT_URL)
    return items


def _refusal(items: Undeliverable, instruction: str, dom: dict[str, Any], url: str) -> str | None:
    return items.refusal(instruction, SimpleNamespace(description=""), dom, url, RETAIL)


def test_the_item_is_remembered_by_name_and_url() -> None:
    items = _seen()
    assert list(items.items.values()) == ["Pocket Tyre Gauge"]
    assert "shop.example/p/tyre-gauge-123" in items.items


def test_entering_the_address_again_is_refused() -> None:
    message = _refusal(_seen(), "Type %street_address% into the 'Street address' field", CHECKOUT,
                       "https://shop.example/checkout")  # fmt: skip
    assert message and "'Pocket Tyre Gauge'" in message and "remove it and choose a different kind of product" in message
    assert "priced over about $10" in message


def test_choosing_the_delivery_method_again_is_refused() -> None:
    message = _refusal(_seen(), "Click the 'Home Delivery' option", CHECKOUT, "https://shop.example/checkout")
    assert message and "same address or delivery method" in message


def test_adding_the_same_item_again_is_refused() -> None:
    message = _refusal(_seen(), "Click the 'Add to cart' button", PRODUCT, "https://shop.example/p/tyre-gauge-123")
    assert message and "adding it again" in message


@pytest.mark.parametrize(
    ("instruction", "dom", "url"),
    [
        ("Click the 'Remove' button", CHECKOUT, "https://shop.example/checkout"),
        ("Click the 'Add to cart' button", {**PRODUCT, "headings": ["Car Battery 70Ah"]}, "https://shop.example/p/battery"),
        ("Type %street_address% into the 'Street address' field", {}, "https://shop.example/checkout"),
    ],
)  # fmt: skip
def test_removing_it_a_different_product_or_a_page_now_deliverable_are_not(
    instruction: str, dom: dict[str, Any], url: str
) -> None:
    assert _refusal(_seen(), instruction, dom, url) is None


def test_nothing_is_refused_before_the_page_says_so_or_off_retail() -> None:
    fresh = Undeliverable()
    fresh.see(PRODUCT, PRODUCT_URL, PRODUCT_URL)
    assert _refusal(fresh, "Click the 'Home Delivery' option", CHECKOUT, "https://shop.example/checkout") is None
    assert _seen().refusal("Click the 'Home Delivery' option", None, CHECKOUT, "https://shop.example/checkout",
                           SiteArchetype.DATE_BOOKING) is None  # fmt: skip


def test_the_prompt_says_to_change_the_item() -> None:
    context: dict[str, Any] = {"archetype": RETAIL, "persona": {}, "undeliverable": _seen()}
    text = _form_state_text(Observation(url="https://shop.example/cart", dom={}), context)
    assert "- Not deliverable:" in text and "'Pocket Tyre Gauge'" in text and "small cheap items" in text
    assert "Not deliverable" not in _form_state_text(Observation(url="https://shop.example/cart", dom={}),
                                                     {"archetype": RETAIL, "persona": {}})  # fmt: skip
