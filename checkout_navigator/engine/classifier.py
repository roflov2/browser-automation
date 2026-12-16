"""The loop's two questions: "Are we at checkout?" and "What must we do to get there?".

`is_at_checkout` is deterministic (no model call): it reads payment-processor iframes, card fields and final-payment
buttons from the page and from the observed elements. `determine_next_step` makes ONE structured model call that
returns the exact atomic instruction (and, when it can, the index of the observed element to act on, so `cdp_act`
needs no second model call). With Azure that call is made directly, without Stagehand's accessibility snapshot.
There are no helper routes: the model decides every click, keystroke and selection.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from checkout_navigator.config import CHOSEN_PERSONA_FIELDS, SYSTEM_PROMPT
from checkout_navigator.engine.archetype import ADD_TO_CART, CART_PATH, SiteArchetype, ignore_clause, is_product_page
from checkout_navigator.engine.cdp_guard import (
    DESCRIBE_LIMIT,
    OWN_NAME,
    Observation,
    SelfExplainedRefusal,
    cross_origin_frame_fields,
    final_purchase_match,
    safe_evaluate,
    with_frame_retry,
)
from checkout_navigator.engine.dom_elements import (
    ADDED_BUTTON,
    PROMPT_VALUE,
    added_to_cart,
    frame_holds_page,
    is_cart_way,
)
from checkout_navigator.engine.vision import STEP_IMAGE_NOTE, image_part

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Are we at checkout?
# ---------------------------------------------------------------------------
PAYMENT_PROCESSORS = re.compile(
    r"stripe\.com|stripe\.network|paypal\.com|paypalobjects\.com|adyen|braintree|afterpay|klarna|checkout\.com"
    r"|squareup\.com|square\.site|zip\.co|eway\.com\.au|cybersource|worldpay|securepay|paymentexpress|windcave"
    r"|__privateStripeFrame",
    re.IGNORECASE,
)
PAYMENT_ACTION = re.compile(
    r"\bplace\s*(my\s*|your\s*)?order\b|\bpay\s*now\b|\bcomplete\s*(my\s*)?purchase\b|\bpay\s*with\s*card\b"
    r"|\bsubmit\s*payment\b|\bconfirm\s*(and|&)\s*pay\b|\buse\s+this\s+payment\s+method\b"
    r"|\bconfirm\s*(?:my\s*|your\s*|the\s*)?order\b(?!\s*(?:details|summary|information|below)\b)"
    # 'Pay $42.49', but not an instalment offer on a product page ('or pay $5.31 per fortnight', 'pay $10 x 4'), nor a
    # product card's promo ('Don't Pay $499').
    r"|(?<!n't )(?<!n’t )(?<!not )\bpay\s*\$\s*[\d.,]++"
    r"(?!\s*(?:/|per\b|a\s+(?:week|fortnight|month)|weekly|fortnightly|monthly|x\s*\d"
    r"|in\s+\d|over\b|for\s+\d|instal|interest|today\b))",
    re.IGNORECASE,
)
PAY_AMOUNT = re.compile(r"^pay\s*\$")
# A payment action is a button: the payment wall's own submit. Links and text ('Learn more about paying later') are not.
BUTTON_ROLES = ("button",)
# One frame holding card number, expiry and CVC together (Stripe's Payment Element: 'Secure payment input frame').
PAYMENT_INPUT_FRAME = re.compile(r"\bpayment\s+input\b", re.IGNORECASE)
# Which kind of card field a label names, so card number + expiry + CVV count as three signals, not one each time.
CARD_KINDS = (
    ("card_number", re.compile(r"card\s*number|card\s*no\b|cc-number|cardnumber", re.IGNORECASE)),
    ("expiry", re.compile(r"expir(y|ation)|cc-exp|\bmm\s*/\s*yy\b", re.IGNORECASE)),
    ("cvv", re.compile(r"\bcvv\b|\bcvc\b|\bcsc\b|cc-csc|security\s*code", re.IGNORECASE)),
    ("billing_postcode", re.compile(r"billing\s*(post\s*code|postal|zip)", re.IGNORECASE)),
)


# A payment-method chooser: a heading that is just 'Payment method' / 'Payment' / 'Payment details', and the kinds of
# payment it offers ('Add a credit or debit card', 'Add your Afterpay account', 'Add PayTo'...). Two or more kinds under
# such a heading are one input signal; a product page's 'pay with Zip' line has no such heading.
# 'Select your payment:' too (a checkout's open '5. PAYMENT METHODS' step). JS_SCAN's PAY_HEAD is the same pattern.
PAYMENT_HEADING = re.compile(
    r"^\s*(?:\d+\.?\s*)?(?:(?:select|choose)\s+(?:(?:your|a)\s+)?|your\s+)?(?:secure\s+)?payment"
    r"(?:\s+(?:method|methods|details|information|options?))?\s*:?\s*$",
    re.IGNORECASE,
)
PAYMENT_KINDS_FOR_WALL = 3
PAYMENT_OPTION_KINDS = (
    # A card processor's name is the card tile ('BrainTree (show, default-braintree)'), also run into class words.
    ("card", re.compile(r"(?:credit|debit)\s*(?:or\s+(?:credit|debit)\s*)?card|add\s+a\s+card|new\s+card"
                        r"|(?<!paypal)(?<!payin4)braintree|\bstripe\b|adyen|cybersource|checkout\.?com", re.IGNORECASE)),
    ("paypal", re.compile(r"pay\s*pal", re.IGNORECASE)),
    ("instalments", re.compile(r"\bpay\s*in\s*(?:4|four)\b|payin4", re.IGNORECASE)),
    ("afterpay", re.compile(r"after\s*pay|clearpay", re.IGNORECASE)),
    # Under a payment heading a bare 'Zip' (an option's whole label, a logo's alt, a class word) is the instalment
    # service; a field's 'Zip code' / 'Postcode / Zip' is not.
    ("zip", re.compile(r"\bzip\s*(?:pay|money|account)\b|your\s+zip\b|^\W*zip\b(?!\s*(?:code|/|-?\s*postal))"
                       r"|\(zip[,)]|zippay", re.IGNORECASE)),
    ("payto", re.compile(r"\bpay\s*to\b(?!\s+(?:the|your|a)\b)", re.IGNORECASE)),
    ("wallet", re.compile(r"apple\s*pay|google\s*pay|g\s*pay\b", re.IGNORECASE)),
    ("klarna", re.compile(r"klarna|humm\b|latitude\b", re.IGNORECASE)),
    ("bank", re.compile(r"bank\s+(?:transfer|account)|direct\s+debit|poli\b", re.IGNORECASE)),
)


def payment_options(dom: dict[str, Any]) -> set[str]:
    """The kinds of payment a payment-method chooser offers, or an empty set on a page with no such heading. With no
    heading, a checkout progress indicator (which names the payment step) and three or more kinds among the page's own
    tiles (not the header's or footer's) count too: a numbered '3. PAYMENT' section's tiles named only by class words
    ('Pay Now (PayPalBrainTree, show)')."""
    headings = [str(h) for h in dom.get("headings") or []]
    section = str(dom.get("payment_section") or "")  # the block under a styled payment heading (scan_dom)
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict)]
    if not section and not any(PAYMENT_HEADING.search(h) for h in headings):
        if not dom.get("checkout_progress"):
            return set()
        tiles = [str(c.get(k) or "") for c in controls if not c.get("region") for k in ("label", "text", "option")]
        kinds = {kind for kind, pattern in PAYMENT_OPTION_KINDS if any(pattern.search(t) for t in tiles)}
        return kinds if len(kinds) >= PAYMENT_KINDS_FOR_WALL else set()
    # Each of a control's label, text and option on its own, so an option that is just 'Zip' reads as one.
    texts = [str(c.get(k) or "") for c in controls for k in ("label", "text", "option")]
    texts.append(section)
    texts += [str(logo) for logo in dom.get("payment_logos") or []]  # logo-only tiles in a payment block (scan_dom)
    return {kind for kind, pattern in PAYMENT_OPTION_KINDS if any(pattern.search(t) for t in texts)}


@dataclass(frozen=True)
class CheckoutSignals:
    processor_iframes: tuple[str, ...]
    input_signals: tuple[str, ...]
    action_signals: tuple[str, ...]

    @property
    def at_checkout(self) -> bool:
        """A payment-processor iframe beside a payment button, or two or more input/action signals."""
        if self.processor_iframes and self.action_signals:
            return True
        return len(self.input_signals) + len(self.action_signals) >= 2

    def summary(self) -> str:
        return (
            f"iframes={list(self.processor_iframes)} inputs={list(self.input_signals)} "
            f"actions={list(self.action_signals)}"
        )


# Fresh read of every shown frame's src/name/title (they are readable from the parent across origins) and of any
# frame nested inside a same-origin frame. Not a hidden one: a checkout's login step kept the payment step's Adyen card
# frames loaded inside a display:none block, and their titles ('Iframe for card number') ended two runs as DONE.
JS_FRAMES = r"""(() => {
    const out = [];
    const shown = f => {
        const r = f.getBoundingClientRect();
        if (r.width < 2 || r.height < 2) return false;
        const st = f.ownerDocument.defaultView.getComputedStyle(f);
        return st.visibility !== 'hidden' && st.display !== 'none';
    };
    const walk = (doc, depth) => {
        for (const f of doc.querySelectorAll('iframe, frame')) {
            if (!shown(f)) continue;
            out.push([f.src || f.getAttribute('src') || '', f.name || '', f.title || ''].join(' '));
            if (depth < 3) { try { if (f.contentDocument) walk(f.contentDocument, depth + 1); } catch (e) {} }
        }
    };
    walk(document, 0);
    return out;
})()"""


# A card that does not pay: a gift card, voucher, loyalty or membership number (and its PIN) is not a payment card.
NOT_PAYMENT_CARD = re.compile(
    r"gift|voucher|loyalty|member(?:ship)?|rewards?|club\b|promo", re.IGNORECASE
)


def _card_kinds(text: str) -> set[str]:
    if NOT_PAYMENT_CARD.search(text):
        return set()
    return {name for name, pattern in CARD_KINDS if pattern.search(text)}


# A button or link that moves on TO the payment step: while one can be pressed, the payment step is not open yet.
TO_PAYMENT = re.compile(
    r"^\W*(?:continue|proceed|go)\s+to\s+(?:the\s+)?pay(?:ment)?\b|\bcontinue\s+to\s+pay(?:ment)?\s+"
    r"(?:details|method|options)\b|^\W*next\s*:?\s*payment\b",
    re.IGNORECASE,
)
# The contact and delivery fields a checkout step asks for before payment.
CONTACT_FIELD = re.compile(
    r"first\s*name|last\s*name|surname|full\s*name|e-?mail|phone|mobile|address|street|suburb|post\s*code"
    r"|postal|\bcity\b",
    re.IGNORECASE,
)
PHONE_FIELD = re.compile(r"phone|mobile", re.IGNORECASE)
STARRED = re.compile(r"\*\s*$")


def _moves_to_payment(dom: dict[str, Any]) -> bool:
    """A usable 'Continue to payment' button or link is on the page."""
    return any(
        isinstance(c, dict) and not c.get("disabled") and not c.get("unavailable")
        and c.get("tag") in ("button", "a", "input") and c.get("region") not in ("nav", "footer")
        and any(TO_PAYMENT.search(str(c.get(k) or "")) for k in ("text", "label"))
        and (c.get("tag") != "input" or str(c.get("type") or "").lower() in ("submit", "button"))
        for c in dom.get("controls") or []
    )  # fmt: skip


def _unfinished(dom: dict[str, Any]) -> bool:
    """A field the step still needs is empty: a required one (by attribute, or a label ending in '*'), or a contact /
    address field with no required mark. A phone field alone does not count: it is often optional."""
    contact: list[str] = []
    for c in dom.get("controls") or []:
        if not isinstance(c, dict) or c.get("tag") not in ("input", "select", "textarea") or c.get("disabled"):
            continue
        if str(c.get("type") or "").lower() in TEXT_FIELD_SKIP_TYPES or c.get("region") or c.get("newsletter"):
            continue
        if str(c.get("value") or "").strip():
            continue
        label = str(c.get("label") or "").strip()
        if _card_kinds(label):
            continue  # an empty card field is the payment step itself
        if c.get("required") or STARRED.search(label):
            return True
        if CONTACT_FIELD.search(label):
            contact.append(label)
    return any(not PHONE_FIELD.search(label) for label in contact)


def _is_payment_button(control: dict[str, Any]) -> bool:
    """A button or submit input: what a payment wall's 'Place order' / 'Pay now' is (not a link, not text)."""
    return (control.get("tag") == "button" or control.get("role") in BUTTON_ROLES
            or str(control.get("type") or "").lower() in ("submit", "button"))  # fmt: skip


# A payment action is a button that can be pressed. Not a disabled one: a guest-details step's 'CONFIRM & PAY' is a
# <button disabled> until the form is done. Not a choice: a 'Pay Now | Instalments' radio toggle says when to pay.
# Both ended a run as DONE on an empty details form. A choice in the element list reads "'Group' option 'Pay Now'" or
# "'Pay Now' radio".
CHOICE_HEAD = re.compile(r"'\s+(?:option|radio|checkbox)\b")

# A guest-checkout choice ('Continue as guest', 'Checkout as guest', 'Guest checkout'): the step before the payment one.
GUEST_CHECKOUT = re.compile(
    r"^\W*(?:(?:continue|check\s?out|proceed|shop|buy)\s+as\s+(?:a\s+)?guest|guest\s+check\s?out)\b", re.IGNORECASE
)


def _offers_guest_checkout(dom: dict[str, Any]) -> bool:
    """The page still asks whether to go on as a guest: a usable 'Continue as guest' button or link."""
    return any(
        isinstance(c, dict) and not c.get("disabled") and not c.get("unavailable")
        and any(GUEST_CHECKOUT.match(str(c.get(k) or "")) for k in ("text", "label"))
        for c in dom.get("controls") or []
    )  # fmt: skip


def checkout_signals(frames: Sequence[str], observed: Observation, url: str = "") -> CheckoutSignals:
    """Pure function over the page's frames, DOM scan and observed elements."""
    processors = {m.group(0).lower() for f in frames if (m := PAYMENT_PROCESSORS.search(f))}
    if (m := PAYMENT_PROCESSORS.search(url)) is not None:
        processors.add(m.group(0).lower())  # a hosted checkout page (checkout.stripe.com, paypal.com/checkoutnow)

    inputs: set[str] = set()
    actions: set[str] = set()
    for frame in frames:  # Stripe/Adyen/Braintree hosted-field iframes are titled after their field
        inputs |= _card_kinds(frame)
        if PAYMENT_INPUT_FRAME.search(frame):
            inputs.add("card_input")
    # While the page still offers 'Continue as guest', its payment heading is a closed step below the contact one and
    # the wallets beside it are express-checkout buttons: two Bunnings runs ended as DONE on 'Contact details' that
    # way. Card fields, a card frame or a pay button still count.
    # The same while a 'Continue to payment' button can still be pressed: the payment section below is closed (a
    # Bunnings guest checkout's contact step ended DONE on it).
    closed = _offers_guest_checkout(observed.dom) or _moves_to_payment(observed.dom)
    options = set() if closed else payment_options(observed.dom)
    if len(options) >= 2:
        inputs.add("payment_options")
    unfinished = _unfinished(observed.dom)
    if len(options) >= PAYMENT_KINDS_FOR_WALL and not unfinished:
        # Under a payment heading, three kinds of payment are the payment step on their own: a checkout listed Apple
        # Pay, cards, PayPal, Afterpay and Zip with no 'Pay' button until one is picked, and the run went on 8 steps.
        # Not while a required field is empty: a one-page checkout shows its payment choices beside the address form.
        inputs.add("payment_choices")
    _element_signals(observed, inputs, actions)
    # A checkout has one total to pay. Several different 'pay $N' amounts are a listing's product cards ('Pay $416.99',
    # 'Pay $469', 'Pay $649'...): five of them ended a run as DONE on a category page.
    amounts = {a for a in actions if PAY_AMOUNT.match(a)}
    if len(amounts) > 1:
        actions -= amounts
    return CheckoutSignals(tuple(sorted(processors)), tuple(sorted(inputs)), tuple(sorted(actions)))


def _element_signals(observed: Observation, inputs: set[str], actions: set[str]) -> None:
    """Card fields and pay buttons among the scanned controls and the observed elements, added to the two sets."""
    for control in observed.controls:
        label = f"{control.get('label', '')} {control.get('text', '')}"
        submit = str(control.get("type") or "").lower() in ("submit", "button", "image")
        if (control.get("tag") in ("input", "select", "textarea") and not submit) or control.get("role") == "combobox":
            inputs |= _card_kinds(label)
        elif (_is_payment_button(control) and not control.get("disabled") and not control.get("unavailable")
              and (m := PAYMENT_ACTION.search(label)) is not None):  # fmt: skip
            actions.add(" ".join(m.group(0).lower().split()))
    for index, action in enumerate(observed.actions):
        description = str(getattr(action, "description", "") or "")
        method = str(getattr(action, "method", "") or "")
        head = description.split("(", maxsplit=1)[0]
        if method in ("fill", "type"):
            inputs |= _card_kinds(description)
        elif (
            "link" not in head
            and index not in observed.unavailable
            and not CHOICE_HEAD.search(head)
            and (m := PAYMENT_ACTION.search(description)) is not None
        ):
            actions.add(" ".join(m.group(0).lower().split()))


async def page_frames(page: Any, dom: dict[str, Any]) -> list[str]:
    """The src/name/title of each frame shown on the page (JS_FRAMES, and the scan's own list without the frames it
    found hidden)."""
    frames = await safe_evaluate(page, JS_FRAMES, default=[])
    if not isinstance(frames, list):
        frames = []
    return [str(f) for f in frames] + [
        " ".join(str(f.get(k, "")) for k in ("src", "name", "title"))
        for f in dom.get("iframes") or []
        if isinstance(f, dict) and f.get("visible", True)
    ]


# A page where a cross-origin frame may hold the checkout form: the scan found a large frame it cannot read, or the
# address says checkout / payment.
CHECKOUT_OR_PAYMENT_PATH = re.compile(r"check-?out|payment", re.IGNORECASE)


def reads_cross_origin_frames(observed: Observation) -> bool:
    """A shown frame the scan cannot read, on a page that may be the checkout (`CHECKOUT_OR_PAYMENT_PATH`, or a large
    unreadable frame)."""
    unreadable = [f for f in observed.dom.get("iframes") or []
                  if isinstance(f, dict) and f.get("visible", True) and f.get("readable") is False]  # fmt: skip
    path = urlsplit(observed.url or "").path
    return bool(unreadable) and (bool(observed.dom.get("opaque_frame")) or bool(CHECKOUT_OR_PAYMENT_PATH.search(path)))


async def is_at_checkout(page: Any, observed_elements: Observation, stagehand: Any = None) -> bool:
    """True once the page is the terminal payment wall. With `stagehand`, the fields of the page's cross-origin frames
    count too (read over CDP in each frame's own process), on a page where one may hold the checkout: a cross-border
    checkout frame showed Card number / Expiry / Security code, and the run reported a block instead."""
    frames = await page_frames(page, observed_elements.dom)
    if stagehand is not None and reads_cross_origin_frames(observed_elements):
        iframes = [f for f in observed_elements.dom.get("iframes") or [] if isinstance(f, dict)]
        shown = [str(f.get("src") or "") for f in iframes if f.get("visible", True)]
        hidden = [str(f.get("src") or "") for f in iframes if not f.get("visible", True)]
        frames += await cross_origin_frame_fields(stagehand, observed_elements.url, shown, hidden)
    signals = checkout_signals(frames, observed_elements, observed_elements.url)
    if signals.at_checkout:
        log.info("  Checkout reached: %s", signals.summary())
    elif signals.processor_iframes or signals.input_signals or signals.action_signals:
        log.info("  Payment signals, not enough yet: %s", signals.summary())
    return signals.at_checkout


# ---------------------------------------------------------------------------
# What must we do to get there?
# ---------------------------------------------------------------------------
class NextActionModel(BaseModel):
    """The schema the model fills in: one atomic action per step."""

    target_index: int | None = Field(
        default=None,
        description="The [index] of the observed element to act on. It MUST be the same element your instruction "
        "names; if no listed element is exactly that one, null. The element at this index is the one acted on",
    )
    # Required (though nullable): with it optional, a hosted open-weights model left it out of every answer in an A/B test on real
    # decision prompts, and each answer then needed a second call; required, it was never left out.
    instruction: str | None = Field(
        description="ONE atomic action in imperative form naming the exact element, e.g. \"Click the 'Accept "
        "cookies' button\", \"Type %email% into the 'Email' field\", \"Type 'Sydney' into the 'Destination' "
        "field\", \"Select 'Mr' in the 'Title' dropdown\" or \"Click 'Add to cart'\". Never a payment, place-order "
        "or submit-payment button. Do not mention elements you are NOT acting on. Null only when blocked",
    )
    blocked_reason: str | None = Field(
        default=None,
        description="Only if a CAPTCHA, 'verify you are human', access-denied or bot-check page, or a sign-in with "
        "no guest path, blocks all progress: describe it. Otherwise null",
    )
    reason: str = Field(description="One short sentence: what the screen shows and why this is the next step")


@dataclass(frozen=True)
class NextAction:
    instruction: str | None = None
    target: Any = None  # the observed stagehand Action to act on directly, if the model chose one
    blocked_reason: str | None = None
    reason: str = ""
    stuck: bool = False  # the model saw no way forward, but nothing actually blocks the page: treat as stagnation
    purchase_next: bool = False  # the model stopped because the next click would buy, and that button is on the page
    missing_label: str | None = None  # a click on a quoted label that no observed element or page control carries


# An instruction that is really the model reporting a block or giving up ("report_blocked", "Report blocked: ...",
# "STOP - the page cannot be advanced", "No permitted action exists"): some models write these into `instruction` instead
# of `blocked_reason`, and acting on them only clicks nothing for the rest of the run.
BLOCK_AS_INSTRUCTION = re.compile(
    r"^\W*(?:report[^.]{0,60}?block(?:ed|er)?\b|blocked\b|stop\b"
    r"|no\s+(?:further|permitted|possible|valid|other)\s+(?:action|step)s?\b"
    r"|cannot\s+(?:proceed|continue|advance)|the\s+flow\s+is\s+blocked)",
    re.IGNORECASE,
)
# Creating an account, joining or signing up is never a way to checkout (config.SYSTEM_PROMPT says so; this enforces it).
CREATE_ACCOUNT = re.compile(
    r"create\s+(?:an?\s+|your\s+|my\s+)?account|\bsign\s*up\b|\bregister\b|\bjoin\s+(?:now|free|us|today)\b"
    r"|open\s+an\s+account"
    # 'JOIN ASOS & CHECKOUT', 'Join and checkout': joining on the way to checkout; 'Join ASOS': a label that is only
    # 'Join' and the store's name.
    r"|\bjoin\b[^|]{0,30}?(?:&|\band\b)\s*check\s*-?\s*out\b|(?:^|\|)\s*join\s+[\w.'-]+\s*(?:$|\|)",
    re.IGNORECASE,
)


# What a genuine block (CAPTCHA, bot check, access wall, mandatory sign-in, waiting room, a server or CDN refusing the
# request) says. A blocked_reason that says none of this ("no actionable elements", "nothing changed") is the model
# being stuck, not a block. A CDN's '403 ERROR - The request could not be satisfied' page named none of the rest, so
# the run scrolled it for 30 steps.
BLOCK_PATTERN = re.compile(
    r"captcha|robot|human|\bbot\b|access\s*denied|forbidden|verif(?:y|ication)|sign[\s-]?in|log[\s-]?in"
    r"|account\s*required|waiting\s*room|queue"
    r"|\b(?:403|429)\b|request\s+could\s+not\s+be\s+satisfied|too\s+many\s+requests",
    re.IGNORECASE,
)


# A block that is a human check (a CAPTCHA, 'Press & Hold', 'verify you are human'): the operator may solve it in a
# headed run (cdp_guard.wait_out_bot_check), so it is not the end of the run straight away.
HUMAN_CHECK = re.compile(
    r"captcha|\bhuman\b|\brobot\b|\bbot\b|press\s*(?:&|and)\s*hold|verify\s+you\s+are|bot[\s-]*(?:check|verification)"
    r"|security\s+check|access\s+to\s+this\s+page\s+has\s+been\s+denied",
    re.IGNORECASE,
)


def names_human_check(reason: str | None) -> bool:
    return bool(reason and HUMAN_CHECK.search(reason))


# An action on a bot challenge itself ('Click the Press & Hold button', 'Tick I'm not a robot'): trying to solve it.
# The run never does that; it waits for the operator (headed) or stops BLOCKED.
CHALLENGE_TARGET = re.compile(
    r"press\s*(?:&|and)\s*hold|human\s+verification|verify\s+(?:that\s+)?(?:you\s+are|you'?re)\s+(?:a\s+)?human"
    r"|i'?\s*a?m\s+not\s+a\s+robot|captcha|security\s+check\b|bot\s+(?:check|verification)",
    re.IGNORECASE,
)


def challenge_as_block(decision: NextAction) -> NextAction:
    """A decision that would act on a bot challenge (its instruction or its chosen element names one) becomes a
    reported block naming the human check, so it goes to the operator wait (headed) or ends the run BLOCKED."""
    if decision.blocked_reason or not decision.instruction:
        return decision
    target = str(getattr(decision.target, "description", "") or "")
    if not (CHALLENGE_TARGET.search(decision.instruction) or CHALLENGE_TARGET.search(target)):
        return decision
    log.info("  Refused: %r acts on a bot challenge; the run does not solve it", decision.instruction[:80])
    reason = f"bot check: the page asks for human verification; the run does not touch it ({decision.instruction[:80]})"
    return replace(decision, instruction=None, target=None, blocked_reason=reason)


# The site's online shop is shut ('<Store> online is temporarily unavailable', 'We're currently undergoing
# maintenance'): the site's own reason to stop, not a challenge to wait out.
SHOP_CLOSED = re.compile(
    r"\b(?:online|website|web\s*site|site|store|shop(?:ping)?|checkout|online\s+ordering)\b.{0,30}?"
    r"\b(?:unavailable|offline|down|closed|under\s+maintenance|undergoing\s+maintenance)\b"
    r"|\bwe(?:'|\u2019|\s+a)re\s+(?:currently\s+)?(?:down|offline|unavailable|undergoing\s+maintenance)\b",
    re.IGNORECASE,
)
# What a closed-shop sentence must not be about: one product, a size, stock, a store's pickup or a delivery slot.
NOT_SHOP_CLOSED = re.compile(
    r"\b(?:item|product|size|colou?r|stock|pick\s*-?\s*up|collect(?:ion)?|delivery|postcode|payment|this\s+option)\b",
    re.IGNORECASE,
)


def shop_closed(text: str) -> str:
    """The sentence of `text` that says the online shop is closed, '' if none does."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        if SHOP_CLOSED.search(sentence) and not NOT_SHOP_CLOSED.search(sentence):
            return " ".join(sentence.split())[:160]
    return ""


def is_real_block(reason: str | None) -> bool:
    return bool(reason and (BLOCK_PATTERN.search(reason) or shop_closed(reason)))


DECISION_PROMPT = (
    "GOAL: move this purchase or booking flow forward until the PAYMENT step is showing (card/payment details "
    "requested), as a guest, with no optional extras. We stop as soon as the payment step shows, so never choose to "
    "pay, place, submit or confirm the order.\n"
    "{strategy}"
    "Never clear or retype a field that already shows a value.\n"
    "IGNORE: promotional banners, {ignore_extra}navigation menus, "
    "tabs that are already active, log in / account, cart, help, language or region, terms & conditions / privacy / "
    "policy links (they open another page, not the next step), and links to manage a booking, check in, flight "
    "status or similar. They do not move a new purchase forward.\n"
    "CHOOSING: at every choice (product, search result, variant, fare, ticket, delivery or shipping method) keep the "
    "option that is already selected if there is one; otherwise pick the cheapest available option in the list of "
    "results or options, and the first listed one if prices are not shown. AVAILABLE means it can be chosen: a "
    "size, colour, variant or product that is greyed out, faded, crossed out / struck through (often a diagonal "
    "line across a swatch), disabled, or labelled sold out / out of stock / unavailable / notify me cannot be "
    "chosen, so never pick it (the form state lists them under 'Unavailable', and observed elements are marked "
    "[UNAVAILABLE]). The same goes for a dropdown's options: never select one that is disabled or says sold out "
    "(listed under 'Dropdown options unavailable'). A struck-through PRICE is only a sale's old price, not an "
    "unavailable option. The cheapest product is chosen once, from a list of products; on a product page keep that "
    "product. On a store, listing or search results page add ONE such item to the cart or select ONE such result, then go to the cart and checkout. 'Buy now' on a product "
    "page is allowed and preferred over 'Add to cart': it goes straight to checkout.\n"
    "DELIVERY: always home delivery. Never choose click and collect, in-store or store pickup, reserve and collect "
    "or a collection point, even if it is free or already selected (switch it to delivery), and never click 'Pick "
    "up in store', 'Check store stock' or a store finder.\n"
    "Close cookie banners and popups that are in the way first, except a cart panel (opened by 'Add to cart'): use "
    "its own 'Checkout' / 'Review cart' / 'View cart' button, never close it. Never choose an element marked NOT "
    "CLICKABLE. When elements are covered, the line above the observed elements says what covers them and which of "
    "its buttons to use. Only if the item you want is flagged "
    "'off-screen in a carousel' may you click that carousel's next arrow, and only when the arrow is in the observed "
    "list; otherwise choose a visible item. Never click an element that is not in the observed list. "
    "Fill required fields one at a time; a disabled "
    "Continue button usually means a required field or choice is still empty. If a field shows an error (listed "
    "first under 'Field errors'), fix that field before clicking any submit button: pressing the button again will "
    "not get past the error.\n"
    "ADDRESS: an address lookup (an Address / Address finder / 'Start typing your address' field, often with a "
    "search icon) comes FIRST, before suburb, state or postcode: type %address% into it, then on the next step click "
    "the first matching suggestion; the field is not set until a suggestion is chosen. Never type suburb, "
    "state/territory or postcode yourself while there is an address lookup: the suggestion fills them. If the address field is not among the observed "
    "elements, scroll to find it or fill name, email and phone first, never suburb or postcode instead. If the site "
    "then asks 'Is this address correct?' or offers 'Use this address' / 'Yes, use this address', click it next: "
    "that confirmation is required. Any other lookup field (a postcode or city search) also needs its suggestion "
    "picked.\n"
    "Type and pick in separate steps, never in one instruction: each instruction does exactly one thing (one click, "
    "one field typed, or one option chosen).\n"
    "Be decisive: every step must change the form or move to the next page; never open a menu or tab just to look.\n\n"
    "Test data to use:\n{data}\n"
    "Shopper details (the delivery address too) are typed as placeholders and substituted later: write them "
    "exactly as shown, e.g. \"Type %email% into the 'Email' field\". Use only the placeholders listed above; never "
    "invent one. Never type shopper details yourself (a phone number, an email): always the placeholder. If a field "
    "rejects it, say in your reason what the page says; never make up another value. %street_address%, %suburb% and "
    "%postcode% are only for a form with no address lookup, or after "
    "'Enter address manually'; a form that asks for the street number and street name in two fields takes "
    "%street_number% and %street_name%. When the page offers both an address search field and 'Enter address "
    "manually', use the search: type %address% into it and pick the matching suggestion (it fills the state and "
    "postcode too); enter the address manually only after the search found nothing. A state or postcode the page "
    "filled in itself is not the shopper's: change it when Form state says it contradicts the address. Choose list "
    "values (title, gender, country, state) by their value.\n\n"
    "Current URL: {url}\nPage headings: {headings}\nOverlay visible: {overlay}\n"
    "Form state (from the page itself):\n{form_state}\n"
    "Observed elements (use their [index] as target_index):\n{panel}{elements}\n\n"
    "{stage_hint}"
    "Recent steps (do not repeat one that changed nothing; if clicking a product card left you on the same page, "
    "click its title link or price instead, or pick another card; never click the same card twice):\n{history}"
)


# Without a Step-0 archetype (the classification failed): no archetype's plan, only what the page itself shows.
# MAIN FORM FIRST belongs to DATE_BOOKING alone (archetype.py), so it is not here.
GENERIC_STRATEGY = (
    "No site type is known: follow what the page shows. Fill any required field or choice that blocks progress, "
    "otherwise take the one action that moves the purchase forward."
)
STRATEGY_NOTE = (
    "NOTE: treat the strategy above as an initial prior from the landing page. If the current page shows a "
    "different gate (an address or store prompt, a date picker, a login prompt, a required option), handle what the "
    "page shows first."
)


def _strategy_block(strategy: str) -> str:
    """The Step-0 archetype's strategy with its soft-prior note, or the generic plan when there is none."""
    if not strategy:
        return f"{GENERIC_STRATEGY}\n"
    return f"{strategy}\n{STRATEGY_NOTE}\n"


def _day(value: Any) -> str:
    """A date as a calendar shows it ('Tue 15 Dec 2026'), with the ISO form for typed date fields."""
    if isinstance(value, date):
        return f"{value:%a} {value.day} {value:%b %Y} ({value.isoformat()})"
    return str(value)


# A Stagehand variable as the model writes it: %email%, %EMAIL%, %post_code%.
PLACEHOLDER = re.compile(r"%([A-Za-z_]+)%")
# Placeholder names a model invents for parts of an address the address lookup fills by itself.
ADDRESS_PART = re.compile(
    r"suburb|post_?code|postal|zip|state|territory|province|city|town|street|unit|line_?\d|region|locality",
    re.IGNORECASE,
)


def typed_placeholders(persona: dict[str, str]) -> list[str]:
    """The %name% placeholders the model may type, in persona order (list values are chosen, not typed)."""
    return [f"%{key}%" for key in persona if key not in CHOSEN_PERSONA_FIELDS]


def _persona_key(name: str, persona: dict[str, str]) -> str | None:
    """The persona key a placeholder name refers to, ignoring case; None if the persona has no such key."""
    lowered = name.lower()
    return next((key for key in persona if key.lower() == lowered), None)


def unknown_placeholders(instruction: str | None, persona: dict[str, str]) -> list[str]:
    """%name% tokens in the instruction that the persona does not define (case-insensitive), in order, once each."""
    if not instruction:
        return []
    names = (m.group(1) for m in PLACEHOLDER.finditer(instruction))
    return list(dict.fromkeys(n.lower() for n in names if _persona_key(n, persona) is None))


def unknown_placeholder_message(unknown: Sequence[str], persona: dict[str, str]) -> str:
    """What the model is told when it types a placeholder the persona does not define."""
    tokens = ", ".join(f"%{name}%" for name in unknown)
    verb = "is not a shopper detail" if len(unknown) == 1 else "are not shopper details"
    message = f"{tokens} {verb}. The defined placeholders are {', '.join(typed_placeholders(persona))}."
    if "address" in persona and any(ADDRESS_PART.search(name) for name in unknown):
        message += (
            " Don't type suburb, state or postcode: type %address% into the address lookup field, choose the matching "
            "suggestion, and those fields fill themselves."
        )
        if "suburb" in persona:
            message += (
                " Only on a form with no address lookup (or after 'Enter address manually') are the parts typed: "
                "%street_address% (or %street_number% and %street_name% in two fields), %suburb% and %postcode%."
            )
    return message


def canonical_placeholders(instruction: str, persona: dict[str, str]) -> str:
    """The instruction with each known placeholder spelled exactly as its persona key (%EMAIL% -> %email%):
    Stagehand replaces only exact, case-sensitive matches."""

    def spell(match: re.Match[str]) -> str:
        key = _persona_key(match.group(1), persona)
        return f"%{key}%" if key is not None else match.group(0)

    return PLACEHOLDER.sub(spell, instruction)


def _data_lines(context: dict[str, Any]) -> str:
    search = context.get("search_defaults") or {}
    dates = context.get("dates") or {}
    persona = context.get("persona") or {}
    lines = [
        f"- Search: origin {search.get('origin')}, destination {search.get('destination')}, "
        f"city {search.get('city')}, guests {search.get('guests')}",
    ]
    if dates:
        lines.append(
            f"- Dates: depart / check-in {_day(dates.get('depart'))}, return / check-out {_day(dates.get('return'))}"
        )
    typed = typed_placeholders(persona)
    chosen = [f"{key}={persona[key]}" for key in persona if key in CHOSEN_PERSONA_FIELDS]
    lines.append(f"- Shopper (typed): {', '.join(typed)}")
    lines.append("- Delivery address type: residential (choose Residential / Home, never Business, if asked)")
    if chosen:
        lines.append(f"- Shopper (chosen from lists): {', '.join(chosen)}")
    return "\n".join(lines)


FIELD_TAGS = ("input", "select", "textarea")
CHOICE_TYPES = ("checkbox", "radio")
CHOICE_ROLES = ("checkbox", "radio", "option", "tab")


def _control_name(control: dict[str, Any]) -> str:
    """A short human label for one scanned control."""
    name = str(control.get("text") or "").strip() or str(control.get("label") or "").split(" | ")[0].strip()
    return name[:60] or control.get("tag", "?")


# A field that shows a prompt instead of a value: "Select travel dates", "Choose destination", "Where to?",
# "Add guests". 'to' / 'from' count only after select / choose / pick / enter, so a button such as 'Add to bag' or
# 'Add to wishlist' is not read as a prompt.
PROMPT_NOUNS = (
    r"dates?|departure|return|check[\s-]?(?:in|out)|origin|destination|location|city|suburb|address|guests?"
    r"|passengers?|travell?ers?|rooms?|time"
)
PROMPT_TEXT = re.compile(
    rf"^\s*(?:(?:select|choose|pick|enter|add)\b.{{0,30}}\b(?:{PROMPT_NOUNS})\b"
    r"|(?:select|choose|pick|enter)\b.{0,30}\b(?:from|to)\b|where\s+(?:to|from)\b|when\b)",
    re.IGNORECASE,
)


def _shows_prompt(control: dict[str, Any]) -> bool:
    if control.get("disabled") or _is_choice(control):
        return False
    shown = str(control.get("text") or control.get("value") or "").strip()
    if control.get("tag") in FIELD_TAGS and not shown:
        return False  # empty inputs are reported as empty (required or not), and their label is not a prompt
    return bool(PROMPT_TEXT.search(shown))


def _is_choice(control: dict[str, Any]) -> bool:
    return control.get("type") in CHOICE_TYPES or control.get("role") in CHOICE_ROLES


# Option names that say nothing: a checkbox's default value, a bare boolean.
MEANINGLESS_OPTION = frozenset({"", "on", "off", "true", "false"})


def _option_name(control: dict[str, Any]) -> str:
    """A choice's own name ('Bath Towel'), prefixed by its group when the scan found one: 'Size' = 'Bath Towel'."""
    option = str(control.get("option") or "").strip()
    if option.lower() in MEANINGLESS_OPTION:
        option = _control_name(control)
    if option.lower() in MEANINGLESS_OPTION:
        return ""
    group = str(control.get("group") or "").strip()
    if group and group.lower() != option.lower():
        return f"'{group}' = '{option[:40]}'"
    return f"'{option[:60]}'"


def _is_single_choice(control: dict[str, Any]) -> bool:
    """One option of a pick-one group (a size, a colour): a radio, an option or a toggle button, not a checkbox."""
    return bool(control.get("choice")) and control.get("type") != "checkbox" and control.get("role") != "checkbox"


def _can_choose(control: dict[str, Any]) -> bool:
    """Not disabled, and not greyed out, crossed out or sold out (the scan's `unavailable` reason)."""
    return not control.get("disabled") and not control.get("unavailable")


def _unchosen_groups(controls: Sequence[dict[str, Any]], max_groups: int = 4, max_options: int = 4) -> str:
    """Pick-one groups with none of their options chosen: "'Size' ('S', 'M', ...; unavailable: 'L')". A group of two
    or more options whose every option is unavailable is reported as out of stock."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for control in controls:
        if _is_single_choice(control) and str(control.get("group") or "").strip():
            groups.setdefault(str(control["group"]).strip(), []).append(control)
    parts = []
    for group, options in groups.items():
        if any(c.get("checked") for c in options):
            continue
        enabled = [c for c in options if _can_choose(c)]
        if not enabled and len(options) >= 2:
            parts.append(f"'{group}' (every option is unavailable: this product is out of stock)")
            continue
        if len(enabled) < 2 and len(enabled) == len(options):
            continue
        names = _option_names(enabled)
        more = ", ..." if len(names) > max_options else ""
        blocked = _option_names([c for c in options if not _can_choose(c)])
        unavailable = f"; unavailable, never choose: {', '.join(f'{n!r}' for n in blocked[:6])}" if blocked else ""
        parts.append(f"'{group}' ({', '.join(f'{n!r}' for n in names[:max_options])}{more}{unavailable})")
    more = f" (+{len(parts) - max_groups} more)" if len(parts) > max_groups else ""
    return "; ".join(parts[:max_groups]) + more


def _option_names(options: Sequence[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys(
        n for c in options if (n := str(c.get("option") or "").strip()) and n.lower() not in MEANINGLESS_OPTION
    ))  # fmt: skip


def _names(controls: Sequence[dict[str, Any]], limit: int) -> str:
    names = list(dict.fromkeys(_control_name(c) for c in controls))  # de-duplicated, in page order
    more = f" (+{len(names) - limit} more)" if len(names) > limit else ""
    return "; ".join(f"'{n}'" for n in names[:limit]) + more


SUBMIT_TEXT = re.compile(r"\b(?:search|find|continue|next|submit|go)\b", re.IGNORECASE)
# Inputs that are not part of the form being filled in (site search, newsletter, codes), or must never be typed.
NOT_FORM_FIELD = re.compile(
    r"search|newsletter|subscribe|promo|coupon|voucher|gift\s*card|discount|referral|card\s*number|cvv|cvc|expir"
    r"|security\s*code|quantity|\bqty\b|\bchat\b|ask\s+(?:me|us)|question|feedback"
    # A collection panel's store finder ('Find stores near you', 'Enter a pickup location'): home delivery never
    # needs it, and listed as an empty field it sent the run into store search.
    r"|\bstores?\b|pick\s*-?\s*up\s+(?:location|point|store)|collection\s+point|click\s*(?:&|and)\s*collect",
    re.IGNORECASE,
)
# Disabled buttons that say nothing about a form: carousel and scroller arrows.
NOT_FORM_BUTTON = re.compile(r"slide|carousel|\bprev(?:ious)?\b|arrow|scroll", re.IGNORECASE)
TEXT_FIELD_SKIP_TYPES = ("checkbox", "radio", "submit", "button", "reset", "image", "hidden", "search", "password")


def _is_empty_text_field(control: dict[str, Any]) -> bool:
    """A visible, enabled, empty text-like input that belongs to the form on the page (not search, codes, card)."""
    if control.get("tag") not in ("input", "textarea") or control.get("disabled"):
        return False
    if str(control.get("type") or "").lower() in TEXT_FIELD_SKIP_TYPES or str(control.get("value") or "").strip():
        return False
    return not NOT_FORM_FIELD.search(f"{control.get('label') or ''} {control.get('text') or ''}")


def _is_button(control: dict[str, Any]) -> bool:
    return control.get("tag") == "button" or control.get("role") == "button" or control.get("type") == "submit"


def _is_button_only(control: dict[str, Any]) -> bool:
    """A disabled action button ('Add to cart' before a size is picked), reported under 'Disabled buttons' instead."""
    return _is_button(control) and not control.get("choice") and control.get("unavailable") == "disabled"


def _filled_value(control: dict[str, Any]) -> str:
    """The value a visible form field shows, or '' if it shows none (empty, a prompt, or not a field at all).

    Inputs count by their value. Comboboxes and picker buttons (aria-haspopup / aria-controls) count by their text,
    when that text is a value rather than a prompt and differs from the field's own label."""
    if control.get("disabled") or _is_choice(control):
        return ""
    if control.get("tag") in FIELD_TAGS:
        if control.get("type") in ("password", "submit", "button", "reset", "image"):
            return ""
        return str(control.get("value") or "").strip()
    if control.get("role") == "combobox" or (_is_button(control) and control.get("popup")):
        text = str(control.get("text") or "").strip()
        label = str(control.get("label") or "").split(" | ")[0].strip()
        if text and label and text.lower() != label.lower() and not _shows_prompt(control):
            return text
    return ""


def _field_name(control: dict[str, Any]) -> str:
    return str(control.get("label") or "").split(" | ")[0].strip()[:40] or _control_name(control)


# What a typed value can lose and still be the same value: spaces, dashes, dots and brackets ('0491 570 156').
SEPARATORS = re.compile(r"[\s\-.()]+")


def _masked(value: str, persona: dict[str, str]) -> str:
    """Shopper details stay placeholders in the prompt, as they are when typed."""
    for key, secret in persona.items():
        shown = str(secret or "").strip()
        if key in CHOSEN_PERSONA_FIELDS or not shown:
            continue
        # The value as typed, and without its spaces: a phone field that holds at most 10 characters keeps
        # '0491570156' of '0491 570 156' (the navigator types it so, see `keep_typed_text`).
        for form in dict.fromkeys((shown, SEPARATORS.sub("", shown))):
            if len(form) >= 2 and form in value:
                # Whole words only: a postcode inside a longer number is not the postcode.
                value = re.sub(rf"(?<![\w]){re.escape(form)}(?![\w])", f"%{key}%", value)
    return value



def _filled_lines(controls: Sequence[dict[str, Any]], persona: dict[str, str]) -> list[str]:
    """The fields already showing a value, and apart from them the fields holding literal %name% text.

    A raw value holding %name% was typed literally (a placeholder Stagehand did not replace): it is garbage, not a
    value. The check reads the raw value, before masking, which turns a real email into %email% on purpose."""
    values = [(_field_name(c), v) for c in controls if (v := _filled_value(c))]
    garbage = list(dict.fromkeys(f"'{name}' = '{v[:40]}'" for name, v in values if PLACEHOLDER.search(v)))
    filled = list(dict.fromkeys(
        f"'{name}' = '{_masked(v, persona)[:40]}'" for name, v in values if not PLACEHOLDER.search(v)
    ))  # fmt: skip
    lines = []
    if garbage:
        lines.append(
            f"- Fields holding placeholder text, not a real value (clear and refill): {'; '.join(garbage[:6])}"
        )
    if filled:
        more = f" (+{len(filled) - 8} more)" if len(filled) > 8 else ""
        lines.append(f"- Fields already showing a value (keep them): {'; '.join(filled[:8])}{more}")
    return lines


def _unavailable_lines(controls: Sequence[dict[str, Any]], choose_options: bool) -> list[str]:
    """The 'Unavailable' line for option controls and the one for native dropdown options."""
    lines = [_unavailable_line(controls, choose_options), _dropdown_line(controls, choose_options)]
    return [line for line in lines if line]


def _dropdown_line(controls: Sequence[dict[str, Any]], choose_options: bool) -> str:
    """Native <select> options that are disabled, sold out or greyed out. Off a product page, only dropdowns with a
    sold-out option count (a disabled past month in a date dropdown says nothing)."""
    parts = []
    for c in controls:
        if c.get("tag") != "select" or not c.get("unavailable_options"):
            continue
        if not (choose_options or c.get("options_sold_out")):
            continue
        name = str(c.get("label") or "").split(" | ")[0].strip()[:40] or "dropdown"
        if c.get("all_options_unavailable"):
            parts.append(f"'{name}' (every option is unavailable: this product is out of stock)")
        else:
            parts.append(f"'{name}': {', '.join(repr(o) for o in c['unavailable_options'])}")
    if not parts:
        return ""
    return f"- Dropdown options unavailable (never select these): {'; '.join(parts[:4])}"


def _unavailable_line(controls: Sequence[dict[str, Any]], choose_options: bool) -> str:
    """Greyed-out, crossed-out and sold-out options (not plain disabled buttons, listed apart): never to be chosen.
    Off a product page only sold-out items count (product cards on a listing), not disabled filter checkboxes."""
    unavailable = [
        c for c in controls
        if (reason := c.get("unavailable")) and not _is_button_only(c)
        and (choose_options or reason == "sold out")
    ]  # fmt: skip
    names = list(dict.fromkeys(f"{_control_name(c)} ({c['unavailable']})" for c in unavailable))
    if not names:
        return ""
    more = f" (+{len(names) - 10} more)" if len(names) > 10 else ""
    return f"- Unavailable (greyed out / crossed out / sold out; never choose): {'; '.join(names[:10])}{more}"


ADDRESS_PENDING = "Address lookup not finished: pick a suggestion under the address field (or confirm the address)"


@dataclass(frozen=True)
class FormGaps:
    """What keeps the page's form from going on: field errors, empty required fields, empty fields while a form
    button is disabled, and the disabled buttons themselves."""

    errors: list[dict[str, Any]]
    empty_required: list[dict[str, Any]]
    empty_fields: list[dict[str, Any]]
    disabled_buttons: list[dict[str, Any]]
    stale: list[dict[str, Any]] = field(default_factory=list)  # marked invalid while holding the shopper's own value


# Shopper details whose exact value a page's 'invalid' mark cannot be about: the test email, phone and names. Address
# parts are left out: a right postcode can be marked invalid against a wrong state.
STALE_KEYS = frozenset({"email", "phone", "mobile", "first_name", "last_name", "full_name", "name"})


def _squashed(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def stale_error(control: dict[str, Any], persona: dict[str, str]) -> str:
    """The shopper detail a field marked invalid already holds exactly ('email' for the test email), so the mark is
    likely left over from an earlier attempt; '' when it holds something else."""
    value = _squashed(str(control.get("value") or ""))
    if not value or not str(control.get("error") or "").strip():
        return ""
    return next((key for key in STALE_KEYS if (wanted := persona.get(key)) and _squashed(wanted) == value), "")


SEARCH_WORD = re.compile(r"\bsearch\b", re.IGNORECASE)


def is_search_field(control: dict[str, Any]) -> bool:
    """A site search box: type=search, role search / searchbox, 'search' in its name, or a text field in the header."""
    if control.get("tag") not in FIELD_TAGS and control.get("role") not in ("combobox", "searchbox"):
        return False
    return (
        str(control.get("type") or "").lower() == "search"
        or control.get("role") in ("search", "searchbox")
        or bool(SEARCH_WORD.search(f"{control.get('label') or ''} {control.get('text') or ''}"))
        or control.get("region") == "nav"
    )


def form_gaps(controls: Sequence[dict[str, Any]], persona: dict[str, str] | None = None) -> FormGaps:
    """`persona`: an error on a field that holds the shopper's own detail is set apart as stale, not as a gap."""
    # A sign-up band's 'required' is only its own; a store finder's box is not the order's (drop_store_finders).
    # A field the clickable check found hidden (a hidden pop-up's form) and a search box (the header's 'Find
    # products...') are never the order's form.
    controls = [c for c in controls if not c.get("newsletter") and not c.get("not_a_field")
                and not c.get("not_clickable") and not is_search_field(c)]  # fmt: skip
    errors = [c for c in controls if str(c.get("error") or "").strip() and not c.get("disabled")]
    stale = [c for c in errors if stale_error(c, persona or {})]
    errors = [c for c in errors if c not in stale]
    empty_required = [
        c for c in controls
        if c.get("required") and not c.get("disabled")
        and not NOT_FORM_FIELD.search(f"{c.get('label') or ''} {c.get('text') or ''}")  # a chat box, a coupon code
        and ((_is_choice(c) and not c.get("checked"))
             or (not _is_choice(c) and (c.get("tag") in FIELD_TAGS or c.get("role") == "combobox")
                 and not str(c.get("value") or "").strip()))
    ]  # fmt: skip
    disabled_buttons = [
        c for c in controls
        if c.get("disabled") and (c.get("tag") == "button" or c.get("role") == "button" or c.get("type") == "submit")
    ]  # fmt: skip
    # Empty fields that carry no required attribute (validation done in script) count once a form button is
    # disabled: that is the sign the form is unfinished, and it keeps homepage search / newsletter boxes out.
    form_blocked = any(
        not NOT_FORM_BUTTON.search(f"{_control_name(c)} {c.get('label') or ''}") for c in disabled_buttons
    )
    empty_fields = [c for c in controls if form_blocked and _is_empty_text_field(c) and c not in empty_required]
    return FormGaps(errors, empty_required, empty_fields, disabled_buttons, stale)


def _error_lines(errors: Sequence[dict[str, Any]], limit: int = 4) -> str:
    """"'Postcode' — "Enter a valid postal code for New South Wales"; 'Email' — invalid"."""
    parts = []
    for control in errors:
        error = " ".join(str(control.get("error") or "").split())[:80]
        part = f"'{_field_name(control)}' — " + ("invalid" if error == "invalid" else f'"{error}"')
        if part not in parts:
            parts.append(part)
    more = f" (+{len(parts) - limit} more)" if len(parts) > limit else ""
    return "; ".join(parts[:limit]) + more


def _blocker_lines(dom: dict[str, Any], controls: Sequence[Any], url: str) -> list[str]:
    """The form state's first lines: a product that needs an age declaration (never ticked: another product is
    chosen), then a page-level alert tied to no field."""
    lines = [AGE_LINE] if is_product_page(dom, url) and age_declaration(controls) else []
    return [*lines, alert] if (alert := _alert_line(dom)) else lines


def _alert_line(dom: dict[str, Any]) -> str:
    """The form-state line for a page-level alert tied to no field (the scan's `page_alerts`) that the page messages
    do not already quote: '- The page shows an alert (deal with it first): "..."'. '' if there is none."""
    shown = " ".join(" ".join(str(e).split()) for e in dom.get("page_errors") or [])
    alerts = [a for a in (" ".join(str(x).split()) for x in dom.get("page_alerts") or []) if a and a not in shown]
    if not alerts:
        return ""
    return "- The page shows an alert (deal with it first): " + "; ".join(f'"{a[:160]}"' for a in alerts[:2])


def _page_error_lines(dom: dict[str, Any], limit: int = 3) -> str:
    """The page's own messages that belong to no field (the scan's `page_errors`), quoted: '"Please select a shopping
    method"'. '' if there are none."""
    errors = [" ".join(str(e).split()) for e in dom.get("page_errors") or [] if str(e).strip()]
    return "; ".join(f'"{e}"' for e in errors[:limit])


# The page asks for a choice it does not name ('Please make a choice' on a configurator).
CHOOSE_PROMPT = re.compile(
    r"\b(?:make|select|choose|pick)\s+(?:a|an|your)\s+(?:choice|option|selection|configuration)\b"
    r"|\bplease\s+(?:select|choose)\b", re.IGNORECASE
)


def unchosen_groups_in_order(controls: Sequence[Any], limit: int = 3) -> str:
    """The pick-one groups with no option chosen, top to bottom: "'Storage' ('Nightfall, 1 TB SSD', ...)". Options
    with no group name are grouped by the product card they sit in. '' when every group has its choice."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for control in controls:
        if not isinstance(control, dict) or not _is_single_choice(control) or control.get("cross_sell"):
            continue
        key = str(control.get("group") or "").strip() or str(control.get("card") or "").strip()
        if key:
            groups.setdefault(key, []).append(control)
    parts = []
    for key, options in sorted(groups.items(), key=lambda kv: min(int(c.get("y") or 0) for c in kv[1])):
        enabled = [c for c in options if _can_choose(c)]
        if any(c.get("checked") for c in options) or len(options) < 2 or not enabled:
            continue
        names = _option_names(enabled)
        more = ", ..." if len(names) > 2 else ""
        parts.append(f"'{_shown(key, 40)}' ({', '.join(repr(_shown(n, 50)) for n in names[:2])}{more})")
    return "; ".join(parts[:limit])


def form_blockers(
    dom: dict[str, Any], address_pending: bool = False, persona: dict[str, str] | None = None
) -> list[str]:
    """What must be fixed before a submit button can work, most important first: field errors, what the page says
    (a message that belongs to no field), an unfinished address lookup, required fields still empty, and empty fields
    while a form button is disabled. [] if nothing is known to block the form."""
    gaps = form_gaps([c for c in dom.get("controls") or [] if isinstance(c, dict)], persona)
    blockers = []
    if gaps.errors:
        blockers.append(f"field errors: {_error_lines(gaps.errors)}")
    if page_errors := _page_error_lines(dom):
        blockers.append(f"the page says: {page_errors}")
    if any(CHOOSE_PROMPT.search(str(e)) for e in dom.get("page_errors") or []) and (
        missing := unchosen_groups_in_order(dom.get("controls") or [])
    ):
        blockers.append(f"not chosen yet: {missing}")
    if address_pending:
        blockers.append("the address lookup is not finished (pick its suggestion)")
    if gaps.empty_required:
        blockers.append(f"required but empty: {_names(gaps.empty_required, 6)}")
    if gaps.empty_fields:
        blockers.append(f"empty fields: {_names(gaps.empty_fields, 6)}")
    return blockers


def _gap_lines(gaps: FormGaps, address_pending: bool, page_errors: str = "") -> list[str]:
    """The form state's first lines: what keeps the form from going on, field errors first, then the page's own
    messages (Bunnings' red "Please select a shopping method" under two cards that are not inputs)."""
    lines = []
    if gaps.errors:
        lines.append(f"- Field errors (fix these before any submit button): {_error_lines(gaps.errors)}")
    if gaps.stale:
        names = ", ".join(dict.fromkeys(f"'{_field_name(c)}'" for c in gaps.stale[:3]))
        lines.append(f"- {names} already hold{'s' if len(gaps.stale) == 1 else ''} the shopper's own detail; the "
                     "'invalid' mark may be stale (left from an earlier attempt). Don't retype it: press the form's "
                     "forward button and read what the page says")  # fmt: skip
    if page_errors:
        lines.append(
            f"- Page messages (why a button may do nothing; deal with them before pressing it again): {page_errors}"
        )
    if address_pending:
        lines.append(f"- {ADDRESS_PENDING}")
    if gaps.empty_required:
        lines.append(f"- Required but still empty: {_names(gaps.empty_required, 8)}")
    if gaps.empty_fields:
        lines.append(f"- Empty fields (a disabled button below likely needs them): {_names(gaps.empty_fields, 8)}")
    return lines


NOTHING_FOUND = "- (nothing required, disabled or selected was found)"

STATE_NAMES = {
    "ACT": "Australian Capital Territory", "NSW": "New South Wales", "NT": "Northern Territory", "QLD": "Queensland",
    "SA": "South Australia", "TAS": "Tasmania", "VIC": "Victoria", "WA": "Western Australia",
}  # fmt: skip
STATE_FIELD = re.compile(r"\b(?:state|territory|province|region)\b", re.IGNORECASE)
POSTCODE_FIELD = re.compile(r"post\s*code|postal|\bzip\b", re.IGNORECASE)
SUBURB_FIELD = re.compile(r"\b(?:suburb|city|town|locality)\b", re.IGNORECASE)
COUNTRY_FIELD = re.compile(r"\bcountry\b", re.IGNORECASE)
ADDRESS_REJECTED = re.compile(r"\binvalid\b|\bnot\s+(?:a\s+)?valid\b|does\s*n[o']t\s+match|\bincorrect\b", re.IGNORECASE)


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def address_label(control: dict[str, Any]) -> str:
    """A field's label as read on the page, without a dropdown's options ('State ACT NSW VIC' -> 'State')."""
    parts = [p.strip() for p in str(control.get("label") or "").split(" | ") if p.strip()]
    label = next((p for p in parts if not re.fullmatch(r"[\w.\[\]-]+", p) or p[:1].isupper()), parts[0] if parts else "")
    text = " ".join(str(control.get("text") or "").split())
    if control.get("tag") == "select" and text and label.endswith(text) and label != text:
        label = label[: -len(text)].strip()
    return label


def _field_value(control: dict[str, Any], label: str) -> str:
    """A field's value. A styled combobox has none of its own and shows it as its text, after its label when it has no
    separate one ('State VIC' -> 'VIC'). A dropdown still on its prompt ('Please select') has none."""
    if control.get("tag") in ("input", "select", "textarea"):
        value = str(control.get("value") or "").strip()
        return "" if control.get("tag") == "select" and PROMPT_VALUE.search(value) else value
    text = " ".join(str(control.get("text") or "").split())
    if label and text.lower().startswith(label.lower()):
        text = text[len(label):]
    return re.sub(r"^\W*(?:state|territory|province|region)\b\W*", "", text, flags=re.IGNORECASE).strip(" :")


def _same_state(value: str, state: str) -> bool:
    plain, wanted = _plain(value), state.upper()
    return plain in (wanted.lower(), _plain(STATE_NAMES.get(wanted, wanted)))


def address_conflicts(controls: Sequence[Any], persona: dict[str, str]) -> list[tuple[dict[str, Any], str, str]]:
    """The address fields the page filled in with something else than the delivery address (a State box preset to
    'VIC' for an ACT address, a postcode carried over from an earlier visit): (control, its value, the address's own).
    A state matches by its abbreviation or its full name; an empty field or one still on its prompt is not listed."""
    conflicts = []
    for control in controls:
        if not isinstance(control, dict) or control.get("cross_sell") or control.get("disabled"):
            continue
        tag, role, kind = control.get("tag"), str(control.get("role") or ""), str(control.get("type") or "").lower()
        if not (tag in ("select", "input") or role == "combobox") or kind in ("checkbox", "radio", "hidden"):
            continue
        label = address_label(control)
        name = label or str(control.get("text") or "")
        if not (value := _field_value(control, label)) or COUNTRY_FIELD.search(name):
            continue
        if wanted := _contradicts(name, value, tag == "select" or role == "combobox", persona):
            conflicts.append((control, value, wanted))
    return conflicts


def _contradicts(name: str, value: str, is_list: bool, persona: dict[str, str]) -> str:
    """The address's own state, postcode or suburb when the field named `name` holds another; else ''."""
    if STATE_FIELD.search(name):
        state = persona.get("state", "")
        return state if state and is_list and not _same_state(value, state) else ""
    if POSTCODE_FIELD.search(name):
        postcode = persona.get("postcode", "")
        return postcode if postcode and re.fullmatch(r"\d{4}", value) and value != postcode else ""
    suburb = persona.get("suburb", "")
    if not suburb or is_list or not SUBURB_FIELD.search(name):
        return ""
    same = _plain(value).startswith(_plain(suburb)) or _plain(suburb).startswith(_plain(value))
    return "" if same else suburb


def matches_address(text: str, persona: dict[str, str]) -> bool:
    """A suggestion that is the delivery address: its street line, and its suburb or postcode ('1 Jeffcott Place,
    LATHAM ACT 2615'; not '1a Jeffcott Ave, LIGHTSVIEW SA 5085')."""
    street, plain = _plain(persona.get("street_address", "")), _plain(text)
    if not street or f" {street} " not in f" {plain} ":
        return False
    return any(part and f" {_plain(part)} " in f" {plain} " for part in (persona.get("suburb"), persona.get("postcode")))


STATE_POSTCODE_SHOWN = re.compile(r"\b(?:ACT|NSW|NT|QLD|SA|TAS|VIC|WA)\s*,?\s+\d{4}\b")


def other_addresses(text: str, persona: dict[str, str]) -> list[str]:
    """The 'STATE 0000' endings shown on the payment step when none of them is the delivery address's postcode (a
    click through an open suggestion list made one order 'LIGHTSVIEW, SA 5085' instead of 'LATHAM ACT 2615'). [] when
    the address's postcode is shown, or no address is."""
    postcode = persona.get("postcode", "")
    shown = list(dict.fromkeys(" ".join(m.group(0).replace(",", " ").split()) for m in STATE_POSTCODE_SHOWN.finditer(text)))
    if not postcode or not shown or any(s.endswith(postcode) for s in shown):
        return []
    return shown[:3]


SUGGESTION_MATCH = "matches the delivery address: pick this one"


def conflict_note(value: str, wanted: str) -> str:
    """The element list's note on a field that contradicts the address: "the delivery address's is ACT: change it"."""
    return f"the delivery address's is {wanted}, not '{value[:30]}': change it"


def _conflict_line(dom: dict[str, Any], controls: Sequence[Any], persona: dict[str, str]) -> str:
    """The form-state line on fields that contradict the address; after the page rejected it, that comes first."""
    conflicts = address_conflicts(controls, persona)
    if not conflicts:
        return ""
    parts = [f"'{address_label(c) or _control_name(c)}' is '{value[:30]}' but the address's is {wanted}: set it to {wanted}"
             for c, value, wanted in conflicts[:3]]  # fmt: skip
    said = [str(e) for e in dom.get("page_errors") or []] + [str(c.get("error") or "") for c in controls
                                                              if isinstance(c, dict)]  # fmt: skip
    if any(ADDRESS_REJECTED.search(text) for text in said):
        return "- The page rejected the address. " + "; ".join(parts)
    return "- Filled in by the page, not matching the delivery address: " + "; ".join(parts)



def form_state(
    dom: dict[str, Any], persona: dict[str, str] | None = None, url: str = "", address_pending: bool = False
) -> str:
    """What the DOM scan knows and the observed descriptions do not: field errors first, an unfinished address
    lookup, required fields still empty, fields already filled, option groups with nothing chosen yet (on a product
    page, or while a submit button is disabled), disabled and available submit buttons, current selections and what
    is inside an open dialog. One line per non-empty category."""
    persona = persona or {}
    # A recommendation block's fields are another product's (Target's 'Often Bought Together' size dropdowns).
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict) and not c.get("cross_sell")]
    gaps = form_gaps(controls, persona)
    empty_required, disabled_buttons = gaps.empty_required, gaps.disabled_buttons
    # The options of an open suggestion / autocomplete list (outside a dialog): something to pick, not a selection.
    # The highlighted one carries aria-selected, so it must not read as 'Already selected'.
    suggestions = [c for c in controls if c.get("role") == "option" and not c.get("in_dialog") and _can_choose(c)]
    # Option groups (size, colour) say something only where an option must be picked before going on: on a
    # product page, or while a submit-like button is disabled. Elsewhere (homepages, category filter sidebars) they
    # would be noise.
    choose_options = is_product_page(dom, url) or any(
        _is_button(c) and (SUBMIT_TEXT.search(_control_name(c)) or ADD_TO_CART.search(_control_name(c)))
        for c in disabled_buttons
    )
    unchosen = _unchosen_groups(controls) if choose_options else ""
    selected = [
        c for c in controls
        if c.get("checked") and (_is_choice(c) or (choose_options and _is_single_choice(c)))
        and (c not in suggestions or (choose_options and c.get("group")))
    ]  # fmt: skip
    prompting = [c for c in controls if _shows_prompt(c) and c not in empty_required]
    in_dialog = [c for c in controls if c.get("in_dialog")]
    submits = [c for c in controls if _is_button(c) and not c.get("disabled") and SUBMIT_TEXT.search(_control_name(c))]
    lines = _gap_lines(gaps, address_pending, _page_error_lines(dom))
    lines[:0] = _blocker_lines(dom, controls, url)
    if conflicts := _conflict_line(dom, controls, persona):
        lines.insert(0, conflicts)
    if suggestions:
        line = f"- Open suggestions (pick one to set the field, or press Escape to close the list): {_names(suggestions, 3)}"
        if match := next((c for c in suggestions if matches_address(_control_name(c), persona)), None):
            line = (f"- A suggestion list is open over the form: pick the one matching the delivery address "
                    f"('{_control_name(match)}'), or press Escape; it covers what is below it")  # fmt: skip
        lines.append(line)
    if prompting:
        lines.append(f"- Fields still showing a prompt, not a value (unfilled): {_names(prompting, 6)}")
    lines.extend(_filled_lines(controls, persona))
    if submits:
        lines.append(f"- Submit-like buttons available: {_names(submits, 4)}")
    if disabled_buttons:
        lines.append(f"- Disabled buttons: {_names(disabled_buttons, 6)}")
    if unchosen:
        lines.append(f"- Options not chosen yet: {unchosen}")
    lines.extend(_unavailable_lines(controls, choose_options))
    if chosen := list(dict.fromkeys(n for c in selected if (n := _option_name(c)))):
        more = f" (+{len(chosen) - 8} more)" if len(chosen) > 8 else ""
        lines.append(f"- Already selected: {'; '.join(chosen[:8])}{more}")
    if in_dialog:
        lines.append(f"- Inside an open dialog: {_names(in_dialog, 8)}")
    if hidden := int(dom.get("a11y_hidden_count") or 0):
        lines.append(
            f"- Note: {hidden} visible controls are hidden from the accessibility tree; the observed-element list may "
            "be missing them. Trust this form state."
        )
    return "\n".join(lines) or NOTHING_FOUND


def _shown(text: str, limit: int = 40) -> str:
    text = " ".join(str(text or "").split())
    return f"{text[:limit]}…" if len(text) > limit else text


# A cart panel or page that says the add to cart did not take: "Your Bag is empty", "0 items".
EMPTY_CART = re.compile(
    r"\b(?:your\s+)?(?:shopping\s+)?(?:cart|bag|basket|trolley)\s+is\s+(?:currently\s+)?empty\b"
    r"|\bno\s+(?:items|products)\s+in\s+your\s+(?:shopping\s+)?(?:cart|bag|basket|trolley)\b"
    r"|\b(?:cart|bag|basket|trolley)\s*\(\s*0\s*\)|\b0\s+items?\b",
    re.IGNORECASE,
)
PROGRESS_BUTTON = re.compile(r"^(?:continue|next|proceed)(?:\s+to\s+(?:checkout|cart|bag))?$", re.IGNORECASE)
EMPTY_PANEL_LINE = (
    "The cart panel says the bag is empty: the add to cart did not work. Don't go to checkout from it; go back to "
    "the product, choose any option it still needs, and add it again."
)


def popup_kind(dom: dict[str, Any]) -> str:
    """What the open popup or panel is for, from its text and buttons: 'empty' (a cart that says it is empty: the add
    to cart failed), 'progress' (a cart panel or step with Checkout / View cart / Continue: use it), 'obstacle'
    (anything else: a newsletter, promo, perks or cookie box, closed). '' when no popup is open."""
    if not dom.get("overlay"):
        return ""
    text = f"{dom.get('overlay_long') or ''} {dom.get('overlay_text') or ''}"
    if EMPTY_CART.search(text):
        return "empty"
    buttons = popup_buttons(dom)
    if any((CART_PANEL_WORDS.search(b) and len(b) <= 30) or PROGRESS_BUTTON.match(b) for b in buttons):
        return "progress"
    return "obstacle"


SOME_ITEMS = re.compile(r"\b(?:total\s+)?[1-9]\d*\s+items?\b", re.IGNORECASE)


def cart_is_empty(dom: dict[str, Any], url: str = "") -> bool:
    """The open cart panel, or the cart page itself (its headings), says the cart is empty."""
    if popup_kind(dom) == "empty":
        return True
    path = urlsplit(url or str(dom.get("url") or "")).path
    headings = [str(h) for h in dom.get("headings") or []]
    # A count of items anywhere says the cart holds them: Anaconda's checkout shows 'CLICK AND COLLECT 0 items'
    # beside 'HOME DELIVERY 1 item', and the run was sent back to the product page from the delivery step.
    if any(SOME_ITEMS.search(h) for h in headings):
        return False
    return bool(CART_PATH.search(path)) and any(EMPTY_CART.search(h) for h in headings)


def overlay_line(dom: dict[str, Any], cart_panel: bool = False) -> str:
    """The decision prompt's 'Overlay visible' value: no, yes, or yes with the popup's text when the scan found one
    by its geometry (a fixed box with a close control that no popup / modal / cookie selector names). A cart panel
    is used, not closed; an empty one says the add to cart failed."""
    if not dom.get("overlay"):
        return "no"
    text = _shown(str(dom.get("overlay_text") or ""))
    if popup_kind(dom) == "empty":
        return f"yes ('{text}'; the cart is empty: the add to cart did not work)"
    if not text:
        return "yes"
    if cart_panel:
        return f"yes ('{text}'; a cart panel: use its buttons, do not close it)"
    return f"yes ('{text}'; close it before clicking anything under it)"


# A cart drawer's own buttons. A scanned control's whole text, or words anywhere in a short observed description that
# says it is a button or link ('Navigate to checkout button available'); not the header's cart icon or menu.
CART_PANEL_BUTTON = re.compile(r"^(?:checkout|check out|view cart|review cart|view bag|go to cart)$", re.IGNORECASE)
CART_PANEL_WORDS = re.compile(r"\b(?:checkout|check out|view cart|review cart|view bag|go to cart)\b", re.IGNORECASE)
BUTTON_OR_LINK = re.compile(r"\b(?:button|link)\b", re.IGNORECASE)
NOT_IN_PANEL = re.compile(r"\bheader\b|\bnavigation\b|\bnav\b|\bmenu\b|\bicon\b", re.IGNORECASE)
CART_DESCRIPTION_MAX = 120
CLOSE_LABEL = re.compile(r"^(?:×|✕|✖|x|close|dismiss|no thanks|not now|maybe later)$|\bclose\b", re.IGNORECASE)
COVERED_BY = re.compile(r"^covered by '(.*)'$", re.DOTALL)


def described_cart_button(description: str) -> str | None:
    """The cart-panel label a short observed description names as a button or link ('Review cart button that previews
    the items' -> 'Review cart'), None if it names none (or is the header's cart icon or a menu)."""
    text = " ".join(str(description or "").split())
    if len(text) > CART_DESCRIPTION_MAX or not BUTTON_OR_LINK.search(text) or NOT_IN_PANEL.search(text):
        return None
    found = CART_PANEL_WORDS.search(text)
    return None if found is None else found.group(0)[:1].upper() + found.group(0)[1:]


def popup_buttons(dom: dict[str, Any]) -> list[str]:
    """The names of the buttons the DOM scan found inside the open popup or panel (`popup_controls`), in order."""
    names: list[str] = []
    for control in dom.get("popup_controls") or []:
        if not isinstance(control, dict):
            continue
        name = " ".join(str(control.get("text") or control.get("label") or "").split())[:40]
        if name and name not in names:
            names.append(name)
    return names


MIN_COVER_TEXT = 20  # a cover with less text, over a single element, is a sticky link or icon, not a popup


def _covered_text(observed: Observation) -> str | None:
    """What covers the observed elements flagged 'covered by ...' (the first popup's text), None if none is. A cover
    with a few words over one element only is not a popup: a fixed 'Back' link over an order summary's 'Edit' was
    reported as 'A popup covers the page ('Back')', and the model pressed Back to the cart three times."""
    covers: dict[str, int] = {}
    for _, reason in sorted(observed.blocked.items()):
        if (found := COVERED_BY.match(reason)) is not None:
            covers[found.group(1)] = covers.get(found.group(1), 0) + 1
    found_popup = bool(observed.dom.get("popup_controls"))  # the scan found a popup with its own buttons
    for text, count in covers.items():
        if found_popup or count > 1 or len(text) > MIN_COVER_TEXT:
            return text
    return None


def _panel_choices(observed: Observation) -> tuple[list[str], list[str]]:
    """The covering panel's cart buttons and close controls: from the DOM scan's popup controls, else from the observed
    elements that are not flagged (whatever is not under the panel is in it or beside it)."""
    buttons = popup_buttons(observed.dom)
    if buttons:
        cart = [b for b in buttons if CART_PANEL_WORDS.search(b) and len(b) <= 30]
        return cart, [b for b in buttons if CLOSE_LABEL.search(b)]
    cart, closes = [], []
    for index, action in enumerate(observed.actions[:DESCRIBE_LIMIT]):
        if index in observed.blocked or index in observed.unavailable:
            continue
        description = " ".join(str(getattr(action, "description", "") or "").split())
        if (label := described_cart_button(description)) is not None:
            cart.append(label)
        elif CLOSE_LABEL.search(description) and BUTTON_OR_LINK.search(description):
            closes.append(_shown(description))
    return list(dict.fromkeys(cart)), list(dict.fromkeys(closes))


def is_cart_panel(observed: Observation) -> bool:
    """A cart panel (drawer) with something in it is open: the scan's popup holds a Checkout / Review cart button,
    and does not say the cart is empty."""
    return (
        bool(observed.dom.get("overlay"))
        and popup_kind(observed.dom) != "empty"
        and any(CART_PANEL_WORDS.search(b) and len(b) <= 30 for b in popup_buttons(observed.dom))
    )


def panel_line(observed: Observation) -> str:
    """One line above the observed elements, when some are covered by a popup or panel (or a cart panel is open):
    what covers them and which of its buttons to use. '' otherwise. A cart panel is used, never closed; another popup
    is closed with its own close control."""
    if popup_kind(observed.dom) == "empty":
        return EMPTY_PANEL_LINE
    covered = _covered_text(observed)
    if covered is None and not is_cart_panel(observed):
        return ""
    text = _shown(covered if covered is not None else str(observed.dom.get("overlay_text") or ""))
    cart, closes = _panel_choices(observed)
    if cart:
        labels = " / ".join(f"'{label}'" for label in cart[:2])
        return f"A cart panel is open ('{text}'): use its {labels} button. Don't close it."
    if covered is None:
        return ""
    if closes:
        return f"A popup covers the page ('{text}'): close it with its '{closes[0]}' button."
    return f"A popup covers the page ('{text}'); its buttons aren't in the list: scroll, or look for its close button."


STORE_FOR_STOCK_LINE = (
    "- Store picker: this sets the store for stock checks only; still choose home delivery in the cart and checkout. "
    "Type %postcode% into its field, run its search (its search icon, or Enter), choose the first store, then add the "
    "item. A store set here is a region for prices and stock, not a pickup"
)


def _form_state_text(observed: Observation, context: dict[str, Any]) -> str:
    """The form state, with the delivery-method line on a retail checkout that offers home delivery and collection."""
    state = form_state(observed.dom, context.get("persona") or {}, observed.url, bool(context.get("address_pending")))
    # The delivery method is chosen in the bag or at checkout: on a product page its widget ('Delivery options',
    # 'Click & Collect not selected') is not a step before 'Add to cart' (City Beach: the model left the product for a
    # store selector it could not leave).
    on_product = is_product_page(observed.dom, observed.url)
    if observed.dom.get("delivery_minimum"):  # remembered for the bag page, which may not show it
        context["delivery_minimum"] = str(observed.dom["delivery_minimum"])
    lines = [line for line in ("" if on_product else delivery_method_line(observed.dom, context.get("archetype")),
                               delivery_minimum_line(observed.dom, context.get("archetype"),
                                                     str(context.get("delivery_minimum") or "")),
                               location_way_line(observed.dom),
                               STORE_FOR_STOCK_LINE if context.get("store_picker_for_stock") else "",
                               (context.get("undeliverable") or Undeliverable()).line(context.get("archetype")),
                               (context.get("typed_fields") or TypedFields()).line())
             if line]  # fmt: skip
    if lines:
        return "\n".join(lines if state == NOTHING_FOUND else [state, *lines])
    return state


def _decision_prompt(observed: Observation, history: Sequence[str], context: dict[str, Any]) -> str:
    panel = panel_line(observed)
    return DECISION_PROMPT.format(
        strategy=_strategy_block(str(context.get("strategy") or "")),
        ignore_extra=ignore_clause(context.get("archetype")),
        data=_data_lines(context),
        url=observed.url,
        headings="; ".join(observed.dom.get("headings") or []) or "(none)",
        overlay=overlay_line(observed.dom, cart_panel=is_cart_panel(observed)),
        form_state=_form_state_text(observed, context),
        panel=f"{panel}\n" if panel else "",
        stage_hint=f"TAKING TOO LONG: {hint}\n\n" if (hint := str(context.get("stage_hint") or "")) else "",
        elements=observed.describe(),
        history="\n".join(f"- {h}" for h in history[-6:]) or "(none yet)",
    )


def persona_variables(instruction: str | None, persona: dict[str, str]) -> dict[str, str]:
    """The %name% placeholders an instruction uses (any case), keyed by their persona key, with their values
    (substituted by Stagehand, never prompted)."""
    if not instruction:
        return {}
    used = {key for m in PLACEHOLDER.finditer(instruction) if (key := _persona_key(m.group(1), persona)) is not None}
    return {key: value for key, value in persona.items() if key in used}


# A label the instruction quotes: 'Continue' or "Add to cart". The opening quote must start a word and the closing
# one end it, so apostrophes inside a label ("Don't add") stay part of it.
QUOTED_LABEL = re.compile(r"""(?:^|(?<=[\s(]))['"‘“](.+?)['"’”](?=$|[\s.,;:!?)])""")
WORD = re.compile(r"[a-z0-9$]+")


# A close control labelled by a symbol alone (a multiplication sign, a heavy x, a lone 'x'): it has no word to match, so
# it reads as 'close' on both sides (an instruction naming the sign was refused eight times beside the listed link).
CLOSE_SYMBOL = re.compile(r"[×✕✖]|(?<![\w'])[xX](?![\w'])|(?<=')[xX](?=')")


def _close_word(text: str) -> str:
    return CLOSE_SYMBOL.sub(" close ", text)


def target_matches_instruction(instruction: str, description: str) -> bool:
    """False only when the instruction quotes labels and the chosen element's description shares too few words with
    every one of them: then the index and the instruction point at different elements. No quoted label: no check."""
    labels = [_close_word(label) for label in QUOTED_LABEL.findall(instruction or "")]
    if not labels:
        return True
    described = set(WORD.findall(_close_word(description).lower()))
    for label in labels:
        words = [w for w in WORD.findall(label.lower()) if len(w) > 2 or w.isdigit()] or WORD.findall(label.lower())
        if words and sum(w in described for w in words) / len(words) >= 0.5:
            return True
    return False


CLICK_VERB = re.compile(r"^\W*(?:click|press|tap|open)\b", re.IGNORECASE)
TYPE_VERB = re.compile(r"^\W*(?:type|enter|fill)\b", re.IGNORECASE)
TYPED_WITH = re.compile(r"\bwith\b(?=\s*['\"‘“])", re.IGNORECASE)
INTO = re.compile(r"\b(?:into|in|to|on)\b", re.IGNORECASE)


def typed_text(instruction: str | None) -> str | None:
    """What a typing instruction types: its first placeholder (%address%) if it has one, else the first quoted string
    after the verb ("Type 'Sydney' into ..." -> Sydney; apostrophes inside stay: 'O'Brien'), or after "with" in "Fill
    the 'City' field with 'Sydney'". None for any other
    instruction, a typing one that quotes nothing, or one whose only quotes name the field ("Type the relevant
    suburb into the 'Suburb' field"): typing that would type the field's own label."""
    verb = TYPE_VERB.search(instruction or "")
    if verb is None or instruction is None:
        return None
    rest = instruction[verb.end() :]
    if (placeholder := PLACEHOLDER.search(rest)) is not None:
        return placeholder.group(0)
    if (with_ := TYPED_WITH.search(rest)) is not None:
        rest = rest[with_.end() :]  # "Fill the 'Email' field with 'a'": the text comes after "with", not the label
    quoted = QUOTED_LABEL.search(rest)
    if quoted is None or INTO.search(rest[: quoted.start()]):
        return None  # "Type the relevant suburb into the 'Suburb' field": the quotes name the field, not the text
    return quoted.group(1)


NO_TYPED_TEXT = (
    "say exactly what to type: a placeholder from the test data (e.g. %email%) or text in quotes, e.g. "
    "\"Type 'Sydney' into the 'City' field\""
)
# Fields an address lookup fills by itself once its suggestion is chosen.
ADDRESS_FIELD_PART = re.compile(
    r"\b(?:suburb|city|town|post\s*code|postal\s*code|zip|state|territory|province)\b", re.IGNORECASE
)
ADDRESS_WORD = re.compile(r"\baddress\b", re.IGNORECASE)
NOT_LOOKUP_ADDRESS = re.compile(r"\be-?mail\s*address\b|\baddress\s*line\s*[2-9]\b|\bline\s*[2-9]\b", re.IGNORECASE)
LOOKUP_WORDING = re.compile(
    r"start typing|address\s*(?:finder|lookup|search)|(?:find|search\s*(?:for)?)\s*(?:your\s*|an?\s*)?address",
    re.IGNORECASE,
)


def address_lookup(dom: dict[str, Any]) -> dict[str, Any] | None:
    """The page's address lookup field: a text input named 'address' (not an email address or address line 2) that
    searches as you type (a combobox, aria-autocomplete, a datalist, a search icon: the scan's `lookup`) or says so
    ('Start typing your address'). None if the page has none."""
    for control in dom.get("controls") or []:
        if not isinstance(control, dict):
            continue
        name = f"{control.get('label') or ''} {control.get('text') or ''}"
        if not ADDRESS_WORD.search(name) or NOT_LOOKUP_ADDRESS.search(name):
            continue
        if control.get("tag") != "input" and control.get("role") != "combobox":
            continue
        if control.get("lookup") or control.get("role") == "combobox" or LOOKUP_WORDING.search(name):
            return control
    return None


def field_label(control: dict[str, Any]) -> str:
    """A scanned field's name as a shopper would read it: the first part of its label ('Address')."""
    first = next((part.strip() for part in str(control.get("label") or "").split("|") if part.strip()), "")
    return first[:40] or "Address"


def typed_field(instruction: str, target: Any = None) -> str:
    """What the typing instruction types into: the chosen element's description, else the labels it quotes other
    than the typed text ("Type '2615' into the 'Postcode' field" -> Postcode)."""
    description = str(getattr(target, "description", "") or "") if target is not None else ""
    if description:
        return description
    typed = typed_text(instruction)
    return " ".join(label for label in QUOTED_LABEL.findall(instruction or "") if label != typed)


def address_part_message(lookup: dict[str, Any]) -> str:
    return (
        f"don't type the suburb, state or postcode: type %address% into the '{field_label(lookup)}' field, choose its "
        "suggestion, and these fill themselves. If the site asks 'Is this address correct?', click 'Yes, use this "
        "address'"
    )


ADDRESS_PART_KEYS = frozenset({"street_address", "street_number", "street_name", "suburb", "state", "postcode"})
# A field for the street number alone, or the street name alone ('Street number', 'House no.', 'Street name').
STREET_NUMBER_FIELD = re.compile(r"\b(?:street|house|building|unit)\s*(?:no\b\.?|number|#)|^\W*(?:no\.?|number)\W*$",
                                 re.IGNORECASE)  # fmt: skip
STREET_NAME_FIELD = re.compile(r"\bstreet\s*name\b", re.IGNORECASE)
STREET_NUMBER_WORD = re.compile(r"\b(?:number|no\b\.?)|#", re.IGNORECASE)


# An address's optional second line: 'Address line 2', 'Apartment, suite, etc.', 'Building name'. 'Unit' alone counts
# only without 'street' beside it ('Unit and street address' is the first line).
SECOND_LINE = re.compile(
    r"\b(?:address\s*)?line\s*2\b|\baddress\s*2\b|apartment|\bsuite\b|\bapt\b|building|\bunit\b|\bflat\b"
    r"|\bfloor\b|\bc/o\b|care\s+of",
    re.IGNORECASE,
)
UNIT_WORD = re.compile(r"\bunit\b", re.IGNORECASE)
STREET_WORD = re.compile(r"\bstreet\b", re.IGNORECASE)
SECOND_LINE_REFUSAL = (
    "that field is the address's optional second line (apartment, unit, building): leave it empty; {typed} goes in "
    "the first address line"
)


def street_part_refusal(instruction: str, target: Any, persona: dict[str, str]) -> str | None:
    """The refusal for typing the whole street line (or the whole address) into a field for its number or its name
    alone; None otherwise, and when the persona has no split street."""
    typed = (typed_text(instruction) or "").lower()
    if typed not in ("%street_address%", "%address%"):
        return None
    field = typed_field(instruction, target)
    if SECOND_LINE.search(field) and not (UNIT_WORD.search(field) and STREET_WORD.search(field)):
        return SECOND_LINE_REFUSAL.format(typed=typed)
    if "street_number" not in persona:
        return None
    if STREET_NAME_FIELD.search(field) and STREET_NUMBER_WORD.search(field):
        return None  # one field for both: 'Street name and number'
    for part, pattern in (("street_number", STREET_NUMBER_FIELD), ("street_name", STREET_NAME_FIELD)):
        if pattern.search(field):
            return f"that field takes only the street's {part.split('_')[1]}: type %{part}% into it, not {typed}"
    return None


def address_part_refusal(instruction: str, target: Any, dom: dict[str, Any]) -> str | None:
    """The refusal for typing a suburb, city, state or postcode by hand on a page with an address lookup (into a
    field named so, or as one of the address-part placeholders); None when the step is fine (it types %address%, the
    field is the address itself, or there is no lookup)."""
    typed = (typed_text(instruction) or "").lower()
    if typed == "%address%":
        return None
    lookup = address_lookup(dom)
    if lookup is None or lookup_gave_no_parts(lookup):
        return None
    if lookup.get("lookup") == "icon" and lookup.get("role") != "combobox" and not LOOKUP_WORDING.search(
        f"{lookup.get('label') or ''} {lookup.get('text') or ''}"
    ):
        return None  # only a search icon beside it: not a sure lookup, so the parts may be typed
    if typed.strip("%") in ADDRESS_PART_KEYS:
        return address_part_message(lookup)
    field = typed_field(instruction, target)
    if not ADDRESS_FIELD_PART.search(field) or ADDRESS_WORD.search(field):
        return None
    return address_part_message(lookup)


def lookup_gave_no_parts(lookup: dict[str, Any]) -> bool:
    """The address lookup already holds a value, yet the page still has a postcode, suburb or state to fill: no
    suggestion filled them (none appeared, or the field only looks like a lookup), so they are typed by hand."""
    return bool(str(lookup.get("value") or "").strip())


# ---------------------------------------------------------------------------
# Home delivery on a retail order
# ---------------------------------------------------------------------------
# The prompts say "always home delivery" and Myer runs still clicked 'Free Click & Collect' (a promo-bar link),
# 'Pickup option' and 'Deliver my items to a collection point'. On a retail order a step that chooses collection is
# refused, with the page's own delivery option named. Ticketing and booking are left alone: their 'collect' can be
# the only option (box-office pickup).
RETAIL_ARCHETYPES = frozenset({SiteArchetype.CATALOG_RETAIL, SiteArchetype.LOCATION_DELIVERY})
COLLECTION = re.compile(
    r"\bclick\s*(?:&|and|\+|'?n'?)\s*collect|\breserve\s*(?:&|and|\+)\s*collect|\bpick\s*-?\s*up\b"
    r"|\bcollect(?:ion)?\s+(?:in|from|at)\s+(?:the\s+|a\s+|your\s+)?store|\bcollection\s+(?:point|store)"
    r"|\bparcel\s*(?:locker|point|pick\s*-?\s*up)|\bin[\s-]*store\s+(?:pick|collect)|\bstore\s+pick"
    r"|\bkerbside\b|\bcurbside\b|\bdrive[\s-]*(?:thru|through|up)\b"
    r"|\b(?:select|choose|find|change|set)\s+(?:a\s+|your\s+|my\s+|the\s+)?store\b|\bstore\s*(?:finder|locator)"
    r"|\bcheck\s+store\s+stock",
    re.IGNORECASE,
)
HOME_DELIVERY = re.compile(
    r"\bdeliver(?:y|ed|ies)?\b|\bship(?:ping)?\b(?!\s+(?:from|by)\b)|\bsend\s+(?:it\s+)?to\s+(?:my\s+)?address|\bcourier",
    re.IGNORECASE,
)
# A step that closes or declines a collect offer chooses nothing.
DECLINES = re.compile(
    r"\b(?:close|dismiss|decline|no\s+thanks|not\s+now|skip|cancel|hide|collapse)\b|[×✕✖]", re.IGNORECASE
)
# Clauses naming what is NOT chosen ("'Delivery' instead of 'Click & Collect'"), each up to the next '.' or ';'.
NOT_CHOSEN = re.compile(
    r"\b(?:instead\s+of|rather\s+than|(?:an\s+)?alternative\s+to|not|never|other\s+than|over)\b[^.;]*",
    re.IGNORECASE,
)
# Buttons that are not a delivery method even when they say 'delivery' or 'collect': steps, edits and promos
# ('Proceed to Delivery Options', 'Free Click & Collect' in a promo bar, 'Black Friday: free delivery').
NOT_AN_OPTION = re.compile(
    r"\b(?:continue|proceed|next|save|submit|checkout|check\s*out|go\s+to|edit|change|update|apply|add|learn|more"
    r"|info|details|black\s+friday|free|sale|offers?|deals?|promo|onepass)\b",
    re.IGNORECASE,
)


ELEMENT_FOR = re.compile(r"['‘\"][^'’\"]+['’\"]\s+(?:[a-z]+\s+){0,2}?[a-z]+\s+for\s+['‘\"]", re.IGNORECASE)


def clicked_labels(instruction: str) -> list[str]:
    """The labels an instruction quotes that name what it acts on. An element list entry, "'Add to Cart' button for
    'Click & Collect Bonus $5 voucher'", acts on its first label: the one after 'for' is only the text near it."""
    labels = QUOTED_LABEL.findall(instruction or "")
    return labels[:1] if ELEMENT_FOR.search(instruction or "") else labels


def collection_choice(instruction: str, target: Any = None) -> str | None:
    """What a step chooses that is click and collect, store pickup or a collection point, shortened; None when it
    chooses no such thing. Typing steps never match, and neither do steps that close or decline the offer or only
    name it as what is not chosen. The labels the instruction quotes are checked (the whole instruction when it
    quotes none), and a dropdown choice's option; the chosen element's description only when nothing is quoted."""
    if TYPE_VERB.search(instruction or ""):
        return None
    chosen = NOT_CHOSEN.sub("", instruction or "")
    if DECLINES.search(chosen):
        return None
    labels = clicked_labels(chosen)
    texts = list(labels) or [chosen]
    arguments = list(getattr(target, "arguments", None) or []) if target is not None else []
    if str(getattr(target, "method", "") or "") == "selectOptionFromDropdown" and arguments:
        texts.append(str(arguments[0]))
    if not labels and target is not None:
        description = str(getattr(target, "description", "") or "")
        if not DECLINES.search(description):
            texts.append(NOT_CHOSEN.sub("", description))
    for text in texts:
        if COLLECTION.search(text):
            return _shown(text, 60)
    return None


def _option_label(control: dict[str, Any]) -> str:
    option = str(control.get("option") or "").strip()
    return _shown(option if option.lower() not in MEANINGLESS_OPTION else _control_name(control), 60)


def _is_method_control(control: dict[str, Any]) -> bool:
    """A control that can be a delivery or collection method: a choice (radio, tab, option), or a button that is not
    a step, edit or promo (`NOT_AN_OPTION`). Never a link (a promo bar's 'Free Click & Collect')."""
    if control.get("tag") == "a" or control.get("role") == "link":
        return False
    if _is_choice(control) or control.get("choice"):
        return True
    return _is_button(control) and not NOT_AN_OPTION.search(_option_label(control))


def delivery_options(dom: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The page's delivery-method controls: (home delivery options, collection options), names in page order with
    choice controls (radios, tabs, options) first. Links are skipped (a promo bar's 'Free Click & Collect'), and so
    are disabled controls and buttons that are steps, edits or promos (`NOT_AN_OPTION`). Collect wins over delivery
    when a name says both ('Deliver my items to a collection point')."""
    delivery: list[tuple[bool, str]] = []
    collect: list[tuple[bool, str]] = []
    for control in dom.get("controls") or []:
        if not isinstance(control, dict) or control.get("disabled"):
            continue
        if not _is_method_control(control):
            continue
        choice = _is_choice(control) or bool(control.get("choice"))
        name = _option_label(control)
        entry = (not choice, name)
        if COLLECTION.search(name):
            collect.append(entry)
        elif HOME_DELIVERY.search(name):
            delivery.append(entry)

    def names(entries: list[tuple[bool, str]]) -> list[str]:
        return list(dict.fromkeys(name for _, name in sorted(entries, key=lambda e: e[0])))  # stable: page order kept

    return names(delivery), names(collect)


def _checked_option(dom: dict[str, Any], names: Sequence[str]) -> bool:
    return any(
        isinstance(c, dict) and c.get("checked") and _option_label(c) in names for c in dom.get("controls") or []
    )


UNAVAILABLE_WORDING = re.compile(r"\bunavailable\b|not\s+available|out\s+of\s+stock", re.IGNORECASE)


def _delivery_unavailable(dom: dict[str, Any]) -> str:
    """The name of a home-delivery choice the page shows as unavailable (disabled, or 'Unavailable' under it) when no
    other home-delivery choice is open, '' otherwise (Mecca: 'Delivery Unavailable' beside 'Click and Collect' for a
    store-only product; 'Express shipping' unavailable beside 'Standard delivery' is just a choice)."""
    shut = []
    for control in dom.get("controls") or []:
        if not isinstance(control, dict) or not _is_method_control(control):
            continue
        name = _option_label(control)
        text = f"{name} {control.get('text') or ''} {control.get('unavailable') or ''}"
        worded = UNAVAILABLE_WORDING.search(text)
        # The method already chosen is not shut: Supercheap renders the chosen 'Express Shipping' as a disabled radio,
        # and the model, told the item was collect-only, removed it three times.
        if control.get("checked") and not worded:
            continue
        if (
            HOME_DELIVERY.search(name)
            and not COLLECTION.search(name)
            and (control.get("disabled") or control.get("unavailable") or worded)
        ):
            shut.append(name)
    # Only beside an open collection choice: a checkout's greyed-out step tab ('2. DELIVERY OPTIONS', not reached yet,
    # Sephora) is not a delivery method the bag cannot have.
    delivery, collect = delivery_options(dom)
    return shut[0] if shut and collect and not [d for d in delivery if d not in shut] else ""


def delivery_method_line(dom: dict[str, Any], archetype: Any) -> str:
    """The form state's delivery-method line on a retail page that offers both home delivery and collection; ''
    otherwise. "If it is not selected yet": Myer's tabs show which one is chosen only by their style. When home
    delivery is shown but unavailable for this bag, the way on is a different product, as for one out of stock."""
    if archetype not in RETAIL_ARCHETYPES:
        return ""
    if said := _not_deliverable_text(dom):
        return (
            f"- Delivery: the page says '{_shown(said, 100)}'. This item can't be delivered: go back to the bag, remove "
            "it, and choose a different product; never collect"
        )
    if unavailable := _delivery_unavailable(dom):
        return (
            f"- Delivery method: '{unavailable}' is unavailable for this bag (the item is collect-only). Remove the "
            "item, go back and choose a different product that can be delivered; never collect"
        )
    delivery, collect = delivery_options(dom)
    if not delivery or not collect:
        return ""
    if _checked_option(dom, collect):
        return (
            f"- Delivery method: '{collect[0]}' is selected; switch to '{delivery[0]}' (home delivery only, never "
            "collect)"
        )
    if _checked_option(dom, delivery):
        return f"- Delivery method: '{delivery[0]}' is selected (keep it; never '{collect[0]}')"
    return f"- Delivery method: choose '{delivery[0]}' (home delivery) if it is not selected yet; never '{collect[0]}'"


MONEY = re.compile(r"\$\s?([\d,]+(?:\.\d+)?)")
SHORTFALL = re.compile(r"\$\s?[\d,.]+\s+more\s+to\b", re.IGNORECASE)  # 'Spend $8.01 more to qualify': what is missing


def _quantity_needed(said: str, subtotal: Any) -> str:
    """' to a quantity of 3 ($19.50, the bag holds $6.50)': the smallest count of the bag's one item that reaches the
    minimum the page states, from the bag's subtotal. '' when either amount is unknown."""
    try:
        amount = float(MONEY.findall(said)[0].replace(",", ""))
        each = float(str(subtotal or "").replace(",", ""))
    except (IndexError, ValueError):
        return ""
    if each <= 0:
        return ""
    target = each + amount if SHORTFALL.search(said) else amount
    count = max(2, math.ceil(round(target / each, 6)))
    return f" to a quantity of {count} (${count * each:.2f}; the bag holds ${each:.2f})"


def delivery_minimum_line(dom: dict[str, Any], archetype: Any, remembered: str = "") -> str:
    """On a retail page whose order is under the site's delivery minimum (the scan's `delivery_minimum`), the way
    on: more of the same item, not collection (a $6.99 item under a $15 minimum left only click and collect, which
    the retail profile never picks, and the run looped on 'Show delivery options'). The minimum is usually shown only
    at checkout, so on the bag page, where the quantity is changed, the one seen earlier (`remembered`) is repeated: the
    model went back to the bag twice and pressed 'Continue to check-out' again with the quantity unchanged."""
    if archetype not in RETAIL_ARCHETYPES:
        return ""
    if said := str(dom.get("delivery_minimum") or ""):
        return (
            f"- Delivery minimum: the page says '{said}'. Raise the quantity of the item in the bag (its '+' button or "
            f"quantity field, in the bag or on this page){_quantity_needed(said, dom.get('subtotal'))} until the order "
            "qualifies for home delivery, not another product; never switch to collection"
        )
    if remembered:
        return (
            f"- Delivery minimum: checkout said '{remembered}'. If the bag's total is still under that amount, raise this "
            f"item's quantity here (its '+' button or quantity field){_quantity_needed(remembered, dom.get('subtotal'))} "
            "until it qualifies before continuing to checkout"
        )
    return ""


# A page message asking for a postcode / location, and the control that opens the place to give it.
ASKS_LOCATION = re.compile(r"post\s*code|suburb|your\s+location|delivery\s+location|delivery\s+address", re.IGNORECASE)
LOCATION_FIELD = re.compile(r"post\s*code|suburb|location", re.IGNORECASE)
OPENS_LOCATION = re.compile(
    r"^(?:change|set|enter|add|update|edit)\s+(?:your\s+|my\s+|the\s+)?(?:delivery\s+)?(?:location|postcode|suburb)\b"
    r"|^deliver(?:y)?\s+to\b|^check\s+(?:postcode|stock|delivery)",
    re.IGNORECASE,
)


def location_way_line(dom: dict[str, Any]) -> str:
    """When the page asks for a postcode or location and shows no field for it, the control that opens one
    (Priceline's cart: 'Please enter your postcode to check stock availability', reached by 'Change location'; the
    model scrolled for a postcode field for 20 steps). '' otherwise."""
    if not any(ASKS_LOCATION.search(str(m)) for m in dom.get("page_errors") or []):
        return ""
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict)]
    fields = [c for c in controls if c.get("tag") in ("input", "select", "textarea")]
    if any(LOCATION_FIELD.search(str(c.get("label") or "")) for c in fields):
        return ""
    opener = next((c for c in controls if c.get("tag") not in ("input", "select", "textarea")
                   and OPENS_LOCATION.search(_control_name(c))), None)  # fmt: skip
    if opener is None:
        return ""
    return f"- Location: the page asks for it and shows no field; click '{_control_name(opener)}' to open one"


def collection_refusal(instruction: str, target: Any, dom: dict[str, Any], archetype: Any) -> str | None:
    """The refusal for a step that chooses click and collect, store pickup or a collection point on a retail order;
    None off retail, or when the step chooses no such thing."""
    if archetype not in RETAIL_ARCHETYPES or (picked := collection_choice(instruction, target)) is None:
        return None
    if said := _not_deliverable_text(dom):
        return (
            f"home delivery only, and this item can't be delivered (the page says '{_shown(said, 80)}'): go back to "
            "the bag, remove it, and choose a different product; never choose pickup"
        )
    delivery, _ = delivery_options(dom)
    named = f"'{delivery[0]}'" if delivery else ""
    choose = f"the home delivery option ({named})" if named else "the home delivery option"
    return (
        f"home delivery only: '{picked}' is click and collect / store pickup. Choose {choose} instead (Delivery, "
        "Home delivery, Ship to my address, Standard delivery) and never pick a store"
    )


def repeat_add_refusal(instruction: str, target: Any, dom: dict[str, Any], archetype: Any) -> str | None:
    """The refusal for pressing add to cart again on a retail order once the page says the item is in (a bag panel's
    'Added to your Bag', a mini-bag's "It's in the bag"): one run added the same item 25 times. None off retail, before
    the add, and for any other step."""
    if archetype not in RETAIL_ARCHETYPES or not (evidence := added_to_cart(dom)):
        return None
    named = clicked_name(instruction, target)
    if not CLICK_VERB.search(instruction or "") or not ADD_TO_CART.search(named) or ADDED_BUTTON.search(named):
        return None
    ways = [_control_name(c) for c in dom.get("controls") or [] if isinstance(c, dict) and is_cart_way(c)]
    way = " / ".join(f"'{w}'" for w in list(dict.fromkeys(ways))[:2]) or "the cart / bag link in the header"
    return f"the item is already in the bag (the page says '{_shown(evidence, 60)}'): click {way} instead of adding it again"


# A step that takes the item out of the bag ('Click the Remove button for ...', 'Delete item').
REMOVE_ITEM = re.compile(r"\b(?:remove|delete)\b", re.IGNORECASE)
# A delivery tab or method shown as a plain link or button ('Delivery', 'Home delivery', 'Standard Shipping').
DELIVERY_TAB = re.compile(r"^\s*(?:home\s+)?deliver(?:y|\s+to\s+(?:me|my\s+address))\s*$"
                          r"|^\s*(?:standard|express|regular|economy)\s+(?:shipping|delivery)\s*$", re.IGNORECASE)  # fmt: skip


# The page's own message that an item in the bag cannot be delivered ('Some items are not available for delivery.
# Please remove them below or select Click & Collect'): removing it is the way on.
NOT_DELIVERABLE = re.compile(
    r"not\s+(?:available|eligible)\s+for\s+(?:home\s+)?delivery|(?:cannot|can'?t)\s+be\s+(?:delivered|shipped)"
    r"|unavailable\s+for\s+(?:home\s+)?delivery|collect(?:ion)?[\s-]+only\b"
    r"|unable\s+to\s+(?:deliver|ship)\s+(?:it\s+|this\s+(?:item|order)\s+)?to\s+(?:this|the|your)\b"
    # 'All products in your bag are unavailable for Ship To Address'; a delivery tile's '1/1 items unavailable'
    r"|unavailable\s+for\s+(?:ship(?:ping)?|deliver(?:y)?)\b|\b\d+\s*/\s*\d+\s+items?\s+unavailable\b",
    re.IGNORECASE,
)


def _not_deliverable_text(dom: dict[str, Any]) -> str:
    """The page's own words that an item cannot be delivered, or ''. Read from the page's messages, an open popup,
    and anywhere in the page's text (`undeliverable`, scan_dom): a red line under a saved address card was in no
    list and the run re-added the same address twice."""
    texts = [*(dom.get("page_errors") or []), str(dom.get("overlay_text") or ""), str(dom.get("undeliverable") or "")]
    return next((str(t) for t in texts if NOT_DELIVERABLE.search(str(t))), "")


def _says_not_deliverable(dom: dict[str, Any]) -> bool:
    return bool(_not_deliverable_text(dom))


UNDELIVERABLE_STEER = (
    "remove it and choose a different kind of product priced over about $10; small cheap items are often collect-only"
)
# Typing the delivery address or its parts, and the clicks that choose the address or the delivery method again.
ADDRESS_TYPED = re.compile(r"%(?:address|street_address|street_number|street_name|suburb|postcode|state)%", re.IGNORECASE)
ADDRESS_CHOICE = re.compile(
    r"\b(?:use|deliver\s+to|ship\s+to|save)\s+(?:this\s+)?address\b|\bhome\s+delivery\b"
    r"|\b(?:standard|express|regular|economy)\s+(?:shipping|delivery)\b|^\s*deliver(?:y)?\s*$",
    re.IGNORECASE,
)


TYPED_METHODS = frozenset({"fill", "type"})
SEARCH_LIKE = re.compile(r"\bsearch\b|\bpromo|\bcoupon|\bvoucher|\bgift\s*card", re.IGNORECASE)


def _field_key(control: dict[str, Any]) -> str:
    label = str(control.get("label") or "").split(" | ")[-1]
    return " ".join(label.lower().split())


@dataclass
class TypedFields:
    """The fields typed into on this page, to tell the model when the page empties them again: one checkout re-drew
    its guest form after the address lookup and the given and family names it had typed were empty, while the run
    pressed CONFIRM four times."""

    url: str = ""
    typed: dict[str, str] = field(default_factory=dict)  # xpath -> the field's label key
    cleared: list[str] = field(default_factory=list)

    def record(self, decision: Any, observed: Any) -> None:
        """After a successful step: a typing step's field is remembered."""
        target = getattr(decision, "target", None)
        if str(getattr(target, "method", "") or "") not in TYPED_METHODS:
            return
        xpath = str(getattr(target, "selector", "") or "").removeprefix("xpath=")
        control = next((c for c in observed.controls if isinstance(c, dict) and c.get("xpath") == xpath), None)
        if control is None or control.get("lookup") or str(control.get("type") or "") == "search":
            return
        if (key := _field_key(control)) and not SEARCH_LIKE.search(key):
            if bare_url(observed.url) != self.url:
                self.url, self.typed = bare_url(observed.url), {}
            self.typed[xpath] = key

    def see(self, observed: Any) -> None:
        """One observed page: the remembered fields that are now empty (found by xpath, else by label)."""
        self.cleared = []
        if bare_url(observed.url) != self.url:
            self.url, self.typed = bare_url(observed.url), {}
            return
        fields = [c for c in observed.controls if isinstance(c, dict) and c.get("tag") in ("input", "textarea")]
        for xpath, key in self.typed.items():
            control = next((c for c in fields if c.get("xpath") == xpath), None) or next(
                (c for c in fields if _field_key(c) == key), None)
            if control is not None and not str(control.get("value") or "").strip():
                self.cleared.append(str(control.get("label") or key).split(" | ")[-1].strip()[:40])

    def line(self) -> str:
        if not self.cleared:
            return ""
        names = ", ".join(f"'{n}'" for n in dict.fromkeys(self.cleared))
        return (f"- Cleared by the page since you typed them: {names}. The form was re-drawn: type them again before "
                "pressing the step's button")


def clicked_name(instruction: str, target: Any) -> str:
    """What a click names: its first quoted label, else the target's own name, else the instruction."""
    labels = QUOTED_LABEL.findall(instruction or "")
    target_text = str(getattr(target, "description", "") or "") if target is not None else ""
    own = OWN_NAME.match(target_text)
    return str(labels[0]) if labels else (own.group("name") if own else target_text or instruction or "")


def bare_url(url: str) -> str:
    parts = urlsplit(url or "")
    return f"{parts.netloc}{parts.path}".rstrip("/").lower()


# A control's card, as the element list names it: "'Add to cart' button for 'Ice Cream Maker $29.00'".
CARD_CONTEXT = re.compile(r"\bfor '([^']+)'")

# A self-declaration of age next to a product's add button: never ticked (the user's decision, 2026-12-10).
AGE_DECLARATION = re.compile(
    r"\bi(?:'|’)?m\s+(?:18|eighteen)\b|\bi\s+am\s+(?:over\s+|at\s+least\s+)?(?:18|eighteen)\b"
    r"|\bover\s+(?:18|eighteen)\b(?!\s*(?:months?|mths?|kg|cm))|\b18\s*(?:\+(?!\s*(?:months?|mths?|m\b))"
    r"|years?\s+(?:of\s+age\s+)?or\s+(?:over|older))"
    r"|\bof\s+legal\s+(?:drinking\s+|purchasing\s+)?age\b|\bconfirm\s+(?:that\s+)?i\s+am\s+(?:an\s+)?adult\b",
    re.IGNORECASE,
)
AGE_LINE = (
    "- This product needs an age declaration (18+): never tick it. Go back and choose another product (not a knife, "
    "blade, lighter, aerosol, alcohol, tobacco or vape)"
)
AGE_TICK = "never tick an age declaration: this product is age-restricted (18+). Go back and choose another product"
AGE_PRODUCT = "'{name}' is age-restricted (18+, it asks for an age declaration): choose another product"


def age_declaration(controls: Sequence[Any]) -> str:
    """The name of an age self-declaration control ('I'm 18 or over'), '' if the page has none."""
    for control in controls:
        if not isinstance(control, dict):
            continue
        tick = _is_choice(control) or str(control.get("type") or "").lower() == "checkbox" or control.get("role") == "checkbox"
        if tick and AGE_DECLARATION.search(name := _control_name(control)):
            return name
    return ""


@dataclass
class AgeRestricted:
    """Products whose page asks for an age declaration, by product URL (and name): never ticked, never chosen again,
    as the undeliverable memory works."""

    items: dict[str, str] = field(default_factory=dict)  # product URL -> the product page's first heading

    def see(self, dom: dict[str, Any], url: str) -> None:
        if url and is_product_page(dom, url) and age_declaration(dom.get("controls") or []):
            headings = [str(h).strip() for h in dom.get("headings") or [] if str(h).strip()]
            self.items[bare_url(url)] = headings[0] if headings else ""

    def refuse(self, instruction: str, target: Any, observed: Observation | None, archetype: Any) -> None:
        """Refuse ticking an age declaration, adding a remembered product, or opening one again."""
        if archetype not in RETAIL_ARCHETYPES or not CLICK_VERB.search(instruction or ""):
            return
        name = clicked_name(instruction, target)
        description = str(getattr(target, "description", "") or "") if target is not None else ""
        if AGE_DECLARATION.search(f"{name} {description.split(' for ', 1)[0]}"):
            raise SelfExplainedRefusal(AGE_TICK)
        url = observed.url if observed is not None else ""
        if not self.items:
            return
        if bare_url(url) in self.items and ADD_TO_CART.search(name):
            raise SelfExplainedRefusal(AGE_PRODUCT.format(name=self.items[bare_url(url)] or "this product"))
        selector = str(getattr(target, "selector", "") or "").removeprefix("xpath=") if target is not None else ""
        controls = observed.controls if observed is not None else []
        for control in controls:
            if not isinstance(control, dict) or control.get("tag") != "a":
                continue
            if not ((selector and control.get("xpath") == selector) or (not selector and _control_name(control) == name)):
                continue
            path = urlsplit(str(control.get("href") or "")).path.rstrip("/").lower()
            for key, item in self.items.items():
                if (path and key.endswith(path)) or (item and item.lower() in _control_name(control).lower()):
                    raise SelfExplainedRefusal(AGE_PRODUCT.format(name=item or key))


@dataclass
class Undeliverable:
    """The products a page said cannot be delivered, by product URL. One checkout said 'we are unable to deliver to
    this address' and the run re-entered the address to the step limit; another run picked three cheap collect-only
    items in a row; a third site would not ship a $4 item: the item has to change, not the address."""

    names: dict[str, str] = field(default_factory=dict)  # product URL -> the product page's first heading
    items: dict[str, str] = field(default_factory=dict)  # product URL -> name, of items that cannot be delivered
    said: str = ""
    showing: dict[str, str] = field(default_factory=dict)  # page URL -> its not-deliverable message, last look

    def see(self, dom: dict[str, Any], url: str, product_url: str) -> None:
        """One observed page: a product page's name is remembered; a not-deliverable message that this page did not
        show last time marks the last product seen. The same message still on the same page (an old item's, left in
        the cart while another product was added) marks nothing new."""
        headings = [str(h).strip() for h in dom.get("headings") or [] if str(h).strip()]
        if url and headings and is_product_page(dom, url):
            self.names[bare_url(url)] = headings[0]
        said = _not_deliverable_text(dom)
        page = bare_url(url)
        if said and product_url and (said != self.showing.get(page) or not self.items):
            self.items[bare_url(product_url)] = self.names.get(bare_url(product_url), "")
            self.said = said
        self.showing[page] = said

    def _item(self) -> str:
        key, name = next(reversed(self.items.items()))
        return f"'{name}' ({key})" if name else key

    def line(self, archetype: Any) -> str:
        """The prompt line once an item could not be delivered; '' before, and off retail."""
        if archetype not in RETAIL_ARCHETYPES or not self.items:
            return ""
        return f"- Not deliverable: the page said '{_shown(self.said, 80)}' for {self._item()}; {UNDELIVERABLE_STEER}"

    def refusal(self, instruction: str, target: Any, dom: dict[str, Any], url: str, archetype: Any) -> str | None:
        """The refusal for delivering the same item again: adding it again, re-entering the address while the page
        still says it cannot be delivered, or choosing the address or delivery method again. None otherwise."""
        if archetype not in RETAIL_ARCHETYPES or not self.items:
            return None
        clicking = bool(CLICK_VERB.search(instruction or ""))
        name = clicked_name(instruction, target)
        here = self.names.get(bare_url(url), "")
        same_product = bare_url(url) in self.items or (bool(here) and here in self.items.values())
        description = str(getattr(target, "description", "") or "") if target is not None else ""
        if (card := CARD_CONTEXT.search(description)) is not None:
            # An add on a product card is that card's product: refused only when the card is the undeliverable item
            # (a search page's other card was refused as the knife set's 'cannot be delivered').
            names = [n.lower() for n in self.items.values() if n]
            same_product = any(n in card.group(1).lower() for n in names)
        if clicking and same_product and ADD_TO_CART.search(name) and not REMOVE_ITEM.search(name):
            why = "adding it again will not change that"
        elif not _says_not_deliverable(dom) or REMOVE_ITEM.search(f"{instruction} {name}"):
            return None
        elif TYPE_VERB.search(instruction or "") and ADDRESS_TYPED.search(instruction or ""):
            why = "entering the address again will not change that"
        elif clicking and ADDRESS_CHOICE.search(name):
            why = "choosing the same address or delivery method again will not change that"
        else:
            return None
        return f"{self._item()} cannot be delivered (the page said '{_shown(self.said, 80)}'); {why}: {UNDELIVERABLE_STEER}"


def removal_refusal(instruction: str, target: Any, dom: dict[str, Any], archetype: Any) -> str | None:
    """The refusal for taking the item out of the bag on a retail order while home delivery is still offered for it.
    The model read a delivery tab that reset the page as 'this item is collect-only', removed it, added another, and
    looped remove / re-add to the step limit. A bag whose delivery the page shows as unavailable
    (`_delivery_unavailable`), or that the page says cannot be delivered (`NOT_DELIVERABLE`), may still swap its
    item. None off retail or for any other step."""
    target_text = str(getattr(target, "description", "") or "")
    if archetype not in RETAIL_ARCHETYPES or not REMOVE_ITEM.search(f"{instruction} {target_text}"):
        return None
    if _delivery_unavailable(dom) or _says_not_deliverable(dom):
        return None
    delivery, _ = delivery_options(dom)
    tabs = [_control_name(c) for c in dom.get("controls") or [] if isinstance(c, dict) and not c.get("disabled")
            and not c.get("unavailable") and DELIVERY_TAB.match(_control_name(c))]  # fmt: skip
    offered = list(dict.fromkeys([*delivery, *tabs]))
    if not offered:
        return None
    return (
        f"keep the item: home delivery is offered for this bag ('{offered[0]}'). Choose it (then the delivery method "
        "under it, and the postcode if asked) instead of removing the item; never remove the only item from the bag"
    )


# A pop-up's close or dismiss button, by its whole label.
CLOSE_LABEL = re.compile(
    r"^\s*(?:[×✕✖xX]|close(?:\s+\w+)?|dismiss|ok(?:ay)?(?:,?\s*got\s+it)?|got\s+it|no\s+thanks?|not\s+now"
    r"|maybe\s+later|continue|accept(?:\s+all)?(?:\s+cookies)?)\s*[!.>]*\s*$",
    re.IGNORECASE,
)
KEY_NAME = re.compile(r"^\s*(?:enter|return|escape|esc|tab|space)\s*(?:key)?\s*$", re.IGNORECASE)


def missing_click_label(instruction: str, observed: Observation) -> str | None:
    """For a click that quotes a label: that label, if neither an observed element's description nor a scanned
    control's text or label matches it. None when the label is there, when nothing is quoted, and for type / select
    instructions (a typing step without a matching target resolves its field from the full instruction)."""
    if not CLICK_VERB.search(instruction or ""):
        return None
    labels = QUOTED_LABEL.findall(instruction)
    if not labels or any(KEY_NAME.match(label) for label in labels):
        return None  # nothing quoted, or a key press ('Enter'), which no control carries
    names = [str(getattr(a, "description", "") or "") for a in observed.actions]
    names += [f"{_control_name(c)} {c.get('label') or ''}" for c in observed.controls if isinstance(c, dict)]
    names += popup_buttons(observed.dom)
    if any(target_matches_instruction(instruction, name) for name in names):
        return None
    return str(labels[0])


# A sign-in that asks only for the account's email or phone: the tester's account is signed in with %email% (a code the
# site then sends is entered by the operator, verification.py). With a password field it stays a block.
SIGN_IN_ID_FIELD = re.compile(r"e-?mail|mobile\s+(?:number\s+)?or\s+e-?mail|phone\s+or\s+e-?mail|username|user\s*id",
                              re.IGNORECASE)  # fmt: skip
SIGN_IN_BLOCK = re.compile(r"sign[\s-]?in|log[\s-]?in|account", re.IGNORECASE)


def sign_in_with_email(decision: NextActionModel, observed: Observation) -> NextAction | None:
    """For a blocked_reason that is a sign-in on a page with an empty email / 'mobile number or email' field and no
    password field: type %email% into that field instead of ending the run. None otherwise."""
    if not decision.blocked_reason or not SIGN_IN_BLOCK.search(decision.blocked_reason):
        return None
    controls = [c for c in observed.controls if isinstance(c, dict)]
    if any(str(c.get("type") or "").lower() == "password" for c in controls):
        return None
    for action in observed.actions:
        description = str(getattr(action, "description", "") or "")
        if str(getattr(action, "method", "") or "") in ("fill", "type") and SIGN_IN_ID_FIELD.search(description) \
                and "value '" not in description and not CREATE_ACCOUNT.search(description):
            name = description.split("'")[1] if description.count("'") >= 2 else "email"
            log.info("  Sign-in by email, not a block: typing %%email%% into %r", name)
            return NextAction(instruction=f"Type %email% into the '{name}' field", target=action,
                              reason=f"sign in with the tester's account ({decision.reason})")  # fmt: skip
    return None


def block_from_instruction(decision: NextActionModel, context: dict[str, Any]) -> None:
    """An instruction that reports a block or gives up (BLOCK_AS_INSTRUCTION) becomes the decision's blocked_reason,
    so a real block ends the run and anything else counts as stuck, instead of 'clicking' it until the budget runs out."""
    if not decision.instruction or not BLOCK_AS_INSTRUCTION.search(decision.instruction):
        return
    log.info("  %r reports a block, not an action", decision.instruction[:120])
    if (guard := context.get("guard")) is not None:
        guard.note_violation("block_as_instruction")
    decision.blocked_reason = f"{decision.instruction} {decision.reason}".strip()
    decision.instruction = None


# A blocked_reason that stops because the next click would buy ("... the 'CONFIRM ORDER' button, which constitutes a
# purchase action, and is not allowed"): with such a button on the page, that is the payment wall.
PURCHASE_NEXT = re.compile(
    r"\bpurchase\b|\bplac(?:e|es|ing)\s+(?:the\s+|an?\s+)?order\b|\bcomplet\w*\s+(?:the\s+)?(?:order|payment)\b"
    r"|\bpay(?:ment)?\s+(?:action|step)\b|\bcharge\b",
    re.IGNORECASE,
)


def purchase_button_on_page(observed: Observation) -> str | None:
    """The own name of a final-purchase button among the observed elements or page controls, if there is one."""
    names = []
    for action in observed.actions:
        description = str(getattr(action, "description", "") or "")
        own = OWN_NAME.match(description)
        names.append(own.group("name") if own else description)
    names += [str(c.get("text") or c.get("label") or "") for c in observed.controls if isinstance(c, dict)]
    return next((name for name in names if final_purchase_match(name, strip_negations=False)), None)


# A block that names a registration panel's fields (first and last name, password, birthday, a 'profile' form): after a
# click of our own that opened it (a newsletter's 'Go' opened 'Join / Sign in'), it is not the site's wall.
SIGN_UP_FIELDS = re.compile(
    r"first[\s_-]*name|last[\s_-]*name|password|birth|\bprofile\b|_profile_|sign[\s-]?up|regist|\bjoin\b", re.IGNORECASE
)
NOT_SIGN_UP = re.compile(r"captcha|robot|human|\bbot\b|access\s*denied|forbidden|verif|waiting\s*room|queue", re.IGNORECASE)


def opened_sign_up(reason: str, history: Sequence[str]) -> bool:
    """The block names a sign-up panel's fields and the last step was a click that changed the page: that click opened
    the panel, so closing it or going back is the way on."""
    last = history[-1] if history else ""
    return bool(
        SIGN_UP_FIELDS.search(reason) and not NOT_SIGN_UP.search(reason)
        and re.search(r":\s*(?:click|press|tap)\b", last, re.IGNORECASE) and "-> ok" in last
    )  # fmt: skip


# A block that says a sign-in is needed or there is no guest path.
NO_GUEST_CLAIM = re.compile(
    r"sign[\s-]?in|log[\s-]?in|\baccount\b|\bguest\b|register|members?\s+only|password", re.IGNORECASE
)
GUEST_STEP_DONE = re.compile(r"^step \d+: (?P<instruction>.+?) -> ok\b")
STILL_A_GUEST = "you already continued as a guest; finish the form in front of you"


def continued_as_guest(history: Sequence[str]) -> str:
    """The guest-checkout control a click in the run's history chose and that worked ('-> ok'), '' if none did."""
    for line in history:
        if (found := GUEST_STEP_DONE.match(line)) is None or not CLICK_VERB.search(found.group("instruction")):
            continue
        instruction = found.group("instruction")
        bare = re.sub(r"^\W*(?:click|press|tap|open)\s+(?:on\s+)?(?:the\s+)?", "", instruction, flags=re.IGNORECASE)
        for label in [*clicked_labels(instruction), bare]:
            if GUEST_CHECKOUT.match(label):
                return label
    return ""


def guest_path_denied(decision: NextActionModel, observed: Observation, history: Sequence[str]) -> str:
    """For a block that says sign-in is required or no guest path exists, after the run already took the page's
    guest checkout and with no password field on the page: the guest control it chose. '' otherwise. A checkout's
    open payment step and a cross-border checkout frame were both reported as 'sign-in required, no guest option'
    after 'Continue as guest' had worked."""
    reason = decision.blocked_reason or ""
    if not NO_GUEST_CLAIM.search(reason) or HUMAN_CHECK.search(reason):
        return ""
    if any(str(c.get("type") or "").lower() == "password" for c in observed.controls if isinstance(c, dict)):
        return ""
    return continued_as_guest(history)


FRAME_UNSEEN = (
    "the page's own controls are inside a frame that is still rendering; the list showed only the header and footer "
    "around it, which is no evidence of a block: look again"
)
CHROME_NOTE = re.compile(r"in the header / navigation|in the footer")


# A block that is not a sign-in the frame may hide: a bot check, a denial or a queue is on the page itself, whatever
# the list shows.
NOT_A_SIGN_IN = re.compile(
    HUMAN_CHECK.pattern + r"|access\s*denied|forbidden|\b(?:403|429)\b|too\s+many\s+requests|waiting\s*room|\bqueue\b",
    re.IGNORECASE,
)


def frame_page_unseen(observed: Observation, context: dict[str, Any]) -> bool:
    """A frame holds this page (now, or earlier on this URL: context['frame_pages']) and every listed element is a
    header or footer control (by the scan's region for its xpath, or its own note)."""
    held = frame_holds_page(observed.dom) or bare_url(observed.url) in (context.get("frame_pages") or set())
    if not held:
        return False
    regions = {str(c.get("xpath")): str(c.get("region") or "") for c in observed.controls if isinstance(c, dict)}
    for action in observed.actions:
        xpath = str(getattr(action, "selector", "") or "").removeprefix("xpath=")
        if regions.get(xpath) not in ("nav", "footer") and not CHROME_NOTE.search(str(getattr(action, "description", ""))):
            return False
    return True


LOGIN_REASON = re.compile(r"sign[\s-]?in|log[\s-]?in|account|\bjoin\b|member", re.IGNORECASE)
# A product page's own way on: its add to cart, or the stock / availability check that comes before it.
PRODUCT_WAY_ON = re.compile(
    r"\badd\s+to\s+(?:cart|bag|basket|trolley)\b|\bbuy\s+now\b|check\s+(?:availability|stock)|find\s+in\s+store",
    re.IGNORECASE,
)
PROMO_LOGIN = (
    "this page still offers '{button}' and shows no sign-in form; the login text is a promotion (a loyalty or "
    "member deal), not a wall. Use '{button}'"
)


def promo_login(reason: str, observed: Observation, context: dict[str, Any]) -> str | None:
    """The product page's own button when a reported login block has no wall behind it: no password field, no human
    check, and an add to cart or availability check still on the page. Once per run: said again, the block stands.
    A tooltip 'Login or Join Rewards to get the Multi-buy deal!' beside a price ended a run as a login wall."""
    if context.get("promo_login_refused") or not LOGIN_REASON.search(reason) or HUMAN_CHECK.search(reason):
        return None
    controls = [c for c in observed.controls if isinstance(c, dict)]
    if any(str(c.get("type") or "").lower() == "password" for c in controls):
        return None
    button = next((name for c in controls if (_is_button(c) or c.get("tag") == "a") and not c.get("disabled")
                   and PRODUCT_WAY_ON.search(name := _control_name(c))), None)  # fmt: skip
    if button is not None:
        context["promo_login_refused"] = True
    return button


EMAIL_ONLY_STEP = (
    "this page asks only for an email (no password, no sign-in button): it is the guest checkout's identify step, "
    "not a login wall. Type %email% into the email field if it is empty, and press its Continue button"
)
EMAIL_FIELD = re.compile(r"e-?mail|user\s*name", re.IGNORECASE)
SIGN_IN_BUTTON = re.compile(r"^\W*(?:sign|log)\s*-?\s*in\b", re.IGNORECASE)


def email_only_step(reason: str, observed: Observation, context: dict[str, Any]) -> bool:
    """A login BLOCKED on a page whose only field is an email ('Your Email', named 'username') with no password field
    and no sign-in button: refused once per page (a guest checkout's 'My Details' step at '/checkout-login')."""
    if not LOGIN_REASON.search(reason) or HUMAN_CHECK.search(reason):
        return False
    controls = [c for c in observed.controls if isinstance(c, dict) and not c.get("region")]
    if any(str(c.get("type") or "").lower() == "password" for c in controls):
        return False
    if any(_is_button(c) and SIGN_IN_BUTTON.match(_control_name(c)) for c in controls):
        return False
    fields = [c for c in controls if c.get("tag") in ("input", "textarea")
              and str(c.get("type") or "text").lower() not in ("checkbox", "radio", "submit", "button", "hidden")]  # fmt: skip
    if not fields or not all(str(c.get("type") or "").lower() == "email" or EMAIL_FIELD.search(str(c.get("label") or ""))
                             for c in fields):  # fmt: skip
        return False
    refused: set[str] = context.setdefault("email_step_refused", set())
    if (key := observed.url.split("#")[0]) in refused:
        return False
    refused.add(key)
    return True


POPUP_REASON = re.compile(r"pop-?\s*up|overlay|modal|\bdialog\b|lightbox", re.IGNORECASE)
POPUP_NOT_A_BLOCK = "a pop-up is not a block: it is closed with its '{close}' first; then go on with the page"


def popup_block(reason: str, observed: Observation, context: dict[str, Any]) -> str | None:
    """A BLOCKED whose reason is a pop-up, on a page whose covering pop-up has a known close: that close's name (the
    next step clicks it without the model, `force_cover_close`), once per page; else None."""
    if not POPUP_REASON.search(reason) or HUMAN_CHECK.search(reason) or NOT_A_SIGN_IN.search(reason):
        return None
    closes = [c for c in observed.dom.get("cover_closes") or [] if isinstance(c, dict) and c.get("xpath")]
    if not closes:
        return None
    tried: set[str] = context.setdefault("popup_block_refused", set())
    if (key := observed.url.split("#")[0]) in tried:
        return None
    tried.add(key)
    context["force_cover_close"] = True
    return str(closes[0].get("name") or "close")


def _blocked_outcome(
    decision: NextActionModel, observed: Observation, context: dict[str, Any], history: Sequence[str] = ()
) -> NextAction | None:
    """What a reported block comes to: a block written as the instruction is one; a sign-in that only asks for the
    account's email is signed in instead; a genuine block (CAPTCHA, sign-in wall) ends the run; anything else is the
    model being stuck. None when nothing is reported blocked."""
    block_from_instruction(decision, context)
    if (signing_in := sign_in_with_email(decision, observed)) is not None:
        return signing_in
    if not decision.blocked_reason:
        return None
    if opened_sign_up(decision.blocked_reason, history):
        log.info("  blocked_reason %r names the sign-up panel the last click opened; treating the step as stuck",
                 decision.blocked_reason[:120])  # fmt: skip
        return NextAction(stuck=True, reason=f"the last click opened a sign-up panel, which is not the checkout: close it "
                          f"or go back ({decision.blocked_reason[:80]})")  # fmt: skip
    if guest := guest_path_denied(decision, observed, history):
        log.info("  blocked_reason %r, but the run already chose %r and the page asks for no password; stuck",
                 decision.blocked_reason[:120], guest)  # fmt: skip
        if (guard := context.get("guard")) is not None:
            guard.note_violation("guest_path_denied")
        return NextAction(stuck=True, reason=f"{STILL_A_GUEST} ({decision.blocked_reason[:80]})")
    if not NOT_A_SIGN_IN.search(decision.blocked_reason) and frame_page_unseen(observed, context):
        log.info("  blocked_reason %r, but a frame holds this page and the list showed only its header and footer; "
                 "stuck", decision.blocked_reason[:120])  # fmt: skip
        return NextAction(stuck=True, reason=f"{FRAME_UNSEEN} ({decision.blocked_reason[:80]})")
    if (close := popup_block(decision.blocked_reason, observed, context)) is not None:
        log.info("  blocked_reason %r names a pop-up whose close is %r; closing it instead", decision.blocked_reason[:120],
                 close)  # fmt: skip
        return NextAction(stuck=True, reason=POPUP_NOT_A_BLOCK.format(close=close))
    if email_only_step(decision.blocked_reason, observed, context):
        log.info("  blocked_reason %r cites a login, but the page asks only for an email (no password); stuck once",
                 decision.blocked_reason[:120])  # fmt: skip
        return NextAction(stuck=True, reason=EMAIL_ONLY_STEP)
    if (button := promo_login(decision.blocked_reason, observed, context)) is not None:
        log.info("  blocked_reason %r cites a login, but the page has no sign-in form and offers %r; stuck once",
                 decision.blocked_reason[:120], button)  # fmt: skip
        return NextAction(stuck=True, reason=PROMO_LOGIN.format(button=button))
    if is_real_block(decision.blocked_reason):
        return NextAction(blocked_reason=decision.blocked_reason, reason=decision.reason)
    if PURCHASE_NEXT.search(decision.blocked_reason) and (button := purchase_button_on_page(observed)) is not None:
        log.info("  blocked_reason says the next click would buy, and %r is on the page: the payment wall", button)
        return NextAction(reason=f"{decision.blocked_reason} ({button!r} is on the page)", purchase_next=True)
    log.info("  blocked_reason %r names no CAPTCHA / sign-in wall; treating the step as stuck",
             decision.blocked_reason)  # fmt: skip
    return NextAction(stuck=True, reason=decision.blocked_reason)


def _with_image(prompt: str, image: bytes | None) -> str | list[dict[str, Any]]:
    """The decision call's user message: the prompt alone, or the prompt and the step's screenshot. Only the current
    screenshot is sent; the history stays text, so the cost per step does not grow along the run."""
    return [{"type": "text", "text": prompt}, image_part(image)] if image else prompt


async def determine_next_step(
    stagehand: Any,
    observed_elements: Observation,
    history: Sequence[str] = (),
    context: dict[str, Any] | None = None,
) -> NextAction:
    """One model call that returns the exact atomic instruction (and, where it can, the observed target).

    With Azure (`context["llm"]`) the call goes to the deployment directly, without the accessibility snapshot;
    otherwise it is Stagehand's extract().

    `context["strategy"]` is the Step-0 archetype's text (see `archetype.py`): it biases the choice, the page wins.
    """
    context = context or {}
    timeout_ms = int(context.get("llm_timeout_ms") or 90_000)
    prompt = _decision_prompt(observed_elements, history, context)
    llm = context.get("llm")
    try:
        if llm is not None:
            # Straight to the model: the prompt already carries the observed elements, form state, headings and
            # history, so Stagehand's extract() would only add the page's whole accessibility snapshot (~30k tokens
            # on a heavy homepage) and a second metadata call.
            system = str(context.get("system_prompt") or SYSTEM_PROMPT)
            image = context.get("step_image")  # the step's screenshot, when VISION_PER_STEP or hybrid escalation sends one
            if image:
                system += STEP_IMAGE_NOTE
            tier = context.get("decision_tier")
            target_llm = llm.for_tier(tier) if tier in ("fast", "strong") and hasattr(llm, "for_tier") else llm
            decision = await asyncio.wait_for(
                target_llm.structured(system, _with_image(prompt, image), NextActionModel, "next_action"),
                timeout_ms / 1000,
            )
            if not decision.instruction and not decision.blocked_reason:
                # Without strict mode some models (on Together) drop `instruction` and put the action in
                # `reason` only ("I'll type a search term"); a click guessed from target_index would then loop.
                log.info("  the decision left out its instruction (%r); asking once more", decision.reason[:160])
                if (guard := context.get("guard")) is not None:
                    guard.note_violation("missing_instruction")
                again = (
                    f"{prompt}\n\nYour previous answer left `instruction` out: {decision.model_dump_json()}. Answer "
                    "again with `instruction` set to the ONE atomic action your reason describes, e.g. \"Type "
                    "'socks' into the 'Search' field\" for a text field. Null only when blocked."
                )
                decision = await asyncio.wait_for(
                    target_llm.structured(system, _with_image(again, image), NextActionModel, "next_action"),
                    timeout_ms / 1000,
                )
        else:
            result = await with_frame_retry(
                lambda: stagehand.extract(prompt, NextActionModel, timeout=timeout_ms), "decide next step"
            )
            decision = result.data
    except Exception as error:  # noqa: BLE001 - any failed decision falls back to a safe default step
        log.warning("  Decision call failed (%s: %s); falling back to the first usable observed element",
                    type(error).__name__, str(error)[:160])  # fmt: skip
        return _fallback(observed_elements, f"decision failed: {error}")

    if (blocked := _blocked_outcome(decision, observed_elements, context, history)) is not None:
        return blocked
    target = None
    index = decision.target_index
    if index is not None and 0 <= index < len(observed_elements.actions):
        target = observed_elements.actions[index]
        description = str(getattr(target, "description", "") or "")
        if decision.instruction and not target_matches_instruction(decision.instruction, description):
            # The index and the instruction disagree: trust the instruction and let cdp_act find its element.
            log.info("  target_index %d (%r) does not match %r; locating by instruction", index, description,
                     decision.instruction)  # fmt: skip
            target = None
    if not decision.instruction:
        if target is None:
            return _fallback(observed_elements, decision.reason)
        decision.instruction = f"Click {getattr(target, 'description', 'the element')}"
    if target is None and (missing := missing_click_label(decision.instruction, observed_elements)) is not None:
        return _missing_label_outcome(decision.instruction, decision.reason, missing, observed_elements)
    return NextAction(instruction=decision.instruction, target=target, reason=decision.reason)


def _missing_label_outcome(instruction: str, reason: str, missing: str, observed: Observation) -> NextAction:
    """A click on a label the page's lists do not carry. A pop-up's close ('x', 'OK, GOT IT') while a pop-up is open
    is located by observe() straight away (15 refusals came before that fallback was reached); anything else is
    reported as missing: acting would re-observe the page and click its first hit, whatever that is."""
    if CLOSE_LABEL.match(missing) and observed.dom.get("overlay"):
        log.info("  %r names the pop-up close %r, which is not listed; locating it with observe()", instruction, missing)
        return NextAction(instruction=instruction, reason=reason)
    log.info("  %r names %r, which is not on this page; not acting", instruction, missing)
    return NextAction(instruction=instruction, reason=reason, missing_label=missing)


def _fallback(observed: Observation, reason: str) -> NextAction:
    """Without a decision: act on the first observed element that is neither NOT CLICKABLE nor UNAVAILABLE (a covered
    element would only be refused). With none, the step is stuck, and the loop's stuck handling scrolls and looks
    again."""
    for index, action in enumerate(observed.actions):
        if index in observed.blocked or index in observed.unavailable:
            continue
        return NextAction(instruction=f"Click {getattr(action, 'description', 'the element')}", target=action,
                          reason=reason)  # fmt: skip
    if observed.actions:
        return NextAction(stuck=True, reason=f"{reason}; every observed element is flagged")
    return NextAction(instruction="Click the primary button that continues to the next step", reason=reason)
