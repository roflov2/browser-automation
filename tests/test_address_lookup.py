"""The address lookup as a universal widget: its suggestions are found from the field typed into (ARIA links first,
then the usual markup, then whatever appeared under the field), a slow list is waited for, a field that drops the
typed text is typed again key by key, and a lookup with no suggestion falls back to the keyboard or to manual entry."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.config import NavigatorConfig, address_parts
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal, address_controls, mark_visible
from checkout_navigator.engine.classifier import DECISION_PROMPT, NextAction, street_part_refusal
from checkout_navigator.engine.navigator import (
    AddressFollowUp,
    keep_typed_text,
    lost_typed_text,
    pick_with_keyboard,
    typed_value,
    wait_for_suggestion,
)

ADDRESS = "1 Jeffcott Place, Latham ACT 2615"
FIELD = "xpath=//*[@id='addr']"


def show(html: str) -> str:
    return f"<!doctype html><html><body style='margin:0;font:16px sans-serif'>{html}</body></html>"


async def type_address(page: Any) -> None:
    """What the navigator does around a %address% step: remember the screen, then set the field."""
    await mark_visible(page)
    await page.evaluate(f"(() => {{ const f = document.getElementById('addr'); f.focus(); f.value = {ADDRESS!r}; "
                        "f.dispatchEvent(new Event('input', { bubbles: true })); })()")  # fmt: skip


ARIA_LIST = show("""
  <label for="addr">Address Finder</label><input id="addr" aria-controls="finder-results" autocomplete="off">
  <div id="finder-results" style="position:absolute; top:400px; left:600px; display:none">
    <div class="af_item"><b>1 Jeffcott</b> Place, LATHAM ACT 2615</div><div class="af_item">1 Jeffcott St, Wantirna</div>
  </div>
  <script>document.getElementById('addr').addEventListener('input', () =>
    document.getElementById('finder-results').style.display = 'block');</script>""")


@needs_chrome
def test_an_aria_linked_list_is_found_wherever_it_sits(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await type_address(page)
        return await address_controls(page, "jeffcott", field_xpath="//*[@id='addr']")

    found = on_page(ARIA_LIST, tmp_path, check)
    assert found["route"] == "aria"
    assert [s["text"] for s in found["suggestions"]] == ["1 Jeffcott Place, LATHAM ACT 2615", "1 Jeffcott St, Wantirna"]
    assert found["suggestions"][0]["xpath"].endswith("div[1]/div[1]")  # the row, not its bold part


UNLABELLED_LIST = show("""
  <p>Delivery address</p>
  <div style="position:relative; width:400px; margin-left:40px">
    <input id="addr" style="width:380px">
    <div id="drop" style="position:absolute; top:28px; left:0; width:380px; background:#fff; display:none">
      <div><div>1 Jeffcott Place, LATHAM ACT 2615</div></div><div><div>1 Jeffcott Street, WANTIRNA VIC 3152</div></div>
      <div>Powered by somebody</div>
    </div>
  </div>
  <p style="margin-top:600px">1 Jeffcott Place is our showroom</p>
  <script>document.getElementById('addr').addEventListener('input', () =>
    document.getElementById('drop').style.display = 'block');</script>""")


@needs_chrome
def test_an_unlabelled_list_under_the_field_is_found_by_where_it_appeared(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await type_address(page)
        return await address_controls(page, "jeffcott", field_xpath="//*[@id='addr']")

    found = on_page(UNLABELLED_LIST, tmp_path, check)
    assert found["route"] == "geometry"
    assert [s["text"] for s in found["suggestions"]] == [
        "1 Jeffcott Place, LATHAM ACT 2615",
        "1 Jeffcott Street, WANTIRNA VIC 3152",
    ]  # not the showroom line far below, which was on screen before typing


DELAYED_LIST = show("""
  <input id="addr" role="combobox" aria-controls="lb">
  <ul id="lb" role="listbox"></ul>
  <script>document.getElementById('addr').addEventListener('input', () => setTimeout(() => {
    document.getElementById('lb').innerHTML = '<li role="option">1 Jeffcott Place, LATHAM ACT 2615</li>'; }, 1500));
  </script>""")


@needs_chrome
def test_a_slow_list_is_waited_for(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await type_address(page)
        return await wait_for_suggestion(page, "Jeffcott", "//*[@id='addr']")

    found = on_page(DELAYED_LIST, tmp_path, check)
    assert [s["text"] for s in found["suggestions"]] == ["1 Jeffcott Place, LATHAM ACT 2615"]


RESETTING_FIELD = show("""
  <input id="addr">
  <script>
    // A controlled input that keeps only the first character of anything not typed key by key.
    document.getElementById('addr').addEventListener('input', e => {
      if (!(e.isTrusted && e.inputType === 'insertText')) e.target.value = e.target.value.slice(0, 1);
    });
  </script>""")


@needs_chrome
def test_a_field_that_drops_the_typed_text_is_typed_again_key_by_key(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await type_address(page)
        held = await page.evaluate("document.getElementById('addr').value")
        note = await keep_typed_text(page, FIELD, ADDRESS)
        return held, note, await page.evaluate("document.getElementById('addr').value")

    held, note, value = on_page(RESETTING_FIELD, tmp_path, check)
    assert held == "1"
    assert note == "the field dropped the pasted text, so it was typed again key by key"
    assert value == ADDRESS


@needs_chrome
def test_a_field_that_kept_the_text_is_left_alone(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await page.evaluate(f"document.getElementById('addr').value = {ADDRESS!r}")
        return await keep_typed_text(page, FIELD, ADDRESS)

    assert on_page(show("<input id='addr'>"), tmp_path, check) is None


UNTRUSTED_FIELD = show("""
  <input id="addr" class="ng-invalid">
  <script>
    // A framework's field: valid only once it has seen real key presses.
    document.getElementById('addr').addEventListener('input', e => {
      if (e.isTrusted && e.inputType === 'insertText') e.target.className = 'ng-valid';
    });
  </script>""")


@needs_chrome
def test_a_field_that_stays_invalid_after_pasting_is_typed_again_key_by_key(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await page.evaluate(f"document.getElementById('addr').value = {ADDRESS!r}")
        note = await keep_typed_text(page, FIELD, ADDRESS)
        return note, await page.evaluate("document.getElementById('addr').className")

    note, cls = on_page(UNTRUSTED_FIELD, tmp_path, check)
    assert note == "the page did not take the pasted text, so it was typed again key by key"
    assert cls == "ng-valid"


MANUAL = show("""
  <form><input id="addr" placeholder="Start typing your address">
    <a href="#manual" id="manual">Can't find your address? Enter it manually</a></form>""")


@needs_chrome
def test_a_manual_entry_link_is_offered_when_nothing_is_suggested(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await type_address(page)
        return await address_controls(page, "jeffcott", field_xpath="//*[@id='addr']")

    found = on_page(MANUAL, tmp_path, check)
    assert found["suggestions"] == []
    assert found["manual"]["text"] == "Can't find your address? Enter it manually"


KEYBOARD_COMBOBOX = show("""
  <input id="addr" role="combobox" aria-autocomplete="list" aria-expanded="true">
  <script>
    let active = -1;
    document.getElementById('addr').addEventListener('keydown', e => {
      if (e.key === 'ArrowDown') active = 0;
      if (e.key === 'Enter' && active === 0) { e.target.value = '1 Jeffcott Place, LATHAM ACT 2615, Australia'; e.preventDefault(); }
    });
  </script>""")


@needs_chrome
def test_a_combobox_without_a_clickable_list_is_picked_with_the_keyboard(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await type_address(page)
        found = await address_controls(page, "jeffcott", field_xpath="//*[@id='addr']")
        return found, await pick_with_keyboard(page, found, ADDRESS)

    found, picked = on_page(KEYBOARD_COMBOBOX, tmp_path, check)
    assert found["field"]["combobox"] and found["field"]["focused"]
    assert picked


def test_lost_typed_text() -> None:
    assert lost_typed_text("1", ADDRESS)
    assert lost_typed_text("", ADDRESS)
    assert not lost_typed_text("1 JEFFCOTT PLACE, LATHAM ACT 2615", ADDRESS)
    assert not lost_typed_text("0491570156", "0491 570 156")
    assert not lost_typed_text("1 Jeffcott Pl, LATHAM ACT", ADDRESS)  # reformatted by a suggestion, not dropped


def test_typed_value_reads_placeholders_and_literals() -> None:
    persona = NavigatorConfig().context()["persona"]
    assert typed_value("Type %address% into the 'Address' field", persona) == ADDRESS
    assert typed_value("Type 'Sydney' into the 'City' field", persona) == "Sydney"


def test_the_address_parts_come_from_the_default_address() -> None:
    assert address_parts(ADDRESS) == {"street_address": "1 Jeffcott Place", "street_number": "1",
                                      "street_name": "Jeffcott Place", "suburb": "Latham", "state": "ACT",
                                      "postcode": "2615"}  # fmt: skip
    unit = address_parts("Unit 3/12 Smith St, Sydney, NSW 2000")
    assert unit["suburb"] == "Sydney" and "street_number" not in unit
    assert address_parts("somewhere") == {}
    persona = NavigatorConfig().context()["persona"]
    assert persona["postcode"] == "2615"


LOOKUP_DOM = {"controls": [{"tag": "input", "type": "text", "label": "Address Finder | Start typing your address",
                            "value": "", "lookup": True}]}  # fmt: skip


def test_address_parts_are_refused_while_there_is_a_lookup() -> None:
    observed = Observation(dom=LOOKUP_DOM)
    with pytest.raises(SelfExplainedRefusal, match="type %address% into the 'Address Finder' field"):
        navigator.refuse_bad_typing("Type %postcode% into the 'Delivery details' field", None, observed)
    navigator.refuse_bad_typing("Type %postcode% into the 'Postcode' field", None, observed, manual=True)
    navigator.refuse_bad_typing("Type %postcode% into the 'Postcode' field", None, Observation())


class Page:
    async def url(self) -> str:
        return "https://shop.example/checkout"


def test_no_suggestion_lines_up_the_manual_link(monkeypatch: pytest.MonkeyPatch) -> None:
    link = {"text": "Enter address manually", "xpath": "/html[1]/body[1]/a[1]"}

    async def fake_wait(_page: Any, _street: str, _field: str = "") -> dict[str, Any]:
        return {"suggestions": [], "confirm": None, "manual": link, "route": "", "field": None}

    monkeypatch.setattr(navigator, "wait_for_suggestion", fake_wait)
    context, follow = NavigatorConfig().context(), AddressFollowUp()
    decision = NextAction(instruction="Type %address% into the 'Address' field")
    history = ["step 4: Type %address% into the 'Address' field -> ok"]
    asyncio.run(navigator._after_typing_address(Page(), 4, decision, context, follow, history))
    assert follow.manual == link
    assert context["address_pending"] is True
    assert history[-1].startswith("step 4: No address suggestion appeared; the page offers 'Enter address manually'")


def test_clicking_the_manual_link_switches_to_typing_the_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    link = {"text": "Enter address manually", "xpath": "/html[1]/body[1]/a[1]"}

    async def fake_controls(_page: Any, _street: str = "", **_kwargs: Any) -> dict[str, Any]:
        return {"suggestions": [], "confirm": None, "manual": link, "route": "", "field": None}

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return {}

    async def fake_act(_sh: Any, _page: Any, step: int, decision: NextAction, *_rest: Any) -> None:
        history.append(f"step {step}: {decision.instruction} -> ok")

    monkeypatch.setattr(navigator, "address_controls", fake_controls)
    monkeypatch.setattr(navigator, "scan_dom", fake_scan)
    monkeypatch.setattr(navigator, "_act", fake_act)
    context, follow, history = NavigatorConfig().context(), AddressFollowUp(manual=link), []
    context["address_pending"] = True
    acted, _ = asyncio.run(navigator._address_step(None, Page(), 5, context, navigator.EntryClassification(None),
                                                   follow, history))  # fmt: skip
    assert acted
    assert history[0] == "step 5: Click the manual address link 'Enter address manually' -> ok"
    assert history[1].startswith("step 5: The address is entered by hand now")
    assert context["address_manual"] and not context["address_pending"]


@pytest.mark.parametrize(
    ("instruction", "field", "part"),
    [("Type %street_address% into the 'Street number' field", "'Street number' textbox", "%street_number%"),
     ("Type %address% into the 'House no.' field", "'House no.' textbox", "%street_number%"),
     ("Type %street_address% into the 'Street name' field", "'Street name' textbox", "%street_name%")],
)  # fmt: skip
def test_the_whole_street_line_is_refused_in_a_number_or_name_field(instruction: str, field: str, part: str) -> None:
    persona = NavigatorConfig().context()["persona"]
    target = SimpleNamespace(description=field, method="fill", selector="xpath=/html/body/input[1]", arguments=[])
    with pytest.raises(SelfExplainedRefusal, match=f"type {part} into it"):
        asyncio.run(navigator.do_step(None, None, NextAction(instruction=instruction, target=target),
                                      {"persona": persona}, Observation()))  # fmt: skip


def test_the_street_line_in_a_street_address_field_is_not() -> None:
    persona = NavigatorConfig().context()["persona"]
    assert street_part_refusal("Type %street_address% into the 'Street address' field", None, persona) is None
    assert street_part_refusal("Type %street_number% into the 'Street number' field", None, persona) is None


def test_the_prompt_names_the_split_street_placeholders() -> None:
    assert "%street_number% and %street_name%" in DECISION_PROMPT
