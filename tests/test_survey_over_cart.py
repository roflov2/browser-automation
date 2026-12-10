"""A survey pop-up over the cart can be closed (Phase 6 #3). A survey covered the cart page's 'CHECKOUT SECURELY',
and every 'Close survey' was refused because a hidden mini-cart flyout, never listed, held a 'Checkout' button: the
cart-panel guard counted it. With the checkout itself refused too, nothing could move for 11 steps."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal, cdp_observe
from checkout_navigator.engine.navigator import cart_panel_checkout, refuse_closing_cart_panel

LINES = "".join(f'<p style="margin:20px">Line {i} of the order</p>' for i in range(3))
CART = f"""<!doctype html><html><body><header><a href="#home">Home</a><a href="#cart">Cart (1)</a></header>
<main><h1>Your cart</h1>{LINES}<p>Express Checkout $19.99</p>
<button id="go" style="width:300px;height:50px" onclick="location.hash='checkout'">CHECKOUT SECURELY</button></main>
<div role="dialog" aria-label="Mini cart" style="position:fixed;top:0;right:-600px;width:400px;height:100%">
<a href="#checkout">Checkout</a></div>
<div id="survey" role="dialog" aria-modal="true" aria-label="Survey"
 style="position:fixed;inset:0;background:rgba(255,255,255,0.95);z-index:99">
<p>How was your visit today? Take our short survey</p>
<button aria-label="Close survey" style="width:30px;height:30px"
 onclick="document.getElementById('survey').remove()">x</button></div></body></html>"""


async def _observe(page: Any) -> Observation:
    async def observe(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("observe() is not expected")

    return await cdp_observe(SimpleNamespace(observe=observe), page, from_dom=True)


@needs_chrome
def test_closing_a_survey_over_the_cart_is_not_refused(tmp_path: Path) -> None:
    async def check(page: Any) -> str | None:
        return cart_panel_checkout(await _observe(page))

    assert on_page(CART, tmp_path, check) is None


@needs_chrome
def test_the_survey_over_the_cart_is_closed_without_the_model(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[bool, bool, list[str]]:
        observed = await _observe(page)
        history: list[str] = []
        dismissed = await navigator._dismiss_cover(page, 0, observed, {}, history)
        gone = await page.evaluate("!document.getElementById('survey')")
        return bool(dismissed), bool(gone), history

    dismissed, gone, history = on_page(CART, tmp_path, check)
    assert dismissed and gone and "no model call" in history[0]


def test_a_survey_is_never_a_cart_panel() -> None:
    controls = [{"tag": "button", "text": "Checkout", "in_dialog": True}]
    observed = Observation(actions=[], dom={"controls": controls})
    refuse_closing_cart_panel("Click the 'Close survey' button", None, observed)
    refuse_closing_cart_panel("Click the 'x' button", SimpleNamespace(description="'Close' button of the feedback "
                                                                         "survey"), observed)  # fmt: skip
    with pytest.raises(SelfExplainedRefusal):
        refuse_closing_cart_panel("Click the 'Close' button", None, observed)


def test_an_unlisted_panel_checkout_does_not_count() -> None:
    listed = SimpleNamespace(description="'Close' button", selector="xpath=/html[1]/body[1]/div[1]/button[1]")
    controls = [{"tag": "a", "text": "Checkout", "in_dialog": True, "xpath": "/html[1]/body[1]/div[2]/a[1]"}]
    assert cart_panel_checkout(Observation(actions=[listed], dom={"controls": controls})) is None
    controls[0]["xpath"] = "/html[1]/body[1]/div[1]/a[1]"
    shown = SimpleNamespace(description="'Checkout' link", selector="xpath=/html[1]/body[1]/div[1]/a[1]")
    assert cart_panel_checkout(Observation(actions=[listed, shown], dom={"controls": controls})) == "Checkout"
