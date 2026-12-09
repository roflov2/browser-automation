"""An add button inside a card's link is an add, not a link (Phase 6 #17). A listing card's 'Add to Bag' is a
<form><button> inside the card's <a>. The add worked in place, but the step was judged a link click that did not
open, the card's address was opened, and the history said 'new page': the model did not know the item was in the bag
and added a second product."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import NextAction

CARD = """<!doctype html><html><body><header><a href="/cart" id="bag">Bag (<span id="n">0</span>)</a></header>
<main><h1>Earrings</h1><ul><li><a href="/products/x" style="display:block;width:300px">
<img alt="" src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" width="100" height="100"><span>Dog Earrings $12.99</span>
<form><button type="submit" onclick="event.preventDefault(); event.stopPropagation();
 const n = document.getElementById('n'); n.textContent = +n.textContent + 1;">Add to Bag</button></form></a></li>
<li><a href="/products/y" id="title" onclick="event.preventDefault()">Cross Bracelet $22.99</a></li></ul></main>
</body></html>"""
BUTTON = "/html[1]/body[1]/main[1]/ul[1]/li[1]/a[1]/form[1]/button[1]"
TITLE = "/html[1]/body[1]/main[1]/ul[1]/li[2]/a[1]"


@needs_chrome
def test_an_add_button_inside_a_card_link_borrows_no_link(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[str, str]:
        button = await page.evaluate(f"{navigator.JS_LINK_HREF}({BUTTON!r})")
        title = await page.evaluate(f"{navigator.JS_LINK_HREF}({TITLE!r})")
        return button, title

    button, title = on_page(CARD, tmp_path, check)
    assert button == "" and title.endswith("/products/y")


def test_an_add_to_bag_click_is_never_a_link_click() -> None:
    decision = NextAction(instruction="Click the 'Add to Bag' button for 'Gold Dog Earrings $12.99'",
                          target=SimpleNamespace(selector=f"xpath={BUTTON}", description="'Add to Bag' button"))  # fmt: skip
    card = {"tag": "a", "text": "Gold Dog Earrings $12.99 Add to Bag", "href": "/products/x"}
    assert not navigator._clicks_a_link(decision, Observation(dom={"controls": [card]}))


@needs_chrome
def test_the_step_reports_the_add_and_opens_nothing(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[str, list[str]]:
        before = Observation(dom=await scan_dom(page), url=await navigator._url(page))
        decision = NextAction(instruction="Click the 'Add to Bag' button for 'Dog Earrings $12.99'",
                              target=SimpleNamespace(selector=f"xpath={BUTTON}", description="'Add to Bag' button"))  # fmt: skip
        await page.evaluate(f"document.evaluate({BUTTON!r}, document, null, 9, null).singleNodeValue.click()")
        opened: list[str] = []
        original = navigator._open_link_directly

        async def spy(*args: Any) -> str:
            opened.append(str(args[1]))
            return await original(*args)

        navigator._open_link_directly = spy  # type: ignore[assignment]
        try:
            note = await navigator._step_note(page, True, before, decision, {"acted_selector": f"xpath={BUTTON}"})
        finally:
            navigator._open_link_directly = original  # type: ignore[assignment]
        return note, opened

    note, opened = on_page(CARD, tmp_path, check)
    assert not opened and "added" in note, note
