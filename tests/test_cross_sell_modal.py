"""A cross-sell modal opened by the product's own add is not that product's options panel: closing it does not make
the add a refused reopen, and the stagnation hint never suggests the modal's controls or its 'Add N Items' bundle
(Phase 5 #6). After 'Often Bought Together' was closed, the page's own 'Add To Basket' was refused three times as a
reopen, and the hint sent the model to 'Add 4 Items To Basket'."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from checkout_navigator.engine.cdp_guard import Observation
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.navigator import BUNDLE_ADD, QuickViews, first_unflagged

URL = "https://shop.example/p/bath-towel-12345"
ADD = SimpleNamespace(selector="xpath=/main/button", description="'Add To Basket' button", method="click")
ADD_STEP = NextAction(instruction="Click the 'Add To Basket' button", reason="add", target=ADD)
CLOSE_STEP = NextAction(instruction="Click the 'Close' button", reason="close the overlay")
MODAL = Observation(url=URL, dom={"controls": [
    {"tag": "button", "text": "Close", "in_dialog": True, "xpath": "/d/x"},
    *({"tag": "button", "text": "Add", "in_dialog": True, "cross_sell": "Often Bought Together", "xpath": f"/d/i{i}"}
      for i in range(4)),
    {"tag": "button", "text": "Add 4 Items To Basket", "in_dialog": True, "xpath": "/d/all"},
]})  # fmt: skip
PANEL = Observation(url=URL, dom={"controls": [
    {"tag": "button", "text": "Close", "in_dialog": True, "xpath": "/d/x"},
    {"tag": "button", "text": "S", "choice": True, "group": "Size", "option": "S", "in_dialog": True, "xpath": "/d/s"},
]})  # fmt: skip


def views_after_close(open_panel: Observation) -> QuickViews:
    views = QuickViews()
    views.record(ADD_STEP, "step 9: Click the 'Add To Basket' button -> ok (opened a dialog; same page)", None, URL)
    views.record(CLOSE_STEP, "step 11: Click the 'Close' button -> ok (closed a dialog; same page)", open_panel, URL)
    return views


def test_closing_a_cross_sell_modal_does_not_refuse_the_add() -> None:
    assert not views_after_close(MODAL).refused(ADD_STEP, URL)
    assert views_after_close(PANEL).refused(ADD_STEP, URL)  # the product's own options panel still counts


def test_the_stagnation_hint_skips_the_bundle_and_the_cross_sell() -> None:
    actions = [
        SimpleNamespace(selector="xpath=/d/all", description="'Add 4 Items To Basket' button ($23.50)"),
        SimpleNamespace(selector="xpath=/d/i0", description="'Add' button"),
        SimpleNamespace(selector="xpath=/main/button", description="'Add To Basket' button"),
    ]
    observed = Observation(actions=actions, dom=MODAL.dom, url=URL)
    assert first_unflagged(observed) == "'Add To Basket' button"


@pytest.mark.parametrize(
    ("name", "bundle"),
    [("Add 4 Items To Basket", True), ("Add all 3 products", True), ("Add all to cart", True),
     ("Add 1 to cart", False), ("Add To Basket", False), ("Add to bag", False)],
)  # fmt: skip
def test_bundle_add(name: str, bundle: bool) -> None:
    assert bool(BUNDLE_ADD.search(name)) is bundle
