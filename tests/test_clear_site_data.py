"""Fix 6: the start site's data is cleared before the first navigation; other sites and hosts are left alone."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.config import NavigatorConfig, load_config
from checkout_navigator.engine import cdp_guard, navigator
from checkout_navigator.engine.cdp_guard import clear_site_data, site_domain, site_origins
from checkout_navigator.run import parse_args


def test_site_origins() -> None:
    assert site_domain("https://www.Shop.example.com.au/deals?x=1") == "shop.example.com.au"
    assert site_origins("https://www.shop.example/deals") == ["https://www.shop.example", "https://shop.example"]
    assert site_origins("https://shop.example") == ["https://shop.example", "https://www.shop.example"]
    assert site_origins("http://127.0.0.1:8765/p") == ["http://127.0.0.1:8765"]
    assert site_origins("about:blank") == []


def test_cookies_are_cleared_for_the_domain_and_its_subdomains(monkeypatch: pytest.MonkeyPatch) -> None:
    cleared: dict[str, Any] = {}

    async def fake_origins(cdp_url: str, origins: list[str]) -> None:
        cleared.update(cdp_url=cdp_url, origins=origins)

    async def clear_cookies(*, domain: re.Pattern[str]) -> None:
        cleared["domain"] = domain

    monkeypatch.setattr(cdp_guard, "_clear_origins", fake_origins)
    browser = SimpleNamespace(cdp_url="http://127.0.0.1:9222", context=SimpleNamespace(clear_cookies=clear_cookies))
    asyncio.run(clear_site_data(SimpleNamespace(browser=browser), "https://www.shop.example/"))
    assert cleared["cdp_url"] == "http://127.0.0.1:9222"
    assert cleared["origins"] == ["https://www.shop.example", "https://shop.example"]
    pattern = cleared["domain"]
    assert all(pattern.search(d) for d in ("shop.example", ".shop.example", "checkout.shop.example"))
    assert not any(pattern.search(d) for d in ("login.microsoftonline.com", "notshop.example", "shop.example.org"))


def test_a_failure_does_not_stop_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(_cdp_url: str, _origins: list[str]) -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(cdp_guard, "_clear_origins", broken)
    browser = SimpleNamespace(cdp_url="http://127.0.0.1:9222", context=None)
    asyncio.run(clear_site_data(SimpleNamespace(browser=browser), "https://shop.example/"))


def test_on_by_default_and_off_with_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLEAR_SITE_DATA", raising=False)
    assert NavigatorConfig().context()["clear_site_data"] is True
    assert load_config().browser.clear_site_data is True
    assert load_config(clear_site_data=False).browser.clear_site_data is False
    assert parse_args(["--url", "x", "--keep-site-data"]).keep_site_data is True
    monkeypatch.setenv("CLEAR_SITE_DATA", "0")
    assert load_config().browser.clear_site_data is False


@pytest.mark.parametrize("enabled", [True, False])
def test_the_start_page_is_cleared_before_it_is_opened(enabled: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    async def fake_clear(_stagehand: Any, url: str) -> None:
        events.append(f"clear {url}")

    class Page:
        async def goto(self, url: str) -> None:
            events.append(f"goto {url}")

    monkeypatch.setattr(navigator, "clear_site_data", fake_clear)
    asyncio.run(navigator._open_start_page(None, Page(), "https://shop.example", {"clear_site_data": enabled}))
    expected = ["clear https://shop.example", "goto https://shop.example"] if enabled else ["goto https://shop.example"]
    assert events == expected
