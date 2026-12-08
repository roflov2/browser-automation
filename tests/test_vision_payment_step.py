"""The screenshot check's vetoes (Phase 5 #1(a), #4, #13). One contact form filled field by field spent all three of
a run's vetoes, and the DOM's false DONE then stood; and 11 real DONEs were saved only because the cap ran out, the
check having judged a viewport scrolled away from the card fields, or read a payment-methods page as 'not open'."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from test_vision import JPEG, FakeLLM, FakePage

from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.vision import MAX_VETOES, VISION_SYSTEM, PaymentGate, PaymentVerdict, confirms

URL = "https://shop.example/checkout"
CONTACT_NO = PaymentVerdict(payment_step_open=False, evidence=[], page_is="contact_or_delivery",
                            reason="A contact information form for order delivery details")  # fmt: skip
OPEN = PaymentVerdict(payment_step_open=True, evidence=["Card number"], page_is="payment", reason="card form")


def _field(label: str, value: str = "", n: int = 1) -> dict[str, Any]:
    return {"tag": "input", "type": "text", "label": label, "value": value, "xpath": f"/html[1]/body[1]/input[{n}]"}


def _contact(values: dict[str, str], heading: str = "Order details") -> Observation:
    names = ["First name", "Last name", "Email address", "Mobile number"]
    controls = [_field(name, values.get(name, ""), i + 1) for i, name in enumerate(names)]
    controls.append({"tag": "button", "text": "Continue to payment", "xpath": "/html[1]/body[1]/button[1]"})
    for kind in ("Credit card", "PayPal", "Afterpay", "Zip"):
        controls.append({"tag": "a", "text": kind, "xpath": f"/html[1]/body[1]/a[{len(controls)}]"})
    return Observation(dom={"controls": controls, "headings": [heading, "Payment"]}, url=URL)


def _gated(*answers: Any) -> tuple[dict[str, Any], FakeLLM]:
    llm = FakeLLM(*answers)
    return {"payment_gate": PaymentGate(llm)}, llm


def _vetoes(context: dict[str, Any], observed: Observation, step: int, history: list[str]) -> tuple[bool, str]:
    return asyncio.run(navigator._vision_vetoes(FakePage(), context, observed, "wall", step, "w", history))


# ---- #1(a): a veto is spent per page, not per typed field ---------------------------------------------------------
def test_typing_into_one_form_spends_one_veto() -> None:
    context, llm = _gated(*[CONTACT_NO] * 4)
    history: list[str] = []
    typed: dict[str, str] = {}
    for step, name in enumerate(["", "First name", "Email address", "Last name"]):
        if name:
            typed[name] = "x"
        assert _vetoes(context, _contact(dict(typed)), 12 + step, history) == (True, "")
    gate = context["payment_gate"]
    assert gate.vetoes == 1 and len(history) == 1
    assert len(llm.calls) == 1  # the payment signals did not change: the earlier verdict is reused


def test_three_pages_are_three_vetoes_and_a_fourth_page_decides_by_its_signals() -> None:
    context, _ = _gated(*[CONTACT_NO] * 4)
    pages = [_contact({}, heading) for heading in ("Order details", "Delivery", "Gift options", "Review")]
    results = [_vetoes(context, page, n, []) for n, page in enumerate(pages)]
    assert results[:MAX_VETOES] == [(True, "")] * MAX_VETOES and results[MAX_VETOES] == (False, "dom")
    assert context["payment_gate"].vetoes == MAX_VETOES


# ---- #13: a contradictory 'no' -------------------------------------------------------------------------------------
def test_a_no_that_says_payment_page_with_payment_evidence_reads_as_open() -> None:
    assert confirms(PaymentVerdict(payment_step_open=False, page_is="payment", evidence=["'Credit Card'"],
                                   reason="This page requests the user to select a payment method"))  # fmt: skip
    assert not confirms(PaymentVerdict(payment_step_open=False, page_is="contact_or_delivery", evidence=[],
                                       reason="the contact step"))  # fmt: skip


def _payment_methods_page() -> Observation:
    controls = [{"tag": "input", "type": "radio", "label": kind, "xpath": f"/html[1]/body[1]/input[{i}]"}
                for i, kind in enumerate(("Credit Card", "PayPal", "Afterpay", "Zip"), 1)]  # fmt: skip
    controls.append({"tag": "button", "text": "Place order", "xpath": "/html[1]/body[1]/button[1]"})
    return Observation(dom={"controls": controls, "headings": ["Payment", "Payment methods"]}, url=URL)


def test_payment_choices_and_a_pay_button_are_not_vetoed_by_a_weak_no() -> None:
    weak = PaymentVerdict(payment_step_open=False, page_is="contact_or_delivery", evidence=["PayPal"],
                          reason="payment methods listed but no card fields")  # fmt: skip
    context, _ = _gated(weak)
    assert _vetoes(context, _payment_methods_page(), 19, []) == (False, "dom:payment_choices")
    assert context["payment_gate"].vetoes == 0


def test_the_contact_page_with_closed_payment_choices_is_still_vetoed() -> None:
    context, _ = _gated(CONTACT_NO)
    assert _vetoes(context, _contact({}), 12, []) == (True, "")


# ---- #4: card fields --------------------------------------------------------------------------------------------
def _card_page(address_empty: bool = True) -> Observation:
    controls = [_field("Card number*", n=1), _field("Expiration month*", n=2), _field("CVV*", n=3),
                _field("Address line 1*", "" if address_empty else "1 Example St", n=4), _field("Suburb*", n=5)]  # fmt: skip
    return Observation(dom={"controls": controls, "headings": ["Add payment information"]}, url=URL)


def test_card_fields_are_not_vetoed_by_a_no_that_reads_the_address_block() -> None:
    context, _ = _gated(CONTACT_NO)
    assert _vetoes(context, _card_page(), 24, []) == (False, "dom:card_fields")


def test_card_fields_on_a_page_read_as_a_login_are_still_vetoed() -> None:
    login = PaymentVerdict(payment_step_open=False, page_is="login", evidence=[], reason="a sign-in step")
    context, _ = _gated(login)
    assert _vetoes(context, _card_page(), 3, []) == (True, "")


def test_an_open_card_section_under_an_empty_address_block_is_done() -> None:
    """The user's rule (2026-12-09): a one-page checkout with its card entry open is the payment step, whatever is
    still empty above it. The check is told so, and is told what the page's fields are."""
    assert "single-page checkout" in VISION_SYSTEM and "whatever contact or address fields" in VISION_SYSTEM
    context, llm = _gated(OPEN)
    assert _vetoes(context, _card_page(address_empty=True), 5, []) == (False, "dom+vision")
    assert "'Card number*'" in llm.calls[0][0]["text"]


CARD_FORM = """<!doctype html><html><body style="margin:0"><h1>Add payment information</h1>
<label>Cardholder Name* <input id="name"></label><br><label>Card number* <input id="card"></label><br>
<label>Expiration month* <select id="mm"><option>01</option></select></label><label>CVV* <input id="cvv"></label>
<div style="height:1600px"><h2>Billing address</h2><label>Address line 1* <input></label>
<label>Suburb* <input></label></div><button>Next</button><h2>Step 3: Review order</h2></body></html>"""


@needs_chrome
def test_the_check_s_screenshot_has_the_card_number_in_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def check(page: Any) -> float:
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        observed = Observation(dom=await scan_dom(page), url=URL)

        async def capture(shot_page: Any, scale: float = 1.0) -> bytes:
            seen["box"] = await shot_page.evaluate(
                "(() => { const r = document.getElementById('card').getBoundingClientRect();"
                " return [r.top, r.bottom, innerHeight]; })()"
            )
            return JPEG

        monkeypatch.setattr(navigator, "capture", capture)
        assert await navigator._payment_shot(page, observed) == JPEG
        return float(await page.evaluate("window.scrollY"))

    scroll_after = on_page(CARD_FORM, tmp_path, check)
    top, bottom, height = seen["box"]
    assert top >= 0 and bottom <= height
    assert scroll_after > 1000  # scrolled back to where the step was
