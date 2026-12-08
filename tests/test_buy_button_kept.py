"""The product's add to cart is always in the listing (18b): it survives the cap on a long page, and one inside an
open shadow root is scanned even after a big component's controls. The live cause is unconfirmed: these are the two
ways the scan could lose it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import scan_dom

TILES = "".join(f'<button style="width:30px;height:20px;margin:1px">{n}</button>' for n in range(150))
LOWER = "".join(f'<p style="margin-top:60px"><button>Compare {n}</button></p>' for n in range(200))
LONG_PAGE = f"""<!doctype html><html><body><main><h1>Folding Camp Chair</h1><div>{TILES}</div>
<div>{LOWER}</div><button id="buy">Add to cart</button></main></body></html>"""

SHADOW_PAGE = """<!doctype html><html><body><mega-menu></mega-menu><h1>Folding Camp Chair</h1><buy-box></buy-box>
<script>
const menu = document.querySelector('mega-menu').attachShadow({ mode: 'open' });
menu.innerHTML = Array.from({ length: 350 }, (_, n) => `<a href="/c/${n}" style="display:inline-block">Range ${n}</a>`).join(' ');
const box = document.querySelector('buy-box').attachShadow({ mode: 'open' });
box.innerHTML = '<div><button>Add to Cart</button></div>';
</script></body></html>"""


async def _names(page: Any) -> list[str]:
    dom = await scan_dom(page)
    return [str(c.get("text") or "") for c in dom["controls"]]


@needs_chrome
def test_the_add_to_cart_survives_the_cap(tmp_path: Path) -> None:
    names = on_page(LONG_PAGE, tmp_path, _names)
    assert len(names) <= 210
    assert "Add to cart" in names


@needs_chrome
def test_a_shadow_add_to_cart_after_a_big_component_is_scanned(tmp_path: Path) -> None:
    names = on_page(SHADOW_PAGE, tmp_path, _names)
    assert "Add to Cart" in names
