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

    async def fake_origins(cdp_url: str, origins: list[str]) -> int:
        cleared.update(cdp_url=cdp_url, origins=origins)
        return len(origins)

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
    async def broken(_cdp_url: str, _origins: list[str]) -> int:
        raise OSError("connection refused")

    monkeypatch.setattr(cdp_guard, "_clear_origins", broken)
    browser = SimpleNamespace(cdp_url="http://127.0.0.1:9222", context=None)
    asyncio.run(clear_site_data(SimpleNamespace(browser=browser), "https://shop.example/"))


def test_a_failed_storage_clear_still_clears_cookies(monkeypatch: pytest.MonkeyPatch) -> None:
    cookies: list[re.Pattern[str]] = []

    async def broken(_cdp_url: str, _origins: list[str]) -> int:
        raise RuntimeError("no page target to clear site data from")

    async def clear_cookies(*, domain: re.Pattern[str]) -> None:
        cookies.append(domain)

    monkeypatch.setattr(cdp_guard, "_clear_origins", broken)
    browser = SimpleNamespace(cdp_url="http://127.0.0.1:9222", context=SimpleNamespace(clear_cookies=clear_cookies))
    asyncio.run(clear_site_data(SimpleNamespace(browser=browser), "https://www.shop.example/"))
    assert len(cookies) == 1 and cookies[0].search("shop.example")


class FakeCDP:
    """Answers the CDP calls _clear_in_session makes, recording each (method, params, session)."""

    def __init__(self, targets: list[dict[str, Any]], refuse: str = "") -> None:
        self.targets = targets
        self.refuse = refuse
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    async def __call__(self, method: str, params: dict[str, Any], session: str | None = None) -> dict[str, Any]:
        self.calls.append((method, params, session))
        if method == "Target.getTargets":
            return {"targetInfos": self.targets}
        if method == "Target.createTarget":
            return {"targetId": "blank-1"}
        if method == "Target.attachToTarget":
            return {"sessionId": f"session-{params['targetId']}"}
        if method == "Storage.clearDataForOrigin" and params["origin"] == self.refuse:
            raise RuntimeError(f"{params['origin']} is not a valid URL")
        return {}

    def cleared(self) -> list[tuple[str, str | None]]:
        return [(p["origin"], s) for m, p, s in self.calls if m == "Storage.clearDataForOrigin"]

    def methods(self) -> list[str]:
        return [m for m, _, _ in self.calls]


EXTENSION = "chrome-extension://abc/blank.html"
ORIGINS = ["https://www.shop.example", "https://shop.example"]


def test_stagehands_blank_extension_page_is_used() -> None:
    """The real failure: before the first navigation the only page is Stagehand's chrome-extension blank tab."""
    cdp = FakeCDP([{"type": "service_worker", "targetId": "sw", "url": "chrome-extension://abc/sw.js"},
                   {"type": "page", "targetId": "p1", "url": EXTENSION}])  # fmt: skip
    assert asyncio.run(cdp_guard._clear_in_session(cdp, ORIGINS)) == 2
    assert cdp.cleared() == [(origin, "session-p1") for origin in ORIGINS]
    assert "Target.createTarget" not in cdp.methods()


def test_a_sites_page_is_preferred_over_the_extension_page() -> None:
    cdp = FakeCDP([{"type": "page", "targetId": "p1", "url": EXTENSION},
                   {"type": "page", "targetId": "p2", "url": "https://shop.example/"}])  # fmt: skip
    asyncio.run(cdp_guard._clear_in_session(cdp, ORIGINS))
    assert {session for _, session in cdp.cleared()} == {"session-p2"}


def test_a_tab_target_alone_still_clears() -> None:
    cdp = FakeCDP([{"type": "tab", "targetId": "t1", "url": "about:blank"}])
    assert asyncio.run(cdp_guard._clear_in_session(cdp, ORIGINS)) == 2
    assert {session for _, session in cdp.cleared()} == {"session-t1"}
    assert cdp.methods()[-1] == "Target.detachFromTarget"


def test_no_target_opens_a_blank_one_and_closes_it() -> None:
    cdp = FakeCDP([{"type": "service_worker", "targetId": "sw", "url": "chrome-extension://abc/sw.js"}])
    assert asyncio.run(cdp_guard._clear_in_session(cdp, ORIGINS)) == 2
    assert cdp.methods()[:3] == ["Target.getTargets", "Target.createTarget", "Target.attachToTarget"]
    assert {session for _, session in cdp.cleared()} == {"session-blank-1"}
    assert cdp.calls[-1] == ("Target.closeTarget", {"targetId": "blank-1"}, None)


def test_one_refused_origin_does_not_stop_the_others() -> None:
    cdp = FakeCDP([{"type": "page", "targetId": "p1", "url": EXTENSION}], refuse="https://www.shop.example")
    assert asyncio.run(cdp_guard._clear_in_session(cdp, ORIGINS)) == 1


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


@pytest.mark.parametrize(
    ("controls", "expected"),
    [
        ([{"tag": "a", "text": "Cart 2", "label": ""}], (2, "Cart 2")),
        ([{"tag": "button", "text": "", "label": "My bag, 1 item"}], (1, "My bag, 1 item")),
        ([{"tag": "a", "text": "Cart", "label": "View cart"}], None),
        ([{"tag": "button", "text": "Add to cart $147", "label": ""}], None),
        ([{"tag": "span", "text": "Cart 3", "label": ""}], None),
        ([{"tag": "a", "text": "Gift cards 20% off", "label": ""}], None),
    ],
)
def test_cart_badge(controls: list[dict[str, Any]], expected: tuple[int, str] | None) -> None:
    assert navigator.cart_badge({"controls": controls}) == expected
