"""A native size <select> lists its options, and a select that names no option picks an available one (Phase 5
#12). The list showed only "'SIZE:' dropdown (empty, error: Get 20% off! With code: NEW ...)", the model never saw
the sizes, and 'Select an available option in the 'SIZE:' dropdown' selected nothing, 20 times."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.dom_elements import dom_actions
from checkout_navigator.engine.navigator import select_action

PRODUCT = """<!doctype html><html><body><main><h1>Knit dress</h1><p>$45.00</p>
<div class="size"><label for="variantSelector">SIZE:</label>
<select id="variantSelector"><option value="">Please select</option>
  <option value="1" {d0}>XS - AU 4-6</option><option value="2" {d1}>S - AU 8-10</option>
  <option value="3">M - AU 12-14</option><option value="4">L - AU 16-18</option></select>
<p class="promo">Get 20% off! With code: NEW</p></div>
<button aria-label="Add to bag">Add to bag</button></main></body></html>"""


def _dropdown(dom: dict[str, Any]) -> Any:
    return next(a for a in dom_actions(dom) if a.method == "selectOptionFromDropdown")


async def _choose(page: Any) -> tuple[str, str]:
    dom = await scan_dom(page)
    observed = Observation(dom=dom, url="https://shop.example/p/knit-dress")
    target = _dropdown(dom)
    instruction = "Select an available option in the 'SIZE:' dropdown."
    action = select_action(instruction, target, observed, pick_available=True)
    assert action is not None
    option = json.dumps(str(action.arguments[0]))
    await page.evaluate(f"(() => {{ const s = document.getElementById('variantSelector');"
                        f" s.value = Array.from(s.options).find(o => o.text === {option}).value; }})()")
    return str(target.description), str(await page.evaluate("document.getElementById('variantSelector').value"))


@needs_chrome
def test_the_sizes_are_listed_and_a_vague_select_picks_the_first(tmp_path: Path) -> None:
    description, value = on_page(PRODUCT.format(d0="", d1=""), tmp_path, _choose)
    assert "options: 'XS - AU 4-6', 'S - AU 8-10', 'M - AU 12-14', 'L - AU 16-18'" in description
    assert "Please select" not in description and "error" not in description  # the promo is no field error
    assert value == "1"


@needs_chrome
def test_disabled_options_are_skipped(tmp_path: Path) -> None:
    _, value = on_page(PRODUCT.format(d0="disabled", d1="disabled"), tmp_path, _choose)
    assert value == "3"


def test_the_dropdown_s_own_name_is_not_an_option() -> None:
    from stagehand import Action  # noqa: PLC0415

    size = Action(selector="xpath=/s", description="'SIZE:' dropdown (empty)", method="selectOptionFromDropdown",
                  arguments=[])  # fmt: skip
    assert select_action("Select an available option in the 'SIZE:' dropdown.", size) is None
