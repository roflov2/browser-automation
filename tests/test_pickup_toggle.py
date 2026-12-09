"""An unselected pickup choice is not a chosen pickup (Phase 6 #1). The pickup check kept any element that merely
carried aria-selected / aria-checked, so a delivery tab beside an unselected 'Click & Collect' tab (and a one-page
checkout's 'Ship' / 'Pickup' toggle with Ship chosen) vetoed every DONE on a card form until the steps ran out."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, scan_dom

TABS = """<!doctype html><html><body><main><h2>Delivery</h2><div role="tablist">
<button role="tab" aria-selected="{deliver}" id="a-T-postal" class="tab">Postal Address</button>
<button role="tab" aria-selected="{collect}" id="tab-post" class="tab">Post office Click &amp; Collect</button>
</div><label>Card number <input autocomplete="cc-number"></label></main></body></html>"""

TOGGLE = """<!doctype html><html><body><main><div role="radiogroup" aria-label="Choose a delivery method">
<div role="radio" aria-checked="{ship}" tabindex="0" class="choice">Ship</div>
<div role="radio" aria-checked="{pickup}" tabindex="0" class="choice">Pickup</div></div>
<label>Card number <input autocomplete="cc-number"></label></main></body></html>"""

FIND_IN_STORE = """<!doctype html><html><body><main><h1>Cart</h1>
<button class="find-in-store button-block">Click &amp; Collect</button></main></body></html>"""

HIDDEN_RADIO = """<!doctype html><html><head><style>.toggle input { position: absolute; opacity: 0; }
label { display: inline-block; padding: 8px; }</style></head><body><main><div class="toggle">
<input type="radio" name="d" id="toggle_delivery-toggle_HomeDelivery">
<label for="toggle_delivery-toggle_HomeDelivery" class="tile selected">Home Delivery</label>
<input type="radio" name="d" id="toggle_delivery-toggle_ClickAndCollect" checked>
<label for="toggle_delivery-toggle_ClickAndCollect" class="tile">Click &amp; Collect</label></div>
</main></body></html>"""


def _said(html: str, tmp: Path) -> str:
    async def check(page: Any) -> str:
        return await navigator._pickup_chosen(page)

    return on_page(html, tmp, check)


@needs_chrome
def test_an_unselected_collect_tab_is_not_pickup(tmp_path: Path) -> None:
    assert _said(TABS.format(deliver="true", collect="false"), tmp_path) == ""


@needs_chrome
def test_a_selected_collect_tab_is_pickup(tmp_path: Path) -> None:
    assert "Click & Collect" in _said(TABS.format(deliver="false", collect="true"), tmp_path)


@needs_chrome
def test_a_ship_toggle_with_ship_chosen_is_not_pickup(tmp_path: Path) -> None:
    assert _said(TOGGLE.format(ship="true", pickup="false"), tmp_path) == ""


@needs_chrome
def test_a_ship_toggle_with_pickup_chosen_is_pickup(tmp_path: Path) -> None:
    assert _said(TOGGLE.format(ship="false", pickup="true"), tmp_path) == "Pickup"


@needs_chrome
def test_a_find_in_store_button_is_not_pickup(tmp_path: Path) -> None:
    assert _said(FIND_IN_STORE, tmp_path) == ""


@needs_chrome
def test_a_hidden_checked_radio_gives_way_to_the_visible_selected_tile(tmp_path: Path) -> None:
    assert _said(HIDDEN_RADIO, tmp_path) == ""


def test_the_element_list_overrules_the_page_check() -> None:
    """The check says pickup, the scan says Ship is selected and Pickup is not: the scan wins."""

    class Page:
        async def evaluate(self, _expression: str) -> Any:
            return "Pickup"

    controls = [{"tag": "div", "role": "radio", "choice": True, "group": "Choose a delivery method", "option": "Ship",
                 "label": "Ship", "checked": True},
                {"tag": "div", "role": "radio", "choice": True, "group": "Choose a delivery method", "option": "Pickup",
                 "label": "Pickup", "checked": False}]  # fmt: skip
    context: dict[str, Any] = {"archetype": SiteArchetype.CATALOG_RETAIL}
    observed = Observation(dom={"controls": controls}, url="https://shop.example/checkouts/cn/1")
    history: list[str] = []
    assert asyncio.run(navigator._vision_vetoes(Page(), context, observed, "wall", 9, "w", history)) == (False, "dom")
    assert "pickup_seen" not in context and not history


@needs_chrome
def test_the_toggle_scan_overrules_nothing_when_pickup_is_chosen(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[bool, str]:
        observed = Observation(dom=await scan_dom(page), url="https://shop.example/checkouts/cn/1")
        context: dict[str, Any] = {"archetype": SiteArchetype.CATALOG_RETAIL}
        return await navigator._vision_vetoes(page, context, observed, "wall", 9, "w", [])

    assert on_page(TOGGLE.format(ship="false", pickup="true"), tmp_path, check) == (True, "")
