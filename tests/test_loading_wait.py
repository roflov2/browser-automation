"""A loading spinner is waited out, the model may wait, and a footer legal link is not a checkout step (Phase 5 #5).
A checkout's delivery options sat behind a spinner; the model said it had to wait for loading, had no way to, and
clicked 'Privacy Policy', which left the checkout; the way back reopened it at its first step."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import EntryClassification, SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal, scan_dom, wait_for_loading
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.navigator import refuse_legal_link
from checkout_navigator.engine.run_guard import RunGuard
from checkout_navigator.engine.stages import StageTracker

LATE = """<!doctype html><html><body><main><h1>Delivery preferences</h1>
<div id="options"><div class="loading-spinner" style="width:40px;height:40px;border:4px solid #ccc"></div></div>
</main><a href="/privacy">Privacy Policy &amp; Collection Statement</a>
<script>setTimeout(() => { document.getElementById('options').innerHTML =
 '<label><input type="radio" name="d"> Standard As soon as next day from $7.95</label><button>Continue</button>'; },
 3000);</script></body></html>"""


@needs_chrome
def test_the_scan_after_a_spinner_holds_the_options(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[float, list[str]]:
        waited = await wait_for_loading(page)
        dom = await scan_dom(page)
        return waited, [str(c.get("label") or c.get("text") or "") for c in dom["controls"]]

    waited, names = on_page(LATE, tmp_path, check)
    assert waited >= 2 and any("Standard As soon as next day" in n for n in names)


def test_a_model_that_says_wait_waits_instead_of_clicking(monkeypatch: pytest.MonkeyPatch) -> None:
    async def wants_to_wait(*_args: Any) -> NextAction:
        return NextAction(instruction="Click 'Privacy Policy & Collection Statement' link",
                          reason="The page is loading delivery options. The next action must wait for the page "
                          "loading to complete before proceeding.")  # fmt: skip

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "determine_next_step", wants_to_wait)
    monkeypatch.setattr(navigator, "snapshot", nothing)
    monkeypatch.setattr(navigator.asyncio, "sleep", nothing)
    context: dict[str, Any] = {"hints": {}, "guard": RunGuard()}
    entry = EntryClassification(archetype=SiteArchetype.CATALOG_RETAIL, reasoning="a store")
    history: list[str] = []
    observed = Observation(dom={"controls": []}, url="https://shop.example/app/checkout/")
    assert asyncio.run(navigator._decide(None, None, 20, observed, context, entry, history)) == (None, None)
    assert "still loading" in history[-1]
    decision, _ = asyncio.run(navigator._decide(None, None, 21, observed, context, entry, history))
    assert decision is not None  # once per page state: the same state again is acted on (and then refused)


PRIVACY = SimpleNamespace(description="'Privacy Policy & Collection Statement' link for 'Delivery preferences $0.05'",
                          selector="xpath=/html[1]/body[1]/div[9]/a[1]", method="click")  # fmt: skip
FOOTER_LINKS = {"controls": [{"tag": "a", "text": "Privacy Policy & Collection Statement", "href": "/privacy",
                              "xpath": "/html[1]/body[1]/div[9]/a[1]"}]}  # fmt: skip


def test_a_privacy_link_on_a_checkout_step_is_refused() -> None:
    context = {"stages": StageTracker(current="form")}
    observed = Observation(dom=FOOTER_LINKS, url="https://shop.example/app/checkout/")
    with pytest.raises(SelfExplainedRefusal, match="leaves the checkout"):
        refuse_legal_link("Click 'Privacy Policy & Collection Statement' link", PRIVACY, observed, context)
    refuse_legal_link("Tick the 'I agree to the Terms & Conditions' box", None, observed, context)
    browsing = {"stages": StageTracker(current="browse")}
    refuse_legal_link("Click 'Privacy Policy & Collection Statement' link", PRIVACY,
                      Observation(dom=FOOTER_LINKS, url="https://shop.example/"), browsing)  # fmt: skip
