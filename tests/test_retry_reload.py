"""A page that asks to refresh or retry is reloaded once before anything else (plan class A).

A product page said 'Unable to check stock. Refresh to try again.' beside its store line, and its add went to an
upsell modal for 16 steps.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import scan_dom
from checkout_navigator.engine.navigator import retry_message

STOCK = """<!doctype html><html><body><h1>Ankle socks</h1><p>$6</p><div data-testid="htgi-row"><div>
<span role="img" aria-label="Error"></span><div>Unable to check stock. Refresh to try again.</div></div></div>
<button>Add To Basket</button></body></html>"""


@needs_chrome
def test_the_scan_reads_a_retry_message(tmp_path: Path) -> None:
    dom = on_page(STOCK, tmp_path, scan_dom)
    assert "Refresh to try again" in retry_message(dom)


@pytest.mark.parametrize(
    ("text", "retry"),
    [("Something went wrong, please retry.", True), ("Please try again", True),
     ("Refresh to try again", True), ("Try our new range", False)],
)  # fmt: skip
def test_retry_wording(text: str, retry: bool) -> None:
    assert bool(retry_message({"retry_message": text})) is retry
