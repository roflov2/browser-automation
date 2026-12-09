"""Payment tiles named only by class words (Phase 6 #7). A checkout's current '3. PAYMENT' section showed a billing
address and six tiles the element list named 'BrainTree (show, default-braintree)', 'Pay Now (PayPalBrainTree, show)',
'Pay In 4 (PayIn4BrainTree, show)', 'GooglePay (show)', 'ZipPay (zip, show)' and 'AfterPay (show)'. The page check
found no payment signal on it for 12 steps ('Payment signals, not enough yet: inputs=[]')."""

from __future__ import annotations

from pathlib import Path

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import checkout_signals, payment_options

URL = "https://shop.example/checkout"
TILES = "".join(
    f'<li><a href="#{key}"><img alt="{alt}" src="/img/{file}.png" width="60" height="30"></a></li>'
    for key, file, alt in (
        ("cc", "default-braintree", "BrainTree"), ("pp", "PayPalBrainTree", "Pay Now"),
        ("p4", "PayIn4BrainTree", "Pay In 4"), ("gp", "show", "GooglePay"), ("zp", "zip", "ZipPay"),
        ("ap", "show", "AfterPay"),
    )
)
STEPS = """<!doctype html><html><body><main><h1>CHECKOUT</h1>
<section class="step done"><div class="step-title">1. CONTACT INFORMATION</div><p>a@example.test</p></section>
<section class="step done"><div class="step-title">2. DELIVERY &amp; COLLECTION</div>
<p>Home Delivery, 1 Example St Latham ACT 2615</p></section>
<section class="step {state}"><div class="step-title">3. PAYMENT</div><div class="step-body" style="{body}">
<p>Billing address: 1 Example St Latham ACT 2615</p><ul class="methods">{tiles}</ul></div></section>
{button}</main></body></html>"""


def _signals(html: str, tmp: Path) -> tuple[set[str], tuple[str, ...]]:
    dom = on_page(html, tmp, scan_dom, viewport=(1280, 2000))
    return payment_options(dom), checkout_signals([], Observation(dom=dom, url=URL), URL).input_signals


@needs_chrome
def test_the_current_payment_section_with_class_word_tiles_is_the_payment_step(tmp_path: Path) -> None:
    html = STEPS.format(state="current", body="", tiles=TILES, button="<button disabled>Proceed to secure payment</button>")
    options, inputs = _signals(html, tmp_path)
    assert {"card", "paypal", "instalments", "zip", "afterpay", "wallet"} <= options, options
    assert "payment_options" in inputs and "payment_choices" in inputs


@needs_chrome
def test_the_same_tiles_behind_continue_to_payment_are_not(tmp_path: Path) -> None:
    html = STEPS.format(state="closed", body="", tiles=TILES, button="<button>Continue to payment</button>")
    _, inputs = _signals(html, tmp_path)
    assert "payment_options" not in inputs and "payment_choices" not in inputs


def test_processor_and_class_word_names_are_kinds() -> None:
    names = ["BrainTree (show, default-braintree)", "Pay Now (PayPalBrainTree, show)", "Pay In 4 (PayIn4BrainTree, show)",
             "GooglePay (show)", "ZipPay (zip, show)", "AfterPay (show)"]  # fmt: skip
    dom = {"headings": ["3. PAYMENT"], "controls": [{"tag": "a", "text": n} for n in names]}
    assert payment_options(dom) >= {"card", "paypal", "instalments", "wallet", "zip", "afterpay"}


def test_with_no_payment_heading_a_checkout_progress_with_three_tiles_counts() -> None:
    names = ["BrainTree (show, default-braintree)", "Pay Now (PayPalBrainTree, show)", "ZipPay (zip, show)"]
    controls = [{"tag": "a", "text": n} for n in names]
    progress = "1. Contact information 2. Delivery & collection 3. Payment"
    assert payment_options({"checkout_progress": progress, "controls": controls}) >= {"card", "paypal", "zip"}
    assert payment_options({"controls": controls}) == set()
    footer = [{**c, "region": "footer"} for c in controls]
    assert payment_options({"checkout_progress": progress, "controls": footer}) == set()


def test_the_stagnation_hint_never_names_a_refused_or_pickup_control() -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from checkout_navigator.engine.navigator import first_unflagged  # noqa: PLC0415

    actions = [SimpleNamespace(description="'Select a Store' button", selector="xpath=//a[1]"),
               SimpleNamespace(description="'Proceed to secure payment' button", selector="xpath=//a[2]"),
               SimpleNamespace(description="'BrainTree (show, default-braintree)' link", selector="xpath=//a[3]")]  # fmt: skip
    observed = Observation(actions=actions, url=URL)
    assert first_unflagged(observed) == "'Proceed to secure payment' button"
    assert first_unflagged(observed, avoid={"proceed to secure  payment"}) == "'BrainTree (show, default-braintree)' link"


def test_a_box_listed_under_a_numbered_heading_by_its_text_is_dropped() -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from checkout_navigator.engine.navigator import drop_store_finders  # noqa: PLC0415

    box = {"tag": "input", "type": "text", "label": "", "text": "2. DELIVERY & COLLECTION", "value": "",
           "xpath": "/html[1]/body[1]/input[1]"}  # fmt: skip
    action = SimpleNamespace(description="'2. DELIVERY & COLLECTION' text field (empty)",
                             selector="xpath=/html[1]/body[1]/input[1]")  # fmt: skip
    observed = Observation(actions=[action], dom={"controls": [box]}, url=URL)
    drop_store_finders(observed)
    assert box.get("not_a_field") and not observed.actions
