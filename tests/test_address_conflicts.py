"""A State box the page filled in with another state, or a postcode carried over, is named as one to change; after the
page rejects the address, the form state says so first; the model is told to use the address search (Phase 5 #7).
A checkout's manual address form came with State 'VIC' for an ACT address: the model typed the street, suburb and
postcode three times and pressed Fetch, the page said 'Invalid shipping address.', and the State box was never
touched. Another kept a prefilled postcode '2037' and re-selected ACT, which the page marked invalid, three times."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal, scan_dom
from checkout_navigator.engine.classifier import DECISION_PROMPT, address_conflicts, address_label, form_state
from checkout_navigator.engine.dom_elements import dom_actions
from checkout_navigator.engine.navigator import mark_address_conflicts, refuse_address_cycle

PERSONA = NavigatorConfig().context()["persona"]


def manual_form(state: str, postcode: str = "2615") -> str:
    options = "".join(f"<option{' selected' if s == state else ''}>{s}</option>"
                      for s in ("ACT", "NSW", "VIC", "Australian Capital Territory"))  # fmt: skip
    return f"""<!doctype html><html><body><main><h1>Delivery</h1>
    <label>Street name <input name="street" value="Jeffcott Place"></label>
    <label>Suburb <input name="suburb" value="Latham"></label>
    <label>State <select name="state">{options}</select></label>
    <label>Postcode <input name="postcode" value="{postcode}"></label>
    <div>State <button type="button" role="combobox" aria-label="Region" aria-expanded="false">{state}</button></div>
    <button type="submit">Fetch delivery options</button></main></body></html>"""


def scanned(html: str, tmp: Path) -> dict[str, Any]:
    async def check(page: Any) -> dict[str, Any]:
        return await scan_dom(page)

    return on_page(html, tmp, check)


@needs_chrome
def test_a_preset_state_that_is_not_the_address_s_is_marked(tmp_path: Path) -> None:
    dom = scanned(manual_form("VIC", postcode="2037"), tmp_path)
    found = {(address_label(c), value, wanted)
             for c, value, wanted in address_conflicts(dom["controls"], PERSONA)}  # fmt: skip
    assert found == {("State", "VIC", "ACT"), ("Region", "VIC", "ACT"), ("Postcode", "2037", "2615")}
    observed = Observation(actions=dom_actions(dom), dom=dom, url="https://shop.example/checkout/delivery")
    mark_address_conflicts(observed, PERSONA)
    listed = [str(a.description) for a in observed.actions if "change it" in str(a.description)]
    assert any(t.startswith("'State") and "dropdown (value 'VIC'" in t and "address's is ACT" in t for t in listed)
    assert any(t.startswith("'Postcode' text field (value '2037'") for t in listed), listed


@needs_chrome
@pytest.mark.parametrize("state", ["ACT", "Australian Capital Territory"])
def test_the_address_s_own_state_is_not_marked(state: str, tmp_path: Path) -> None:
    assert address_conflicts(scanned(manual_form(state), tmp_path)["controls"], PERSONA) == []


STATE_VIC = {"tag": "select", "label": "State", "value": "VIC", "xpath": "/s", "required": True}
STREET = {"tag": "input", "type": "text", "label": "Street name", "value": "Jeffcott Place", "xpath": "/n",
          "error": "Invalid shipping address."}  # fmt: skip


def test_after_the_page_rejects_the_address_the_state_comes_first() -> None:
    state = form_state({"controls": [STREET, STATE_VIC]}, PERSONA)
    first = state.splitlines()[0]
    assert first.startswith("- The page rejected the address.") and "'State' is 'VIC'" in first and "ACT" in first
    before = form_state({"controls": [{**STREET, "error": ""}, STATE_VIC]}, PERSONA)
    assert before.splitlines()[0].startswith("- Filled in by the page, not matching the delivery address")
    assert "contradict" not in form_state({"controls": [{**STATE_VIC, "value": "Please select"}]}, PERSONA)


def test_the_model_is_told_to_use_the_address_search() -> None:
    text = " ".join(DECISION_PROMPT.split())
    assert "offers both an address search field and 'Enter address manually', use the search" in text


def test_going_round_search_and_manual_a_third_time_is_refused_with_the_field_to_fix() -> None:
    context: dict[str, Any] = {"archetype": SiteArchetype.CATALOG_RETAIL, "persona": PERSONA}
    observed = Observation(dom={"controls": [STATE_VIC]}, url="https://shop.example/checkout/delivery?t=1")
    moves = ["Click 'enter your Australian address manually.' button", "Click 'Back to address lookup' link"] * 2
    for move in moves:
        refuse_address_cycle(move, None, observed, context)
    refuse_address_cycle("Click 'Fetch delivery options' button", None, observed, context)
    with pytest.raises(SelfExplainedRefusal, match=r"set 'State' to ACT \(it is 'VIC'\)"):
        refuse_address_cycle(moves[0], None, observed, context)
