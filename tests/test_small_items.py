"""Smaller items from the retail re-run.

- "Click the 'Sign up Now' close button for the newsletter popup" was refused as signing up: the model quoted the
  popup's title, and called the control a close button.
- "Type '%address%' into the size selection field" was accepted on a product page.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from checkout_navigator.engine.cdp_guard import SelfExplainedRefusal
from checkout_navigator.engine.navigator import refuse_account_creation, refuse_bad_typing


def test_a_close_button_named_by_its_popup_title_is_not_a_sign_up() -> None:
    refuse_account_creation("Click the 'Sign up Now' close button for the newsletter popup", None)
    with pytest.raises(SelfExplainedRefusal):
        refuse_account_creation("Click the 'Sign up Now' button", None)


@pytest.mark.parametrize(
    "instruction",
    ["Type '%address%' into the size selection field", "Type %postcode% into the 'Colour' field",
     "Type %street_address% into the 'Quantity' field"],
)  # fmt: skip
def test_a_shopper_detail_is_never_typed_into_a_product_option(instruction: str) -> None:
    with pytest.raises(SelfExplainedRefusal, match="product option"):
        refuse_bad_typing(instruction, SimpleNamespace(description="", method="fill"), None)
