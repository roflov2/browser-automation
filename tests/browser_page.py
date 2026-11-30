"""A real Chrome page for the in-page checks (JS_SCAN, JS_CLICKABLE), driven the way the navigator drives one.

Tests that use it are skipped when no Chrome or Chromium binary is found (set CHROME_PATH to point at one).
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

import pytest

T = TypeVar("T")
CANDIDATES = ("/opt/pw-browsers/chromium", "google-chrome", "chromium", "chromium-browser")


def chrome_path() -> str | None:
    for candidate in filter(None, (os.environ.get("CHROME_PATH"), *CANDIDATES)):
        found = candidate if Path(candidate).is_file() else shutil.which(candidate)
        if found:
            return found
    return None


needs_chrome = pytest.mark.skipif(chrome_path() is None, reason="no Chrome or Chromium binary (set CHROME_PATH)")


def on_page(html: str, tmp: Path, check: Callable[[Any], Awaitable[T]], viewport: tuple[int, int] = (1000, 700)) -> T:
    """Open `html` in a headless Chrome with a Stagehand client (whose model must never be called) and run `check`
    on the page."""
    from stagehand import Stagehand, local_browser  # noqa: PLC0415 - only for the browser tests

    from checkout_navigator.engine.cdp_guard import keep_loopback_off_proxy  # noqa: PLC0415

    async def run() -> T:
        keep_loopback_off_proxy()
        page_file = tmp / "page.html"
        page_file.write_text(html, encoding="utf-8")
        browser = await local_browser.launch(
            headless=True, executable_path=chrome_path(), chromium_sandbox=False, user_data_dir=str(tmp / "profile"),
            viewport_width=viewport[0], viewport_height=viewport[1],
        )  # fmt: skip

        async def no_model(_params: Any) -> Any:
            raise AssertionError("no model call is expected in a browser test")

        try:
            await Stagehand.create(browser=browser, model=no_model)
            page = await browser.context.new_page()
            await browser.context.set_active_page(page)
            await page.goto(page_file.as_uri())
            return await check(page)
        finally:
            await browser.close()

    return asyncio.run(run())
