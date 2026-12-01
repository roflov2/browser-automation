"""A click on a pick-one option (a size, a colour) that does not select it: `cdp_act` notices, clicks the option
once directly, and names it in `unchosen` if it is still not selected; the step history then says 'no effect', so
RepeatGuard stops a third press. Checkboxes and plain buttons are never clicked twice."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
from browser_page import chrome_path, needs_chrome
from stagehand._generated.models import Action

from checkout_navigator.engine.cdp_guard import (
    JS_SCAN,
    ActOutcome,
    Observation,
    cdp_act,
    choice_state,
    keep_loopback_off_proxy,
)
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.navigator import NO_EFFECT_NOTE, UNCHOSEN_NOTE, RepeatGuard, repeat_message

SIZES = ("Bath Towel", "Bath Sheet", "Hand Towel")


def picker(handler: str, role: str = "radio", extra: str = "") -> str:
    """A Radix-style size picker: buttons with role=radio inside a radiogroup, and a 'Size' label before it."""
    buttons = "".join(
        f'<button type="button" role="{role}" aria-checked="false" data-state="unchecked" value="{s}" '
        f'aria-label="{s}" class="item"><span>{s}</span></button>'
        for s in SIZES
    )
    return f"""<html><body><h1>Towel</h1><p>{"text " * 60}</p>
<div>Size</div><div id="size" role="radiogroup">{buttons}</div>{extra}
<button id="add">Add to Bag</button>
<script>
const choose = b => {{ for (const o of document.querySelectorAll('[role={role}]')) {{
    const on = o === b; o.setAttribute('aria-checked', String(on)); o.setAttribute('data-state', on ? 'checked' : 'unchecked'); }} }};
{handler}
</script></body></html>"""


WORKING = "document.querySelectorAll('[role=radio]').forEach(b => b.addEventListener('click', () => choose(b)));"
DEAD = ""
# Accepts only a click with detail 0 (el.click()), not a real mouse click (detail 1).
DIRECT_ONLY = "document.querySelectorAll('[role=radio]').forEach(b => b.addEventListener('click', e => { if (e.detail === 0) choose(b); }));"
SPAN = "/html[1]/body[1]/div[2]/button[1]/span[1]"  # the label inside 'Bath Towel'
BUTTON = "/html[1]/body[1]/div[2]/button[1]"


def click(selector: str) -> Action:
    return Action(selector=f"xpath={selector}", description="Bath Towel", method="click", arguments=[])


def run_act(html: str, tmp: Path, selector: str) -> tuple[ActOutcome, Any]:
    """Open `html` and click `selector` through the engine's own cdp_act (an explicit Action: no model call)."""
    from stagehand import Stagehand, local_browser  # noqa: PLC0415 - only for the browser tests

    async def run() -> tuple[ActOutcome, Any]:
        keep_loopback_off_proxy()
        (tmp / "page.html").write_text(html, encoding="utf-8")
        browser = await local_browser.launch(
            headless=True, executable_path=chrome_path(), chromium_sandbox=False, user_data_dir=str(tmp / "profile"),
            viewport_width=1000, viewport_height=700,
        )  # fmt: skip

        async def no_model(_params: Any) -> Any:
            raise AssertionError("no model call is expected in a browser test")

        try:
            stagehand = await Stagehand.create(browser=browser, model=no_model)
            page = await browser.context.new_page()
            await browser.context.set_active_page(page)
            await page.goto((tmp / "page.html").as_uri())
            outcome = await cdp_act(stagehand, page, "Click 'Bath Towel'", action=click(selector))
            return outcome, await page.evaluate(
                "Array.from(document.querySelectorAll('[aria-checked]')).map(b => b.getAttribute('aria-checked'))"
            )
        finally:
            await browser.close()

    return asyncio.run(run())


@needs_chrome
def test_a_working_picker_needs_no_second_click(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="checkout_navigator.engine.cdp_guard")
    outcome, checked = run_act(picker(WORKING), tmp_path, SPAN)
    assert outcome.success and outcome.unchosen == ""
    assert checked == ["true", "false", "false"]
    assert "direct click" not in caplog.text
    assert "(choice 'Bath Towel': unchecked -> checked)" in caplog.text


@needs_chrome
def test_a_dead_picker_is_reported_unchosen(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="checkout_navigator.engine.cdp_guard")
    outcome, checked = run_act(picker(DEAD), tmp_path, SPAN)
    assert outcome.unchosen == "Bath Towel"
    assert checked == ["false", "false", "false"]
    assert "'Bath Towel' was clicked but is still not selected; trying a direct click" in caplog.text
    assert "(choice 'Bath Towel': unchecked -> unchecked)" in caplog.text


@needs_chrome
def test_a_picker_that_takes_only_a_direct_click_is_selected(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="checkout_navigator.engine.cdp_guard")
    outcome, checked = run_act(picker(DIRECT_ONLY), tmp_path, SPAN)
    assert outcome.unchosen == ""
    assert checked == ["true", "false", "false"]
    assert "trying a direct click" in caplog.text and "selected by a direct click" in caplog.text


@needs_chrome
def test_a_checkbox_that_ignores_clicks_is_not_clicked_again(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="checkout_navigator.engine.cdp_guard")
    clicks = "<script>window.clicks = 0; document.querySelectorAll('[role=checkbox]').forEach(b => b.addEventListener('click', () => window.clicks++));</script>"
    html = picker(DEAD, role="checkbox", extra=clicks).replace('role="radiogroup"', 'role="group"')
    outcome, checked = run_act(html, tmp_path, BUTTON)
    assert outcome.unchosen == "" and checked == ["false", "false", "false"]
    assert "direct click" not in caplog.text


@needs_chrome
def test_a_plain_button_is_not_a_choice(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="checkout_navigator.engine.cdp_guard")
    outcome, _ = run_act(picker(WORKING), tmp_path, "//*[@id='add']")
    assert outcome.success and outcome.unchosen == ""
    assert "choice" not in caplog.text and "direct click" not in caplog.text


@needs_chrome
def test_class_only_and_fieldset_buttons_are_not_checked(tmp_path: Path) -> None:
    """A size button that marks its choice only with a CSS class, or a plain button in a <fieldset>, has no state
    the DOM shows: choice_state says None, so its click is never doubted (or repeated)."""
    from browser_page import on_page  # noqa: PLC0415

    html = """<html><body><fieldset><legend>Size</legend><button class="size">S</button><button class="size">M</button>
    <button id="go">Continue</button></fieldset>
    <div role="radiogroup"><label><input type="radio" name="ship" value="x1"> Standard</label></div></body></html>"""

    async def check(page: Any) -> list[Any]:
        return [await choice_state(page, f"xpath={x}") for x in (
            "/html[1]/body[1]/fieldset[1]/button[1]", "//*[@id='go']", "/html[1]/body[1]/div[1]/label[1]",
        )]  # fmt: skip

    assert on_page(html, tmp_path, check) == [None, None, {"checked": False, "name": "Standard"}]


@needs_chrome
def test_the_scan_reads_data_state_and_the_size_group(tmp_path: Path) -> None:
    from browser_page import on_page  # noqa: PLC0415

    from checkout_navigator.engine.classifier import form_state  # noqa: PLC0415

    html = picker(WORKING).replace('aria-checked="false" ', "")  # a library that sets only data-state

    async def check(page: Any) -> dict[str, Any]:
        await page.evaluate("document.querySelectorAll('[role=radio]')[1].setAttribute('data-state', 'checked')")
        dom = await page.evaluate(JS_SCAN)
        return dom

    dom = on_page(html, tmp_path, check)
    sizes = [c for c in dom["controls"] if c.get("role") == "radio"]
    assert [c["checked"] for c in sizes] == [False, True, False]
    assert {c["group"] for c in sizes} == {"Size"}
    assert "Already selected: 'Size' = 'Bath Sheet'" in form_state(dom, url="https://shop.example/p/towel")


def test_an_unchosen_option_stops_a_third_press() -> None:
    url = "https://shop.example/p/towel"
    press = NextAction(instruction="Click the radiobutton 'Bath Towel' in the 'Size' group", target=click(SPAN))
    note = UNCHOSEN_NOTE.format(name="Bath Towel")
    assert note.startswith("no effect") and NO_EFFECT_NOTE.search(f"-> {note}")
    guard = RepeatGuard()
    for step in (2, 13):
        assert not guard.refused(url, press)
        guard.record(url, press, f"step {step}: {press.instruction} -> {note}")
    assert guard.refused(url, press)
    message = repeat_message(press, Observation(url=url), {}, guard.limit, unchosen=True)
    assert message.endswith("Choose another option of that group, or another colour")
