"""A product listing is not a checkout (Phase 5 #9). Three runs had every product click on a category page refused as
'leaving the checkout': a closed header sign-in drop-down (disabled Email and Password) and a store picker, or a
sign-up form (Email, First name, Last name), made the page look like a checkout form. Nothing was ever in the bag."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal, scan_dom
from checkout_navigator.engine.navigator import Stagnation, on_checkout_page, refuse_leaving_checkout

RETAIL = SiteArchetype.CATALOG_RETAIL
PRICES = [36, 15, 47, 28, 23, 77, 19, 64, 31, 52, 44, 26]
CARDS = "".join(
    f'<li class="card"><a href="/product/accessory-{i}">Sale ${p}.00 Accessory {i} controller</a>'
    f"<span>Delivery Collect</span></li>"
    for i, p in enumerate(PRICES)
)
HEADER = """<header><input type="search" placeholder="Search"><button>Choose a store</button>
<a href="/account">Sign in or sign up</a><a href="/cart">Cart</a>
<div class="signin-dropdown"><input type="email" aria-label="Email" required disabled>
<input type="password" aria-label="Password" required disabled>
<label style="opacity:0"><input type="checkbox" name="PersistentLogin">Stay logged in</label></div>
<div class="store-picker"><input type="text" placeholder="Please enter suburb or postcode"></div></header>"""
CATEGORY = f"""<!doctype html><html><body>{HEADER}<main><h1>Gaming Accessories Sale</h1><ul>{CARDS}</ul></main>
</body></html>"""
SIGNUP = f"""<!doctype html><html><body><header><a href="/">Home</a><a href="/cart">Bag</a></header>
<main><h1>New In</h1><ul>{CARDS}</ul>
<form class="club"><h2>Join the club for 10% off</h2><input type="email" aria-label="Email*" required>
<input type="text" aria-label="First name"><input type="text" aria-label="Last name"><button>Sign me up</button></form>
</main></body></html>"""
CHECKOUT_PAGE = """<!doctype html><html><body><main><h1>Delivery details</h1>
<label>First name <input required></label><label>Last name <input required></label>
<label>Street address <input required></label><label>Postcode <input required></label><button>Continue</button>
</main><aside><h2>Order summary</h2><a href="/product/accessory-1">Accessory 1 controller $15.00</a></aside>
</body></html>"""


def _scan(html: str, tmp: Path, url: str = "https://shop.example/c/gaming-accessories-sale") -> Observation:
    return Observation(dom=on_page(html, tmp, scan_dom, viewport=(1280, 2400)), url=url)


@needs_chrome
@pytest.mark.parametrize("html", [CATEGORY, SIGNUP])
def test_a_listing_is_not_a_checkout_and_its_product_links_are_followed(tmp_path: Path, html: str) -> None:
    observed = _scan(html, tmp_path)
    assert not on_checkout_page(observed.dom, observed.url)
    refuse_leaving_checkout("Click the 'Sale $15.00 Accessory 1 controller' link", None, observed, RETAIL)


@needs_chrome
def test_a_listing_s_sign_up_form_is_not_offered_as_unfinished(tmp_path: Path) -> None:
    observed = _scan(SIGNUP, tmp_path)
    stagnation = Stagnation()
    stagnation.count = 3
    note = stagnation.message(observed, {})
    assert "form is not finished" not in note and "First name" not in note


@needs_chrome
def test_a_real_checkout_still_refuses_its_product_link(tmp_path: Path) -> None:
    observed = _scan(CHECKOUT_PAGE, tmp_path, url="https://shop.example/delivery")
    assert on_checkout_page(observed.dom, observed.url)
    with pytest.raises(SelfExplainedRefusal, match="leaves the checkout"):
        refuse_leaving_checkout("Click the 'Accessory 1 controller $15.00' link", None, observed, RETAIL)


def test_with_nothing_in_the_bag_the_refusal_does_not_fire() -> None:
    summary: list[dict[str, Any]] = [{"tag": "a", "text": "Accessory 1 $15.00", "href": "/product/accessory-1",
                                      "xpath": "/html[1]/body[1]/a[1]"}]  # fmt: skip
    observed = Observation(dom={"controls": summary}, url="https://shop.example/checkout")
    refuse_leaving_checkout("Click the 'Accessory 1 $15.00' link", None, observed, RETAIL, in_bag=False)
    with pytest.raises(SelfExplainedRefusal):
        refuse_leaving_checkout("Click the 'Accessory 1 $15.00' link", SimpleNamespace(description=""), observed, RETAIL)
