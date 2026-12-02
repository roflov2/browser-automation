"""The payment wall is not a product page with instalment offers (classifier.checkout_signals)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from checkout_navigator.engine.cdp_guard import Observation
from checkout_navigator.engine.classifier import PAYMENT_ACTION, checkout_signals


@pytest.mark.parametrize("text", ["Pay $42.49", "PAY $9.95 NOW", "Pay now", "Place order", "Confirm & pay"])
def test_payment_buttons_match(text: str) -> None:
    assert PAYMENT_ACTION.search(text)


@pytest.mark.parametrize(
    "text",
    ["or pay $5.31 per fortnight", "Pay $10.62 x 4 interest-free", "pay $7 a week", "pay $5.31 in 4 instalments",
     "Pay $21/month", "pay $4.25 fortnightly"],
)  # fmt: skip
def test_instalment_offers_do_not(text: str) -> None:
    assert not PAYMENT_ACTION.search(text)


def test_a_product_page_with_instalment_links_is_not_checkout() -> None:
    controls = [{"tag": "a", "text": "Pay $5 with Afterpay"}, {"tag": "a", "text": "Pay $7 with Zip"}]
    link = SimpleNamespace(description="'Pay $9 today' link", method="click")
    observed = Observation(actions=[link], dom={"controls": controls})
    assert not checkout_signals([], observed).at_checkout


def test_the_payment_wall_still_is() -> None:
    controls = [{"tag": "input", "type": "text", "label": "Card number"}, {"tag": "button", "text": "Pay $42.49"}]
    assert checkout_signals([], Observation(dom={"controls": controls})).at_checkout
