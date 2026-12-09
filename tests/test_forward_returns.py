"""The forward button is waited for while the order summary re-renders (Phase 6 #8). After 'Confirm Address' the
scan came 0.8 s after the click, while the summary column (with 'Continue to checkout', Terms and Privacy) was being
rebuilt for the new delivery fee: with no forward button listed, the model opened the order line's product link."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine import navigator
from checkout_navigator.engine.cdp_guard import Observation, cdp_observe

PAGE = """<!doctype html><html><body><main><h1>Review cart</h1><p>Garden hose 15m $24.98</p>
<label>Delivery address <input value="1 Example Pl Latham ACT 2615"></label>
<button id="confirm" onclick="const c = document.getElementById('summary'); const html = c.innerHTML;
 c.innerHTML = '<p>Calculating delivery…</p>'; setTimeout(() => { c.innerHTML = html; }, 1500)">Confirm Address</button>
</main><aside id="summary"><h2>Order summary</h2><p>Total $34.98</p><button>Continue to checkout</button>
<a href="#terms">Terms</a> <a href="#privacy">Privacy</a></aside></body></html>"""


async def _observe(page: Any) -> Observation:
    async def observe(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("observe() is not expected")

    return await cdp_observe(SimpleNamespace(observe=observe), page, from_dom=True)


@needs_chrome
def test_the_continue_button_is_listed_after_the_summary_re_renders(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[str, str]:
        context: dict[str, Any] = {}
        first = await navigator._forward_back(page, await _observe(page), context, lambda: _observe(page))
        await page.evaluate("document.getElementById('confirm').click()")
        context["last_instruction"] = "Click the 'Confirm Address' button"
        before = await _observe(page)
        after = await navigator._forward_back(page, before, context, lambda: _observe(page))
        return navigator.forward_name(first), after.describe(30) + "\n----\n" + before.describe(30)

    name, listed = on_page(PAGE, tmp_path, check)
    after, before = listed.split("\n----\n")
    assert name == "Continue to checkout"
    assert "Continue to checkout" not in before and "'Continue to checkout' button" in after, listed


def test_no_wait_without_a_summary_changing_step() -> None:
    context: dict[str, Any] = {"forward_button": ("shop.example/cart", "Continue"), "last_instruction": "Click 'Size 8'"}
    elements = Observation(dom={"controls": []}, url="https://shop.example/cart")

    async def observe() -> Observation:
        raise AssertionError("not expected")

    import asyncio  # noqa: PLC0415

    assert asyncio.run(navigator._forward_back(None, elements, context, observe)) is elements
