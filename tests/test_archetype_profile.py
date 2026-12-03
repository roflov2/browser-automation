"""Step 0 binds a profile, not only text: per-stage step budgets with a fallback hint, and the funnel each archetype
expects. Plus the universal fallback for a product card whose click does not open it: its link's address."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import (
    ARCHETYPE_INSTRUCTIONS,
    ARCHETYPE_PROFILES,
    OBSERVE_PRODUCT,
    OBSERVE_RETAIL,
    EntryClassification,
    SiteArchetype,
    observe_instruction,
)
from checkout_navigator.engine.cdp_guard import OBSERVE_INSTRUCTION, Observation
from checkout_navigator.engine.classifier import NextAction, _decision_prompt
from checkout_navigator.engine.navigator import JS_LINK_HREF, link_to_open
from checkout_navigator.engine.stages import STAGES, StageTracker

RETAIL = SiteArchetype.CATALOG_RETAIL


def test_every_archetype_has_a_profile_whose_stages_are_known() -> None:
    assert set(ARCHETYPE_PROFILES) == set(SiteArchetype)
    for profile in ARCHETYPE_PROFILES.values():
        assert set(profile.stages) <= set(STAGES)
        assert set(profile.stage_budget) <= set(profile.stages)
        assert set(profile.fallbacks) <= set(profile.stage_budget)
    assert EntryClassification(RETAIL).strategy == ARCHETYPE_INSTRUCTIONS[RETAIL]
    assert EntryClassification(None).profile is None and EntryClassification(None).strategy == ""


def test_retail_browses_first_then_searches_once_its_budget_is_spent() -> None:
    profile = ARCHETYPE_PROFILES[RETAIL]
    assert "BROWSE FIRST" in profile.strategy and "only as a last resort" not in profile.strategy
    assert profile.fallback("browse", 6) == ""
    assert profile.fallback("browse", 7).startswith("Browsing has not opened a product page in 7 steps: use the site")
    assert profile.fallback("landing", 50) == ""


def test_observe_instruction_comes_from_the_profile() -> None:
    product = {"controls": [{"tag": "button", "text": "Add to bag"}], "url": "https://shop.example/p/1"}
    assert observe_instruction(RETAIL, product) == OBSERVE_PRODUCT
    assert observe_instruction(RETAIL, {"controls": []}) == OBSERVE_RETAIL
    assert observe_instruction(RETAIL, None) == OBSERVE_RETAIL
    assert observe_instruction(SiteArchetype.DATE_BOOKING, product) == OBSERVE_INSTRUCTION
    assert observe_instruction(None) == OBSERVE_INSTRUCTION


def test_the_stage_hint_reaches_the_decision_prompt_once_the_budget_is_spent(monkeypatch: Any) -> None:
    async def fake_observe(*_args: Any, **_kwargs: Any) -> Observation:
        return Observation(dom={"controls": []}, url="https://shop.example/")

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(navigator, "cdp_observe", fake_observe)
    monkeypatch.setattr(navigator, "scan_dom", fake_scan)
    context = NavigatorConfig().context()
    context["stages"] = StageTracker()
    entry = EntryClassification(RETAIL)
    for _ in range(6):
        observed = asyncio.run(navigator._observe(None, None, entry, context, 1000))
    assert context["stage_hint"] == ""
    observed = asyncio.run(navigator._observe(None, None, entry, context, 1000))
    assert "use the site search now" in context["stage_hint"]
    prompt = _decision_prompt(observed, [], context)
    assert "TAKING TOO LONG: Browsing has not opened a product page in 7 steps" in prompt


CARDS = """<!doctype html><html><body>
  <div class="tile" id="tile"><img id="img" alt="Dell 15" width="80" height="80">
    <a href="https://www.shop.example/products/dell-15" id="title">Dell 15</a><a href="https://www.shop.example/products/dell-15?ref=price">$799</a></div>
  <div class="tile"><span id="loose">Two links</span><a href="https://www.shop.example/a">A</a><a href="https://www.shop.example/b">B</a></div>
  <a href="https://www.shop.example/products/hp-14"><span id="inner">HP 14</span></a>
  <div><p>By saving you agree to our <a href="https://www.shop.example/cookie-policy">cookie policy</a></p>
    <button id="save"><span>Save</span></button></div>
</body></html>"""


@needs_chrome
def test_the_link_an_element_belongs_to(tmp_path: Path) -> None:
    async def check(page: Any) -> list[str]:
        out = []
        for element in ("img", "inner", "title", "loose", "save"):
            href = await page.evaluate(f"{JS_LINK_HREF}({json.dumps(f'//*[@id={element!r}]')})")
            out.append(str(href).rsplit("/", 2)[-1] if href else "")
        return out

    # The tile's two links go to one page ('?ref=price' aside); the other tile's go to two, so none is chosen.
    # A button never borrows a neighbour's link (IKEA's postcode 'Save' beside its cookie policy).
    assert on_page(CARDS, tmp_path, check) == ["dell-15", "hp-14", "dell-15", "", ""]


def test_which_links_are_opened_directly() -> None:
    here = "https://www.shop.example/c/laptops"
    assert (
        link_to_open("https://www.shop.example/products/dell-15", here) == "https://www.shop.example/products/dell-15"
    )
    assert link_to_open("https://shop.example/products/dell-15", here) is not None  # www or not
    assert link_to_open("https://other.example/products/dell-15", here) is None
    assert link_to_open("https://www.shop.example/c/laptops#reviews", here) is None
    assert link_to_open("javascript:void(0)", here) is None
    assert link_to_open("https://www.shop.example/checkout/place-order", here) is None
    assert link_to_open("https://www.shop.example/store/Checkout-Login?flyout=true", here) is None  # a panel
    assert link_to_open("https://www.shop.example/cart?format=ajax", here) is None


class Page:
    def __init__(self) -> None:
        self.current = "https://www.shop.example/c/laptops"

    async def url(self) -> str:
        return self.current

    async def goto(self, url: str) -> None:
        self.current = url


def test_a_card_that_did_not_open_is_opened_by_its_address(monkeypatch: Any) -> None:
    async def fake_scan(_page: Any) -> dict[str, Any]:
        return {"controls": [{"tag": "div", "text": "Dell 15"}]}

    async def fake_evaluate(_page: Any, script: str, default: Any = None) -> Any:
        assert script.startswith(JS_LINK_HREF)
        return "https://www.shop.example/products/dell-15"

    async def arrived(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", fake_scan)
    monkeypatch.setattr(navigator, "safe_evaluate", fake_evaluate)
    monkeypatch.setattr(navigator, "_arrive", arrived)
    page = Page()
    before = Observation(dom={"controls": [{"tag": "div", "text": "Dell 15"}]}, url=page.current)
    decision = NextAction(instruction="Click the 'Dell 15' product card")
    context = {"acted_selector": "xpath=/html/body/div[1]"}
    note = asyncio.run(navigator._step_note(page, True, before, decision, context))
    assert note == navigator.OPENED_DIRECTLY
    assert page.current == "https://www.shop.example/products/dell-15"
