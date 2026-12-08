"""Controls in a same-origin frame get a deep xpath that the page tools and act() both resolve (13b)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import SHADOW_XPATH, scan_dom
from checkout_navigator.engine.dom_elements import dom_actions, frame_holds_page

FIELDS = "".join(f"<label>{n}<input name='f{i}' aria-label='{n}'></label>"
                 for i, n in enumerate(["First name", "Last name", "Address", "City", "Postcode", "Phone"]))  # fmt: skip
INNER = (f"<form>{FIELDS}<select aria-label='State'><option>ACT</option><option>NSW</option></select>"
         "<div aria-live='polite' class='msg'>Please enter a valid postcode for the selected state</div>"
         "<button type='button'>Next</button></form>")  # fmt: skip
FRAMED_FORM = f"""<!doctype html><html><body><header><a href="#store">Store</a><a href="#cart">Cart</a></header>
<main><iframe style="width:900px;height:600px;border:0" srcdoc="{INNER.replace('"', '&quot;')}"></iframe></main>
<footer><a href="#a">About</a><a href="#b">Privacy</a></footer></body></html>"""


async def _check(page: Any) -> dict[str, Any]:
    dom = await scan_dom(page)
    postcode = next(c for c in dom["controls"] if c.get("label", "").startswith("Postcode"))
    xpath = str(postcode.get("xpath") or "")
    found = await page.evaluate(f"(() => {{ const el = {SHADOW_XPATH}({json.dumps(xpath)}); return el && el.name; }})()")
    await page.locator(f"xpath={xpath}").fill("2615")  # Stagehand's own resolution of the deep xpath
    typed = await page.evaluate(
        "document.querySelector('iframe').contentDocument.querySelector('[name=f4]').value"
    )
    return {"dom": dom, "xpath": xpath, "found": found, "typed": typed}


@needs_chrome
def test_a_same_origin_frames_field_is_listed_and_acted_on(tmp_path: Path) -> None:
    result = on_page(FRAMED_FORM, tmp_path, _check)
    dom, xpath = result["dom"], result["xpath"]
    assert xpath.startswith("/html[1]/body[1]/main[1]/iframe[1]/html[1]/body[1]/"), xpath
    assert result["found"] == "f4" and result["typed"] == "2615"
    assert frame_holds_page(dom)
    listed = [str(a.selector) for a in dom_actions(dom)]
    assert f"xpath={xpath}" in listed
    assert any("valid postcode" in e for e in dom.get("page_errors") or []), dom.get("page_errors")
