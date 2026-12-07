"""Fix 4: 'no visible change; scrolled to recover' is capped at 2 in a row on the same page."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.engine import navigator
from checkout_navigator.engine.navigator import Stagnation

HOME = "https://shop.example/"


def test_the_failed_runs_sequence_scrolls_twice_then_stops() -> None:
    """Steps 3-16 of the failed run: clicks that did not open, each followed by a stagnation recovery."""
    guard = Stagnation()
    scrolled = []
    for line in [
        "step 3: Click on the 'Google Pixel Watch' product card. -> ok (same page: the link did not open)",
        "step 5: Click the 'Google Pixel Watch' product link. -> ok (same page: the link did not open)",
        "step 9: Click the Close button for an obstructive overlay. -> no visible effect (same page)",
        "step 11: Click the 'Google Pixel Watch' link to view the product page. -> ok (same page: the link did not open)",
    ]:
        guard.record(line)
        scrolled.append(guard.should_scroll(HOME))
    assert scrolled == [True, True, False, False]
    assert guard.message() == (
        "4 actions in a row changed nothing on this page. Scroll, or choose a different element, a visible product card or the "
        "site search."
    )


def test_a_step_that_did_something_resets_it() -> None:
    guard = Stagnation()
    assert guard.should_scroll(HOME) and guard.should_scroll(HOME)
    guard.record("step 19: Click the 'Close' button for the popup modal. -> ok (closed a dialog; same page)")
    assert guard.should_scroll(HOME)


@pytest.mark.parametrize(
    "line",
    [
        "step 4: Click 'Add to cart' -> no visible effect (same page)",
        "step 4: Click 'Join' refused ('Join' is on the never-click list); choose a different element",
        "step 4: Click 'Next' failed: Timeout",
        "step 4: Click 'Computers & Tablets' refused: the target is covered by 'PERKS'; close that popup first",
    ],
)
def test_steps_that_changed_nothing_do_not_reset_it(line: str) -> None:
    guard = Stagnation()
    guard.should_scroll(HOME)
    guard.should_scroll(HOME)
    guard.record(line)
    assert not guard.should_scroll(HOME)


def test_a_new_url_resets_it() -> None:
    guard = Stagnation()
    guard.should_scroll(HOME)
    guard.should_scroll(HOME)
    assert guard.should_scroll(HOME + "computers")


def test_capped_recovery_neither_scrolls_nor_observes_again(monkeypatch: pytest.MonkeyPatch) -> None:
    scrolls: list[Any] = []

    async def fake_scroll(*args: Any) -> None:
        scrolls.append(args)

    monkeypatch.setattr(navigator, "recover_from_stagnation", fake_scroll)
    guard, history = Stagnation(), list[str]()
    context: dict[str, Any] = {"hints": {}}
    results = [asyncio.run(navigator._recover(None, step, HOME, guard, context, history)) for step in (4, 6, 8)]
    assert results == [True, True, False]
    assert len(scrolls) == 2
    assert history[-1].startswith("step 8: 3 actions in a row changed nothing on this page.")


def test_with_a_cart_panel_open_it_names_the_panels_button_not_close() -> None:
    """A bag panel ('Item added to shopping cart') whose 'View cart' the close refusal named 13 times; the stagnation
    note then said to close the popup, contradicting it."""
    from checkout_navigator.engine.cdp_guard import Observation  # noqa: PLC0415

    controls = [{"tag": "button", "text": "Close", "in_dialog": True, "xpath": "/html/body/div[9]/button[1]"},
                {"tag": "a", "text": "View cart", "in_dialog": True, "xpath": "/html/body/div[9]/a[1]"}]  # fmt: skip
    dom = {"overlay": True, "overlay_text": "Item added to shopping cart Christmas Candy Canes", "dialogs": 1,
           "controls": controls}  # fmt: skip
    guard = Stagnation()
    guard.count = 13
    message = guard.message(Observation(dom=dom))
    assert "'View cart'" in message and "close it" not in message, message
