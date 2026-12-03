"""A dropdown choice reaches a form that checks its fields when they lose focus (cdp_guard.py)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import JS_TOUCH_SELECT

# Priceline's State: Angular with updateOn 'blur'. The choice counts only once the select has lost the focus.
CHECKED_ON_BLUR = """<!doctype html><html><body><form><select id="s"><option value="">State</option>
<option>Australian Capital Territory</option></select><button id="go" disabled>Continue to payment</button></form>
<script>const s = document.getElementById('s');
s.addEventListener('blur', () => { document.getElementById('go').disabled = !s.value; });</script></body></html>"""


@needs_chrome
def test_a_chosen_option_is_taken_by_a_form_that_checks_on_blur(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        await page.evaluate("document.getElementById('s').selectedIndex = 1")  # what an automated select does
        before = await page.evaluate("document.getElementById('go').disabled")
        touched = await page.evaluate(f"{JS_TOUCH_SELECT}({json.dumps('//select[@id=' + chr(39) + 's' + chr(39) + ']')})")
        return before, touched, await page.evaluate("document.getElementById('go').disabled")

    assert on_page(CHECKED_ON_BLUR, tmp_path, check) == (True, True, False)


# Priceline's delivery radios: none chosen, every one marked aria-checked="true" by the page's template.
STALE_ARIA = """<!doctype html><html><body><form>
<label><input type="radio" name="m" role="radio" aria-checked="true"> Standard Delivery</label>
<label><input type="radio" name="m" role="radio" aria-checked="true"> Fast Delivery</label>
<div role="radio" aria-checked="true" tabindex="0">Express</div></form></body></html>"""


@needs_chrome
def test_a_native_radio_is_read_by_its_own_state_not_its_aria(tmp_path: Path) -> None:
    from checkout_navigator.engine.cdp_guard import scan_dom  # noqa: PLC0415

    async def check(page: Any) -> Any:
        dom = await scan_dom(page)
        return sorted((c.get("label") or c.get("text"), c.get("checked")) for c in dom["controls"])

    found = dict(on_page(STALE_ARIA, tmp_path, check))
    assert found["m | Standard Delivery"] is False and found["m | Fast Delivery"] is False
    assert found["Express"] is True  # a custom radio has only its aria state


@needs_chrome
def test_an_input_with_an_unknown_type_is_a_text_field(tmp_path: Path) -> None:
    """Priceline's First name is <input type="name">: the browser makes it a text field, and so must the listing."""
    from checkout_navigator.engine.cdp_guard import scan_dom  # noqa: PLC0415
    from checkout_navigator.engine.dom_elements import dom_actions  # noqa: PLC0415

    html = """<!doctype html><html><body><form><label>First name <input type="name" name="firstName"></label>
    <label>Phone <input type="text" name="mobile"></label></form></body></html>"""

    async def check(page: Any) -> Any:
        return [a.method for a in dom_actions(await scan_dom(page))]

    assert on_page(html, tmp_path, check) == ["fill", "fill"]
