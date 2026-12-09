"""A product that is only in a picture is not a control, and a page whose named elements keep missing is left
(Phase 5 #3). With a screenshot on every step, the model named products drawn in a catalogue viewer's page image 15
times; each was refused as 'not on this page' and nothing stopped the loop."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import EntryClassification, SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.run_guard import RunGuard
from checkout_navigator.engine.vision import STEP_IMAGE_NOTE

VIEWER = "https://catalogue.example/flyer/page-3"


class ViewerPage:
    def __init__(self) -> None:
        self.backs = 0
        self.address = VIEWER

    async def go_back(self) -> None:
        self.backs += 1
        self.address = "https://shop.example/"

    async def url(self) -> str:
        return self.address


def _run(monkeypatch: pytest.MonkeyPatch, steps: int, image: bool) -> tuple[ViewerPage, list[str]]:
    async def names_a_picture(*_args: Any) -> NextAction:
        return NextAction(instruction="Click the 'Chocolate Stocking 180g' product card", missing_label="Chocolate "
                          "Stocking 180g", reason="the screenshot shows the product card")  # fmt: skip

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "determine_next_step", names_a_picture)
    monkeypatch.setattr(navigator, "snapshot", nothing)
    monkeypatch.setattr(navigator, "_arrive", nothing)
    page = ViewerPage()
    context: dict[str, Any] = {"hints": {}, "guard": RunGuard(), "step_image": b"jpeg" if image else None}
    entry = EntryClassification(archetype=SiteArchetype.CATALOG_RETAIL, reasoning="a store")
    history: list[str] = []
    viewer = Observation(dom={"controls": []}, url=VIEWER)
    for step in range(steps):
        asyncio.run(navigator._decide(None, page, step, viewer, context, entry, history))
    return page, history


def test_by_the_third_refusal_the_run_leaves_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    page, history = _run(monkeypatch, 2, image=True)
    assert page.backs == 0
    assert "only in the picture" in history[0] and "don't name it again" in history[1]
    page, history = _run(monkeypatch, 3, image=True)
    assert page.backs == 1 and "went back" in history[-1]


def test_without_a_screenshot_the_refusal_keeps_its_words(monkeypatch: pytest.MonkeyPatch) -> None:
    _, history = _run(monkeypatch, 1, image=False)
    assert history[0].endswith("'Chocolate Stocking 180g' is not on this page; choose from the observed elements")


def test_the_step_image_note_says_pictures_are_not_controls() -> None:
    assert "not controls" in STEP_IMAGE_NOTE and "site search" in STEP_IMAGE_NOTE
