"""An address field's suggestion list open over the form: the option that is the delivery address is marked, a click
on the button under the list is refused, and a payment step that shows another address is flagged (Phase 5 #7).
After 'Enter manually' a Street Address box was still an autocomplete: typing the street opened a list over the rest
of the form, the model clicked 'CONTINUE WITH PAYMENT' through it, and the order went to another street's suggestion."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine.cdp_guard import (
    UNDER_SUGGESTIONS,
    Observation,
    TargetNotClickable,
    _refuse_if_blocked,
    action_blocked,
    scan_dom,
)
from checkout_navigator.engine.classifier import form_state, matches_address, other_addresses
from checkout_navigator.engine.dom_elements import dom_actions
from checkout_navigator.engine.navigator import mark_address_fields

PERSONA = NavigatorConfig().context()["persona"]

FORM = """<!doctype html><html><body><main><h1>Delivery address</h1>
<div style="position:relative;width:420px">
  <label>Street Address <input id="street" value="1 Jeffcott Place" role="combobox" aria-controls="list"></label>
  <ul id="list" role="listbox" style="position:absolute;top:30px;left:0;width:400px;margin:0;padding:0;
      list-style:none;background:#fff;border:1px solid #999;z-index:5">
    <li role="option" style="padding:12px">1a Jeffcott Ave, LIGHTSVIEW SA 5085</li>
    <li role="option" style="padding:12px">1 Jeffcott Place, LATHAM ACT 2615</li>
    <li role="option" style="padding:12px">1 Jeffcott Street, WEST MELBOURNE VIC 3003</li>
  </ul>
  <p style="margin-top:20px"><label>Suburb <input value=""></label></p>
  <button style="margin-top:20px;width:400px;height:40px">CONTINUE WITH PAYMENT</button>
</div></main></body></html>"""


@needs_chrome
def test_the_matching_suggestion_is_marked_and_the_button_under_the_list_is_refused(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[list[str], str, str]:
        dom = await scan_dom(page)
        observed = Observation(actions=dom_actions(dom), dom=dom, url="https://shop.example/checkout/shipping")
        mark_address_fields(observed, PERSONA)
        go = next(a for a in observed.actions if "CONTINUE WITH PAYMENT" in str(a.description))
        reason = await action_blocked(page, go)
        try:
            await _refuse_if_blocked(page, go)
            refused = ""
        except TargetNotClickable as error:
            refused = str(error)
        return [str(a.description) for a in observed.actions], reason, refused

    listed, reason, refused = on_page(FORM, tmp_path, check)
    marked = [d for d in listed if "pick this one" in d]
    assert len(marked) == 1 and "LATHAM ACT 2615" in marked[0], listed
    assert reason.startswith(UNDER_SUGGESTIONS), reason
    assert "a suggestion list covers this button" in refused and "press Escape" in refused


def test_the_form_state_names_the_matching_suggestion() -> None:
    options = [{"tag": "li", "role": "option", "text": text, "xpath": f"/li[{i}]"}
               for i, text in enumerate(("1a Jeffcott Ave, LIGHTSVIEW SA 5085", "1 Jeffcott Place, LATHAM ACT 2615"))]  # fmt: skip
    state = form_state({"controls": options}, PERSONA)
    assert "A suggestion list is open over the form" in state and "'1 Jeffcott Place, LATHAM ACT 2615'" in state


@pytest.mark.parametrize(
    ("text", "matches"),
    [
        ("1 Jeffcott Place, LATHAM ACT 2615", True),
        ("1 Jeffcott Place Latham", True),
        ("1a Jeffcott Ave, LIGHTSVIEW SA 5085", False),
        ("11 Jeffcott Place, LATHAM ACT 2615", False),
        ("1 Jeffcott Place, Wanniassa ACT 2903", False),
    ],
)
def test_matches_address(text: str, matches: bool) -> None:
    assert matches_address(text, PERSONA) is matches


def test_a_payment_step_with_another_address_is_flagged() -> None:
    assert other_addresses("Delivering to 1a Jeffcott Ave, LIGHTSVIEW, SA 5085", PERSONA) == ["SA 5085"]
    assert other_addresses("Delivering to 1 Jeffcott Place, LATHAM ACT 2615. Store: Fyshwick ACT 2609", PERSONA) == []
    assert other_addresses("Card number", PERSONA) == []
