"""Page text cut through an emoji still comes back from the scan (cdp_guard.safe_evaluate)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import scan_dom

# The scan keeps a control's first 100 characters: the 100th is the first half of the emoji.
SPLIT_EMOJI = f"<!doctype html><html><body><button>{'a' * 99}\U0001f381 Gifts</button></body></html>"


@needs_chrome
def test_a_label_cut_through_an_emoji_does_not_break_the_scan(tmp_path: Path) -> None:
    """Spotlight: 'Invalid JSON: lone leading surrogate' from the scan ended the run at Step 0."""

    async def check(page: Any) -> list[str]:
        return [str(c.get("text")) for c in (await scan_dom(page)).get("controls") or []]

    texts = on_page(SPLIT_EMOJI, tmp_path, check)
    assert texts and texts[0].startswith("a" * 99)


SUGGESTED_ADDRESS = """<!doctype html><html><body><form><input aria-label="Street Address" value="1 Jeffcott Place">
<button type="button">Continue to Payment</button></form>
<div class="modal kleber-suggestion" style="position:fixed;top:20%;left:30%;width:500px;background:#fff">
<h5>Suggested Address</h5><span>Your Address was not recognized.</span><span>1 Jeffcott Pl LATHAM ACT 2615</span>
<a class="btn btn-primary" id="kleber-use-suggestion">Yes, use this address</a>
<a class="btn btn-outline-secondary" id="kleber-use-entered">No, use entered address</a></div></body></html>"""


@needs_chrome
def test_button_styled_anchors_without_href_are_controls(tmp_path: Path) -> None:
    """David Jones: the Australia Post popup's 'Yes, use this address' is an <a class="btn"> with no href; the scan
    left it out and the model scrolled for the popup's buttons until the run ran out."""
    from checkout_navigator.engine.cdp_guard import address_controls  # noqa: PLC0415

    async def check(page: Any) -> tuple[list[str], Any]:
        texts = [str(c.get("text")) for c in (await scan_dom(page)).get("controls") or []]
        return texts, (await address_controls(page, ""))["confirm"]

    texts, confirm = on_page(SUGGESTED_ADDRESS, tmp_path, check)
    assert "Yes, use this address" in texts and "No, use entered address" in texts
    assert confirm and confirm["text"] == "Yes, use this address"
