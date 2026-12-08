"""Fix 2: a cart drawer's own buttons are clickable, also while it slides in; the page behind it is covered."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.engine import cdp_guard
from checkout_navigator.engine.cdp_guard import JS_ELEMENTS_CHECKED, actions_checked


def action(element_id: str) -> Action:
    return Action(selector=f"xpath=//*[@id='{element_id}']", description=element_id, method="click", arguments=[])


IDS = ["checkout", "close", "behind"]
DRAWER = """<!doctype html><html><head><style>
  body {{ margin: 0; font: 16px sans-serif; }}
  #drawer {{ position: fixed; top: 0; right: 0; width: 800px; height: 100vh; overflow-y: auto; background: #fff;
            z-index: 20; {extra} }}
  #drawer.open {{ transform: translateX(0); }}
  #close {{ position: absolute; top: 8px; right: 8px; }}
</style></head><body>
  <p style="margin: 300px 0 0 900px"><a id="behind" href="#more">More laptops</a></p>
  <div id="drawer" class="{opened}"><div>Item added to your cart! Dell 15</div>
    <button id="close" aria-label="Close">×</button>
    <button id="review">Review cart</button> <button id="checkout">Checkout</button>
  </div>
</body></html>"""


@needs_chrome
def test_a_drawer_in_place(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        return await actions_checked(page, [action(i) for i in IDS])

    _, blocked, _ = on_page(DRAWER.format(extra="", opened="open"), tmp_path, check, viewport=(1424, 800))
    assert blocked == {2: "covered by 'Item added to your cart! Dell 15 × Revie' (its close: 'Close')"}


@needs_chrome
def test_a_drawer_sliding_in_is_checked_once_it_stops(tmp_path: Path) -> None:
    html = DRAWER.format(extra="transform: translateX(100%); transition: transform 0.5s linear;", opened="")
    xpaths = json.dumps([f"//*[@id='{i}']" for i in IDS])

    async def check(page: Any) -> Any:
        await page.evaluate("document.getElementById('drawer').classList.add('open')")
        first = await page.evaluate(f"{JS_ELEMENTS_CHECKED}({xpaths}, 3)")
        return first, await actions_checked(page, [action(i) for i in IDS])

    first, (_, blocked, _) = on_page(html, tmp_path, check, viewport=(1424, 800))
    assert [pair[1] for pair in first[:2]] == ["moving", "moving"]
    assert 0 not in blocked and 1 not in blocked  # the drawer's Checkout and close buttons are never flagged


def test_moving_is_checked_again_then_never_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [[["", "moving"], ["", "moving"], ["", "covered by 'x'"]], [["", ""], ["", "moving"], ["", "off-screen"]]]
    calls: list[str] = []
    slept: list[float] = []

    async def fake_evaluate(_page: Any, script: str, default: Any = None) -> Any:
        calls.append(script)
        return answers[len(calls) - 1]

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(cdp_guard, "safe_evaluate", fake_evaluate)
    monkeypatch.setattr(cdp_guard.asyncio, "sleep", fake_sleep)
    _, blocked, _ = asyncio.run(actions_checked(None, [action(i) for i in IDS]))
    assert blocked == {2: "off-screen"}
    assert len(calls) == 2 and slept == [cdp_guard.MOVING_RECHECK_S]


def test_no_recheck_when_nothing_moves(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def fake_evaluate(_page: Any, script: str, default: Any = None) -> Any:
        calls.append(script)
        return [["", ""], ["", "hidden"]]

    monkeypatch.setattr(cdp_guard, "safe_evaluate", fake_evaluate)
    assert asyncio.run(actions_checked(None, [action("a"), action("b")])) == ({}, {1: "hidden"}, {})
    assert len(calls) == 1


SELF_COVER = """<!doctype html><html><head><style>
  body { margin: 0; font: 16px sans-serif; }
  #drawer { position: fixed; top: 0; right: 0; width: 500px; height: 100vh; background: #fff; z-index: 20; }
  #bar { position: fixed; top: 0; right: 0; width: 500px; height: 60px; background: #eee; z-index: 30; }
  #close { position: absolute; top: 15px; right: 15px; z-index: 1; }
  #popup { position: fixed; top: 0; left: 0; width: 300px; height: 300px; background: #ffd; z-index: 40; }
</style></head><body>
  <p style="margin: 20px"><a id="behind" href="#more">More laptops</a></p>
  <div id="drawer"><button id="close" aria-label="Close">×</button>
    <div id="bar">Item added to your cart!</div>
    <button id="checkout" style="margin-top: 100px">Checkout</button></div>
  <div id="popup">Join our newsletter</div>
</body></html>"""


@needs_chrome
def test_a_drawers_own_header_bar_does_not_cover_its_close_button(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        return await actions_checked(page, [action(i) for i in ("close", "checkout", "behind")])

    _, blocked, _ = on_page(SELF_COVER, tmp_path, check, viewport=(1000, 700))
    assert 0 not in blocked and 1 not in blocked  # the bar is inside the drawer's own fixed box
    assert blocked == {2: "covered by 'Join our newsletter'"}  # a popup over the page still covers
