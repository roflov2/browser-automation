"""A page that is a header around another site's checkout frame: observe() is asked, since the scan cannot read it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import cdp_guard
from checkout_navigator.engine.cdp_guard import cdp_observe, scan_dom

FRAMED = """<!doctype html><html><body><header><a href="/">Shop</a></header>
<iframe sandbox srcdoc="<input placeholder='First Name'>" style="width: 90vw; height: 80vh"></iframe></body></html>"""


@needs_chrome
def test_a_large_unreadable_frame_is_flagged(tmp_path: Path) -> None:
    assert on_page(FRAMED, tmp_path, scan_dom).get("opaque_frame") is True


class FakePage:
    async def url(self) -> str:
        return "https://shop.example/checkout"

    async def evaluate(self, _script: str) -> Any:
        return None


def test_observe_is_asked_when_a_frame_fills_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    dom = {"opaque_frame": True, "controls": [{"tag": "a", "text": "Shop", "xpath": "/html[1]/body[1]/a[1]"}]}

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return dom

    asked: list[str] = []

    async def observe(instruction: str, **_options: Any) -> Any:
        asked.append(instruction)
        return SimpleNamespace(data=[SimpleNamespace(selector="xpath=//iframe//input[1]", description="First Name",
                                                     method="fill", arguments=[])])  # fmt: skip

    monkeypatch.setattr(cdp_guard, "scan_dom", fake_scan)
    observed = asyncio.run(cdp_observe(SimpleNamespace(observe=observe), FakePage(), from_dom=True))
    assert asked and [a.description for a in observed.actions] == ["First Name"]
