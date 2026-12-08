"""Form feedback: field validation errors reach the decision prompt first, a disabled submit is refused with what
blocks it, and a click that changed nothing twice on a page is not pressed a third time."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import (
    Observation,
    SelfExplainedRefusal,
    TargetDisabled,
    element_disabled,
    scan_dom,
)
from checkout_navigator.engine.classifier import NextAction, form_blockers, form_state
from checkout_navigator.engine.navigator import RepeatGuard, click_key

FORM = """<!doctype html><html><body><form>
  <div class="field"><label for="email">Email</label><input id="email" value="a@b.co"
      aria-describedby="email-hint"><span id="email-hint">We'll send your receipt here</span></div>
  <div class="field"><label for="postcode">Postcode</label>
    <input id="postcode" value="2615" aria-invalid="true" aria-describedby="pc-err">
    <span id="pc-err">Enter a valid postal code for New South Wales</span></div>
  <div class="field"><label for="suburb">Suburb</label><input id="suburb" value="">
    <div class="field__error-message">Suburb is required</div></div>
  <div class="field"><label for="phone">Phone</label><input id="phone" value="0491570156"></div>
  <div class="field"><label for="city">City</label><input id="city" value="x" aria-invalid="true"></div>
  <button id="go" type="button" disabled>Continue to shipping</button>
  <button id="aria-go" type="button" aria-disabled="true">Proceed to Delivery Options</button>
  <button id="ok" type="button">Back</button>
</form></body></html>"""


@needs_chrome
def test_the_scan_reads_each_fields_error(tmp_path: Path) -> None:
    dom = on_page(FORM, tmp_path, scan_dom)
    errors = {c["label"].split(" | ")[0]: c.get("error", "") for c in dom["controls"] if c["tag"] == "input"}
    assert errors == {
        "Email": "",  # a hint, not an error: the field is not invalid and the hint does not look like one
        "Postcode": "Enter a valid postal code for New South Wales",
        "Suburb": "Suburb is required",
        "Phone": "",
        "City": "invalid",
    }
    state = form_state(dom)
    assert state.splitlines()[0] == (
        "- Field errors (fix these before any submit button): 'Postcode' — \"Enter a valid postal code for New South "
        "Wales\"; 'Suburb' — \"Suburb is required\"; 'City' — invalid"
    )


@needs_chrome
def test_disabled_buttons_are_told_apart(tmp_path: Path) -> None:
    async def check(page: Any) -> list[bool]:
        return [await element_disabled(page, f"xpath=//*[@id='{i}']") for i in ("go", "aria-go", "ok")]

    assert on_page(FORM, tmp_path, check) == [True, True, False]


def test_form_blockers_lead_with_errors_and_the_address_lookup() -> None:
    dom = {"controls": [
        {"tag": "input", "label": "Postcode", "value": "2615", "error": "Enter a valid postcode"},
        {"tag": "input", "label": "First name", "value": "", "required": True},
    ]}  # fmt: skip
    assert form_blockers(dom, address_pending=True) == [
        "field errors: 'Postcode' — \"Enter a valid postcode\"",
        "the address lookup is not finished (pick its suggestion)",
        "required but empty: 'First name'",
    ]
    assert form_blockers({"controls": []}) == []
    assert "Address lookup not finished" in form_state({"controls": []}, address_pending=True)


def submit(selector: str = "xpath=/html/body/form/button[1]") -> NextAction:
    target = Action(selector=selector, description="Continue to shipping button", method="click", arguments=[])
    return NextAction(instruction="Click the 'Continue to shipping' button", target=target)


def test_a_disabled_submit_is_refused_with_what_blocks_the_form(monkeypatch: pytest.MonkeyPatch) -> None:
    async def disabled_act(*_args: Any, **_kwargs: Any) -> Any:
        raise TargetDisabled("Continue to shipping button")

    monkeypatch.setattr(navigator, "cdp_act", disabled_act)
    observed = Observation(dom={"controls": [{"tag": "input", "label": "Postcode", "error": "Enter a valid postcode"}]})
    with pytest.raises(SelfExplainedRefusal) as refused:
        asyncio.run(navigator.do_step(None, None, submit(), {"persona": {}}, observed))
    assert str(refused.value) == (
        "'Continue to shipping button' is disabled until the form is finished: field errors: 'Postcode' — "
        '"Enter a valid postcode". Fix those first'
    )
    with pytest.raises(SelfExplainedRefusal, match="a required field or choice is still unfinished"):
        asyncio.run(navigator.do_step(None, None, submit(), {"persona": {}}, Observation()))


def test_click_keys() -> None:
    assert click_key(submit()) == "xpath=/html/body/form/button[1]"
    assert click_key(NextAction(instruction="Click the 'Continue' button")) == "continue"
    assert click_key(NextAction(instruction="Type %email% into the 'Email' field")) == ""


def test_a_click_that_changed_nothing_twice_is_not_pressed_again() -> None:
    guard, url, press = RepeatGuard(), "https://shop.example/checkout", submit()
    guard.record(url, press, "step 3: Click the 'Continue to shipping' button -> ok")  # it showed an error
    for step in (4, 5):
        assert not guard.refused(url, press)
        guard.record(url, press, f"step {step}: Click the 'Continue to shipping' button -> no visible effect (same page)")
    assert guard.refused(url, press)
    assert not guard.refused("https://shop.example/other", press)


def test_another_step_that_changes_the_page_lets_it_be_pressed_again() -> None:
    guard, url, press = RepeatGuard(), "https://shop.example/checkout", submit()
    for step in (4, 5):
        guard.record(url, press, f"step {step}: Click the 'Continue to shipping' button -> no effect")
    fix = NextAction(instruction="Type '2615' into the 'Postcode' field")
    guard.record(url, fix, "step 6: Type '2615' into the 'Postcode' field -> ok")
    assert not guard.refused(url, press)


def test_the_loop_refuses_the_third_press_naming_the_errors() -> None:
    url = "https://shop.example/checkout"
    guard = RepeatGuard(url=url, misses={"xpath=/html/body/form/button[1]": 2})
    context = {"repeats": guard}
    observed = Observation(url=url, dom={"controls": [{"tag": "input", "label": "Postcode", "error": "Enter a valid postcode"}]})
    history: list[str] = []
    entry = navigator.EntryClassification(archetype=None)
    assert asyncio.run(navigator._act(None, None, 7, submit(), observed, context, entry, history)) is None
    assert history == [
        "step 7: Click the 'Continue to shipping' button refused: it was pressed 2 times on this page with no effect; "
        "don't press it again. The form is not finished: field errors: 'Postcode' — \"Enter a valid postcode\". Fix "
        "those first"
    ]


def test_a_chat_box_is_not_a_required_form_field() -> None:
    from checkout_navigator.engine.classifier import form_blockers  # noqa: PLC0415

    chat = {"tag": "input", "type": "text", "label": "Ask me a question", "required": True, "value": ""}
    assert form_blockers({"controls": [chat]}) == []


def _page(url: str, *names: str, errors: tuple[str, ...] = ()) -> Observation:
    actions = [SimpleNamespace(description=name, method="click") for name in names]
    return Observation(actions=actions, url=url, dom={"page_errors": list(errors)})


def test_a_click_noted_ok_that_left_the_page_as_it_was_twice_is_refused() -> None:
    """A minimum-order banner: 'Continue' was noted '-> ok' every time, and the page never changed."""
    guard, url = RepeatGuard(), "https://shop.example/cart"
    press = NextAction(instruction="Click the 'Continue' button")
    same = _page(url, "'Continue' button", "'Remove' button")
    for step in (4, 5):
        guard.settle(same)
        assert not guard.refused(url, press)
        guard.record(url, press, f"step {step}: Click the 'Continue' button -> ok", same)
    guard.settle(same)
    assert guard.refused(url, press)


def test_a_click_that_changed_the_elements_is_not() -> None:
    guard, url = RepeatGuard(), "https://shop.example/cart"
    press = NextAction(instruction="Click the '+' button")
    for step, quantity in ((4, "1"), (5, "2"), (6, "3")):
        observed = Observation(url=url, dom={"controls": [{"tag": "input", "label": "Quantity", "value": quantity}]})
        guard.settle(observed)
        assert not guard.refused(url, press)
        guard.record(url, press, f"step {step}: Click the '+' button -> ok", observed)


def test_a_typing_step_between_lets_it_be_pressed_again() -> None:
    guard, url = RepeatGuard(), "https://shop.example/cart"
    press = NextAction(instruction="Click the 'Continue' button")
    same = _page(url, "'Continue' button")
    for step in (4, 5):
        guard.settle(same)
        guard.record(url, press, f"step {step}: Click the 'Continue' button -> ok", same)
    guard.settle(same)
    guard.record(url, NextAction(instruction="Type %postcode% into the 'Postcode' field"), "step 6: ... -> ok", same)
    assert not guard.refused(url, press)


def test_the_refusal_quotes_the_page_error() -> None:
    url = "https://shop.example/cart"
    observed = _page(url, "'Continue' button", errors=("Your order must include $20 or more of shippable items.",))
    message = navigator.repeat_message(NextAction(instruction="Click the 'Continue' button"), observed, {}, 2)
    assert "The page says 'Your order must include $20 or more of shippable items.'" in message
