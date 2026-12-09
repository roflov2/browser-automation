"""A field marked invalid that already holds the shopper's own detail is not a reason to stay off the forward button;
the page is made to check it again once; the whole address is not typed into the optional second line (Phase 5 #14).
A delivery form was complete with 'Continue to Payment' first in the list, but its email field, holding the test
email, still carried an 'invalid' mark from an earlier attempt: the form state said to fix field errors first, the
model retyped the email and then left the step, and refilled the form from the start."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import scan_dom
from checkout_navigator.engine.classifier import form_blockers, form_state, street_part_refusal

PERSONA = NavigatorConfig().context()["persona"]
EMAIL = PERSONA["email"]


def email_field(value: str) -> dict[str, Any]:
    return {"tag": "input", "type": "email", "label": "Email address*", "value": value, "error": "invalid",
            "required": True, "xpath": "/e"}  # fmt: skip


def test_a_stale_mark_on_the_test_email_is_not_a_field_error() -> None:
    go = {"tag": "button", "text": "Continue to Payment", "xpath": "/b"}
    state = form_state({"controls": [email_field(EMAIL), go]}, PERSONA)
    assert "Field errors" not in state
    assert "'Email address*' already holds the shopper's own detail" in state and "forward button" in state
    assert form_blockers({"controls": [email_field(EMAIL)]}, persona=PERSONA) == []
    wrong = form_state({"controls": [email_field("tester@exmple"), go]}, PERSONA)
    assert "Field errors" in wrong and "already holds" not in wrong
    assert form_blockers({"controls": [email_field(EMAIL)]})  # without the persona nothing is set apart


FORM = f"""<!doctype html><html><body><form><label>Email address*
<input id="email" type="email" value="{EMAIL}" aria-invalid="true"></label>
<span id="err">Please enter a valid email</span><button type="button">Continue to Payment</button></form>
<script>const f = document.getElementById('email');
f.addEventListener('blur', () => {{ if (f.checkValidity()) {{ f.removeAttribute('aria-invalid');
  document.getElementById('err').remove(); }} }});</script></body></html>"""


@needs_chrome
def test_the_navigator_makes_the_page_check_the_field_again(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[bool, bool, str, str]:
        before = await scan_dom(page)
        context: dict[str, Any] = {"persona": PERSONA}
        touched = await navigator._revalidate_stale(page, before, context)
        again = await navigator._revalidate_stale(page, before, context)  # once per field
        after = await scan_dom(page)
        error = next(str(c.get("error") or "") for c in before["controls"] if c.get("tag") == "input")
        left = next(str(c.get("error") or "") for c in after["controls"] if c.get("tag") == "input")
        return touched, again, error, left

    touched, again, error, left = on_page(FORM, tmp_path, check)
    assert error and touched and not again and left == ""


@pytest.mark.parametrize(
    ("instruction", "refused"),
    [
        ("Type %address% into the 'Address line 2' field", True),
        ("Type %street_address% into the 'Apartment, suite, etc. (optional)' field", True),
        ("Type %street_address% into the 'Address line 1*' field", False),
        ("Type %street_address% into the 'Unit and street address' field", False),
        ("Type %building% into the 'Address line 2' field", False),  # its own refusal (an unknown placeholder)
    ],
)
def test_the_whole_address_is_not_typed_into_line_2(instruction: str, refused: bool) -> None:
    refusal = street_part_refusal(instruction, None, PERSONA)
    assert (refusal is not None and "leave it empty" in refusal) is refused


def test_blur_settles_without_a_page() -> None:
    assert asyncio.run(navigator._revalidate_stale(None, {"controls": []}, {})) is False
