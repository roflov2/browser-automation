"""Where a run is in the funnel, from signals the scan already has: no model call, no per-site code.

    landing -> browse -> product -> cart -> form -> address -> payment_gate

`page_stage` names the stage one page is at. `StageTracker` follows the run: the furthest stage reached (which
becomes `failure_stage` in result.json when the run does not end DONE), how many steps were spent in the current
stage (an archetype's `stage_budget` turns that into a fallback hint, see archetype.py), the last product page
(an empty bag after 'Add to cart' sends the run back there) and the last checkout page (a click that opened a terms,
privacy or help page sends the run back there: `is_aside`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from checkout_navigator.engine.archetype import CART_PATH, is_product_page
from checkout_navigator.engine.classifier import NOT_FORM_FIELD, TEXT_FIELD_SKIP_TYPES, address_lookup

STAGES = ("landing", "browse", "product", "cart", "form", "address", "payment_gate")
INFRA = "infra"  # the run ended for a reason outside the funnel: browser closed, network sign-in, waiting room, 429

# A checkout form's own fields: contact, name and delivery details (not a site search, newsletter or promo code).
FORM_FIELD = re.compile(
    r"e-?mail|phone|mobile|first\s*name|last\s*name|surname|full\s*name|given\s*name|family\s*name|address"
    r"|post\s*code|postal|\bzip\b|suburb|\bcity\b|\bstate\b|street",
    re.IGNORECASE,
)
MIN_FORM_FIELDS = 2
# A link to a product page, by its address ('/p/…', '/product/…', '…-12345.html').
PRODUCT_HREF = re.compile(r"/(?:p|product|products|item|items|dp|pd)/|[-_/]\d{5,}(?:\.html?)?$|/[\w-]+-p\d+", re.IGNORECASE)
PRICE = re.compile(r"\$\s?\d")
LISTING_LINKS = 8  # product links that make a page a listing
# The fields only a delivery checkout asks for: a sign-up form (email and name) has none of them.
DELIVERY_FIELD = re.compile(r"address|street|suburb|post\s*code|postal|\bzip\b|\bcity\b|\bstate\b|phone|mobile",
                            re.IGNORECASE)  # fmt: skip
# The stages of the checkout itself: a page the run can be sent back to after a detour (`is_aside`).
CHECKOUT_STAGES = frozenset({"cart", "form", "address"})
# Pages beside the funnel that a click can open by mistake (Bunnings' "Terms and Conditions of Sale", reached through
# a click that landed on the line above 'Continue to checkout'), by their path or by one of their first headings.
# '/contact' only as a whole segment ('/contact-lenses' is a category), and '/stores/' only plural: '/store/' is the
# shop itself on some sites.
ASIDE_PATH = re.compile(
    r"terms|conditions|privacy|polic(?:y|ies)|legal|/help\b|/faq|/support\b|customer[-_]?service"
    r"|/contact(?:-us)?(?=[/?#.]|$)|/returns\b|refund|/about(?:-us)?\b|store[-_]?(?:finder|locator)|/stores/|/careers",
    re.IGNORECASE,
)
ASIDE_HEADING = re.compile(
    r"terms\s*(?:&|and)\s*conditions|terms\s+of\s+(?:sale|use|service)|privacy\s+(?:policy|statement)"
    r"|frequently\s+asked|returns?\s+policy|store\s+(?:finder|locator)",
    re.IGNORECASE,
)
# LoginWallBlocked messages that are the network's, not the site's (cdp_guard / navigator).
INFRA_BLOCK = re.compile(r"Microsoft \(Azure\)|virtual waiting room|rate limit|\b429\b", re.IGNORECASE)


def _form_fields(dom: dict[str, Any]) -> list[dict[str, Any]]:
    fields = []
    for control in dom.get("controls") or []:
        if not isinstance(control, dict) or control.get("tag") not in ("input", "textarea", "select"):
            continue
        if str(control.get("type") or "").lower() in TEXT_FIELD_SKIP_TYPES:
            continue
        # A closed header sign-in drop-down (disabled Email and Password), a store picker in the navigation, a
        # newsletter band, a hidden leftover: none is the page's own form.
        if control.get("disabled") or control.get("region") in ("nav", "footer") or control.get("newsletter"):
            continue
        if control.get("a11y_hidden") and not control.get("in_view"):
            continue
        if control.get("not_clickable"):  # hidden or off-screen by the clickable check (a hidden pop-up's form)
            continue
        name = f"{control.get('label') or ''} {control.get('text') or ''}"
        if FORM_FIELD.search(name) and not NOT_FORM_FIELD.search(name):
            fields.append(control)
    return fields


def product_links(dom: dict[str, Any]) -> int:
    """How many listed links look like products: a product address, or a price in the link's words."""
    count = 0
    for control in dom.get("controls") or []:
        if not isinstance(control, dict) or control.get("tag") != "a" or control.get("region"):
            continue
        href = str(control.get("href") or "")
        words = f"{control.get('text') or ''} {control.get('label') or ''} {control.get('card') or ''}"
        if PRODUCT_HREF.search(urlsplit(href).path) or PRICE.search(words):
            count += 1
    return count


def is_listing(dom: dict[str, Any]) -> bool:
    """A page of products (`LISTING_LINKS` or more product links) whose fields ask for no delivery detail: a category
    or collection page, perhaps with a sign-up form (email, first and last name) on it. Not a checkout."""
    if product_links(dom) < LISTING_LINKS:
        return False
    return not any(DELIVERY_FIELD.search(f"{c.get('label') or ''} {c.get('text') or ''}") for c in _form_fields(dom))


def has_checkout_form(dom: dict[str, Any]) -> bool:
    """Two or more contact / name / delivery fields are on screen, on a page that is not a product listing."""
    return len(_form_fields(dom)) >= MIN_FORM_FIELDS and not is_listing(dom)


def page_stage(dom: dict[str, Any], url: str = "") -> str:
    """The funnel stage this page is at (never 'landing' or 'payment_gate': the run decides those)."""
    if has_checkout_form(dom):
        return "address" if address_lookup(dom) is not None else "form"
    path = urlsplit(url or str(dom.get("url") or "")).path
    if CART_PATH.search(path):
        return "cart"
    if is_product_page(dom, url):
        return "product"
    return "browse"


def is_aside(dom: dict[str, Any], url: str = "") -> bool:
    """A terms, privacy, help, returns, store-finder or similar page that does not move an order on: by its path
    (not a cart path), or by one of its first three headings. Never a page with a checkout form."""
    if has_checkout_form(dom):
        return False
    path = urlsplit(url or str(dom.get("url") or "")).path
    if ASIDE_PATH.search(path) and not CART_PATH.search(path):
        return True
    return any(ASIDE_HEADING.search(str(h)) for h in (dom.get("headings") or [])[:3])


def stage_index(stage: str) -> int:
    return STAGES.index(stage) if stage in STAGES else -1


@dataclass
class StageTracker:
    """The run's place in the funnel, updated once per observed page."""

    furthest: str = "landing"
    current: str = "landing"
    steps_in_current: int = 0
    product_url: str = ""  # the last product page seen
    checkout_url: str = ""  # the last page seen at a checkout stage (CHECKOUT_STAGES)
    seen: dict[str, int] = field(default_factory=dict)  # stage -> steps spent there in all

    def see(self, stage: str, url: str = "") -> None:
        """One step observed a page at `stage`."""
        if stage == self.current:
            self.steps_in_current += 1
        else:
            self.current, self.steps_in_current = stage, 1
        self.seen[stage] = self.seen.get(stage, 0) + 1
        if stage_index(stage) > stage_index(self.furthest):
            self.furthest = stage
        if stage == "product" and url:
            self.product_url = url
        if stage in CHECKOUT_STAGES and url:
            self.checkout_url = url

    def failure_stage(self, result: dict[str, Any]) -> str | None:
        """`failure_stage` for result.json: None for DONE, 'infra' when the run ended outside the funnel, else the
        furthest stage reached."""
        status = str(result.get("status") or "")
        if status == "DONE":
            return None
        if status == "ERROR":
            return INFRA
        if status == "BLOCKED" and INFRA_BLOCK.search(str(result.get("reason") or "")):
            return INFRA
        return self.furthest
