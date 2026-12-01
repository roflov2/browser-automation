"""Run measurement: the funnel stage a page is at, the stage a failed run reached, the code version, and who closed
the browser."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from checkout_navigator.engine import cdp_guard
from checkout_navigator.engine.navigator import save_final_html
from checkout_navigator.engine.stages import StageTracker, page_stage
from checkout_navigator.run_log import code_version


def field(label: str, **extra: Any) -> dict[str, Any]:
    return {"tag": "input", "type": "text", "label": label, "value": "", **extra}


def button(text: str, **extra: Any) -> dict[str, Any]:
    return {"tag": "button", "text": text, "label": "", **extra}


def test_page_stages() -> None:
    assert page_stage({"controls": [button("Shop now")]}, "https://shop.example/") == "browse"
    assert page_stage({"controls": [button("Add to bag")]}, "https://shop.example/p/towel") == "product"
    assert page_stage({"controls": [button("Checkout")]}, "https://shop.example/cart") == "cart"
    contact = [field("Email"), field("First name"), field("Last name")]
    assert page_stage({"controls": contact}, "https://shop.example/checkout") == "form"
    lookup = field("Address finder | Start typing your address", lookup=True)
    assert page_stage({"controls": [*contact, lookup]}, "https://shop.example/checkout") == "address"


def test_a_newsletter_box_is_not_a_checkout_form() -> None:
    controls = [field("Email address"), field("Search products"), field("Subscribe to our newsletter")]
    assert page_stage({"controls": controls}, "https://shop.example/") == "browse"


def test_the_tracker_keeps_the_furthest_stage_and_counts_steps_in_the_current_one() -> None:
    tracker = StageTracker()
    for stage, url in [("browse", "/"), ("browse", "/c"), ("product", "/p/1"), ("cart", "/cart"), ("browse", "/")]:
        tracker.see(stage, url)
    assert tracker.furthest == "cart"
    assert (tracker.current, tracker.steps_in_current) == ("browse", 1)
    assert tracker.product_url == "/p/1"
    assert tracker.seen["browse"] == 3


def test_failure_stage() -> None:
    tracker = StageTracker()
    tracker.see("address")
    assert tracker.failure_stage({"status": "DONE"}) is None
    assert tracker.failure_stage({"status": "MAX_STEPS_EXCEEDED"}) == "address"
    assert tracker.failure_stage({"status": "ERROR", "reason": "browser closed"}) == "infra"
    blocked = {"status": "BLOCKED", "reason": "the Microsoft (Azure) sign-in was not completed in time"}
    assert tracker.failure_stage(blocked) == "infra"
    assert tracker.failure_stage({"status": "BLOCKED", "reason": "CAPTCHA on the page"}) == "address"


def test_code_version_names_a_commit() -> None:
    assert re.fullmatch(r"[0-9a-f]{4,40}(?:-dirty)?|unknown", code_version())


def test_close_cause_without_a_browser_endpoint_is_unknown() -> None:
    assert asyncio.run(cdp_guard.browser_close_cause(SimpleNamespace())) == "unknown"


def test_close_cause_when_the_browser_does_not_answer() -> None:
    stagehand = SimpleNamespace(browser=SimpleNamespace(cdp_url="http://127.0.0.1:9"))
    assert asyncio.run(cdp_guard.browser_close_cause(stagehand)) == "browser process gone"


def test_close_cause_tells_a_closed_tab_from_a_dropped_connection(monkeypatch: Any) -> None:
    stagehand = SimpleNamespace(browser=SimpleNamespace(cdp_url="ws://127.0.0.1:9222/devtools/browser/x"))
    monkeypatch.setattr(cdp_guard, "_page_targets", lambda _url: [])
    assert asyncio.run(cdp_guard.browser_close_cause(stagehand)) == "tab closed"
    monkeypatch.setattr(cdp_guard, "_page_targets", lambda _url: [{"type": "page", "url": "https://shop.example/"}])
    assert asyncio.run(cdp_guard.browser_close_cause(stagehand)) == "connection dropped"


class HtmlPage:
    def __init__(self, html: Any = None, error: Exception | None = None) -> None:
        self.html, self.error = html, error

    async def evaluate(self, _expression: str) -> Any:
        if self.error is not None:
            raise self.error
        return self.html


def test_final_html_is_saved_beside_the_screenshots(tmp_path: Path) -> None:
    asyncio.run(save_final_html(HtmlPage("<html><body>stuck</body></html>"), {"screenshot_dir": tmp_path}))
    assert (tmp_path / "final.html").read_text(encoding="utf-8") == "<html><body>stuck</body></html>"


def test_final_html_skips_a_closed_browser(tmp_path: Path) -> None:
    asyncio.run(save_final_html(HtmlPage(error=RuntimeError("RPC client is closed")), {"screenshot_dir": tmp_path}))
    assert not (tmp_path / "final.html").exists()
