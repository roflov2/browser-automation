"""A target covered by a banner names the banner's own close, and the refusal says to click it (15)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import TargetNotClickable, _refuse_if_blocked, action_blocked

DRAWER = """<!doctype html><html><body style="height:2000px">
<aside style="position:fixed;right:0;top:0;width:380px;height:100vh;background:#fff;z-index:10">
<h2>Your cart</h2><div style="height:560px">Linen Quilt Cover Queen $129.99</div>
<button id="go">VIEW CART &amp; CHECKOUT</button></aside>
{banner}</body></html>"""
INSIDE = """<div style="position:fixed;left:0;right:0;bottom:0;height:200px;background:#eee;z-index:20">
<p>Bedlinen Essential: complete the look</p><button>Next</button>
<button class="banner-close" aria-label="Close banner">&times;</button></div>"""
BESIDE = """<div style="position:fixed;left:0;right:0;bottom:0;height:200px;background:#eee;z-index:20">
<p>Bedlinen Essential: complete the look</p><button>Next</button></div>
<span class="promo-close" style="position:fixed;right:8px;bottom:170px;width:24px;height:24px;z-index:30;cursor:pointer">
</span>"""
GO = SimpleNamespace(selector="xpath=/html[1]/body[1]/aside[1]/button[1]", description="'VIEW CART & CHECKOUT' button",
                     method="click", arguments=[])  # fmt: skip


@needs_chrome
@pytest.mark.parametrize(("banner", "close"), [(INSIDE, "Close banner"), (BESIDE, "x")])
def test_the_cover_names_its_close(tmp_path: Path, banner: str, close: str) -> None:
    async def check(page: Any) -> str:
        return await action_blocked(page, GO)

    reason = on_page(DRAWER.replace("{banner}", banner), tmp_path, check, viewport=(1000, 700))
    assert reason.startswith("covered by 'Bedlinen Essential") and reason.endswith(f"(its close: '{close}')"), reason


@needs_chrome
def test_the_refusal_says_to_click_that_close(tmp_path: Path) -> None:
    async def check(page: Any) -> str:
        try:
            await _refuse_if_blocked(page, GO)
        except TargetNotClickable as refused:
            return str(refused)
        return ""

    message = on_page(DRAWER.replace("{banner}", INSIDE), tmp_path, check, viewport=(1000, 700))
    assert "click that box's close 'Close banner' first" in message, message
