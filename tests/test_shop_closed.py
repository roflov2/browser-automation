"""A store whose online shop is closed ends the run BLOCKED on its notice, quoting it; a home page with products and a
small 'temporarily unavailable' banner goes on; the model's own 'the online store is unavailable' is a real block
(Phase 5 #2). A run spent 30 steps on such a notice and on the in-store catalogue it linked to."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import EntryClassification, SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import is_real_block, shop_closed
from checkout_navigator.engine.dom_elements import dom_actions
from checkout_navigator.engine.stages import StageTracker

NOTICE = """<!doctype html><html><body><main><h1>Shopwell online is temporarily unavailable</h1>
<p>Shopwell has identified further potential unauthorised activity across additional systems. As a precaution we have
isolated the impacted systems. You can still shop in our Shopwell stores and on our partner store in selected areas.
We're working rapidly to restore access.</p>
<a href="https://partner.example/shopwell">Partner Shopwell store</a>
<a href="https://catalogue.example/christmas"><img alt="Christmas Deals" src="data:,">Christmas Deals Catalogue</a>
<a href="tel:1300000000">1300 000 000</a></main></body></html>"""

HOME = """<!doctype html><html><body><header><input type="search" placeholder="Search products">
<a href="/cart">Cart (0)</a></header><div class="banner">Some services are temporarily unavailable.</div>
<main><h1>Summer deals</h1>""" + "".join(
    f'<a href="/p/towel-{i}"><span>Bath towel {i}</span> <span>${i}9.00</span></a>' for i in range(1, 7)
) + "</main></body></html>"


def end(html: str, tmp: Path) -> dict[str, Any] | None:
    async def check(page: Any) -> dict[str, Any] | None:
        dom = await scan_dom(page)
        observed = Observation(actions=dom_actions(dom), dom=dom, url="https://shop.example/")
        context: dict[str, Any] = {"stages": StageTracker()}
        entry = EntryClassification(archetype=SiteArchetype.CATALOG_RETAIL, reasoning="a store")
        return await navigator._shop_closed(page, 0, observed, context, [], entry)

    return on_page(html, tmp, check)


@needs_chrome
def test_a_closed_shop_notice_ends_the_run_blocked(tmp_path: Path) -> None:
    result = end(NOTICE, tmp_path)
    assert result is not None and result["status"] == "BLOCKED" and result["steps"] == 0
    assert result["reason"] == "site says: 'Shopwell online is temporarily unavailable'"


@needs_chrome
def test_a_home_page_with_products_and_a_small_banner_goes_on(tmp_path: Path) -> None:
    assert end(HOME, tmp_path) is None


@pytest.mark.parametrize(
    ("reason", "real"),
    [
        ("the online store is temporarily unavailable", True),
        ("The website is currently unavailable except for the option to browse the Christmas Deals Catalogue", True),
        ("We're currently undergoing maintenance", True),
        ("it's unclear how to proceed", False),
        ("this item is unavailable for delivery", False),
        ("the store pickup option is unavailable", False),
    ],
)
def test_the_model_s_reason_that_the_shop_is_closed_is_a_real_block(reason: str, real: bool) -> None:
    assert is_real_block(reason) is real


def test_shop_closed_quotes_the_sentence() -> None:
    assert shop_closed("Welcome\nOur website is down for maintenance. Back soon!") == "Our website is down for maintenance."
