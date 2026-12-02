"""An order under the site's delivery minimum: more of the item, never collection (cdp_guard scan + classifier)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import scan_dom
from checkout_navigator.engine.classifier import delivery_minimum_line

IKEA = """<!doctype html><html><body><h2>Shop for $15 or more to qualify for delivery</h2>
<p>Spend $8.01 more to qualify for delivery</p><a href="#bag">Go to shopping bag</a><button>Continue</button></body></html>"""
FREE_NUDGE = """<!doctype html><html><body><p>Spend $87.00 more to get FREE standard delivery</p>
<button>Proceed to Delivery Options</button></body></html>"""


@needs_chrome
@pytest.mark.parametrize(("html", "said"), [(IKEA, "Shop for $15 or more to qualify for delivery"), (FREE_NUDGE, None)])
def test_the_scan_reads_a_delivery_minimum_but_not_a_free_delivery_nudge(tmp_path: Path, html: str, said: Any) -> None:
    async def check(page: Any) -> Any:
        return (await scan_dom(page)).get("delivery_minimum")

    assert on_page(html, tmp_path, check) == said


def test_the_retail_line_says_raise_the_quantity() -> None:
    dom = {"delivery_minimum": "Spend $8.01 more to qualify for delivery"}
    line = delivery_minimum_line(dom, SiteArchetype.CATALOG_RETAIL)
    assert "Raise the quantity" in line and "never switch to collection" in line
    assert delivery_minimum_line(dom, SiteArchetype.DATE_BOOKING) == ""
    assert delivery_minimum_line({}, SiteArchetype.CATALOG_RETAIL) == ""
