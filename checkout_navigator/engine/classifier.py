"""The loop's two questions: "Are we at checkout?" and "What must we do to get there?".

`is_at_checkout` is deterministic (no model call): it reads payment-processor iframes, card fields and final-payment
buttons from the page and from the observed elements. `determine_next_step` makes ONE structured model call that
returns the exact atomic instruction (and, when it can, the index of the observed element to act on, so `cdp_act`
needs no second model call). There are no helper routes: the model decides every click, keystroke and selection.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from checkout_navigator.config import CHOSEN_PERSONA_FIELDS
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
class NextActionModel(BaseModel):
    """The schema the model fills in: one atomic action per step."""

    target_index: int | None = Field(
        default=None,
        description="The [index] of the observed element to act on, if one of them is exactly right; otherwise null",
    )
    instruction: str | None = Field(
        default=None,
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


DECISION_PROMPT = (
    "GOAL: move this purchase or booking flow forward until the PAYMENT step is showing (card/payment details "
    "requested), choosing the cheapest/default option at every choice, as a guest, with no optional extras. "
    "We stop as soon as the payment step shows, so never choose to pay, place, submit or confirm the order.\n"
    "If the store or listing page shows products, pick the first available reasonably priced item and add one "
    "to the cart; then go to the cart and checkout. On a search results page pick the first/cheapest bookable "
    "result. Close cookie banners and popups that are in the way. Fill required fields one at a time.\n\n"
    "Test data to use:\n{data}\n"
    "Shopper details are typed as placeholders and substituted later: write them exactly as shown, e.g. "
    "\"Type %email% into the 'Email' field\". Choose list values (title, gender, country) by their value.\n\n"
    "Current URL: {url}\nPage headings: {headings}\nOverlay visible: {overlay}\n"
    "Observed elements (use their [index] as target_index):\n{elements}\n\n"
    "Recent steps (do not repeat one that changed nothing):\n{history}"
)


def _data_lines(context: dict[str, Any]) -> str:
    search = context.get("search_defaults") or {}
    dates = context.get("dates") or {}
    persona = context.get("persona") or {}
    lines = [
        f"- Delivery address: {context.get('default_address', '')}",
        f"- Search: origin {search.get('origin')}, destination {search.get('destination')}, "
        f"city {search.get('city')}, guests {search.get('guests')}",
    ]
    if dates:
        lines.append(f"- Dates: depart / check-in {dates.get('depart')}, return / check-out {dates.get('return')}")
    typed = [f"%{key}%" for key in persona if key not in CHOSEN_PERSONA_FIELDS]
    chosen = [f"{key}={persona[key]}" for key in persona if key in CHOSEN_PERSONA_FIELDS]
    lines.append(f"- Shopper (typed): {', '.join(typed)}")
    if chosen:
        lines.append(f"- Shopper (chosen from lists): {', '.join(chosen)}")
    return "\n".join(lines)


def _decision_prompt(observed: Observation, history: Sequence[str], context: dict[str, Any]) -> str:
    return DECISION_PROMPT.format(
        data=_data_lines(context),
        url=observed.url,
        headings="; ".join(observed.dom.get("headings") or []) or "(none)",
        overlay=bool(observed.dom.get("overlay")),
        elements=observed.describe(),
        history="\n".join(f"- {h}" for h in history[-6:]) or "(none yet)",
    )


def persona_variables(instruction: str | None, persona: dict[str, str]) -> dict[str, str]:
    """The %name% placeholders an instruction uses, with their values (substituted by Stagehand, never prompted)."""
    if not instruction:
        return {}
    return {key: value for key, value in persona.items() if f"%{key}%" in instruction}


async def determine_next_step(
    stagehand: Any,
    observed_elements: Observation,
    history: Sequence[str] = (),
    context: dict[str, Any] | None = None,
) -> NextAction:
    """One extract() call that returns the exact atomic instruction (and, where it can, the observed target)."""
    context = context or {}
    timeout_ms = int(context.get("llm_timeout_ms") or 90_000)
    prompt = _decision_prompt(observed_elements, history, context)
    try:
        result = await with_frame_retry(
            lambda: stagehand.extract(prompt, NextActionModel, timeout=timeout_ms), "decide next step"
        )
        decision: NextActionModel = result.data
    except Exception as error:  # noqa: BLE001 - any failed decision falls back to a safe default step
        log.warning("  Decision call failed (%s); falling back to the first observed element", str(error)[:160])
        return _fallback(observed_elements, f"decision failed: {error}")

    if decision.blocked_reason:
        return NextAction(blocked_reason=decision.blocked_reason, reason=decision.reason)
    target = None
    index = decision.target_index
    if index is not None and 0 <= index < len(observed_elements.actions):
        target = observed_elements.actions[index]
    if not decision.instruction:
        if target is None:
            return _fallback(observed_elements, decision.reason)
        decision.instruction = f"Click {getattr(target, 'description', 'the element')}"
    return NextAction(instruction=decision.instruction, target=target, reason=decision.reason)


def _fallback(observed: Observation, reason: str) -> NextAction:
    """Without a decision: act on the first observed element."""
    if observed.actions:
        first = observed.actions[0]
        return NextAction(instruction=f"Click {getattr(first, 'description', 'the element')}", target=first,
                          reason=reason)  # fmt: skip
    return NextAction(instruction="Click the primary button that continues to the next step", reason=reason)
