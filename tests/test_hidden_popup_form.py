"""A hidden sign-up pop-up's fields are not a checkout form (Phase 6 #4). A 'Join the club' pop-up form sat hidden on
every page (first name, last name, email, mobile). The clickable check flagged its fields hidden, but the stage and
form checks counted them: a collection page read as a checkout (its product links were refused as leaving it), and
the form-state line asked for 'firstName', 'lastName', 'email', 'Mobile Number' and the header search box."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, cdp_observe
from checkout_navigator.engine.classifier import form_blockers, form_gaps
from checkout_navigator.engine.navigator import refuse_leaving_checkout
from checkout_navigator.engine.stages import has_checkout_form

CARDS = "".join(f'<li><a href="/products/shoe-{i}">Runner shoe {i} $8{i}.00</a></li>' for i in range(12))
COLLECTION = f"""<!doctype html><html><body><header><form role="search">
<input type="search" placeholder="Find products, colours, fits..." required></form></header>
<main><h1>Sneakers</h1><ul>{CARDS}</ul><button disabled>Load more</button></main>
<div role="dialog" aria-modal="true" inert style="position:fixed;top:10%;left:10%;background:#fff">
<h2>Join the club &amp; save 10%</h2><input name="firstName" required><input name="lastName" required>
<input name="email" type="email" required><label>Mobile Number <input name="mobile" required></label>
<button>Join now</button></div></body></html>"""


async def _observe(page: Any) -> Observation:
    async def observe(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("observe() is not expected")

    return await cdp_observe(SimpleNamespace(observe=observe), page, from_dom=True)


@needs_chrome
def test_a_hidden_pop_up_form_is_not_a_checkout(tmp_path: Path) -> None:
    async def check(page: Any) -> Observation:
        observed = await _observe(page)
        observed.url = "https://shop.example/collections/sneakers"
        return observed

    observed = on_page(COLLECTION, tmp_path, check)
    assert not has_checkout_form(observed.dom)
    assert form_blockers(observed.dom) == []
    link = "Click the 'Runner shoe 3 $83.00' link"
    refuse_leaving_checkout(link, None, observed, SiteArchetype.CATALOG_RETAIL)


def test_a_search_box_is_never_an_empty_field() -> None:
    controls = [{"tag": "input", "type": "text", "label": "Search", "required": True, "value": ""},
                {"tag": "input", "type": "search", "label": "Find products, colours, fits...", "value": ""},
                {"tag": "input", "type": "text", "label": "Find products", "region": "nav", "required": True},
                {"tag": "button", "text": "Continue", "disabled": True}]  # fmt: skip
    gaps = form_gaps(controls)
    assert not gaps.empty_required and not gaps.empty_fields
