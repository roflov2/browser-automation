"""A click-and-collect store finder's box named after its section heading is neither listed nor counted as an empty
field, and once a terms box is ticked after a forward press did nothing, the model is sent back to that button
(Phase 5 #17). A checkout's delivery step was complete; CONTINUE did nothing until the 'tac' box was ticked, and then
the form state pointed at '2. DELIVERY & COLLECTION' text field (empty), a hidden store finder, until steps ran out."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import NextAction, form_state
from checkout_navigator.engine.dom_elements import dom_actions
from checkout_navigator.engine.navigator import _after_forward_or_tick, drop_store_finders

SECTION = """<!doctype html><html><body><main>
<section aria-labelledby="h2"><h2 id="h2">2. DELIVERY &amp; COLLECTION</h2>
  <div class="delivery-address">Same as Billing: Alex Testbooking, 1 JEFFCOTT PL, LATHAM, ACT 2615</div>
  <label><input type="radio" name="ship" checked> Bulky Delivery $19.99</label>
  <div class="click-and-collect-panel"><input id="postcode_search" type="text" aria-labelledby="h2"></div>
  <label><input type="checkbox" name="tac"> I agree to the terms and conditions</label>
  <button type="button">CONTINUE</button>
</section></main></body></html>"""


@needs_chrome
def test_the_store_finder_box_is_not_listed_or_counted(tmp_path: Path) -> None:
    async def check(page: Any) -> dict[str, Any]:
        return await scan_dom(page)

    dom = on_page(SECTION, tmp_path, check)
    finder = next(c for c in dom["controls"] if c.get("tag") == "input" and c.get("type") == "text")
    assert finder.get("store_finder"), finder
    observed = Observation(actions=dom_actions(dom), dom=dom, url="https://shop.example/checkout#delivery")
    assert any("DELIVERY & COLLECTION' text field" in str(a.description) for a in observed.actions)
    drop_store_finders(observed)
    listed = [str(a.description) for a in observed.actions]
    assert not any("text field" in d for d in listed) and any("CONTINUE" in d for d in listed), listed
    assert "DELIVERY & COLLECTION" not in form_state(dom, {})


def test_a_heading_named_empty_field_is_dropped_without_the_scan_flag() -> None:
    field = {"tag": "input", "type": "text", "label": "2. DELIVERY & COLLECTION", "value": "", "xpath": "/i"}
    go = {"tag": "button", "text": "CONTINUE", "xpath": "/b"}
    actions = [SimpleNamespace(selector="xpath=/i", description="'2. DELIVERY & COLLECTION' text field (empty)"),
               SimpleNamespace(selector="xpath=/b", description="'CONTINUE' button")]  # fmt: skip
    observed = Observation(actions=actions, dom={"controls": [field, go]}, url="https://shop.example/checkout",
                           blocked={1: "covered by 'x'"})  # fmt: skip
    drop_store_finders(observed)
    assert [a.selector for a in observed.actions] == ["xpath=/b"] and observed.blocked == {0: "covered by 'x'"}


TAC = {"tag": "input", "type": "checkbox", "label": "tac | I agree to the terms and conditions", "checked": False,
       "xpath": "/t"}  # fmt: skip


def test_after_the_tick_the_model_is_sent_back_to_continue() -> None:
    url = "https://shop.example/checkout#delivery"
    context: dict[str, Any] = {}
    history = ["step 18: Click the 'CONTINUE' button -> no visible effect (same page)"]
    press = NextAction(instruction="Click the 'CONTINUE' button", reason="go on")
    _after_forward_or_tick(18, press, Observation(dom={"controls": [TAC]}, url=url), context, history)
    assert "An unticked box 'I agree to the terms and conditions' on this page may be why" in history[-1]
    history.append("step 19: Click the 'tac' checkbox -> ok")
    tick = NextAction(instruction="Click the 'tac' checkbox", reason="terms")
    _after_forward_or_tick(19, tick, Observation(dom={"controls": [{**TAC, "checked": True}]}, url=url), context,
                           history)  # fmt: skip
    assert history[-1] == "step 19: 'tac' is now ticked: press 'CONTINUE' again (it did nothing before the tick)"
