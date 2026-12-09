"""Back to the checkout after a detour: a click that opened a terms, privacy or help page (Bunnings' "Terms and
Conditions of Sale", opened by a click beside 'Continue to checkout') sends the run back to the last checkout page,
at most twice per checkout page."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.navigator import AddressFollowUp
from checkout_navigator.engine.stages import StageTracker, is_aside

CHECKOUT = "https://shop.example/checkout/review-cart"
TERMS_PAGE = {"headings": ["Online Retail and Special Order Terms and Conditions of Sale"], "controls": []}
CONTACT_FORM = {
    "headings": ["Terms & Conditions"],
    "controls": [{"tag": "input", "type": "text", "label": label, "value": ""} for label in ("Email", "First name")],
}


@pytest.mark.parametrize(
    ("dom", "url", "aside"),
    [
        ({}, "https://shop.example/terms-and-conditions", True),
        ({}, "https://shop.example/legal/privacy-policy", True),
        ({}, "https://shop.example/help/delivery", True),
        ({}, "https://shop.example/contact-us", True),
        ({}, "https://shop.example/stores/act/canberra", True),
        ({"headings": ["Search", "Privacy Policy"]}, "https://shop.example/info/12", True),
        (TERMS_PAGE, "https://shop.example/page/123", True),
        ({}, "https://shop.example/checkout/terms", False),  # a cart / checkout path is the checkout itself
        (CONTACT_FORM, "https://shop.example/terms", False),  # a page with a checkout form never is aside
        ({}, "https://shop.example/c/contact-lenses", False),
        ({"headings": ["Bath towels"]}, "https://shop.example/p/towel", False),
        ({"headings": ["A", "B", "C", "Privacy Policy"]}, "https://shop.example/x", False),  # only the first three
    ],
)
def test_is_aside(dom: dict[str, Any], url: str, aside: bool) -> None:
    assert is_aside(dom, url) is aside


def test_the_tracker_keeps_the_last_checkout_page() -> None:
    tracker = StageTracker()
    tracker.see("product", "https://shop.example/p/towel")
    assert tracker.checkout_url == ""
    tracker.see("cart", "https://shop.example/cart")
    tracker.see("browse", "https://shop.example/terms")
    assert tracker.checkout_url == "https://shop.example/cart"
    tracker.see("address", CHECKOUT)
    assert tracker.checkout_url == CHECKOUT


class Page:
    def __init__(self, url: str) -> None:
        self.current, self.visited = url, []

    async def url(self) -> str:
        return self.current

    async def goto(self, url: str) -> None:
        self.current = url
        self.visited.append(url)


def back(
    page: Page, dom: dict[str, Any], follow: AddressFollowUp, monkeypatch: pytest.MonkeyPatch, checkout: str = CHECKOUT
) -> tuple[bool, list[str]]:
    async def fake_scan(_page: Any) -> dict[str, Any]:
        return dom

    async def arrived(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", fake_scan)
    monkeypatch.setattr(navigator, "_arrive", arrived)
    context = NavigatorConfig().context()
    context["stages"] = StageTracker(checkout_url=checkout)
    history: list[str] = []
    went = asyncio.run(navigator._back_to_checkout(page, 14, context, follow, history))
    return went, history


def test_a_terms_page_sends_the_run_back_at_most_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    page, follow = Page("https://shop.example/page/123"), AddressFollowUp()
    went, history = back(page, TERMS_PAGE, follow, monkeypatch)
    assert went and page.visited == [CHECKOUT]
    assert history == [
        "step 14: the last click left the checkout for 'Online Retail and Special Order Terms and Conditions of "
        "Sale', a terms / privacy / help page that does not move the order on: went back to the checkout. Never "
        "click Terms & Conditions, Privacy or help links; press the step's own button"
    ]
    page.current = "https://shop.example/page/123"
    assert back(page, TERMS_PAGE, follow, monkeypatch)[0]
    page.current = "https://shop.example/page/123"
    assert back(page, TERMS_PAGE, follow, monkeypatch) == (False, [])  # twice at most


def test_nothing_before_the_checkout_or_on_it(monkeypatch: pytest.MonkeyPatch) -> None:
    terms = Page("https://shop.example/terms-and-conditions")
    assert back(terms, TERMS_PAGE, AddressFollowUp(), monkeypatch, checkout="") == (False, [])
    on_it = Page(CHECKOUT)
    assert back(on_it, TERMS_PAGE, AddressFollowUp(), monkeypatch) == (False, [])
    payment = Page("https://shop.example/checkout/payment")
    assert back(payment, {"headings": ["Payment"]}, AddressFollowUp(), monkeypatch) == (False, [])
    assert terms.visited == on_it.visited == payment.visited == []


class BackPage(Page):
    """A page with history: Back returns to the checkout step the run was on (Phase 5 #5)."""

    def __init__(self, url: str, back_to: str) -> None:
        super().__init__(url)
        self.back_to = back_to

    async def go_back(self) -> None:
        self.visited.append("back")
        self.current = self.back_to


def test_back_comes_before_the_checkout_s_address(monkeypatch: pytest.MonkeyPatch) -> None:
    step = "https://shop.example/app/checkout/#delivery-preferences"
    aside = "https://shop.example/information/policies/privacy-policy"

    async def scan(page: Any) -> dict[str, Any]:
        return {"headings": ["Delivery preferences"], "controls": []} if page.current == step else TERMS_PAGE

    async def arrived(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", scan)
    monkeypatch.setattr(navigator, "_arrive", arrived)
    for page, visited in ((BackPage(aside, step), ["back"]), (BackPage(aside, aside), ["back", CHECKOUT])):
        context = NavigatorConfig().context()
        context["stages"] = StageTracker()
        context["stages"].see("address", CHECKOUT)
        went = asyncio.run(navigator._back_to_checkout(page, 7, context, AddressFollowUp(), []))
        assert went and page.visited == visited
