"""A step is judged by the label of what it clicks, not by the words around it.

- 'Add to Cart' button for 'Click & Collect Bonus $5 voucher...' was refused as click and collect (collection_choice
  read the nearby promo text).
- "Click the '<multiplication sign>' link" with that link's target index was refused eight times: the label has no letters, so no word
  of it matched the element.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from checkout_navigator.engine.cdp_guard import Observation
from checkout_navigator.engine.classifier import collection_choice, missing_click_label, target_matches_instruction


@pytest.mark.parametrize(
    "instruction",
    ["Click the 'Add to Cart' button for 'Click & Collect Bonus $5 voucher. Find out more. Ready in 2'.",
     "Click the 'ADD TO CART' button for '$5 in-store voucher when you Click & Collect.'"],
)  # fmt: skip
def test_nearby_promo_text_is_not_the_choice(instruction: str) -> None:
    assert collection_choice(instruction) is None


@pytest.mark.parametrize("instruction", ["Click the 'Click & Collect' option", "Click 'Pick up in store'"])
def test_a_collect_option_is_still_refused(instruction: str) -> None:
    assert collection_choice(instruction) is not None


@pytest.mark.parametrize("symbol", ["×", "✕", "✖", "x", "X"])
def test_a_symbol_close_label_matches_its_element(symbol: str) -> None:
    instruction = f"Click the '{symbol}' link to close the popup."
    assert target_matches_instruction(instruction, f"'{symbol}' link (in the header / navigation)")
    assert target_matches_instruction(instruction, "'Close' button (in the open dialog)")
    link = SimpleNamespace(description="'×' link (in the header / navigation)", method="click")
    assert missing_click_label(instruction, Observation(actions=[link])) is None


def test_a_symbol_does_not_match_another_element() -> None:
    assert not target_matches_instruction("Click the '×' link", "'Proceed to Checkout' link")
    assert not target_matches_instruction("Click the 'XS' option", "'Close' button")
