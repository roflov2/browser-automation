"""Step 0 trusts the DOM scan about overlays and stores, and classifies from the screenshot and the scan's counts."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.engine import archetype
from checkout_navigator.engine.archetype import LandingPageClassification, SiteArchetype, classify_landing
from checkout_navigator.engine.cdp_guard import ActOutcome

SHOP_NOW = {"tag": "a", "text": "Shop now"}
PLAIN: dict[str, Any] = {"controls": [SHOP_NOW], "dialogs": 0, "overlay": False, "headings": ["Deals"]}
COOKIE: dict[str, Any] = {
    **PLAIN,
    "dialogs": 1,
    "overlay": True,
    "controls": [SHOP_NOW, {"tag": "button", "text": "OK"}],
}


class FakePage:
    """Answers scan_dom with the scans in turn (the last one repeats) and settle's waits at once."""

    def __init__(self, *scans: dict[str, Any]) -> None:
        self.scans = list(scans)
        self.shots = 0

    async def evaluate(self, expression: str) -> Any:
        if "out.controls" in expression:  # JS_SCAN
            return self.scans.pop(0) if len(self.scans) > 1 else self.scans[0]
        return None

    async def screenshot(self, **_options: Any) -> bytes:
        self.shots += 1
        return b"\xff\xd8 jpeg bytes"

    async def wait_for_load_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def wait_for_function(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class FakeLLM:
    def __init__(self, *answers: LandingPageClassification) -> None:
        self.answers = list(answers)
        self.requests: list[Any] = []

    async def structured(self, system: str, user: Any, model: type[Any], name: str) -> Any:
        self.requests.append((system, user, model, name))
        return self.answers.pop(0)


class NoStagehand:
    async def extract(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("extract must not run when an AzureLLM is available")


def answer(
    overlay: bool, kind: SiteArchetype = SiteArchetype.CATALOG_RETAIL, reasoning: str = "a product grid with prices"
) -> LandingPageClassification:
    return LandingPageClassification(archetype=kind, has_blocking_overlay=overlay, reasoning=reasoning)


@pytest.fixture
def dismissals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def fake_act(_stagehand: Any, page: FakePage, instruction: str, **_kwargs: Any) -> ActOutcome:
        calls.append(instruction)
        return ActOutcome(success=True, description="clicked")

    monkeypatch.setattr(archetype, "cdp_act", fake_act)
    return calls


def test_classifies_from_the_screenshot_alone(dismissals: list[str]) -> None:
    page, llm = FakePage(PLAIN), FakeLLM(answer(False))
    entry = asyncio.run(classify_landing(NoStagehand(), page, "https://shop.example", llm=llm))
    assert entry.archetype == SiteArchetype.CATALOG_RETAIL
    [(system, user, model, name)] = llm.requests
    assert (system, model, name) == (archetype.CLASSIFY_SYSTEM, LandingPageClassification, "landing_page")
    assert "URL: https://shop.example" in user[0]["text"]
    assert "headings: Deals" in user[0]["text"]  # the scan's counts go with the screenshot
    assert user[1]["image_url"]["detail"] == "low"
    assert user[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert page.shots == 1 and dismissals == []


def test_an_overlay_the_dom_scan_does_not_see_is_not_dismissed(dismissals: list[str]) -> None:
    llm = FakeLLM(answer(True))
    entry = asyncio.run(classify_landing(NoStagehand(), FakePage(PLAIN), "https://shop.example", llm=llm))
    assert entry.archetype == SiteArchetype.CATALOG_RETAIL
    assert dismissals == []
    assert len(llm.requests) == 1  # no second classification


def test_a_seen_overlay_is_dismissed_and_the_page_classified_again(dismissals: list[str]) -> None:
    llm = FakeLLM(answer(True, SiteArchetype.SUBSCRIPTION_OR_GATED), answer(False))
    entry = asyncio.run(classify_landing(NoStagehand(), FakePage(COOKIE, PLAIN), "https://shop.example", llm=llm))
    assert len(dismissals) == 1
    assert len(llm.requests) == 2
    assert entry.archetype == SiteArchetype.CATALOG_RETAIL


def test_a_dismiss_that_changes_nothing_keeps_the_first_classification(dismissals: list[str]) -> None:
    llm = FakeLLM(answer(True))
    entry = asyncio.run(classify_landing(NoStagehand(), FakePage(COOKIE, COOKIE), "https://shop.example", llm=llm))
    assert len(dismissals) == 1
    assert len(llm.requests) == 1
    assert entry.archetype == SiteArchetype.CATALOG_RETAIL


def test_without_an_llm_stagehand_extract_is_used(dismissals: list[str]) -> None:
    seen: list[Any] = []

    class Stagehand:
        async def extract(self, prompt: str, schema: Any, **options: Any) -> Any:
            seen.append(options)

            class Result:
                data = answer(False)

            return Result()

    entry = asyncio.run(classify_landing(Stagehand(), FakePage(PLAIN), "https://shop.example"))
    assert entry.archetype == SiteArchetype.CATALOG_RETAIL
    assert seen[0]["screenshot"] is True


PRODUCT = {"tag": "a", "text": "Cotton socks 3 pack $12", "card": "Cotton socks 3 pack $12"}
STORE: dict[str, Any] = {
    **PLAIN,
    "controls": [*({**PRODUCT, "xpath": f"/a[{i}]"} for i in range(8)), {"tag": "a", "text": "Cart (0)"}],
}


def test_a_page_that_shows_a_store_overrides_another_archetype(dismissals: list[str]) -> None:
    llm = FakeLLM(answer(False, SiteArchetype.DATE_BOOKING, "a calendar for booking dates"))
    entry = asyncio.run(classify_landing(NoStagehand(), FakePage(STORE), "https://shop.example", llm=llm))
    assert entry.archetype == SiteArchetype.CATALOG_RETAIL and entry.source == "page_check"


def test_without_store_evidence_the_model_decides(dismissals: list[str]) -> None:
    llm = FakeLLM(answer(False, SiteArchetype.DATE_BOOKING, "a flight search with travel dates"))
    entry = asyncio.run(classify_landing(NoStagehand(), FakePage(PLAIN), "https://fly.example", llm=llm))
    assert entry.archetype == SiteArchetype.DATE_BOOKING and entry.source == "model"


@pytest.mark.parametrize("reasoning", ["...", "Я не могу классифицировать эту страницу", ""])
def test_an_unusable_answer_is_a_failed_call(dismissals: list[str], reasoning: str) -> None:
    llm = FakeLLM(answer(False, SiteArchetype.SUBSCRIPTION_OR_GATED, reasoning))
    entry = asyncio.run(classify_landing(NoStagehand(), FakePage(PLAIN), "https://shop.example", llm=llm))
    assert entry.archetype is None and entry.source == "failed"


def test_a_failed_call_on_a_store_page_is_catalog_retail(dismissals: list[str]) -> None:
    llm = FakeLLM()  # no answer: the call raises
    entry = asyncio.run(classify_landing(NoStagehand(), FakePage(STORE), "https://shop.example", llm=llm))
    assert entry.archetype == SiteArchetype.CATALOG_RETAIL and entry.source == "page_check"
