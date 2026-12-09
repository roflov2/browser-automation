"""A checkout's 'please retry' is retried (Phase 6 #10). After 'Proceed to Delivery Options' the form showed
"Something went wrong, please retry." The model pressed Cancel, then Change, and reported no way forward; it never
pressed the forward button again. And the first product chosen was a personalised one ('Enter up to 11 characters')."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal, scan_dom
from checkout_navigator.engine.navigator import AddressFollowUp, refuse_personalisation

RETAIL = SiteArchetype.CATALOG_RETAIL
PAGE = """<!doctype html><html><body><ol class="progress"><li>Bag</li><li>Delivery</li><li>Details</li>
<li>Payment</li></ol><main><h1>Delivery</h1><p id="msg"></p><button>Cancel</button>
<button id="go" onclick="this.dataset.n = (+this.dataset.n || 0) + 1;
 document.getElementById('msg').textContent = this.dataset.n < 2 ? 'Something went wrong, please retry.' : '';
 if (this.dataset.n >= 2) document.querySelector('h1').textContent = 'Delivery options'">Proceed to Delivery Options</button>
</main></body></html>"""


@needs_chrome
def test_a_retry_request_after_a_forward_click_presses_it_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(navigator, "RETRY_FORWARD_WAIT_S", 0.1)

    async def check(page: Any) -> tuple[bool, str, list[str], list[str]]:
        await page.evaluate("document.getElementById('go').click()")
        dom = await scan_dom(page)
        navigator.retry_as_page_error(dom, "https://shop.example/checkout/delivery")
        context: dict[str, Any] = {"archetype": RETAIL,
                                   "last_instruction": "Click the 'Proceed to Delivery Options' button"}  # fmt: skip
        history: list[str] = []
        moved = await navigator._retry_forward(page, 22, context, AddressFollowUp(), history)
        heading = await page.evaluate("document.querySelector('h1').textContent")
        return moved, heading, history, [str(e) for e in dom.get("page_errors") or []]

    moved, heading, history, errors = on_page(PAGE, tmp_path, check)
    assert any("press 'Proceed to Delivery Options' again" in e for e in errors), errors
    assert moved and heading == "Delivery options" and "pressed 'Proceed to Delivery Options' again" in history[0]


def test_no_retry_after_another_kind_of_click() -> None:
    import asyncio  # noqa: PLC0415

    context: dict[str, Any] = {"archetype": RETAIL, "last_instruction": "Click the 'Cancel' button"}
    assert not asyncio.run(navigator._retry_forward(None, 3, context, AddressFollowUp(), []))


def test_typing_into_a_personalisation_field_is_refused() -> None:
    field = {"tag": "input", "label": "Enter up to 11 characters", "xpath": "/html[1]/body[1]/input[1]"}
    observed = Observation(dom={"controls": [field]}, url="https://shop.example/p/tee")
    target = SimpleNamespace(description="'Enter up to 11 characters' text field (empty)",
                             selector="xpath=/html[1]/body[1]/input[1]")  # fmt: skip
    with pytest.raises(SelfExplainedRefusal, match="personalised"):
        refuse_personalisation("Type %first_name% into the 'Enter up to 11 characters' field", target, observed, RETAIL)
    with pytest.raises(SelfExplainedRefusal, match="personalised"):
        refuse_personalisation("Type 'Alex' into the 'Engraving text' field", None, None, RETAIL)
    refuse_personalisation("Type %first_name% into the 'First name' field", None, observed, RETAIL)
