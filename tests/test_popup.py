"""Fix 2: a popup that no popup / modal / cookie selector names is found by where it sits, and shown to the model."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.archetype import DISMISS_INSTRUCTION
from checkout_navigator.engine.cdp_guard import (
    JS_POPUP,
    JS_SCAN,
    Observation,
    compute_dom_hash,
    load_site_hints,
    never_click_match,
    scan_dom,
)
from checkout_navigator.engine.classifier import overlay_line

STYLE = "<style>body { margin: 0; font: 16px sans-serif; } main { height: 3000px; }</style>"
HEADER = (
    '<header style="position: sticky; top: 0; height: 120px; background: #eee; z-index: 50">'
    '<input type="search" placeholder="Search"><a href="/cart">Cart 0</a><button aria-label="Close menu">x</button>'
    "</header>"
)
PROMO_BAR = (
    '<div style="position: fixed; top: 0; left: 0; right: 0; height: 220px; background: #ffd">'
    "Trade-in your old tech <button>×</button></div>"
)
PERKS = (
    '<div id="perks-7" style="position: fixed; left: 0; bottom: 0; width: 530px; height: 430px; background: #fde">'
    "JB HI-FI PERKS Want a $10 welcome coupon*? Join for free member benefits! <a href='#join'>JOIN &amp; GET MY $10</a>"
    '<span role="button" aria-label="Close dialog">✕</span></div>'
)
NO_CLOSE = (
    '<div style="position: fixed; right: 0; bottom: 0; width: 400px; height: 300px; background: #def">'
    "Chat with us <button>Start chat</button></div>"
)


def scan(body: str, tmp: Path) -> dict[str, Any]:
    async def check(page: Any) -> dict[str, Any]:
        return await scan_dom(page)

    return on_page(f"<!doctype html><html><head>{STYLE}</head><body>{body}<main></main></body></html>", tmp, check)


@needs_chrome
def test_an_unmarked_corner_popup_is_an_overlay(tmp_path: Path) -> None:
    dom = scan(HEADER + PERKS, tmp_path)
    assert dom["overlay"] is True and dom["dialogs"] == 0
    assert dom["overlay_text"] == "JB HI-FI PERKS Want a $10 welcome coupon*? Join for free mem"


@needs_chrome
def test_site_chrome_and_boxes_without_a_close_control_are_not(tmp_path: Path) -> None:
    dom = scan(HEADER + PROMO_BAR + NO_CLOSE, tmp_path)
    assert dom["overlay"] is False
    assert "overlay_text" not in dom


CLOSE_CONTROLS = {
    "×": True, "✕": True, "X": True, "Close": True, "No thanks": True, "Maybe later": True, "Not now": True,
    "Dismiss": True, "Close dialog": False, "Join": False, "Closed on Mondays": False,
}  # fmt: skip


@needs_chrome
def test_close_controls(tmp_path: Path) -> None:
    """By text: only a whole close word. By aria-label: anything with 'close' in it."""

    async def check(page: Any) -> Any:
        texts = json.dumps(list(CLOSE_CONTROLS))
        return await page.evaluate(
            f"(() => {{ {JS_POPUP} return {texts}.map(t => {{ const b = document.createElement('button'); "
            "b.textContent = t; document.body.append(b); const byText = isCloseControl(b); "
            "b.textContent = ''; b.setAttribute('aria-label', t); return [byText, isCloseControl(b)]; }); })()"
        )

    found = on_page("<!doctype html><html><body></body></html>", tmp_path, check)
    assert dict(zip(CLOSE_CONTROLS, (by_text for by_text, _ in found), strict=True)) == CLOSE_CONTROLS
    by_label = dict(zip(CLOSE_CONTROLS, (by_label for _, by_label in found), strict=True))
    assert by_label["Close dialog"] is True and by_label["Join"] is False


def test_the_scan_still_reads_the_popup_helpers() -> None:
    assert "findPopups(document)" in JS_SCAN and "const findPopups" in JS_SCAN


def test_overlay_line() -> None:
    assert overlay_line({"overlay": False}) == "no"
    assert overlay_line({"overlay": True}) == "yes"
    text = "JB HI-FI PERKS WANT A $10 WELCOME COUPON*? Join for free"
    assert overlay_line({"overlay": True, "overlay_text": text}) == (
        "yes ('JB HI-FI PERKS WANT A $10 WELCOME COUPON…'; close it before clicking anything under it)"
    )


def test_overlay_text_is_not_hashed() -> None:
    dom = {"controls": [], "overlay": True, "dialogs": 0, "headings": [], "text_len": 100}
    assert compute_dom_hash(Observation(dom=dom)) == compute_dom_hash(Observation(dom={**dom, "overlay_text": "x"}))


def test_the_popups_sign_up_button_is_never_clicked() -> None:
    never_click = load_site_hints("https://www.shop.example")["never_click_re"]
    for label in ("JOIN & GET MY $10", "Join and get my $10 coupon", "Get my $10", "Join now"):
        assert never_click_match(label, never_click), label
    for label in ("Close", "No thanks", "×", "Shop now", "Add to cart", "Join the queue? No thanks"):
        assert not never_click_match(label, never_click), label
    assert "Join & get my $10" in DISMISS_INSTRUCTION and "perks" in DISMISS_INSTRUCTION


def test_a_popups_dismiss_button_is_judged_by_its_own_name() -> None:
    """Target: 'Remind me later' in a '$10 off for new marketing subscribers' popup was refused for the word in the
    popup around it. The element list entry's own name decides; the sign-up button itself is still refused."""
    never_click = load_site_hints("https://www.shop.example")["never_click_re"]
    context = "for 'New marketing subscribers get $10 off of their first online' (in the open dialog)"
    assert not never_click_match(f"'Remind me later' button {context}", never_click)
    assert not never_click_match(f"'Close' button {context}", never_click)
    assert never_click_match(f"'Subscribe' button {context}", never_click)
    assert never_click_match("Want $10 OFF? New marketing subscribers get $10 off. Sign Up Now", never_click)
