"""A location panel opened by 'Add to cart' is the next step, not a popup to close.

- 'Add to cart' opened 'Enter your postcode for delivery and availability' (a suburb search, Save, Close). The model
  closed it and pressed 'Add to cart' again 13 times; nothing went into the cart.
- 'Add to Cart' opened a drawer 'Set your shopping method to ...' with 'Enter your suburb or postcode' and
  'Close Drawer', which the scan did not read as a dialog. The model closed it and added again 13 times.
"""

from __future__ import annotations

from typing import Any

import pytest
from stagehand._generated.models import Action

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.navigator import refuse_closing_location_panel

ADDED = "step 3: Click the 'Add to cart' button for 'Candy Canes 10 Pack $1.50' -> ok (opened a dialog; same page)"
RETAIL: dict[str, Any] = {"archetype": SiteArchetype.CATALOG_RETAIL, "last_step": ADDED}


def _page(*descriptions: str, blocked: dict[int, str] | None = None) -> Observation:
    actions = [Action(selector=f"xpath=//x[{i}]", description=d, method="fill" if "field" in d else "click")
               for i, d in enumerate(descriptions)]  # fmt: skip
    return Observation(actions=actions, blocked=blocked or {})


DIALOG = _page(
    "'Close' button (in the open dialog)",
    "'Suburb search. Triple tap to select on mobile' search field (empty, in the open dialog)",
    "'Save' button (in the open dialog)",
)
DRAWER = _page("'Enter your suburb or postcode' text field (empty)", "'Close Drawer' button", "'Use my current location' button")


@pytest.mark.parametrize(
    ("instruction", "page"),
    [("Click the 'Close' button in the open dialog.", DIALOG), ("Click the 'Close Drawer' button.", DRAWER),
     ("Click the 'Close' button in the dialog to proceed.", DIALOG)],
)  # fmt: skip
def test_closing_a_location_panel_after_add_to_cart_is_refused(instruction: str, page: Observation) -> None:
    with pytest.raises(SelfExplainedRefusal, match="%postcode%"):
        refuse_closing_location_panel(instruction, None, page, RETAIL)


def test_the_refusal_names_the_field() -> None:
    with pytest.raises(SelfExplainedRefusal, match="Enter your suburb or postcode"):
        refuse_closing_location_panel("Click the 'Close Drawer' button.", None, DRAWER, RETAIL)


def test_a_location_field_in_an_open_dialog_counts_without_an_add_first() -> None:
    with pytest.raises(SelfExplainedRefusal):
        refuse_closing_location_panel("Click 'Close'", None, DIALOG, {"archetype": SiteArchetype.CATALOG_RETAIL})


@pytest.mark.parametrize(
    ("instruction", "page", "context"),
    [
        # Filling the panel, or saving it, is the way on.
        ("Type %postcode% into the 'Enter your suburb or postcode' field", DRAWER, RETAIL),
        ("Click the 'Save' button in the open dialog.", DIALOG, RETAIL),
        # A checkout's own postcode field, not after an add: closing a chat widget is left alone.
        ("Click the 'Close chat' button", _page("'Postcode' text field (empty, required)", "'Close chat' button"),
         {"archetype": SiteArchetype.CATALOG_RETAIL, "last_step": "step 9: Type %email% into 'Email' -> ok"}),
        # The location field is under the popup being closed (a newsletter over a product page): close it.
        ("Click the 'Close' button", _page("'Enter postcode' text field (empty)", "'Close' button",
                                           blocked={0: "covered by 'Sign up for 10% off'"}), RETAIL),
        # The header's store finder is not the panel.
        ("Click the 'Close' button", _page("'Enter your postcode' text field (empty, in the header / navigation)",
                                           "'Close' button"), RETAIL),
        # A filled field: the location is set, so closing is fine.
        ("Click the 'Close Drawer' button", _page("'Enter your suburb or postcode' text field (value 'LATHAM 2615')",
                                                  "'Close Drawer' button"), RETAIL),
        # Not retail.
        ("Click the 'Close Drawer' button.", DRAWER, {"archetype": None, "last_step": ADDED}),
    ],
)  # fmt: skip
def test_other_closes_are_left_alone(instruction: str, page: Observation, context: dict[str, Any]) -> None:
    refuse_closing_location_panel(instruction, None, page, context)


def test_a_second_close_after_the_refusal_is_refused_too() -> None:
    refused = "step 4: Click the 'Close Drawer' button. refused: this panel asks where to deliver: type %postcode% ..."
    with pytest.raises(SelfExplainedRefusal):
        refuse_closing_location_panel("Click the 'Close Drawer' button.", None, DRAWER,
                                      {"archetype": SiteArchetype.CATALOG_RETAIL, "last_step": refused})


# --- The model says the payment step is showing, but the scan ran before it rendered --------------------------------
from checkout_navigator.engine.navigator import claims_payment_step  # noqa: E402


@pytest.mark.parametrize(
    "reason",
    ["The payment step is showing on this page. Reaching this step completes the goal successfully, so no further "
     "action is necessary.", "The page is at the payment entry step, showing 'Payment' options, successfully reaching "
     "the payment step goal.", "We have reached the payment page.", "Payment options are now displayed."],
)  # fmt: skip
def test_a_reason_saying_the_payment_step_shows_is_a_claim(reason: str) -> None:
    assert claims_payment_step(reason)


@pytest.mark.parametrize(
    "reason",
    ["Fill the address to continue to the payment step.", "The payment step is not showing yet.",
     "Proceed to payment after choosing delivery.", "Choose a delivery option before payment is shown."],
)  # fmt: skip
def test_other_reasons_are_not(reason: str) -> None:
    assert not claims_payment_step(reason)
