"""A phone number cut off by the field's length (Bunnings' 'Mobile number' kept 10 characters, '0491 570 1' of
'0491 570 156') is typed again without spaces, the log counts letters and digits, and a number the model makes up is
refused."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import ActOutcome, Observation, SelfExplainedRefusal
from checkout_navigator.engine.classifier import form_state
from checkout_navigator.engine.navigator import keep_typed_text, retype_texts

PHONE = "0491 570 156"
FIELD = "xpath=//*[@id='m']"


@pytest.mark.parametrize(
    ("typed", "maxlength", "texts"),
    [
        (PHONE, 10, ["0491570156"]),  # the compact form fits and the spaced one does not: straight to it
        (PHONE, None, [PHONE, "0491570156"]),  # no maxlength: the text again, then without spaces
        (PHONE, 12, [PHONE, "0491570156"]),  # the spaced form fits: something else cut it off
        (PHONE, 8, [PHONE, "0491570156"]),  # neither fits
        ("(02) 6123-4567", 10, ["0261234567"]),
        (
            "1 Jeffcott Place, Latham ACT 2615",
            None,
            ["1 Jeffcott Place, Latham ACT 2615", "1JeffcottPlace,LathamACT2615"],
        ),
        ("Testbooking", 10, ["Testbooking"]),  # nothing to take out
    ],
)
def test_retype_texts(typed: str, maxlength: int | None, texts: list[str]) -> None:
    assert retype_texts(typed, maxlength) == texts


def page_with(field: str) -> str:
    return f"<!doctype html><html><body><label for='m'>Mobile number</label>{field}</body></html>"


async def type_phone(page: Any) -> str:
    """What a fill does to a field: set its value, as far as the field takes it."""
    await page.evaluate(f"(() => {{ const f = document.getElementById('m'); f.focus(); "
                        f"f.value = {PHONE!r}.slice(0, f.maxLength > 0 ? f.maxLength : undefined); "
                        "f.dispatchEvent(new Event('input', { bubbles: true })); })()")  # fmt: skip
    return str(await page.evaluate("document.getElementById('m').value"))


@needs_chrome
def test_a_number_too_long_for_its_field_is_typed_without_spaces(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        held = await type_phone(page)
        note = await keep_typed_text(page, FIELD, PHONE)
        return held, note, await page.evaluate("document.getElementById('m').value")

    held, note, value = on_page(page_with("<input id='m' type='tel' maxlength='10'>"), tmp_path, check)
    assert held == "0491 570 1"
    assert note == "the field holds at most 10 characters, so it was typed without spaces"
    assert value == "0491570156"


# A field that cuts the text at 10 characters in script, with no maxlength to say so.
CUTTING = page_with(
    "<input id='m'><script>document.getElementById('m').addEventListener('input', e => "
    "{ e.target.value = e.target.value.slice(0, 10); });</script>"
)


@needs_chrome
def test_a_field_that_cuts_the_text_in_script_gets_it_without_spaces(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await type_phone(page)
        return await keep_typed_text(page, FIELD, PHONE), await page.evaluate("document.getElementById('m').value")

    note, value = on_page(CUTTING, tmp_path, check)
    assert note == "the field cut the text off, so it was typed again without spaces"
    assert value == "0491570156"


@needs_chrome
def test_a_field_too_short_for_any_form_is_reported(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await type_phone(page)
        return await keep_typed_text(page, FIELD, PHONE)

    note = on_page(page_with("<input id='m' maxlength='8'>"), tmp_path, check)
    assert note == (
        "the field did not keep the typed text (it holds 8 of 10 characters, even typed key by key or without spaces)"
    )


@needs_chrome
def test_the_log_counts_letters_and_digits(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def check(page: Any) -> Any:
        await type_phone(page)
        return await keep_typed_text(page, FIELD, PHONE)

    with caplog.at_level(logging.INFO, logger=navigator.__name__):
        on_page(page_with("<input id='m' maxlength='10'>"), tmp_path, check)
    assert "The field kept 8 of 10 characters; typing it again key by key (without spaces if need be)" in caplog.text


def run(instruction: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    acted: list[str] = []

    async def fake_act(_stagehand: Any, _page: Any, text: str, **_kwargs: Any) -> ActOutcome:
        acted.append(text)
        return ActOutcome(True, "typed")

    monkeypatch.setattr(navigator, "cdp_act", fake_act)
    decision = navigator.NextAction(instruction=instruction)
    asyncio.run(navigator.do_step(None, None, decision, NavigatorConfig().context(), Observation()))
    return acted


@pytest.mark.parametrize(
    "instruction",
    ["Type '0491570101' into the 'Mobile number' textbox.", "Type '+61 491 570 101' into the 'Phone' field",
     "Type 'someone@mail.com' into the 'Email address' field"],
)  # fmt: skip
def test_a_made_up_phone_or_email_is_refused(instruction: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SelfExplainedRefusal, match=r"^never type a (phone|email) of your own: type %(phone|email)%"):
        run(instruction, monkeypatch)


def test_placeholders_and_other_numbers_are_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert run("Type %phone% into the 'Mobile number' textbox", monkeypatch)
    assert run("Type '2615' into the 'Postcode' field", monkeypatch)
    assert run("Type '12345678' into the 'Order number' field", monkeypatch)


def test_the_number_without_spaces_stays_a_placeholder_in_the_prompt() -> None:
    dom = {"controls": [{"tag": "input", "type": "tel", "label": "Mobile number", "value": "0491570156"}]}
    assert "'Mobile number' = '%phone%'" in form_state(dom, NavigatorConfig().context()["persona"])


# Angular with updateOn 'blur': the field stays ng-invalid while it has the focus, and is checked when it loses it.
CHECKED_ON_BLUR = page_with(
    "<input id='m' type='tel' class='ng-invalid'>"
    "<script>const m = document.getElementById('m'); m.addEventListener('blur', () => {"
    " m.className = /^\\d{9}$/.test(m.value) ? 'ng-valid' : 'ng-invalid'; });</script>"
)


@needs_chrome
def test_a_field_checked_on_blur_is_not_typed_again(tmp_path: Path) -> None:
    """Anaconda's mobile took '491570156' but read invalid while focused; the retype then wrote '0491570156'."""

    async def check(page: Any) -> Any:
        await page.evaluate("(() => { const f = document.getElementById('m'); f.focus(); f.value = '491570156'; })()")
        note = await keep_typed_text(page, FIELD, "491570156")
        return note, await page.evaluate("document.getElementById('m').className")

    assert on_page(CHECKED_ON_BLUR, tmp_path, check) == (None, "ng-valid")
