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


X_ICON = '<svg width="24" height="24" viewBox="0 0 24 24"><path d="M5 5L19 19M19 5L5 19" stroke="#000"/></svg>'


def bag_drawer(close_attrs: str) -> str:
    """An empty-bag drawer: a fixed panel whose x is an svg in a button with no text, aria-label or title."""
    return (
        '<div style="position: fixed; top: 0; right: 0; width: 500px; height: 100vh; background: #fff; z-index: 1006">'
        f'<div style="position: relative"><h2>Your Bag is empty</h2><button type="submit" {close_attrs}'
        f' style="position: absolute; top: 16px; right: 12px">{X_ICON}</button></div>'
        '<p>Spend $99.00 more to get FREE standard delivery</p><a href="/">Continue Shopping</a></div>'
    )


@needs_chrome
@pytest.mark.parametrize(
    "close_attrs",
    ['data-automation="slide-panel-close-button"', 'class="drawer__close"', 'id="btnClose"', 'data-testid="dismiss"'],
)
def test_an_icon_only_close_button_named_by_its_attributes_makes_a_popup(close_attrs: str, tmp_path: Path) -> None:
    dom = scan(HEADER + bag_drawer(close_attrs), tmp_path)
    assert dom["overlay"] is True
    assert dom["overlay_text"].startswith("Your Bag is empty")
    assert "Close" in {c["label"] for c in dom["popup_controls"]}


@needs_chrome
@pytest.mark.parametrize("attrs", ['class="is-closed"', 'data-automation="disclose-terms"', 'id="enclosure"', ""])
def test_other_icon_buttons_are_not_close_controls(attrs: str, tmp_path: Path) -> None:
    dom = scan(HEADER + bag_drawer(attrs), tmp_path)
    assert dom["overlay"] is False


def test_a_flagged_close_target_goes_to_the_popups_own_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Myer run: observe() offered only a hidden 'Similar products' x (off-screen) while the bag drawer was
    open; 'Click the 'Close' button' must click the drawer's x by its scanned xpath."""
    hidden_x = Action(selector="xpath=//aside[2]//button", description="Close button for 'Similar products' modal.",
                      method="click", arguments=[])  # fmt: skip
    dom = {"overlay": True, "overlay_text": "Your Bag is empty",
           "popup_controls": [{"text": "", "label": "Close", "xpath": "/html[1]/body[1]/div[9]/div[1]/button[1]"},
                              {"text": "Continue Shopping", "label": "", "xpath": "/html[1]/body[1]/div[9]/a[1]"}]}  # fmt: skip
    acted: list[Any] = []

    async def fake_act(_stagehand: Any, _page: Any, _instruction: str, **kwargs: Any) -> ActOutcome:
        acted.append(kwargs["action"])
        return ActOutcome(True, "clicked")

    monkeypatch.setattr(navigator, "cdp_act", fake_act)
    flagged = Observation(actions=[hidden_x], dom=dom, blocked={0: "off-screen"})
    decision = NextAction(instruction="Click the 'Close' button", target=hidden_x)
    assert asyncio.run(navigator.do_step(None, None, decision, NavigatorConfig().context(), flagged))
    assert acted[-1].selector == "xpath=/html[1]/body[1]/div[9]/div[1]/button[1]"

    # A target that is not flagged is kept.
    clear = Observation(actions=[hidden_x], dom=dom)
    assert asyncio.run(navigator.do_step(None, None, decision, NavigatorConfig().context(), clear))
    assert acted[-1] is hidden_x


UPDATING_DRAWER = """<!doctype html><html><body><main><h1>Massager</h1><button>ADD TO CART</button></main>
<div role="dialog" aria-modal="true" style="position:fixed;top:0;right:0;width:400px;height:100%;background:#fff">
<h2>My Cart</h2><p id="s">Updating cart</p><div id="foot"></div></div>
<script>setTimeout(() => { document.getElementById('s').remove();
  document.getElementById('foot').innerHTML = '<button>CHECKOUT NOW</button>'; }, 1000);</script></body></html>"""


@needs_chrome
def test_a_drawer_still_updating_is_waited_for(tmp_path: Path) -> None:
    """The Good Guys: the cart drawer was read while 'Updating cart', before its 'CHECKOUT NOW' existed, and the
    model closed it as a dead end."""
    from checkout_navigator.engine.cdp_guard import wait_for_panel  # noqa: PLC0415

    async def check(page: Any) -> list[str]:
        await wait_for_panel(page)
        return [str(c.get("text")) for c in (await scan_dom(page))["controls"]]

    assert "CHECKOUT NOW" in on_page(UPDATING_DRAWER, tmp_path, check)


def cross_sell_drawer(close: str) -> str:
    """A bottom cross-sell drawer after 'Add to basket' whose x is a text-less <div> with an svg: no button, no role."""
    return (
        '<div style="position: fixed; bottom: 0; left: 0; width: 100%; height: 320px; background: #fff; z-index: 50">'
        f'<div>Often Bought Together</div><a href="/p/1">Running Shorts $20</a><button>Add both to basket</button>{close}</div>'
    )


@needs_chrome
def test_a_text_less_div_named_close_is_the_drawers_close_control(tmp_path: Path) -> None:
    icon = f'<div class="widget-closeButton" style="position: absolute; top: 8px; right: 8px; width: 16px">{X_ICON}</div>'
    dom = scan(HEADER + cross_sell_drawer(icon), tmp_path)
    assert dom["overlay"] is True
    assert "Close" in {c["label"] for c in dom["popup_controls"]}


@needs_chrome
def test_a_large_block_named_close_is_not_a_close_control(tmp_path: Path) -> None:
    gallery = '<div class="close-up-gallery" style="width: 400px; height: 200px"><img alt="" width="400" height="200"></div>'
    dom = scan(HEADER + cross_sell_drawer(gallery), tmp_path)
    assert "Close" not in {c["label"] for c in dom.get("popup_controls") or []}


# A checkout's order summary stuck beside the form as it scrolls, with a small collapse icon named "close".
SUMMARY_SIDEBAR = (
    '<div style="display: flex; gap: 20px"><form style="width: 60%"><h2>Contact Details</h2>'
    + '<label>Address <input placeholder="Start typing your address"></label>' * 6
    + '</form><aside style="position: sticky; top: 110px; width: 35%; height: 600px; z-index: 10; background: #fff">'
    '<h3>PRODUCTS</h3><a href="/cart">Edit</a><p>Wireless Singing Fish QTY: 1 $39.99</p>'
    '<span class="toggle-close" style="display: inline-block; width: 16px; height: 16px"></span>'
    "<h3>SUMMARY</h3><p>Subtotal $39.99</p><p>Total $50.98</p></aside></div>"
)


@needs_chrome
def test_an_order_summary_stuck_beside_the_form_is_not_a_popup(tmp_path: Path) -> None:
    """The model was told to close the 'PRODUCTS Edit ...' overlay, and its 'Back' link left the checkout."""
    dom = scan(HEADER + SUMMARY_SIDEBAR, tmp_path)
    assert dom["overlay"] is False and "popup_controls" not in dom


# The same order summary once the page has scrolled: fixed beside the form, over an empty column.
FIXED_SUMMARY = SUMMARY_SIDEBAR.replace("position: sticky; top: 110px", "position: fixed; top: 110px; right: 2%")


@needs_chrome
def test_an_order_summary_fixed_over_an_empty_column_is_not_a_popup(tmp_path: Path) -> None:
    dom = scan(HEADER + FIXED_SUMMARY, tmp_path)
    assert dom["overlay"] is False and "popup_controls" not in dom


# The summary scrolled up under a fixed header whose 'Back' link and logo sit over the card's top (BCF).
BACK_HEADER = (
    '<header style="position: fixed; top: 0; left: 0; width: 100%; height: 100px; background: #123; z-index: 50">'
    '<a href="/cart">Back</a><img alt="logo" style="width: 120px; height: 80px"></header>'
)
SCROLLED_SUMMARY = SUMMARY_SIDEBAR.replace("position: sticky; top: 110px", "position: fixed; top: -60px; right: 2%")


@needs_chrome
def test_an_order_summary_scrolled_under_a_fixed_header_is_not_a_popup(tmp_path: Path) -> None:
    dom = scan(BACK_HEADER + '<div style="height: 100px"></div>' + SCROLLED_SUMMARY, tmp_path)
    assert dom["overlay"] is False and "popup_controls" not in dom


# The summary's own 'Close' is the mobile layout's collapse link, hidden on a wide window. Laid over some page text
# ('Why is this required?' beside a field), the card read as a popup whose 'Close' could not be seen (BCF).
HIDDEN_CLOSE_SUMMARY = (
    '<div style="width: 100%">' + "<p>Why is this required? We only use your phone for delivery updates.</p>" * 30
    + '</div><aside style="position: fixed; top: 110px; right: 2%; width: 35%; height: 600px; background: #fff">'
    '<h3>PRODUCTS</h3><a href="/cart">Edit</a><p>Wireless Singing Fish QTY: 1 $39.99</p>'
    "<h3>SUMMARY</h3><p>Total $50.98</p>"
    '<a href="javascript:void(0);" class="btn close-summary" style="display: none">Close</a></aside>'
)


@needs_chrome
def test_a_card_whose_close_link_is_hidden_is_not_a_popup(tmp_path: Path) -> None:
    dom = scan(BACK_HEADER + '<div style="height: 100px"></div>' + HIDDEN_CLOSE_SUMMARY, tmp_path)
    assert dom["overlay"] is False and "popup_controls" not in dom


@needs_chrome
def test_the_same_card_with_its_close_link_shown_is_a_popup(tmp_path: Path) -> None:
    shown = HIDDEN_CLOSE_SUMMARY.replace(' style="display: none"', "")
    dom = scan(BACK_HEADER + '<div style="height: 100px"></div>' + shown, tmp_path)
    assert dom["overlay"] is True


# Probed live: the same card is fixed at the window's top beside the form, holds the item list as a
# 'checkout-mini-cart' block (a cart-drawer class), and its only close control is the hidden mobile 'Close'. The
# cart-drawer pass took it for a drawer and the model left the checkout by 'Back' to close it.
MINI_CART_SUMMARY = (
    '<div style="display: flex; gap: 20px"><form style="width: 55%">'
    + '<label>Field <input placeholder="e.g. John"></label><p>Why is this required?</p>' * 12
    + '</form><div id="secondary" style="position: relative; width: 36%; height: 1300px">'
    '<div class="summary-sticky" style="position: fixed; top: 0; left: 58%; width: 36%; height: 460px; background: #fff">'
    '<h4>PRODUCTS <a href="/cart">Edit</a></h4><div class="checkout-mini-cart"><a href="/p/1">Wireless Singing Fish</a>'
    "<p>QTY: 1 $39.99</p></div><h3>SUMMARY</h3><p>Total $50.98</p>"
    '<a href="javascript:void(0);" class="btn close-summary" style="display: none">Close</a></div></div></div>'
)


@needs_chrome
def test_a_summary_holding_a_mini_cart_list_is_not_a_cart_drawer(tmp_path: Path) -> None:
    dom = scan(BACK_HEADER + '<div style="height: 100px"></div>' + MINI_CART_SUMMARY, tmp_path)
    assert dom["overlay"] is False and "popup_controls" not in dom
