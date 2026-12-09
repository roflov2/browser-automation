"""A pop-up's close control named by the NOT CLICKABLE notes is listed, and a pop-up over everything is closed first
(Phase 5 #10). A notification prompt with an 'x' and 'OK, GOT IT' covered the whole page; the notes said '(its close:
...)' but the close was never listed, and 15 requests for it were refused as 'not on this page'."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import Observation, cdp_observe
from checkout_navigator.engine.classifier import _missing_label_outcome

LINKS = "".join(f'<a href="#p{i}" style="display:block;margin:30px">Offer {i}</a>' for i in range(5))
PROMPT = f"""<!doctype html><html><body>{LINKS}
<div id="prompt" style="position:fixed;inset:0;background:rgba(255,255,255,0.9);z-index:50">
<p>Don't miss out on any offers! Turn on notifications</p>
<div class="prompt-close" style="width:24px;height:24px" onclick="document.getElementById('prompt').remove()"></div>
<div class="prompt-ok">OK, GOT IT</div></div></body></html>"""


async def _observe(page: Any) -> Observation:
    async def observe(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("observe() is not expected")

    return await cdp_observe(SimpleNamespace(observe=observe), page, from_dom=True)


@needs_chrome
def test_the_close_is_listed_first_and_clicking_it_removes_the_prompt(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[str, bool]:
        observed = await _observe(page)
        first = str(observed.actions[0].description)
        context: dict[str, Any] = {}
        history: list[str] = []
        dismissed = await navigator._dismiss_cover(page, 0, observed, context, history)
        gone = await page.evaluate("!document.getElementById('prompt')")
        return first, bool(dismissed and gone and "no model call" in history[0])

    first, dismissed = on_page(PROMPT, tmp_path, check)
    assert first.startswith("'x' button (closes the pop-up 'Don't miss out on any offers!"), first
    assert dismissed


def test_a_named_close_while_a_pop_up_is_open_goes_to_observe() -> None:
    observed = Observation(dom={"overlay": True, "controls": []}, url="https://shop.example/")
    out = _missing_label_outcome("Click the '×' button", "close the prompt", "×", observed)
    assert out.missing_label is None and out.instruction == "Click the '×' button"
    plain = Observation(dom={"controls": []}, url="https://shop.example/")
    assert _missing_label_outcome("Click the '×' button", "r", "×", plain).missing_label == "×"
    assert _missing_label_outcome("Click 'Shoes'", "r", "Shoes", observed).missing_label == "Shoes"


def test_only_a_page_whose_every_element_is_covered_is_dismissed_without_the_model() -> None:
    close = {"name": "×", "cover": "Turn on notifications", "xpath": "/html[1]/body[1]/div[1]/button[1]",
             "box": "/html[1]/body[1]/div[1]"}  # fmt: skip
    link = SimpleNamespace(description="'Offer 1' link", selector="xpath=/html[1]/body[1]/a[1]")
    covered = "covered by 'Turn on notifications' (its close: '×')"
    some = Observation(actions=[link, link], blocked={0: covered}, dom={"cover_closes": [close]},
                       url="https://shop.example/")  # fmt: skip
    assert not asyncio.run(navigator._dismiss_cover(None, 0, some, {}, []))
