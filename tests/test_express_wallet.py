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


@pytest.mark.parametrize(
    ("instruction", "description"),
    [
        # Phase 6 #2: the block the button sits in is not the button (three sites in the rerun).
        ("Click the 'CHECKOUT SECURELY' button for 'Express Checkout $19.99'",
         "'CHECKOUT SECURELY' button for 'Express Checkout $19.99'"),
        ("Click the 'CHECKOUT' button for 'By paying with my card, I agree to the PayPal Privacy Statem $70.00'",
         "'CHECKOUT' button for 'By paying with my card, I agree to the PayPal Privacy Statem $70.00'"),
        ("Click the first button in the cart", "'Checkout Securely' button for 'Express Checkout $270.99'"),
    ],
)  # fmt: skip
def test_the_context_label_is_not_the_control(instruction: str, description: str) -> None:
    refuse_express_wallet(instruction, SimpleNamespace(description=description))


def test_a_wallet_named_in_the_target_is_still_refused() -> None:
    target = SimpleNamespace(description="'PayPal Checkout' button for 'Order summary $70.00'")
    with pytest.raises(SelfExplainedRefusal, match="express"):
        refuse_express_wallet("Click the first button in the cart", target)


def test_a_wallet_matched_for_a_checkout_label_is_still_refused() -> None:
    with pytest.raises(SelfExplainedRefusal, match="express"):
        refuse_express_wallet("Click the 'Checkout' button", SimpleNamespace(description="'PayPal Checkout' button"))
