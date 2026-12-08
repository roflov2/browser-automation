"""An express-checkout wallet (Amazon Pay, Google Pay, Apple Pay, PayPal, Shop Pay) leaves the shop for a third-party
sign-in: the run clicked 'Amazon Pay' beside a half-filled billing form, typed the test email into Amazon's sign-in and
was sent a one-time code. Such a click is refused; the shop's own form and Continue / Checkout buttons are not."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from checkout_navigator.engine.cdp_guard import SelfExplainedRefusal
from checkout_navigator.engine.navigator import refuse_express_wallet


@pytest.mark.parametrize(
    "instruction",
    [
        "Click the 'Express Checkout button for Amazon Pay.'",
        "Click the 'Google Pay' button",
        "Click the 'G Pay' button to check out faster",
        "Click 'Apple Pay'",
        "Click the 'PayPal Checkout' button in the cart",
        "Click the 'Buy with Shop Pay' button",
        "Click the 'Buy with shop' button",
        "Click the 'Express checkout' button",
    ],
)
def test_an_express_wallet_click_is_refused(instruction: str) -> None:
    with pytest.raises(SelfExplainedRefusal, match="express"):
        refuse_express_wallet(instruction, None)


def test_the_target_observe_matched_counts_too() -> None:
    target = SimpleNamespace(description="Express Checkout button for Amazon Pay.")
    with pytest.raises(SelfExplainedRefusal, match="express"):
        refuse_express_wallet("Click the first button in the checkout box", target)


@pytest.mark.parametrize(
    "instruction",
    [
        "Click the 'Checkout' button",
        "Click 'Continue to payment'",
        "Click the 'Secure Checkout' button",
        "Click the 'Credit card' option",
        "Type %email% into the 'Email' field",
        # Why it is clicked is not what is clicked: the reason may name the wallet it passes over.
        "Click 'Checkout as Guest' rather than 'Amazon Pay'",
        "Click the 'Shop now' link",
    ],
)
def test_the_shops_own_checkout_is_not(instruction: str) -> None:
    refuse_express_wallet(instruction, None)
