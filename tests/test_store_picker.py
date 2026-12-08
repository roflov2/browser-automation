"""Home delivery only, with one exception (17): a product page's add to cart opened a store / location picker
before anything is in the cart. Typing %postcode% and choosing the first store sets the store for stock checks; every
other store choice stays refused."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.classifier import STORE_FOR_STOCK_LINE, _form_state_text
from checkout_navigator.engine.navigator import refuse_step, store_picker_for_stock

PRODUCT = "https://shop.example/p/linen-cushion-cover/40112"
DIALOG = {"in_dialog": True, "in_view": True}
PAGE = [
    {"tag": "h1", "text": "Linen Cushion Cover"},
    {"tag": "button", "text": "Add to cart", "xpath": "/html[1]/body[1]/main[1]/button[1]"},
]
PICKER = [
    {"tag": "input", "type": "text", "label": "Enter postcode or suburb", "value": "",
     "xpath": "/html[1]/body[1]/div[2]/input[1]", **DIALOG},
    {"tag": "button", "text": "Select store", "xpath": "/html[1]/body[1]/div[2]/ul[1]/li[1]/button[1]", **DIALOG},
    {"tag": "button", "text": "Select store", "xpath": "/html[1]/body[1]/div[2]/ul[1]/li[2]/button[1]", **DIALOG},
    {"tag": "button", "text": "Close", "xpath": "/html[1]/body[1]/div[2]/button[1]", **DIALOG},
]  # fmt: skip
ADD = "step 3: click the 'Add to cart' button -> ok"
TYPED = "step 4: type '%postcode%' into the 'Enter postcode or suburb' field -> ok"


def _observed(controls: list[dict[str, Any]] | None = None, url: str = PRODUCT, **dom: Any) -> Observation:
    return Observation(dom={"controls": [*PAGE, *PICKER] if controls is None else controls, **dom}, url=url)


def _context(steps: list[str], observed: Observation, archetype: Any = SiteArchetype.CATALOG_RETAIL) -> dict[str, Any]:
    context: dict[str, Any] = {"archetype": archetype, "recent_steps": steps, "persona": {"postcode": "2600"}}
    context["store_picker_for_stock"] = store_picker_for_stock(observed, context)
    return context


def _target(xpath: str) -> SimpleNamespace:
    return SimpleNamespace(description="'Select store' button", selector=f"xpath={xpath}", method="click")


FIRST = PICKER[1]["xpath"]
SECOND = PICKER[2]["xpath"]


def test_after_add_to_cart_the_first_store_can_be_chosen() -> None:
    observed = _observed()
    context = _context([ADD, TYPED], observed)
    assert context["store_picker_for_stock"]
    refuse_step("Click the 'Select store' button", _target(FIRST), observed, context)
    assert STORE_FOR_STOCK_LINE in _form_state_text(observed, context)
    assert "stock checks only; still choose home delivery in the cart and checkout" in STORE_FOR_STOCK_LINE


def test_typing_the_postcode_is_allowed() -> None:
    observed = _observed()
    context = _context([ADD], observed)
    target = SimpleNamespace(description="'Enter postcode or suburb' field", selector=f"xpath={PICKER[0]['xpath']}",
                             method="fill")
    refuse_step("Type '%postcode%' into the 'Enter postcode or suburb' field", target, observed, context)


def test_a_check_availability_click_counts_as_the_add() -> None:
    observed = _observed()
    assert _context(["step 2: click 'Check availability' -> ok", TYPED], observed)["store_picker_for_stock"]


def test_the_second_store_stays_refused() -> None:
    observed = _observed()
    context = _context([ADD, TYPED], observed)
    with pytest.raises(SelfExplainedRefusal, match="home delivery only"):
        refuse_step("Click the 'Select store' button", _target(SECOND), observed, context)


@pytest.mark.parametrize(
    ("steps", "controls", "url", "dom", "archetype"),
    [
        # The previous step was not the add / availability click.
        (["step 3: click 'Find a store' -> ok"], None, PRODUCT, {}, SiteArchetype.CATALOG_RETAIL),
        (["step 3: click the 'Add to cart' button -> ok", "step 4: click 'Size guide' -> ok"], None, PRODUCT, {},
         SiteArchetype.CATALOG_RETAIL),
        # Not a product page: the cart.
        ([ADD], [*PAGE[:1], *PICKER], "https://shop.example/cart", {}, SiteArchetype.CATALOG_RETAIL),
        # Something is in the cart.
        ([ADD], [{"tag": "a", "text": "Cart (1)", "xpath": "/html[1]/body[1]/header[1]/a[1]"}, *PAGE, *PICKER],
         PRODUCT, {}, SiteArchetype.CATALOG_RETAIL),
        # No open store / location picker: the dialog is a size chart.
        ([ADD], [*PAGE, {"tag": "button", "text": "Select store", "xpath": "/html[1]/body[1]/div[3]/button[1]"},
                 {"tag": "button", "text": "Close size chart", "xpath": "/html[1]/body[1]/div[2]/button[1]",
                  **DIALOG}], PRODUCT, {}, SiteArchetype.CATALOG_RETAIL),
    ],
)  # fmt: skip
def test_otherwise_choosing_a_store_is_refused(
    steps: list[str], controls: list[dict[str, Any]] | None, url: str, dom: dict[str, Any], archetype: Any
) -> None:
    observed = _observed(controls, url, **dom)
    context = _context(steps, observed, archetype)
    assert not context["store_picker_for_stock"]
    assert STORE_FOR_STOCK_LINE not in _form_state_text(observed, context)
    target = _target(FIRST)
    with pytest.raises(SelfExplainedRefusal, match="home delivery only"):
        refuse_step("Click the 'Select store' button", target, observed, context)


@pytest.mark.parametrize("label", ["Click & Collect", "Pick up in store", "Change store"])
def test_collection_and_other_store_steps_stay_refused_inside_the_exception(label: str) -> None:
    observed = _observed([*PAGE, *PICKER, {"tag": "button", "text": label, "xpath": "/html[1]/body[1]/div[2]/a[1]",
                                           **DIALOG}])  # fmt: skip
    context = _context([ADD, TYPED], observed)
    assert context["store_picker_for_stock"]
    target = SimpleNamespace(description=f"'{label}' button", selector="xpath=/html[1]/body[1]/div[2]/a[1]",
                             method="click")
    with pytest.raises(SelfExplainedRefusal, match="home delivery only"):
        refuse_step(f"Click the '{label}' button", target, observed, context)


def test_closing_the_picker_after_the_add_is_still_refused() -> None:
    observed = _observed()
    observed.actions = [SimpleNamespace(description="'Enter postcode or suburb' field (empty)", method="fill")]
    context = _context([ADD], observed)
    context["last_step"] = ADD
    target = SimpleNamespace(description="'Close' button", selector=f"xpath={PICKER[3]['xpath']}", method="click")
    with pytest.raises(SelfExplainedRefusal):
        refuse_step("Click the 'Close' button", target, observed, context)


def test_off_retail_nothing_changes() -> None:
    observed = _observed()
    assert not _context([ADD], observed, None)["store_picker_for_stock"]
