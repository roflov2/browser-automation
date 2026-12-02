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
