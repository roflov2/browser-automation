"""A page asking to retry is reloaded only when nothing typed is lost (navigator._reload_on_retry)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.navigator import AddressFollowUp, retry_as_page_error

RETRY = "Something went wrong, please try again."
PRODUCT = {"retry_message": RETRY, "controls": [{"tag": "button", "text": "Add to cart"}]}
FILLED = {
    "retry_message": RETRY,
    "controls": [
        {"tag": "input", "type": "email", "label": "Email", "value": "alex@example.test"},
        {"tag": "input", "type": "text", "label": "First name", "value": "Alex"},
        {"tag": "input", "type": "text", "label": "Postcode", "value": "2615"},
        {"tag": "button", "text": "Continue to payment"},
    ],
}


class FakePage:
    def __init__(self, url: str) -> None:
        self.url, self.loads = url, 0

    async def goto(self, url: str) -> None:
        self.loads += 1


@pytest.mark.parametrize(
    ("dom", "url", "reloaded"),
    [(PRODUCT, "https://shop.example/p/kettle", True), (FILLED, "https://shop.example/checkout/details", False),
     ({"retry_message": RETRY}, "https://shop.example/checkout", False)],
)  # fmt: skip
def test_only_a_browse_or_product_page_is_reloaded(
    monkeypatch: pytest.MonkeyPatch, dom: dict[str, Any], url: str, reloaded: bool
) -> None:
    async def scan(_page: Any) -> dict[str, Any]:
        return dom

    async def page_url(page: Any) -> str:
        return str(page.url)

    async def arrive(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", scan)
    monkeypatch.setattr(navigator, "_url", page_url)
    monkeypatch.setattr(navigator, "_arrive", arrive)
    page, history = FakePage(url), []
    context = {"archetype": SiteArchetype.CATALOG_RETAIL}
    assert asyncio.run(navigator._reload_on_retry(page, 3, context, AddressFollowUp(), history)) is reloaded
    assert page.loads == int(reloaded) and len(history) == int(reloaded)


def test_a_checkout_that_is_not_reloaded_passes_the_request_to_the_model() -> None:
    dom = {**FILLED, "controls": list(FILLED["controls"])}
    retry_as_page_error(dom, "https://shop.example/checkout/details")
    # With the forward button named (Phase 6 #10), once only.
    expected = [f"{RETRY} (the page asked to retry: press 'Continue to payment' again)"]
    assert dom["page_errors"] == expected
    retry_as_page_error(dom, "https://shop.example/checkout/details")
    assert dom["page_errors"] == expected
    product = dict(PRODUCT)
    retry_as_page_error(product, "https://shop.example/p/kettle")
    assert "page_errors" not in product
