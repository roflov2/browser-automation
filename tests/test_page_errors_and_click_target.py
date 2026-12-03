"""Page messages that belong to no field reach the form state and the refusals, and a click that lands beside its
button (on the text holding the Terms & Conditions link) is moved to the button, or refused when there is none."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.engine.cdp_guard import (
    Observation,
    TargetNotClickable,
    cdp_act,
    compute_dom_hash,
    retarget_click,
    scan_dom,
)
from checkout_navigator.engine.classifier import form_blockers, form_state
from checkout_navigator.engine.navigator import Stagnation

# Bunnings' "1. Review cart" after 'Continue to checkout' was pressed with no shopping method chosen: two cards that
# are not inputs, a red line under them, and "By continuing I accept ..." above each 'Continue to checkout'.
TERMS_LINE = (
    "<div>By continuing I accept Bunnings' <a href='terms.html'>Terms &amp; Conditions</a> and "
    "<a href='privacy.html'>Privacy Policy</a>.</div>"
)
REVIEW_CART = f"""<!doctype html><html><body style="margin:0;font:16px sans-serif">
<main style="display:flex">
  <section id="cart" style="width:600px">
    <h1>1. Review cart</h1>
    <h2>Shopping method</h2>
    <div style="display:flex; gap:8px">
      <div class="method-card method-card--error" tabindex="0"><p>Click &amp; Collect</p><p>All items eligible</p></div>
      <div class="method-card method-card--error" tabindex="0"><p>Delivery</p><p>All items eligible</p></div>
    </div>
    <p style="color:#d00"><span aria-hidden="true">!</span> Please select a <b>shopping method</b></p>
    <p>Fields marked * are required</p>
    <div class="field"><label for="pc">Postcode</label><input id="pc" aria-invalid="true">
      <div class="field-error">Postcode is required</div></div>
    <label for="m">Please enter your mobile</label><input id="m" value="0491570156">
    <div id="items-footer"><div>{TERMS_LINE}</div><div><button type="button">Continue to checkout</button></div></div>
  </section>
  <aside id="summary" style="width:300px">
    <h2>Order summary</h2>
    <div role="alert">Something went wrong, please retry.</div>
    <div id="summary-footer"><div><div>{TERMS_LINE}</div></div>
      <div><button type="button" id="go">Continue to checkout <span id="inner">→</span></button></div></div>
  </aside>
</main>
<p id="plain" style="margin-top:40px">Free delivery on orders over $99</p>
<div id="pointer" style="cursor:pointer">Continue to checkout</div>
</body></html>"""
SUMMARY_TERMS = "xpath=//*[@id='summary-footer']/div[1]/div[1]"
SUMMARY_BUTTON = "/html[1]/body[1]/main[1]/aside[1]/div[2]/div[2]/button[1]"


@needs_chrome
def test_messages_that_belong_to_no_field_are_read(tmp_path: Path) -> None:
    dom = on_page(REVIEW_CART, tmp_path, scan_dom)
    assert dom["page_errors"] == ["Something went wrong, please retry.", "Please select a shopping method"]
    assert [c.get("error") for c in dom["controls"] if c["tag"] == "input"] == ["Postcode is required", None]
    state = form_state(dom)
    assert state.splitlines()[:2] == [
        "- Field errors (fix these before any submit button): 'Postcode' — \"Postcode is required\"",
        '- Page messages (why a button may do nothing; deal with them before pressing it again): "Something went '
        'wrong, please retry."; "Please select a shopping method"',
    ]
    assert form_blockers(dom)[:2] == [
        "field errors: 'Postcode' — \"Postcode is required\"",
        'the page says: "Something went wrong, please retry."; "Please select a shopping method"',
    ]
    assert 'the page says: "Something went wrong' in Stagnation(count=3).message(Observation(dom=dom))


def test_a_new_page_message_changes_the_hash() -> None:
    dom: dict[str, Any] = {"controls": [], "headings": ["Review cart"]}
    before = compute_dom_hash(Observation(dom=dom))
    assert compute_dom_hash(Observation(dom={**dom, "page_errors": ["Please select a shopping method"]})) != before


def click(selector: str) -> Action:
    return Action(
        selector=selector, description="A button labeled 'Continue to checkout'", method="click", arguments=[]
    )


def retargeted(tmp_path: Path, html: str, selector: str, labels: list[str]) -> str:
    async def check(page: Any) -> str:
        return str((await retarget_click(page, click(selector), labels)).selector)

    return on_page(html, tmp_path, check)


@needs_chrome
@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        (SUMMARY_TERMS, f"xpath={SUMMARY_BUTTON}"),  # the text block beside the button: the button nearest to it
        ("xpath=//*[@id='summary-footer']//a[1]", f"xpath={SUMMARY_BUTTON}"),  # the Terms link itself
        ("xpath=//*[@id='inner']", "xpath=//*[@id='inner']"),  # inside the button: fine
        ("xpath=//*[@id='pointer']", "xpath=//*[@id='pointer']"),  # plain text that looks clickable
    ],
)
def test_a_click_beside_its_button_goes_to_the_button(tmp_path: Path, selector: str, expected: str) -> None:
    assert retargeted(tmp_path, REVIEW_CART, selector, ["Continue to checkout"]) == expected


@needs_chrome
def test_plain_text_moves_to_a_nearby_button_and_is_left_alone_without_one(tmp_path: Path) -> None:
    assert retargeted(tmp_path, REVIEW_CART, "xpath=//*[@id='plain']", ["Continue to checkout"]).endswith("button[1]")
    no_button = "<!doctype html><html><body><p id='plain'>Continue to checkout</p></body></html>"
    assert retargeted(tmp_path, no_button, "xpath=//*[@id='plain']", ["Continue"]) == "xpath=//*[@id='plain']"


@needs_chrome
def test_no_check_for_a_terms_label_or_without_labels(tmp_path: Path) -> None:
    assert retargeted(tmp_path, REVIEW_CART, SUMMARY_TERMS, ["Terms & Conditions"]) == SUMMARY_TERMS
    assert retargeted(tmp_path, REVIEW_CART, SUMMARY_TERMS, []) == SUMMARY_TERMS


@needs_chrome
def test_a_terms_click_with_no_button_near_is_refused(tmp_path: Path) -> None:
    html = f"<!doctype html><html><body><div id='terms'>{TERMS_LINE}</div></body></html>"
    with pytest.raises(TargetNotClickable, match=(
        r"^the element found for 'Continue to checkout' is text holding the 'Terms & Conditions' link, not the "
        r"'Continue to checkout' button: clicking it would open that page\. Choose the 'Continue to checkout' button "
        r"itself \(scroll to it if it is not listed\)$"
    )):  # fmt: skip
        retargeted(tmp_path, html, "xpath=//*[@id='terms']/div[1]", ["Continue to checkout"])


class FakeStagehand:
    def __init__(self) -> None:
        self.acted: list[str] = []

    async def act(self, action: Any, **_options: Any) -> Any:
        self.acted.append(str(action.selector))
        return SimpleNamespace(data=SimpleNamespace(success=True, action_description="clicked"))


@needs_chrome
def test_cdp_act_clicks_the_button_and_the_brake_sees_it(tmp_path: Path) -> None:
    stagehand = FakeStagehand()

    async def check(page: Any) -> Any:
        return await cdp_act(stagehand, page, "Click the 'Continue to checkout' button", action=click(SUMMARY_TERMS),
                             labels=["Continue to checkout"], settle_after=False)  # fmt: skip

    outcome = on_page(REVIEW_CART, tmp_path, check)
    assert stagehand.acted == [f"xpath={SUMMARY_BUTTON}"]
    assert outcome.selector == f"xpath={SUMMARY_BUTTON}"


# Anaconda's guest form: novalidate (its own code checks the fields) and every input carries an empty pattern="",
# so the browser calls any typed text a mismatch.
OWN_CHECKS = """<!doctype html><html><body><form {attrs}>
<label for="f">First Name</label><input id="f" type="text" pattern="">
<label for="l">Last Name</label><input id="l" type="text" pattern=""></form></body></html>"""


@needs_chrome
@pytest.mark.parametrize(("attrs", "error"), [("novalidate", None), ("", "invalid")])
def test_the_browsers_own_check_counts_only_where_the_form_uses_it(tmp_path: Path, attrs: str, error: str) -> None:
    async def check(page: Any) -> Any:
        await page.click(100, 100)
        await page.evaluate("document.getElementById('f').focus()")
        await page.type("Alex", delay=10)
        await page.key_press("Tab")
        dom = await scan_dom(page)
        return next(c.get("error") or None for c in dom["controls"] if c.get("label") == "First Name")

    assert on_page(OWN_CHECKS.format(attrs=attrs), tmp_path, check) == error
