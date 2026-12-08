"""A styled dropdown (18a): its native <select> is hidden and a focusable box beside it is what a shopper clicks.
The scan lists the select as a dropdown, with the box as its position and click proxy, and choosing from it sets the
select's value and sends change."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import _choose_styled_option, scan_dom
from checkout_navigator.engine.dom_elements import dom_actions

FORM = """<!doctype html><html><body><main><h1>Delivery address</h1>
<label for="state">State</label>
<select id="state" name="state" required style="display:none">
  <option value="">Please select</option><option value="NSW">New South Wales</option>
  <option value="ACT">Australian Capital Territory</option><option value="VIC" disabled>Victoria</option>
</select>
<div class="box" tabindex="0" style="display:inline-block;width:240px;height:30px;border:1px solid #888">Please select</div>
<p id="heard"></p>
<label for="plain">Country</label><select id="plain"><option>Australia</option></select>
</main><script>
const select = document.getElementById('state'), box = select.nextElementSibling;
select.addEventListener('change', () => {
  box.textContent = select.options[select.selectedIndex].text;
  document.getElementById('heard').textContent = 'change:' + select.value;
});
</script></body></html>"""

BOX = "/html[1]/body[1]/main[1]/div[1]"


async def _scan(page: Any) -> Any:
    return await scan_dom(page)


@needs_chrome
def test_the_hidden_select_is_listed_at_its_box(tmp_path: Path) -> None:
    dom = on_page(FORM, tmp_path, _scan)
    state = [c for c in dom["controls"] if str(c.get("label")).endswith("State")]
    assert len(state) == 1, dom["controls"]
    assert state[0]["tag"] == "select" and state[0]["xpath"] == BOX and state[0].get("styled")
    action = next(a for a in dom_actions(dom) if a.selector == f"xpath={BOX}")
    assert action.method == "selectOptionFromDropdown" and "State' dropdown" in action.description


@needs_chrome
def test_a_native_select_is_not_styled(tmp_path: Path) -> None:
    dom = on_page(FORM, tmp_path, _scan)
    country = next(c for c in dom["controls"] if c.get("label") == "Country")
    assert not country.get("styled") and country["xpath"].endswith("select[2]")


async def _choose(page: Any, choice: str) -> tuple[Any, Any]:
    action = SimpleNamespace(selector=f"xpath={BOX}", method="selectOptionFromDropdown", arguments=[choice],
                             description="'State' dropdown")
    outcome = await _choose_styled_option(page, action)
    state = await page.evaluate(
        "JSON.stringify([document.getElementById('state').value, document.getElementById('heard').textContent,"
        " document.querySelector('.box').textContent])"
    )
    return outcome, json.loads(state)


@needs_chrome
def test_choosing_sets_the_value_and_sends_change(tmp_path: Path) -> None:
    outcome, state = on_page(FORM, tmp_path, lambda page: _choose(page, "Australian Capital Territory"))
    assert outcome is not None and outcome.success
    assert state == ["ACT", "change:ACT", "Australian Capital Territory"]


@needs_chrome
def test_a_disabled_or_unknown_option_is_not_chosen(tmp_path: Path) -> None:
    outcome, state = on_page(FORM, tmp_path, lambda page: _choose(page, "Victoria"))
    assert outcome is None and state[0] == ""
    outcome, state = on_page(FORM, tmp_path, lambda page: _choose(page, "Tasmania"))
    assert outcome is None and state[0] == ""
