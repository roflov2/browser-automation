"""Fix 4: a typing step must say what it types, and never types address parts when the page has an address lookup."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import ActOutcome, Observation, SelfExplainedRefusal, scan_dom
from checkout_navigator.engine.classifier import address_lookup, address_part_refusal

LOOKUP = {"tag": "input", "type": "text", "label": "Address | Start typing your address", "lookup": True}
EMAIL = {"tag": "input", "type": "email", "label": "Email address", "lookup": True}
LINE_2 = {"tag": "input", "type": "text", "label": "Address line 2 (optional)", "lookup": True}
PLAIN_ADDRESS = {"tag": "input", "type": "text", "label": "Street address"}
POSTCODE = Action(selector="xpath=//input[@name='postcode']", description="Postcode textbox", method="fill",
                  arguments=[""])  # fmt: skip


def run(
    instruction: str, observed: Observation | None, monkeypatch: pytest.MonkeyPatch, target: Any = None
) -> list[str]:
    acted: list[str] = []

    async def fake_act(_stagehand: Any, _page: Any, text: str, **_kwargs: Any) -> ActOutcome:
        acted.append(text)
        return ActOutcome(True, "typed")

    monkeypatch.setattr(navigator, "cdp_act", fake_act)
    decision = navigator.NextAction(instruction=instruction, target=target)
    asyncio.run(navigator.do_step(None, None, decision, NavigatorConfig().context(), observed))
    return acted


@pytest.mark.parametrize(
    "instruction",
    ["Type the relevant suburb name into the 'Suburb' field.", "Type the relevant postcode into the 'Postcode' field",
     "Type Sydney into the destination field"],
)  # fmt: skip
def test_a_typing_step_without_text_is_refused(instruction: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SelfExplainedRefusal, match=r"^say exactly what to type: a placeholder from the test data"):
        run(instruction, Observation(), monkeypatch)


def test_a_postcode_is_refused_when_the_page_has_an_address_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = Observation(dom={"controls": [LOOKUP]})
    with pytest.raises(SelfExplainedRefusal, match=r"^don't type the suburb, state or postcode: type %address% into "
                                                   r"the 'Address' field"):  # fmt: skip
        run("Type '2615' into the 'Postcode' field", observed, monkeypatch)
    with pytest.raises(SelfExplainedRefusal, match="don't type the suburb"):
        run("Type 'Latham' into the field", observed, monkeypatch, target=POSTCODE.model_copy(
            update={"description": "Suburb textbox"}))  # fmt: skip


def test_a_postcode_is_typed_when_there_is_no_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = Observation(dom={"controls": [PLAIN_ADDRESS, EMAIL, LINE_2]})
    assert run("Type '2615' into the 'Postcode' field", observed, monkeypatch) == [
        "Type '2615' into the 'Postcode' field"
    ]


def test_the_address_itself_and_other_fields_are_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = Observation(dom={"controls": [LOOKUP]})
    assert run("Type %address% into the 'Address' field", observed, monkeypatch)
    assert run("Type %email% into the 'Email' field", observed, monkeypatch)
    assert run("Type 'Sydney' into the 'Destination' field", observed, monkeypatch)
    assert address_part_refusal("Type %address% into the 'Address, suburb or postcode' field", None,
                                observed.dom) is None  # fmt: skip


@pytest.mark.parametrize(
    ("controls", "found"),
    [
        ([EMAIL, LINE_2, LOOKUP], LOOKUP),
        ([EMAIL, LINE_2], None),
        ([PLAIN_ADDRESS], None),
        ([{"tag": "input", "label": "Address", "role": "combobox"}], {"tag": "input", "label": "Address",
                                                                      "role": "combobox"}),
        ([{"tag": "input", "label": "Start typing your address"}], {"tag": "input", "label": "Start typing your address"}),
    ],
)  # fmt: skip
def test_address_lookup(controls: list[dict[str, Any]], found: dict[str, Any] | None) -> None:
    assert address_lookup({"controls": controls}) == found


FORM = """<!doctype html><html><body><form>
  <label for="email">Email address</label><input id="email" type="email" aria-autocomplete="list">
  <label for="addr">Address</label><span class="field"><input id="addr" type="text"><i class="icon-search"></i></span>
  <label for="line2">Address line 2 (optional)</label><input id="line2" type="text">
  <label for="pc">Postcode</label><input id="pc" type="text">
</form></body></html>"""


@needs_chrome
def test_the_scan_marks_an_address_finder(tmp_path: Path) -> None:
    dom = on_page(FORM, tmp_path, scan_dom)
    lookups = [c["label"] for c in dom["controls"] if c.get("lookup")]
    assert lookups == ["Email address", "Address"]
    found = address_lookup(dom)
    assert found is not None and found["label"] == "Address"


def test_a_postcode_is_typed_once_the_lookup_holds_an_address_and_gave_no_suggestion() -> None:
    lookup = {"tag": "input", "label": "Address", "role": "combobox"}
    filled = {**lookup, "value": "1 Jeffcott Place, Latham ACT 2615"}
    assert address_part_refusal("Type %postcode% into the 'Postcode' field", None, {"controls": [lookup]})
    assert address_part_refusal("Type %postcode% into the 'Postcode' field", None, {"controls": [filled]}) is None


def test_a_phone_field_that_shows_a_country_code_gets_the_national_number() -> None:
    """The field held '+61'; '0491 570 156' typed after it was rejected."""
    from checkout_navigator.engine.navigator import phone_for_field  # noqa: PLC0415

    assert phone_for_field("0491 570 156", "+61") == "491570156"
    assert phone_for_field("0491 570 156", "+61 ") == "491570156"
    assert phone_for_field("0491 570 156", "") == "0491570156"  # a '10 numbers only' check
    assert phone_for_field("0491 570 156", "0400 000 000") == "0491570156"
    assert phone_for_field("+61 491 570 156", "+61") == "+61491570156"


def test_the_phone_is_typed_without_spaces_even_with_no_observed_target() -> None:
    """A step with no target typed the spaced persona number; the field said '10 numbers only starting with 0'."""
    import asyncio  # noqa: PLC0415

    from checkout_navigator.engine.navigator import _fit_phone  # noqa: PLC0415

    variables = {"phone": "0491 570 156"}
    asyncio.run(_fit_phone(None, None, variables))
    assert variables["phone"] == "0491570156"


PREFIXED_MOBILE = """<!doctype html><html><body><form><div class="phone"><span class="code">+61</span>
<div><input id="m" type="tel" placeholder="Mobile:" maxlength="13"></div></div>
<div class="phone2" style="display: flex; flex-direction: row-reverse"><div><input id="m2" type="tel"></div>
<span class="code">+61</span></div>
<div class="phone3"><div><input id="m3" type="tel" placeholder="Mobile:"></div>
<span>e.g. +61 412XXXXXX <br> NOTE: Changing this number also updates your address.</span></div>
<label>Postcode <input id="p"></label></form></body></html>"""


@needs_chrome
def test_a_country_code_drawn_beside_the_field_is_read(tmp_path: Path) -> None:
    """A mobile field after a '+61' box failed its pattern on '0491570156': the box's code was not seen."""
    from checkout_navigator.engine.navigator import JS_FIELD_VALUE  # noqa: PLC0415

    def read(xpath: str) -> Any:
        return lambda page: page.evaluate(f"{JS_FIELD_VALUE}({json.dumps(xpath)})")

    assert on_page(PREFIXED_MOBILE, tmp_path, read("//input[@id='m']"))["prefix"] == "+61"
    (tmp_path / "m2").mkdir()
    assert on_page(PREFIXED_MOBILE, tmp_path / "m2", read("//input[@id='m2']"))["prefix"] == "+61"  # box after it
    (tmp_path / "m3").mkdir()
    assert on_page(PREFIXED_MOBILE, tmp_path / "m3", read("//input[@id='m3']"))["prefix"] == "+61"  # example hint
    (tmp_path / "p").mkdir()
    assert on_page(PREFIXED_MOBILE, tmp_path / "p", read("//input[@id='p']"))["prefix"] == ""


def test_a_number_already_typed_does_not_hide_the_country_code() -> None:
    from checkout_navigator.engine.navigator import phone_context, phone_for_field  # noqa: PLC0415

    retyped = phone_context({"value": "491570156", "prefix": "+61"})
    assert phone_for_field("0491 570 156", retyped) == "491570156"
    assert phone_for_field("0491 570 156", phone_context({"value": "+61 ", "prefix": ""})) == "491570156"
    assert phone_for_field("0491 570 156", phone_context({"value": "0491570156", "prefix": ""})) == "0491570156"
