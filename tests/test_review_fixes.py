"""Fixes from the review of PR 60's guards: each case is one a guard got wrong before."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, _frame_fields_in_session, scan_dom
from checkout_navigator.engine.classifier import (
    NextAction,
    NextActionModel,
    Undeliverable,
    _blocked_outcome,
    street_part_refusal,
)
from checkout_navigator.engine.navigator import AddressFollowUp, CartAdds, QuickViews, refuse_leaving_checkout

RETAIL = SiteArchetype.CATALOG_RETAIL


# 1. A panel closed with nothing chosen is refused again on its own page only.
def _add(product: str) -> NextAction:
    target = SimpleNamespace(selector="xpath=/html[1]/body[1]/main[1]/button[1]", description="'Add to Cart' button")
    return NextAction(instruction="Click the 'Add to Cart' button", target=target)


def test_a_closed_panel_is_refused_on_its_own_page_only() -> None:
    quick = QuickViews()
    page_a, page_b = "https://shop.example/p/a", "https://shop.example/p/b"
    quick.record(_add("a"), "step 3: Click the 'Add to Cart' button -> ok (opened a dialog; same page)", None, page_a)
    quick.record(NextAction(instruction="Click 'Continue shopping'"),
                 "step 4: Click 'Continue shopping' -> ok (closed a dialog; same page)", None, page_a)  # fmt: skip
    assert quick.refused(_add("a"), page_a)
    assert not quick.refused(_add("b"), page_b)  # same template xpath, another product


# 2. 'Size:' with the options on the lines below names no choice.
SIZES_UNCHOSEN = """<!doctype html><html><body><main><h1>Slim Jean</h1>
<div class="sizes"><p>Size:</p><a href="#" role="button" class="size-box">6</a>
<a href="#" role="button" class="size-box">8</a><a href="#" role="button" class="size-box">10</a></div>
<button>ADD TO CART</button></main></body></html>"""


@needs_chrome
def test_a_size_heading_with_no_choice_marks_no_size_chosen(tmp_path: Path) -> None:
    dom = on_page(SIZES_UNCHOSEN, tmp_path, scan_dom)
    sizes = [c for c in dom["controls"] if c.get("tag") == "a" and c.get("text") in ("6", "8", "10")]
    assert len(sizes) == 3 and not any(c.get("checked") for c in sizes), sizes


# 3. A bot check on a page a frame held is still a block.
def test_a_bot_check_on_a_frame_page_is_not_turned_into_stuck() -> None:
    url = "https://shop.example/store/cart"
    footer = {"tag": "a", "text": "Help", "region": "footer", "xpath": "/html[1]/body[1]/footer[1]/a[1]"}
    observed = Observation(
        actions=[SimpleNamespace(selector=f"xpath={footer['xpath']}", description="'Help' link", method="click")],
        dom={"controls": [footer]}, url=url,
    )  # fmt: skip
    decision = NextActionModel(instruction=None, blocked_reason="A CAPTCHA asks to verify you are human",
                               reason="bot check")  # fmt: skip
    outcome = _blocked_outcome(decision, observed, {"frame_pages": {"shop.example/store/cart"}})
    assert outcome is not None and outcome.blocked_reason and not outcome.stuck


# 4. A header-cart click that found nothing is not recorded as opening the cart.
def test_a_header_cart_click_that_found_nothing_is_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakePage:
        url = "https://shop.example/p/tee"

        async def evaluate(self, _expression: str) -> bool:
            return False

    async def page_url(page: Any) -> str:
        return str(page.url)

    async def arrive(*_args: Any) -> None:
        return None

    dom = {"added_to_cart": "Added to bag",
           "controls": [{"tag": "span", "label": "1 items currently in your cart", "region": "nav",
                         "xpath": "/html[1]/body[1]/header[1]/span[1]"}]}  # fmt: skip

    async def scan(_page: Any) -> dict[str, Any]:
        return dom

    monkeypatch.setattr(navigator, "scan_dom", scan)
    monkeypatch.setattr(navigator, "_url", page_url)
    monkeypatch.setattr(navigator, "_arrive", arrive)
    history = ["step 7: Click the 'Bag' link -> no visible effect"]
    done = asyncio.run(navigator._to_cart_after_add(FakePage(), 9, {"archetype": RETAIL}, AddressFollowUp(), history))
    assert not done and len(history) == 1


# 5. A '+' that opens a section is not a quantity.
def test_a_plus_that_opens_a_section_is_not_refused() -> None:
    adds = CartAdds()
    assert adds.refusal("Click '+' to expand the 'Delivery details' section", None, {}, "https://s.example/c", False) is None
    assert adds.refusal("Click the '+' button", None, {}, "https://s.example/c", False)  # still a quantity


# 6. The checkout's own way on, with the total in it, is not leaving the checkout.
@pytest.mark.parametrize("label", ["Continue to payment - $59.95", "Proceed $59.95"])
def test_a_forward_link_with_the_total_is_not_refused(label: str) -> None:
    controls = [{"tag": "a", "text": label, "href": "/payment", "xpath": "/html[1]/body[1]/main[1]/a[1]"}]
    observed = Observation(dom={"controls": controls}, url="https://shop.example/checkout")
    refuse_leaving_checkout(f"Click the '{label}' link", None, observed, RETAIL)


# 7. One field for the street's name and number takes the whole street line.
def test_a_field_for_both_street_name_and_number_takes_the_street_line() -> None:
    persona = {"street_number": "1", "street_name": "Jeffcott Place"}
    assert street_part_refusal("Type %street_address% into the 'Street name and number' field", None, persona) is None
    assert street_part_refusal("Type %street_address% into the 'Street name' field", None, persona)


# 8. A shown frame that has navigated since its src was set is still read; a hidden frame is not.
def _frame_call(targets: list[dict[str, Any]], attached: list[str]) -> Any:
    async def call(method: str, params: dict[str, Any], session: str | None = None) -> dict[str, Any]:
        if method == "Target.getTargets":
            return {"targetInfos": targets}
        if method == "Target.attachToTarget":
            attached.append(params["targetId"])
            return {"sessionId": f"s-{params['targetId']}"}
        if method == "Runtime.evaluate":
            return {"result": {"value": {"url": session, "fields": ["Card number"]}}}
        return {}

    return call


def test_a_navigated_shown_frame_is_read_and_a_hidden_origin_is_not() -> None:
    page = "https://shop.example/checkout"
    targets = [{"targetId": "P", "type": "page", "url": page},
               {"targetId": "F", "type": "iframe", "parentId": "P", "url": "https://pay.example/checkout/abc/card"}]  # fmt: skip
    attached: list[str] = []
    asyncio.run(_frame_fields_in_session(_frame_call(targets, attached), page, shown=["https://pay.example/session/abc"]))
    assert attached == ["F"]
    attached.clear()
    asyncio.run(_frame_fields_in_session(_frame_call(targets, attached), page, shown=["https://pay.example/session/abc"],
                                         hidden=["https://pay.example/login"]))  # fmt: skip
    assert attached == []


# 9. A message still showing for an old item does not mark the next product.
def test_a_message_still_showing_does_not_mark_the_next_product() -> None:
    said = {"page_errors": ["This item is not available for delivery"]}
    items = Undeliverable()
    items.see({"headings": ["Gauge"]}, "https://shop.example/p/a", "https://shop.example/p/a")
    items.see(said, "https://shop.example/cart", "https://shop.example/p/a")
    items.see({"headings": ["Mug"]}, "https://shop.example/p/b", "https://shop.example/p/b")
    items.see(said, "https://shop.example/cart", "https://shop.example/p/b")
    assert list(items.items) == ["shop.example/p/a"]


# 10. After an item is removed at checkout, a new add is allowed.
def test_a_removed_item_lets_a_new_add_through_at_checkout() -> None:
    adds = CartAdds(url="shop.example/p/a", at_checkout=True)
    add = "Click the 'Add to Cart' button"
    assert adds.refusal(add, None, {}, "https://shop.example/p/b", False)
    adds.removed()
    assert adds.refusal(add, None, {}, "https://shop.example/p/b", False) is None
