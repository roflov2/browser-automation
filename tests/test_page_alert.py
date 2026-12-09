"""A page-level alert reaches the form state (Phase 6 #13). After the address lookup's suggestion was chosen, a red
banner stayed over the checkout: "Please enter your delivery address to calculate shipping options". It was tied to
no field and never in the form-state line, and the model went round DONE / CONFIRM / search for 15 steps."""

from __future__ import annotations

from pathlib import Path

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import scan_dom
from checkout_navigator.engine.classifier import form_state

ERRORS = "".join(f'<p class="field-error" role="alert">Please select option {i}</p>' for i in range(5))
PAGE = f"""<!doctype html><html><body><header><div class="banner" style="color:#c00">Free delivery over $99,
please note</div></header><main><h1>Checkout</h1>
<div class="checkout-banner" style="background:#d32f2f;color:#fff;padding:12px">Please enter your delivery address
to calculate shipping options</div>{ERRORS}
<label>Delivery address <input value="1 Example Pl, Latham ACT 2615"></label><button>CONFIRM</button></main>
</body></html>"""


@needs_chrome
def test_a_red_banner_tied_to_no_field_is_in_the_form_state(tmp_path: Path) -> None:
    dom = on_page(PAGE, tmp_path, scan_dom)
    state = form_state(dom, url="https://shop.example/checkout")
    line = next((x for x in state.splitlines() if "alert" in x), "")
    assert "Please enter your delivery address to calculate shipping options" in line, state
    assert "Free delivery" not in state


def test_an_alert_the_page_messages_already_quote_is_not_repeated() -> None:
    said = "Please enter your delivery address"
    dom = {"controls": [], "page_errors": [said], "page_alerts": [said]}
    assert "alert" not in form_state(dom)
