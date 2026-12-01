"""Fix 2: a typing step acts on the observed field directly, with no resolving observe()."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from stagehand._generated.models import Action

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import ActOutcome
from checkout_navigator.engine.classifier import NextAction, typed_text
from checkout_navigator.engine.navigator import typing_action

FIELD = Action(selector="xpath=/html/body/input[1]", description="Destination textbox", method="fill", arguments=["x"])


@pytest.mark.parametrize(
    ("instruction", "expected"),
    [
        ("Type 'Sydney' into the 'Destination' field", "Sydney"),
        ('Type "Sydney" into the "Destination" field', "Sydney"),
        ("Type ‘Sydney’ into the ‘Destination’ field", "Sydney"),
        ("Type 'O'Brien' into the 'Last name' field", "O'Brien"),
        ("Enter 'Don't leave' into the 'Notes' box", "Don't leave"),
        ("Type %address% into the 'Address' field", "%address%"),
        ("Type '%email%' into the 'Email' field", "%email%"),
        ("Fill the 'Email' field with %email%", "%email%"),
        ("Fill the 'City' field with 'Sydney'", "Sydney"),
        ("Fill in the 'Notes' box with 'Leave with neighbour'", "Leave with neighbour"),
        ("Type Sydney into the destination field", None),
        ("Type the relevant suburb name into the 'Suburb' field.", None),  # the quotes name the field
        ("Enter the postcode in the 'Postcode' field", None),
        ("Fill in the 'Notes' box", None),
        ("Click the 'Continue' button", None),
        (None, None),
    ],
)
def test_typed_text(instruction: str | None, expected: str | None) -> None:
    assert typed_text(instruction) == expected


def test_literal_text_is_set_on_the_observed_field() -> None:
    action = typing_action("Type 'Sydney' into the 'Destination' field", FIELD)
    assert action == FIELD.model_copy(update={"method": "fill", "arguments": ["Sydney"]})
    assert FIELD.arguments == ["x"]  # the observed element is not changed


def test_a_placeholder_is_kept_as_a_placeholder() -> None:
    typing = Action(selector="xpath=//input", description="Phone", method="type", arguments=["0400"])
    action = typing_action("Type %phone% into the 'Phone' field", typing)
    assert action is not None
    assert (action.method, action.arguments) == ("fill", ["%phone%"])


@pytest.mark.parametrize(
    ("instruction", "target"),
    [
        ("Type 'Sydney' into the 'Destination' field", None),  # no target: resolve from the instruction
        ("Type 'Sydney' into the 'Destination' field", FIELD.model_copy(update={"method": "click"})),
        ("Type Sydney into the destination field", FIELD),  # nothing quoted: the text cannot be read
        ("Click the 'Destination' field", FIELD),  # not a typing step
    ],
)
def test_no_typing_action(instruction: str, target: Any) -> None:
    assert typing_action(instruction, target) is None


def _run(decision: NextAction, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    async def fake_act(_stagehand: Any, _page: Any, instruction: str, **kwargs: Any) -> ActOutcome:
        seen.update(instruction=instruction, **kwargs)
        return ActOutcome(success=True, description="typed")

    monkeypatch.setattr(navigator, "cdp_act", fake_act)
    context: dict[str, Any] = NavigatorConfig().context()
    assert asyncio.run(navigator.do_step(None, None, decision, context))
    return seen


def test_do_step_types_a_placeholder_without_observing(monkeypatch: pytest.MonkeyPatch) -> None:
    email = Action(selector="xpath=//input[@name='email']", description="Email", method="fill", arguments=[""])
    seen = _run(NextAction(instruction="Type %EMAIL% into the 'Email' field", target=email), monkeypatch)
    assert seen["action"].arguments == ["%email%"]
    assert seen["action"].selector == email.selector
    assert seen["variables"] == {"email": NavigatorConfig().persona["email"]}


def test_do_step_types_literal_text_without_observing(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _run(NextAction(instruction="Type 'Sydney' into the 'Destination' field", target=FIELD), monkeypatch)
    assert seen["action"].arguments == ["Sydney"]
    assert seen["variables"] is None


def test_do_step_clicks_the_target(monkeypatch: pytest.MonkeyPatch) -> None:
    button = Action(selector="xpath=//button", description="'Continue' button", method="click", arguments=[])
    seen = _run(NextAction(instruction="Click the 'Continue' button", target=button), monkeypatch)
    assert seen["action"] is button
