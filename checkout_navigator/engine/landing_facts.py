"""What the landing page's HTML shows, for Step 0: a short text summary for the classifier, and the store check.

The classifier reads a low-detail screenshot, which can be covered by a popup, still loading, or a bot check. The DOM
scan (`cdp_guard.JS_SCAN`) counts what is really there: links with a price, buy buttons, a cart link, the form's date,
route and address fields, ticket and plan wording. `page_facts` puts those counts into the classification prompt;
`store_evidence` is the check that needs no model at all: priced product links and a cart, or several buy buttons,
mean a store, whatever the model answered. Tuned on 48 Australian retail sites and 13 non-retail controls (flights,
hotels, tickets, food delivery, meal kits, streaming): the store check fired on half the stores and on no control.
Nothing here names a site.
"""

from __future__ import annotations

import re
from typing import Any

PRICE = re.compile(r"\$\s?\d")
BUY = re.compile(r"add\s+to\s+(?:cart|bag|basket|trolley)|buy\s+now|\bquick\s+(?:add|buy)\b", re.IGNORECASE)
CART = re.compile(r"\b(?:cart|bag|basket|trolley)\b", re.IGNORECASE)
DATE = re.compile(
    r"check[\s-]?in|check[\s-]?out\s+date|depart|return\s+date|\bdates?\b|\bwhen\b|travel\s+date|pick[\s-]?up\s+date",
    re.IGNORECASE,
)
ROUTE = re.compile(r"\bfrom\b|\bto\b|origin|destination|where\s+to|going\s+to|flying", re.IGNORECASE)
ADDRESS = re.compile(r"address|postcode|suburb|delivery\s+location|enter\s+your\s+location", re.IGNORECASE)
TICKET = re.compile(r"tickets?\b|\bevents?\b|\bconcerts?\b|\bshows?\b|on\s+sale", re.IGNORECASE)
PLAN = re.compile(r"per\s+month|/\s?mo(?:nth)?\b|free\s+trial|\bplans?\b|subscri|per\s+week|/\s?week\b|membership",
                  re.IGNORECASE)  # fmt: skip
NOT_TEXT_INPUT = frozenset({"hidden", "checkbox", "radio", "submit", "button", "image", "reset"})
MIN_PRICED_LINKS = 6  # with a cart link: a store's product grid
MIN_BUY_BUTTONS = 3  # 'Add to cart' on several cards: a store's product grid


def _controls(dom: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in dom.get("controls") or [] if isinstance(c, dict)]


def _text(control: dict[str, Any]) -> str:
    return f"{control.get('text') or ''} {control.get('label') or ''}"


def _count(pattern: re.Pattern[str], controls: list[dict[str, Any]]) -> int:
    return sum(bool(pattern.search(_text(c))) for c in controls)


def _priced_links(controls: list[dict[str, Any]]) -> int:
    """Product cards: links that carry a price or sit in a card that shows one, one per card."""
    return len({str(c.get("card_id") or c.get("xpath")) for c in controls
                if c.get("tag") == "a" and (c.get("card") or PRICE.search(_text(c)))})  # fmt: skip


def store_evidence(dom: dict[str, Any]) -> bool:
    """The page is a store's: priced product links and a cart link, or buy buttons on several products."""
    controls = _controls(dom)
    has_cart = _count(CART, controls) > 0
    return (_priced_links(controls) >= MIN_PRICED_LINKS and has_cart) or _count(BUY, controls) >= MIN_BUY_BUTTONS


def page_facts(dom: dict[str, Any]) -> str:
    """The scan's counts as a few lines of text (~150 tokens) for the classification prompt."""
    controls = _controls(dom)
    fields = [c for c in controls if c.get("tag") in ("input", "select", "textarea")
              and str(c.get("type") or "").lower() not in NOT_TEXT_INPUT]  # fmt: skip
    dates = sum(bool(DATE.search(_text(c))) or str(c.get("type") or "").lower() == "date" for c in fields)
    passwords = sum(str(c.get("type") or "").lower() == "password" for c in fields)
    headings = [str(h.get("text") if isinstance(h, dict) else h)[:60] for h in (dom.get("headings") or [])[:6]]
    return "\n".join([
        f"title: {str(dom.get('title') or '')[:90]}",
        f"headings: {' | '.join(headings)}",
        f"links showing a price (product cards): {_priced_links(controls)}",
        f"add-to-cart / buy-now buttons: {_count(BUY, controls)}",
        f"cart / bag / basket / trolley link: {'yes' if _count(CART, controls) else 'no'}",
        f"form fields: {len(fields)} (date fields: {dates}, origin/destination fields: {_count(ROUTE, fields)}, "
        f"address/postcode fields: {_count(ADDRESS, fields)}, password fields: {passwords})",
        f"controls mentioning tickets/events: {_count(TICKET, controls)}; "
        f"mentioning plans/subscriptions/per month: {_count(PLAN, controls)}",
        f"open dialog or overlay: {'yes' if dom.get('dialogs') or dom.get('overlay') else 'no'}",
        f"interactive controls on the page: {len(controls)}",
    ])  # fmt: skip
