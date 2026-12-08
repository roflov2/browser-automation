"""An order under the site's delivery minimum: more of the item, never collection (cdp_guard scan + classifier)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import scan_dom
from checkout_navigator.engine.classifier import delivery_minimum_line

IKEA = """<!doctype html><html><body><h2>Shop for $15 or more to qualify for delivery</h2>
<p>Spend $8.01 more to qualify for delivery</p><a href="#bag">Go to shopping bag</a><button>Continue</button></body></html>"""
FREE_NUDGE = """<!doctype html><html><body><p>Spend $87.00 more to get FREE standard delivery</p>
<button>Proceed to Delivery Options</button></body></html>"""


SHIPPABLE = """<!doctype html><html><body><div role="alert">Your order must include $20 or more of shippable items.
</div><button>Continue</button></body></html>"""
MINIMUM_ORDER = """<!doctype html><html><body><p class="banner">Minimum order of $15. Add more to continue.</p>
<button>Checkout</button></body></html>"""
FREE_OVER = """<!doctype html><html><body><p>Minimum order $50 for free delivery</p><button>Checkout</button></body></html>"""


@needs_chrome
@pytest.mark.parametrize(
    ("html", "said"),
    [(IKEA, "Shop for $15 or more to qualify for delivery"), (FREE_NUDGE, None),
     (SHIPPABLE, "order must include $20 or more of shippable items"), (MINIMUM_ORDER, "Minimum order of $15"),
     (FREE_OVER, None)],
)  # fmt: skip
def test_the_scan_reads_a_delivery_minimum_but_not_a_free_delivery_nudge(tmp_path: Path, html: str, said: Any) -> None:
    async def check(page: Any) -> Any:
        return (await scan_dom(page)).get("delivery_minimum")

    assert on_page(html, tmp_path, check) == said


def test_the_retail_line_says_raise_the_quantity() -> None:
    dom = {"delivery_minimum": "Spend $8.01 more to qualify for delivery"}
    line = delivery_minimum_line(dom, SiteArchetype.CATALOG_RETAIL)
    assert "Raise the quantity" in line and "never switch to collection" in line
    assert delivery_minimum_line(dom, SiteArchetype.DATE_BOOKING) == ""
    assert delivery_minimum_line({}, SiteArchetype.CATALOG_RETAIL) == ""


def test_a_minimum_seen_at_checkout_is_repeated_on_the_bag_page() -> None:
    """The minimum shows only at checkout; back in the bag, where the quantity is raised, it must still be said."""
    from checkout_navigator.engine.cdp_guard import Observation  # noqa: PLC0415
    from checkout_navigator.engine.classifier import _form_state_text  # noqa: PLC0415

    context: dict[str, Any] = {"archetype": SiteArchetype.CATALOG_RETAIL, "persona": {}}
    checkout = Observation(
        url="https://shop.example/checkout", dom={"delivery_minimum": "Shop for $15 or more to qualify for delivery"}
    )
    bag = Observation(
        url="https://shop.example/cart", dom={"controls": [{"tag": "button", "text": "Continue to check-out"}]}
    )
    assert "the page says" in _form_state_text(checkout, context)
    line = _form_state_text(bag, context)
    assert "checkout said 'Shop for $15 or more" in line and "raise this item's quantity" in line
    fresh: dict[str, Any] = {"archetype": SiteArchetype.CATALOG_RETAIL, "persona": {}}
    assert "Delivery minimum" not in _form_state_text(bag, fresh)


def test_a_location_prompt_with_no_field_names_the_control_that_opens_one() -> None:
    """Priceline: 'Please enter your postcode to check stock availability' with only 'Change location' on the page."""
    from checkout_navigator.engine.classifier import location_way_line  # noqa: PLC0415

    dom: dict[str, Any] = {
        "page_errors": ["Please enter your postcode to check stock availability"],
        "controls": [{"tag": "a", "text": "Continue Shopping"}, {"tag": "a", "text": "Change location"},
                     {"tag": "button", "text": "Checkout", "disabled": True}],
    }  # fmt: skip
    assert "click 'Change location'" in location_way_line(dom)
    with_field = {**dom, "controls": [*dom["controls"], {"tag": "input", "label": "Postcode"}]}
    assert location_way_line(with_field) == ""
    assert location_way_line({**dom, "page_errors": ["Something went wrong"]}) == ""


def test_unavailable_home_delivery_means_a_different_product() -> None:
    """Mecca: 'Delivery Unavailable' beside a chosen 'Click and Collect' for a store-only product; the run reported a
    block instead of choosing another product."""
    from checkout_navigator.engine.classifier import delivery_method_line  # noqa: PLC0415

    radio = {"tag": "input", "type": "radio", "choice": True, "group": "How would you like to receive your order?"}
    dom = {"controls": [{**radio, "option": "Delivery Unavailable", "disabled": True},
                        {**radio, "option": "Click and Collect", "checked": True},
                        {**radio, "option": "Collection Point Unavailable", "disabled": True}]}  # fmt: skip
    line = delivery_method_line(dom, SiteArchetype.CATALOG_RETAIL)
    assert "'Delivery Unavailable' is unavailable" in line and "different product" in line
    available = {"controls": [{**radio, "option": "Delivery"}, {**radio, "option": "Click and Collect"}]}
    assert "different product" not in delivery_method_line(available, SiteArchetype.CATALOG_RETAIL)


def test_the_chosen_delivery_method_is_not_unavailable() -> None:
    """Supercheap: the chosen 'Express Shipping' is drawn as a disabled radio; the run was told the item was
    collect-only and removed it three times."""
    from checkout_navigator.engine.classifier import delivery_method_line  # noqa: PLC0415

    radio = {"tag": "input", "type": "radio", "choice": True, "group": "shipping method"}
    dom = {"controls": [{**radio, "option": "Express Shipping", "checked": True, "disabled": True},
                        {**radio, "option": "Click & Collect Free"}]}  # fmt: skip
    assert "different product" not in delivery_method_line(dom, SiteArchetype.CATALOG_RETAIL)


def test_a_delivery_method_button_unavailable_to_the_area_means_a_different_product() -> None:
    """A bag's delivery-method dialog draws each method as a button; the only home delivery one reads 'Unfortunately
    delivery unavailable to your area'. The form state told the model to choose it, and it retyped the postcode for
    20 steps instead of swapping the item."""
    from checkout_navigator.engine.classifier import delivery_method_line  # noqa: PLC0415

    dom = {"controls": [
        {"tag": "button", "text": "Standard — Unfortunately delivery unavailable to your area", "in_dialog": True},
        {"tag": "button", "text": "Click & collect at: Set store", "in_dialog": True},
        {"tag": "button", "text": "Close", "in_dialog": True}]}  # fmt: skip
    line = delivery_method_line(dom, SiteArchetype.CATALOG_RETAIL)
    assert "is unavailable for this bag" in line and "different product" in line
    open_dom = {"controls": [{"tag": "button", "text": "Standard — Ready for delivery in 2 - 4 days* $89"},
                             {"tag": "button", "text": "Click & collect at: Set store"}]}  # fmt: skip
    assert "different product" not in delivery_method_line(open_dom, SiteArchetype.CATALOG_RETAIL)


def test_a_greyed_out_checkout_step_tab_is_not_unavailable_delivery() -> None:
    """Sephora: '2. DELIVERY OPTIONS' is a step tab not reached yet; with no collection choice open it says nothing."""
    from checkout_navigator.engine.classifier import delivery_method_line  # noqa: PLC0415

    tab = {"tag": "button", "role": "tab", "choice": True, "group": "checkout steps"}
    dom = {"controls": [{**tab, "option": "1. SIGN IN / REGISTER", "checked": True},
                        {**tab, "option": "2. DELIVERY OPTIONS", "disabled": True}]}  # fmt: skip
    assert "different product" not in delivery_method_line(dom, SiteArchetype.CATALOG_RETAIL)


SPEND_BUTTON = """<!doctype html><html><body><h1>Shopping bag</h1><p>Subtotal $6.50</p>
<button>Delivery to 2615 Available when you spend $8.50 $ 8.50 or more</button><button>Continue to check-out</button>
</body></html>"""


@needs_chrome
def test_available_when_you_spend_is_a_minimum_and_the_subtotal_is_read(tmp_path: Path) -> None:
    dom = on_page(SPEND_BUTTON, tmp_path, scan_dom)
    assert "spend $8.50" in str(dom.get("delivery_minimum"))
    assert dom.get("subtotal") == "6.50"


@pytest.mark.parametrize(
    ("said", "subtotal", "count"),
    [("Shop for $15 or more to qualify for delivery", "6.50", "3"),
     ("Spend $8.01 more to qualify for delivery", "6.99", "3"),
     ("Available when you spend $8.50 $ 8.50 or more", "6.50", "2")],
)  # fmt: skip
def test_the_line_names_the_smallest_quantity_that_qualifies(said: str, subtotal: str, count: str) -> None:
    line = delivery_minimum_line({"delivery_minimum": said, "subtotal": subtotal}, SiteArchetype.CATALOG_RETAIL)
    assert f"quantity of {count}" in line
    assert "not another product" in line
