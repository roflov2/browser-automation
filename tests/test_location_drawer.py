"""A product page that needs a location first: the drawer's icon-only search button is listed with a usable name, and
a login BLOCKED cited from a promo tooltip is refused once while the page still offers its availability check
(Phase 5 #18). The magnifier beside 'Search postcode or suburb' was never listed, the model pressed 'View all stores'
and wandered, then ended the run on 'Login or Join Rewards to get the Multi-buy deal!' as a login wall."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import NextActionModel, _blocked_outcome
from checkout_navigator.engine.dom_elements import dom_actions

DRAWER = """<!doctype html><html><body><main><h1>Wiper blade 22in</h1><p>$24.99</p>
<button>CHECK AVAILABILITY</button></main>
<aside role="dialog" aria-label="Store Locator" style="position:fixed;right:0;top:0;width:360px;background:#fff">
  <p>Set your location to see pricing, stock availability and delivery options</p>
  <div style="display:flex"><input type="text" placeholder="Search postcode or suburb">
    <button type="button" class="btn btn--green"><svg width="20" height="20"><circle cx="9" cy="9" r="7"/></svg></button>
  </div>
  <button type="button">Use current location</button><button type="button">View all stores</button>
</aside></body></html>"""


@needs_chrome
def test_the_icon_only_search_button_is_listed_with_a_name(tmp_path: Path) -> None:
    async def check(page: Any) -> list[str]:
        return [str(a.description) for a in dom_actions(await scan_dom(page))]

    listed = on_page(DRAWER, tmp_path, check)
    assert any(d.startswith("'Search icon next to Search postcode or suburb' button") for d in listed), listed


PRODUCT = {"controls": [
    {"tag": "button", "text": "CHECK AVAILABILITY", "xpath": "/b"},
    {"tag": "a", "text": "Login", "href": "/login", "xpath": "/l"},
    {"tag": "a", "text": "Join Rewards", "href": "/join", "xpath": "/j"},
]}  # fmt: skip
REASON = "Access to checkout is blocked in favor of requiring user login or account creation."


def test_a_login_block_with_no_wall_is_refused_once() -> None:
    observed = Observation(dom=PRODUCT, url="https://shop.example/p/wiper-blade-12345")
    context: dict[str, Any] = {}
    first = _blocked_outcome(NextActionModel(instruction="", blocked_reason=REASON, reason="login"), observed, context)
    assert first is not None and first.stuck and "'CHECK AVAILABILITY'" in first.reason and "promotion" in first.reason
    second = _blocked_outcome(NextActionModel(instruction="", blocked_reason=REASON, reason="login"), observed, context)
    assert second is not None and second.blocked_reason == REASON


def test_a_real_sign_in_form_is_still_a_wall() -> None:
    wall = {"controls": [*PRODUCT["controls"], {"tag": "input", "type": "password", "label": "Password", "xpath": "/p"}]}
    outcome = _blocked_outcome(NextActionModel(instruction="", blocked_reason=REASON, reason="login"),
                               Observation(dom=wall, url="https://shop.example/login"), {})  # fmt: skip
    assert outcome is not None and outcome.blocked_reason == REASON
