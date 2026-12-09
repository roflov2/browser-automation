"""An add to cart that took is not made again, and the quantity stays at 1 (navigator.CartAdds)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.navigator import CartAdds

PRODUCT_URL = "https://shop.example/p/quilt-cover?size=queen"
ADD = "Click the 'Add to Cart' button"


def _header(count: int) -> dict[str, Any]:
    return {"tag": "a", "text": f"Cart {count}", "region": "nav", "xpath": "/html[1]/body[1]/header[1]/a[1]"}


def _product(count: int, errors: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"headings": ["Linen Quilt Cover"], "page_errors": list(errors),
            "controls": [_header(count), {"tag": "button", "text": "Add to Cart"}]}  # fmt: skip


def _added_silently() -> CartAdds:
    """An add whose page showed nothing but the header's count going up."""
    adds = CartAdds()
    adds.see(_product(0), PRODUCT_URL, PRODUCT_URL)
    adds.clicked(NextAction(instruction=ADD), PRODUCT_URL)
    adds.see(_product(1), PRODUCT_URL, PRODUCT_URL)
    return adds


def test_an_add_that_raised_the_count_is_remembered() -> None:
    adds = _added_silently()
    assert adds.url == "shop.example/p/quilt-cover" and adds.count == 1


def test_another_add_on_that_product_page_is_refused_even_in_another_size() -> None:
    message = _added_silently().refusal(ADD, None, _product(1), "https://shop.example/p/quilt-cover?size=king", False)
    assert message and "already in the bag" in message and "the cart shows 1" in message


def test_an_add_the_page_says_failed_may_be_made_again() -> None:
    dom = _product(1, ("Sorry, we could not add this item. Please try again.",))
    assert _added_silently().refusal(ADD, None, dom, PRODUCT_URL, False) is None


def test_an_add_that_did_not_take_is_not_remembered() -> None:
    adds = CartAdds()
    adds.see(_product(0), PRODUCT_URL, PRODUCT_URL)
    adds.clicked(NextAction(instruction=ADD), PRODUCT_URL)
    adds.see(_product(0), PRODUCT_URL, PRODUCT_URL)
    assert adds.refusal(ADD, None, _product(0), PRODUCT_URL, False) is None


def test_any_add_is_refused_once_at_checkout() -> None:
    adds = _added_silently()
    checkout = {"controls": [_header(1), {"tag": "input", "type": "email", "label": "Email", "required": True}]}
    adds.see(checkout, "https://shop.example/checkout", PRODUCT_URL)
    message = adds.refusal(ADD, None, _product(1), "https://shop.example/p/hand-warmers", False)
    # Off the checkout the refusal sends the run to the bag (Phase 6 #5); on it, to the checkout's next field.
    assert message and "already in the bag" in message and "Open the cart" in message
    message = adds.refusal(ADD, None, checkout, "https://shop.example/checkout", False)
    assert message and "reached checkout" in message


def test_an_emptied_cart_forgets_the_add() -> None:
    adds = _added_silently()
    adds.see({"controls": [_header(0)]}, "https://shop.example/cart", PRODUCT_URL)
    assert adds.refusal(ADD, None, _product(0), PRODUCT_URL, False) is None


@pytest.mark.parametrize(
    "instruction",
    ["Select '2' from the 'Quantity' dropdown", "Type '3' into the 'Qty' field", "Click the '+' button",
     "Click the 'Increase quantity' button"],
)  # fmt: skip
def test_a_quantity_the_task_did_not_ask_for_is_refused(instruction: str) -> None:
    message = CartAdds().refusal(instruction, None, {}, PRODUCT_URL, False)
    assert message and "leave the quantity at 1" in message


@pytest.mark.parametrize(
    "instruction",
    ["Select '1' from the 'Quantity' dropdown", "Click the 'Decrease quantity' button", "Click the '2' size button"],
)
def test_quantity_one_a_decrease_or_a_size_is_not(instruction: str) -> None:
    assert CartAdds().refusal(instruction, None, {}, PRODUCT_URL, False) is None


def test_the_delivery_minimum_may_still_raise_it() -> None:
    assert CartAdds().refusal("Click the '+' button", None, {}, PRODUCT_URL, True) is None
    context = {"archetype": SiteArchetype.CATALOG_RETAIL, "persona": {}, "delivery_minimum": "Spend $8 more"}
    target = SimpleNamespace(description="'+' button", method="click", selector="xpath=/html[1]/body[1]/button[2]")
    navigator.refuse_step("Click the '+' button", target, Observation(), context)


def test_do_step_refuses_on_retail_only() -> None:
    adds = _added_silently()
    observed = Observation(url=PRODUCT_URL, dom=_product(1))
    retail = {"archetype": SiteArchetype.CATALOG_RETAIL, "persona": {}, "cart_adds": adds}
    with pytest.raises(SelfExplainedRefusal, match="already in the bag"):
        asyncio.run(navigator.do_step(None, None, NextAction(instruction=ADD), retail, observed))
    other = {**retail, "archetype": SiteArchetype.DATE_BOOKING}
    navigator.refuse_step(ADD, None, observed, other)
