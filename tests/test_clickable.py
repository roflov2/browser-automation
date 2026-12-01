"""Fix 1: observed elements that are covered by a popup or off-screen in a carousel are flagged, and never clicked."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import cdp_guard, navigator
from checkout_navigator.engine.archetype import EntryClassification
from checkout_navigator.engine.cdp_guard import ActOutcome, Observation, TargetNotClickable, actions_checked, cdp_act
from checkout_navigator.engine.classifier import NextAction


def action(selector: str, description: str = "element") -> Action:
    return Action(selector=selector, description=description, method="click", arguments=[])


def test_describe_flags_not_clickable_elements() -> None:
    observed = Observation(
        actions=[action("xpath=//a[1]", "Pixel Watch card"), action("xpath=//a[2]", "Computers & Tablets"),
                 action("xpath=//a[3]", "Size XL"), action("xpath=//a[4]", "Shop now")],
        unavailable={2: "sold out"},
        blocked={0: "off-screen", 1: "covered by 'JB Hi-Fi PERKS Want a $10'", 2: "off-screen"},
    )  # fmt: skip
    lines = observed.describe().splitlines()
    assert lines[0].endswith("[NOT CLICKABLE: off-screen in a carousel; do not choose]")
    assert lines[1].endswith("[NOT CLICKABLE: covered by 'JB Hi-Fi PERKS Want a $10'; do not choose]")
    assert lines[2].endswith("[UNAVAILABLE: sold out; do not choose]")  # the unavailable flag wins
    assert lines[3] == "[3] Shop now (click)"


class FakeStagehand:
    def __init__(self) -> None:
        self.acted: list[Any] = []

    async def act(self, target: Any, **_options: Any) -> Any:
        self.acted.append(target)
        return SimpleNamespace(data=SimpleNamespace(success=True, action_description="clicked"))


def _act_with(reason: str, monkeypatch: pytest.MonkeyPatch) -> FakeStagehand:
    async def checked(_page: Any, actions: list[Any], clickable_limit: int = 15) -> Any:
        return {}, ({0: reason} if reason else {})

    async def no_brake(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(cdp_guard, "actions_checked", checked)
    monkeypatch.setattr(cdp_guard, "brake_check", no_brake)

    class Page:
        async def evaluate(self, _expression: str) -> Any:
            return None

    stagehand = FakeStagehand()
    outcome = asyncio.run(
        cdp_act(stagehand, Page(), "Click 'Computers & Tablets'", action=action("xpath=//a"), settle_after=False)
    )
    assert outcome == ActOutcome(True, "clicked", "xpath=//a")
    return stagehand


def test_cdp_act_refuses_a_covered_target(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(
        TargetNotClickable,
        match=r"^the target is covered by 'JB Hi-Fi PERKS'; choose an element that is not flagged NOT CLICKABLE$",
    ):
        _act_with("covered by 'JB Hi-Fi PERKS'", monkeypatch)


def test_cdp_act_refuses_an_off_screen_target(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(TargetNotClickable, match="off-screen in a carousel; choose a visible item"):
        _act_with("off-screen", monkeypatch)


def test_cdp_act_acts_on_a_clickable_target(monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_act_with("", monkeypatch).acted) == 1


def test_cdp_act_leaves_a_hidden_target_to_stagehand(monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_act_with("hidden", monkeypatch).acted) == 1


PAGE = """<!doctype html><html><head><style>
  body { margin: 0; font: 16px sans-serif; }
  header { position: sticky; top: 0; height: 60px; background: #eee; z-index: 5; }
  .track-window { width: 600px; overflow: hidden; }
  .track { display: flex; width: 1200px; transform: translateX(0); }
  .slide { width: 200px; flex: none; }
  .card { position: relative; width: 300px; height: 80px; margin-left: 600px; }
  .card .cover-link { position: absolute; inset: 0; }
  #perks { position: fixed; left: 0; bottom: 0; width: 530px; height: 430px; background: #fde; z-index: 10; }
  #gone { visibility: hidden; }
</style></head><body>
  <header><a id="cart" href="#cart">Cart</a></header>
  <div class="track-window"><div class="track">
    <a class="slide" id="s1" href="#1">Slide 1</a><a class="slide" id="s2" href="#2">Slide 2</a>
    <a class="slide" id="s3" href="#3">Slide 3</a><a class="slide" id="s4" href="#4">Slide 4</a>
    <a class="slide" id="s5" href="#5">Slide 5</a><a class="slide" id="s6" href="#6">Slide 6</a>
  </div></div>
  <div style="height: 900px"></div>
  <a id="under" href="#computers" style="display:inline-block; margin-left: 100px">Computers &amp; Tablets</a>
  <a id="right" href="#phones" style="display:inline-block; margin-left: 500px">Mobile Phones</a>
  <div class="card"><span id="card-title">Huawei Fit 4 Watch</span><a class="cover-link" href="#huawei"></a></div>
  <button id="gone">Hidden</button>
  <div style="height: 1500px"></div>
  <div id="perks">JB Hi-Fi PERKS Want a $10 welcome coupon? <button id="join">JOIN &amp; GET MY $10</button>
    <button id="close" aria-label="Close">×</button></div>
</body></html>"""
IDS = ["s1", "s2", "s3", "s4", "s5", "s6", "under", "right", "card-title", "gone", "close", "cart"]


@needs_chrome
def test_clickability_in_a_real_page(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        actions = [action(f"xpath=//*[@id='{i}']", i) for i in IDS]
        before = await page.evaluate("[window.scrollX, window.scrollY]")
        found = await actions_checked(page, actions)
        after = await page.evaluate("[window.scrollX, window.scrollY]")
        return found, before, after

    (_, blocked, _), before, after = on_page(PAGE, tmp_path, check)
    by_id = {IDS[index]: reason for index, reason in blocked.items()}
    assert by_id == {
        "s4": "off-screen",
        "s5": "off-screen",
        "s6": "off-screen",
        "under": "covered by 'JB Hi-Fi PERKS Want a $10 welcome coupon'",
        "gone": "hidden",
    }
    assert before == after  # the check scrolls each element into view and back


def test_a_not_clickable_refusal_is_written_to_history_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    async def covered(*_args: Any, **_kwargs: Any) -> bool:
        raise TargetNotClickable("the target is covered by 'JB Hi-Fi PERKS'; close that popup first")

    monkeypatch.setattr(navigator, "do_step", covered)
    history: list[str] = []
    decision = NextAction(instruction="Click the 'Computers & Tablets' category link")
    context = NavigatorConfig().context()
    act = navigator._act(None, None, 7, decision, Observation(url="https://shop.example/"), context,
                         EntryClassification(None), history)  # fmt: skip
    assert asyncio.run(act) is None
    assert history == [
        "step 7: Click the 'Computers & Tablets' category link refused: the target is covered by 'JB Hi-Fi PERKS'; "
        "close that popup first"
    ]
