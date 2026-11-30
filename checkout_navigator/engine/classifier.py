"""The loop's two questions: "Are we at checkout?" and "What must we do to get there?".

`is_at_checkout` is deterministic (no model call): it reads payment-processor iframes, card fields and final-payment
buttons from the page and from the observed elements. `determine_next_step` makes ONE structured model call that
returns either a helper route or the exact atomic instruction (and, when it can, the index of the observed element
to act on, so `cdp_act` needs no second model call).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from checkout_navigator.engine.cdp_guard import Observation, safe_evaluate, with_frame_retry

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
    r"|\bsubmit\s*payment\b|\bconfirm\s*(and|&)\s*pay\b|\bpay\s*\$\s*\d",
    re.IGNORECASE,
)
# Which kind of card field a label names, so card number + expiry + CVV count as three signals, not one each time.
CARD_KINDS = (
    ("card_number", re.compile(r"card\s*number|card\s*no\b|cc-number|cardnumber", re.IGNORECASE)),
    ("expiry", re.compile(r"expir(y|ation)|cc-exp|\bmm\s*/\s*yy\b", re.IGNORECASE)),
    ("cvv", re.compile(r"\bcvv\b|\bcvc\b|\bcsc\b|cc-csc|security\s*code", re.IGNORECASE)),
    ("billing_postcode", re.compile(r"billing\s*(post\s*code|postal|zip)", re.IGNORECASE)),
)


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


# Fresh read of every frame's src/name/title (they are readable from the parent across origins) and of any frame
# nested inside a same-origin frame.
JS_FRAMES = r"""(() => {
    const out = [];
    const walk = (doc, depth) => {
        for (const f of doc.querySelectorAll('iframe, frame')) {
            out.push([f.src || f.getAttribute('src') || '', f.name || '', f.title || ''].join(' '));
            if (depth < 3) { try { if (f.contentDocument) walk(f.contentDocument, depth + 1); } catch (e) {} }
        }
    };
    walk(document, 0);
    return out;
})()"""


def _card_kinds(text: str) -> set[str]:
    return {name for name, pattern in CARD_KINDS if pattern.search(text)}


def checkout_signals(frames: Sequence[str], observed: Observation, url: str = "") -> CheckoutSignals:
    """Pure function over the page's frames, DOM scan and observed elements."""
    processors = {m.group(0).lower() for f in frames if (m := PAYMENT_PROCESSORS.search(f))}
    if (m := PAYMENT_PROCESSORS.search(url)) is not None:
        processors.add(m.group(0).lower())  # a hosted checkout page (checkout.stripe.com, paypal.com/checkoutnow)

    inputs: set[str] = set()
    actions: set[str] = set()
    for frame in frames:  # Stripe/Adyen/Braintree hosted-field iframes are titled after their field
        inputs |= _card_kinds(frame)
    for control in observed.controls:
        label = f"{control.get('label', '')} {control.get('text', '')}"
        if control.get("tag") in ("input", "select", "textarea") or control.get("role") == "combobox":
            inputs |= _card_kinds(label)
        elif (m := PAYMENT_ACTION.search(label)) is not None:
            actions.add(" ".join(m.group(0).lower().split()))
    for action in observed.actions:
        description = str(getattr(action, "description", "") or "")
        method = str(getattr(action, "method", "") or "")
        if method in ("fill", "type"):
            inputs |= _card_kinds(description)
        elif (m := PAYMENT_ACTION.search(description)) is not None:
            actions.add(" ".join(m.group(0).lower().split()))
    return CheckoutSignals(tuple(sorted(processors)), tuple(sorted(inputs)), tuple(sorted(actions)))


async def is_at_checkout(page: Any, observed_elements: Observation) -> bool:
    """True once the page is the terminal payment wall."""
    frames = await safe_evaluate(page, JS_FRAMES, default=[])
    if not isinstance(frames, list):
        frames = []
    frames = [str(f) for f in frames] + [
        " ".join(str(f.get(k, "")) for k in ("src", "name", "title"))
        for f in observed_elements.dom.get("iframes") or []
    ]
    signals = checkout_signals(frames, observed_elements, observed_elements.url)
    if signals.at_checkout:
        log.info("  Checkout reached: %s", signals.summary())
    elif signals.processor_iframes or signals.input_signals or signals.action_signals:
        log.info("  Payment signals, not enough yet: %s", signals.summary())
    return signals.at_checkout


# ---------------------------------------------------------------------------
# What must we do to get there?
# ---------------------------------------------------------------------------
Route = Literal["DO_DISMISS_OVERLAY", "DO_LOCATION", "DO_CALENDAR", "DO_OPTIONS", "DO_AUTH_OR_DETAILS", "DO_ACT"]
ROUTES: tuple[str, ...] = Route.__args__  # type: ignore[attr-defined]


class NextActionModel(BaseModel):
    """The schema the model fills in: one decision per step."""

    route: Route = Field(
        description="Route by the TOPMOST widget blocking progress; an overlay covering the page always comes first. "
        "DO_DISMISS_OVERLAY: a cookie banner, promo/newsletter popup, app banner, region selector or age gate covers "
        "or blocks the page. DO_LOCATION: either a delivery-address / store-location modal or prompt, or a landing-"
        "page search form (origin/destination, city/destination, suburb) that must be filled before products, fares "
        "or listings are shown. DO_CALENDAR: a date, departure/return or check-in/check-out picker must be filled. "
        "DO_OPTIONS: a required choice (size, side, variant, fare bundle, ticket tier, add-on decline, insurance "
        "yes/no) blocks progress. DO_AUTH_OR_DETAILS: a sign-in wall (even a mandatory one: the helper decides if it "
        "blocks), a 'continue as guest' choice, or a required contact / passenger / guest details form. DO_ACT: none "
        "of these; one plain action (usually a click) moves on."
    )
    target_index: int | None = Field(
        default=None,
        description="For DO_ACT: the [index] of the observed element to act on. It MUST be the same element your "
        "instruction names; if no listed element is exactly that one, null. The element at this index is the one "
        "clicked",
    )
    instruction: str | None = Field(
        default=None,
        description="For DO_ACT (required): ONE atomic action in imperative form naming the exact element, e.g. "
        "\"Click the 'Continue to seat selection' button\" or \"Click the 'Add to cart' button\". Never a payment, "
        "place-order or submit-payment button. Do not mention buttons you are NOT clicking. Null for other routes",
    )
    blocked_reason: str | None = Field(
        default=None,
        description="Only if a CAPTCHA, 'verify you are human', access-denied or bot-check page blocks all progress: "
        "describe it. A sign-in wall is NOT blocked: route it to DO_AUTH_OR_DETAILS. Otherwise null",
    )
    reason: str = Field(description="One short sentence: what the screen shows and why this is the next step")


@dataclass(frozen=True)
class NextAction:
    route: str
    instruction: str | None = None
    target: Any = None  # the observed stagehand Action to act on directly, if the model chose one
    blocked_reason: str | None = None
    reason: str = ""


DECISION_PROMPT = (
    "GOAL: move this purchase or booking flow forward until the PAYMENT step is showing (card/payment details "
    "requested), as a guest, with no optional extras. We stop as soon as the payment step shows, so never choose to "
    "pay, place, submit or confirm the order.\n"
    "CHOOSING: at every choice (product, search result, variant, fare, ticket, delivery or shipping method) keep the "
    "option that is already selected if there is one; otherwise pick the cheapest available option shown, and the "
    "first listed one if prices are not shown. On a store, listing or search results page add ONE such item to the "
    "cart or select ONE such result, then go to the cart and checkout. 'Buy now' on a product page is allowed and "
    "preferred over 'Add to cart': it goes straight to checkout.\n"
    "Choose the single next step. Route by the topmost widget blocking progress (an overlay first). Prefer a helper "
    "route whenever its widget is what blocks progress; use DO_ACT only for one plain click. A disabled Continue "
    "button usually means a required field or choice below is still empty.\n\n"
    "Current URL: {url}\nPage headings: {headings}\nOverlay visible: {overlay}\n"
    "Form state (from the page itself):\n{form_state}\n"
    "Observed elements (use their [index] as target_index):\n{elements}\n\n"
    "Recent steps (do not repeat one that changed nothing):\n{history}"
)

FIELD_TAGS = ("input", "select", "textarea")
CHOICE_TYPES = ("checkbox", "radio")
CHOICE_ROLES = ("checkbox", "radio", "option", "tab")


def _control_name(control: dict[str, Any]) -> str:
    """A short human label for one scanned control."""
    name = str(control.get("text") or "").strip() or str(control.get("label") or "").split(" | ")[0].strip()
    return name[:60] or control.get("tag", "?")


def _is_choice(control: dict[str, Any]) -> bool:
    return control.get("type") in CHOICE_TYPES or control.get("role") in CHOICE_ROLES


def _names(controls: Sequence[dict[str, Any]], limit: int) -> str:
    names = list(dict.fromkeys(_control_name(c) for c in controls))  # de-duplicated, in page order
    more = f" (+{len(names) - limit} more)" if len(names) > limit else ""
    return "; ".join(f"'{n}'" for n in names[:limit]) + more


def form_state(dom: dict[str, Any]) -> str:
    """What the DOM scan knows and the observed descriptions do not: required fields still empty, disabled buttons,
    current selections and what is inside an open dialog. One line per non-empty category."""
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict)]
    empty_required = [
        c for c in controls
        if c.get("required") and not c.get("disabled")
        and ((_is_choice(c) and not c.get("checked"))
             or (not _is_choice(c) and (c.get("tag") in FIELD_TAGS or c.get("role") == "combobox")
                 and not str(c.get("value") or "").strip()))
    ]  # fmt: skip
    disabled_buttons = [
        c for c in controls
        if c.get("disabled") and (c.get("tag") == "button" or c.get("role") == "button" or c.get("type") == "submit")
    ]  # fmt: skip
    selected = [c for c in controls if c.get("checked") and _is_choice(c)]
    in_dialog = [c for c in controls if c.get("in_dialog")]
    lines = []
    if empty_required:
        lines.append(f"- Required but still empty: {_names(empty_required, 8)}")
    if disabled_buttons:
        lines.append(f"- Disabled buttons: {_names(disabled_buttons, 6)}")
    if selected:
        lines.append(f"- Already selected: {_names(selected, 8)}")
    if in_dialog:
        lines.append(f"- Inside an open dialog: {_names(in_dialog, 8)}")
    return "\n".join(lines) or "- (nothing required, disabled or selected was found)"


def _decision_prompt(observed: Observation, history: Sequence[str]) -> str:
    return DECISION_PROMPT.format(
        url=observed.url,
        headings="; ".join(observed.dom.get("headings") or []) or "(none)",
        overlay="yes" if observed.dom.get("overlay") else "no",
        form_state=form_state(observed.dom),
        elements=observed.describe(),
        history="\n".join(f"- {h}" for h in history[-6:]) or "(none yet)",
    )


# A label the instruction quotes: 'Continue' or "Add to cart". The opening quote must start a word and the closing
# one end it, so apostrophes inside a label ("Don't add") stay part of it.
QUOTED_LABEL = re.compile(r"""(?:^|(?<=[\s(]))['"‘“](.+?)['"’”](?=$|[\s.,;:!?)])""")
WORD = re.compile(r"[a-z0-9$]+")


def target_matches_instruction(instruction: str, description: str) -> bool:
    """False only when the instruction quotes a label and the chosen element's description shares too few of its
    words: then the index and the instruction point at different elements. No quoted label means nothing to check."""
    labels = QUOTED_LABEL.findall(instruction or "")
    if not labels:
        return True
    described = set(WORD.findall(description.lower()))
    for label in labels:
        words = [w for w in WORD.findall(label.lower()) if len(w) > 2 or w.isdigit()] or WORD.findall(label.lower())
        if words and sum(w in described for w in words) / len(words) >= 0.5:
            return True
    return False


async def determine_next_step(
    stagehand: Any, observed_elements: Observation, history: Sequence[str] = (), timeout_ms: int = 90_000
) -> NextAction:
    """One extract() call that returns the route (and, for DO_ACT, the exact instruction and target)."""
    prompt = _decision_prompt(observed_elements, history)
    try:
        result = await with_frame_retry(
            lambda: stagehand.extract(prompt, NextActionModel, timeout=timeout_ms), "decide next step"
        )
        decision: NextActionModel = result.data
    except Exception as error:  # noqa: BLE001 - any failed decision falls back to a safe default step
        log.warning("  Decision call failed (%s); falling back to the first observed element", str(error)[:160])
        return _fallback(observed_elements, f"decision failed: {error}")

    target = None
    if decision.route == "DO_ACT":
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
    return NextAction(
        route=decision.route,
        instruction=decision.instruction,
        target=target,
        blocked_reason=decision.blocked_reason,
        reason=decision.reason,
    )


def _fallback(observed: Observation, reason: str) -> NextAction:
    """Without a decision: dismiss an overlay if one is up, else act on the first observed element."""
    if observed.dom.get("overlay"):
        return NextAction(route="DO_DISMISS_OVERLAY", reason=reason)
    if observed.actions:
        first = observed.actions[0]
        return NextAction(
            route="DO_ACT", instruction=f"Click {getattr(first, 'description', 'the element')}", target=first,
            reason=reason,
        )  # fmt: skip
    return NextAction(
        route="DO_ACT", instruction="Click the primary button that continues to the next step", reason=reason
    )
