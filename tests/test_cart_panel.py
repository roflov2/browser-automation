"""Fix 3: with a cart drawer open, closing it is refused while its 'Checkout' button can be clicked."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from stagehand._generated.models import Action

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import ActOutcome, Observation, SelfExplainedRefusal
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.navigator import cart_panel_checkout, refuse_closing_cart_panel

CLOSE = Action(selector="xpath=//button[1]", description="Close (×) button of the cart drawer", method="click",
               arguments=[])  # fmt: skip
CHECKOUT = Action(selector="xpath=//button[2]", description="Checkout button in the cart drawer", method="click",
                  arguments=[])  # fmt: skip


def drawer(blocked: dict[int, str] | None = None, controls: list[dict[str, Any]] | None = None) -> Observation:
    return Observation(actions=[CLOSE, CHECKOUT], blocked=blocked or {}, dom={"controls": controls or []})


def test_closing_the_drawer_is_refused_while_its_checkout_is_clickable() -> None:
    with pytest.raises(SelfExplainedRefusal, match=r"^the cart panel has a 'Checkout' button: click that instead"):
        refuse_closing_cart_panel("Click the 'Close' button for the cookie banner or popup.", CLOSE, drawer())


@pytest.mark.parametrize("instruction", ["Close the 'Item added to your cart!' popup", "Click the '×' button"])
def test_other_close_wordings_are_refused(instruction: str) -> None:
    with pytest.raises(SelfExplainedRefusal):
        refuse_closing_cart_panel(instruction, None, drawer())


def test_a_checkout_in_a_dialog_counts() -> None:
    controls = [{"tag": "button", "text": "Review cart", "in_dialog": True}]
    observed = Observation(actions=[CLOSE], dom={"controls": controls})
    assert cart_panel_checkout(observed) == "Review cart"


@pytest.mark.parametrize(
    "observed",
    [
        Observation(actions=[CLOSE]),  # no checkout button at all
        drawer(blocked={1: "covered by 'JB Hi-Fi PERKS'"}),  # it is under the popup: close that first
        Observation(actions=[CLOSE, CHECKOUT.model_copy(update={"description": "Checkout link in the header"})]),
        Observation(actions=[CLOSE], dom={"controls": [{"tag": "button", "text": "Checkout", "in_dialog": False}]}),
        None,
    ],
)
def test_closing_is_allowed_without_a_clickable_panel_checkout(observed: Observation | None) -> None:
    refuse_closing_cart_panel("Click the 'Close' button", CLOSE, observed)


def test_other_clicks_are_not_refused() -> None:
    refuse_closing_cart_panel("Click the 'Checkout' button", CHECKOUT, drawer())
    refuse_closing_cart_panel("Click the 'No thanks' button", None, drawer())


def test_do_step_refuses_before_acting(monkeypatch: pytest.MonkeyPatch) -> None:
    acted: list[str] = []

    async def fake_act(_stagehand: Any, _page: Any, instruction: str, **_kwargs: Any) -> ActOutcome:
        acted.append(instruction)
        return ActOutcome(True, "clicked")

    monkeypatch.setattr(navigator, "cdp_act", fake_act)
    decision = NextAction(instruction="Click the 'Close' button", target=CLOSE)
    with pytest.raises(SelfExplainedRefusal):
        asyncio.run(navigator.do_step(None, None, decision, NavigatorConfig().context(), drawer()))
    assert acted == []


def test_a_covered_panel_button_does_not_stop_closing_the_popup_over_it() -> None:
    """A sign-up popup's backdrop covered the cart panel's 'Go to cart': clicking it was refused as covered, and
    closing the sign-up popup was refused for it, until the run timed out."""
    go = Action(selector="xpath=/html[1]/body[1]/div[3]/a[2]", description="'Go to cart' link (in the open dialog)",
                method="click", arguments=[])  # fmt: skip
    controls = [{"tag": "a", "text": "Go to cart", "in_dialog": True, "xpath": "/html[1]/body[1]/div[3]/a[2]"}]
    observed = Observation(actions=[CLOSE, go], blocked={1: "covered by 'a fixed element'"}, dom={"controls": controls})
    assert cart_panel_checkout(observed) is None
    refuse_closing_cart_panel("Click the 'Close' button of the sign-up popup", None, observed)
