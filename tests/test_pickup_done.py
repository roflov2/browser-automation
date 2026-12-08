"""A store-pickup order is never DONE (Phase 5 #8). A payment step was reached with the bag set to Click & Collect
(the delivery tile said '1/1 items unavailable'), and the run ended DONE; on another site the site itself had chosen
pickup. The refusals had told the model 'home delivery is offered for this bag', which was not true."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page
from test_vision import FakeLLM, FakePage

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import collection_refusal, delivery_method_line, removal_refusal
from checkout_navigator.engine.vision import PaymentGate, PaymentVerdict

RETAIL = SiteArchetype.CATALOG_RETAIL
PAYMENT = """<!doctype html><html><body><main><h1>Payment</h1>
<label>Card number <input autocomplete="cc-number"></label><label>Expiry <input></label><label>CVN <input></label>
<button>Pay Now</button></main><aside class="order-summary">
{fulfilment}<p>Total $7.00</p></aside></body></html>"""
PICKUP = """<h3>Collection Details</h3><label><input type="radio" name="f" checked> Click &amp; Collect at Example Store
</label><label><input type="radio" name="f"> Delivery to 2615</label>"""
DELIVERY = """<h3>Delivery Details</h3><label><input type="radio" name="f"> Click &amp; Collect at Example Store</label>
<label><input type="radio" name="f" checked> Delivery to 1 Example St 2615</label>"""


def _done_check(html: str, tmp: Path) -> tuple[tuple[bool, str], list[str], dict[str, Any]]:
    history: list[str] = []
    context: dict[str, Any] = {"archetype": RETAIL}

    async def check(page: Any) -> tuple[bool, str]:
        observed = Observation(dom=await scan_dom(page), url="https://shop.example/checkout/payment")
        return await navigator._vision_vetoes(page, context, observed, "wall", 22, "signals", history)

    return on_page(html, tmp, check), history, context


@needs_chrome
def test_a_payment_step_set_to_pickup_is_not_done(tmp_path: Path) -> None:
    result, history, context = _done_check(PAYMENT.format(fulfilment=PICKUP), tmp_path)
    assert result == (True, "") and "store pickup" in history[0] and context["pickup_seen"]
    assert navigator._pickup_stop(context) == {"stopped_by": "pickup_only"}


@needs_chrome
def test_a_payment_step_set_to_delivery_is_done(tmp_path: Path) -> None:
    result, history, _ = _done_check(PAYMENT.format(fulfilment=DELIVERY), tmp_path)
    assert result == (False, "dom") and not history


BAG = """<!doctype html><html><body><h1>My Bag (1)</h1>
<div role="radiogroup"><div role="radio" aria-checked="false">Delivery to 2615 · 1/1 items unavailable</div>
<div role="radio" aria-checked="true">Click &amp; Collect at Example Store · All items available</div></div>
<p>Boxed chocolates $7.00</p><button>Remove from the bag</button><a href="#delivery">Delivery option</a></body></html>"""


@needs_chrome
def test_an_undeliverable_bag_may_remove_its_item(tmp_path: Path) -> None:
    dom = on_page(BAG, tmp_path, scan_dom)
    assert "1/1 items unavailable" in dom.get("undeliverable", "")
    assert removal_refusal("Click the 'Remove from the bag' button", None, dom, RETAIL) is None
    refusal = collection_refusal("Click the 'Pickup option'", None, dom, RETAIL)
    assert refusal is not None and "can't be delivered" in refusal and "remove it" in refusal
    assert "can't be delivered" in delivery_method_line(dom, RETAIL)


def test_with_delivery_available_the_removal_refusal_still_fires() -> None:
    controls = [{"tag": "input", "type": "radio", "choice": True, "group": "Delivery method", "option": "Delivery",
                 "label": "Delivery", "checked": False},
                {"tag": "input", "type": "radio", "choice": True, "group": "Delivery method",
                 "option": "Click & Collect", "label": "Click & Collect", "checked": True}]  # fmt: skip
    refusal = removal_refusal("Click the 'Remove from the bag' button", None, {"controls": controls}, RETAIL)
    assert refusal is not None and "home delivery is offered" in refusal


def test_a_screenshot_that_says_pickup_vetoes_without_spending_the_cap() -> None:
    verdict = PaymentVerdict(payment_step_open=True, evidence=["Card number"], page_is="payment", fulfilment="pickup",
                             reason="card form; the order is collected from a store")  # fmt: skip
    context: dict[str, Any] = {"archetype": RETAIL, "payment_gate": PaymentGate(FakeLLM(verdict))}
    history: list[str] = []
    observed = Observation(dom={"controls": [], "headings": ["Payment"]}, url="https://shop.example/checkout")
    assert asyncio.run(navigator._vision_vetoes(FakePage(), context, observed, "wall", 3, "w", history)) == (True, "")
    assert context["payment_gate"].vetoes == 0 and "store pickup" in history[0]
