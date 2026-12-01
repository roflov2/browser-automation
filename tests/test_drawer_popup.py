"""A cart drawer inside a full-screen fixed wrapper (backdrop + panel) is found as a popup, with its own buttons."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import ActOutcome, Observation, compute_dom_hash, scan_dom
from checkout_navigator.engine.classifier import NextAction, missing_click_label
from checkout_navigator.engine.navigator import cart_panel_checkout, popup_target

STYLE = "<style>body { margin: 0; font: 16px sans-serif; } main { height: 3000px; }</style>"
HEADER = (
    '<header style="position: sticky; top: 0; width: 100%; height: 110px; background: #eee; z-index: 50">'
    '<input type="search" placeholder="Search"><a href="/cart">Cart 1</a></header>'
)
PANEL = (
    "<h2>Item added to your cart!</h2><p>EZVIZ EP3X Pro Doorbell Pack $95</p>"
    "<button>Review cart</button><button>Checkout</button><button>Add protection</button>"
)
DRAWER = (
    '<div id="wrap" style="position: fixed; inset: 0; background: rgba(0,0,0,.5); z-index: 100">'
    '<div style="position: absolute; top: 0; right: 0; bottom: 0; width: 800px; background: #fff">'
    f'<button aria-label="Close cart drawer" style="float: right">×</button>{PANEL}</div></div>'
)
# The same drawer with its panel fixed too, and the close icon a labelled span.
FIXED_PANEL_DRAWER = (
    '<div style="position: fixed; inset: 0; z-index: 100"><div style="position: fixed; inset: 0; '
    'background: rgba(0,0,0,.5)"></div><aside style="position: fixed; top: 0; right: 0; height: 100vh; width: 800px; '
    f'background: #fff"><span role="button" aria-label="Close">✕</span>{PANEL}</aside></div>'
)
# A whole-page app shell fixed to the viewport: not a popup.
APP_SHELL = (
    '<div style="position: fixed; inset: 0; overflow: auto"><div style="height: 100%">'
    "<h1>Shop</h1><button>Close menu</button><button>Shop now</button></div></div>"
)


def scan(body: str, tmp: Path) -> dict[str, Any]:
    async def check(page: Any) -> dict[str, Any]:
        return await scan_dom(page)

    return on_page(f"<!doctype html><html><head>{STYLE}</head><body>{body}<main></main></body></html>", tmp, check)


@needs_chrome
@pytest.mark.parametrize("drawer", [DRAWER, FIXED_PANEL_DRAWER], ids=["panel-in-wrapper", "fixed-panel"])
def test_a_full_screen_drawer_wrapper_is_a_popup(drawer: str, tmp_path: Path) -> None:
    dom = scan(HEADER + drawer, tmp_path)
    assert dom["overlay"] is True
    assert dom["overlay_text"].startswith("Item added to your cart!")
    names = {c["text"] or c["label"] for c in dom["popup_controls"]}
    assert {"Review cart", "Checkout", "×" if drawer is DRAWER else "✕"} <= names
    assert all(c["xpath"].startswith("/html[1]/body[1]/") for c in dom["popup_controls"])
    in_popup = {c["text"] for c in dom["controls"] if c.get("in_popup")}
    assert {"Review cart", "Checkout"} <= in_popup and "Cart 1" not in in_popup
    assert cart_panel_checkout(Observation(dom=dom)) == "Review cart"


@needs_chrome
def test_a_sticky_header_is_still_not_a_popup(tmp_path: Path) -> None:
    dom = scan(HEADER, tmp_path)
    assert dom["overlay"] is False and "popup_controls" not in dom


@needs_chrome
def test_an_app_shell_is_not_a_popup(tmp_path: Path) -> None:
    dom = scan(APP_SHELL, tmp_path)
    assert dom["overlay"] is False


@needs_chrome
def test_a_popup_button_xpath_finds_the_button(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        dom = await scan_dom(page)
        xpath = next(c["xpath"] for c in dom["popup_controls"] if c["text"] == "Checkout")
        return await page.evaluate(
            f"document.evaluate({xpath!r}, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null)"
            ".singleNodeValue.innerText"
        )

    html = f"<!doctype html><html><head>{STYLE}</head><body>{HEADER}{DRAWER}<main></main></body></html>"
    assert on_page(html, tmp_path, check) == "Checkout"


POPUP_DOM = {
    "overlay": True,
    "overlay_text": "Item added to your cart!",
    "popup_controls": [{"text": "×", "label": "Close cart drawer", "xpath": "/html[1]/body[1]/div[1]/div[1]/button[1]"},
                       {"text": "Review cart", "label": "", "xpath": "/html[1]/body[1]/div[1]/div[1]/button[2]"}],
    "controls": [{"tag": "button", "text": "Review cart", "in_popup": True}],
}  # fmt: skip


@pytest.mark.parametrize(
    ("description", "label"),
    [
        ("Review cart button that previews the items in the shopping cart.", "Review cart"),
        ("Navigate to checkout button available", "Checkout"),
        ("Button labeled 'Review cart' from added items banner.", "Review cart"),
    ],
)
def test_the_runs_descriptions_count_as_the_panels_buttons(description: str, label: str) -> None:
    observed = Observation(actions=[Action(selector="xpath=//b", description=description, method="click",
                                           arguments=[])])  # fmt: skip
    assert cart_panel_checkout(observed) == label
    assert cart_panel_checkout(Observation(actions=observed.actions, blocked={0: "hidden"})) is None


def test_a_drawer_button_in_the_popup_counts_without_a_dialog_role() -> None:
    assert cart_panel_checkout(Observation(dom=POPUP_DOM)) == "Review cart"
    assert cart_panel_checkout(Observation(dom={"controls": [{"tag": "button", "text": "Checkout"}]})) is None


def test_a_click_on_a_panel_button_goes_to_its_scanned_xpath(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = Observation(dom=POPUP_DOM)
    assert missing_click_label("Click the 'Review cart' button", observed) is None
    target = popup_target("Click the 'Review cart' button", observed)
    assert target is not None and target.selector == "xpath=/html[1]/body[1]/div[1]/div[1]/button[2]"
    assert popup_target("Click the 'Shop now' link", observed) is None

    acted: list[Any] = []

    async def fake_act(_stagehand: Any, _page: Any, _instruction: str, **kwargs: Any) -> ActOutcome:
        acted.append(kwargs["action"])
        return ActOutcome(True, "clicked")

    monkeypatch.setattr(navigator, "cdp_act", fake_act)
    decision = NextAction(instruction="Click the 'Review cart' button")
    assert asyncio.run(navigator.do_step(None, None, decision, NavigatorConfig().context(), observed))
    assert acted[0].selector == "xpath=/html[1]/body[1]/div[1]/div[1]/button[2]"


def test_popup_details_are_not_hashed() -> None:
    dom = {"controls": [{"tag": "button", "text": "Checkout"}], "overlay": True, "dialogs": 0, "headings": []}
    richer = {**dom, "overlay_text": "x", "popup_controls": [{"text": "Checkout", "xpath": "/a"}],
              "controls": [{"tag": "button", "text": "Checkout", "in_popup": True}]}  # fmt: skip
    assert compute_dom_hash(Observation(dom=dom)) == compute_dom_hash(Observation(dom=richer))
