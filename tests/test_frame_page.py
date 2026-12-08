"""A frame that held the page still holds it on its next step (13a)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.engine import cdp_guard
from checkout_navigator.engine.cdp_guard import Observation, cdp_observe
from checkout_navigator.engine.classifier import NextActionModel, _blocked_outcome, frame_page_unseen

URL = "https://shop.example/store/cart"
CHROME = [{"tag": "a", "text": f"Footer link {i}", "region": "footer", "xpath": f"/html[1]/body[1]/footer[1]/a[{i}]"}
          for i in range(1, 9)] + [{"tag": "a", "text": "Store", "region": "nav", "xpath": "/html[1]/body[1]/header[1]/a[1]"}]  # fmt: skip
# The frame's next step, still rendering: 5 of its controls, fewer than frame_holds_page needs.
RENDERING = [{"tag": "input", "type": "text", "label": f"Field {i}", "in_frame": True} for i in range(5)]


class FakePage:
    async def url(self) -> str:
        return URL

    async def evaluate(self, _script: str) -> Any:
        return None


def _observe(monkeypatch: pytest.MonkeyPatch, frame_page: bool) -> tuple[Observation, list[str]]:
    dom = {"controls": [*CHROME, *RENDERING]}

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return dom

    asked: list[str] = []

    async def observe(instruction: str, **_options: Any) -> Any:
        asked.append(instruction)
        return SimpleNamespace(data=[SimpleNamespace(selector="xpath=//iframe//input[1]", description="First name",
                                                     method="fill", arguments=[])])  # fmt: skip

    monkeypatch.setattr(cdp_guard, "scan_dom", fake_scan)
    observed = asyncio.run(cdp_observe(SimpleNamespace(observe=observe), FakePage(), from_dom=True,
                                       frame_page=frame_page))  # fmt: skip
    return observed, asked


def test_a_page_the_frame_held_before_asks_observe_again(monkeypatch: pytest.MonkeyPatch) -> None:
    observed, asked = _observe(monkeypatch, frame_page=True)
    assert asked and [a.description for a in observed.actions] == ["First name"]
    _, asked_fresh = _observe(monkeypatch, frame_page=False)
    assert not asked_fresh  # never held: the scan's list stands


def _listed_chrome() -> Observation:
    actions = [SimpleNamespace(selector=f"xpath={c['xpath']}", description=f"'{c['text']}' link", method="click")
               for c in CHROME]  # fmt: skip
    return Observation(actions=actions, dom={"controls": [*CHROME, *RENDERING]}, url=URL)


def test_a_block_seen_through_header_and_footer_links_alone_is_not_accepted() -> None:
    decision = NextActionModel(instruction=None, blocked_reason="The checkout seems stuck, possibly a verification "
                               "or technical issue", reason="nothing new occurs")  # fmt: skip
    context: dict[str, Any] = {"frame_pages": {"shop.example/store/cart"}}
    outcome = _blocked_outcome(decision, _listed_chrome(), context)
    assert outcome is not None and outcome.stuck and not outcome.blocked_reason
    assert "inside a frame" in outcome.reason


def test_without_a_frame_or_with_a_body_control_it_is() -> None:
    assert not frame_page_unseen(_listed_chrome(), {})
    body = {"tag": "button", "text": "Next", "xpath": "/html[1]/body[1]/main[1]/button[1]"}
    observed = _listed_chrome()
    observed.actions.append(SimpleNamespace(selector=f"xpath={body['xpath']}", description="'Next' button"))
    observed.dom["controls"].append(body)
    assert not frame_page_unseen(observed, {"frame_pages": {"shop.example/store/cart"}})
