"""A forward button with no effect names the option group still unchosen (Phase 6 #12). On a laptop configurator,
'Review and checkout' and 'Continue to Accessories' did nothing six times until the model happened to pick the
storage option: the page never said what was missing."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import NextAction

PAGE = """<!doctype html><html><body><main><h1>Configure your laptop</h1>
<fieldset><legend>Colour</legend><label><input type="radio" name="c" checked> Platinum</label>
<label><input type="radio" name="c"> Graphite</label></fieldset>
<fieldset><legend>Memory and storage</legend><label><input type="radio" name="m"> 16 GB RAM, 512 GB SSD</label>
<label><input type="radio" name="m"> 32 GB RAM, 1 TB SSD</label></fieldset>
<button id="go">Continue to Accessories</button></main></body></html>"""


@needs_chrome
def test_a_forward_click_with_no_effect_names_the_unchosen_group(tmp_path: Path) -> None:
    async def check(page: Any) -> str:
        before = Observation(dom=await scan_dom(page), url=await navigator._url(page))
        decision = NextAction(instruction="Click the 'Continue to Accessories' button",
                              target=SimpleNamespace(selector="xpath=//button[@id='go']",
                                                     description="'Continue to Accessories' button"))  # fmt: skip
        await page.evaluate("document.getElementById('go').click()")
        return await navigator._step_note(page, True, before, decision, {})

    note = on_page(PAGE, tmp_path, check)
    assert note.startswith("no visible effect") and "'Memory and storage' has no option chosen" in note, note
    assert "Colour" not in note
