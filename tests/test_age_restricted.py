"""An 18+ product is never chosen: a run never ticks an age declaration (Phase 6 #11, decided 2026-12-10). A cheese
knife set had an unlisted, unticked 'I'm 18 or over' box above Add to cart: three adds did nothing. Later a different
product's add on a search page was refused as the knife set's 'cannot be delivered'."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal, cdp_observe
from checkout_navigator.engine.classifier import AgeRestricted, Undeliverable, form_state

RETAIL = SiteArchetype.CATALOG_RETAIL
PRODUCT_URL = "https://shop.example/products/marble-cheese-knife-set"
PRODUCT = """<!doctype html><html><body><main><h1>Marble Cheese Knife Set 3pc</h1><p>$14.95</p>
<div class="age-check"><input type="checkbox" id="age"><span>I'm 18 or over.</span> <a href="#age-info">Learn more</a>
</div><button>Add to cart</button></main></body></html>"""


async def _observe(page: Any) -> Observation:
    async def observe(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("observe() is not expected")

    observed = await cdp_observe(SimpleNamespace(observe=observe), page, from_dom=True)
    observed.url = PRODUCT_URL
    return observed


@needs_chrome
def test_the_age_box_is_listed_named_in_the_form_state_and_refused(tmp_path: Path) -> None:
    observed = on_page(PRODUCT, tmp_path, _observe)
    assert "'I'm 18 or over.' checkbox" in observed.describe(20)
    assert "age declaration (18+)" in form_state(observed.dom, url=PRODUCT_URL)
    ages = AgeRestricted()
    ages.see(observed.dom, PRODUCT_URL)
    with pytest.raises(SelfExplainedRefusal, match="never tick an age declaration"):
        ages.refuse("Click the 'I'm 18 or over.' checkbox", None, observed, RETAIL)


def _listing(ages: AgeRestricted, instruction: str, href: str) -> None:
    link = {"tag": "a", "text": instruction.split("'")[1], "href": href, "xpath": "/html[1]/body[1]/a[1]"}
    observed = Observation(dom={"controls": [link]}, url="https://shop.example/search?q=cheap")
    target = SimpleNamespace(selector="xpath=/html[1]/body[1]/a[1]", description=f"'{link['text']}' link")
    ages.refuse(instruction, target, observed, RETAIL)


def test_after_that_the_product_is_not_chosen_again_but_another_is() -> None:
    ages = AgeRestricted(items={"shop.example/products/marble-cheese-knife-set": "Marble Cheese Knife Set 3pc"})
    with pytest.raises(SelfExplainedRefusal, match="18"):
        _listing(ages, "Click the 'Marble Cheese Knife Set 3pc $14.95' link", "/products/marble-cheese-knife-set")
    _listing(ages, "Click the 'Ice Cream Maker $29.00' link", "/products/ice-cream-maker")


def test_an_undeliverable_product_does_not_refuse_another_cards_add() -> None:
    undeliverable = Undeliverable(items={"shop.example/products/knife-set": "Marble Cheese Knife Set 3pc"},
                                  said="This item is currently unavailable for delivery",
                                  names={"shop.example/search": "Marble Cheese Knife Set 3pc"})  # fmt: skip
    dom = {"controls": [], "headings": ["Search results"]}
    other = SimpleNamespace(description="'Add to cart' button for 'Ice Cream Maker 1.5L $29.00'")
    assert undeliverable.refusal("Click the 'Add to cart' button", other, dom, "https://shop.example/search", RETAIL) is None
    same = SimpleNamespace(description="'Add to cart' button for 'Marble Cheese Knife Set 3pc $14.95'")
    assert undeliverable.refusal("Click the 'Add to cart' button", same, dom, "https://shop.example/search", RETAIL)
