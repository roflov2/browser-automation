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
    def __init__(self) -> None:
        self.keys: list[str] = []

    async def url(self) -> str:
        return "https://shop.example/checkout"

    async def evaluate(self, _script: str) -> Any:
        return None

    async def key_press(self, key: str) -> None:
        self.keys.append(key)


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


FRAME_POPUP = """<!doctype html><html><body><main><h1>1 items added to your basket</h1>
<button>Continue Shopping</button><button>Go to cart</button></main>
<div style="position: fixed; inset: 0; z-index: 10000; background: rgba(0,0,0,.6)">
<iframe sandbox srcdoc="<h1>Sign up &amp; save</h1><button>Close</button>"
 style="position: absolute; left: 10vw; top: 10vh; width: 70vw; height: 70vh; border: 0"></iframe></div></body></html>"""


@needs_chrome
def test_a_frame_held_over_the_page_is_a_frame_popup(tmp_path: Path) -> None:
    assert on_page(FRAME_POPUP, tmp_path, scan_dom).get("frame_popup") is True
    (tmp_path / "plain").mkdir()
    assert not on_page(FRAMED, tmp_path / "plain", scan_dom).get("frame_popup")


def test_a_frame_popups_close_button_comes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sign-up form in another site's frame covered the cart dialog; its close button was not in the scan."""
    controls = [{"tag": "button", "text": f"Button {i}", "xpath": f"/html[1]/body[1]/b[{i}]"} for i in range(10)]
    dom = {"opaque_frame": True, "frame_popup": True, "controls": controls}

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return dom

    async def observe(_instruction: str, **_options: Any) -> Any:
        return SimpleNamespace(data=[SimpleNamespace(selector="xpath=//iframe//button[1]", description="Close",
                                                     method="click", arguments=[])])  # fmt: skip

    monkeypatch.setattr(cdp_guard, "scan_dom", fake_scan)
    monkeypatch.setattr(cdp_guard.asyncio, "sleep", _instant)
    cdp_guard._ASKED_FRAME_POPUP.clear()
    page = FakePage()
    observed = asyncio.run(cdp_observe(SimpleNamespace(observe=observe), page, from_dom=True))
    assert page.keys == ["Escape"]  # tried first, for free
    assert observed.actions[0].description == "Close" and len(observed.actions) == 11
    again = asyncio.run(cdp_observe(SimpleNamespace(observe=observe), page, from_dom=True))
    assert again.actions[0].description == "'Button 0' button"  # observe() once per page: it read the whole page each time


async def _instant(_seconds: float) -> None:
    return None


def test_a_frame_popup_that_closes_on_escape_costs_no_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    page = FakePage()
    controls = [{"tag": "button", "text": f"Button {i}", "xpath": f"/html[1]/body[1]/b[{i}]"} for i in range(10)]

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return {"opaque_frame": True, "frame_popup": not page.keys, "controls": controls}

    async def observe(_instruction: str, **_options: Any) -> Any:
        raise AssertionError("no model call")

    monkeypatch.setattr(cdp_guard, "scan_dom", fake_scan)
    monkeypatch.setattr(cdp_guard.asyncio, "sleep", _instant)
    cdp_guard._ASKED_FRAME_POPUP.clear()
    observed = asyncio.run(cdp_observe(SimpleNamespace(observe=observe), page, from_dom=True))
    assert page.keys == ["Escape"] and len(observed.actions) == 10


CLOSES_ON_BACKDROP = FRAME_POPUP.replace(
    '<div style="position: fixed;', '<div onclick="this.remove()" style="position: fixed;'
)


@needs_chrome
def test_a_frame_popup_closes_on_a_click_beside_its_frame(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[bool, bool]:
        before = bool((await scan_dom(page)).get("frame_popup"))
        return before, await cdp_guard._dismiss_frame_popup(page)

    assert on_page(CLOSES_ON_BACKDROP, tmp_path, check) == (True, True)


# A cart drawn in a same-origin frame with no src: the page itself is only the header, the footer and a chat button.
# The scan read the frame, but its controls have no xpath the page can act on, so the list the model saw was 61 header
# and footer links; it said nothing led on and went off to configure another product for 30 steps.
CART_IN_FRAME = """<!doctype html><html><body><header><a href="/">Store</a><a href="/cart">Cart 3</a></header>
<main><button>Need help? Let's chat</button>
<iframe style="width: 90vw; height: 80vh; border: 0" srcdoc="<h1>Cart</h1>
<a href='#'>Surface Pro</a><a href='#'>Remove</a><a href='#'>Save for later</a>
<a href='#'>Surface Laptop</a><a href='#'>Remove</a><a href='#'>Save for later</a>
<a href='#'>Keep shopping</a><button>Check out with an account</button><button>Check out as a guest</button>"></iframe>
</main><footer>""" + "".join(f'<a href="/f{i}">Footer link {i}</a>' for i in range(40)) + "</footer></body></html>"


@needs_chrome
def test_controls_in_a_readable_frame_are_marked(tmp_path: Path) -> None:
    controls = on_page(CART_IN_FRAME, tmp_path, scan_dom).get("controls") or []
    framed = {c.get("text") for c in controls if c.get("in_frame")}
    assert {"Check out as a guest", "Keep shopping"} <= framed
    assert not any(c.get("in_frame") for c in controls if c.get("text") == "Need help? Let's chat")


def _frame_page(body_controls: int) -> dict[str, Any]:
    nav = [{"tag": "a", "text": f"Footer link {i}", "xpath": f"/html[1]/body[1]/footer[1]/a[{i}]", "region": "footer"}
           for i in range(40)]  # fmt: skip
    body = [{"tag": "button", "text": f"Body {i}", "xpath": f"/html[1]/body[1]/main[1]/button[{i}]"}
            for i in range(body_controls)]  # fmt: skip
    framed = [{"tag": "button", "text": t, "in_frame": True} for t in
              ("Remove", "Save for later", "Remove", "Save for later", "Keep shopping", "Check out as a guest")]
    return {"controls": [*nav, *body, *framed]}


def _observe_returning(asked: list[str]) -> Any:
    async def observe(instruction: str, **_options: Any) -> Any:
        asked.append(instruction)
        return SimpleNamespace(data=[SimpleNamespace(selector="xpath=//iframe//button[2]", description="Check out as a guest",
                                                     method="click", arguments=[])])  # fmt: skip

    return SimpleNamespace(observe=observe)


def test_observe_is_asked_when_a_readable_frame_holds_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    dom = _frame_page(body_controls=1)

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return dom

    asked: list[str] = []
    monkeypatch.setattr(cdp_guard, "scan_dom", fake_scan)
    observed = asyncio.run(cdp_observe(_observe_returning(asked), FakePage(), from_dom=True))
    assert asked and [a.description for a in observed.actions] == ["Check out as a guest"]


def test_a_page_with_its_own_body_keeps_the_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """A product page with a small same-origin widget frame (reviews, a size guide) is still read from the scan."""
    dom = _frame_page(body_controls=8)

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return dom

    asked: list[str] = []
    monkeypatch.setattr(cdp_guard, "scan_dom", fake_scan)
    observed = asyncio.run(cdp_observe(_observe_returning(asked), FakePage(), from_dom=True))
    assert not asked and any("Body 0" in a.description for a in observed.actions)
