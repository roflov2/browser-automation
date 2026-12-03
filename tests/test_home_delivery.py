"""Home delivery on a retail order: a step that chooses click and collect, store pickup or a collection point is
refused with the page's delivery option named, and the form state says which delivery method to choose."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from stagehand._generated.models import Action

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import ActOutcome, Observation, SelfExplainedRefusal
from checkout_navigator.engine.classifier import (
    _decision_prompt,
    collection_choice,
    collection_refusal,
    delivery_method_line,
    delivery_options,
)

RETAIL = SiteArchetype.CATALOG_RETAIL


def target(description: str, method: str = "click", arguments: list[str] | None = None) -> Action:
    return Action(selector="xpath=//button[1]", description=description, method=method, arguments=arguments or [])


@pytest.mark.parametrize(
    ("instruction", "described"),
    [
        ("Click the 'Free Click & Collect' button.", ""),
        ("Click the radio button option to select 'Pickup option' for order fulfillment.", ""),
        ("Click the 'Deliver my items to a collection point' button", ""),
        ("Click the 'Click and Collect' tab", ""),
        ("Click 'Pick up in store'", ""),
        ("Click the 'Select a store' link", ""),
        ("Click 'Reserve & Collect'", ""),
        ("Click the first fulfilment option", "Click & Collect at Sydney City option"),
        ("Click the button to select delivering items to a collection point", ""),
    ],
)
def test_a_collect_choice_is_found(instruction: str, described: str) -> None:
    assert collection_choice(instruction, target(described) if described else None) is not None


def test_a_dropdown_choice_of_collect_is_found() -> None:
    dropdown = target("Fulfilment method dropdown", "selectOptionFromDropdown", ["Click & Collect"])
    assert collection_choice("Select 'Click & Collect' in the 'Fulfilment method' dropdown", dropdown)
    assert collection_choice("Choose the cheapest fulfilment method", dropdown)


@pytest.mark.parametrize(
    ("instruction", "described"),
    [
        ("Click the 'Delivery' option", ""),
        ("Click 'Delivery' instead of 'Click & Collect'", ""),
        ("Click the 'Delivery to 2615' tab, not 'Click & Collect at Sydney City'", ""),
        ("Click the 'Button to decline Free Click & Collect'", ""),
        ("Close the 'Free Click & Collect' overlay", ""),
        ("Type %address% into the 'Delivery or pickup address' field", ""),
        ("Click the 'Delivery' card", "Delivery card, an alternative to Click & Collect"),
        ("Click 'Proceed to Delivery Options'", ""),
    ],
)
def test_other_steps_choose_no_collect(instruction: str, described: str) -> None:
    assert collection_choice(instruction, target(described) if described else None) is None


MYER = {
    "controls": [
        {"tag": "a", "text": "Free Click & Collect", "label": ""},  # the promo bar's link
        {"tag": "button", "text": "Delivery to 2615 All items available", "label": ""},
        {"tag": "button", "text": "Click & Collect at Sydney City All items available", "label": ""},
        {"tag": "button", "text": "Proceed to Delivery Options", "label": ""},
        {"tag": "button", "text": "Black Friday: free delivery", "label": ""},
    ]
}
RADIOS = {
    "controls": [
        {"tag": "input", "type": "radio", "label": "Click & Collect", "option": "Click & Collect", "choice": True,
         "checked": True},
        {"tag": "input", "type": "radio", "label": "Standard delivery", "option": "Standard delivery", "choice": True},
        {"tag": "button", "text": "Home delivery", "label": ""},
        {"tag": "input", "type": "radio", "label": "Express", "option": "Express shipping", "choice": True,
         "disabled": True},
    ]
}  # fmt: skip


def test_delivery_options_skip_links_steps_and_promos() -> None:
    assert delivery_options(MYER) == (
        ["Delivery to 2615 All items available"],
        ["Click & Collect at Sydney City All items available"],
    )
    assert delivery_options(RADIOS) == (["Standard delivery", "Home delivery"], ["Click & Collect"])


def test_the_delivery_method_line() -> None:
    assert delivery_method_line(MYER, RETAIL) == (
        "- Delivery method: choose 'Delivery to 2615 All items available' (home delivery) if it is not selected yet; "
        "never 'Click & Collect at Sydney City All items available'"
    )
    assert delivery_method_line(RADIOS, SiteArchetype.LOCATION_DELIVERY) == (
        "- Delivery method: 'Click & Collect' is selected; switch to 'Standard delivery' (home delivery only, never "
        "collect)"
    )
    chosen = {"controls": [{**c, "checked": c.get("option") == "Standard delivery"} for c in RADIOS["controls"]]}
    assert delivery_method_line(chosen, RETAIL) == (
        "- Delivery method: 'Standard delivery' is selected (keep it; never 'Click & Collect')"
    )
    assert delivery_method_line(MYER, SiteArchetype.EVENT_TICKETING) == ""
    assert delivery_method_line({"controls": MYER["controls"][1:2]}, RETAIL) == ""  # no collect option on the page


def test_the_line_reaches_the_decision_prompt() -> None:
    observed = Observation(dom=MYER, url="https://shop.example/checkout")
    context = {**NavigatorConfig().context(), "archetype": RETAIL}
    prompt = _decision_prompt(observed, [], context)
    assert "- Delivery method: choose 'Delivery to 2615 All items available'" in prompt
    assert "(nothing required, disabled or selected was found)" not in prompt
    assert "Delivery method" not in _decision_prompt(observed, [], {**context, "archetype": None})


def test_the_refusal_names_the_delivery_option() -> None:
    assert collection_refusal("Click the 'Free Click & Collect' button", None, MYER, RETAIL) == (
        "home delivery only: 'Free Click & Collect' is click and collect / store pickup. Choose the home delivery "
        "option ('Delivery to 2615 All items available') instead (Delivery, Home delivery, Ship to my address, "
        "Standard delivery) and never pick a store"
    )
    assert collection_refusal("Click 'Pick up in store'", None, {}, RETAIL) == (
        "home delivery only: 'Pick up in store' is click and collect / store pickup. Choose the home delivery option "
        "instead (Delivery, Home delivery, Ship to my address, Standard delivery) and never pick a store"
    )
    for archetype in (SiteArchetype.EVENT_TICKETING, SiteArchetype.DATE_BOOKING, None):
        assert collection_refusal("Click 'Collect from the box office'", None, {}, archetype) is None
        assert collection_refusal("Click 'Pick up at the venue'", None, {}, archetype) is None


def run(instruction: str, monkeypatch: pytest.MonkeyPatch, archetype: Any = RETAIL) -> list[str]:
    acted: list[str] = []

    async def fake_act(_stagehand: Any, _page: Any, text: str, **_kwargs: Any) -> ActOutcome:
        acted.append(text)
        return ActOutcome(True, "clicked")

    monkeypatch.setattr(navigator, "cdp_act", fake_act)
    context = {**NavigatorConfig().context(), "archetype": archetype}
    decision = navigator.NextAction(instruction=instruction)
    asyncio.run(navigator.do_step(None, None, decision, context, Observation(dom=MYER)))
    return acted


def test_do_step_refuses_collect_and_lets_delivery_through(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SelfExplainedRefusal, match=r"^home delivery only: 'Free Click & Collect'"):
        run("Click the 'Free Click & Collect' button", monkeypatch)
    assert run("Click the 'Delivery to 2615' tab", monkeypatch) == ["Click the 'Delivery to 2615' tab"]
    assert run("Click 'Pick up at the venue'", monkeypatch, SiteArchetype.EVENT_TICKETING)


def test_no_delivery_method_line_on_a_product_page() -> None:
    """City Beach: the product page's 'Delivery options' / 'Click & Collect' widget drew the model away from 'Add to
    cart'. The delivery method is a bag / checkout matter."""
    from checkout_navigator.engine.archetype import SiteArchetype  # noqa: PLC0415
    from checkout_navigator.engine.cdp_guard import Observation  # noqa: PLC0415
    from checkout_navigator.engine.classifier import _form_state_text  # noqa: PLC0415

    choices = [{"tag": "button", "text": "Click & Collect", "choice": True, "checked": True, "group": "Delivery"},
               {"tag": "button", "text": "Delivery", "choice": True, "group": "Delivery"}]  # fmt: skip
    context = {"archetype": SiteArchetype.CATALOG_RETAIL, "persona": {}}
    product = Observation(dom={"controls": [*choices, {"tag": "button", "text": "Add to cart"}]},
                          url="https://shop.example/p/tee")  # fmt: skip
    cart = Observation(dom={"controls": choices}, url="https://shop.example/cart")
    assert "Delivery method" not in _form_state_text(product, context)
    assert "Delivery method" in _form_state_text(cart, context)


def test_the_item_is_not_removed_while_home_delivery_is_offered() -> None:
    """A delivery tab that reset the page was read as 'collect-only': remove, re-add, remove, to the step limit."""
    from checkout_navigator.engine.classifier import removal_refusal  # noqa: PLC0415

    cart = {"controls": [{"tag": "a", "text": "Click & Collect Free"}, {"tag": "a", "text": "Delivery"},
                         {"tag": "button", "text": "Remove"}, {"tag": "a", "text": "Shipping & Delivery Terms"}]}  # fmt: skip
    refusal = removal_refusal("Click the 'Remove' option for the item, since it is collect-only", None, cart, RETAIL)
    assert refusal is not None and "'Delivery'" in refusal
    assert removal_refusal("Click 'Checkout Securely'", None, cart, RETAIL) is None
    assert removal_refusal("Click the 'Remove' button", None, cart, SiteArchetype.DATE_BOOKING) is None
    only_collect = {
        "controls": [{"tag": "a", "text": "Click & Collect Free"}, {"tag": "a", "text": "Shipping & Delivery Terms"}]
    }
    assert removal_refusal("Click the 'Remove' button", None, only_collect, RETAIL) is None
    shut = {"controls": [{"tag": "input", "type": "radio", "label": "Delivery Unavailable", "unavailable": "disabled"},
                         {"tag": "input", "type": "radio", "label": "Click and Collect"}]}  # fmt: skip
    assert removal_refusal("Click the 'Remove' button", None, shut, RETAIL) is None
    told = {
        **cart,
        "page_errors": [
            "Some items are not available for delivery. Please remove them below or select Click & Collect."
        ],
    }
    assert removal_refusal("Click the 'REMOVE' button", None, told, RETAIL) is None  # the page asks for it
