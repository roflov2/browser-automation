"""A chosen size reads as chosen however the page marks it; a hidden twin of the add button is not greyed out; an
add-to-cart step is never answered with the wishlist heart (14). The markup is inferred from the run screenshots."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine import cdp_guard
from checkout_navigator.engine.cdp_guard import JS_ELEMENTS_CHECKED, SelfExplainedRefusal, cdp_act, scan_dom

SIZES = """<!doctype html><html><body><main><h1>Slim Jean</h1>
<div class="sizes by-class"><p>Pick a size</p>{a}</div>
<div class="sizes by-current"><p>Pick a size</p>{b}</div>
<div class="sizes by-line"><p>Size: 8</p>{c}</div>
<div class="sizes by-label">{d}</div>
<button>ADD TO CART</button></main></body></html>"""


def _links(kind: str, chosen: str) -> str:
    out = []
    for size in ("6", "8", "10"):
        attrs = ""
        if size == chosen and kind == "class":
            attrs = ' class="size-box selected"'
        elif size == chosen and kind == "current":
            attrs = ' aria-current="true" class="size-box"'
        else:
            attrs = ' class="size-box"'
        out.append(f'<a href="#" role="button"{attrs} aria-label="Size {size}">{size}</a>')
    return "".join(out)


RADIO_LABELS = "".join(
    f'<input type="radio" name="sz" id="s{s}" style="display:none"{" checked" if s == "8" else ""}>'
    f'<label for="s{s}" role="button" aria-label="Size {s}">{s}</label>'
    for s in ("6", "8", "10")
)
PAGE = SIZES.format(a=_links("class", "8"), b=_links("current", "8"), c=_links("line", ""), d=RADIO_LABELS)


@needs_chrome
def test_a_chosen_size_reads_as_chosen(tmp_path: Path) -> None:
    dom = on_page(PAGE, tmp_path, scan_dom)
    sizes = [c for c in dom["controls"] if c.get("tag") in ("a", "label") and c.get("text") in ("6", "8", "10")]
    chosen = [bool(c.get("checked")) for c in sizes]
    names = [str(c.get("text") or c.get("label")) for c in sizes]
    assert len(sizes) == 12, names
    assert chosen == [False, True, False] * 4, list(zip(names, chosen, strict=True))


TWINS = """<!doctype html><html><body><main><h1>Slim Jean</h1>
<button class="add">ADD TO CART</button>
<div style="display:none"><button class="add disabled" disabled>ADD TO CART</button></div></main></body></html>"""


@needs_chrome
def test_a_hidden_copy_of_the_add_button_is_not_greyed_out(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        xpaths = ["/html[1]/body[1]/main[1]/div[1]/button[1]", "/html[1]/body[1]/main[1]/button[1]"]
        return await page.evaluate(f"{JS_ELEMENTS_CHECKED}({json.dumps(xpaths)}, 2)")

    hidden, shown = on_page(TWINS, tmp_path, check)
    assert hidden == ["", "", "/html[1]/body[1]/main[1]/button[1]"]
    assert shown == ["", "", ""]


class FakePage:
    async def url(self) -> str:
        return "https://shop.example/p/dress"

    async def evaluate(self, _script: str) -> Any:
        return None


def _act(description: str, retail: bool) -> Any:
    async def observe(_instruction: str, **_options: Any) -> Any:
        return SimpleNamespace(data=[SimpleNamespace(selector="xpath=/html[1]/body[1]/button[2]",
                                                     description=description, method="click", arguments=[])])  # fmt: skip

    async def act(*_args: Any, **_options: Any) -> Any:
        raise AssertionError("acted")

    stagehand = SimpleNamespace(observe=observe, act=act)
    return asyncio.run(cdp_act(stagehand, FakePage(), "Click the Add to Bag button", retail=retail))


def test_the_wishlist_heart_is_refused_for_an_add_to_cart_step(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(cdp_guard, "brake_check", nothing)
    with pytest.raises(SelfExplainedRefusal, match="saves the product to a wishlist"):
        _act("Add to wishlist heart icon button", retail=True)


@pytest.mark.parametrize(
    ("instruction", "description"),
    [("Click the Add to Bag button", "ADD TO BAG button"),
     ("Click the 'Add to wishlist' button", "Add to wishlist heart icon button")],
)  # fmt: skip
def test_the_add_button_itself_or_a_wishlist_step_is_not(instruction: str, description: str) -> None:
    cdp_guard.refuse_saved_for_later(instruction, SimpleNamespace(description=description))
