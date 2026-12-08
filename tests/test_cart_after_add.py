"""After an add, the way to the bag: the header's cart stays listed, and the cart is opened when no way worked."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import scan_dom
from checkout_navigator.engine.dom_elements import dom_actions
from checkout_navigator.engine.navigator import AddressFollowUp

TILES = "".join(
    f'<li><a href="#p{i}">Cotton Tee {i} $1{i}.00</a><button>Quick view {i}</button><button>Wishlist {i}</button></li>'
    for i in range(150)
)
# A long product page scrolled down to its add button: the header (not sticky) is off screen, and the bag says the
# item is in only in a toast; the add button reads '✓ ADDED'.
SPAN_CART = f"""<!doctype html><html><body>
<header><a href="#home">Home</a><span class="bag-icon" style="cursor:pointer;display:inline-block;width:24px;height:24px"
 aria-label="1 items currently in your cart"></span></header>
<main><ul>{TILES}</ul><h1>Kids Cotton Tee</h1><button>Size 2</button><button>&#10003; ADDED</button>
<p class="toast">Added to bag</p></main></body></html>"""


async def _scrolled_scan(page: Any) -> dict[str, Any]:
    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    return await scan_dom(page)


@needs_chrome
def test_a_span_only_header_cart_is_listed_after_an_add(tmp_path: Path) -> None:
    dom = on_page(SPAN_CART, tmp_path, _scrolled_scan)
    assert dom.get("added_to_cart")
    names = [str(a.description) for a in dom_actions(dom)]
    assert any("currently in your cart" in n for n in names[:10]), names[:12]


def _run(monkeypatch: pytest.MonkeyPatch, dom: dict[str, Any], history: list[str]) -> tuple[bool, list[str]]:
    clicked: list[str] = []

    class FakePage:
        url = "https://shop.example/p/tee"

        async def goto(self, url: str) -> None:
            clicked.append(f"goto {url}")

        async def evaluate(self, expression: str) -> bool:
            clicked.append(expression.rsplit("(", 1)[-1].rstrip(")"))
            return True

    async def scan(_page: Any) -> dict[str, Any]:
        return dom

    async def page_url(page: Any) -> str:
        return str(page.url)

    async def arrive(*_args: Any) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", scan)
    monkeypatch.setattr(navigator, "_url", page_url)
    monkeypatch.setattr(navigator, "_arrive", arrive)
    context = {"archetype": SiteArchetype.CATALOG_RETAIL}
    done = asyncio.run(navigator._to_cart_after_add(FakePage(), 9, context, AddressFollowUp(), history))
    return done, clicked


HEADER_SPAN = {"tag": "span", "label": "1 items currently in your cart", "region": "nav",
               "xpath": "/html[1]/body[1]/header[1]/span[1]"}  # fmt: skip
DRAWER_CHECKOUT = {"tag": "a", "text": "PROCEED TO CHECKOUT", "in_dialog": True, "xpath": "/html[1]/body[1]/div[1]/a[1]"}


def test_a_header_cart_with_no_href_is_clicked_by_its_xpath(monkeypatch: pytest.MonkeyPatch) -> None:
    dom = {"added_to_cart": "Added to bag", "controls": [HEADER_SPAN]}
    history: list[str] = []
    done, clicked = _run(monkeypatch, dom, history)
    assert done and clicked == ['"/html[1]/body[1]/header[1]/span[1]"']
    assert "currently in your cart" in history[-1]


def test_a_way_that_did_nothing_still_opens_the_cart(monkeypatch: pytest.MonkeyPatch) -> None:
    dom = {"added_to_cart": "Added to bag", "cart_href": "https://shop.example/cart",
           "controls": [HEADER_SPAN, DRAWER_CHECKOUT]}  # fmt: skip
    assert _run(monkeypatch, dom, ["step 5: Click the 'Add to Bag' button -> ok"]) == (False, [])
    for failed in ("step 6: Click the 'PROCEED TO CHECKOUT' button -> no visible effect (same page)",
                   "step 6: Click the 'PROCEED TO CHECKOUT' button refused: it is off-screen; scroll to it"):  # fmt: skip
        done, clicked = _run(monkeypatch, dom, [failed])
        assert done and clicked == ["goto https://shop.example/cart"]


def test_nothing_before_the_add(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run(monkeypatch, {"controls": [HEADER_SPAN]}, []) == (False, [])
