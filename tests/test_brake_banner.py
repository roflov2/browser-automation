"""A final-purchase phrase inside a promo banner's sentence on a page that is no checkout is refused as a banner: no
DONE and no screenshot check; a real 'Place order' button still ends the run at the brake (Phase 5, smaller items).
On a listing, 'the first product card' resolved to a banner 'Get it in time for Christmas: Place your order to ensure
your gifts arrive in time for Christmas Day.', which matched 'Place your order'."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import EntryClassification, SiteArchetype
from checkout_navigator.engine.cdp_guard import CheckoutReachedInterrupt, Observation
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.stages import StageTracker

BANNER = "Get it in time for Christmas: Place your order to ensure your gifts arrive in time for Christmas Day."
LISTING = {"controls": [{"tag": "a", "text": f"Cushion {i} $2{i}.00", "href": f"/p/cushion-{i}", "xpath": f"/a{i}"}
                        for i in range(10)]}  # fmt: skip
ENTRY = EntryClassification(archetype=SiteArchetype.CATALOG_RETAIL, reasoning="a store")


def brake_end(label: str, matched: str, dom: dict[str, Any], url: str, stage: str,
              monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any] | None, list[str], int]:  # fmt: skip
    calls = []

    async def vision(*_args: Any, **_kwargs: Any) -> tuple[bool, str]:
        calls.append(1)
        return False, "vision"

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def url_of(_page: Any) -> str:
        return url

    monkeypatch.setattr(navigator, "_vision_vetoes", vision)
    monkeypatch.setattr(navigator, "snapshot", nothing)
    monkeypatch.setattr(navigator, "_url", url_of)
    tracker = StageTracker()
    tracker.see(stage, url)
    history: list[str] = []
    decision = NextAction(instruction="Click the first product card", reason="open a product")
    result = asyncio.run(navigator._brake_end(
        None, 4, CheckoutReachedInterrupt(label, matched), decision, Observation(dom=dom, url=url),
        {"stages": tracker}, history, ENTRY,
    ))  # fmt: skip
    return result, history, len(calls)


def test_a_banner_on_a_listing_is_refused_without_a_screenshot_check(monkeypatch: pytest.MonkeyPatch) -> None:
    result, history, calls = brake_end(BANNER, "Place your order", LISTING, "https://shop.example/c/cushions",
                                       "browse", monkeypatch)  # fmt: skip
    assert result is None and calls == 0 and "promo banner" in history[-1]


def test_a_place_order_button_at_checkout_still_stops_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = {"controls": [{"tag": "button", "text": "Place order", "xpath": "/b"}]}
    result, _, calls = brake_end("Place order", "Place order", checkout, "https://shop.example/checkout/payment",
                                 "form", monkeypatch)  # fmt: skip
    assert result is not None and result["status"] == "DONE" and calls == 1
    short, _, calls = brake_end("Place your order", "Place your order", LISTING, "https://shop.example/c/cushions",
                                "browse", monkeypatch)  # fmt: skip
    assert short is not None and short["status"] == "DONE" and calls == 1  # a button's own short name is no banner
