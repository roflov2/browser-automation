"""A hidden copy of a button (a cart's mobile-only 'Checkout') is not flagged hidden when one visible twin exists:
the click goes to the twin."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import ActOutcome, Observation, actions_checked
from checkout_navigator.engine.classifier import NextAction

PAGE = """<!doctype html><html><head><style>body {{ margin: 0; font: 16px sans-serif; }}</style></head><body>
  <h1>My Cart</h1>
  <div class="summary"><p>Subtotal $95</p><button id="desktop">Checkout</button></div>
  <div class="sticky-mobile" style="display: none"><button id="mobile">Checkout</button></div>
  {extra}
  <button id="gone" style="display: none">Apply promo</button>
</body></html>"""


def action(element_id: str) -> Action:
    return Action(selector=f"xpath=//*[@id='{element_id}']", description=element_id, method="click", arguments=[])


def check_ids(extra: str, ids: list[str], tmp: Path) -> Any:
    async def check(page: Any) -> Any:
        _, blocked, twins = await actions_checked(page, [action(i) for i in ids])
        resolved = {
            i: await page.evaluate(
                f"document.evaluate({x!r}, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue.id"
            )
            for i, x in twins.items()
        }
        return blocked, twins, resolved

    return on_page(PAGE.format(extra=extra), tmp, check)


@needs_chrome
def test_a_hidden_copy_points_at_its_visible_twin(tmp_path: Path) -> None:
    blocked, twins, resolved = check_ids("", ["mobile", "desktop", "gone"], tmp_path)
    assert blocked == {2: "hidden"}  # 'Apply promo' has no twin
    assert list(twins) == [0] and resolved == {0: "desktop"}


@needs_chrome
def test_several_visible_twins_leave_it_hidden(tmp_path: Path) -> None:
    blocked, twins, _ = check_ids('<button id="other">Checkout</button>', ["mobile"], tmp_path)
    assert blocked == {0: "hidden"} and twins == {}


@needs_chrome
def test_a_covered_twin_does_not_count(tmp_path: Path) -> None:
    cover = '<div style="position: fixed; inset: 0; background: #fff">Sign up for news</div>'
    blocked, twins, _ = check_ids(cover, ["mobile"], tmp_path)
    assert blocked == {0: "hidden"} and twins == {}


def test_the_click_is_redirected_to_the_twin(monkeypatch: pytest.MonkeyPatch) -> None:
    acted: list[Any] = []

    async def fake_act(_stagehand: Any, _page: Any, _instruction: str, **kwargs: Any) -> ActOutcome:
        acted.append(kwargs["action"])
        return ActOutcome(True, "clicked")

    monkeypatch.setattr(navigator, "cdp_act", fake_act)
    hidden = Action(selector="xpath=/html/body/div[2]/button", description="Checkout button to proceed with checkout.",
                    method="click", arguments=[])  # fmt: skip
    observed = Observation(actions=[hidden], twins={0: "/html[1]/body[1]/div[1]/button[1]"})
    decision = NextAction(instruction="Click the 'Checkout' button", target=hidden)
    assert asyncio.run(navigator.do_step(None, None, decision, NavigatorConfig().context(), observed))
    assert acted[0].selector == "xpath=/html[1]/body[1]/div[1]/button[1]"
    assert acted[0].description == hidden.description and acted[0].method == "click"
    # Without a twin the action is left as it is.
    asyncio.run(navigator.do_step(None, None, decision, NavigatorConfig().context(), Observation(actions=[hidden])))
    assert acted[1] is hidden


def test_a_twin_is_not_flagged_in_the_list() -> None:
    hidden = Action(selector="xpath=//b", description="Checkout button", method="click", arguments=[])
    observed = Observation(actions=[hidden], twins={0: "/html[1]/body[1]/button[1]"})
    assert observed.describe() == "[0] Checkout button (click)"
