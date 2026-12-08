"""A dialog whose own button is the next step is not closed (navigator.refuse_closing_step_dialog).

'Continue to check-out' opened a dialog with 'Close', 'Continue as guest' and 'Join or log in'. Three times the model
closed it 'to allow access to proceed as a guest', then opened it again: six steps lost.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.navigator import refuse_closing_cart_panel, refuse_closing_step_dialog


def _dialog(*names: str) -> Observation:
    controls = [{"tag": "button", "text": n, "in_dialog": True, "in_view": True, "xpath": f"/d/b[{i}]"}
                for i, n in enumerate(names)]  # fmt: skip
    return Observation(dom={"controls": controls, "overlay": True})


GUEST = _dialog("Close", "Continue as guest", "Join or log in")
CLOSE = SimpleNamespace(description="'Close' button (in the open dialog)", method="click")


@pytest.mark.parametrize(
    ("instruction", "target"),
    [("Click the 'Close' button", CLOSE), ("Press Escape to close the dialog", None),
     ("Click the 'Not now' button", None), ("Click the '×' button", None)],
)  # fmt: skip
def test_closing_a_dialog_that_holds_the_next_step_is_refused(instruction: str, target: object) -> None:
    with pytest.raises(SelfExplainedRefusal, match="Continue as guest"):
        refuse_closing_step_dialog(instruction, target, GUEST)


@pytest.mark.parametrize(
    "observed",
    [_dialog("Close", "Subscribe", "No thanks"), _dialog("Close", "Accept all cookies"),
     _dialog("Close", "Continue shopping")],
)  # fmt: skip
def test_a_popup_with_no_next_step_may_be_closed(observed: Observation) -> None:
    refuse_closing_step_dialog("Click the 'Close' button", CLOSE, observed)


def test_choosing_the_next_step_is_not_refused() -> None:
    refuse_closing_step_dialog("Click the 'Continue as guest' button", None, GUEST)


def _covered_cart(checkout_covered: bool) -> Observation:
    """A cart drawer (a dialog) whose 'CHECKOUT' sits under a second popup ('Surprise gift!') with its own 'Close'."""
    from stagehand._generated.models import Action  # noqa: PLC0415 - only these tests build observed actions

    controls = [
        {"tag": "button", "text": "CHECKOUT", "in_dialog": True, "in_view": True, "xpath": "/html[1]/body[1]/div[1]/a[1]"},
        {"tag": "button", "text": "Close", "in_popup": True, "in_view": True, "xpath": "/html[1]/body[1]/div[2]/b[1]"},
    ]
    actions = [Action(selector=f"xpath={c['xpath']}", description=f"'{c['text']}' button (in the open dialog)",
                      method="click", arguments=[]) for c in controls]  # fmt: skip
    blocked = {0: "covered by 'Surprise gift! Spend $50 for a free tote'"} if checkout_covered else {}
    return Observation(actions=actions, dom={"controls": controls, "overlay": True}, blocked=blocked)


def test_the_popup_covering_the_next_step_may_be_closed() -> None:
    """A gift popup over the cart drawer: its 'Close' was refused for 'CHECKOUT', which was refused as covered."""
    observed = _covered_cart(checkout_covered=True)
    refuse_closing_step_dialog("Click the 'Close' button", observed.actions[1], observed)
    refuse_closing_cart_panel("Click the 'Close' button", observed.actions[1], observed)


def test_with_the_next_step_uncovered_closing_is_still_refused() -> None:
    observed = _covered_cart(checkout_covered=False)
    with pytest.raises(SelfExplainedRefusal, match="CHECKOUT"):
        refuse_closing_step_dialog("Click the 'Close' button", observed.actions[1], observed)
