"""Step 0: classify the landing page into an entry archetype and bind a strategy prompt for the rest of the run.

Sites differ less by what they sell than by the gate that stands between the landing page and payment: a variant
picker, a delivery address, a search form with dates, a ticket-tier stepper, or a plan / sign-in wall. One vision
call on the first screenshot picks one of five entry archetypes; its strategy text goes into every decision prompt
(`determine_next_step`) as a soft prior, and the decision prompt says the live page overrides it. The strategy is
never added to observe() or to the act() calls. Only CATALOG_RETAIL changes what observe() looks for
(`observe_instruction`): on a store its product cards are the way forward, so they are listed instead of left out
as deal tiles, and on a product page (`is_product_page`) its option pickers and buy button are listed instead.

If a cookie wall, age gate or similar covers the page, it is dismissed and the page classified once more, so the
archetype reflects the storefront rather than the overlay. Both checks are the DOM scan's, not the model's alone: the
overlay is dismissed only if the scan sees one too, and the page is re-classified only if the dismiss changed it. With
Azure or Together the classification is one direct call on the screenshot and the scan's counts (`landing_facts`), with
Step 0's own short system prompt and no accessibility snapshot. The scan also has the last word on stores: when it
shows priced product links and a cart, or buy buttons on several products, the run is CATALOG_RETAIL whatever the
model said, and also when the call failed or its answer was unusable (a refusal in another language, an empty
reason). A domain can pin its archetype in `site_hints.yaml` (`archetype: DATE_BOOKING`), which skips the model call.
A failed call on a page that does not show a store leaves the run with no strategy, so it uses the neutral
`GENERIC_STRATEGY` in classifier.py, which carries no archetype's plan.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from checkout_navigator.engine.cdp_guard import (
    BROWSER_ERRORS,
    OBSERVE_CTA,
    OBSERVE_INSTRUCTION,
    OBSERVE_LEAD,
    OBSERVE_LEAVE_OUT,
    OBSERVE_LIMIT,
    ActionRefused,
    ActOutcome,
    Observation,
    cdp_act,
    compute_dom_hash,
    scan_dom,
    settle,
    with_frame_retry,
)
from checkout_navigator.engine.landing_facts import page_facts, store_evidence

log = logging.getLogger(__name__)

OVERLAY_SETTLE_MS = 800
CLASSIFY_JPEG_QUALITY = 70
CLASSIFY_SCREENSHOT_TIMEOUT_S = 10.0
DISMISS_ERRORS: tuple[type[Exception], ...] = (ActionRefused, *BROWSER_ERRORS)
DISMISS_INSTRUCTION = (
    "Close the cookie banner, age gate, newsletter, promo, sign-up, join, coupon, perks or rewards popup, region "
    "selector or location popup that covers the page: click its 'Accept', 'Close', '×' / 'X', 'No thanks', 'Not now', "
    "'Maybe later' or 'Continue to site' control (for an age gate, the 'Yes, I am over 18' / 'Enter' button). Never "
    "click Subscribe, Sign up, Join, or a button that claims a coupon or reward such as 'Join & get my $10'"
)


class SiteArchetype(StrEnum):
    CATALOG_RETAIL = "CATALOG_RETAIL"
    LOCATION_DELIVERY = "LOCATION_DELIVERY"
    DATE_BOOKING = "DATE_BOOKING"
    EVENT_TICKETING = "EVENT_TICKETING"
    SUBSCRIPTION_OR_GATED = "SUBSCRIPTION_OR_GATED"


class LandingPageClassification(BaseModel):
    """The schema the vision call fills in. The reasoning comes first, so the answer follows from it; the archetypes
    are defined in `CLASSIFY_PROMPT`."""

    reasoning: str = Field(description="One short sentence, in English: what the page shows that decided it")
    archetype: SiteArchetype = Field(description="The ONE archetype, as defined in the prompt")
    has_blocking_overlay: bool = Field(
        description="True if a popup, cookie banner, age gate, bot check or interstitial covers or replaces the page"
    )


STRATEGIES: dict[SiteArchetype, str] = {
    SiteArchetype.CATALOG_RETAIL: (
        "STRATEGY (CATALOG_RETAIL): BROWSE FIRST. Open an in-stock, reasonably priced product by browsing: "
        "on a homepage or category page, product cards ARE the way forward, so open the cheapest product card in the "
        "observed elements. If none is listed, open a category or 'Shop now' link from the page body. Use the site "
        "search when the page shows neither, or when the steps below say browsing has not opened a product: type a "
        "short generic term (e.g. 'socks'), then press its Search button or Enter on the very next step. Prefer a "
        "product with its own 'Add to cart' over one you build or configure ('Customise', 'Build', processor / "
        "memory / storage choices); on a store whose cheapest items are configured devices, browse its accessories "
        "instead, and leave a configurator a promotion opened for a cheap accessory found by the site search. If a configurator is the only way, keep its defaults and choose one option in each group the page "
        "says is missing. On a store whose goods are made to order (printing, personalised items), never buy a paid "
        "design service ('design brief', 'hire a designer'): apply a ready-made template if one is offered, "
        "otherwise report the product as not purchasable as is. Avoid personalised, made-to-order and 'collect only' "
        "products, and age-restricted ones (knives, scissors, blades, lighters, aerosols, alcohol, tobacco, vapes): "
        "never tick an age declaration such as 'I'm 18 or over'; choose another product instead. Prefer one whose "
        "product page offers home delivery to the test postcode. Once a product page is open, that product is "
        "chosen: don't open other products, colours or 'similar' items, even cheaper ones. Before 'Add to cart', "
        "choose every option listed under 'Options not chosen yet' (size, colour, grind...), one per step; scroll "
        "down if the size picker isn't listed. Choose only available options: one that is greyed out, faded, crossed "
        "out or marked sold out cannot be chosen. If a required option has no available choice, the product is out "
        "of stock: go back and open a different product (the one exception to keeping the opened product). Never change an option shown under 'Already selected'. If a step says "
        "an option is still not selected, the page refused it: choose another option of that group (if none takes, "
        "another colour is the one exception to 'Already selected'), and never click 'Add to cart' while 'Options not "
        "chosen yet' lists a group. Then click "
        "'Buy now' or 'Add to cart'. If 'Add to cart' changed nothing (same URL, same cart count, an inline error), "
        "look for an unselected required option instead of clicking it again. After 'Add to cart' succeeds, go "
        "straight to the cart or checkout and proceed to guest checkout. If a cart or bag panel / drawer opened after "
        "'Add to cart', click its 'Checkout' (or 'View cart' / 'Review cart' / 'View bag') button. Never close the "
        "panel or decline its offers first: its add-on offers are optional and don't need answering. Click 'Add to cart' or 'Buy now' only on a product page, or on a product card's own button "
        "listed in the observed elements; never the header cart or bag icon."
    ),
    SiteArchetype.LOCATION_DELIVERY: (
        "STRATEGY (LOCATION_DELIVERY): Set the delivery address FIRST, before browsing or adding "
        "items: type %address% into the address / postcode field and pick the first matching suggestion. If there is a Delivery / Pickup toggle, choose Delivery; never "
        "choose click and collect or a pickup store. Then pick "
        "a store or item, add it, meet any minimum spend with the cheapest items, and choose the first available "
        "delivery time slot when asked before checkout."
    ),
    SiteArchetype.DATE_BOOKING: (
        "STRATEGY (DATE_BOOKING): MAIN FORM FIRST. There are no product pages to browse: the search form IS the "
        "way forward. Work "
        "through it in order: act on its first field that is still unfilled (an empty input, or a field showing a "
        "prompt such as 'Select dates' or 'Where to?'), and once every field shows a value, press its submit button "
        "('Search', 'Find', 'Search flights'...). Values already in the form are fine: keep them and use the test "
        "data only for empty fields. Until the form is submitted, do not click anything else. If a picker or popup "
        "has just closed and every field is filled, press the submit button again, even if you pressed it before: "
        "the earlier press may only have opened that picker. A date picker takes several steps: open it, click the "
        "depart / check-in date (move to the next month if it is not shown), click the return / check-out date if "
        "asked, then press its 'Done' / 'Confirm' button if it has one. After the search, pick the first / cheapest "
        "result and its base fare or room, skip every optional add-on, upsell and insurance screen ('Continue', 'No "
        "thanks', 'Continue without'), and fill the guest / passenger details to reach payment."
    ),
    SiteArchetype.EVENT_TICKETING: (
        "STRATEGY (EVENT_TICKETING): Open an upcoming event and click 'Find tickets' / 'Get tickets'. Choose 'Best "
        "available' or a standard ticket tier and set quantity 1 with its '+' stepper rather than clicking a seat "
        "map. Then advance through the delivery method (the free / e-ticket option) and the contact details to "
        "payment."
    ),
    SiteArchetype.SUBSCRIPTION_OR_GATED: (
        "STRATEGY (SUBSCRIPTION_OR_GATED): Select the starter / lowest-tier plan or the default box configuration, "
        "answering each required step with its default or cheapest choice. Expect an email or sign-in gate before "
        "payment: take a guest or email-only path where offered (type the test email); if only a sign-in or account "
        "creation remains, report it as blocked."
    ),
}

# observe() for a store: its product cards (deal tiles elsewhere) and category links come before the search
# box, since browsing is preferred over searching. A checkout form comes before the product cards, so that on a
# cart or checkout page the bag's line items (which look like product cards) do not crowd its fields out.
OBSERVE_RETAIL = (
    f"{OBSERVE_LEAD}"
    "Then, if the page shows a checkout, shipping, delivery or contact form, EVERY field of that form that is still "
    "empty, and its submit button. "
    "Then product cards or product links that show a name and a price (in grids, carousels, search results), up "
    "to 5, cheapest first; not the items already in the bag or cart. Then up to 3 category or 'Shop now' links in "
    "the page body. Then the site's search box "
    "and its submit button. "
    f"{OBSERVE_CTA}{OBSERVE_LEAVE_OUT}promotional banners. {OBSERVE_LIMIT}"
)

# observe() on a store's product page: the product is chosen, so its option pickers and buy button get the element
# budget, not the swatches, 'similar' carousels and other priced links around them.
OBSERVE_PRODUCT = (
    f"{OBSERVE_LEAD}"
    "Then every option group of this product that must be chosen before buying (size, colour, fit, quantity...), "
    "listing each group's options, the ones not yet chosen first, and saying in an option's description if it is "
    "greyed out, faded, crossed out or marked sold out / out of stock. Then its 'Add to cart' / 'Add to bag' / 'Buy now' "
    "button. Then, if a cart or bag panel is open, its 'Checkout' or 'View bag' button. Leave out other products: "
    "similar, related, recommended, 'picked for you' or recently-viewed items, and links to other colours that open "
    f"a different product page. {OBSERVE_LEAVE_OUT}promotional banners. {OBSERVE_LIMIT}"
)

# A product's own buy button ('Add to bag', 'Added to cart', 'Buy now'). "added" keeps a product page recognised
# after the add, while its bag panel is open.
ADD_TO_CART = re.compile(
    r"\badd(?:ed)?\s+to\s+(?:my\s+|your\s+|the\s+)?(?:shopping\s+)?(?:cart|bag|basket|trolley)\b|\bbuy\s+(?:it\s+)?now\b",
    re.IGNORECASE,
)
# A cart, bag or checkout page: whole path segments only, so a product slug such as 'tote-bag' does not count.
CART_PATH = re.compile(r"(?:^|/)(?:shopping[-_]?)?(?:cart|basket|bag|trolley)(?:[/?#.;]|$)|checkout", re.IGNORECASE)
# A grid with a buy button on every card is a category page, not a product page.
MAX_PRODUCT_BUY_BUTTONS = 2


def _is_buy_button(control: dict[str, Any]) -> bool:
    is_button = (
        control.get("tag") == "button"
        or control.get("role") == "button"
        or (control.get("tag") == "input" and str(control.get("type") or "").lower() in ("submit", "button"))
    )
    name = f"{control.get('text') or ''} {str(control.get('label') or '').split(' | ')[0]}"
    return is_button and not control.get("in_dialog") and bool(ADD_TO_CART.search(name))


def is_product_page(dom: dict[str, Any], url: str = "") -> bool:
    """True when the DOM scan shows one product's own buy button: one or two visible 'Add to cart' / 'Buy now'
    buttons outside any dialog (disabled ones count), on a page whose URL path is not a cart or checkout."""
    path = urlsplit(url or str(dom.get("url") or "")).path
    if CART_PATH.search(path):
        return False
    buttons = [c for c in dom.get("controls") or [] if isinstance(c, dict) and _is_buy_button(c)]
    return 1 <= len(buttons) <= MAX_PRODUCT_BUY_BUTTONS


# The decision prompt's IGNORE list leaves out deal tiles for every archetype but CATALOG_RETAIL, whose product
# cards look just like them.
IGNORE_DEAL_TILES = "deal or destination tiles and their prices, 'from $X' offers, "


def observe_instruction(archetype: SiteArchetype | None, dom: dict[str, Any] | None = None) -> str:
    """The observe() instruction for the run's archetype (its profile's `observe`) and the current page (`dom` is a
    fresh `scan_dom`, or None): a store's product page gets `OBSERVE_PRODUCT`. No archetype: the default."""
    if archetype is None:
        return OBSERVE_INSTRUCTION
    return ARCHETYPE_PROFILES[archetype].observe(dom)


# ---------------------------------------------------------------------------
# Archetype profiles: what differs by site type, as data
# ---------------------------------------------------------------------------
# A checkout form looks the same whatever led to it, so form, address and payment handling are the engine's, for
# every archetype. A profile only says how to reach the form: the strategy text, what observe() looks for, the stages
# expected on the way (stages.py names them), how many steps each may take, and the hint given once a stage has taken
# longer ({n} is the steps spent there so far).
FORM_FALLBACK = (
    "This form has taken {n} steps: fix what 'Field errors' lists, fill the fields still empty, then press its "
    "submit button once."
)


@dataclass(frozen=True)
class ArchetypeProfile:
    strategy: str  # the decision prompt's STRATEGY text
    observe: Callable[[dict[str, Any] | None], str]  # the observe() instruction for a page (its fresh scan, or None)
    stages: tuple[str, ...]  # the funnel expected before the payment wall
    stage_budget: Mapping[str, int] = field(default_factory=dict)  # stage -> steps allowed before its fallback
    fallbacks: Mapping[str, str] = field(default_factory=dict)  # stage -> hint once the budget is spent

    def fallback(self, stage: str, steps: int) -> str:
        """The hint for `steps` spent in `stage`: '' while within the stage's budget (or with none)."""
        budget = self.stage_budget.get(stage)
        if budget is None or steps <= budget or stage not in self.fallbacks:
            return ""
        return self.fallbacks[stage].format(n=steps)


def _retail_observe(dom: dict[str, Any] | None) -> str:
    return OBSERVE_PRODUCT if dom and is_product_page(dom) else OBSERVE_RETAIL


def _default_observe(_dom: dict[str, Any] | None) -> str:
    return OBSERVE_INSTRUCTION


ARCHETYPE_PROFILES: dict[SiteArchetype, ArchetypeProfile] = {
    SiteArchetype.CATALOG_RETAIL: ArchetypeProfile(
        strategy=STRATEGIES[SiteArchetype.CATALOG_RETAIL],
        observe=_retail_observe,
        stages=("browse", "product", "cart", "form", "address"),
        stage_budget={"browse": 6, "product": 6, "cart": 4, "form": 10},
        fallbacks={
            "browse": "Browsing has not opened a product page in {n} steps: use the site search now. Type a short "
            "generic term (e.g. 'socks') into the search box, then press its Search button or Enter.",
            "product": "This product page has taken {n} steps: choose the options still unchosen, then 'Add to cart'. "
            "If every option is unavailable, go back and open a different product.",
            "cart": "The cart has taken {n} steps: click its 'Checkout' / 'Proceed to checkout' button and continue "
            "as a guest.",
            "form": FORM_FALLBACK,
        },
    ),
    SiteArchetype.LOCATION_DELIVERY: ArchetypeProfile(
        strategy=STRATEGIES[SiteArchetype.LOCATION_DELIVERY],
        observe=_default_observe,
        stages=("browse", "product", "cart", "form", "address"),
        stage_budget={"browse": 10, "form": 10},
        fallbacks={
            "browse": "Choosing a store or item has taken {n} steps: open the first store or item listed and add the "
            "cheapest item to the order.",
            "form": FORM_FALLBACK,
        },
    ),
    SiteArchetype.DATE_BOOKING: ArchetypeProfile(
        strategy=STRATEGIES[SiteArchetype.DATE_BOOKING],
        observe=_default_observe,
        stages=("browse", "form"),
        stage_budget={"browse": 14, "form": 12},
        fallbacks={
            "browse": "The search and its results have taken {n} steps: if every search field shows a value, press "
            "the search button; on a results page, select the first result and its base fare, and decline extras.",
            "form": FORM_FALLBACK,
        },
    ),
    SiteArchetype.EVENT_TICKETING: ArchetypeProfile(
        strategy=STRATEGIES[SiteArchetype.EVENT_TICKETING],
        observe=_default_observe,
        stages=("browse", "cart", "form"),
        stage_budget={"browse": 8, "form": 10},
        fallbacks={
            "browse": "Finding tickets has taken {n} steps: open the first upcoming event listed and click its "
            "'Find tickets' / 'Get tickets' button.",
            "form": FORM_FALLBACK,
        },
    ),
    SiteArchetype.SUBSCRIPTION_OR_GATED: ArchetypeProfile(
        strategy=STRATEGIES[SiteArchetype.SUBSCRIPTION_OR_GATED],
        observe=_default_observe,
        stages=("browse", "form"),
        stage_budget={"browse": 8, "form": 10},
        fallbacks={
            "browse": "Choosing a plan has taken {n} steps: select the first or cheapest plan shown with its default "
            "options and continue.",
            "form": FORM_FALLBACK,
        },
    ),
}
# The strategy text alone, by archetype (what Step 0 bound before profiles).
ARCHETYPE_INSTRUCTIONS: dict[SiteArchetype, str] = {a: p.strategy for a, p in ARCHETYPE_PROFILES.items()}


def ignore_clause(archetype: SiteArchetype | None) -> str:
    """The archetype's extra IGNORE items for the decision prompt (none for CATALOG_RETAIL)."""
    return "" if archetype == SiteArchetype.CATALOG_RETAIL else IGNORE_DEAL_TILES


# Step 0's own short system prompt: the navigator's (SYSTEM_PROMPT, about driving a checkout) is not sent with it.
CLASSIFY_SYSTEM = (
    "You classify the landing page of an online shop by how a shopper gets from it to buying something. "
    "Look at the screenshot and decide; answer in English, in the JSON schema given."
)
# Tuned offline on 48 Australian retail sites and 13 non-retail controls, three runs each (183/183 right; the
# previous prompt got 16 of 43). What made the difference: the definitions in the prompt, the list of things that do
# NOT change the archetype (popups, sign-in links, store selectors, interstitials), and the scan's counts.
CLASSIFY_PROMPT = """Archetypes (pick ONE):
- CATALOG_RETAIL: a store that sells products: product cards or tiles with prices, category menus (Women, \
Electronics, Garden...), 'Shop now' banners, a search box and a cart / bag icon. Department stores, fashion, \
electronics, hardware, beauty, books, marketplaces, print shops and grocery stores that show products are all \
CATALOG_RETAIL.
- LOCATION_DELIVERY: the page's main task is entering an address or postcode before anything is shown: 'Enter your \
address', 'Find food near you', a Delivery / Pickup choice for a restaurant or meal service, a store finder as the \
main content.
- DATE_BOOKING: a travel or booking search form is the main content: origin / destination, check-in / check-out or \
travel dates, passenger or guest counts, 'Search flights / hotels / cars'.
- EVENT_TICKETING: events are the product: concerts, sport, shows with venues and dates, 'Get tickets', 'Find tickets'.
- SUBSCRIPTION_OR_GATED: the product is a plan or recurring box: plan / pricing tiers, 'Start free trial', 'Get \
started' plan builders, meal-kit or streaming plans; or the whole page is a sign-in / members-only wall with nothing \
for sale behind it.

These do NOT change the archetype: a cookie banner, newsletter or promo popup, a postcode / store selector popup on a \
store, a 'Sign in' link, a 'continue shopping' interstitial, a members' rewards banner, gift cards, a homepage hero \
with no products yet. A store selling products stays CATALOG_RETAIL even if it also offers delivery to an address, \
afterpay, gift cards or a loyalty club.
If the page is a bot check, 'verification required', 'server busy', access-denied, error or 'continue shopping' \
interstitial, or is blank or still loading, it shows nothing about the shop: judge by the site the URL names and by \
the HTML counts, and set has_blocking_overlay to true.

URL: {url}

What the page's HTML contains (counted by a script, reliable even where the screenshot is covered or still loading):
{facts}"""
# An answer whose reasoning is not English words (a refusal in another language, '...') is not a classification.
MIN_REASONING_LETTERS = 12
MIN_ASCII_SHARE = 0.8


def unusable(reasoning: str) -> bool:
    """True when the model's reasoning is empty, a placeholder, or mostly not in the Latin alphabet."""
    letters = [ch for ch in reasoning if ch.isalpha()]
    return len(letters) < MIN_REASONING_LETTERS or sum(ch.isascii() for ch in letters) / len(letters) < MIN_ASCII_SHARE


@dataclass(frozen=True)
class EntryClassification:
    """The archetype the run is bound to (None when Step 0 failed) and the strategy text that goes with it."""

    archetype: SiteArchetype | None
    reasoning: str = ""
    source: str = "model"  # model | page_check (the scan overrode or stood in for the model) | site_hints | failed

    @property
    def profile(self) -> ArchetypeProfile | None:
        return ARCHETYPE_PROFILES[self.archetype] if self.archetype is not None else None

    @property
    def strategy(self) -> str:
        return self.profile.strategy if self.profile is not None else ""


def pinned_archetype(hints: dict[str, Any]) -> SiteArchetype | None:
    """An `archetype:` set for this domain in `site_hints.yaml`, if it names a valid archetype."""
    value = str(hints.get("archetype") or "").strip().upper()
    if not value:
        return None
    try:
        return SiteArchetype(value)
    except ValueError:
        log.warning("site_hints archetype %r is not one of %s; classifying instead", value,
                    ", ".join(a.value for a in SiteArchetype))  # fmt: skip
        return None


def classify_prompt(url: str, dom: dict[str, Any]) -> str:
    return CLASSIFY_PROMPT.format(url=url, facts=page_facts(dom))


async def classify_entry(
    stagehand: Any, url: str, dom: dict[str, Any], timeout_ms: int = 90_000
) -> LandingPageClassification:
    """One structured extract() call with the viewport screenshot attached (and Stagehand's accessibility snapshot)."""
    result = await with_frame_retry(
        lambda: stagehand.extract(
            classify_prompt(url, dom), LandingPageClassification, screenshot=True, timeout=timeout_ms
        ),
        "classify landing page",
    )
    classification: LandingPageClassification = result.data
    return classification


async def classify_screenshot(
    page: Any, llm: Any, url: str, dom: dict[str, Any], timeout_ms: int
) -> LandingPageClassification:
    """One direct call on the viewport screenshot and the scan's counts, with Step 0's own short system prompt:
    Stagehand's accessibility snapshot (~30k tokens on a heavy homepage) is not sent. The JPEG goes at
    `detail: "low"`."""
    shot = await asyncio.wait_for(
        page.screenshot(type="jpeg", quality=CLASSIFY_JPEG_QUALITY), CLASSIFY_SCREENSHOT_TIMEOUT_S
    )
    image = f"data:image/jpeg;base64,{base64.b64encode(shot).decode('ascii')}"
    user = [
        {"type": "text", "text": classify_prompt(url, dom)},
        {"type": "image_url", "image_url": {"url": image, "detail": "low"}},
    ]
    classification: LandingPageClassification = await asyncio.wait_for(
        llm.structured(CLASSIFY_SYSTEM, user, LandingPageClassification, "landing_page"), timeout_ms / 1000
    )
    return classification


async def _classify(
    stagehand: Any, page: Any, url: str, dom: dict[str, Any], timeout_ms: int, llm: Any
) -> LandingPageClassification:
    """The direct call when there is an AzureLLM (Azure or Together), else Stagehand's extract(). An answer whose
    reasoning is not usable English raises ValueError, so it is treated as a failed call."""
    if llm is not None:
        answer = await classify_screenshot(page, llm, url, dom, timeout_ms)
    else:
        answer = await classify_entry(stagehand, url, dom, timeout_ms)
    if unusable(answer.reasoning):
        raise ValueError(f"unusable classification ({answer.archetype.value}, reasoning {answer.reasoning[:60]!r})")
    return answer


async def _dismiss(stagehand: Any, page: Any, hints: dict[str, Any], timeout_ms: int) -> ActOutcome | None:
    """One safety-checked act() to clear the overlay; a failure just leaves it for the loop to handle (None)."""
    try:
        return await cdp_act(stagehand, page, DISMISS_INSTRUCTION, hints=hints, timeout_ms=timeout_ms)
    except DISMISS_ERRORS as error:
        log.info("  Step 0: could not dismiss the overlay (%s)", str(error)[:120])
        return None


def overlay_seen(dom: dict[str, Any]) -> bool:
    """The DOM scan's own view: a visible dialog, or a popup / modal / cookie / consent element of some size."""
    return bool(dom.get("overlay")) or int(dom.get("dialogs") or 0) > 0


async def _clear_overlay(
    stagehand: Any, page: Any, before: dict[str, Any], hints: dict[str, Any], timeout_ms: int
) -> bool:
    """Dismiss the overlay the model reported, if the DOM scan (`before`, the page as classified) sees one too. True
    only if the dismiss changed the page (its DOM hash), i.e. a second classification could see something new."""
    if not overlay_seen(before):
        log.info("  Step 0: the model reported an overlay, but the DOM scan shows none (dialogs=0, overlay=False); "
                 "not dismissing")  # fmt: skip
        return False
    outcome = await _dismiss(stagehand, page, hints, timeout_ms)
    if outcome is None or not outcome.success:
        return False
    await settle(page, OVERLAY_SETTLE_MS)
    after = await scan_dom(page)
    if compute_dom_hash(Observation(dom=after)) == compute_dom_hash(Observation(dom=before)):
        log.info("  Step 0: dismissing changed nothing on the page; keeping the first classification")
        return False
    return True


def _checked(answer: LandingPageClassification, dom: dict[str, Any], url: str) -> EntryClassification:
    """The model's archetype, unless the scan shows a store and the model said otherwise: then CATALOG_RETAIL."""
    kind = answer.archetype
    if kind != SiteArchetype.CATALOG_RETAIL and store_evidence(dom):
        log.info("Step 0: %s | model said %s (%s); the page shows a store (priced product links and a cart, or buy "
                 "buttons): CATALOG_RETAIL", url, kind.value, answer.reasoning)  # fmt: skip
        return EntryClassification(SiteArchetype.CATALOG_RETAIL, f"page shows a store; model said {kind.value}: "
                                   f"{answer.reasoning}", source="page_check")  # fmt: skip
    log.info("Step 0: %s | archetype %s | %s", url, kind.value, answer.reasoning)
    return EntryClassification(kind, answer.reasoning)


def _failed(error: Exception, dom: dict[str, Any], url: str) -> EntryClassification:
    """No usable answer: CATALOG_RETAIL if the scan shows a store, else no archetype (the neutral strategy)."""
    if store_evidence(dom):
        log.warning("Step 0: %s | classification failed (%s); the page shows a store: CATALOG_RETAIL", url,
                    str(error)[:160])  # fmt: skip
        return EntryClassification(SiteArchetype.CATALOG_RETAIL, "classification failed; page shows a store",
                                   source="page_check")  # fmt: skip
    log.warning("Step 0: %s | classification failed (%s); no strategy bound", url, str(error)[:160])
    return EntryClassification(None, f"classification failed: {str(error)[:120]}", source="failed")


async def classify_landing(
    stagehand: Any,
    page: Any,
    url: str,
    hints: dict[str, Any] | None = None,
    timeout_ms: int = 90_000,
    llm: Any = None,
) -> EntryClassification:
    """Step 0: classify the landing page, clearing one blocking overlay and re-classifying if one hides it.

    The overlay is dismissed only when the model reports one AND the DOM scan sees one, and the page is classified
    again only when the dismiss changed the page. The scan's counts go into the prompt, and a scan that shows a store
    overrides any other answer (or a failed call) with CATALOG_RETAIL.
    """
    hints = hints or {}
    if (pinned := pinned_archetype(hints)) is not None:
        log.info("Step 0: %s | archetype %s (pinned in site_hints.yaml)", url, pinned.value)
        return EntryClassification(pinned, "pinned in site_hints.yaml", source="site_hints")
    dom = await scan_dom(page)
    try:
        first = await _classify(stagehand, page, url, dom, timeout_ms, llm)
        if first.has_blocking_overlay:
            log.info("Step 0: %s overlay reported (%s)", first.archetype.value, first.reasoning)
            if await _clear_overlay(stagehand, page, dom, hints, timeout_ms):
                log.info("Step 0: overlay dismissed; classifying again")
                dom = await scan_dom(page)
                first = await _classify(stagehand, page, url, dom, timeout_ms, llm)
    except Exception as error:  # noqa: BLE001 - Step 0 is a prior; the loop runs without it
        return _failed(error, dom, url)
    return _checked(first, dom, url)
