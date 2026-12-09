"""One decision fills a contact / address form (Phase 6 #6). Every checkout spent a step per field (5-8 steps a
run); one ran out one Continue short of payment. After the model types one shopper detail, the run fills the form's
other empty fields that ask for a detail the shopper has."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.config import DEFAULT_PERSONA, address_parts
from checkout_navigator.engine.form_fill import fill_rest_of_form, starts_fill

PERSONA = {**DEFAULT_PERSONA, "address": "1 Example Place, Latham ACT 2615", **address_parts("1 Example Place, Latham ACT 2615")}
FORM = """<!doctype html><html><body><main><h1>Delivery details</h1><form>
<label>First name <input id="first" autocomplete="given-name"></label>
<label>Last name <input id="last"></label><label>Email <input id="email" type="email"></label>
<label>Mobile <input id="phone" type="tel"></label><label>Company (optional) <input id="company"></label>
<label>Street address <input id="street"></label><label>Suburb <input id="suburb"></label>
<label>State <select id="state"><option value="">Select</option><option value="NSW">New South Wales</option>
<option value="ACT">Australian Capital Territory</option></select></label>
<label>Postcode <input id="postcode"></label><button type="submit">Continue</button></form>{login}</main></body></html>"""
IDS = ("first", "last", "email", "phone", "company", "street", "suburb", "state", "postcode")


def _fill(html: str, tmp: Path) -> tuple[str | None, dict[str, str]]:
    async def check(page: Any) -> tuple[str | None, dict[str, str]]:
        await page.evaluate("document.getElementById('first').value = 'Alex'")
        note = await fill_rest_of_form(page, "xpath=/html[1]/body[1]/main[1]/form[1]/label[1]/input[1]", PERSONA)
        values = await page.evaluate(f"Object.fromEntries({list(IDS)!r}.map(id => [id, document.getElementById(id).value]))")
        return note, values

    return on_page(html, tmp, check, viewport=(1000, 1400))


@needs_chrome
def test_one_typed_detail_fills_the_rest_of_the_form(tmp_path: Path) -> None:
    note, values = _fill(FORM.format(login=""), tmp_path)
    assert values == {"first": "Alex", "last": "Testbooking", "email": PERSONA["email"], "phone": "0491570156",
                      "company": "", "street": "1 Example Place", "suburb": "Latham", "state": "ACT",
                      "postcode": "2615"}  # fmt: skip
    assert note is not None and "'Last name'" in note and "'Postcode'" in note and "Company" not in note


@needs_chrome
def test_a_sign_in_form_is_never_filled(tmp_path: Path) -> None:
    html = FORM.format(login="").replace("</form>", '<label>Password <input type="password"></label></form>')
    note, values = _fill(html, tmp_path)
    assert note is None and values["last"] == ""


def test_only_a_shopper_detail_starts_a_fill() -> None:
    assert starts_fill("%first_name%") and starts_fill("%email%") and starts_fill("%postcode%")
    assert not starts_fill("%address%") and not starts_fill("2615") and not starts_fill("%state%")
