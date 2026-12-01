"""Typing into an icon goes to its field (Bunnings: observe() named the search icon's <svg> inside the address
combobox's wrapper), and once the model itself chose 'Enter address manually' the manual form's 'Confirm Address' is
left to the model."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import cdp_act, retarget_typing
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.navigator import AddressFollowUp, _address_item, chose_manual_entry

ADDRESS_FORM = """<!doctype html><html><body style="margin:0;font:16px sans-serif">
<form>
  <div><div><label for="addr">Delivery address</label>
    <div class="combobox"><div><input id="addr" role="combobox" aria-expanded="false" style="width:300px">
      <svg id="icon" width="20" height="20"><circle cx="9" cy="9" r="7" /></svg></div></div></div></div>
  <div id="names"><input id="first" placeholder="First name"><input id="last" placeholder="Last name">
    <span id="hint">Your name as on your ID</span></div>
  <div><span id="lonely">Nothing to type into here</span></div>
</form></body></html>"""


def fill(selector: str) -> Action:
    return Action(selector=selector, description="Delivery address input field", method="fill", arguments=["x"])


def retyped(tmp_path: Path, selector: str, method: str = "fill") -> str:
    async def check(page: Any) -> str:
        return str((await retarget_typing(page, fill(selector).model_copy(update={"method": method}))).selector)

    return on_page(ADDRESS_FORM, tmp_path, check)


@needs_chrome
def test_typing_into_an_icon_goes_to_the_field_beside_it(tmp_path: Path) -> None:
    assert (
        retyped(tmp_path, "xpath=//*[@id='icon']")
        == "xpath=/html[1]/body[1]/form[1]/div[1]/div[1]/div[1]/div[1]/input[1]"
    )


@needs_chrome
@pytest.mark.parametrize(
    ("selector", "method"),
    [
        ("xpath=//*[@id='addr']", "fill"),  # a field itself
        ("xpath=//*[@id='hint']", "fill"),  # beside two fields: which one is meant is unknown
        ("xpath=//*[@id='lonely']", "fill"),  # no field near it (the form holds three)
        ("xpath=//*[@id='icon']", "click"),  # not a typing step
    ],
)
def test_other_targets_are_left_alone(tmp_path: Path, selector: str, method: str) -> None:
    assert retyped(tmp_path, selector, method) == selector


class FakeStagehand:
    async def act(self, action: Any, **_options: Any) -> Any:
        return SimpleNamespace(data=SimpleNamespace(success=True, action_description="filled"))


@needs_chrome
def test_cdp_act_reports_the_field_so_the_typed_text_is_read_from_it(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        return await cdp_act(FakeStagehand(), page, "Type %address% into the 'Delivery address' field",
                             action=fill("xpath=//*[@id='icon']"), settle_after=False)  # fmt: skip

    outcome = on_page(ADDRESS_FORM, tmp_path, check)
    assert outcome.selector.endswith("/input[1]")


CONFIRM = {"text": "Confirm Address", "xpath": "/html[1]/body[1]/button[1]"}


def test_the_manual_forms_confirm_button_is_left_to_the_model() -> None:
    found = {"suggestions": [], "confirm": CONFIRM, "manual": None}
    assert _address_item(found, AddressFollowUp(), "", "https://shop/checkout", manual_entry=True) == (None, "")
    assert _address_item(found, AddressFollowUp(), "", "https://shop/checkout") == (CONFIRM, "address confirmation")


MANUAL_LINK = Action(selector="xpath=//a[1]", description="Enter address manually link", method="click", arguments=[])


@pytest.mark.parametrize(
    ("decision", "line", "chosen"),
    [
        (NextAction(instruction="Click the 'Enter address manually' option"), "-> ok", True),
        (NextAction(instruction="Click the link below the address field", target=MANUAL_LINK), "-> ok", True),
        (NextAction(instruction="Click 'Can't find your address?'"), "-> ok (opened a dialog; same page)", True),
        (NextAction(instruction="Click the 'Enter address manually' option"), "-> no effect", False),
        (NextAction(instruction="Type %street_address% into the 'Street address' field"), "-> ok", False),
        (NextAction(instruction="Click the 'Continue' button"), "-> ok", False),
    ],
)
def test_chose_manual_entry(decision: NextAction, line: str, chosen: bool) -> None:
    assert chose_manual_entry(decision, f"step 23: {decision.instruction} {line}") is chosen


def test_a_manual_click_by_the_model_switches_to_typing_the_parts() -> None:
    context = {**NavigatorConfig().context(), "address_pending": True}
    decision = NextAction(instruction="Click the 'Enter address manually' option")
    history = [f"step 23: {decision.instruction} -> ok"]
    navigator._after_manual_click(23, decision, context, history)
    assert context["address_manual"] and not context["address_pending"]
    assert history[-1] == f"step 23: {navigator.MANUAL_DONE}"
    navigator._after_manual_click(23, decision, context, history)
    assert len(history) == 2  # once
