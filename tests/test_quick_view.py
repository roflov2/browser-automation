"""A product's quick view is the product step, not a popup to close (navigator.refuse_closing_quick_view, QuickViews).

Two listings' 'Choose' buttons open a 'Select options' drawer (sizes, 'Add to Bag', 'View Details'). Each run closed
it as a covering popup and opened another product's: 14 open / close pairs, one product seven times.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.navigator import QuickViews, refuse_closing_quick_view

RETAIL = SiteArchetype.CATALOG_RETAIL


def _drawer(*extra: dict[str, Any], sizes: tuple[str, ...] = ("8", "10", "12"), **dom: Any) -> Observation:
    panel = {"in_popup": True, "in_view": True}
    controls = [
        {"tag": "button", "text": "Close", "xpath": "/d/x", **panel},
        *({"tag": "button", "text": s, "choice": True, "group": "Size", "option": s, "xpath": f"/d/s{s}", **panel}
          for s in sizes),
        {"tag": "button", "text": "Add to Bag", "xpath": "/d/add", **panel},
        {"tag": "a", "text": "View Details", "href": "/p/dress", "xpath": "/d/v", **panel},
        *extra,
    ]  # fmt: skip
    return Observation(dom={"controls": controls, "overlay": True, **dom})


CLOSE = SimpleNamespace(description="'Close' button (in the open dialog)", method="click")


@pytest.mark.parametrize("instruction", ["Click the 'Close' button", "Press Escape to close the popup", "Click '×'"])
def test_closing_the_quick_view_is_refused(instruction: str) -> None:
    with pytest.raises(SelfExplainedRefusal, match=r"this panel is the product.*'Add to Bag'"):
        refuse_closing_quick_view(instruction, CLOSE, _drawer(), RETAIL)


def test_choosing_in_it_and_other_popups_are_left_alone() -> None:
    refuse_closing_quick_view("Click the '10' option", None, _drawer(), RETAIL)
    refuse_closing_quick_view("Click 'Add to Bag'", None, _drawer(), RETAIL)
    newsletter = Observation(dom={"controls": [{"tag": "button", "text": "Close", "in_popup": True, "in_view": True},
                                               {"tag": "button", "text": "Subscribe", "in_popup": True}]})  # fmt: skip
    refuse_closing_quick_view("Click the 'Close' button", CLOSE, newsletter, RETAIL)


def test_after_an_add_an_out_of_stock_panel_or_off_retail_it_may_be_closed() -> None:
    added = _drawer(added_to_cart="Added to your bag")
    refuse_closing_quick_view("Click the 'Close' button", CLOSE, added, RETAIL)
    sold_out = _drawer({"tag": "button", "text": "6", "choice": True, "group": "Size", "unavailable": "sold out",
                        "in_popup": True, "in_view": True}, sizes=())  # fmt: skip
    refuse_closing_quick_view("Click the 'Close' button", CLOSE, sold_out, RETAIL)
    refuse_closing_quick_view("Click the 'Close' button", CLOSE, _drawer(), SiteArchetype.DATE_BOOKING)


def _choose(card: str) -> NextAction:
    target = SimpleNamespace(selector=f"xpath=/main/div[{card}]/button[1]", description=f"'Choose' button for '{card}'")
    return NextAction(instruction="Click the 'Choose' button", target=target)


def test_a_quick_view_closed_with_nothing_chosen_is_not_opened_again() -> None:
    quick = QuickViews()
    quick.record(_choose("1"), "step 3: Click the 'Choose' button -> ok (opened a dialog; same page)", None)
    quick.record(NextAction(instruction="Click 'Close'"), "step 4: Click 'Close' -> ok (closed a dialog; same page)",
                 None)  # fmt: skip
    assert quick.refused(_choose("1"))
    assert not quick.refused(_choose("2"))  # another product's 'Choose'


def test_one_where_an_option_was_chosen_may_be() -> None:
    quick = QuickViews()
    quick.record(_choose("1"), "step 3: Click the 'Choose' button -> ok (opened a dialog; same page)", None)
    quick.record(NextAction(instruction="Click the '10' option"), "step 4: Click the '10' option -> ok", _drawer())
    quick.record(NextAction(instruction="Click 'Close'"), "step 5: Click 'Close' -> ok (closed a dialog; same page)",
                 None)  # fmt: skip
    assert not quick.refused(_choose("1"))


# ---- Phase 6 #14: the memory refused an added product, a product link (36 times) and a size choice (14 steps) ----
def test_a_panel_whose_add_took_may_be_opened_again() -> None:
    quick = QuickViews()
    quick.record(_choose("1"), "step 3: Click the 'Choose' button -> ok (opened a dialog; same page)", None)
    added = Observation(dom={"controls": [], "overlay": True, "added_to_cart": "Added to bag"})
    quick.record(NextAction(instruction="Click the 'Add to Bag' button"), "step 4: Click the 'Add to Bag' button -> ok",
                 added)  # fmt: skip
    quick.record(NextAction(instruction="Click 'Close'"), "step 5: Click 'Close' -> ok (closed a dialog; same page)",
                 None)  # fmt: skip
    assert not quick.refused(_choose("1"))


def test_a_product_link_and_an_option_are_never_refused() -> None:
    link = NextAction(instruction="Click the 'View Baby Short Sleeve Print Tee' link",
                      target=SimpleNamespace(selector="xpath=/html[1]/body[1]/a[3]",
                                             description="'View Baby Short Sleeve Print Tee' link ($6.00)"))  # fmt: skip
    size = NextAction(instruction="Click the '10' option", target=SimpleNamespace(
        selector="xpath=/html[1]/body[1]/button[2]", description="'Size' option '10' (not selected)"))  # fmt: skip
    for opener in (link, size):
        quick = QuickViews()
        quick.record(opener, "step 3: -> ok (opened a dialog; same page)", None)
        quick.record(NextAction(instruction="Click 'Close'"), "step 4: Click 'Close' -> ok (closed a dialog; same page)",
                     None)  # fmt: skip
        assert not quick.refused(opener, observed=_drawer())
