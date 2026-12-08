"""On a checkout: its item links are not followed, a store finder is not a field to fill, and a numbered section
heading is opened, not typed into (16)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.classifier import form_blockers, form_gaps
from checkout_navigator.engine.navigator import refuse_leaving_checkout, refuse_typing_into_heading

RETAIL = SiteArchetype.CATALOG_RETAIL
CHECKOUT = "https://shop.example/checkout/single"
SUMMARY = [
    {"tag": "a", "text": "Hand Warmers 2 Pack $19.99", "href": "/p/hand-warmers-2-pack/123456",
     "xpath": "/html[1]/body[1]/aside[1]/a[1]"},
    {"tag": "a", "text": "HOME DELIVERY Standard Delivery 1 item", "href": "/kitchen/mug-white",
     "xpath": "/html[1]/body[1]/aside[1]/a[2]"},
    {"tag": "a", "text": "Edit bag", "href": "/cart", "xpath": "/html[1]/body[1]/aside[1]/a[3]"},
    {"tag": "a", "text": "Terms of sale", "href": "/terms", "xpath": "/html[1]/body[1]/footer[1]/a[1]"},
    {"tag": "input", "type": "email", "label": "Email", "required": True, "value": "x@example.test",
     "xpath": "/html[1]/body[1]/main[1]/input[1]"},
]  # fmt: skip


def _click(label: str, url: str = CHECKOUT) -> None:
    refuse_leaving_checkout(f"Click the '{label}' link", None, Observation(dom={"controls": SUMMARY}, url=url), RETAIL)


@pytest.mark.parametrize("label", ["Hand Warmers 2 Pack $19.99", "HOME DELIVERY Standard Delivery 1 item"])
def test_an_item_link_in_the_order_summary_is_refused(label: str) -> None:
    with pytest.raises(SelfExplainedRefusal, match="leaves the checkout for the product page"):
        _click(label)


@pytest.mark.parametrize("label", ["Edit bag", "Terms of sale"])
def test_the_bag_and_other_links_are_left_to_the_other_guards(label: str) -> None:
    _click(label)


def test_off_checkout_or_off_retail_it_is_not() -> None:
    _click("Hand Warmers 2 Pack $19.99", url="https://shop.example/c/outdoor")
    observed = Observation(dom={"controls": SUMMARY}, url=CHECKOUT)
    refuse_leaving_checkout("Click the 'Hand Warmers 2 Pack $19.99' link", None, observed, SiteArchetype.DATE_BOOKING)


STORE_FINDER = {"tag": "input", "type": "text", "label": "Find stores near you", "required": True, "value": ""}
PICKUP = {"tag": "input", "type": "text", "label": "Enter a pickup location", "value": ""}
NEXT = {"tag": "button", "text": "Continue", "disabled": True}


def test_a_store_finder_is_not_an_empty_field_or_a_blocker() -> None:
    gaps = form_gaps([STORE_FINDER, PICKUP, NEXT])
    assert not gaps.empty_required and not gaps.empty_fields
    assert not any("stores" in b or "pickup" in b for b in form_blockers({"controls": [STORE_FINDER, PICKUP, NEXT]}))


def test_an_address_field_still_is() -> None:
    postcode: dict[str, Any] = {"tag": "input", "type": "text", "label": "Postcode", "required": True, "value": ""}
    assert form_gaps([postcode, NEXT]).empty_required == [postcode]


def test_typing_into_a_numbered_section_heading_is_refused() -> None:
    target = SimpleNamespace(description="'2. DELIVERY & COLLECTION' textbox", method="fill")
    with pytest.raises(SelfExplainedRefusal, match="section heading, not a field: click that section to open it"):
        refuse_typing_into_heading("Type %address% into the '2. DELIVERY & COLLECTION' field", target, RETAIL)
    with pytest.raises(SelfExplainedRefusal, match="section heading"):
        refuse_typing_into_heading("Type %address% into the '2. DELIVERY & COLLECTION' field", None, RETAIL)


@pytest.mark.parametrize("field", ["Address line 1", "2nd address line", "Unit 2"])
def test_a_real_field_is_not(field: str) -> None:
    refuse_typing_into_heading(f"Type %address% into the '{field}' field", None, RETAIL)
