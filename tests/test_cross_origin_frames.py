"""A cross-origin frame's card form is read over CDP in the frame's own process and counts as the payment wall (13c)."""

from __future__ import annotations

import asyncio
import functools
import http.server
import threading
from pathlib import Path
from typing import Any

from browser_page import chrome_path, needs_chrome

from checkout_navigator.engine.cdp_guard import (
    Observation,
    _frame_fields_in_session,
    cross_origin_frame_fields,
    keep_loopback_off_proxy,
    scan_dom,
)
from checkout_navigator.engine.classifier import checkout_signals, is_at_checkout, reads_cross_origin_frames

CARD_FORM = """<!doctype html><html><body><h2>Payment</h2><label>Card number<input autocomplete="cc-number"></label>
<input placeholder="MM / YY" name="expiry"><input aria-label="Security code" name="cvc"></body></html>"""
HIDDEN_PAGE = """<!doctype html><html><body><h1>Checkout</h1><p>Contact details</p>
<iframe src="{inner}" style="width:700px;height:400px;border:0;{hide}"></iframe></body></html>"""


def _serve(directory: Path, host: str) -> tuple[http.server.ThreadingHTTPServer, int]:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))

    class Quiet(handler.func):  # type: ignore[name-defined,misc]
        def log_message(self, *_args: Any) -> None:
            return None

    server = http.server.ThreadingHTTPServer((host, 0), functools.partial(Quiet, directory=str(directory)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def _run(tmp_path: Path, hide: str) -> tuple[list[str], bool, bool]:
    from stagehand import Stagehand, local_browser  # noqa: PLC0415 - only for the browser tests

    (tmp_path / "pay").mkdir()
    (tmp_path / "pay" / "card.html").write_text(CARD_FORM, encoding="utf-8")
    inner_server, inner_port = _serve(tmp_path / "pay", "127.0.0.1")
    (tmp_path / "shop").mkdir()
    page_html = HIDDEN_PAGE.format(inner=f"http://localhost:{inner_port}/card.html", hide=hide)
    (tmp_path / "shop" / "checkout.html").write_text(page_html, encoding="utf-8")
    outer_server, outer_port = _serve(tmp_path / "shop", "127.0.0.1")

    async def run() -> tuple[list[str], bool, bool]:
        keep_loopback_off_proxy()
        browser = await local_browser.launch(headless=True, executable_path=chrome_path(), chromium_sandbox=False,
                                             user_data_dir=str(tmp_path / "profile"))  # fmt: skip

        async def no_model(_params: Any) -> Any:
            raise AssertionError("no model call is expected in a browser test")

        try:
            stagehand = await Stagehand.create(browser=browser, model=no_model)
            page = await browser.context.new_page()
            await browser.context.set_active_page(page)
            url = f"http://127.0.0.1:{outer_port}/checkout.html"
            await page.goto(url)
            await asyncio.sleep(1.0)
            observed = Observation(dom=await scan_dom(page), url=url)
            shown = [str(f.get("src")) for f in observed.dom.get("iframes") or [] if f.get("visible")]
            fields = await cross_origin_frame_fields(stagehand, url, shown)
            return fields, reads_cross_origin_frames(observed), await is_at_checkout(page, observed, stagehand)
        finally:
            await browser.close()

    try:
        return asyncio.run(run())
    finally:
        inner_server.shutdown()
        outer_server.shutdown()


@needs_chrome
def test_a_cross_origin_card_form_is_the_payment_wall(tmp_path: Path) -> None:
    fields, probed, at_checkout = _run(tmp_path, hide="")
    assert len(fields) == 1 and "Card number" in fields[0] and "MM / YY" in fields[0], fields
    assert probed and at_checkout


@needs_chrome
def test_a_hidden_cross_origin_frame_is_not(tmp_path: Path) -> None:
    fields, _, at_checkout = _run(tmp_path, hide="visibility:hidden")
    assert fields == [] and not at_checkout


def test_only_the_pages_own_frames_are_read() -> None:
    targets = [
        {"targetId": "P", "type": "page", "url": "https://shop.example/checkout"},
        {"targetId": "Q", "type": "page", "url": "https://other.example/"},
        {"targetId": "F1", "type": "iframe", "parentId": "P", "url": "https://pay.example/form"},
        {"targetId": "F2", "type": "iframe", "parentId": "F1", "url": "https://cards.example/number"},
        {"targetId": "F3", "type": "iframe", "parentId": "Q", "url": "https://ads.example/"},
    ]
    attached: list[str] = []

    async def call(method: str, params: dict[str, Any], session: str | None = None) -> dict[str, Any]:
        if method == "Target.getTargets":
            return {"targetInfos": targets}
        if method == "Target.attachToTarget":
            attached.append(params["targetId"])
            return {"sessionId": f"s-{params['targetId']}"}
        if method == "Runtime.evaluate":
            return {"result": {"value": {"url": session, "fields": ["Card number"]}}}
        return {}

    found = asyncio.run(_frame_fields_in_session(call, "https://shop.example/checkout"))
    assert attached == ["F1", "F2"] and len(found) == 2
    attached.clear()
    asyncio.run(_frame_fields_in_session(call, "https://shop.example/checkout", shown=["https://elsewhere.example/"]))
    assert attached == []  # the page's frame is not among the shown ones, nor is the one inside it


def test_card_fields_from_a_frame_string_are_signals() -> None:
    frames = ["https://pay.example/form | Card number cc-number | MM / YY expiry | Security code cvc"]
    assert checkout_signals(frames, Observation()).at_checkout
