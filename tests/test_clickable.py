"""Fix 1: observed elements that are covered by a popup or off-screen (a closed panel, or a carousel slide) are
flagged, and never clicked. Only a slide of an on-screen carousel is called 'off-screen in a carousel'."""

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
from checkout_navigator.engine.cdp_guard import (
    ActOutcome,
    Observation,
    TargetNotClickable,
    actions_checked,
    cdp_act,
    is_off_screen,
    not_clickable_hint,
)
from checkout_navigator.engine.classifier import NextAction


def action(selector: str, description: str = "element") -> Action:
    return Action(selector=selector, description=description, method="click", arguments=[])


def test_describe_flags_not_clickable_elements() -> None:
    observed = Observation(
        actions=[action("xpath=//a[1]", "Pixel Watch card"), action("xpath=//a[2]", "Computers & Tablets"),
                 action("xpath=//a[3]", "Size XL"), action("xpath=//a[4]", "Shop now"),
                 action("xpath=//button[1]", "Close Similar products")],
        unavailable={2: "sold out"},
        blocked={0: "off-screen in a carousel", 1: "covered by 'JB Hi-Fi PERKS Want a $10'", 2: "off-screen",
                 4: "off-screen"},
    )  # fmt: skip
    lines = observed.describe().splitlines()
    assert lines[0].endswith("[NOT CLICKABLE: off-screen in a carousel; do not choose]")
    assert lines[1].endswith("[NOT CLICKABLE: covered by 'JB Hi-Fi PERKS Want a $10'; do not choose]")
    assert lines[2].endswith("[UNAVAILABLE: sold out; do not choose]")  # the unavailable flag wins
    assert lines[3] == "[3] Shop now (click)"
    assert lines[4].endswith("[NOT CLICKABLE: off-screen (a closed panel or hidden section); do not choose]")


def test_only_a_carousel_slide_is_called_a_carousel() -> None:
    assert is_off_screen("off-screen") and is_off_screen("off-screen in a carousel")
    assert not is_off_screen("hidden") and not is_off_screen("covered by 'x'")
    assert not_clickable_hint("off-screen in a carousel") == "off-screen in a carousel; do not choose"
    plain = not_clickable_hint("off-screen")
    assert "carousel" not in plain and "arrow" not in plain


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


def test_cdp_act_refuses_a_target_off_screen_in_a_carousel(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(
        TargetNotClickable,
        match=r"^the target is off-screen in a carousel; choose a visible item or use the carousel's arrows$",
    ):
        _act_with("off-screen in a carousel", monkeypatch)


def test_cdp_act_refuses_an_off_screen_target_without_mentioning_a_carousel(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(TargetNotClickable) as refused:
        _act_with("off-screen", monkeypatch)
    assert str(refused.value) == "the target is off-screen (likely a closed panel); choose a visible element"
    assert "carousel" not in str(refused.value) and "arrow" not in str(refused.value)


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
        "s4": "off-screen in a carousel",  # a narrow, overflowing track of slides
        "s5": "off-screen in a carousel",
        "s6": "off-screen in a carousel",
        "under": "covered by 'JB Hi-Fi PERKS Want a $10 welcome coupon' (its close: 'Close')",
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


def blocked_reasons(html: str, ids: list[str], tmp: Path) -> dict[str, str]:
    async def check(page: Any) -> Any:
        return await actions_checked(page, [action(f"xpath=//*[@id='{i}']", i) for i in ids])

    _, blocked, _ = on_page(html, tmp, check)
    return {ids[index]: reason for index, reason in blocked.items()}


SLIDES = "".join(f'<a class="slide" id="slide{i}" href="#{i}">Product {i}</a>' for i in range(1, 7))
CAROUSEL_PAGE = """<!doctype html><html><head><style>
  body {{ margin: 0; font: 16px sans-serif; }}
  .window {{ width: 900px; overflow: hidden; }}
  .track {{ display: flex; transform: translateX(0); }}
  .slide {{ width: 300px; flex: none; }}
</style></head><body><div {attrs}><div class="track">{slides}</div></div></body></html>"""


@needs_chrome
@pytest.mark.parametrize("attrs", ['class="window swiper"', 'class="window" aria-roledescription="carousel"'])
def test_a_slide_translated_off_a_carousel_is_off_screen_in_a_carousel(attrs: str, tmp_path: Path) -> None:
    # A wide window (900 of 1000px), so only the carousel's own markup makes it one.
    html = CAROUSEL_PAGE.format(attrs=attrs, slides=SLIDES)
    by_id = blocked_reasons(html, ["slide1", "slide3", "slide4", "slide6"], tmp_path)
    assert by_id == {"slide4": "off-screen in a carousel", "slide6": "off-screen in a carousel"}


SIDE_PANEL = """<!doctype html><html><head><style>
  body {{ margin: 0; font: 16px sans-serif; }}
  #page {{ overflow-x: hidden; }}
  #panel {{ position: fixed; top: 0; right: 0; width: 500px; height: 100vh; background: #fff;
            transform: translateX(100%); }}
</style></head><body><div id="page"><a id="home" href="#">Home</a>
  <aside id="panel"><h2>Similar products</h2><button id="close" class="slide-panel-close-button">x</button>
    {inner}</aside></div></body></html>"""


@needs_chrome
def test_a_closed_side_panel_is_off_screen_not_a_carousel(tmp_path: Path) -> None:
    by_id = blocked_reasons(SIDE_PANEL.format(inner=""), ["home", "close"], tmp_path)
    assert by_id == {"close": "off-screen"}
    assert "carousel" not in not_clickable_hint(by_id["close"])


@needs_chrome
def test_a_carousel_inside_a_closed_panel_is_plain_off_screen(tmp_path: Path) -> None:
    """The Myer 'Similar products' slide-out holds a product carousel: its slides cannot be scrolled in by arrows."""
    inner = f'<div class="swiper" style="overflow: hidden"><div style="display: flex">{SLIDES}</div></div>'
    by_id = blocked_reasons(SIDE_PANEL.format(inner=inner), ["close", "slide1"], tmp_path)
    assert by_id == {"close": "off-screen", "slide1": "off-screen"}


@needs_chrome
def test_a_drawer_parked_in_a_page_wide_clipping_wrapper_is_not_a_carousel(tmp_path: Path) -> None:
    """An overflow-x: hidden page wrapper overflows because of the drawer parked past its edge; it is no track."""
    html = """<!doctype html><html><head><style>body { margin: 0; }
      #wrap { overflow-x: hidden; position: relative; } #drawer { position: absolute; top: 0; left: 100%; width: 400px; }
      </style></head><body><div id="wrap"><p>One</p><p>Two</p><p>Three</p>
      <nav id="drawer"><a id="menu-link" href="#">Women</a><a href="#">Men</a><a href="#">Kids</a></nav></div></body></html>"""
    assert blocked_reasons(html, ["menu-link"], tmp_path) == {"menu-link": "off-screen"}
