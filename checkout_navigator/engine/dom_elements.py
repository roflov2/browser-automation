"""The page's actionable elements from the deterministic DOM scan: no model call.

Stagehand's observe() sends the page's whole accessibility tree to the model on every step; in the Phase 1 survey of
48 retail sites it was 78% of all tokens (8k per call on average, up to 56k on a heavy homepage). The scan
(`cdp_guard.JS_SCAN`) already lists every visible control with its text, label, value and state; this module turns
that list into the same `Action`s observe() returns (xpath selector, description, method), ranked by what usually
moves a purchase forward:

    open dialog / popup  >  empty form fields and unchosen options  >  forward buttons (add to cart, checkout,
    continue...)  >  product cards (a link with a price)  >  other buttons and links  >  header / nav  >  footer

The decision model then picks from this list, as it did from observe()'s. Nothing here names a site.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from stagehand._generated.models import Action

MAX_ELEMENTS = 40  # shown to the decision model; ~1k prompt tokens

TEXT_INPUT_TYPES = frozenset({"", "text", "email", "tel", "search", "number", "password", "url"})
# Buttons that move a purchase forward. The payment brake still stands behind every one of them.
FORWARD = re.compile(
    r"add\s+to\s+(?:cart|bag|basket|trolley)|\bcheck\s*out\b|checkout|continue|proceed|\bnext\b|guest|buy\s+now"
    r"|view\s+(?:your\s+|my\s+)?(?:cart|bag|basket|trolley)|review\s+(?:your\s+)?(?:cart|bag)"
    r"|go\s+to\s+(?:your\s+|my\s+)?(?:cart|bag|basket|checkout)|\bsave\b|confirm"
    r"|\bsubmit\b|\bsearch\b|\bselect\b|\bchoose\b|\bshop\s+now\b",
    re.IGNORECASE,
)
# A header cart that says it holds something ('1 items currently in your cart', 'Bag (2)'): the way on once an item is
# added, ranked as a forward button whatever region it sits in.
FULL_CART = re.compile(
    r"\b[1-9]\d*\s+items?\b.*\b(?:cart|bag|basket|trolley)\b|\b(?:cart|bag|basket|trolley)\b\W{0,3}\(?\s*[1-9]\d*\s*\)?\s*$",
    re.IGNORECASE,
)
# The page says an item went in ('✓ 1 Added to bag'): the header cart is then the way on even when its own label still
# reads '0 items currently in your cart' (a badge showed 3; the label never updated).
ADDED_TO_CART = re.compile(r"\badded\s+to\s+(?:your\s+)?(?:cart|bag|basket|trolley)\b", re.IGNORECASE)
# The page says the item is in: a bag panel's 'Added to your Bag', a mini-bag's "It's in the bag", or a message under a
# greyed-out add button ('You already have the maximum quantity of this item in your bag'). The scan reads it from the
# page's text (`added_to_cart`); a former add button that now reads 'Added' ('✓ ADDED') says the same.
ADDED_STATE = re.compile(
    r"\badded\s+to\s+(?:your\s+|my\s+|the\s+)?(?:shopping\s+)?(?:cart|bag|basket|trolley)\b"
    r"|\bit'?s\s+in\s+(?:the|your)\s+(?:bag|cart|basket|trolley)\b|\b(?:items?\s+)?successfully\s+added\b"
    r"|\bmaximum\s+quantity\b.{0,40}?\bin\s+your\s+(?:bag|cart|basket|trolley)\b",
    re.IGNORECASE,
)
ADDED_BUTTON = re.compile(r"^\W*added\b", re.IGNORECASE)
# The way from an added item to the bag: 'View your Bag', 'VIEW BAG', 'Checkout', 'Proceed to Checkout', 'Go to cart'.
CART_WAY = re.compile(
    r"^\W*(?:view\s+(?:your\s+|my\s+)?(?:shopping\s+)?(?:cart|bag|basket|trolley)"
    r"|(?:proceed\s+to\s+|go\s+to\s+|continue\s+to\s+)?(?:secure\s+)?check\s?out"
    r"|go\s+to\s+(?:your\s+|my\s+)?(?:shopping\s+)?(?:cart|bag|basket|trolley)|review\s+(?:your\s+)?(?:cart|bag|basket))\b",
    re.IGNORECASE,
)
NEWSLETTER_SCORE = -50  # a newsletter / loyalty sign-up band's field and button (the scan's `newsletter`)
CART_WAY_SCORE = 120  # above the open dialog: once the item is in, the bag is the way on, wherever its button sits
CART_NAME = re.compile(r"\b(?:cart|bag|basket|trolley)\b", re.IGNORECASE)
ADD_TO = re.compile(r"\badd(?:ed)?\s+to\b", re.IGNORECASE)
DISMISS = re.compile(r"accept|agree|allow|got\s+it|\bok\b|close|dismiss|no\s+thanks|not\s+now|maybe\s+later|reject",
                     re.IGNORECASE)  # fmt: skip
PRICE = re.compile(r"\$\s?\d")
PRICE_TEXT = re.compile(r"\$\s?[\d,]+(?:\.\d{2})?")
BACKWARD = re.compile(r"continue\s+shopping|keep\s+shopping|back\s+to\s+(?:shop|store|home)", re.IGNORECASE)
# Fields that are not the purchase's own: codes, gift cards, newsletters. Left empty.
SIDE_FIELD = re.compile(
    r"coupon|promo|voucher|discount|gift\s*card|newsletter|subscribe|referral|\bchat\b|ask\s+(?:me|us)|question|feedback",
    re.IGNORECASE,
)
# A listing page's filters ("TV Wall Brackets has 68 products", "Samsung (55)") and per-card toggles are not the
# product's own options (size, colour) or a form's choices.
FACET = re.compile(r"\bhas\s+\d+\s+(?:products?|items?|results?)\b|\(\d+\)\s*$|^\d+\s+(?:products?|items?)$",
                   re.IGNORECASE)  # fmt: skip
TOGGLE = re.compile(r"\bcompare\b|wish\s*list|favou?rite|\bsave\s+for\s+later\b", re.IGNORECASE)
MAX_OPTION_GROUP = 12  # more options than this in one group: a filter list, not a product's sizes
MAX_OPTION_GROUPS = 4  # more option groups than this on one page: a listing's filters, not a product's options
SEARCH = re.compile(r"search", re.IGNORECASE)


MACHINE_NAME = re.compile(r"^[\w.\[\]-]+$")  # 'firstName', 'shipping-postal-code', 'email': an attribute, not a label


def _label(control: dict[str, Any]) -> str:
    """The most human part of the scan's label ('aria-label | placeholder | name | autocomplete | title | <label>'):
    the first part that reads as words, else the first part."""
    parts = [p.strip() for p in str(control.get("label") or "").split(" | ") if p.strip()]
    worded = [p for p in parts if not MACHINE_NAME.match(p) or p[:1].isupper()]
    return (worded or parts or [""])[0]


PROMPT_VALUE = re.compile(r"^\s*(?:-+\s*)?(?:choose|select|please\s+(?:select|choose)|pick)\b", re.IGNORECASE)


def _value(control: dict[str, Any]) -> str:
    """The field's value; '' for a dropdown still on its prompt ('Choose city or suburb', 'Please select')."""
    value = str(control.get("value") or "")
    return "" if control.get("tag") == "select" and PROMPT_VALUE.search(value) else value


def _name(control: dict[str, Any]) -> str:
    """A field or dropdown by its label (a dropdown's text is all its options); anything else by its text."""
    if control.get("tag") in ("input", "select", "textarea"):
        return (_label(control) or str(control.get("option") or "") or str(control.get("text") or "")).strip()
    return (str(control.get("text") or "").strip() or _label(control) or str(control.get("option") or "")).strip()


def _method(control: dict[str, Any]) -> str:
    tag, kind = control.get("tag"), str(control.get("type") or "").lower()
    if tag == "textarea" or (tag == "input" and kind in TEXT_INPUT_TYPES):
        return "fill"
    if tag == "select":
        return "selectOptionFromDropdown"
    return "click"


def _kind(control: dict[str, Any]) -> str:
    tag, kind, role = control.get("tag"), str(control.get("type") or "").lower(), control.get("role") or ""
    if tag == "select":
        return "dropdown"
    if tag == "textarea" or (tag == "input" and kind in TEXT_INPUT_TYPES):
        return "search field" if kind == "search" or SEARCH.search(str(control.get("label") or "")) else "text field"
    if kind in ("checkbox", "radio") or role in ("checkbox", "radio"):
        return kind or role
    if control.get("choice"):
        return "option"
    if tag == "a" or role == "link":
        return "link"
    return role or "button"


def describe(control: dict[str, Any]) -> str:
    """'Email' text field (required, empty) | 'Add to bag' button | 'Size' option 'M' (in dialog)..."""
    name = " ".join(_name(control).split())[:90]
    kind = _kind(control)
    if control.get("choice") and control.get("group"):
        text = f"'{control['group']}' option '{control.get('option') or name}'"
    else:
        text = f"'{name}' {kind}"
    if card := " ".join(str(control.get("card") or "").split()):
        price = PRICE_TEXT.search(card)
        if name and (name in card or card.split(" $")[0] in name or PRICE_TEXT.fullmatch(card)):
            text += f" ({price.group(0)})" if price and price.group(0) not in name else ""  # its own card: the price
        else:
            text += f" for '{card[:70]}'"
    notes = []
    if kind in ("text field", "search field", "dropdown"):
        value = _value(control)
        notes.append(f"value '{value[:40]}'" if value else "empty")
        if control.get("required"):
            notes.append("required")
        if kind == "dropdown" and (options := [str(o) for o in control.get("options") or []][:8]):
            notes.append("options: " + ", ".join(f"'{o[:30]}'" for o in options))
    if control.get("choice") or kind in ("checkbox", "radio"):
        notes.append("selected" if control.get("checked") else "not selected")
    if control.get("error"):
        notes.append(f"error: {control['error']}")
    if control.get("cross_sell"):
        notes.append(f"in '{control['cross_sell']}': another product's option, not this one's")
    if where := _where(control):
        notes.append(where)
    return f"{text} ({', '.join(notes)})" if notes else text


def _where(control: dict[str, Any]) -> str:
    """The note on where a control sits: a sign-up band, the open dialog, the header or the footer; '' in the page."""
    if control.get("newsletter"):
        return "newsletter sign-up"
    if in_open_dialog(control):
        return "in the open dialog"
    return {"nav": "in the header / navigation", "footer": "in the footer"}.get(str(control.get("region") or ""), "")


def in_open_dialog(control: dict[str, Any]) -> bool:
    """In a dialog or popup that is on screen. A closed modal a page keeps parked off-screen (a newsletter sign-up
    still marked as a dialog) passes the size check but is not open: it gets no dialog boost and is not called one."""
    return bool((control.get("in_dialog") or control.get("in_popup")) and control.get("in_view", True))


def added_to_cart(dom: dict[str, Any]) -> str:
    """What says the item went into the cart ('Added to your Bag', '✓ ADDED'), '' if nothing does."""
    texts = [str(dom.get("added_to_cart") or ""), *(str(e) for e in dom.get("page_errors") or []),
             str(dom.get("overlay_text") or "")]  # fmt: skip
    for text in texts:
        if found := ADDED_STATE.search(text):
            return found.group(0)
    for control in dom.get("controls") or []:
        name = _name(control) if isinstance(control, dict) else ""
        if ADDED_BUTTON.search(name) or ADDED_TO_CART.search(name):
            return name.strip()[:60]
    return ""


def is_cart_way(control: dict[str, Any]) -> bool:
    """A usable control that leads from an added item to the bag or checkout."""
    name = " ".join(_name(control).split())
    return bool(CART_WAY.search(name)) and not ADD_TO.search(name) and not control.get("disabled")


def header_cart(dom: dict[str, Any]) -> dict[str, Any] | None:
    """The header's cart / bag control (an icon link, or a <span> with only an aria-label), or None."""
    return next((c for c in dom.get("controls") or [] if isinstance(c, dict) and c.get("region") == "nav"
                 and c.get("xpath") and CART_NAME.search(_name(c)) and not ADD_TO.search(_name(c))), None)  # fmt: skip


def cart_fallback_href(dom: dict[str, Any]) -> str | None:
    """Once the item is in and the page lists no way to the bag (only 'maximum quantity ... in your bag' under a
    greyed-out add button), the address of the page's cart link (the scan's `cart_href`). None otherwise."""
    if not added_to_cart(dom) or not dom.get("cart_href"):
        return None
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict)]
    if any(is_cart_way(c) and usable(c) for c in controls):
        return None
    return str(dom["cart_href"])


CART_PATH = re.compile(r"(?:^|/)(?:shopping[-_]?)?(?:cart|bag|basket|trolley)(?:/|\.\w+)?$", re.IGNORECASE)
CHECKOUT_NAME = re.compile(r"check\s*-?\s*out", re.IGNORECASE)


def checkout_fallback_href(dom: dict[str, Any], url: str) -> str | None:
    """On the cart page, when it lists no usable checkout control but links to its checkout (a link kept hidden, the
    scan's `checkout_href`), that address. None anywhere else."""
    href = str(dom.get("checkout_href") or "")
    if not href or href == url or not CART_PATH.search(urlparse(url).path):
        return None
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict)]
    if any(CHECKOUT_NAME.search(_name(c)) and usable(c) and not c.get("disabled") for c in controls):
        return None
    return href


def _base_score(control: dict[str, Any], name: str, kind: str) -> int:
    """What the control is: a side field or way back (20) ... an empty required field (92)."""
    if SIDE_FIELD.search(name) or BACKWARD.search(name):
        return 20
    if kind in ("text field", "dropdown"):
        # A form's empty fields before the button that submits it.
        value = _value(control)
        return 92 if control.get("required") and not value else 89 if not value else 35
    if kind == "search field":
        return 60
    if control.get("choice") or kind in ("checkbox", "radio"):
        option = f"{name} {control.get('option') or ''}"
        if TOGGLE.search(option) or FACET.search(option) or control.get("facet"):
            return 25
        return 35 if control.get("checked") else 75
    if FORWARD.search(name):
        return 85
    if kind == "link" and (PRICE.search(name) or control.get("card")):
        return 70  # a product card: its link carries the price, or sits in a box that shows one
    return 40


CROSS_SELL_PENALTY = 50  # a recommended product's size or add button, below the product's own controls


def _score(control: dict[str, Any]) -> int:
    """The base score, then where it is: the open dialog first, header / nav and footer last."""
    name, kind = _name(control), _kind(control)
    if control.get("cart_way"):
        return CART_WAY_SCORE + (3 if control.get("in_view") else 0)
    if control.get("newsletter"):
        return NEWSLETTER_SCORE  # a sign-up band: last, below the footer
    score = _base_score(control, name, kind)
    if in_open_dialog(control):
        # The open dialog comes first: its accept / close / checkout button, or its fields, before the page under it.
        score = max(score, 95) if FORWARD.search(name) or DISMISS.search(name) else score + 20
    if FULL_CART.search(name) or control.get("cart_after_add"):
        return max(score, 85) + (3 if control.get("in_view") else 0)
    region_penalty = {"nav": 30, "footer": 60}.get(str(control.get("region") or ""), 0) + (
        CROSS_SELL_PENALTY if control.get("cross_sell") else 0
    )
    return score - region_penalty + (3 if control.get("in_view") else 0) - (5 if control.get("in_carousel") else 0)


def usable(control: dict[str, Any]) -> bool:
    """Has an xpath (main document), a name, and is not a disabled button or an off-screen hidden copy."""
    if not control.get("xpath") or not _name(control):
        return False
    if control.get("disabled") and _method(control) == "click":
        return False
    # Hidden from the accessibility tree but on screen: a styled dropdown button laid over its native <select>
    # ('Choose city or suburb') is what a shopper clicks. Off screen, it is a closed modal's leftover.
    return not (control.get("a11y_hidden") and not control.get("in_popup") and not control.get("in_view"))


FRAME_HOLDS_PAGE = 6  # named controls in a frame, and fewer usable body controls beside it, that make the page the frame's


def frame_holds_page(dom: dict[str, Any]) -> bool:
    """The page's own controls are in a same-origin frame (a cart drawn in an <iframe> with no src: its items, 'Check out
    as a guest'), and the main document beside it offers few outside its header and footer. A frame control the scan
    gave a deep xpath ('.../iframe[1]/html[1]/body[1]/...') can be acted on; without one (inside a shadow root), a list
    built from the scan is only header and footer links."""
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict)]
    framed = sum(1 for c in controls if c.get("in_frame") and _name(c))
    body = sum(1 for c in controls if not c.get("region") and not c.get("in_frame") and usable(c))
    return framed >= FRAME_HOLDS_PAGE and body < FRAME_HOLDS_PAGE


# A product option drawn as a plain link or button: its text is the option ('8', '3XS') and only its own label names the
# group ('Size 8, available', 'Select colour Black'). Unmarked, it ranked as a generic link: 78th of 80 controls, below
# the 40 the model is shown, behind colour swatches, review filters and recommended products, so 'Add To Bag' answered
# 'Please select a size' for 30 steps.
VARIANT_LABEL = re.compile(
    r"^\s*(?:select\s+|choose\s+)?(?P<group>size|colou?r|fit|length|width|style)\s*[:\-]?\s+(?P<option>[^,;|]+)",
    re.IGNORECASE,
)
SELECTED_LABEL = re.compile(r"\b(?:selected|chosen|current)\b", re.IGNORECASE)
UNAVAILABLE_LABEL = re.compile(r"sold\s*out|unavailable|out\s+of\s+stock|not\s+available", re.IGNORECASE)


def _mark_variant_links(controls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of the controls, a link or button whose own label is '<group> <its text>' marked as that group's option
    (checked when the label says it is selected, unavailable when it says sold out)."""

    def marked(c: dict[str, Any]) -> dict[str, Any]:
        if c.get("choice") or _kind(c) not in ("link", "button"):
            return c
        text = " ".join(str(c.get("text") or "").split())
        label = VARIANT_LABEL.match(_label(c))
        if not text or len(text) > 20 or label is None or label.group("option").strip().lower() != text.lower():
            return c
        group = label.group("group").capitalize()
        state = _label(c)[label.end():]
        return {**c, "choice": True, "group": group, "option": text,
                "checked": bool(c.get("checked")) or bool(SELECTED_LABEL.search(state)),
                "unavailable": bool(c.get("unavailable")) or bool(UNAVAILABLE_LABEL.search(state))}  # fmt: skip

    return [marked(c) for c in controls]


def _mark_facets(controls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of the controls, the listing filters among the choices marked `facet`: every choice when the page shows
    more than MAX_OPTION_GROUPS groups of them, a group of more than MAX_OPTION_GROUP options, and a group's own header
    toggle (its option is the group's name)."""
    sizes: dict[str, int] = {}
    for c in controls:
        if c.get("choice") and c.get("group") and not c.get("in_dialog"):
            sizes[str(c["group"])] = sizes.get(str(c["group"]), 0) + 1
    listing = len(sizes) > MAX_OPTION_GROUPS

    def facet(c: dict[str, Any]) -> bool:
        group = str(c.get("group") or "")
        if not c.get("choice") or not group or c.get("in_dialog"):
            return False
        return listing or sizes.get(group, 0) > MAX_OPTION_GROUP or str(c.get("option") or "").strip() == group.strip()

    return [{**c, "facet": True} if facet(c) else c for c in controls]


def _letters(text: str) -> int:
    return sum(ch.isalpha() for ch in text)


IN_PAGE_HREF = re.compile(r"^\s*(?:#|javascript:|$)", re.IGNORECASE)


def _card_key(control: dict[str, Any]) -> str:
    """The card a link belongs to and where it goes; '' for a link that is not collapsed: in no card, or an in-page
    control (href '#', 'javascript:'), such as a Click & Collect / Delivery tab pair in a box that shows a price."""
    card = str(control.get("card_id") or control.get("card") or "") if _kind(control) == "link" else ""
    href = control.get("href")
    if not card or (href is not None and IN_PAGE_HREF.match(str(href))):
        return ""
    return f"{card}\n{href or ''}"


def _one_link_per_card(controls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A product card's price, rating, unit-price and badge links all lead to the same product: keep its link with the
    most letters (its title), which carries the price in its description. Only links to the same address are
    collapsed (Supercheap Auto: 'Click & Collect Free' kept and the 'Delivery' tab beside it dropped). Buttons and
    fields are all kept."""
    best: dict[str, dict[str, Any]] = {}
    for c in controls:
        key = _card_key(c)
        if key and (key not in best or _letters(_name(c)) > _letters(_name(best[key]))):
            best[key] = c
    keep = {id(c) for c in best.values()}
    return [c for c in controls if not _card_key(c) or id(c) in keep]


def _page_copy_first(controls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A button in a bar pinned to the screen (the scan's `pinned`) with the same name as an available button on the
    page itself is dropped: a sticky 'Add to cart' bar's copy fades out as the page scrolls to it, and was refused as
    greyed out while the page's own button worked, so the run went from product to product for 20 steps."""
    on_page = {_name(c).strip().lower() for c in controls
               if not c.get("pinned") and not c.get("unavailable") and _kind(c) == "button"}  # fmt: skip
    return [c for c in controls if not (c.get("pinned") and _kind(c) == "button" and _name(c).strip().lower() in on_page)]


def _mark_cart_after_add(controls: list[dict[str, Any]], added: bool = False) -> list[dict[str, Any]]:
    """Once a control or the page (`added`) says an item was added to the cart, the header's cart / bag controls are
    marked `cart_after_add` (ranked as a way forward, so the cap on the list keeps them: a header bag drawn as a
    <span aria-label='1 items currently in your cart'> was cut from every list after the add)."""
    if not added and not any(ADDED_TO_CART.search(_name(c)) for c in controls):
        return controls
    return [
        {**c, "cart_after_add": True}
        if c.get("region") == "nav" and CART_NAME.search(_name(c)) and not ADD_TO.search(_name(c)) else c
        for c in controls
    ]


def dom_actions(dom: dict[str, Any], limit: int = MAX_ELEMENTS) -> list[Action]:
    """The scan's controls as ranked observe()-style actions, at most `limit`, one per xpath."""
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict) and usable(c)]
    controls = _mark_cart_after_add(_page_copy_first(_one_link_per_card(_mark_facets(_mark_variant_links(controls)))),
                                    added=bool(added_to_cart(dom)))
    if added_to_cart(dom):
        controls = [{**c, "cart_way": True} if is_cart_way(c) else c for c in controls]
    ranked = sorted(enumerate(controls), key=lambda ic: (-_score(ic[1]), int(ic[1].get("y") or 0), ic[0]))
    seen: set[str] = set()
    actions = []
    for _, control in ranked:
        xpath = str(control["xpath"])
        if xpath in seen:
            continue
        seen.add(xpath)
        actions.append(Action(selector=f"xpath={xpath}", description=describe(control), method=_method(control),
                              arguments=[]))  # fmt: skip
        if len(actions) >= limit:
            break
    return actions
