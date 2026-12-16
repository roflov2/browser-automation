"""The control loop: "Are we at checkout?" -> (no) "What must we do to get there?" -> "Do" -> repeat.

Every website goes through this same loop. There are no helpers and no domain branches: each step the model picks
one atomic action (click, type or select) and `cdp_act` runs it behind the payment brake. Before the loop, Step 0
classifies the landing page into an entry archetype (`archetype.py`) whose strategy goes into every decision prompt.
The only per-site input is the optional data in `site_hints.yaml`.

The loop ends, and never goes further, as soon as:
* `is_at_checkout` sees the payment wall                      -> status DONE
* the safety brake refuses a final-purchase action            -> status DONE
* a CAPTCHA / bot check or mandatory sign-in blocks the way   -> status BLOCKED
* the browser or its connection is gone                       -> status ERROR
* the step budget runs out                                    -> status MAX_STEPS_EXCEEDED
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from stagehand import Action

from checkout_navigator.engine.archetype import (
    ADD_TO_CART,
    EntryClassification,
    SiteArchetype,
    classify_landing,
    is_product_page,
    observe_instruction,
)
from checkout_navigator.engine.cdp_guard import (
    BROWSER_ERRORS,
    BROWSER_GONE,
    DECLINE_WORDS,
    DESCRIBE_LIMIT,
    MANUAL_ADDRESS,
    OWN_NAME,
    ActionRefused,
    BrowserGone,
    CheckoutReachedInterrupt,
    LoginWallBlocked,
    Observation,
    SelfExplainedRefusal,
    TargetDisabled,
    UnknownPlaceholder,
    address_controls,
    browser_close_cause,
    cdp_act,
    cdp_observe,
    clear_site_data,
    compute_dom_hash,
    final_purchase_match,
    is_microsoft_login,
    is_site_sign_in,
    mark_visible,
    safe_evaluate,
    scan_dom,
    settle,
    shadow_aware,
    wait_for_hydration,
    wait_for_loading,
    wait_for_operator_check,
    wait_for_panel,
    wait_out_bot_check,
    wait_out_microsoft_login,
    wait_out_queue,
)
from checkout_navigator.engine.classifier import (
    CARD_KINDS,
    CART_PANEL_BUTTON,
    CLICK_VERB,
    COLLECTION,
    CREATE_ACCOUNT,
    GUEST_CHECKOUT,
    NO_TYPED_TEXT,
    PLACEHOLDER,
    QUOTED_LABEL,
    REMOVE_ITEM,
    RETAIL_ARCHETYPES,
    SEPARATORS,
    STATE_NAMES,
    SUGGESTION_MATCH,
    TYPE_VERB,
    AgeRestricted,
    CheckoutSignals,
    NextAction,
    TypedFields,
    Undeliverable,
    address_conflicts,
    address_label,
    address_part_refusal,
    bare_url,
    canonical_placeholders,
    cart_is_empty,
    challenge_as_block,
    checkout_signals,
    clicked_labels,
    clicked_name,
    collection_refusal,
    conflict_note,
    described_cart_button,
    determine_next_step,
    form_blockers,
    is_at_checkout,
    is_cart_panel,
    matches_address,
    names_human_check,
    other_addresses,
    payment_options,
    persona_variables,
    popup_kind,
    removal_refusal,
    repeat_add_refusal,
    shop_closed,
    stale_error,
    street_part_refusal,
    target_matches_instruction,
    typed_field,
    typed_text,
    unchosen_groups_in_order,
    unknown_placeholder_message,
    unknown_placeholders,
)
from checkout_navigator.engine.dom_elements import (
    ADDED_BUTTON,
    CART_NAME,
    CART_PATH,
    added_to_cart,
    checkout_fallback_href,
    frame_holds_page,
    header_cart,
    in_open_dialog,
    is_cart_way,
    usable,
)
from checkout_navigator.engine.dom_elements import _name as scanned_name
from checkout_navigator.engine.form_fill import fill_rest_of_form, starts_fill
from checkout_navigator.engine.hybrid_llm import HybridLLM
from checkout_navigator.engine.run_guard import RunGuard
from checkout_navigator.engine.stages import (
    PRODUCT_HREF,
    StageTracker,
    has_checkout_form,
    is_aside,
    is_listing,
    page_stage,
    product_links,
    stage_index,
)
from checkout_navigator.engine.verification import code_requested, remembered, wait_for_code
from checkout_navigator.engine.vision import (
    MAX_VETOES,
    PaymentGate,
    capture,
    per_step_mode,
    scaled,
    veto_note,
    wants_step_image,
    weak_no,
)

log = logging.getLogger(__name__)

SCREENSHOT_TIMEOUT_S = 10.0
SCREENSHOT_QUALITY = 70  # JPEG: a viewport shot is ~100-200 KB
async def snapshot(page: Any, context: dict[str, Any], name: str, jpeg: bytes | None = None) -> None:
    """Save the viewport as <screenshot_dir>/<name>.jpg (or `jpeg`, a screenshot already taken this step). Best
    effort: a failed screenshot never stops the run."""
    directory: Path | None = context.get("screenshot_dir")
    if directory is None:
        return
    slug = re.sub(r"[^a-z0-9_]+", "-", name.lower()).strip("-_")[:80] or "page"
    path = directory / f"{slug}.jpg"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if jpeg:
            path.write_bytes(jpeg)
            return
        await asyncio.wait_for(
            page.screenshot(path=path, type="jpeg", quality=SCREENSHOT_QUALITY), SCREENSHOT_TIMEOUT_S
        )
        log.debug("  Screenshot: %s", path)
    except Exception as error:  # noqa: BLE001 - screenshots are a debugging aid only
        log.debug("  Screenshot %s failed: %s", path.name, repr(error))


async def _url(page: Any) -> str:
    try:
        return str(await page.url())
    except BROWSER_ERRORS:
        return ""


async def clear_microsoft_login(page: Any, hints: dict[str, Any], headless: bool) -> None:
    """Get past a Microsoft (Azure) sign-in that the network puts in front of the site.

    An automatic SSO bounce is waited out. If the sign-in page stays, a headed run waits for the operator to sign in
    in the browser window (the persistent profile keeps the session for later runs); a headless run cannot, so it
    raises LoginWallBlocked. This is the network's sign-in, not the site's: it never counts as a step.
    """
    site_url = str(hints.get("site_url") or "")  # set once the start page is reached (_walk)
    if site_url and is_site_sign_in(await _url(page), site_url):
        # A store's own Microsoft-account sign-in, reached by a click: the decision sees it as any sign-in wall.
        log.info("  On the site's own Microsoft account sign-in; judging it as a sign-in page, not the network's")
        return
    if await wait_out_microsoft_login(page, int(float(hints.get("sso_wait_s") or 5) * 1000)):
        return
    if headless:
        raise LoginWallBlocked(
            "the network requires a Microsoft (Azure) sign-in before the site loads; run once headed to sign in"
        )
    seconds = float(hints.get("sso_login_wait_s") or 300)
    log.warning("  [SIGN-IN REQUIRED] The network asks for a Microsoft (Azure) sign-in before the site loads.")
    log.warning("  Sign in in the open browser window (it is kept in the profile); waiting up to %ds.", int(seconds))
    if not await wait_out_microsoft_login(page, int(seconds * 1000)):
        raise LoginWallBlocked("the Microsoft (Azure) sign-in was not completed in time")
    log.info("  Microsoft sign-in done; back on %s", await _url(page))


async def _arrive(page: Any, hints: dict[str, Any], headless: bool = False) -> None:
    """After a navigation: get past any Microsoft (Azure) sign-in, load, sit out any virtual queue or bot check, and give
    the SPA time to hydrate."""
    await clear_microsoft_login(page, hints, headless)
    await settle(page, int(hints.get("settle_ms") or 1500))
    if not await wait_out_queue(page, float(hints.get("queue_wait_s") or 300)):
        raise LoginWallBlocked("still in the virtual waiting room after the queue limit")
    await wait_out_bot_check(page, headless)
    await wait_for_hydration(page, float(hints.get("hydration_wait_s") or 10))


SCROLL_PAGE = re.compile(r"^\s*scroll\s+(down|up)\b", re.IGNORECASE)


async def _scroll_page(
    page: Any, step: int, decision: NextAction, hints: dict[str, Any], history: list[str]
) -> bool:
    """'Scroll down one screen': done on the window itself. Resolved by observe(), it cost a model call and its target
    was the page wrapper, whose header text (a sign-up link) the never-click list refused. True if it scrolled."""
    found = SCROLL_PAGE.match(decision.instruction or "")
    if not found:
        return False
    height = float(await safe_evaluate(page, "window.innerHeight", default=900) or 900)
    delta = int(height * 0.8) * (1 if found.group(1).lower() == "down" else -1)
    try:
        await page.scroll(400, height / 2, 0, delta)
    except BROWSER_ERRORS as error:
        log.debug("Wheel scroll failed (%s); scrolling with script", error)
        await safe_evaluate(page, f"window.scrollBy(0, {delta})")
    await settle(page, int(hints.get("settle_ms") or 1500))
    history.append(f"step {step}: {decision.instruction} -> ok (scrolled the page)")
    return True


# A decision that says the page is still loading and it should wait ('wait for the page to finish loading').
WAIT_WORDS = re.compile(
    r"\bwait\s+for\s+(?:the\s+)?(?:page|it|options|section|content|delivery\s+options)?\s*(?:to\s+)?"
    r"(?:load|finish|complete)|\bstill\s+loading\b|\bis\s+(?:currently\s+)?(?:loading|processing)\b",
    re.IGNORECASE,
)
WAIT_S = 3.0


async def _wait_instead(
    step: int, decision: NextAction, elements: Observation, context: dict[str, Any], history: list[str]
) -> bool:
    """The model says the page is still loading: wait WAIT_S and look again instead of acting (it has no wait action,
    and once clicked a footer legal link instead). Once per page state; True if this step waited."""
    if not WAIT_WORDS.search(f"{decision.instruction or ''} {decision.reason or ''}"):
        return False
    waited: set[str] = context.setdefault("waited_states", set())
    state = f"{stable_url(elements.url)}|{compute_dom_hash(elements)}"
    if state in waited:
        return False
    waited.add(state)
    log.info("Step %d: the model says the page is still loading; waiting %.0fs", step + 1, WAIT_S)
    await asyncio.sleep(WAIT_S)
    history.append(f"step {step}: the page was still loading: waited {WAIT_S:.0f}s and looked again")
    return True


MISSING_LIMIT = 3  # 'not on this page' refusals on one page before the run leaves it


def missing_note(label: str, with_image: bool, repeated: bool) -> str:
    """The refusal for a click on a label that is not listed. With a screenshot on the step, the label is most likely
    a picture (a product in a catalogue page's image); named a second time, it is called out as not a control."""
    if with_image:
        line = (f"'{label}' is only in the picture, not a control on this page. Choose a listed element, or use "
                "search / a category link")  # fmt: skip
    else:
        line = f"'{label}' is not on this page; choose from the observed elements"
    if repeated:
        line += f". '{label}' is not a control on this page: don't name it again"
    return line


async def _missing_label(
    page: Any, step: int, decision: NextAction, elements: Observation | None, context: dict[str, Any],
    history: list[str],
) -> None:
    """The refusal for a missing label, counted per page: the second time the same label is named it is called out
    as not a control, and the third refusal on one page leaves it (Back), as the stagnation guard does for clicks
    that change nothing. One catalogue viewer took 15 such refusals for products that were only in its images."""
    label = str(decision.missing_label)
    page_key = bare_url(elements.url if elements is not None else await _url(page))
    counts: dict[str, list[str]] = context.setdefault("missing_labels", {})
    named = counts.setdefault(page_key, [])
    named.append(label.lower())
    note = missing_note(label, bool(context.get("step_image")), named.count(label.lower()) >= 2)
    history.append(f"step {step}: {note}")
    if len(named) >= MISSING_LIMIT:
        counts[page_key] = []
        log.info("Step %d: %d labels named on this page are not on it; going back", step + 1, len(named))
        await _leave_page(page, context)
        history.append(f"step {step}: {len(named)} named elements were not on this page: went back. Use the site "
                       "search or a category link to reach a page that lists products")  # fmt: skip


async def _leave_page(page: Any, context: dict[str, Any]) -> None:
    """Back in history; the site's home page when there is no page to go back to."""
    before = await _url(page)
    try:
        await page.go_back()
    except Exception as error:  # noqa: BLE001 - no history entry: the home page instead
        log.debug("  Back failed (%r)", error)
    if await _url(page) == before and (home := str((context.get("hints") or {}).get("site_url") or "")):
        await page.goto(home)
    await _arrive(page, context.get("hints") or {}, bool(context.get("headless")))


async def _without_acting(
    page: Any, step: int, decision: NextAction, hints: dict[str, Any], history: list[str],
    elements: Observation | None = None, context: dict[str, Any] | None = None,
) -> bool:
    """A step that needs no act(): a label the page does not have (nothing clicked, so the next step decides again
    rather than scroll), or a page scroll. True if the step is done."""
    if decision.missing_label:
        await _missing_label(page, step, decision, elements, context if context is not None else {}, history)
        return True
    return await _scroll_page(page, step, decision, hints, history)


async def recover_from_stagnation(page: Any, hints: dict[str, Any] | None = None) -> None:
    """Nothing changed since the last step: scroll to reveal off-screen Continue/Checkout buttons and sticky footers."""
    hints = hints or {}
    size = await safe_evaluate(page, "({ w: window.innerWidth, h: window.innerHeight })", default={})
    width = float((size or {}).get("w") or 1280)
    height = float((size or {}).get("h") or 900)
    try:
        await page.scroll(width / 2, height / 2, 0, height * 0.8)
    except BROWSER_ERRORS as error:
        log.debug("Wheel scroll failed (%s); scrolling with script", error)
        await safe_evaluate(page, f"window.scrollBy(0, {int(height * 0.8)})")
    await settle(page, int(hints.get("settle_ms") or 1500))
    log.info("  Stagnation: scrolled down")


FILL_METHODS = ("fill", "type")


def typing_action(instruction: str, target: Any) -> Any:
    """The observed field, set to type what the instruction types, so `cdp_act` needs no resolving observe() (a
    second model call with the whole accessibility snapshot). None when the instruction is not a typing step, the
    target is not a fill / type element, or the text cannot be read from the instruction: then cdp_act resolves the
    element from the instruction as before.

    A placeholder stays a placeholder (["%address%"]): Stagehand 4.4 replaces it from `variables` when it acts on a
    given action (takeDeterministicAction), with no model call, so the value still never reaches a prompt. Literal
    text is taken from the instruction's quotes.
    """
    if target is None or str(getattr(target, "method", "") or "").lower() not in FILL_METHODS:
        return None
    if not TYPE_VERB.search(instruction) or (text := typed_text(instruction)) is None:
        return None
    update = {"method": "fill", "arguments": [text]}
    if hasattr(target, "model_copy"):
        return target.model_copy(update=update)
    if isinstance(target, dict):
        return {**target, **update}
    return None


# Closing a popup: the instruction or the chosen element names a close / dismiss control or the x sign.
CLOSES = re.compile(r"^\W*(?:close|dismiss)\b|\bclose\b|\bdismiss\b|[×✕✖]", re.IGNORECASE)


SELECT_VERB = re.compile(r"^\s*(?:select|choose|pick)\b", re.IGNORECASE)


# A select instruction that names no option: 'Select an available option', 'the first available size', 'any size'.
VAGUE_OPTION = re.compile(
    r"\b(?:an?|any|the\s+first)\s+(?:available\s+|in[\s-]stock\s+)?(?:option|size|colou?r|value|one|choice)\b"
    r"|\bfirst\s+available\b",
    re.IGNORECASE,
)
SOLD_OUT_OPTION = re.compile(r"\((?:sold out|disabled|out of stock|unavailable)\)$|sold\s*out|out\s+of\s+stock|notify\s+me",
                             re.IGNORECASE)  # fmt: skip


def _letters_only(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _control_at(target: Any, observed: Observation | None) -> dict[str, Any] | None:
    xpath = str(getattr(target, "selector", "") or "").removeprefix("xpath=")
    if observed is None or not xpath:
        return None
    return next((c for c in observed.controls if isinstance(c, dict) and c.get("xpath") == xpath), None)


def select_action(
    instruction: str, target: Any, observed: Observation | None = None, pick_available: bool = False
) -> Any:
    """A native dropdown from the DOM-built element list (dom_elements.py) carries no option: set the one the
    instruction quotes first ("Select 'ACT' from the 'State' dropdown"); the dropdown's own name, quoted, is not an
    option. With `pick_available` (a retail order), an instruction that names no option ('Select an available option
    in the 'SIZE:' dropdown') gets the first option that is not sold out or disabled. The target unchanged when it is
    not such a dropdown or already has its option; None when it is one but no option can be named (cdp_act then
    resolves the element from the instruction)."""
    if target is None or str(getattr(target, "method", "") or "") != "selectOptionFromDropdown":
        return target
    if getattr(target, "arguments", None):
        return target
    control = _control_at(target, observed)
    own = {_letters_only(name) for name in QUOTED_LABEL.findall(str(getattr(target, "description", "") or ""))[:1]}
    if control is not None:
        own.add(_letters_only(scanned_name(control)))
    labels = [label for label in QUOTED_LABEL.findall(instruction) if _letters_only(label) not in own]
    chosen = labels[0] if SELECT_VERB.search(instruction) and labels else None
    if chosen is None and pick_available and control is not None and VAGUE_OPTION.search(instruction):
        options = [str(o) for o in control.get("options") or []]
        bad = {str(o).split(" (")[0] for o in control.get("unavailable_options") or []}
        chosen = next((o for o in options if o not in bad and not SOLD_OUT_OPTION.search(o)), None)
        if chosen is not None:
            log.info("  %r names no option; selecting the first available one, %r", instruction[:80], chosen)
    if chosen is None:
        return None
    return target.model_copy(update={"arguments": [chosen]}) if hasattr(target, "model_copy") else target


def _closes_something(instruction: str, target: Any) -> bool:
    description = str(getattr(target, "description", "") or "") if target is not None else ""
    if not (CLICK_VERB.search(instruction) or re.match(r"^\W*(?:close|dismiss)\b", instruction, re.IGNORECASE)):
        return False
    return bool(CLOSES.search(instruction) or CLOSES.search(description))


def flagged_xpaths(observed: Observation) -> set[str]:
    """The xpaths of the observed elements the clickable check flagged (covered by a popup, off-screen, hidden)."""
    return {str(getattr(observed.actions[i], "selector", "") or "").removeprefix("xpath=")
            for i in observed.blocked if i < len(observed.actions)}  # fmt: skip


def cart_panel_checkout(observed: Observation | None) -> str | None:
    """The label of a clickable 'Checkout' / 'View cart' / 'Review cart' / 'View bag' / 'Go to cart' button in an open
    panel: a scanned control inside a dialog or inside the popup the scan found by its geometry (a cart drawer with no
    dialog role), or an observed element whose short description names one as a button or link and that the
    clickable check did not flag (so it is not under the popup). None if there is none."""
    if observed is None:
        return None
    # A panel button the clickable check flagged (a sign-up popup's backdrop over the cart panel's 'Go to cart') is
    # not one to use: closing that popup was refused for it, and clicking it was refused as covered, a deadlock.
    covered = flagged_xpaths(observed)
    # Only a listed control counts: a hidden mini-cart flyout is never listed, so its 'Checkout' is never flagged
    # either, and it refused closing a survey over the cart (Phase 6: a deadlock of 11 steps).
    listed = {str(getattr(a, "selector", "") or "").removeprefix("xpath=")
              for i, a in enumerate(observed.actions[: observed.describe_limit]) if i not in observed.unavailable}  # fmt: skip
    for control in observed.controls:
        if not isinstance(control, dict) or control.get("disabled") or str(control.get("xpath") or "") in covered:
            continue
        if control.get("xpath") and observed.actions and str(control["xpath"]) not in listed:
            continue
        if not (control.get("in_dialog") or control.get("in_popup")):
            continue
        if not (control.get("tag") in ("a", "button") or control.get("role") in ("button", "link")):
            continue
        text = " ".join(str(control.get("text") or control.get("label") or "").split())
        if CART_PANEL_BUTTON.match(text):
            return text
    for index, action in enumerate(observed.actions[:DESCRIBE_LIMIT]):
        if index in observed.blocked or index in observed.unavailable:
            continue
        if (label := described_cart_button(str(getattr(action, "description", "") or ""))) is not None:
            return label
    return None


NOT_A_CART_PANEL = re.compile(r"\bsurvey\b|\bfeedback\b|questionnaire|popup in a frame", re.IGNORECASE)


def refuse_closing_cart_panel(instruction: str, target: Any, observed: Observation | None) -> None:
    """After 'Add to cart' a cart drawer opens with a 'Checkout' button: closing it (or a popup over it) first only
    costs steps. Refused only when such a button is there and clickable."""
    if not _closes_something(instruction, target):
        return
    if NOT_A_CART_PANEL.search(f"{instruction} {getattr(target, 'description', '') if target is not None else ''}"):
        return  # a survey or feedback pop-up is never the cart panel: closing it is always allowed
    if observed is not None and popup_kind(observed.dom) == "empty":
        return  # an empty bag's 'View bag' leads nowhere: closing it is fine
    if (label := cart_panel_checkout(observed)) is not None:
        raise SelfExplainedRefusal(f"the cart panel has a '{label}' button: click that instead of closing the panel")


# A dialog's own way on: opened by 'Continue to check-out', it asks how to go on ('Continue as guest').
STEP_ACTION = re.compile(
    r"^\W*(?:continue\s+as\s+(?:a\s+)?guest|guest\s+check\s?out|check\s?out\s+as\s+(?:a\s+)?guest"
    r"|(?:proceed\s+to\s+|continue\s+to\s+)?(?:secure\s+)?check\s?out|continue|proceed)\b"
    r"(?!\s+(?:shopping|browsing|without|reading|to\s+(?:shop|site|store|home)))",
    re.IGNORECASE,
)
# Closing or declining a dialog: a close control, Escape, 'Not now', 'No thanks', 'Maybe later'.
DISMISSES = re.compile(r"\b(?:close|dismiss|escape|esc|not\s+now|no\s+thanks|maybe\s+later|cancel)\b|[×✕✖]",
                       re.IGNORECASE)  # fmt: skip


def refuse_closing_step_dialog(instruction: str, target: Any, observed: Observation | None) -> None:
    """An open dialog that lists a guest, checkout or continue action is the next step: closing or declining it is
    refused, naming that action (a checkout's 'Continue as guest' dialog was closed three times, then opened again).
    A popup with no such action (a newsletter, cookies) may still be closed, and so may one that covers that action:
    a gift popup over a cart drawer's 'CHECKOUT' had its close refused for that 'CHECKOUT', which was itself refused as
    covered, for 25 steps."""
    if observed is None:
        return
    labels = QUOTED_LABEL.findall(instruction)
    target_text = str(getattr(target, "description", "") or "") if target is not None else ""
    own = OWN_NAME.match(target_text)
    named = labels[0] if labels else (own.group("name") if own else instruction)
    if not DISMISSES.search(named) or STEP_ACTION.search(named):
        return
    covered = flagged_xpaths(observed)
    steps = [
        " ".join(scanned_name(c).split()) for c in observed.controls
        if isinstance(c, dict) and in_open_dialog(c) and not c.get("disabled") and STEP_ACTION.search(scanned_name(c))
        and str(c.get("xpath") or "") not in covered
    ]  # fmt: skip
    if not steps:
        return
    guest = [s for s in steps if "guest" in s.lower()]
    raise SelfExplainedRefusal(f"this dialog is the next step: click '{(guest or steps)[0]}' instead of closing it")


# A product's own option controls in a panel: a pick-one choice, a dropdown, or a field named size / colour.
PANEL_OPTION = re.compile(r"\bsize\b|\bcolou?r\b|\bfit\b|\blength\b|\bvariant\b|\bstyle\b", re.IGNORECASE)
QUICK_VIEW_REFUSAL = (
    "this panel is the product: choose a size (or other option) in it, then click its '{add}' button. Closing it "
    "and opening another product's panel only goes round in circles"
)


def quick_view_panel(observed: Observation | None) -> str:
    """The add-to-cart label of an open dialog or popup that is a product's quick view: it holds an uncovered
    add-to-cart control together with option controls (size, colour), at least one of them available. '' if none."""
    if observed is None:
        return ""
    covered = flagged_xpaths(observed)
    panel = [c for c in observed.controls if isinstance(c, dict) and in_open_dialog(c)]
    adds = [scanned_name(c) for c in panel if ADD_TO_CART.search(scanned_name(c))
            and str(c.get("xpath") or "") not in covered]  # fmt: skip
    options = [c for c in panel if c.get("choice") or c.get("tag") == "select"
               or PANEL_OPTION.search(f"{c.get('group') or ''} {c.get('label') or ''}")]  # fmt: skip
    if not adds or not options or all(c.get("disabled") or c.get("unavailable") for c in options):
        return ""
    return " ".join(adds[0].split())[:40]


def _closing_label(instruction: str, target: Any) -> str:
    """What a step that closes or declines something names: its first quoted label, the target's own name, or the
    instruction. '' when the step closes nothing (or moves on: 'Continue')."""
    labels = QUOTED_LABEL.findall(instruction)
    target_text = str(getattr(target, "description", "") or "") if target is not None else ""
    own = OWN_NAME.match(target_text)
    named = labels[0] if labels else (own.group("name") if own else instruction)
    return named if DISMISSES.search(named) and not STEP_ACTION.search(named) else ""


def refuse_closing_quick_view(instruction: str, target: Any, observed: Observation | None, archetype: Any) -> None:
    """On a retail order with nothing added yet, closing a product's quick view ('Select options': sizes, 'Add to
    Bag', 'View Details') is refused, naming its add button: two listings' 'Choose' drawers were closed as covering
    popups and another product's opened, 14 times each."""
    if archetype not in RETAIL_ARCHETYPES or observed is None or added_to_cart(observed.dom):
        return
    if not _closing_label(instruction, target) or not (add := quick_view_panel(observed)):
        return
    raise SelfExplainedRefusal(QUICK_VIEW_REFUSAL.format(add=add))


# A cross-sell bundle's button: 'Add 4 Items To Basket', 'Add all 3 to cart'.
BUNDLE_ADD = re.compile(r"\badd\s+(?:all\s+)?\d+\s+(?:items|products)\b|\badd\s+all\b", re.IGNORECASE)
OPENED_DIALOG = "opened a dialog"
CLOSED_DIALOG = "closed a dialog"
REOPEN_REFUSAL = (
    "that product's options panel was opened before and closed with no option chosen: don't open it again. Choose "
    "a size in a product's panel and add it, or open a different product"
)


@dataclass
class QuickViews:
    """Panels a click opened and a later step closed with no option chosen in between, by what opened them
    (`click_key`) on the page they were opened from: a listing's quick view opened again and again, the same product
    seven times. Per page, so another product page built from the same template (same xpath, same 'Add to Cart')
    can still open its own panel."""

    opener: str = ""  # what opened the panel that is open now, as "<page>|<click_key>"
    chose: bool = False  # an option was chosen in it
    closed: set[str] = field(default_factory=set)

    def refused(self, decision: NextAction | None, url: str = "", observed: Observation | None = None) -> bool:
        """Reopening a panel closed with nothing chosen. Never a link to a product page, and never an option's choice
        (a size): only the button that opened that product's panel (Phase 6: a listing's product link was refused 36
        times, a size choice for 14 steps)."""
        if not (key := click_key(decision)) or f"{bare_url(url)}|{key}" not in self.closed:
            return False
        return not (_clicks_link(decision) or _chooses_option(decision, observed))

    def record(
        self, decision: NextAction | None, history_line: str, observed: Observation | None, url: str = ""
    ) -> None:
        if "-> ok" not in history_line:
            return
        if OPENED_DIALOG in history_line and (key := click_key(decision)):
            self.opener, self.chose = f"{bare_url(url)}|{key}", False
        elif CLOSED_DIALOG in history_line:
            if self.opener and not self.chose and not _cross_sell_panel(observed):
                self.closed.add(self.opener)
            self.opener = ""
        elif self.opener and (_chooses_option(decision, observed) or _added_in_panel(decision, observed)):
            self.chose = True


def _added_in_panel(decision: NextAction | None, observed: Observation | None) -> bool:
    """The step added the item from the panel: an add click, or the page says it is in the bag."""
    if decision is not None and is_add_click(decision.instruction or "", decision.target):
        return True
    return observed is not None and bool(added_to_cart(observed.dom))


def _clicks_link(decision: NextAction | None) -> bool:
    """The click is on a link (to a product page), by its target's description or the instruction's words."""
    if decision is None:
        return False
    description = str(getattr(decision.target, "description", "") or "") if decision.target is not None else ""
    return bool(re.search(r"'\s+link\b", description) or re.search(r"'\s+link\b", decision.instruction or ""))


def _cross_sell_panel(observed: Observation | None) -> bool:
    """The open panel holds other products (its controls are marked cross-sell, or it offers a bundle's 'Add 4 Items'
    button): an 'Often Bought Together' modal after an add, not the product's own options panel."""
    panel = [c for c in (observed.controls if observed is not None else []) if isinstance(c, dict) and in_open_dialog(c)]
    return any(c.get("cross_sell") or BUNDLE_ADD.search(scanned_name(c)) for c in panel)


def _chooses_option(decision: NextAction | None, observed: Observation | None) -> bool:
    """The step chose an option: a dropdown choice, a target listed as an option / radio, or a click whose label is
    a choice control's option in the scan."""
    if decision is None or not decision.instruction:
        return False
    if SELECT_VERB.search(decision.instruction):
        return True
    description = str(getattr(decision.target, "description", "") or "") if decision.target is not None else ""
    if re.search(r"' option '|\bradio\b|\bselected\b", description):
        return True
    labels = {" ".join(label.lower().split()) for label in QUOTED_LABEL.findall(decision.instruction)}
    return any(c.get("choice") and " ".join(str(c.get("option") or "").lower().split()) in labels
               for c in (observed.controls if observed is not None else []) if isinstance(c, dict))  # fmt: skip


# The model's reason saying the payment step is on screen ('The payment step is showing on this page', 'reaching the
# payment step goal'), not that it comes next ('continue to the payment step') or is not there yet.
PAYMENT_CLAIM = re.compile(
    r"\bpayment\s+(?:step|page|section|options?|methods?)\b(?!\s+(?:is|are)\s+not\b)[^.]{0,30}?"
    r"\b(?:is|are)\s+(?:now\s+)?(?:showing|shown|visible|displayed|open)\b"
    r"|\b(?:have|has)\s+reached\s+the\s+payment\b|\breaching\s+the\s+payment\s+step\s+goal\b"
    r"|\b(?:is|are)\s+at\s+the\s+payment\b",
    re.IGNORECASE,
)


def claims_payment_step(reason: str | None) -> bool:
    """The model says the payment step is on screen: worth one more model-free look at the page."""
    return bool(reason and PAYMENT_CLAIM.search(reason))


PAYMENT_SETTLE_S = 2.5


async def _second_look(
    page: Any, step: int, decision: NextAction, elements: Observation, context: dict[str, Any], history: list[str],
    entry: EntryClassification,
) -> dict[str, Any] | None:
    """When the model says the payment step is showing and the wall check said no, look once more after the page
    settles (once per page): a checkout scanned 0.5 s after 'Continue' saw only its 'Edit' buttons, the payment section
    rendered a moment later, and the run went on to edit its details and end BLOCKED. DONE only on real signals."""
    said = f"{decision.reason or ''} {decision.blocked_reason or ''}"
    if not claims_payment_step(said) or context.get("payment_second_look") == elements.url:
        return None
    context["payment_second_look"] = elements.url
    await asyncio.sleep(PAYMENT_SETTLE_S)
    again = Observation(dom=await scan_dom(page), url=await _url(page))
    if await is_at_checkout(page, again):
        vetoed, by = await _vision_vetoes(page, context, again, "second_look", step,
                                          "the model says the payment step shows and the page signals agree", history)  # fmt: skip
        if vetoed:
            return None
        log.info("  The model said the payment step shows; a second look %.1f s later confirms it", PAYMENT_SETTLE_S)
        await snapshot(page, context, f"step-{step + 1:02d}_checkout-reached")
        return _done("DONE", step, again.url or elements.url, history=history, entry=entry, confirmed_by=by)
    if (gate := _gate(context)) is not None:
        answer = await gate.judge(page, _state_key(again), again.url, "model_claim", step,
                                  "the model says the payment step shows; the page's own signals did not fire")  # fmt: skip
        verdict = gate.details.get(_state_key(again))
        if context.get("archetype") in RETAIL_ARCHETYPES and (
            (verdict is not None and verdict.fulfilment == "pickup") or (said := await _pickup_chosen(page))
        ):
            _pickup_veto(context, again, step, "" if verdict is not None and verdict.fulfilment == "pickup" else said,
                         history)  # fmt: skip
            return None
        if answer == "open":
            log.info("  The model said the payment step shows; the screenshot confirms it (no page signal fired)")
            await snapshot(page, context, f"step-{step + 1:02d}_checkout-reached")
            return _done("DONE", step, again.url or elements.url, history=history, entry=entry, confirmed_by="vision")
    log.info("  The model said the payment step shows; a second look found no payment signals, going on")
    return None


def _gate(context: dict[str, Any]) -> PaymentGate | None:
    gate = context.get("payment_gate")
    return gate if isinstance(gate, PaymentGate) else None


def _state_key(observed: Observation) -> str:
    """One page state for the payment check: its address and its interactive DOM."""
    return f"{bare_url(observed.url)}|{compute_dom_hash(observed)}"


def _page_key(observed: Observation) -> str:
    """One checkout page for the veto count: its address, its first headings and the names of its fields, without
    their values. Typing into a field keeps the key; a new checkout step (a new heading, a new set of fields) changes
    it."""
    dom = observed.dom
    fields = sorted({
        f"{c.get('tag')}:{c.get('type') or c.get('role') or ''}:{str(c.get('label') or '')[:40]}"
        for c in dom.get("controls") or []
        if isinstance(c, dict) and c.get("tag") in ("input", "select", "textarea")
    })  # fmt: skip
    heads = [str(h) for h in (dom.get("headings_stable") or dom.get("headings") or [])[:3]]
    digest = hashlib.sha1("\n".join([*heads, *fields]).encode()).hexdigest()[:12]
    return f"{bare_url(observed.url)}|{digest}"


CARD_SIGNALS = frozenset({"card_number", "cvv", "expiry", "card_input"})
# What a screenshot of open card fields can still be read as, and is then believed: not a checkout step at all.
NOT_A_CHECKOUT_STEP = ("login", "cart", "product_or_listing")
CHOICE_SIGNALS = frozenset({"payment_choices", "payment_options"})


def _dom_signals(observed: Observation) -> CheckoutSignals:
    """The payment signals of the scan alone (its shown frames, fields and buttons): no page call."""
    frames = [" ".join(str(f.get(k) or "") for k in ("src", "name", "title"))
              for f in observed.dom.get("iframes") or [] if isinstance(f, dict) and f.get("visible", True)]  # fmt: skip
    return checkout_signals(frames, observed, observed.url)


def _card_fields(observed: Observation) -> list[dict[str, Any]]:
    """The page's own card fields (card number, expiry, CVV, cardholder name), in page order."""
    out = []
    for control in observed.dom.get("controls") or []:
        if not isinstance(control, dict) or control.get("tag") not in ("input", "select", "textarea"):
            continue
        label = f"{control.get('label') or ''} {control.get('text') or ''}"
        if any(name != "billing_postcode" and pattern.search(label) for name, pattern in CARD_KINDS) or CARDHOLDER.search(
            label
        ):
            out.append(control)
    return out


CARDHOLDER = re.compile(r"card\s*holder|name\s+on\s+(?:the\s+)?card", re.IGNORECASE)


def _found_text(observed: Observation) -> str:
    """What the page's own fields say about payment, for the check's text: card field names, then payment kinds."""
    names = [f"'{scanned_name(c)[:40]}'" for c in _card_fields(observed)[:4] if scanned_name(c)]
    kinds = sorted(payment_options(observed.dom))
    if kinds:
        names.append("payment choices: " + ", ".join(kinds))
    return ", ".join(names)


# Scroll the strongest payment signal into view: the first card field (by xpath), else a card or payment frame, else
# a payment heading. Returns the scroll position before, or null when there was nothing to scroll to.
JS_SCROLL_TO_PAYMENT = r"""(xpaths => {
    const before = window.scrollY;
    const shown = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
        return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
    let target = null;
    for (const xp of xpaths) {
        const el = document.evaluate(xp, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
        if (el && shown(el)) { target = el; break; }
    }
    if (!target) target = Array.from(document.querySelectorAll('iframe')).find(f => shown(f)
        && /card|stripe|adyen|braintree|cybersource|payment|checkout\.com/i.test(`${f.src} ${f.title} ${f.name}`)) || null;
    if (!target) target = Array.from(document.querySelectorAll('h1, h2, h3, h4, legend, [role="heading"]')).find(h => shown(h)
        && /^\s*(?:\d+\.?\s*)?(?:secure\s+)?payment\b/i.test(h.innerText || '')) || null;
    if (!target) return null;
    target.scrollIntoView({block: 'center', inline: 'nearest'});
    return before;
})"""


async def _payment_shot(page: Any, observed: Observation) -> bytes | None:
    """A screenshot taken with the page's strongest payment signal in view (a card field, a card frame, the payment
    heading), then the page scrolled back. None when there is nothing to scroll to or the screenshot fails: the
    viewport the scan saw can have the card fields above or below it."""
    xpaths = [str(c.get("xpath")) for c in _card_fields(observed) if c.get("xpath") and not c.get("in_frame")]
    try:
        before = await safe_evaluate(page, f"({JS_SCROLL_TO_PAYMENT})({json.dumps(xpaths)})", default=None)
    except Exception as error:  # noqa: BLE001 - the step's own screenshot is used instead
        log.debug("  Could not scroll to the payment signal: %r", error)
        return None
    if not isinstance(before, int | float):
        return None
    await asyncio.sleep(0.3)
    jpeg = await capture(page)
    await safe_evaluate(page, f"window.scrollTo(0, {float(before)})", default=None)
    return jpeg


# A delivery or pickup choice's own name, for checking the pickup check against the element list.
PICKUP_WORDS = re.compile(r"click\s*(?:&|and|\+)\s*collect|\bpick\s*-?\s*up\b|\bcollect(?:ion)?\b|\bin[\s-]*store\b", re.I)
DELIVERY_WORDS = re.compile(r"\bdeliver(?:y|ed)?\b|\bship(?:ping)?\b|\bcourier\b|\bpostal\b", re.I)

# A checkout set to store pickup: a chosen option that says collect / pick up, a 'Collection details' heading, or an
# order summary's 'Click and collect $5'. The site can choose it itself, so this reads the page, not the clicks.
JS_PICKUP_CHOSEN = r"""(() => {
    const COLLECT = /click\s*(?:&|and|\+|'?n'?)\s*collect|\bpick\s*-?\s*up\b|\bcollect(?:ion)?\s+(?:from|at|in)\b|\bin[\s-]*store\s+(?:pick|collect)|reserve\s*(?:&|and)\s*collect/i;
    const DELIVER = /\bdeliver(?:y|ed)?\b|\bship(?:ping)?\b|\bcourier\b/i;
    const clean = t => (t || '').replace(/\s+/g, ' ').trim();
    const shown = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
        return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
    const SELECTED_CLASS = /(?:^|[\s_-])(?:selected|active|checked|is-selected|is-active|is-checked)(?:$|[\s_-])/i;
    const textOf = el => {
        if (el.tagName === 'INPUT') {
            const label = (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || el.closest('label')
                || el.parentElement;
            return clean(label ? label.innerText : '');
        }
        return clean(el.innerText || el.textContent || '');
    };
    // Chosen means a checked input or option, an aria state equal to "true", or a selected-looking class. The
    // attribute's presence is not enough: an unselected tab carries aria-selected="false" (Phase 6: the delivery
    // tab beside an unselected 'Click & Collect' tab vetoed every DONE).
    const isChosen = el => el.tagName === 'INPUT' || el.tagName === 'OPTION'
        || ['aria-checked', 'aria-selected', 'aria-pressed'].some(a => el.getAttribute(a) === 'true')
        || (!['aria-checked', 'aria-selected', 'aria-pressed'].some(a => el.hasAttribute(a))
            && SELECTED_CLASS.test(typeof el.className === 'string' ? el.className : ''));
    const chosen = Array.from(document.querySelectorAll('input[type="radio"]:checked, input[type="checkbox"]:checked, '
        + '[aria-checked="true"], [aria-selected="true"], [aria-pressed="true"], option:checked, [class]')).filter(isChosen);
    const hiddenInput = el => el.tagName === 'INPUT' && (!shown(el) || Number(getComputedStyle(el).opacity) === 0);
    // A styled toggle: the radio is hidden and its tile shows the choice. When a visible chosen tile says delivery, a
    // hidden checked collect radio is stale (the toggle's own state is what the shopper sees).
    const deliveryShown = chosen.some(el => !hiddenInput(el) && el.tagName !== 'OPTION' && shown(el)
        && (t => t && t.length <= 160 && DELIVER.test(t) && !COLLECT.test(t))(textOf(el)));
    for (const el of chosen) {
        if (el.tagName !== 'OPTION' && !shown(el) && !(el.tagName === 'INPUT' && el.parentElement && shown(el.parentElement))) continue;
        if (hiddenInput(el) && deliveryShown) continue;
        const t = textOf(el);
        if (t && t.length <= 160 && COLLECT.test(t) && !DELIVER.test(t))
            return { said: t.slice(0, 100), by: `${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''} '${t.slice(0, 60)}'` };
    }
    for (const h of document.querySelectorAll('h1, h2, h3, h4, h5, legend, strong, [role="heading"]')) {
        const t = clean(h.innerText);
        if (shown(h) && /^(?:collection\s+details|collect(?:ing)?\s+from\b|pick\s*-?\s*up\s+(?:details|location)\b)/i.test(t))
            return { said: t.slice(0, 100), by: `heading '${t.slice(0, 60)}'` };
    }
    for (const el of document.querySelectorAll('aside, [class*="summary" i]')) {
        const m = shown(el) && clean(el.innerText).match(/click\s*(?:&|and)\s*collect\s*(?:\$\s?\d[\d.]*|free)/i);
        if (m) return { said: m[0], by: 'order summary' };
    }
    return '';
})()"""
PICKUP_NOTE = (
    "this checkout is set to store pickup ('{said}'), which isn't allowed. Go back to the bag and choose home "
    "delivery; if the bag says delivery is unavailable for this item, remove it and choose a different product"
)


async def _pickup_chosen(page: Any) -> str:
    """The words of a chosen store pickup on this page, or ''. The element that matched is logged at debug level."""
    try:
        said = await safe_evaluate(page, JS_PICKUP_CHOSEN, default="")
    except Exception as error:  # noqa: BLE001 - a page that cannot be read is judged as before
        log.debug("  Could not read the delivery method: %r", error)
        return ""
    if isinstance(said, dict):
        log.debug("  Pickup chosen, read from %s", str(said.get("by") or "")[:120])
        said = said.get("said")
    return said if isinstance(said, str) else ""


def _listed_delivery_chosen(observed: Observation) -> str:
    """The listed delivery choice marked selected when the listed pickup choice beside it is not, or ''. The element
    list reads a toggle's state from its own attributes, so when it disagrees with the pickup check, it wins."""
    delivery = pickup = ""
    for control in observed.controls:
        if not (control.get("choice") or control.get("type") == "radio" or control.get("role") in ("radio", "tab")):
            continue
        name = str(control.get("option") or control.get("label") or control.get("text") or "")
        if PICKUP_WORDS.search(name) and not DELIVERY_WORDS.search(name):
            if control.get("checked"):
                return ""
            pickup = pickup or name
        elif DELIVERY_WORDS.search(name) and control.get("checked"):
            delivery = delivery or name
    return delivery if delivery and pickup else ""


async def _page_pickup(page: Any, observed: Observation) -> str:
    """The pickup check's words, unless the element list shows a delivery choice selected beside an unselected
    pickup choice: then '' (the disagreement is logged)."""
    said = await _pickup_chosen(page)
    if said and (shown := _listed_delivery_chosen(observed)):
        log.info("  The pickup check read %r, but the element list has %r selected: trusting the list", said[:60], shown)
        return ""
    return said


def _pickup_veto(context: dict[str, Any], observed: Observation, step: int, said: str, history: list[str]) -> None:
    """A DONE refused because the checkout is set to pickup: one history line per page, and remembered for the run's
    result."""
    context["pickup_seen"] = said or "store pickup"
    noted: set[str] = context.setdefault("pickup_noted", set())
    if (page := _page_key(observed)) not in noted:
        noted.add(page)
        history.append(f"step {step}: {PICKUP_NOTE.format(said=(said or 'pickup')[:60])}")
    log.info("  Not DONE: the checkout is set to store pickup (%s)", (said or "screenshot")[:60])


async def _vision_vetoes(
    page: Any, context: dict[str, Any], observed: Observation, source: str, step: int, why: str, history: list[str]
) -> tuple[bool, str]:
    """For a DONE the page reached (its payment signals, the model's stop before a pay button, the safety brake): the
    screenshot check. Returns (vetoed, confirmed_by). The screenshot is taken with the strongest payment signal
    scrolled into view, and the check is told what the page's fields say. A veto writes a history note once per page
    and spends one of the run's vetoes once per page (typing into its fields does not spend more); the verdict is
    asked again only when the payment signals change. A 'no' that still says the page is the payment page, or quotes
    a payment element, does not veto card fields or payment choices beside a pay button. With no check, a failed one,
    or no vetoes left, the DONE stands ('dom')."""
    retail = context.get("archetype") in RETAIL_ARCHETYPES
    said = await _page_pickup(page, observed) if retail else ""
    if said:
        _pickup_veto(context, observed, step, said, history)  # home delivery only: a pickup order is never DONE
        return True, ""
    gate = _gate(context)
    if gate is None:
        return False, "dom"
    signals = _dom_signals(observed)
    page_key = _page_key(observed)
    key = f"{page_key}|{signals.summary()}"
    jpeg = None
    if key not in gate.verdicts:
        jpeg = await _payment_shot(page, observed)
        if jpeg is None and source == "wall":
            jpeg = context.get("step_jpeg")  # the step's own screenshot, same moment
    answer = await gate.judge(page, key, observed.url, source, step, why, jpeg, _found_text(observed))
    if retail and (verdict := gate.details.get(key)) is not None and verdict.fulfilment == "pickup":
        _pickup_veto(context, observed, step, "", history)  # a veto that spends none of the cap
        return True, ""
    if answer == "open":
        return False, "dom+vision"
    if answer == "unknown":
        return False, "dom"
    inputs, actions = set(signals.input_signals), set(signals.action_signals)
    card = bool(CARD_SIGNALS & inputs)
    choices_and_pay = bool(CHOICE_SIGNALS & inputs) and bool(actions)
    verdict = gate.details.get(key)
    if card and verdict is not None and verdict.page_is not in NOT_A_CHECKOUT_STEP:
        # Card fields are the strongest signal, and the screenshot was taken with them in view: a 'no' that reads the
        # page as a contact or delivery step (the address block above or below the card form) does not veto them.
        log.info("  The screenshot check said not open (%s), but the page's card fields are open: the DONE stands",
                 verdict.page_is)  # fmt: skip
        return False, "dom:card_fields"
    if choices_and_pay and weak_no(verdict):
        log.info("  The screenshot check said not open, but named the payment page or its elements beside payment "
                 "choices and a pay button: the DONE stands")  # fmt: skip
        return False, "dom:payment_choices"
    fresh = page_key not in gate.vetoed_pages
    if not gate.veto(page_key):
        log.info("  The screenshot says this is not the payment step, but %d vetoes are spent: the page decides",
                 MAX_VETOES)  # fmt: skip
        return False, "dom"
    if fresh:
        reason = str(gate.checks[-1].get("reason") or "") if gate.checks else ""
        history.append(f"step {step}: {veto_note(reason)}")
    log.info("  Not DONE: the screenshot says this is not the payment step (%s)", source)
    return True, ""


# A field asking where to deliver, by its own name ('Enter your suburb or postcode', 'Suburb search').
LOCATION_FIELD_NAME = re.compile(r"post\s*code|suburb|delivery\s+location|your\s+location", re.IGNORECASE)
LOCATION_REFUSAL = "this panel asks where to deliver"
ADDED_TO_CART_STEP = re.compile(r"\badd(?:ed)?\s+(?:\d+\s+items?\s+)?to\s+(?:cart|bag|basket|trolley)\b", re.IGNORECASE)


def refuse_closing_location_panel(
    instruction: str, target: Any, observed: Observation | None, context: dict[str, Any]
) -> None:
    """On a retail order, closing a panel that asks for a postcode or suburb is refused, naming its field: 'Add to
    cart' opened a location dialog (and on another store a drawer the scan did not read as a dialog), the model closed
    it and pressed 'Add to cart' again 13 times. The panel's field is an empty, clickable postcode or suburb field in
    the open dialog, or anywhere in the page right after an add to cart; not one under the popup being closed, nor in
    the header."""
    if observed is None or context.get("archetype") not in RETAIL_ARCHETYPES or not CLICK_VERB.search(instruction):
        return
    labels = QUOTED_LABEL.findall(instruction)
    target_text = str(getattr(target, "description", "") or "") if target is not None else ""
    own = OWN_NAME.match(target_text)
    named = labels[0] if labels else (own.group("name") if own else instruction)
    if not DISMISSES.search(named) or STEP_ACTION.search(named):
        return
    last = str(context.get("last_step") or "")
    after_add = bool(ADDED_TO_CART_STEP.search(last)) or LOCATION_REFUSAL in last  # still, after its own refusal
    fields = []
    for index, action in enumerate(observed.actions):
        description = str(getattr(action, "description", "") or "")
        name = own.group("name") if (own := OWN_NAME.match(description)) else ""
        notes = description[len(name) + 2:]
        if (not name or not LOCATION_FIELD_NAME.search(name) or " field (empty" not in notes
                or index in observed.blocked or index in observed.unavailable
                or "header / navigation" in notes or "in the footer" in notes):
            continue
        if after_add or "in the open dialog" in notes:
            fields.append(name)
    if fields:
        raise SelfExplainedRefusal(
            f"{LOCATION_REFUSAL}: type %postcode% into the '{fields[0]}' field, choose the matching "
            "suggestion, then its Save / Confirm button. Closing it leaves the item out of the cart"
        )


# The one exception to home delivery only: a product page whose add to cart (or stock check) opened a store /
# location picker before anything is in the cart. The store it sets is for stock checks; delivery is still chosen
# in the cart and at checkout.
STORE_PICKER = re.compile(r"\bstores?\b|post\s*code|suburb|\blocation\b", re.IGNORECASE)
ADD_OR_STOCK_STEP = re.compile(
    r"\badd(?:ed)?\s+(?:\d+\s+items?\s+)?to\s+(?:cart|bag|basket|trolley)\b|\bcheck\s+(?:stock|availability)\b"
    r"|\bavailability\b",
    re.IGNORECASE,
)
STORE_CHOICE = re.compile(
    r"^\s*(?:select|choose|pick|use)\s*$|\b(?:select|choose|set|use|pick)\s+(?:as\s+)?(?:this|my|a|the)?\s*store\b"
    r"|\bset\s+as\s+my\s+store\b|\bmake\s+(?:this\s+)?my\s+store\b",
    re.IGNORECASE,
)


def _picker_controls(observed: Observation) -> list[dict[str, Any]]:
    return [c for c in observed.controls if isinstance(c, dict) and in_open_dialog(c)]


def store_picker_for_stock(observed: Observation, context: dict[str, Any]) -> bool:
    """A retail product page, nothing in the cart, an open dialog that is a store / location picker, and the add to
    cart or stock check among the last steps (and only picker steps since)."""
    if context.get("archetype") not in RETAIL_ARCHETYPES or not is_product_page(observed.dom, observed.url):
        return False
    adds = context.get("cart_adds")
    badge = cart_badge(observed.dom)
    if (isinstance(adds, CartAdds) and adds.url) or (badge is not None and badge[0] > 0) or added_to_cart(observed.dom):
        return False
    dialog = _picker_controls(observed)
    if not any(STORE_PICKER.search(f"{scanned_name(c)} {c.get('label') or ''}") for c in dialog):
        return False
    recent = [str(line) for line in context.get("recent_steps") or []]
    since = next((i for i in range(len(recent) - 1, -1, -1) if ADD_OR_STOCK_STEP.search(recent[i])), None)
    if since is None:
        return False
    return all(POSTCODE_TYPED.search(line) or STORE_CHOICE.search(name) or STORE_PICKER.search(name)
               for line in recent[since + 1:] if (name := clicked_name(line, None)))


POSTCODE_TYPED = re.compile(r"%postcode%", re.IGNORECASE)


def allowed_store_choice(instruction: str, target: Any, observed: Observation | None, context: dict[str, Any]) -> bool:
    """While `store_picker_for_stock` holds: a click on the picker's FIRST store choice ('Select store', 'Set as my
    store'). Everything else about stores stays refused."""
    if observed is None or not context.get("store_picker_for_stock") or not CLICK_VERB.search(instruction):
        return False
    if not STORE_CHOICE.search(clicked_name(instruction, target)):
        return False
    choices = [c for c in _picker_controls(observed) if STORE_CHOICE.search(scanned_name(c))]
    if not choices:
        return False
    xpath = str(getattr(target, "selector", "") or "").removeprefix("xpath=") if target is not None else ""
    return not xpath or xpath == choices[0].get("xpath")


def refuse_newsletter(instruction: str, target: Any, observed: Observation | None) -> None:
    """A click on a newsletter / loyalty sign-up band's button, or typing into its field, is refused: it is not the
    checkout (an email typed into a footer band, then 'Go', opened a 'Join / Sign in' panel and ended the run)."""
    target_text = str(getattr(target, "description", "") or "") if target is not None else ""
    if "newsletter sign-up" in target_text:
        raise SelfExplainedRefusal(NEWSLETTER_REFUSAL)
    if observed is None or not (labels := QUOTED_LABEL.findall(instruction)):
        return
    if TYPE_VERB.search(instruction):
        named = (typed_field(instruction) or labels[-1]).strip().lower()
    elif CLICK_VERB.search(instruction):
        named = labels[0].strip().lower()
    else:
        return
    signup = {scanned_name(c).strip().lower() for c in observed.controls if isinstance(c, dict) and c.get("newsletter")}
    page = {scanned_name(c).strip().lower() for c in observed.controls
            if isinstance(c, dict) and not c.get("newsletter")}  # fmt: skip
    if named in signup and named not in page:
        raise SelfExplainedRefusal(NEWSLETTER_REFUSAL)


NEWSLETTER_REFUSAL = (
    "that is a newsletter / rewards sign-up, not the checkout: leave it empty and use the page's own Checkout / "
    "Continue button"
)


CALLED_CLOSE = re.compile(r"['’\"]\s+(?:close|dismiss)\s+(?:button|icon|link|control|x)\b", re.IGNORECASE)


def refuse_account_creation(instruction: str, target: Any) -> None:
    """A click that would create an account, sign up or register is refused: checkout goes on as a guest, and a page
    that only lets a shopper on by signing in is a block to report."""
    target_text = str(getattr(target, "description", "") or "") if target is not None else ""
    if own := OWN_NAME.match(target_text):
        target_text = own.group("name")
    # What is clicked, not why: the quoted labels when the instruction names any (Best & Less: "Click size '13-3',
    # since '5-8' did not register as selected" was refused for 'register'). Of an element list entry, only its first
    # label: "Click the 'Checkout' button for 'sign up $18.99'" names the cart's sign-up offer beside 'Checkout', and
    # was refused five times until the run ended BLOCKED.
    labels = clicked_labels(instruction)
    named = " | ".join(labels) if labels else instruction
    # Closing a sign-up popup is not signing up: "Click the 'Close' button in the 'Sign up to get first dibs' popup"
    # was refused four times. The first quoted label, or the target's own name, is what is clicked.
    if DECLINE_WORDS.match(labels[0] if labels else "") or DECLINE_WORDS.match(target_text):
        return
    if CALLED_CLOSE.search(instruction):  # "the 'Sign up Now' close button": the popup's title, then what is clicked
        return
    if CLICK_VERB.search(instruction) and (CREATE_ACCOUNT.search(named) or CREATE_ACCOUNT.search(target_text)):
        raise SelfExplainedRefusal(
            "never create an account or sign up: continue as a guest; if the only way on is signing in or creating an "
            "account, report it as blocked (blocked_reason)"
        )


# An express-checkout wallet or pay-later redirect: it leaves the shop for a third party's sign-in. The run clicked
# 'Amazon Pay' beside a half-filled billing form, typed the test email into Amazon's sign-in and was sent a one-time code.
EXPRESS_WALLET = re.compile(
    r"amazon\s*pay|google\s*pay|\bg\s*pay\b|apple\s*pay|pay\s*pal|shop\s*pay|buy\s+with\s+shop\b"
    r"|express\s+check\s*-?\s*out|\bklarna\b|\bafterpay\b|\bzip\s*pay\b",
    re.IGNORECASE,
)
EXPRESS_WALLET_REFUSAL = (
    "that is an express-checkout wallet or pay-later button, which leaves the shop for a third party's sign-in: fill "
    "in the shop's own form and use its Continue / Checkout button"
)


SHOP_CHECKOUT = re.compile(
    r"^\W*(?:secure\s+)?(?:proceed\s+to\s+)?(?:check\s*-?\s*out|continue)(?:\s+securely)?\W*$", re.IGNORECASE
)


def refuse_express_wallet(instruction: str, target: Any) -> None:
    """A click on an express-checkout wallet ('Amazon Pay', 'G Pay', 'PayPal Checkout', 'Buy with Shop Pay') is
    refused: what is clicked (the first quoted label, or observe()'s target), not why. Only the control's own name
    counts, never the `for '...'` context naming the block it sits in (Phase 6: a shop's 'CHECKOUT SECURELY' button
    for 'Express Checkout $19.99' was refused), and a button named only Checkout / Continue is never a wallet."""
    if not CLICK_VERB.search(instruction):
        return
    labels = QUOTED_LABEL.findall(instruction)
    named = labels[0] if labels else instruction
    target_text = str(getattr(target, "description", "") or "") if target is not None else ""
    target_text = target_text.split(" for '", 1)[0]
    if EXPRESS_WALLET.search(target_text):
        raise SelfExplainedRefusal(EXPRESS_WALLET_REFUSAL)  # what observe() matched is a wallet, whatever it was called
    own = [name for name in (labels[0] if labels else "", target_text.strip(" '")) if name]
    if any(SHOP_CHECKOUT.match(name.split("'")[0]) for name in own):
        return
    if EXPRESS_WALLET.search(named):
        raise SelfExplainedRefusal(EXPRESS_WALLET_REFUSAL)


ACCOUNT_PATH = re.compile(
    r"^\W*(?:(?:sign|log)\s*-?\s*in|continue\s+with\s+(?:(?:your\s+)?e-?mail|google|facebook|apple|phone|mobile)"
    r"|continue\s+to\s+(?:sign|log)\s*-?\s*in)\b",
    re.IGNORECASE,
)


def refuse_account_path(instruction: str, target: Any, observed: Observation | None) -> None:
    """While the page lists a guest checkout control, a click on the account path ('Continue with Email', 'Sign in',
    'Continue with Google') is refused, naming the guest one: the model took 'Continue with Email' beside 'Checkout As
    Guest', landed on a sign-up form and reported that only registered shoppers could go on. Typing the email is
    never refused (many guest flows take it first), and with no guest control the account path is the only way on."""
    if observed is None or not CLICK_VERB.search(instruction):
        return
    labels = QUOTED_LABEL.findall(instruction)
    named = labels[0] if labels else ""
    if not named and target is not None:
        named = str(getattr(target, "description", "") or "")
        if own := OWN_NAME.match(named):
            named = own.group("name")
    if not ACCOUNT_PATH.match(named):
        return
    guest = [
        name
        for c in observed.dom.get("controls") or []
        if isinstance(c, dict) and not c.get("disabled") and c.get("unavailable") != "disabled"
        for name in [" ".join(str(c.get("text") or c.get("label") or "").split())]
        if GUEST_CHECKOUT.match(name)
    ]
    if guest:
        raise SelfExplainedRefusal(f"this page offers '{guest[0]}': click that to check out as a guest, not '{named}'")

def popup_target(instruction: str, observed: Observation | None) -> Action | None:
    """For a click that names one of the open popup's buttons ('Click the 'Review cart' button') and has no observed
    target: that button, by the xpath the DOM scan read, so cdp_act clicks it without a resolving observe() (which
    could land on a same-named button under the panel). None when nothing in the popup matches."""
    if observed is None or not CLICK_VERB.search(instruction) or not QUOTED_LABEL.search(instruction):
        return None
    controls = [c for c in observed.dom.get("popup_controls") or [] if isinstance(c, dict) and c.get("xpath")]
    quoted = {" ".join(label.split()).lower() for label in QUOTED_LABEL.findall(instruction)}

    def names(control: dict[str, Any]) -> list[str]:
        return [n for key in ("text", "label") if (n := " ".join(str(control.get(key) or "").split()))]

    # A button whose text or label is the quoted label wins over one that only shares words with it ('Review cart'
    # is not the 'Close cart drawer' x).
    exact = [c for c in controls if any(n.lower() in quoted for n in names(c))]
    loose = [c for c in controls if any(target_matches_instruction(instruction, n) for n in names(c)[:1])]
    if not (chosen := exact or loose):
        return None
    name = names(chosen[0])[0]
    return Action(selector=f"xpath={chosen[0]['xpath']}", description=f"'{name}' button in the open panel",
                  method="click", arguments=[])  # fmt: skip


def _flagged(action: Any, observed: Observation | None) -> bool:
    """The observed action is flagged NOT CLICKABLE (covered, off-screen or hidden) in `observed`."""
    if observed is None or not observed.blocked:
        return False
    index = next((i for i, a in enumerate(observed.actions) if a is action), None)
    return index is not None and index in observed.blocked


def on_visible_twin(action: Any, observed: Observation | None) -> Any:
    """The observed action, moved to its visible twin when it points at a hidden copy of a button (a cart's mobile-only
    'Checkout' with display: none beside the one on screen). Description and method are kept; cdp_act still runs the
    payment brake on the redirected action."""
    if action is None or observed is None or not observed.twins or not hasattr(action, "model_copy"):
        return action
    index = next((i for i, a in enumerate(observed.actions) if a is action), None)
    if index is None or index not in observed.twins:
        return action
    log.info("  %r is a hidden copy; acting on its visible twin", str(getattr(action, "description", ""))[:60])
    return action.model_copy(update={"selector": f"xpath={observed.twins[index]}"})


PRODUCT_OPTION_FIELD = re.compile(r"\bsize\b|\bcolou?r\b|\bquantity\b|\bqty\b|\bvariant\b|\bstyle\b", re.IGNORECASE)


def refuse_bad_typing(instruction: str, target: Any, observed: Observation | None, manual: bool = False) -> None:
    """A typing step must say what it types: without a placeholder or quoted text, cdp_act's observe() would make
    the text up (it typed a field's own label, 'Suburb', into it). And on a page with an address lookup, the
    suburb, state and postcode are never typed by hand (the lookup's suggestion fills them), unless the run chose
    the page's 'Enter address manually' (`manual`)."""
    if not (verb := TYPE_VERB.search(instruction)):
        return
    if (typed := typed_text(instruction)) is None:
        raise SelfExplainedRefusal(NO_TYPED_TEXT)
    field_words = typed_field(instruction, target) or instruction[verb.end() :]
    if PLACEHOLDER.search(typed) and PRODUCT_OPTION_FIELD.search(field_words):
        raise SelfExplainedRefusal(
            f"{typed} is a shopper detail, never a product option: choose the size, colour or quantity from its own "
            "options instead"
        )
    if observed is None or manual:
        return  # after 'Enter address manually' the suburb, state and postcode are typed by hand
    if (message := address_part_refusal(instruction, target, observed.dom)) is not None:
        raise SelfExplainedRefusal(message)


EXAMPLE_TEXT = re.compile(r"^\s*(?:e\.?\s?g\b\.?|for\s+example\b|example:)", re.IGNORECASE)


def refuse_placeholder_value(instruction: str, target: Any, observed: Observation | None) -> None:
    """Typing a field's own example text ('E.g. Flyer for summer sale') as its value is refused: it is a hint, not an
    answer (it was typed into a design brief, and a placeholder business description was copied as one)."""
    if not TYPE_VERB.search(instruction) or (typed := typed_text(instruction)) is None or PLACEHOLDER.search(typed):
        return
    said = " ".join(typed.lower().split())
    target_text = str(getattr(target, "description", "") or "") if target is not None else ""
    own = OWN_NAME.match(target_text)
    hints = {" ".join(part.lower().split()) for c in (observed.controls if observed is not None else [])
             if isinstance(c, dict) and c.get("tag") in ("input", "textarea")
             for part in str(c.get("label") or "").split(" | ") if part.strip()}  # fmt: skip
    if own:
        hints.add(" ".join(own.group("name").lower().split()))
    if EXAMPLE_TEXT.search(typed) or said in hints:
        raise SelfExplainedRefusal(
            f"'{typed[:60]}' is the field's own example text, not a value: type a short real answer in quotes, or "
            "leave an optional field empty"
        )


# An optional field that only holds a second line of something already given: an alternative phone, an address's
# second line or unit, a company. A checkout's 'Alternative phone' and 'Address line 2' (given %street_address% a
# second time) cost two steps each in a run that ended on the step limit.
SECONDARY_FIELD = re.compile(
    r"\b(?:alternat(?:iv)?e|secondary|other|additional|second)\s+(?:phone|mobile|contact|number|tel)"
    r"|\baddress\s*(?:line\s*)?2\b|\bline\s*2\b|\bapartment\b|\bapt\b|\bsuite\b|\bunit\b|\bcompany\b",
    re.IGNORECASE,
)
STREET_PART = re.compile(r"\bstreet\b|\bhouse\b|\bbuilding\b", re.IGNORECASE)  # 'Unit / street number' is not secondary
OPTIONAL_REFUSAL = (
    "'{name}' is an optional field for a second line of the shopper's details, which has none: leave it empty and go "
    "on with the next required field or the form's Continue button"
)


def _field_controls(name: str, observed: Observation | None) -> list[dict[str, Any]]:
    """The scanned fields whose name is `name` (case and spacing ignored)."""
    wanted = " ".join(name.lower().split())
    return [c for c in (observed.controls if observed is not None else [])
            if isinstance(c, dict) and c.get("tag") in ("input", "textarea", "select")
            and " ".join(scanned_name(c).lower().split()) == wanted]  # fmt: skip


def refuse_optional_field(instruction: str, target: Any, observed: Observation | None, archetype: Any) -> None:
    """On a retail order, typing into an optional field that only holds a second line of a detail (`SECONDARY_FIELD`)
    is refused. Never a required one: by the target's own 'required' note, or by a scanned field of that name."""
    if archetype not in RETAIL_ARCHETYPES or not TYPE_VERB.search(instruction):
        return
    field_words = typed_field(instruction, target)
    own = OWN_NAME.match(field_words)
    name = own.group("name") if own else field_words
    if not SECONDARY_FIELD.search(name) or (STREET_PART.search(name) and not re.search(r"\b2\b", name)):
        return
    notes = field_words[len(own.group(0)):] if own else ""
    if "required" in notes or any(c.get("required") for c in _field_controls(name, observed)):
        return
    raise SelfExplainedRefusal(OPTIONAL_REFUSAL.format(name=name[:40]))


# A click meant to clear a choice, and the controls a step names: by the target's xpath, else by its quoted label.
DESELECT = re.compile(r"\b(?:de-?select|un-?check|un-?tick|turn\s+off|switch\s+off)\b", re.IGNORECASE)
NOT_SELECTED_REFUSAL = "'{name}' is not selected; leave it and go on with the next step"


def target_controls(instruction: str, target: Any, observed: Observation | None) -> list[dict[str, Any]]:
    """The scanned controls a step acts on: the one at the target's xpath, else those named by its first quoted
    label (case and spacing ignored)."""
    controls = [c for c in (observed.controls if observed is not None else []) if isinstance(c, dict)]
    xpath = str(getattr(target, "selector", "") or "").removeprefix("xpath=") if target is not None else ""
    if xpath and (at := [c for c in controls if c.get("xpath") == xpath]):
        return at
    labels = QUOTED_LABEL.findall(instruction or "")
    wanted = " ".join(labels[0].lower().split()) if labels else ""
    return [c for c in controls if wanted and wanted in _control_names(c)]


def _control_names(control: dict[str, Any]) -> set[str]:
    return {" ".join(str(n or "").lower().split()) for n in (scanned_name(control), control.get("option"),
                                                              control.get("text"))}  # fmt: skip


def refuse_needless_deselect(instruction: str, target: Any, observed: Observation | None, archetype: Any) -> None:
    """On a retail order, a 'deselect / uncheck / untick / turn off' click on a choice the scan shows is not selected
    is refused: the click would select it."""
    if archetype not in RETAIL_ARCHETYPES or not CLICK_VERB.search(instruction) or not DESELECT.search(instruction):
        return
    choices = [c for c in target_controls(instruction, target, observed)
               if "checked" in c and (c.get("choice") or str(c.get("type") or "") in ("checkbox", "radio"))]  # fmt: skip
    if choices and not any(c.get("checked") for c in choices):
        raise SelfExplainedRefusal(NOT_SELECTED_REFUSAL.format(name=scanned_name(choices[0])[:60]))


# A marketing opt-in: a tick box whose label offers news, offers, marketing, promotions, a subscription, or SMS / text
# updates ('Text me with news and offers', 'Email me with news and offers', 'Keep me up to date on promotions').
MARKETING_OPT_IN = re.compile(
    r"\bnews\b|\bnewsletters?\b|\boffers?\b|\bmarketing\b|\bpromotion(?:s|al)?\b|\bpromos?\b|\bsubscri(?:be|ption)\b"
    r"|\bsms\b|\btext\s+(?:me|message|updates?)|\b(?:sms|text)\s+(?:me\s+)?(?:updates?|alerts?)\b|\bspecials?\s+and\b",
    re.IGNORECASE,
)
# A tick box the order needs: agreeing to terms, privacy or conditions is never an opt-in to leave alone.
ORDER_CONSENT = re.compile(r"\bterms\b|\bconditions\b|\bprivacy\b|\bagree\b|\bage\b|\b18\b", re.IGNORECASE)
TICK_VERB = re.compile(
    r"^\W*(?:click|press|tap|check|tick|uncheck|untick|select|deselect|toggle|enable|disable|turn\s+(?:on|off))\b",
    re.IGNORECASE,
)
OPT_IN_REFUSAL = (
    "'{name}' is a marketing opt-in: leave marketing opt-ins as they are (ticked or not) and go on with the checkout"
)


def _opt_in(control: dict[str, Any]) -> bool:
    if not (str(control.get("type") or "") == "checkbox" or control.get("role") == "checkbox"):
        return False
    words = f"{scanned_name(control)} {control.get('label') or ''} {control.get('text') or ''}"
    return bool(MARKETING_OPT_IN.search(words)) and not ORDER_CONSENT.search(words) and not control.get("required")


def refuse_marketing_opt_in(instruction: str, target: Any, observed: Observation | None, archetype: Any) -> None:
    """On a retail order, a click, tick or untick on a marketing opt-in tick box is refused."""
    if archetype not in RETAIL_ARCHETYPES or not TICK_VERB.search(instruction):
        return
    boxes = [c for c in target_controls(instruction, target, observed) if _opt_in(c)]
    if boxes:
        raise SelfExplainedRefusal(OPT_IN_REFUSAL.format(name=" ".join(scanned_name(boxes[0]).split())[:60]))
    description = str(getattr(target, "description", "") or "") if target is not None else ""
    if " checkbox" in description and MARKETING_OPT_IN.search(description) and not ORDER_CONSENT.search(description):
        own = OWN_NAME.match(description)
        raise SelfExplainedRefusal(OPT_IN_REFUSAL.format(name=(own.group("name") if own else description)[:60]))


# A field for business details: the test data has none, so a literal typed there is made up.
BUSINESS_FIELD = re.compile(
    r"\bA[BC]N\b|\bbusiness\b|\bcompany\s+name\b|\bentity\s+name\b|\blicen[cs]e\b|\btax\b|\bTFN\b|\bGST\b",
    re.IGNORECASE,
)
BUSINESS_REFUSAL = (
    "the test data has no business details; choose the personal / not-a-business option (or leave an optional field "
    "empty), never an ABN, company or licence of your own"
)


def refuse_business_detail(instruction: str, target: Any, archetype: Any) -> None:
    """On a retail order, a quoted literal typed into an ABN / ACN / business, company or entity name / licence /
    tax / TFN field is refused."""
    if archetype not in RETAIL_ARCHETYPES or not TYPE_VERB.search(instruction):
        return
    if (text := typed_text(instruction)) is None or PLACEHOLDER.fullmatch(text):
        return
    if BUSINESS_FIELD.search(typed_field(instruction, target)):
        raise SelfExplainedRefusal(BUSINESS_REFUSAL)


# A link from a checkout's order summary or item list back to a product: its address reads as a product page, or
# its words count items or show a price ('HOME DELIVERY Standard Delivery 1 item').
ITEM_WORDS = re.compile(r"\b\d+\s+items?\b|\$\s?\d", re.IGNORECASE)
# A link on to the checkout's next step, which may carry the total ('Continue to payment - $59.95').
FORWARD_LINK = re.compile(r"^\W*(?:continue|proceed|next)\b|\b(?:to|go\s+to)\s+(?:payment|pay|review|shipping|delivery)\b",
                          re.IGNORECASE)  # fmt: skip
LEAVING_CHECKOUT = (
    "that link leaves the checkout for the product page; the item is already in the bag. Stay on this page: finish "
    "this step's fields and choices, then its Continue button"
)
# A field whose only name is a numbered section heading ('2. DELIVERY & COLLECTION'): the section, not a field.
NUMBERED_HEADING = re.compile(r"^\s*\d+\.\s+\S")
HEADING_REFUSAL = (
    "'{name}' is a section heading, not a field: click that section to open it, then type into the fields it shows"
)


def bag_has_item(context: dict[str, Any], dom: dict[str, Any]) -> bool:
    """Evidence that something is in the bag: an add that took in this run, a header cart count above 0, or a cart or
    checkout page already reached."""
    adds = context.get("cart_adds")
    if isinstance(adds, CartAdds) and (adds.url or adds.at_checkout):
        return True
    if (badge := cart_badge(dom)) is not None and badge[0] > 0:
        return True
    tracker = context.get("stages")
    return isinstance(tracker, StageTracker) and stage_index(tracker.furthest) >= stage_index("cart")


def refuse_leaving_checkout(
    instruction: str, target: Any, observed: Observation | None, archetype: Any, in_bag: bool = True
) -> None:
    """On a retail checkout or cart page, a click on an order-summary or item-list link that leads to a product page
    is refused, once something is in the bag (`in_bag`). A product listing is never a checkout page."""
    if archetype not in RETAIL_ARCHETYPES or observed is None or not CLICK_VERB.search(instruction) or not in_bag:
        return
    on_cart = bool(CART_PATH.search(urlparse(observed.url).path))
    if not (on_checkout_page(observed.dom, observed.url) or on_cart) or is_listing(observed.dom):
        return
    for control in target_controls(instruction, target, observed):
        href = str(control.get("href") or "")
        if control.get("tag") != "a" or not href or href.startswith(("#", "javascript:")):
            continue
        path = urlparse(urljoin(observed.url, href)).path
        if CHECKOUT_URL.search(path) or CART_PATH.search(path):
            continue
        name = scanned_name(control)
        if PRODUCT_HREF.search(path) or (ITEM_WORDS.search(name) and not FORWARD_LINK.search(name)):
            raise SelfExplainedRefusal(LEAVING_CHECKOUT)


LEGAL_LINK = re.compile(
    r"\bprivacy\b|\bterms(?:\s+of\s+(?:use|sale|service)|\s*(?:&|and)\s*conditions)?\b|\bpci\b|whistleblower"
    r"|\bcookie|\baccessibility\b",
    re.IGNORECASE,
)
TICK_WORDS = re.compile(r"\b(?:tick|check|uncheck|agree|accept)\b|check\s*box|checkbox", re.IGNORECASE)
LEGAL_REFUSAL = "that link leaves the checkout; wait or choose a checkout control"


def refuse_legal_link(instruction: str, target: Any, observed: Observation | None, context: dict[str, Any]) -> None:
    """On a checkout step (form, address or cart stage, or a checkout page), a click on a footer link or a legal
    link (privacy, terms, PCI, cookies, accessibility) is refused, unless the step is about a terms tick box."""
    if observed is None or not CLICK_VERB.search(instruction) or TICK_WORDS.search(instruction):
        return
    tracker = context.get("stages")
    stage = str(getattr(tracker, "current", "") or "")
    if stage not in ("form", "address", "cart") and not on_checkout_page(observed.dom, observed.url):
        return
    described = str(getattr(target, "description", "") or "") if target is not None else ""
    head = described.split("(", 1)[0]
    if " checkbox" in head or " option " in head:
        return
    controls = target_controls(instruction, target, observed)
    if controls:
        leaves = any(c.get("tag") == "a" and (c.get("region") == "footer" or LEGAL_LINK.search(scanned_name(c)))
                     for c in controls)  # fmt: skip
    else:
        named = " ".join(QUOTED_LABEL.findall(instruction)) or head
        link = " link" in head or re.search(r"\blink\b", instruction, re.IGNORECASE) is not None
        leaves = link and ("(in the footer)" in described or bool(LEGAL_LINK.search(named)))
    if leaves:
        raise SelfExplainedRefusal(LEGAL_REFUSAL)


# A click that switches an address form between its search and its manual entry: 'enter your Australian address
# manually.', 'Back to address lookup', 'Search for an address instead'.
ADDRESS_MODE = re.compile(
    r"\bmanual(?:ly)?\b|back\s+to\s+(?:the\s+)?(?:address\s+)?(?:lookup|search|finder)"
    r"|search\s+(?:for\s+)?(?:an?|your)\s+address|address\s+(?:lookup|search|finder)\s+instead",
    re.IGNORECASE,
)
MODE_SWITCHES = 4  # two rounds of search -> manual -> search on one page
ADDRESS_CYCLE = (
    "the address form has gone between its search and its manual entry {count} times on this page and the page "
    "kept rejecting the address. Don't switch again: {fix}"
)


def refuse_address_cycle(instruction: str, target: Any, observed: Observation | None, context: dict[str, Any]) -> None:
    """On a retail order, the fifth switch between an address form's search and its manual entry on one page is
    refused, with the field to fix: a run went lookup -> manual -> type -> Fetch -> 'Invalid shipping address' three
    times, never touching the State box the page had set to another state."""
    if observed is None or context.get("archetype") not in RETAIL_ARCHETYPES or not CLICK_VERB.search(instruction):
        return
    named = " ".join(QUOTED_LABEL.findall(instruction)) or str(getattr(target, "description", "") or "")
    if not ADDRESS_MODE.search(named):
        return
    counts: dict[str, int] = context.setdefault("address_mode_switches", {})
    key = stable_url(observed.url)
    if counts.get(key, 0) >= MODE_SWITCHES:
        conflicts = address_conflicts(observed.dom.get("controls") or [], context.get("persona") or {})
        fix = "; ".join(f"set '{address_label(c)}' to {wanted} (it is '{value}')" for c, value, wanted in conflicts)
        raise SelfExplainedRefusal(ADDRESS_CYCLE.format(
            count=counts[key], fix=f"{fix}, then submit." if fix else
            "fix the field the page marks (State, Postcode or Suburb) in the form as it is, then submit."))  # fmt: skip
    counts[key] = counts.get(key, 0) + 1


def refuse_typing_into_heading(instruction: str, target: Any, archetype: Any) -> None:
    """On a retail order, typing into a 'field' whose only name is a numbered section heading is refused: the section
    is clicked open."""
    if archetype not in RETAIL_ARCHETYPES or not TYPE_VERB.search(instruction):
        return
    field_words = typed_field(instruction, target)
    own = OWN_NAME.match(field_words)
    name = (own.group("name") if own else field_words).strip()
    if NUMBERED_HEADING.match(name):
        raise SelfExplainedRefusal(HEADING_REFUSAL.format(name=name[:50]))


# A field for a shopper detail the persona holds, and a literal that reads as one: the model typed '0491570101' (made
# up) into Bunnings' 'Mobile number' after the placeholder was cut off.
DETAIL_FIELDS = (
    ("phone", re.compile(r"phone|mobile|\btel\b|telephone|contact\s*number", re.IGNORECASE)),
    ("email", re.compile(r"e-?mail", re.IGNORECASE)),
)
LITERAL_DETAIL = {
    "phone": re.compile(r"^\+?[\d\s\-.()]{8,}$"),
    "email": re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
}


# Address parts typed or chosen by hand: a postcode, suburb or state that is not the shopper's.
ADDRESS_PART_FIELDS = (
    ("postcode", re.compile(r"post\s*code|postal|\bzip\b", re.IGNORECASE)),
    ("suburb", re.compile(r"suburb|\bcity\b|\btown\b|locality", re.IGNORECASE)),
    ("state", re.compile(r"\bstate\b|territory|province", re.IGNORECASE)),
)
STATE_CHOICE = (
    "that is not the delivery address's state ({state}). If the page says the state does not match the postcode, the "
    "postcode is wrong: type %postcode% into the postcode field, and keep the state {state}"
)


def _address_part_refusal(instruction: str, target: Any, persona: dict[str, str]) -> str | None:
    """A postcode, suburb or state typed as literal text that is not the shopper's (the site's default postcode read
    from the screenshot), or a state chosen that is not the address's: the message, else None."""
    typing = bool(TYPE_VERB.search(instruction))
    if not typing and not SELECT_VERB.search(instruction):
        return None
    text = typed_text(instruction) if typing else (QUOTED_LABEL.findall(instruction) or [""])[0]
    if not text or PLACEHOLDER.fullmatch(text):
        return None
    field_name = typed_field(instruction, target) if typing else " ".join(QUOTED_LABEL.findall(instruction)[1:])
    for key, pattern in ADDRESS_PART_FIELDS:
        if not (wanted := persona.get(key)) or not pattern.search(field_name):
            continue
        same = _same_place(text, wanted, key)
        if same:
            return None
        if key == "state" and not typing:
            return STATE_CHOICE.format(state=wanted)
        return f"'{text[:30]}' is not the shopper's {key}: type %{key}% into that field"
    return None


def _same_place(text: str, wanted: str, key: str) -> bool:
    plain = " ".join(text.lower().split())
    if key == "state":
        return plain in (wanted.lower(), STATE_NAMES.get(wanted.upper(), wanted).lower())
    return plain == " ".join(wanted.lower().split())


PERSONALISATION_FIELD = re.compile(r"personali[sz]|engrav|monogram|enter\s+up\s+to\s+\d+\s+characters", re.IGNORECASE)
PERSONALISED = "this product is personalised (it asks for text to print or engrave): choose another product"


def refuse_personalisation(instruction: str, target: Any, observed: Observation | None, archetype: Any) -> None:
    """On a retail order, typing into a product's personalisation field ('Enter up to 11 characters', an engraving)
    is refused: such an item was the one the site could not deliver, and it was chosen again in the next run."""
    if archetype not in RETAIL_ARCHETYPES or not TYPE_VERB.search(instruction):
        return
    names = [typed_field(instruction, target)]
    names += [scanned_name(c) for c in target_controls(instruction, target, observed)] if observed is not None else []
    if any(PERSONALISATION_FIELD.search(name) for name in names):
        raise SelfExplainedRefusal(PERSONALISED)


def refuse_made_up_detail(instruction: str, target: Any, persona: dict[str, str]) -> None:
    """A phone number or email typed as literal text into its field, when the persona has a placeholder for it, is a
    detail the model made up: refused, with the placeholder to type instead. So is a postcode, suburb or state that
    is not the shopper's (Phase 6 #9)."""
    if (message := _address_part_refusal(instruction, target, persona)) is not None:
        raise SelfExplainedRefusal(message)
    if not TYPE_VERB.search(instruction) or (text := typed_text(instruction)) is None or PLACEHOLDER.fullmatch(text):
        return
    field_name = typed_field(instruction, target)
    for key, field_pattern in DETAIL_FIELDS:
        if key in persona and field_pattern.search(field_name) and LITERAL_DETAIL[key].match(text.strip()):
            raise SelfExplainedRefusal(
                f"never type a {key} of your own: type %{key}% into that field. If the page rejects it, say in your "
                "reason what the page says and go on with the next field or button"
            )


# Whether a typed field kept what was typed: its value, its type, its maxlength, and a way to retype it key by key.
JS_FIELD_VALUE = r"""(xpath => {
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return null; }
    if (!el || el.nodeType !== 1) return null;
    const field = el.matches('input, textarea') ? el : el.querySelector('input, textarea');
    if (!field) return null;
    // Invalid by the page's own form code: aria-invalid, or a framework's invalid class (ng-invalid, is-invalid).
    const invalid = field.getAttribute('aria-invalid') === 'true'
        || /(^|\s)(ng-invalid|is-invalid|invalid)(\s|$)/.test(field.className || '');
    // A country code drawn beside the field ('+61' in a box before a mobile input), not in its value.
    // Found as a container a few levels up whose only text is the code (the field's own value is not in innerText),
    // wherever the box sits in it, before or after the input, and that holds no other field. Or the field's own hint
    // gives its example in that form (Anaconda: no box, and 'e.g. +61 412XXXXXX' under it refused '0491570156').
    let prefix = '';
    for (let n = field.parentElement, i = 0; n && i < 4 && !prefix; n = n.parentElement, i++) {
        const t = (n.innerText || '').trim();
        if (Array.from(n.querySelectorAll('input, select, textarea')).some(f => f !== field && f.type !== 'hidden')) break;
        const example = t.match(/^(?:e\.?\s?g\.?|example|format)[:\s]*(\+\d{1,3})[\s-]?\d/i);
        if (/^\+\d{1,3}$/.test(t)) prefix = t;
        else if (example) prefix = example[1];  // a hint under the field: 'e.g. +61 412XXXXXX'
        else if (t) break;
    }
    return { value: String(field.value || ''), type: (field.getAttribute('type') || 'text').toLowerCase(),
             maxlength: field.maxLength > 0 ? field.maxLength : null, invalid, prefix };
})"""
# Take the focus off a field the way a person moving on does, so a form that checks fields on blur checks it.
JS_BLUR = r"""(xpath => {
    const el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
    if (!el || document.activeElement !== el) return false;
    el.blur();
    return true;
})"""
BLUR_SETTLE_S = 0.3
# Focus a field and leave it again, with the change event a typed value sends: a form that checks fields on blur or
# change checks it once more (an 'invalid' mark left from an earlier attempt on a value that is now right).
JS_REVALIDATE = r"""(xpath => {
    const el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
    if (!el || typeof el.focus !== 'function') return false;
    el.focus();
    el.dispatchEvent(new Event('change', { bubbles: true }));
    el.blur();
    return true;
})"""
JS_FOCUS_AND_SELECT = r"""(xpath => {
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return false; }
    const field = el && el.nodeType === 1 ? (el.matches('input, textarea') ? el : el.querySelector('input, textarea')) : null;
    if (!field) return false;
    field.focus();
    try { field.select(); } catch (e) {}
    return document.activeElement === field;
})"""
UNCHECKED_TYPES = frozenset({"date", "datetime-local", "month", "week", "time", "number", "range", "color", "file"})
RETYPE_DELAY_MS = 40.0


def _letters(text: str) -> str:
    return re.sub(r"[^0-9a-z]", "", text.lower())


def compact_text(typed: str) -> str:
    """The typed text without spaces, dashes, dots and brackets ('0491 570 156' -> '0491570156')."""
    return SEPARATORS.sub("", typed)


def retype_texts(typed: str, maxlength: int | None) -> list[str]:
    """What to type again, in order, into a field that kept only part of `typed`: the text itself, then (when it
    has separators) its compact form. With a `maxlength` that the compact form fits and the text does not, the
    compact form alone: typing the spaced one again would be cut off the same way (Bunnings' 'Mobile number' held
    10 characters, '0491 570 1' of '0491 570 156')."""
    compact = compact_text(typed)
    if compact == typed or not compact:
        return [typed]
    if maxlength and len(compact) <= maxlength < len(typed):
        return [compact]
    return [typed, compact]


def lost_typed_text(value: str, typed: str) -> bool:
    """True when the field holds only part of what was typed (nothing, or a prefix such as '1' of '1 Jeffcott
    Place...'): a controlled input or an autocomplete reset it. A reformatted value ('0491 570 156' typed as
    '0491570156', an upper-cased suburb) counts as kept."""
    held, wanted = _letters(value), _letters(typed)
    return bool(wanted) and len(held) < len(wanted) and wanted.startswith(held)


def typed_value(instruction: str, persona: dict[str, str]) -> str:
    """The text a typing instruction puts in the field: its placeholder's value, or the quoted literal."""
    text = typed_text(instruction) or ""
    if (match := PLACEHOLDER.fullmatch(text)) is not None:
        return str(persona.get(match.group(1)) or "")
    return text


COUNTRY_PREFIX = re.compile(r"^\s*\+\d{1,3}\s*$")


def phone_for_field(phone: str, current: str) -> str:
    """The phone number to type into a field that already holds `current`, without spaces: a field that checks
    '10 numbers only' rejects '0491 570 156', and none rejects '0491570156'. A field that shows only a country code
    ('+61'), in its value or in a box beside it, keeps it and takes the national number without its trunk 0 ('+61
    0491...' was rejected as not a mobile; a field after a '+61' box failed its pattern on '0491570156')."""
    digits = re.sub(r"\s+", "", phone)
    if COUNTRY_PREFIX.match(current) and digits.startswith("0"):
        return digits[1:]
    return digits


async def _fit_phone(page: Any, action: Any, variables: dict[str, str]) -> None:
    """%phone% as `phone_for_field` gives it: without spaces always (a step with no observed target typed the spaced
    persona number, which a '10 numbers only' field rejected), and after a country code the field already shows
    as the national number."""
    if "phone" not in variables:
        return
    current = None
    if page is not None and action is not None:
        current = await field_value(page, str(getattr(action, "selector", "") or ""))
    variables["phone"] = phone_for_field(variables["phone"], phone_context(current or {}))


def phone_context(found: dict[str, Any]) -> str:
    """What the phone field shows before the number: its value when that is a country code ('+61 '), else the code
    drawn beside it or given in its hint. A national number already typed there does not hide the code (Anaconda:
    retyping over '491570156' wrote '0491570156', which the '+61' field refused)."""
    value, prefix = str(found.get("value") or ""), str(found.get("prefix") or "")
    return value if COUNTRY_PREFIX.match(value) or not prefix else prefix

async def field_value(page: Any, selector: str) -> dict[str, Any] | None:
    xpath = selector.removeprefix("xpath=") if selector.startswith(("xpath=", "/")) else ""
    if not xpath:
        return None
    found = await safe_evaluate(page, f"{JS_FIELD_VALUE}({json.dumps(xpath)})", default=None)
    return found if isinstance(found, dict) else None


async def _retype(page: Any, selector: str, text: str) -> tuple[bool, dict[str, Any] | None]:
    """Select the field's text and type `text` key by key. Returns whether the field could be focused, and its value
    afterwards (None if it cannot be read)."""
    xpath = selector.removeprefix("xpath=")
    if not await safe_evaluate(page, f"{JS_FOCUS_AND_SELECT}({json.dumps(xpath)})", default=False):
        return False, None
    try:
        await page.type(text, delay=RETYPE_DELAY_MS)
    except BROWSER_ERRORS as error:
        log.debug("  Retyping failed: %s", error)
    return True, await field_value(page, selector)


async def _retype_if_invalid(page: Any, selector: str, typed: str, found: dict[str, Any]) -> str | None:
    """A field that shows the text but that the page's form code still marks invalid was filled without the key
    events its framework listens to (a checkout's First Name, Last Name and Mobile all held their values and stayed
    'invalid' through 30 steps). Typed once more key by key. A note for the history, None if it was valid."""
    if not found.get("invalid"):
        return None
    # A form that checks a field when it loses focus (Angular's updateOn 'blur') marks it invalid until then: the
    # scan read Anaconda's accepted '491570156' as invalid, and the model typed the number again.
    if await safe_evaluate(page, f"{JS_BLUR}({json.dumps(selector.removeprefix('xpath='))})", default=False):
        await asyncio.sleep(BLUR_SETTLE_S)
        again = await field_value(page, selector)
        if again is not None and not again.get("invalid"):
            return None
    log.info("  The field shows the text but the page marks it invalid; typing it again key by key")
    focused, again = await _retype(page, selector, typed)
    if focused and again is not None and not again.get("invalid"):
        return "the page did not take the pasted text, so it was typed again key by key"
    return None  # still invalid: the value itself is what the page rejects; its error message says why


async def keep_typed_text(page: Any, selector: str, typed: str, lookup: bool = False) -> str | None:
    """After a typing step: if the field kept only part of the text (Myer's Address Finder held '1'), select it and
    type the text again key by key, then check once more. A text with separators that is still cut off (a phone
    number in a field of 10 characters) is typed once more without them (`retype_texts`). Returns a note for the
    step's history, None when the field kept the text the first time (or cannot be read). The note never shows the
    typed value."""
    found = await field_value(page, selector)
    if found is None or found.get("type") in UNCHECKED_TYPES:
        return None
    if not lost_typed_text(str(found["value"]), typed):
        # An address lookup field is invalid until a suggestion is picked: retyping it only reopens the list.
        return None if lookup else await _retype_if_invalid(page, selector, typed, found)
    maxlength = found.get("maxlength") if isinstance(found.get("maxlength"), int) else None
    texts = retype_texts(typed, maxlength)
    log.info("  The field kept %d of %d characters; typing it again key by key%s",
             len(_letters(str(found["value"]))), len(_letters(typed)),
             "" if texts == [typed] else " (without spaces if need be)")  # fmt: skip
    again: dict[str, Any] | None = found
    for attempt, text in enumerate(texts):
        focused, again = await _retype(page, selector, text)
        if not focused:
            return "the field did not keep the typed text and could not be focused to type it again"
        if again is None or not lost_typed_text(str(again["value"]), typed):  # unreadable now: taken as kept
            if text == typed:
                return "the field dropped the pasted text, so it was typed again key by key"
            if attempt == 0:
                return f"the field holds at most {maxlength} characters, so it was typed without spaces"
            return "the field cut the text off, so it was typed again without spaces"
    held = len(_letters(str((again or {}).get("value") or "")))
    without = " or without spaces" if texts != [typed] else ""
    return (
        f"the field did not keep the typed text (it holds {held} of {len(_letters(typed))} characters, even typed key "
        f"by key{without})"
    )


TYPED_ADDRESS = "%address%"


def refuse_step(instruction: str, target: Any, observed: Observation | None, context: dict[str, Any]) -> None:
    """The safety and steering refusals for one step, before anything is done: each raises with the message the model
    reads next."""
    refuse_closing_cart_panel(instruction, target, observed)
    refuse_closing_step_dialog(instruction, target, observed)
    refuse_closing_location_panel(instruction, target, observed, context)
    refuse_closing_quick_view(instruction, target, observed, context.get("archetype"))
    refuse_newsletter(instruction, target, observed)
    refuse_account_creation(instruction, target)
    refuse_express_wallet(instruction, target)
    refuse_account_path(instruction, target, observed)
    dom = observed.dom if observed is not None else {}
    archetype = context.get("archetype")
    undeliverable: Undeliverable = context.get("undeliverable") or Undeliverable()
    persona: dict[str, str] = context.get("persona") or {}
    url = observed.url if observed is not None else ""
    minimum = bool(dom.get("delivery_minimum") or context.get("delivery_minimum"))
    adds: CartAdds = context.get("cart_adds") or CartAdds()
    store_ok = allowed_store_choice(instruction, target, observed, context)
    if refusal := (
        (None if store_ok else collection_refusal(instruction, target, dom, archetype))
        or undeliverable.refusal(instruction, target, dom, url, archetype)
        or (adds.refusal(instruction, target, dom, url, minimum) if archetype in RETAIL_ARCHETYPES else None)
        or removal_refusal(instruction, target, dom, archetype)
        or repeat_add_refusal(instruction, target, dom, archetype)
    ):
        raise SelfExplainedRefusal(refusal)
    if unknown := unknown_placeholders(instruction, persona):
        # Stagehand replaces only the variables it is given: any other %name% would reach the page as literal text.
        raise UnknownPlaceholder(unknown_placeholder_message(unknown, persona))
    context.setdefault("age_restricted", AgeRestricted()).refuse(instruction, target, observed, archetype)
    refuse_bad_typing(instruction, target, observed, bool(context.get("address_manual")))
    refuse_personalisation(instruction, target, observed, archetype)
    refuse_made_up_detail(instruction, target, persona)
    if street := street_part_refusal(instruction, target, persona):
        raise SelfExplainedRefusal(street)
    refuse_optional_field(instruction, target, observed, archetype)
    refuse_needless_deselect(instruction, target, observed, archetype)
    refuse_marketing_opt_in(instruction, target, observed, archetype)
    refuse_business_detail(instruction, target, archetype)
    refuse_leaving_checkout(instruction, target, observed, archetype, bag_has_item(context, dom))
    refuse_legal_link(instruction, target, observed, context)
    refuse_address_cycle(instruction, target, observed, context)
    refuse_typing_into_heading(instruction, target, archetype)
    refuse_placeholder_value(instruction, target, observed)


async def do_step(
    stagehand: Any, page: Any, decision: NextAction, context: dict[str, Any], observed: Observation | None = None
) -> bool:
    """Run the model's one safety-checked action. True if it did something. `observed` is the observation the
    decision was made from (its DOM scan and clickable checks feed the refusals below)."""
    instruction = decision.instruction or "Click the primary button that continues to the next step"
    refuse_step(instruction, decision.target, observed, context)
    persona: dict[str, str] = context.get("persona") or {}
    instruction = canonical_placeholders(instruction, persona)  # %EMAIL% -> %email%: Stagehand matches exact case
    variables = persona_variables(instruction, persona)
    action = decision.target
    await _fit_phone(page, action, variables)
    if TYPE_VERB.search(instruction):
        # An observed element's arguments are whatever the generic observe() guessed, not the text this instruction
        # types: set them from the instruction, or (when that cannot be done) let cdp_act resolve the element afresh.
        action = typing_action(instruction, decision.target)
    elif variables:
        action = None
    elif str(getattr(action, "method", "") or "") == "selectOptionFromDropdown":
        action = select_action(instruction, action, observed, context.get("archetype") in RETAIL_ARCHETYPES)
    elif action is None or _flagged(action, observed):
        # A panel button the observe() list did not include, or one it pointed at wrongly: on Myer 'Click the
        # 'Close' button' named a hidden 'Similar products' panel's x, off-screen, while the bag drawer's x was open.
        action = popup_target(instruction, observed) or action
    action = on_visible_twin(action, observed)
    typed = (typed_text(instruction) or "").lower() if TYPE_VERB.search(instruction) else ""
    typing_address = typed == TYPED_ADDRESS
    if (typing_address or typed in LOCALITY_PLACEHOLDERS) and page is not None:
        # A lookup's suggestions are what appears after this (Fantastic Furniture's suburb rows are plain divs that
        # only the 'appeared near the field' route finds).
        await mark_visible(page)
    try:
        outcome = await cdp_act(
            stagehand, page, instruction,
            action=action, variables=variables or None, hints=context.get("hints") or {},
            timeout_ms=int(context.get("llm_timeout_ms") or 90_000),
            labels=QUOTED_LABEL.findall(instruction) if CLICK_VERB.search(instruction) else (),
            retail=context.get("archetype") in RETAIL_ARCHETYPES,
        )  # fmt: skip
    except TargetDisabled as disabled:
        raise SelfExplainedRefusal(disabled_message(disabled.name, observed, context)) from disabled
    context["acted_selector"] = outcome.selector
    context["unchosen"] = outcome.unchosen
    if outcome.success and TYPE_VERB.search(instruction) and page is not None and outcome.selector:
        if typing_address:
            context["typed_field"] = outcome.selector
        typed = typed_value(instruction, persona)
        if note := await keep_typed_text(page, outcome.selector, typed, lookup=typing_address):
            context.setdefault("step_notes", []).append(note)
        if starts_fill(typed_text(instruction) or "") and (more := await fill_rest_of_form(page, outcome.selector, persona)):
            context.setdefault("step_notes", []).append(more)  # one decision fills the whole form (Phase 6 #6)
    return outcome.success


def disabled_message(name: str, observed: Observation | None, context: dict[str, Any]) -> str:
    """Why a disabled button cannot be pressed yet: what the form still needs, as far as the scan can tell."""
    blockers = form_blockers(observed.dom if observed else {}, bool(context.get("address_pending")), context.get("persona"))
    if blockers:
        return f"'{name}' is disabled until the form is finished: {'; '.join(blockers)}. Fix those first"
    return (
        f"'{name}' is disabled: a required field or choice is still unfinished. Scroll to find it, or check the "
        "fields already filled"
    )


# A click meant to open another page: a product card, tile or link. Clicks meant to stay on the page (option
# swatches, size, quantity, accordions, tabs, 'show more') are told apart by NOT_NAVIGATION.
PRODUCT_CARD = re.compile(r"\bproduct\s*(?:card|tile|link|image|title|name)\b", re.IGNORECASE)
OPENS_PAGE = re.compile(r"\blink\b", re.IGNORECASE)
NOT_NAVIGATION = re.compile(
    r"swatch|colou?r|\bsize\b|quantity|\bqty\b|accordion|\btab\b|expand|collapse|show\s*more|read\s*more|"
    r"\bview\s*more\b|toggle|dropdown|\bmenu\b|filter|sort|\bclose\b|dismiss|cookie",
    re.IGNORECASE,
)
LINK_XPATH = re.compile(r"/a(?:\[\d+\])?$", re.IGNORECASE)


DID_NOT_OPEN = "ok (same page: the link did not open)"
OPENED_DIRECTLY = "the click did not open the link, so its address was opened directly (new page)"
# The address of the link an element is or belongs to: the <a> it is in, else the one page the links of its card (up
# to 4 levels up) go to (a tile whose image, title and price are separate links to one page, query strings aside).
JS_LINK_HREF = r"""(xpath => {
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return ''; }
    if (!el || el.nodeType !== 1) return '';
    // A button is not a link: IKEA's postcode 'Save' sits beside the dialog's only link, its cookie policy, and the
    // run was sent there twice. Only a card's title or picture borrows the card's link. That holds for a button
    // inside the card's <a> too (an 'Add to Bag' <form><button> in it added in place, and the card was opened).
    const button = el.closest('button, [role="button"], input[type="submit"], input[type="button"]');
    const own = el.closest('a[href]');
    if (button && (!own || own.contains(button))) return '';
    if (own) return own.href;
    for (let box = el, i = 0; box && box !== document.body && i < 4; box = box.parentElement, i++) {
        const links = Array.from(box.querySelectorAll('a[href]')).filter(a => /^https?:/.test(a.href));
        const pages = new Set(links.map(a => a.origin + a.pathname));  // '?ref=price' is the same page
        if (pages.size === 1) return links[0].href;
        if (pages.size > 1) return '';
    }
    return '';
})"""


def same_site(url: str, other: str) -> bool:
    """Both URLs are on one site (the host without 'www.', or one a subdomain of the other's)."""
    a = (urlparse(url).hostname or "").lower().removeprefix("www.")
    b = (urlparse(other).hostname or "").lower().removeprefix("www.")
    return bool(a and b) and (a == b or a.endswith(f".{b}") or b.endswith(f".{a}"))


# A link whose address loads a piece of the current page (a flyout, modal or ajax partial): opened on its own it is a
# blank fragment (a 'Checkout' link to Checkout-Login?flyout=true opens a sign-in flyout in place).
IN_PAGE_PANEL = re.compile(r"[?&](?:flyout|modal|popup|overlay|ajax|partial|fragment|format=(?:ajax|json))\b",
                           re.IGNORECASE)  # fmt: skip


def link_to_open(href: str, current: str) -> str | None:
    """`href` when it is worth opening directly: an http(s) page of this site other than the current one (a hash on
    the same page does not count), not a piece of a page (`IN_PAGE_PANEL`), and not a purchase action. None
    otherwise."""
    if not href.startswith(("http://", "https://")) or not same_site(href, current) or IN_PAGE_PANEL.search(href):
        return None
    if href.split("#", maxsplit=1)[0].rstrip("/") == current.split("#", maxsplit=1)[0].rstrip("/"):
        return None
    if final_purchase_match(href.replace("-", " ").replace("_", " ")) is not None:
        return None
    return href


async def _open_link_directly(page: Any, selector: str, current: str, hints: dict[str, Any], headless: bool) -> str:
    """A product card that 'did not open' when clicked (JB): open the address of its link, as a shopper could, and
    return the history note; '' when the element has no usable link. A navigation, not a purchase action, so the
    payment brake is not involved (a link whose address reads like one is never opened)."""
    xpath = selector.removeprefix("xpath=") if selector.startswith(("xpath=", "/")) else ""
    href = await safe_evaluate(page, f"{JS_LINK_HREF}({json.dumps(xpath)})", default="") if xpath else ""
    target = link_to_open(str(href or ""), current)
    if target is None:
        return ""
    log.info("  The link did not open; opening %s directly", target)
    await page.goto(target)
    await _arrive(page, hints, headless)
    return OPENED_DIRECTLY if await _url(page) != current else ""


ADD_WORDS = re.compile(r"\badd\s+to\s+(?:bag|cart|basket|trolley)\b", re.IGNORECASE)
ADDED_NOTE = "ok (added to the bag: the header's cart count went from {before} to {after}; same page)"


def _clicks_a_link(decision: NextAction | None, before: Observation) -> bool:
    """True for a click step that should open another page: the instruction or target names a product card or a
    link, the target is an <a> element, or the label it quotes belongs to a scanned <a> control."""
    if decision is None or not decision.instruction or not CLICK_VERB.search(decision.instruction):
        return False
    target = decision.target
    description = str(getattr(target, "description", "") or "") if target is not None else ""
    if is_add_click(decision.instruction, target) or ADD_WORDS.search(clicked_name(decision.instruction, target)):
        return False  # an add button, wherever it sits (inside a card's <a>, whose words then include it)
    if PRODUCT_CARD.search(f"{decision.instruction} {description}"):
        return True  # before NOT_NAVIGATION: a product's own name may say 'colour' or 'size'
    if NOT_NAVIGATION.search(f"{decision.instruction} {description}"):
        return False
    if OPENS_PAGE.search(f"{decision.instruction} {description}"):
        return True
    xpath = str(getattr(target, "selector", "") or "").removeprefix("xpath=") if target is not None else ""
    if LINK_XPATH.search(xpath):
        return True
    if not QUOTED_LABEL.search(decision.instruction):
        return False
    links = [c for c in before.controls if c.get("tag") == "a"]
    return any(target_matches_instruction(decision.instruction, f"{c.get('text') or ''} {c.get('label') or ''}")
               for c in links)  # fmt: skip


NO_VISIBLE_EFFECT = "no visible effect (same page)"
IN_FRAME_NOTE = "ok (inside a frame the page scan cannot read: look at the elements again to see what changed)"


def _outcome_note(
    done: bool, before: Observation, after: dict[str, Any], url_after: str, decision: NextAction | None = None
) -> str:
    """The history suffix for a step, saying what the action did to the page, so that a click that only opened a
    picker does not read as 'search done', and a product card that did not open does not read as 'ok'. Uses one
    cheap DOM scan taken after the step; no model call."""
    if not done:
        return "no effect"
    if url_after and before.url and url_after != before.url:
        return "ok (new page)"
    if not after:
        return "ok"
    dialogs_before, dialogs_after = int(before.dom.get("dialogs") or 0), int(after.get("dialogs") or 0)
    overlay_before, overlay_after = bool(before.dom.get("overlay")), bool(after.get("overlay"))
    if dialogs_after > dialogs_before or (overlay_after and not overlay_before):
        return "ok (opened a dialog; same page)"
    if dialogs_after < dialogs_before or (overlay_before and not overlay_after):
        return "ok (closed a dialog; same page)"
    if _clicks_a_link(decision, before):
        # A carousel rotating on its own changes the page, so a changed DOM is no proof the click did anything.
        return DID_NOT_OPEN
    if compute_dom_hash(Observation(dom=after, url=url_after)) == compute_dom_hash(before):
        return NO_VISIBLE_EFFECT
    return "ok"


def _done(status: str, step: int, url: str, entry: EntryClassification | None = None, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"status": status, "steps": step, "url": url}
    if entry is not None:
        result["archetype"] = entry.archetype.value if entry.archetype is not None else None
        result["archetype_reasoning"] = entry.reasoning
    return {**result, **extra}


CART_WORD = re.compile(r"\b(?:cart|bag|basket|trolley)\b", re.IGNORECASE)
ADDED_TO = re.compile(r"\badd(?:ed)?\s+to\b", re.IGNORECASE)
CART_COUNT = re.compile(r"(?<![\d$.,])(\d{1,3})(?![\d.,])")


def cart_badge(dom: dict[str, Any]) -> tuple[int, str] | None:
    """The item count the header cart / bag link shows ('Cart 2', 'My bag (1 item)'), with the text it was read
    from; None if no cart control shows a number. Only logged: an earlier run's cart should be gone by Step 0."""
    for control in dom.get("controls") or []:
        if not isinstance(control, dict) or not (
            control.get("tag") in ("a", "button") or control.get("role") == "button"
        ):
            continue
        text = f"{control.get('text') or ''} {control.get('label') or ''}".strip()
        count = CART_COUNT.search(text) if CART_WORD.search(text) and not ADDED_TO.search(text) else None
        if count is not None:
            return int(count.group(1)), text[:60]
    return None


NO_EFFECT_NOTE = re.compile(r"-> (?:no effect|no visible effect)")
# A pick-one option (a size, a colour) that is still not selected after its click and a direct click (`cdp_act`).
# Starts with 'no effect' so NO_EFFECT_NOTE counts it and RepeatGuard stops a third press.
UNCHOSEN_MARK = "is still not selected; the page did not accept the choice"
UNCHOSEN_NOTE = "no effect ('{name}' " + UNCHOSEN_MARK + ")"


def click_key(decision: NextAction | None) -> str:
    """What a click step presses, for counting repeats: its target's xpath, else the labels it quotes, else the
    instruction itself. '' for any other step."""
    if decision is None or not CLICK_VERB.search(decision.instruction or ""):
        return ""
    selector = str(getattr(decision.target, "selector", "") or "") if decision.target is not None else ""
    if selector:
        return selector
    instruction = decision.instruction or ""
    labels = QUOTED_LABEL.findall(instruction)
    return "|".join(" ".join(label.lower().split()) for label in labels) or " ".join(instruction.lower().split())


def label_key(decision: NextAction | None) -> str:
    """A click's first quoted label, for counting presses whose page stayed the same; else its `click_key`."""
    key = click_key(decision)
    labels = QUOTED_LABEL.findall(decision.instruction or "") if key and decision is not None else []
    return f"label:{' '.join(labels[0].lower().split())}" if labels else key


def element_list(observed: Observation) -> tuple[str, ...]:
    """What the page offers, to tell whether a step changed it: the observed elements, and the scanned controls with
    their values and checked state (a quantity '+' changes only a value), and the subtotal."""
    names = tuple(str(getattr(a, "description", "") or "") for a in observed.actions)
    controls = [c for c in observed.dom.get("controls") or [] if isinstance(c, dict)]
    states = tuple(f"{c.get('text') or ''}|{c.get('label') or ''}|{c.get('value') or ''}|{c.get('checked') or ''}"
                   for c in controls)  # fmt: skip
    return (*names, *states, str(observed.dom.get("subtotal") or ""))


@dataclass
class RepeatGuard:
    """A click that changed nothing `limit` times on one page is not pressed again until something else changes the
    page: the press cannot work, and repeating it only spends the step budget (JB clicked 'Continue to shipping' five
    times past a postcode error). A click noted '-> ok' whose next look found the same URL and the same elements
    changed nothing too (`settle`): attempt 4 pressed one 'Continue' under a minimum-order banner seven times."""

    limit: int = 2
    url: str = ""
    misses: dict[str, int] = field(default_factory=dict)
    unchosen: set[str] = field(default_factory=set)  # keys whose miss was an option the page would not select
    stuck: dict[str, int] = field(default_factory=dict)  # label keys whose presses left the page as it was
    pending: tuple[str, str, tuple[str, ...]] | None = None  # the last click: (label key, URL, elements before)

    def refused(self, url: str, decision: NextAction | None) -> bool:
        key = click_key(decision)
        if not key or url != self.url:
            return False
        return self.misses.get(key, 0) >= self.limit or self.stuck.get(label_key(decision), 0) >= self.limit

    def settle(self, observed: Observation) -> None:
        """The look after a click: the same URL and elements count the click as one more that changed nothing; a
        changed page clears those counts."""
        if self.pending is None:
            return
        key, url, before = self.pending
        self.pending = None
        if observed.url == url and element_list(observed) == before:
            self.stuck[key] = self.stuck.get(key, 0) + 1
        else:
            self.stuck = {}

    def record(
        self, url: str, decision: NextAction | None, history_line: str, observed: Observation | None = None
    ) -> None:
        """After a step on `url` (observed as `observed` before it): count a click that changed nothing; any step that
        changed the page clears the other clicks' counts (the form is not what it was)."""
        if url != self.url:
            self.url, self.misses, self.unchosen, self.stuck = url, {}, set(), {}
        key = click_key(decision)
        if key and observed is not None:
            self.pending = (label_key(decision), url, element_list(observed))
        elif not key:
            self.stuck = {}
        if NO_EFFECT_NOTE.search(history_line):
            if key:
                self.misses[key] = self.misses.get(key, 0) + 1
                if UNCHOSEN_MARK in history_line:
                    self.unchosen.add(key)
        elif "-> ok" in history_line:
            self.misses = {k: v for k, v in self.misses.items() if k == key}
            self.unchosen &= set(self.misses)


def repeat_message(
    decision: NextAction, observed: Observation, context: dict[str, Any], limit: int, unchosen: bool = False
) -> str:
    """The refusal for a click pressed `limit` times on this page with no effect, naming what blocks the form.
    `unchosen`: the presses were on an option the page would not select (a size, a colour)."""
    blockers = form_blockers(observed.dom, bool(context.get("address_pending")), context.get("persona"))
    line = f"it was pressed {limit} times on this page with no effect; don't press it again"
    if said := next((str(e).strip() for e in observed.dom.get("page_errors") or [] if str(e).strip()), ""):
        line = f"{line}. The page says '{' '.join(said.split())[:160]}'"
    if unchosen:
        line = f"{line}. The page does not accept that option. Choose another option of that group, or another colour"
    if blockers:
        return f"{line}. The form is not finished: {'; '.join(blockers)}. Fix those first"
    if unchosen:
        return line
    return f"{line}. Choose a different element, or scroll to find what the page still needs"


# A page message that an add to cart did not take, and the steps that change an item's quantity.
ADD_FAILED = re.compile(
    r"\b(?:could\s*n[o']?t|unable\s+to|failed\s+to|went\s+wrong|error)\b|\bplease\s+(?:select|choose)\b"
    r"|\bout\s+of\s+stock\b|\btry\s+again\b",
    re.IGNORECASE,
)
QUANTITY = re.compile(r"\b(?:qty|quantity)\b", re.IGNORECASE)
BARE_PLUS = re.compile(r"^\s*\+\s*$")
OPENS_SECTION = re.compile(r"\b(?:expand|open|show|reveal|section|details|accordion|instructions?|notes?)\b", re.IGNORECASE)
RAISE_QUANTITY = re.compile(r"^\s*\+\s*$|\bincrease\b|\badd\s+one\b|\bone\s+more\b", re.IGNORECASE)
ALREADY_ADDED = (
    "this product is already in the bag (added earlier{count}): don't add it again, in this or another size or "
    "colour. Open the cart / bag and go on to checkout"
)
ADD_AT_CHECKOUT = (
    "the run has reached checkout with the item in the bag: don't add anything more. Go on with the checkout's next "
    "field or its Continue button"
)
IN_BAG_OPEN_CART = (
    "the item is already in the bag: don't add anything more. Open the cart ({way}) and go on to checkout from there"
)
NUDGES_BEFORE_CART = 2  # 'already in the bag' refusals off the checkout before the cart is opened without the model
QUANTITY_REFUSAL = (
    "the task needs one of this item: leave the quantity at 1 (a size such as '2' is not a quantity). Only a delivery "
    "minimum the page states is a reason to raise it"
)


def is_add_click(instruction: str, target: Any) -> bool:
    """A click on an add-to-cart button (not one already marked as added)."""
    name = clicked_name(instruction, target)
    return bool(CLICK_VERB.search(instruction or "")) and bool(ADD_TO_CART.search(name)) and not ADDED_BUTTON.search(name)


def raises_quantity(instruction: str, target: Any) -> bool:
    """A step that raises an item's quantity: a '+' / increase click, or a quantity field typed or set above 1."""
    name = clicked_name(instruction, target)
    if CLICK_VERB.search(instruction or ""):
        if BARE_PLUS.match(name):  # a bare '+' that opens a section or accordion is not a quantity's
            description = str(getattr(target, "description", "") or "") if target is not None else ""
            return not OPENS_SECTION.search(f"{instruction} {description}")
        return bool(RAISE_QUANTITY.search(name)) or (bool(QUANTITY.search(name)) and bool(RAISE_QUANTITY.search(instruction)))
    if not (TYPE_VERB.search(instruction or "") or SELECT_VERB.search(instruction or "")):
        return False
    if not QUANTITY.search(f"{typed_field(instruction, target)} {instruction}"):
        return False
    value = typed_text(instruction) if TYPE_VERB.search(instruction) else (QUOTED_LABEL.findall(instruction) or [""])[0]
    return bool(value) and re.fullmatch(r"\s*0*1\s*", str(value)) is None and bool(re.search(r"\d", str(value)))


@dataclass
class CartAdds:
    """The add to cart that took, so it is not made again. One run added a product a second time from its checkout's
    order summary; another added four sizes of one product after each add seemed to do nothing; a third set a
    quantity of 2 from a size labelled '2'."""

    url: str = ""  # the product page of the last add that took
    count: int | None = None  # the header cart's count after it
    at_checkout: bool = False  # a checkout page was reached since
    badge: int | None = None  # the last count the header showed
    adding: str = ""  # an add click's product page, until the next look
    cart_url: str = ""  # the cart page's address, once seen
    nudges: int = 0  # adds refused off the checkout with the item in the bag, since the cart was last opened

    def clicked(self, decision: NextAction, url: str) -> None:
        if is_add_click(decision.instruction or "", decision.target):
            self.adding = bare_url(url)

    def removed(self) -> None:
        """An item was removed (an undeliverable one, to be swapped): the next add is a new item, even from checkout,
        where a header that hides a count of 0 never shows the cart as empty."""
        self.url, self.count, self.at_checkout = "", None, False

    def see(self, dom: dict[str, Any], url: str, product_url: str) -> None:
        """One observed page: an add is noted by the page's own word ('Added to bag') or a higher header count after
        the click; an empty cart forgets it."""
        badge = cart_badge(dom)
        count = badge[0] if badge else None
        if CART_PATH.search(urlparse(url).path):
            self.cart_url, self.nudges = url, 0
        if cart_is_empty(dom, url) or count == 0:
            self.url, self.count, self.at_checkout = "", None, False
        else:
            rose = count is not None and self.badge is not None and count > self.badge
            if (self.adding and rose) or (added_to_cart(dom) and (self.adding or product_url)):
                self.url, self.count = self.adding or bare_url(product_url), count
            self.at_checkout = self.at_checkout or (bool(self.url) and on_checkout_page(dom, url))
        self.adding = ""
        if count is not None:
            self.badge = count

    def refusal(self, instruction: str, target: Any, dom: dict[str, Any], url: str, minimum: bool) -> str | None:
        """The refusal for adding again (on the same product page, unless the page says the add failed; anywhere once
        at checkout) and for raising a quantity no delivery minimum asks for. None otherwise."""
        if is_add_click(instruction, target):
            if self.at_checkout and on_checkout_page(dom, url):
                return ADD_AT_CHECKOUT
            if self.at_checkout:  # off the checkout (a product page): the way on is the bag, not a checkout field
                self.nudges += 1
                return IN_BAG_OPEN_CART.format(way=_cart_way_name(dom))
            failed = any(ADD_FAILED.search(str(e)) for e in dom.get("page_errors") or [])
            if self.url and bare_url(url) == self.url and not failed:
                return ALREADY_ADDED.format(count=f"; the cart shows {self.count}" if self.count else "")
            return None
        if not minimum and raises_quantity(instruction, target):
            return QUANTITY_REFUSAL
        return None


def _cart_way_name(dom: dict[str, Any]) -> str:
    """The listed control that leads to the bag, quoted ('1 Cart'), or the header's cart link in words."""
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict)]
    control = header_cart(dom) or next((c for c in controls if is_cart_way(c) and usable(c)), None)
    name = " ".join(scanned_name(control).split()) if control is not None else ""
    return f"'{name[:40]}'" if name else "the cart / bag link in the header"


async def _step_zero(stagehand: Any, page: Any, start_url: str, context: dict[str, Any]) -> EntryClassification:
    """Classify the landing page and bind its strategy into `context` for the rest of the run."""
    await snapshot(page, context, "step-00_landing")
    badge = cart_badge(await scan_dom(page))
    log.info("  Cart at the start: %s", f"{badge[0]} (header shows {badge[1]!r})" if badge else "no item count shown")
    url = await _url(page) or start_url
    timeout = int(context.get("llm_timeout_ms") or 90_000)
    entry = await classify_landing(stagehand, page, url, context.get("hints") or {}, timeout, llm=context.get("llm"))
    context["archetype"] = entry.archetype
    context["strategy"] = entry.strategy
    return entry


async def _act(
    stagehand: Any,
    page: Any,
    step: int,
    decision: NextAction,
    elements: Observation,
    context: dict[str, Any],
    entry: EntryClassification,
    history: list[str],
) -> dict[str, Any] | None:
    """Step 3, behind the hard payment safety brake: run the decision and note its outcome in `history`. Returns
    the terminal status dictionary if the run must end here, else None."""
    hints: dict[str, Any] = context.get("hints") or {}
    url_before = elements.url
    repeats: RepeatGuard = context.setdefault("repeats", RepeatGuard())
    repeats.settle(elements)
    if repeats.refused(url_before, decision):
        message = repeat_message(
            decision, elements, context, repeats.limit, unchosen=click_key(decision) in repeats.unchosen
        )
        log.info("  Refused: %s", message)
        history.append(f"step {step}: {decision.instruction} refused: {message}")
        _note_refused(context, decision)
        return None
    quick: QuickViews = context.setdefault("quick_views", QuickViews())
    if context.get("archetype") in RETAIL_ARCHETYPES and quick.refused(decision, url_before, elements):
        log.info("  Refused: %s", REOPEN_REFUSAL)
        history.append(f"step {step}: {decision.instruction} refused: {REOPEN_REFUSAL}")
        _note_refused(context, decision)
        return None
    context["last_step"] = history[-1] if history else ""
    context["last_instruction"] = decision.instruction or ""
    try:
        done = await do_step(stagehand, page, decision, context, elements)
        if await _url(page) != url_before:
            await _arrive(page, hints, bool(context.get("headless")))  # a navigation: SSO, queue, hydration
        note = await _step_note(page, done, elements, decision, context)
    except CheckoutReachedInterrupt as brake:
        log.info("Safety brake: %s", brake)
        return await _brake_end(page, step, brake, decision, elements, context, history, entry)
    except LoginWallBlocked as blocked:
        return _done("BLOCKED", step, await _url(page), reason=str(blocked), history=history, entry=entry)
    except BrowserGone as gone:
        return browser_closed(step, gone, url_before, history, entry)
    except SelfExplainedRefusal as refused:  # an unknown placeholder, a covered or off-screen target
        log.info("  Refused: %s", refused)
        history.append(f"step {step}: {decision.instruction} refused: {refused}")
        _note_refused(context, decision)
        return None
    except ActionRefused as refused:
        log.info("  Refused: %s", refused)
        history.append(f"step {step}: {decision.instruction} refused ({refused}); choose a different element")
        return None
    except BROWSER_ERRORS as error:
        if BROWSER_GONE.search(str(error)):
            return browser_closed(step, error, url_before, history, entry)
        log.warning("  Step failed: %s", str(error)[:200])
        history.append(f"step {step}: {decision.instruction} failed: {str(error)[:120]}")
        return None

    if extra := context.pop("step_notes", None):
        note = f"{note}; {'; '.join(extra)}"
    history.append(f"step {step}: {decision.instruction} -> {note}")
    _record_step(context, url_before, decision, history[-1], elements)
    return None


def _record_step(
    context: dict[str, Any], url: str, decision: NextAction, history_line: str, elements: Observation
) -> None:
    """After a step on `url`: the guards that remember what was pressed note it."""
    repeats: RepeatGuard = context.setdefault("repeats", RepeatGuard())
    repeats.record(url, decision, history_line, elements)
    quick: QuickViews = context.setdefault("quick_views", QuickViews())
    quick.record(decision, history_line, elements, url)
    if isinstance(adds := context.get("cart_adds"), CartAdds):
        adds.clicked(decision, url)
        removing = decision.instruction or ""
        if "-> ok" in history_line and REMOVE_ITEM.search(removing) and not NOT_AN_ITEM.search(removing):
            adds.removed()
    if isinstance(typed := context.get("typed_fields"), TypedFields):
        typed.record(decision, elements)


# What a 'Remove' click may take away that is not an item: a code, voucher or gift card.
NOT_AN_ITEM = re.compile(r"\b(?:code|coupon|voucher|promo|gift\s*card|discount)\b", re.IGNORECASE)
LATE_RENDER_S = 2.0
CHECKOUT_URL = re.compile(r"check-?out", re.IGNORECASE)
# A checkout step named in the query string rather than the path ('/default.aspx?Z=C&action=delivery&rnd=<GUID>').
CHECKOUT_QUERY = re.compile(
    r"(?:^|&)(?:action|step|stage|page|view)=(?:delivery|checkout|shipping|payment|billing)\b", re.IGNORECASE
)
# Query parameters that change on every visit (cache busters, session ids, GUIDs): not part of a page's identity.
VOLATILE_PARAM = re.compile(r"^(?:rnd|rand(?:om)?|r|nocache|cb|cachebust(?:er)?|_|ts|t|timestamp|sid|session(?:id)?|token)$",
                            re.IGNORECASE)  # fmt: skip
VOLATILE_VALUE = re.compile(r"^(?:[{(]?[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}[})]?|[0-9a-f]{24,})$",
                            re.IGNORECASE)  # fmt: skip


def stable_url(url: str) -> str:
    """`url` without its fragment and its volatile query parameters, so a cache-busting `rnd=<GUID>` cannot make a
    page that was already visited look new."""
    parts = urlparse(url or "")
    kept = [p for p in parts.query.split("&") if p]
    kept = [p for p in kept if not VOLATILE_PARAM.match(p.split("=", 1)[0])
            and not VOLATILE_VALUE.match(p.split("=", 1)[-1] if "=" in p else "")]  # fmt: skip
    return parts._replace(query="&".join(kept), fragment="").geturl()


def on_checkout_page(dom: dict[str, Any], url: str) -> bool:
    """A checkout page: its address says checkout (in the path, or a checkout step in the query string), it shows a
    checkout progress indicator (Bag, Delivery, Address, Payment), or it shows a checkout form
    (stages.has_checkout_form)."""
    parts = urlparse(url)
    return (
        bool(CHECKOUT_URL.search(parts.path) or CHECKOUT_QUERY.search(parts.query))
        or bool(dom.get("checkout_progress"))
        or has_checkout_form(dom)
    )


async def _step_note(
    page: Any, done: bool, before: Observation, decision: NextAction, context: dict[str, Any]
) -> str:
    """What the step did to the page, for its history line. A link that did not open is opened by its address."""
    url_after = await _url(page)
    after = await scan_dom(page) if done and url_after == before.url else {}
    note = _outcome_note(done, before, after, url_after, decision)
    if note == NO_VISIBLE_EFFECT and on_checkout_page(before.dom, before.url):
        # A checkout step that swaps its next section in late: 'SAVE AND CONTINUE' was scanned 0.4 s after the click
        # and saw only the step tabs while the payment section was still rendering, so the run went back and
        # re-entered its address. One more look, model-free, before the click counts as doing nothing.
        await asyncio.sleep(LATE_RENDER_S)
        url_after = await _url(page)
        later = await scan_dom(page) if url_after == before.url else {}
        note = _outcome_note(done, before, later, url_after, decision)
    selector = str(context.pop("acted_selector", "") or "")
    if unchosen := str(context.pop("unchosen", "") or ""):
        # The DOM hash changes when the clicked option only gains focus: that is not 'ok'.
        return UNCHOSEN_NOTE.format(name=unchosen)
    if note == NO_VISIBLE_EFFECT and "/iframe[" in selector and before.dom.get("opaque_frame"):
        # The page cannot see into the frame it acted in: the same page hash says nothing (a checkout form in another
        # site's frame took every field, and each read as 'no visible effect').
        return IN_FRAME_NOTE
    if note == NO_VISIBLE_EFFECT and (missing := _unchosen_after_forward(decision, before)):
        return f"{note}; {missing}"
    if note in (DID_NOT_OPEN, NO_VISIBLE_EFFECT, "ok") and (added := _cart_rose(before.dom, after)):
        return ADDED_NOTE.format(before=added[0], after=added[1])  # the click added the item: no link to open
    if note == DID_NOT_OPEN:
        hints, headless = context.get("hints") or {}, bool(context.get("headless"))
        note = await _open_link_directly(page, selector, before.url, hints, headless) or note
    return note


def _unchosen_after_forward(decision: NextAction, before: Observation) -> str:
    """For a forward or add click that changed nothing: the option groups with no option chosen, as a note ("'Memory
    and storage' has no option chosen ('16 GB RAM, 512 GB SSD', ...)"); '' when every group has its choice."""
    name = clicked_name(decision.instruction or "", decision.target)
    if not (FORWARD_BUTTON.match(name) or ADD_WORDS.search(name) or FORWARD_LINK.search(name)):
        return ""
    missing = unchosen_groups_in_order(before.controls)
    if not missing:
        return ""
    groups = [part.split(" (", 1) for part in missing.split("; ")]
    return "; ".join(f"{g[0]} has no option chosen" + (f" ({g[1]}" if len(g) > 1 else "") for g in groups)


def _cart_rose(before: dict[str, Any], after: dict[str, Any]) -> tuple[int, int] | None:
    """The header cart's count before and after a step, when it went up on the same page; else None."""
    was, now = cart_badge(before), cart_badge(after) if after else None
    return (was[0], now[0]) if was is not None and now is not None and now[0] > was[0] else None


def browser_closed(
    step: int, error: BaseException, last_url: str, history: list[str], entry: EntryClassification | None = None
) -> dict[str, Any]:
    """The run's end when the browser or its connection closed (the window was closed, Chrome crashed): ERROR."""
    log.error("  Browser closed: %s (last known URL: %s)", str(error)[:200], last_url or "(none)")
    return _done("ERROR", step, "", entry=entry, reason="browser closed", error=str(error)[:200],
                 last_url=last_url, history=history)  # fmt: skip


GOTO_RETRY_S = 10.0  # a first page load that timed out is tried once more after this pause


async def _open_start_page(stagehand: Any, page: Any, start_url: str, context: dict[str, Any]) -> None:
    """Navigate to the start URL, first clearing the site's data (unless turned off) so an earlier run's cart is gone."""
    if context.get("clear_site_data") and remembered(context.get("profile_dir"), start_url):
        log.info("  Keeping this site's cookies: a one-time code was entered for it before (%s)",
                 Path(str(context.get("profile_dir"))) / "verified_sites.json")  # fmt: skip
    elif context.get("clear_site_data"):
        await clear_site_data(stagehand, start_url)
    try:
        await page.goto(start_url)
    except TimeoutError as error:  # the site or the network was slow once: one more try before the run fails
        log.warning("  The start page timed out (%s); trying once more in %.0fs", str(error)[:120], GOTO_RETRY_S)
        context["start_page_retried"] = True
        await asyncio.sleep(GOTO_RETRY_S)
        await page.goto(start_url)


@dataclass
class Stagnation:
    """Caps the 'nothing changed, scroll and look again' recovery: each one costs a full observe (30-59k tokens on
    a heavy page). Up to `limit` recoveries in a row on the same URL scroll; after that the model is told what is
    going on and decides from the observation it already has. A new URL or a step that did something resets it."""

    limit: int = 2
    count: int = 0
    url: str = ""

    def should_scroll(self, url: str) -> bool:
        """Called when a step finds the page unchanged: True to scroll and observe again, False once capped."""
        if url != self.url:
            self.url, self.count = url, 0
        self.count += 1
        return self.count <= self.limit

    def record(self, history_line: str) -> None:
        """After an action: a step that did something ('-> ok', a new page, a dialog opened or closed) resets the
        count; 'no visible effect', 'did not open', a refusal or a failure do not."""
        if "-> ok" in history_line and "did not open" not in history_line:
            self.count = 0

    def message(self, observed: Observation | None = None, context: dict[str, Any] | None = None) -> str:
        """What to do instead, from the page's state: with a popup open, its own buttons; with a form that has
        errors or empty fields, those fields; otherwise the first element that is not flagged, or a scroll."""
        line = f"{self.count} actions in a row changed nothing on this page."
        dom = observed.dom if observed is not None else {}
        if dom.get("overlay"):
            text = " ".join(str(dom.get("overlay_text") or "").split())[:40]
            shown = f" ('{text}')" if text else ""
            # The same test as the close refusal (refuse_closing_cart_panel), so the two never contradict each other:
            # a bag panel's 'View cart' was named by 13 refusals while this note said to close the popup.
            if (label := cart_panel_checkout(observed)) is not None:
                return f"{line} A cart panel is open{shown}: click its '{label}' button."
            if observed is not None and is_cart_panel(observed):
                return f"{line} A cart panel is open{shown}: click its Checkout / View cart button."
            return f"{line} A popup is open{shown}: close it with its own close button first."
        blockers = form_blockers(dom, bool((context or {}).get("address_pending")), (context or {}).get("persona"))
        if observed is not None and not on_checkout_page(dom, observed.url):
            # Empty fields on a page that is no checkout are a sign-up or search form: never the way on.
            blockers = [b for b in blockers if not b.startswith(("required but empty", "empty fields"))]
        if blockers:
            return f"{line} The form is not finished: {'; '.join(blockers)}. Fix those before pressing a submit button."
        if (usable := first_unflagged(observed, avoid=(context or {}).get("refused_labels") or ())) is not None:
            return f"{line} Try '{usable}' instead."
        return f"{line} Scroll, or choose a different element, a visible product card or the site search."


STAGNATION_HINT = re.compile(r"^step \d+: \d+ actions in a row changed nothing on this page\.")
HINT_LOOKBACK = 4  # the hint and the step it led to alternate: the previous hint is at most this far back


def _note_refused(context: dict[str, Any], decision: NextAction) -> None:
    """Remember the name of a control a refusal turned down, so no stagnation hint suggests it again."""
    if labels := QUOTED_LABEL.findall(decision.instruction or ""):
        context.setdefault("refused_labels", set()).add(labels[0])


def first_unflagged(observed: Observation | None, limit: int = 80, avoid: Collection[str] = ()) -> str | None:
    """The first observed element that is neither NOT CLICKABLE nor UNAVAILABLE, as its (shortened) description.
    Never one whose name was refused in this run (`avoid`), and never a pickup / store control."""
    if observed is None:
        return None
    avoid = {" ".join(a.lower().split()) for a in avoid}
    cross = {str(c.get("xpath")) for c in observed.controls if isinstance(c, dict) and c.get("cross_sell")}
    for index, action in enumerate(observed.actions[:DESCRIBE_LIMIT]):
        if index in observed.blocked or index in observed.unavailable:
            continue
        if str(getattr(action, "selector", "") or "").removeprefix("xpath=") in cross:
            continue  # another product's control: never the way on
        description = " ".join(str(getattr(action, "description", "") or "").split())
        names = QUOTED_LABEL.findall(description)
        own = names[0] if names else description
        if " ".join(own.lower().split()) in avoid or COLLECTION.search(own):
            continue  # a control refused before, or a pickup one (the guard refuses it): never the hint
        # Never suggest creating an account, or a bundle that adds other products ('Add 4 Items To Basket').
        if description and not CREATE_ACCOUNT.search(description) and not BUNDLE_ADD.search(description):
            return description if len(description) <= limit else f"{description[: limit - 1]}…"
    return None


def note_stagnation(history: list[str], line: str) -> None:
    """Add the stagnation hint, replacing the previous one of the same streak: one line that updates its count."""
    recent = range(len(history) - 1, max(len(history) - 1 - HINT_LOOKBACK, -1), -1)
    for index in recent:
        if STAGNATION_HINT.match(history[index]):
            del history[index]
            break
    history.append(line)


async def _recover(
    page: Any,
    step: int,
    url: str,
    stagnation: Stagnation,
    context: dict[str, Any],
    history: list[str],
    observed: Observation | None = None,
) -> bool:
    """The page did not change since the last step. True: scrolled to recover, observe again. False: capped, so the
    model is told and decides from the observation it already has (scrolling again would only buy another observe).
    After a step inside a frame the scan cannot read, an unchanged page proves nothing: no recovery."""
    if history and history[-1].endswith(IN_FRAME_NOTE):
        return False
    if not stagnation.should_scroll(url):
        note_stagnation(history, f"step {step}: {stagnation.message(observed, context)}")
        return False
    history.append(f"step {step}: no visible change after the last action; scrolled to recover")
    await snapshot(page, context, f"step-{step + 1:02d}_no-change")
    await recover_from_stagnation(page, context.get("hints") or {})
    return True


# Words before the street name in an address's first part: '1 Jeffcott Place', 'Unit 3/12 Smith St'.
UNIT_WORDS = frozenset({"unit", "u", "apt", "apartment", "flat", "suite", "level", "lvl", "shop", "lot", "villa"})
ADDRESS_TOKEN = re.compile(r"[A-Za-z0-9/'-]+")
SUGGESTION_WAIT_S = 4.0  # lookups debounce their requests; the street word in a row is what ends the wait
SUGGESTION_POLL_S = 0.25
KEYBOARD_SETTLE_MS = 800
NO_SUGGESTION = (
    "No address suggestion appeared: this field is not a working lookup. Put only %street_address% in it, then fill "
    "the postcode, suburb / city and state fields by hand (a suburb or state dropdown: choose the shopper's), and "
    "confirm the address"
)
KEYBOARD_PICK = "no clickable address suggestion was found, so the first one was picked with ArrowDown + Enter"
MANUAL_NEXT = (
    "No address suggestion appeared; the page offers '{text}': it is clicked next, then fill the address fields "
    "by hand with %street_address%, %suburb%, %postcode% and the state from the shopper details"
)
MANUAL_DONE = (
    "The address is entered by hand now: type %street_address%, %suburb% and %postcode% into their fields and choose "
    "the state, one per step; never %address%"
)


def street_word(address: str) -> str:
    """The first word of the street name, which every suggestion for the address shows: '1 Jeffcott Place, Latham
    ACT 2615' -> 'Jeffcott'; 'Unit 3/12 Smith St, ...' -> 'Smith'. '' if there is none."""
    for part in address.split(","):  # 'Level 2, 10 Queen St': the street is in the second part
        for token in ADDRESS_TOKEN.findall(part):
            if any(ch.isdigit() for ch in token) or token.lower().strip("'-") in UNIT_WORDS or len(token) < 2:
                continue
            return str(token)
    return ""


def typed_address(decision: NextAction | None) -> bool:
    """True for a step that typed the %address% placeholder."""
    return (
        decision is not None
        and bool(TYPE_VERB.search(decision.instruction or ""))
        and (typed_text(decision.instruction) or "").lower() == TYPED_ADDRESS
    )


@dataclass
class AddressFollowUp:
    """What the ADDRESS rule asks for, done without a decision call: pick the lookup's suggestion right after
    %address% is typed (or open its manual entry when no suggestion comes), and click 'Yes, use this address' when the
    site asks. Each at most `limit` times per page, so a suggestion list that keeps reopening cannot take over the
    run."""

    limit: int = 2
    street: str = ""  # set after %address% was typed and a matching suggestion showed: pick it next step
    field_selector: str = ""  # the typed address field's selector
    manual: dict[str, Any] | None = None  # an 'Enter address manually' link to click next step
    counts: dict[tuple[str, str], int] = field(default_factory=dict)

    def allow(self, kind: str, url: str) -> bool:
        key = (kind, url)
        if self.counts.get(key, 0) >= self.limit:
            return False
        self.counts[key] = self.counts.get(key, 0) + 1
        return True


def _field_xpath(selector: str) -> str:
    return selector.removeprefix("xpath=") if selector.startswith(("xpath=", "/")) else ""


async def wait_for_suggestion(page: Any, street: str, field_xpath: str = "") -> dict[str, Any]:
    """Up to SUGGESTION_WAIT_S for an address suggestion containing `street` to show under the typed field. Returns
    the last `address_controls` reading (its 'suggestions' empty if none came)."""
    deadline = time.monotonic() + SUGGESTION_WAIT_S
    while True:
        found = await address_controls(page, street, field_xpath=field_xpath)
        if found["suggestions"] or time.monotonic() >= deadline:
            return found
        await asyncio.sleep(SUGGESTION_POLL_S)


async def pick_with_keyboard(page: Any, found: dict[str, Any], typed: str) -> bool:
    """For an ARIA combobox that still has the focus and shows no clickable suggestion: ArrowDown, then Enter, which
    picks the first suggestion on most comboboxes. True when the field's value changed to something other than what
    was typed. A plain text field is left alone: Enter there would submit its form."""
    info = found.get("field") or {}
    if not (info.get("combobox") and info.get("focused")):
        return False
    try:
        await page.key_press("ArrowDown")
        await page.key_press("Enter")
    except BROWSER_ERRORS as error:
        log.debug("  Keyboard pick failed: %s", error)
        return False
    await settle(page, KEYBOARD_SETTLE_MS)
    after = await field_value(page, f"xpath={info.get('xpath')}") if info.get("xpath") else None
    value = str((after or {}).get("value") or "")
    return bool(value) and _letters(value) != _letters(typed) and not lost_typed_text(value, typed)


async def _after_typing_address(
    page: Any, step: int, decision: NextAction, context: dict[str, Any], follow: AddressFollowUp, history: list[str]
) -> None:
    """After a step typed %address% successfully: line up its suggestion for the next step; else pick the first one
    with the keyboard (ARIA comboboxes), else line up the page's 'Enter address manually' link; else say none came.
    While the lookup is unfinished, `context['address_pending']` keeps it in the form state."""
    if not typed_address(decision) or not history or not history[-1].startswith(f"step {step}:"):
        return
    if "-> ok" not in history[-1]:
        return
    context["address_pending"] = True
    context["address_pending_url"] = await _url(page)
    address = str((context.get("persona") or {}).get("address") or "")
    street = street_word(address)
    selector = str(context.pop("typed_field", "") or "")
    found = await wait_for_suggestion(page, street, _field_xpath(selector)) if street else {}
    if found.get("suggestions"):
        follow.street, follow.field_selector = street, selector
        log.info("  Address suggestion found (%s): %r", found.get("route"), found["suggestions"][0].get("text"))
        return
    if found and await pick_with_keyboard(page, found, address):
        context["address_pending"] = False
        history.append(f"step {step}: {KEYBOARD_PICK}")
        return
    if found.get("manual"):
        follow.manual = found["manual"]
        history.append(f"step {step}: {MANUAL_NEXT.format(text=found['manual'].get('text') or 'Enter address manually')}")
        return
    if selector and street and await _lookup_by_keys(page, selector, street, context):
        follow.street, follow.field_selector = street, selector
        history.append(f"step {step}: {KEYED_LOOKUP}")
        return
    context["address_pending"] = False  # no suggestion will come: the parts are typed by hand, not picked
    history.append(f"step {step}: {NO_SUGGESTION}")


KEYED_LOOKUP = (
    "the pasted address showed no suggestion, so its street was typed again key by key and suggestions appeared: "
    "click the one that matches the address"
)


async def _lookup_by_keys(page: Any, selector: str, street: str, context: dict[str, Any]) -> bool:
    """A lookup that searches on key presses shows nothing for pasted text (a checkout's 'Start typing your address'
    stayed 'Please enter a valid address' for 15 steps). Type the street part once more, key by key, and wait for a
    suggestion again. True if one appeared."""
    persona = context.get("persona") or {}
    text = str(persona.get("street_address") or str(persona.get("address") or "").split(",")[0]).strip()
    if not text:
        return False
    log.info("  No suggestion for the pasted address; typing its street again key by key")
    focused, _ = await _retype(page, selector, text)
    if not focused:
        return False
    found = await wait_for_suggestion(page, street, _field_xpath(selector))
    return bool(found.get("suggestions"))


LOCALITY_PLACEHOLDERS = ("%postcode%", "%suburb%")
LOCALITY_WAIT_S = 2.5  # a plain postcode field shows no list: wait less than for an address lookup


async def _after_typing_locality(
    page: Any, step: int, decision: NextAction, context: dict[str, Any], follow: AddressFollowUp, history: list[str]
) -> None:
    """After a step typed %postcode% or %suburb%: if a suburb lookup lists the tester's suburb ('LATHAM ACT 2615'
    under a 'Suburb search' field), line it up for the next step, as for an address. Big W's delivery dialog: the
    list is plain rows the element list does not show, and 'Save' with the postcode typed but nothing picked kept
    the dialog open."""
    typed = (typed_text(decision.instruction) or "").lower() if TYPE_VERB.search(decision.instruction or "") else ""
    if typed not in LOCALITY_PLACEHOLDERS or not history or not history[-1].startswith(f"step {step}:"):
        return
    if "-> ok" not in history[-1] or context.get("address_manual"):
        return
    persona = context.get("persona") or {}
    selector = _field_xpath(str(context.get("acted_selector") or ""))
    deadline = time.monotonic() + LOCALITY_WAIT_S
    while True:
        for word in filter(None, (str(persona.get("suburb") or ""), str(persona.get("postcode") or ""))):
            found = await address_controls(page, word, field_xpath=selector)
            if found["suggestions"]:
                follow.street, follow.field_selector = word, str(context.get("acted_selector") or "")
                log.info("  Locality suggestion found (%s): %r", found.get("route"), found["suggestions"][0].get("text"))
                return
        if time.monotonic() >= deadline:
            return
        await asyncio.sleep(SUGGESTION_POLL_S)

def _address_item(
    found: dict[str, Any], follow: AddressFollowUp, street: str, url: str, manual_entry: bool = False
) -> tuple[Any, str]:
    """The address control to click this step and what it is: the pending suggestion, a pending manual-entry link,
    or a 'Use this address' confirmation. (None, '') if there is none.

    Never the confirmation once the address is entered by hand (`manual_entry`): on a manual form 'Confirm Address'
    is the form's own submit, pressed by the model once the fields are filled (Bunnings: the follow-up pressed it
    twice while every field was still empty)."""
    manual, follow.manual = follow.manual, None
    if street and found["suggestions"] and follow.allow("suggestion", url):
        return found["suggestions"][0], "address suggestion"
    if manual is not None and follow.allow("manual", url):
        return (found.get("manual") or manual), "manual address link"
    if found["confirm"] and not manual_entry and follow.allow("confirm", url):
        return found["confirm"], "address confirmation"
    return None, ""


async def _address_step(
    stagehand: Any,
    page: Any,
    step: int,
    context: dict[str, Any],
    entry: EntryClassification,
    follow: AddressFollowUp,
    history: list[str],
) -> tuple[bool, dict[str, Any] | None]:
    """Click the pending address suggestion, a pending 'Enter address manually' link, or a 'Use this address'
    confirmation as this step (no decision call). Returns (acted, terminal result or None)."""
    street, follow.street = follow.street, ""
    url = await _url(page)
    found = await address_controls(page, street, field_xpath=_field_xpath(follow.field_selector))
    item, label = _address_item(found, follow, street, url, bool(context.get("address_manual")))
    if item is None:
        return False, None
    text = str(item.get("text") or "")
    target = Action(
        selector=f"xpath={item.get('xpath')}", description=f"{label} '{text}'", method="click", arguments=[]
    )
    decision = NextAction(instruction=f"Click the {label} '{text}'", target=target, reason="address lookup")
    log.info("Step %d: %s | %s", step + 1, decision.instruction, decision.reason)
    before = Observation(dom=await scan_dom(page), url=url)
    result = await _act(stagehand, page, step, decision, before, context, entry, history)
    if history and history[-1].startswith(f"step {step}:") and "-> ok" in history[-1]:
        context["address_pending"] = False
        if label == "manual address link":
            context["address_manual"] = True
            history.append(f"step {step}: {MANUAL_DONE}")
        elif label == "address suggestion" and not context.get("address_manual"):
            await _await_confirmation(page, follow)
    return True, result


CONFIRM_APPEARS_S = 4.0  # Bunnings shows 'Confirm Address' a moment after the suggestion is picked


async def _await_confirmation(page: Any, follow: AddressFollowUp) -> None:
    """After a suggestion was picked: wait briefly for the lookup's 'Confirm Address' / 'Use this address' button, so
    the next step's follow-up clicks it. Without the wait the model was asked first and clicked 'Continue to
    checkout', which dropped the picked address (Bunnings)."""
    deadline = time.monotonic() + CONFIRM_APPEARS_S
    while time.monotonic() < deadline:
        found = await address_controls(page, "", field_xpath=_field_xpath(follow.field_selector))
        if found.get("confirm"):
            log.info("  Address confirmation offered: %r", str(found["confirm"].get("text") or "")[:60])
            return
        await asyncio.sleep(0.5)


def chose_manual_entry(decision: NextAction | None, history_line: str) -> bool:
    """True for a click step that worked ('-> ok') and chose the page's 'Enter address manually' (by its instruction
    or its target's description)."""
    if decision is None or not CLICK_VERB.search(decision.instruction or "") or "-> ok" not in history_line:
        return False
    description = str(getattr(decision.target, "description", "") or "") if decision.target is not None else ""
    return bool(MANUAL_ADDRESS.search(decision.instruction or "") or MANUAL_ADDRESS.search(description))


def _after_manual_click(step: int, decision: NextAction, context: dict[str, Any], history: list[str]) -> None:
    """After the model itself clicked 'Enter address manually': the address is typed by hand from now on, as when the
    address follow-up clicked the link (`_address_step`). Without this the follow-up took the manual form's 'Confirm
    Address' for the lookup's confirmation."""
    if context.get("address_manual") or not history or not history[-1].startswith(f"step {step}:"):
        return
    if chose_manual_entry(decision, history[-1]):
        context["address_manual"] = True
        context["address_pending"] = False
        history.append(f"step {step}: {MANUAL_DONE}")


# A forward press on a step ('CONTINUE', 'Continue to payment'), and a terms tick box ('tac', 'I agree to the terms').
STEP_FORWARD = re.compile(r"\b(?:continue|next|proceed|confirm|save\s+and\s+continue)\b", re.IGNORECASE)
TERMS_BOX = re.compile(r"\btac\b|\bt\s*&\s*cs?\b|terms|conditions|\bagree\b|\bconsent\b", re.IGNORECASE)
UNTICKED_HINT = " An unticked box '{box}' on this page may be why: tick it, then press '{name}' again"
TICKED_NOW = "'{box}' is now ticked: press '{name}' again (it did nothing before the tick)"


def _unticked_terms(observed: Observation) -> str:
    """The name of an unticked terms / agree checkbox on the page, '' if there is none."""
    for control in observed.dom.get("controls") or []:
        if not isinstance(control, dict) or control.get("checked") or control.get("newsletter"):
            continue
        if (str(control.get("type") or "") == "checkbox" or control.get("role") == "checkbox") and TERMS_BOX.search(
            f"{control.get('label') or ''} {control.get('text') or ''} {control.get('option') or ''}"
        ):
            return scanned_name(control)[:40] or "terms"
    return ""


def _after_forward_or_tick(
    step: int, decision: NextAction, observed: Observation, context: dict[str, Any], history: list[str]
) -> None:
    """A forward press that did nothing ('CONTINUE', same page) is remembered for this page, with a note on an unticked
    terms box when there is one; once a terms box is then ticked, the model is sent back to that button. A run ticked
    'tac' after two CONTINUE presses had done nothing, and then never pressed CONTINUE again."""
    if not history or not history[-1].startswith(f"step {step}:") or not CLICK_VERB.search(decision.instruction or ""):
        return
    line, name = history[-1], clicked_name(decision.instruction or "", decision.target)
    page = stable_url(observed.url)
    if NO_VISIBLE_EFFECT in line and STEP_FORWARD.search(name):
        context["forward_unanswered"] = (page, name[:40])
        if box := _unticked_terms(observed):
            history[-1] = f"{line}.{UNTICKED_HINT.format(box=box, name=name[:40])}"
        return
    waiting = context.get("forward_unanswered")
    ticked = TERMS_BOX.search(f"{decision.instruction} {getattr(decision.target, 'description', '') or ''}")
    if waiting and waiting[0] == page and ticked and "-> ok" in line:
        context.pop("forward_unanswered")
        history.append(f"step {step}: {TICKED_NOW.format(box=name[:40], name=waiting[1])}")


BACK_TO_PRODUCT = (
    "the cart says it is empty, so the add to cart did not work: went back to the product page. Choose every option "
    "it still needs (size, colour...), then add it to the cart again"
)
REMOVED_PRODUCT = (
    "the cart is empty because the item was removed (it could not be delivered): do not add {product} again; go back "
    "to the product list or search, open a DIFFERENT product and add that one to the cart"
)
REMOVED_RECENTLY = re.compile(r"^step \d+: .*\b(?:remove|delete)\b.*-> ok", re.IGNORECASE)


def _removed_on_purpose(history: list[str]) -> bool:
    """The run itself removed the bag item in one of its last few steps (an item that could not be delivered)."""
    return any(REMOVED_RECENTLY.search(line) for line in history[-3:])


async def _back_to_product(
    page: Any, step: int, context: dict[str, Any], follow: AddressFollowUp, history: list[str]
) -> bool:
    """After an add to cart that did not take (Myer opened "Your Bag is empty" and the run tried to close it): go back
    to the last product page, at most twice per product, instead of closing the panel or checking out an empty bag.
    True if it went back (this step's action). When the run itself just removed the item (it could not be delivered),
    it does not go back: the model is told to pick a different product. On the product page itself the panel is left to the model, which the
    decision prompt tells what happened."""
    tracker: StageTracker | None = context.get("stages")
    product = tracker.product_url if tracker is not None else ""
    if not product:
        return False
    url = await _url(page)
    if url == product or not cart_is_empty(await scan_dom(page), url):
        return False
    if _removed_on_purpose(history):
        if follow.allow("removed_product", product):
            history.append(f"step {step}: {REMOVED_PRODUCT.format(product=product)}")
        return False
    if not follow.allow("back_to_product", product):
        return False
    log.info("Step %d: the cart is empty; back to the product page %s", step + 1, product)
    await page.goto(product)
    await _arrive(page, context.get("hints") or {}, bool(context.get("headless")))
    history.append(f"step {step}: {BACK_TO_PRODUCT}")
    return True


RETRY_WORDING = re.compile(
    r"refresh\s+(?:the\s+page\s+)?to\s+try\s+again|please\s+(?:refresh|retry|try\s+again)"
    r"|went\s+wrong,?\s+please\s+(?:retry|try\s+again)|something\s+went\s+wrong|try\s+again\s+later",
    re.IGNORECASE,
)
RELOADED = (
    "the page said '{said}': reloaded it once. Choose the product's options again (size, colour) and try the same "
    "button once more before anything else"
)


def retry_message(dom: dict[str, Any]) -> str:
    """The page's own request to refresh or retry (the scan's `retry_message`, or a page message), '' if none."""
    for text in (str(dom.get("retry_message") or ""), *(str(e) for e in dom.get("page_errors") or [])):
        if RETRY_WORDING.search(text):
            return " ".join(text.split())
    return ""


RELOADABLE_STAGES = frozenset({"browse", "product"})


def reloadable(dom: dict[str, Any], url: str) -> bool:
    """A browse or product page, which a reload loses nothing on; not a cart or any checkout page."""
    return page_stage(dom, url) in RELOADABLE_STAGES and not on_checkout_page(dom, url)


def retry_as_page_error(dom: dict[str, Any], url: str) -> None:
    """A page that asks to retry and is not reloaded (a checkout, a cart): its request joins the page messages the
    model reads, with the forward button to press again when the page has one."""
    said = retry_message(dom)
    errors = [str(e) for e in dom.get("page_errors") or []]
    if said and not reloadable(dom, url) and not any(said in " ".join(e.split()) for e in errors):
        forward = forward_name(Observation(dom=dom, url=url))
        line = f"{said} (the page asked to retry: press '{forward}' again)" if forward else said
        dom["page_errors"] = [*errors, line]


RETRY_FORWARD_WAIT_S = 3.0
RETRIED_FORWARD = "the page said '{said}': pressed '{name}' again (no model call)"


async def _retry_forward(
    page: Any, step: int, context: dict[str, Any], follow: AddressFollowUp, history: list[str]
) -> bool:
    """On a retail checkout page that asks to retry ('Something went wrong, please retry') right after a forward
    button was pressed, press that button once more, after a short wait, without asking the model: the model pressed
    Cancel, then Change, and reported no way forward. Once per page. True if it did (this step's action)."""
    if context.get("archetype") not in RETAIL_ARCHETYPES:
        return False
    labels = QUOTED_LABEL.findall(str(context.get("last_instruction") or ""))
    if not labels or not FORWARD_BUTTON.match(labels[0]) or not CLICK_VERB.search(str(context.get("last_instruction"))):
        return False
    if not (said := retry_message(dom := await scan_dom(page))):
        return False
    url = await _url(page)
    if reloadable(dom, url):
        return False  # a browse or product page is reloaded instead
    wanted = " ".join(labels[0].lower().split())
    button = next((c for c in dom.get("controls") or [] if isinstance(c, dict) and not c.get("disabled")
                   and c.get("xpath") and " ".join(scanned_name(c).lower().split()) == wanted), None)  # fmt: skip
    if button is None or not follow.allow("retry_forward", stable_url(url)):
        return False
    log.info("Step %d: the page asks to retry (%r); pressing %r again", step + 1, said[:80], labels[0][:60])
    await asyncio.sleep(RETRY_FORWARD_WAIT_S)
    await safe_evaluate(page, f"{JS_CLICK_XPATH}({json.dumps(str(button['xpath']))})")
    await settle(page, 1000)
    history.append(f"step {step}: {RETRIED_FORWARD.format(said=said[:80], name=labels[0][:60])}")
    return True


async def _reload_on_retry(
    page: Any, step: int, context: dict[str, Any], follow: AddressFollowUp, history: list[str]
) -> bool:
    """On a retail order, a browse or product page that asks to refresh or retry is reloaded once (per page) before
    anything else. True if it was (this step's action). A checkout page is not reloaded: a reload there wiped the
    details already typed and the run typed them all again; the page's request reaches the model as a page message
    (`retry_as_page_error`)."""
    if context.get("archetype") not in RETAIL_ARCHETYPES:
        return False
    if not (said := retry_message(dom := await scan_dom(page))):
        return False
    url = await _url(page)
    if not reloadable(dom, url) or not follow.allow("reload_retry", url):
        return False
    log.info("Step %d: the page asks to retry (%r); reloading it once", step + 1, said[:80])
    await page.goto(url)
    await _arrive(page, context.get("hints") or {}, bool(context.get("headless")))
    history.append(f"step {step}: {RELOADED.format(said=said[:80])}")
    return True


TO_CART_AFTER_ADD = (
    "the page says the item is in the bag ('{said}') and shows no way to it: opened the cart page ({href}). Go on to "
    "checkout from there; do not add the item again"
)


async def _to_cart_after_add(
    page: Any, step: int, context: dict[str, Any], follow: AddressFollowUp, history: list[str]
) -> bool:
    """On a retail order, once the item is in and the page lists no way to the bag (a greyed-out add button over
    'You already have the maximum quantity of this item in your bag'; the run opened quick views for 24 steps), or the
    way it lists did nothing or was refused as off-screen or covered (a mini-cart drawer that closed): open the cart,
    once per page. By the page's cart link's address; with none, by clicking the header's cart control (a <span> with
    no href). True if it did (this step's action)."""
    if context.get("archetype") not in RETAIL_ARCHETYPES:
        return False
    dom = await scan_dom(page)
    url = await _url(page)
    adds = context.get("cart_adds")
    if isinstance(adds, CartAdds) and adds.nudges >= NUDGES_BEFORE_CART:
        return await _open_cart_after_nudges(page, step, dom, url, adds, context, history)
    said = added_to_cart(dom) or ("the header's cart count went up" if isinstance(adds, CartAdds) and adds.url else "")
    if not said:
        context.pop("cart_seen_after_add", None)  # the bag is empty again: a new add starts afresh
        return False
    if CART_PATH.search(urlparse(url).path) or on_checkout_page(dom, url):
        # The cart (or a checkout step) was reached after the add: from here on the run is past the bag, and this
        # move never pulls it back (a checkout step at an address with no 'checkout' in it was sent back 12 times).
        context["cart_seen_after_add"] = True
        return False
    if context.get("cart_seen_after_add") or _undone_twice(history):
        return False
    ways = [c for c in dom.get("controls") or [] if isinstance(c, dict) and is_cart_way(c) and usable(c)]
    if dom.get("overlay"):
        # A quick-view panel says 'Added to bag' over the page: a way outside it (the header's) is covered.
        ways = [c for c in ways if c.get("in_dialog") or c.get("in_popup")]
    if ways and not cart_way_failed(history):
        return False
    href = str(dom.get("cart_href") or "")
    control = header_cart(dom) if not href or href == url else None
    if not (href and href != url) and control is None:
        return False
    if not follow.allow("cart_after_add", stable_url(url)):
        return False
    if href and href != url:
        log.info("Step %d: the item is in the bag and no way to it worked; opening %s", step + 1, href)
        await page.goto(href)
    else:
        name = scanned_name(control or {})
        log.info("Step %d: the item is in the bag; clicking the header's %r", step + 1, name[:60])
        clicked = await safe_evaluate(page, f"{JS_CLICK_XPATH}({json.dumps(str((control or {}).get('xpath') or ''))})")
        if clicked is False:  # the script ran and found nothing (None: the click navigated mid-script)
            log.info("  The header's %r was not found; not opening the cart this way", name[:60])
            return False
        href = f"the header's '{name[:40]}'"
    await _arrive(page, context.get("hints") or {}, bool(context.get("headless")))
    history.append(f"step {step}: {TO_CART_AFTER_ADD.format(said=said[:60], href=href)}")
    return True


CART_AFTER_NUDGES = (
    "adding was refused {n} times off the checkout with the item in the bag: opened the cart ({href}, no model call). "
    "Go on to checkout from there"
)


async def _open_cart_after_nudges(
    page: Any, step: int, dom: dict[str, Any], url: str, adds: CartAdds, context: dict[str, Any], history: list[str]
) -> bool:
    """After `NUDGES_BEFORE_CART` adds refused off the checkout (the item is in the bag), open the cart: close a
    covering pop-up first, then the page's cart link, the cart address seen earlier, or the header's cart control."""
    n, adds.nudges = adds.nudges, 0
    closes = [c for c in dom.get("cover_closes") or [] if isinstance(c, dict) and c.get("xpath")]
    if dom.get("overlay") and closes:
        await safe_evaluate(page, f"{JS_CLICK_XPATH}({json.dumps(str(closes[0]['xpath']))})")
        await settle(page, 500)
    href = str(dom.get("cart_href") or "") or adds.cart_url
    control = header_cart(dom)
    if href and href != url:
        log.info("Step %d: adds refused %d times off the checkout; opening the cart %s", step + 1, n, href)
        await page.goto(href)
    elif control is not None:
        log.info("Step %d: adds refused %d times off the checkout; clicking the header's cart", step + 1, n)
        await safe_evaluate(page, f"{JS_CLICK_XPATH}({json.dumps(str(control.get('xpath') or ''))})")
        href = f"the header's '{scanned_name(control)[:40]}'"
    else:
        return False
    await _arrive(page, context.get("hints") or {}, bool(context.get("headless")))
    history.append(f"step {step}: {CART_AFTER_NUDGES.format(n=n, href=href)}")
    return True


def _undone_twice(history: list[str]) -> bool:
    """This move already ran twice in the last four steps, each time after the model had moved on: opening the cart
    again would undo the model's step a third time, so the next step is left to the model."""
    marker = "shows no way to it: opened the cart page"
    return sum(marker in line for line in history[-4:]) >= 2


# A history line for a click on a way to the bag that did nothing, or was refused as off-screen or covered.
CART_WAY_FAILED = re.compile(
    r"(?:cart|bag|basket|trolley|check\s?out).*(?:no\s+(?:visible\s+)?effect|refused.*(?:off-?screen|covered))",
    re.IGNORECASE,
)
JS_CLICK_XPATH = r"""(xpath => {
    const el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
    if (!el) return false;
    el.click();
    return true;
})"""


# The page's way on: a checkout or continue button. When the pop-up covers it, the pop-up is closed first even if
# other elements (a header link) can still be clicked.
FORWARD_BUTTON = re.compile(
    r"^\W*(?:(?:proceed|continue|go)\s+to\s+)?(?:secure\s+)?(?:check\s*-?\s*out|continue|next|proceed)\b", re.IGNORECASE
)


async def _dismiss_cover(
    page: Any, step: int, elements: Observation, context: dict[str, Any], history: list[str]
) -> bool:
    """When every usable listed element is covered by the same pop-up, or is one of that pop-up's own controls (or
    the page's checkout / continue button is under it), and the
    pop-up's close is known (a notification prompt or cookie notice over the whole page, never part of the purchase),
    click that close once per page and pop-up, without asking the model. True if it did (this step's action)."""
    closes = [c for c in elements.dom.get("cover_closes") or [] if isinstance(c, dict) and c.get("xpath")]
    if not closes or not elements.actions:
        return False
    close = closes[0]
    cover, box = str(close.get("cover") or ""), str(close.get("box") or "")
    covered, forward_covered, usable = 0, False, False
    for index, action in enumerate(elements.actions):
        xpath = str(getattr(action, "selector", "") or "").removeprefix("xpath=")
        if elements.blocked.get(index, "").startswith(f"covered by '{cover}'"):
            covered += 1
            names = QUOTED_LABEL.findall(str(getattr(action, "description", "") or ""))
            forward_covered = forward_covered or bool(names and FORWARD_BUTTON.match(names[0]))
        elif index in elements.blocked or (box and (xpath == box or xpath.startswith(f"{box}/"))) or xpath == close["xpath"]:
            continue  # hidden or off-screen (not usable), or the pop-up's own control
        else:
            usable = True
    forced = bool(context.pop("force_cover_close", False))  # the model reported the pop-up as a block
    if usable and not forward_covered and not forced:
        return False  # something on the page is usable and the way on is not covered: the model decides
    done: set[str] = context.setdefault("covers_dismissed", set())
    key = f"{stable_url(elements.url)}|{cover}"
    if (not covered and not forced) or key in done:
        return False
    done.add(key)
    log.info("Step %d: the page is covered by %r; clicking its %r first", step + 1, cover[:40], close["name"])
    await safe_evaluate(page, f"{JS_CLICK_XPATH}({json.dumps(str(close['xpath']))})")
    await settle(page, 1000)
    history.append(f"step {step}: the page was covered by the pop-up '{cover[:40]}': closed it with its "
                   f"'{close['name']}' (no model call)")  # fmt: skip
    return True


def cart_way_failed(history: list[str]) -> bool:
    """One of the last three steps clicked a way to the bag that did nothing or was refused as off-screen / covered."""
    return any(CART_WAY_FAILED.search(line) for line in history[-3:])


TO_CHECKOUT_FROM_CART = (
    "the cart page shows no checkout button that can be used, but links to its checkout: opened it ({href}). Go on "
    "from there as a guest"
)


async def _to_checkout_from_cart(
    page: Any, step: int, context: dict[str, Any], follow: AddressFollowUp, history: list[str]
) -> bool:
    """On a retail order's cart page that lists no usable checkout control but links to its checkout (a 'Checkout'
    kept hidden; the bag drawer's copy did nothing, and the run re-added the item until the token cap), open the
    checkout by its address, once per cart page. True if it did (this step's action)."""
    if context.get("archetype") not in RETAIL_ARCHETYPES:
        return False
    url = await _url(page)
    href = checkout_fallback_href(await scan_dom(page), url)
    done: set[str] = context.setdefault("checkout_from_cart", set())
    if href is None or url in done:
        return False
    done.add(url)
    log.info("Step %d: the cart shows no usable checkout button; opening %s", step + 1, href)
    await page.goto(href)
    await _arrive(page, context.get("hints") or {}, bool(context.get("headless")))
    history.append(f"step {step}: {TO_CHECKOUT_FROM_CART.format(href=href)}")
    return True


BACK_TO_CHECKOUT = (
    "the last click left the checkout for '{heading}', a terms / privacy / help page that does not move the order on: "
    "went back to the checkout. Never click Terms & Conditions, Privacy or help links; press the step's own button"
)


async def _back_to_checkout(
    page: Any, step: int, context: dict[str, Any], follow: AddressFollowUp, history: list[str]
) -> bool:
    """After a click that left the checkout for a terms, privacy or help page (Bunnings: a click beside 'Continue to
    checkout' opened the Terms and Conditions of Sale, and nothing brought the run back): go back to the last checkout
    page, at most twice per checkout page. True if it went back (this step's action)."""
    tracker: StageTracker | None = context.get("stages")
    checkout = tracker.checkout_url if tracker is not None else ""
    if not checkout:
        return False
    url = await _url(page)
    if not url or url == checkout:
        return False
    dom = await scan_dom(page)
    if not is_aside(dom, url) or not follow.allow("back_to_checkout", checkout):
        return False
    heading = next((str(h) for h in dom.get("headings") or [] if str(h).strip()), "") or urlparse(url).path
    log.info("Step %d: %s is not part of the checkout; back to %s", step + 1, url, checkout)
    # Back first: it keeps the checkout step the run was on; the checkout's address can reopen it at its first step.
    try:
        await page.go_back()
    except Exception as error:  # noqa: BLE001 - no history entry: the checkout's address instead
        log.debug("  Back failed (%r)", error)
    back = await _url(page)
    if not back or back == url or is_aside(await scan_dom(page), back):
        await page.goto(checkout)
    await _arrive(page, context.get("hints") or {}, bool(context.get("headless")))
    history.append(f"step {step}: {BACK_TO_CHECKOUT.format(heading=heading[:60])}")
    return True


async def _page_move(
    page: Any, step: int, context: dict[str, Any], follow: AddressFollowUp, history: list[str]
) -> bool:
    """The first of these that applies, as this step's action: back to the product after an add that did not take, to
    the cart once the item is in and no way to it is shown, a reload when the page asks for a retry, back to the
    checkout after an aside page."""
    for move in (_back_to_product, _to_cart_after_add, _to_checkout_from_cart, _reload_on_retry, _retry_forward,
                 _back_to_checkout):
        if await move(page, step, context, follow, history):
            return True
    return False


async def _before_decision(
    stagehand: Any,
    page: Any,
    step: int,
    context: dict[str, Any],
    entry: EntryClassification,
    follow: AddressFollowUp,
    history: list[str],
) -> tuple[bool, dict[str, Any] | None]:
    """What a step does before observing: get past a late Microsoft sign-in bounce; go back to the product page after
    an add to cart that did not take, or to the checkout after a click that opened a terms / privacy / help page;
    else click a pending address suggestion or a 'Yes, use this address' confirmation as this step. Returns (acted,
    terminal result or None). First of all, the run guard may end the run (broken model plumbing, token budget)."""
    if (stop := await _guard_stop(stagehand, page, step, context, entry, history)) is not None:
        return False, stop
    if (code := await _code_step(page, step, context, entry, history)) is not None:
        return code
    if (failed := await _browser_error_page(page, step, context, entry, history)) is not None:
        return failed
    try:  # a bot check that came up without a navigation (a click that swapped the page in place)
        await wait_out_bot_check(page, bool(context.get("headless")))
    except LoginWallBlocked as blocked:
        await snapshot(page, context, f"step-{step + 1:02d}_blocked")
        return False, _done("BLOCKED", step, await _url(page), reason=str(blocked), history=history, entry=entry)
    site_url = str((context.get("hints") or {}).get("site_url") or "")
    # A late SSO bounce (e.g. a session that expired mid-run); not the site's own Microsoft-account sign-in.
    if is_microsoft_login(url := await _url(page)) and not is_site_sign_in(url, site_url):
        try:
            await clear_microsoft_login(page, context.get("hints") or {}, bool(context.get("headless")))
        except LoginWallBlocked as blocked:
            await snapshot(page, context, f"step-{step + 1:02d}_blocked")
            return False, _done("BLOCKED", step, await _url(page), reason=str(blocked), history=history, entry=entry)
        except BrowserGone as gone:
            return False, browser_closed(step, gone, url, history, entry)
    try:
        if await _page_move(page, step, context, follow, history):
            return True, None
    except LoginWallBlocked as blocked:
        return False, _done("BLOCKED", step, await _url(page), reason=str(blocked), history=history, entry=entry)
    except BrowserGone as gone:
        return False, browser_closed(step, gone, url, history, entry)
    return await _address_step(stagehand, page, step, context, entry, follow, history)


BROWSER_ERROR_PAGE = "chrome-error://"
ERROR_PAGE_BACK = (
    "the last action led to the browser's own error page ('{said}'): the page could not be loaded. Went back to "
    "{url}. If the same link fails again the run ends; try another way forward (the cart page, the header's cart link)"
)
JS_ERROR_PAGE_TEXT = "(() => [document.title, (document.body ? document.body.innerText : '').slice(0, 200)].join(' | '))()"


async def _browser_error_page(
    page: Any, step: int, context: dict[str, Any], entry: EntryClassification, history: list[str]
) -> tuple[bool, dict[str, Any] | None] | None:
    """The browser's own error page (chrome-error://: a 404 or network error with nothing on it but 'Reload'): go
    back once to the last page that loaded, as this step; the second time, end the run as an infra ERROR. The model
    pressed Reload there for 19 steps, three of them 90 s timeouts. None on any other page (and that page is
    remembered as the one to go back to)."""
    url = await _url(page)
    if not url.startswith(BROWSER_ERROR_PAGE):
        if url:
            context["last_loaded_url"] = url
        return None
    said = " ".join(str(await safe_evaluate(page, JS_ERROR_PAGE_TEXT, default="") or "").split())[:160]
    back = str(context.get("last_loaded_url") or "")
    await snapshot(page, context, f"step-{step + 1:02d}_error-page")
    if back and not context.get("error_page_back"):
        context["error_page_back"] = True
        log.warning("Step %d: the browser showed its own error page (%s); back to %s", step + 1, said[:80], back)
        await page.goto(back)
        await _arrive(page, context.get("hints") or {}, bool(context.get("headless")))
        history.append(f"step {step}: {ERROR_PAGE_BACK.format(said=said[:80], url=back)}")
        return True, None
    return False, _done("ERROR", step, url, error=f"the browser could not load the page: {said}",
                        failure_stage="infra", history=history, entry=entry)  # fmt: skip


async def _code_step(
    page: Any, step: int, context: dict[str, Any], entry: EntryClassification, history: list[str]
) -> tuple[bool, dict[str, Any] | None] | None:
    """A page asking for a one-time code (verification.py): the operator enters it (headed) and the step is spent
    waiting, or the run ends BLOCKED. None when the page asks for no code."""
    if not (prompt := await code_requested(page)):
        return None
    try:
        await wait_for_code(page, prompt, context, str(context.get("start_url") or await _url(page)))
    except LoginWallBlocked as blocked:
        await snapshot(page, context, f"step-{step + 1:02d}_blocked")
        return False, _done("BLOCKED", step, await _url(page), reason=str(blocked), history=history, entry=entry)
    history.append(f"step {step}: the site asked for a one-time code; the operator entered it")
    return True, None


async def _start(stagehand: Any, page: Any, start_url: str, context: dict[str, Any]) -> dict[str, Any] | None:
    """Open the start page and get past any sign-in bounce or queue. A terminal result if that fails, else None."""
    await _open_start_page(stagehand, page, start_url, context)
    try:
        await _arrive(page, context.get("hints") or {}, bool(context.get("headless")))
    except LoginWallBlocked as blocked:
        await snapshot(page, context, "step-00_blocked")
        return _done("BLOCKED", 0, await _url(page), reason=str(blocked))
    except BrowserGone as gone:
        return browser_closed(0, gone, start_url, [])
    return None


FINAL_HTML_TIMEOUT_S = 10.0


async def save_final_html(page: Any, context: dict[str, Any]) -> None:
    """Write the page's DOM as <screenshot_dir>/final.html, so a stuck page can become a test fixture without
    visiting the site again. Best effort: a closed browser or a slow page only skips it."""
    directory: Path | None = context.get("screenshot_dir")
    if directory is None:
        return
    try:
        html = await asyncio.wait_for(page.evaluate("document.documentElement.outerHTML"), FINAL_HTML_TIMEOUT_S)
        if isinstance(html, str) and html:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "final.html").write_text(html, encoding="utf-8")
            log.debug("  Saved the final DOM: %s", directory / "final.html")
    except Exception as error:  # noqa: BLE001 - a debugging aid only
        log.debug("  Could not save the final DOM: %s", repr(error)[:160])


async def _address_check(page: Any, context: dict[str, Any], result: dict[str, Any]) -> None:
    """At DONE: when the payment step shows an address ending ('SA 5085') and none with the delivery address's postcode,
    the order may go elsewhere: `address_mismatch` warns, the result stays DONE."""
    text = await safe_evaluate(page, "document.body ? document.body.innerText : ''", default="")
    if shown := other_addresses(str(text or ""), context.get("persona") or {}):
        log.warning("  The payment step shows %s, not the delivery address's postcode", ", ".join(shown))
        result["address_mismatch"] = True
        result["addresses_shown"] = shown


async def reach_checkout(stagehand: Any, page: Any, start_url: str, context: dict[str, Any]) -> dict[str, Any]:
    """Navigate from `start_url` to the payment wall and stop there. Returns the terminal status dictionary, with a
    `failure_stage` (the furthest funnel stage reached, or 'infra') when it is not DONE. A run that does not end DONE
    also leaves final.html (and final.jpg) beside the screenshots; one that ends with a closed browser says how it
    closed (`close_cause`)."""
    tracker = context.setdefault("stages", StageTracker())
    context["start_url"] = start_url
    result = await _walk(stagehand, page, start_url, context)
    if (gate := _gate(context)) is not None:
        result.update(gate.report())
    if context.get("step_images"):
        result["step_images"] = context["step_images"]
    if context.get("start_page_retried"):
        result["start_page_retried"] = True
    if result.get("status") == "DONE":
        tracker.see("payment_gate")
        await _address_check(page, context, result)
        return result
    result["failure_stage"] = tracker.failure_stage(result)
    if result.get("reason") == "browser closed":
        result["close_cause"] = await browser_close_cause(stagehand)
        log.info("  Browser close cause: %s", result["close_cause"])
    else:
        if not (context.get("screenshot_dir") and (context["screenshot_dir"] / "final.jpg").exists()):
            await snapshot(page, context, "final")
        await save_final_html(page, context)
    log.info("  Failure stage: %s", result["failure_stage"])
    return result


async def _revalidate_stale(page: Any, dom: dict[str, Any], context: dict[str, Any]) -> bool:
    """Once per field: a field marked invalid that already holds the shopper's own detail (the test email) is focused
    and left again, so the page checks it once more. A run retyped such an email three times, then left the step,
    with 'Continue to Payment' first in the list. True if any field was."""
    done: set[str] = context.setdefault("revalidated", set())
    persona = context.get("persona") or {}
    xpaths = [str(c.get("xpath")) for c in dom.get("controls") or []
              if isinstance(c, dict) and c.get("xpath") and stale_error(c, persona)]  # fmt: skip
    if not xpaths:
        return False
    touched, url = False, stable_url(await _url(page))
    for xpath in xpaths:
        if f"{url}|{xpath}" in done:
            continue
        done.add(f"{url}|{xpath}")
        if await safe_evaluate(page, f"{JS_REVALIDATE}({json.dumps(xpath)})", default=False):
            log.info("  A field marked invalid holds the shopper's own detail; focused and left it to re-check")
            touched = True
    if touched:
        await asyncio.sleep(BLUR_SETTLE_S)
    return touched


def drop_actions(observed: Observation, xpaths: set[str]) -> None:
    """Take the actions on these xpaths out of the list, keeping each other action's flags on its new index."""
    kept = [i for i, a in enumerate(observed.actions)
            if str(getattr(a, "selector", "") or "").removeprefix("xpath=") not in xpaths]  # fmt: skip
    if len(kept) == len(observed.actions):
        return
    new = {old: index for index, old in enumerate(kept)}
    observed.actions = [observed.actions[i] for i in kept]
    observed.unavailable = {new[i]: r for i, r in observed.unavailable.items() if i in new}
    observed.blocked = {new[i]: r for i, r in observed.blocked.items() if i in new}
    observed.twins = {new[i]: x for i, x in observed.twins.items() if i in new}


# A step after which an order summary re-renders (the delivery fee is worked out again): an address confirmation,
# a delivery method or address change.
CHANGES_SUMMARY = re.compile(
    r"confirm|address|deliver|shipping|postcode|suburb|use\s+this|%street_address%|%address%", re.IGNORECASE
)
FORWARD_WAIT_S = 3.0
JS_FORWARD_SHOWN = r"""(name => {
    const clean = t => (t || '').replace(/\s+/g, ' ').trim().toLowerCase();
    return Array.from(document.querySelectorAll('button, a, [role="button"], input[type="submit"]')).some(el => {
        const r = el.getBoundingClientRect(), s = getComputedStyle(el);
        return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'
            && clean(el.innerText || el.value || el.getAttribute('aria-label')) === name;
    });
})"""


def forward_name(observed: Observation) -> str:
    """The page's primary forward button (Continue / Checkout / Next / Proceed, outside the header and footer), by
    its scanned name, or ''."""
    for control in observed.controls:
        if not isinstance(control, dict) or control.get("region") or control.get("disabled"):
            continue
        if control.get("tag") in ("button", "a") or control.get("role") == "button" or control.get("type") == "submit":
            name = " ".join(scanned_name(control).split())
            if name and len(name) <= 60 and FORWARD_BUTTON.match(name):
                return name
    return ""


async def _forward_back(
    page: Any, elements: Observation, context: dict[str, Any], observe: Callable[[], Awaitable[Observation]]
) -> Observation:
    """After an address confirmation or a delivery change, the page's forward button listed on the previous scan of
    the same page can be gone for a moment while the order summary re-renders (the run then opened the order line's
    product link). Wait up to `FORWARD_WAIT_S` for it to come back, and scan again."""
    key = stable_url(elements.url)
    if name := forward_name(elements):
        context["forward_button"] = (key, name)
        return elements
    before = context.get("forward_button")
    if not before or before[0] != key or not CHANGES_SUMMARY.search(str(context.get("last_instruction") or "")):
        return elements
    started = time.monotonic()
    while time.monotonic() - started < FORWARD_WAIT_S:
        await asyncio.sleep(0.3)
        if await safe_evaluate(page, f"{JS_FORWARD_SHOWN}({json.dumps(before[1].lower())})", default=False):
            log.info("  waited %.1fs for '%s' to return", time.monotonic() - started, before[1][:60])
            return await observe()
    log.info("  '%s' did not return within %.0fs", before[1][:60], FORWARD_WAIT_S)
    return elements


def drop_store_finders(observed: Observation) -> None:
    """On a retail order, a click-and-collect store finder's box (found by the scan), or a text field whose only name
    is a numbered section heading ('2. DELIVERY & COLLECTION'), is neither listed nor counted as an empty field: a run
    sent to fill such a box never pressed CONTINUE again."""
    xpaths = set()
    for control in observed.dom.get("controls") or []:
        if not isinstance(control, dict) or control.get("tag") not in ("input", "textarea"):
            continue
        # By its label, and by the name it is listed under: a styled box's name can come from its text alone (the
        # words of the block it sits in), with no label, and was listed as '2. DELIVERY & COLLECTION' (Phase 6 #7).
        names = [n for n in (address_label(control), scanned_name(control)) if n]
        heading = any(NUMBERED_HEADING.match(n) for n in names) and not str(control.get("value") or "").strip()
        if control.get("store_finder") or heading:
            control["not_a_field"] = True
            xpaths.add(str(control.get("xpath") or ""))
    drop_actions(observed, xpaths - {""})


def _note(action: Any, note: str) -> None:
    text = str(action.description)
    if note not in text:
        action.description = f"{text[:-1]}, {note})" if text.endswith(")") else f"{text} ({note})"


def mark_address_fields(observed: Observation, persona: dict[str, str]) -> None:
    """Note on each listed field the page filled in against the delivery address ('State VIC' for an ACT address):
    "(…, the delivery address's is ACT, not 'VIC': change it)" (the model left such a box alone for 30 steps); and on
    the open suggestion that is the delivery address, "matches the delivery address: pick this one" (a run left the
    list open, and its click on Continue picked another street's suggestion)."""
    notes = {f"xpath={c.get('xpath')}": conflict_note(value, wanted)
             for c, value, wanted in address_conflicts(observed.dom.get("controls") or [], persona)}  # fmt: skip
    for control in observed.dom.get("controls") or []:
        if isinstance(control, dict) and control.get("role") == "option" and matches_address(
            str(control.get("text") or control.get("label") or ""), persona
        ):
            notes[f"xpath={control.get('xpath')}"] = SUGGESTION_MATCH
    for action in observed.actions:
        if (note := notes.get(str(getattr(action, "selector", "") or ""))) is not None:
            _note(action, note)


async def _observe(
    stagehand: Any, page: Any, entry: EntryClassification, context: dict[str, Any], timeout: int
) -> Observation:
    """Observe the page with the archetype's instruction, and note where the run is in the funnel."""
    await wait_for_panel(page)  # a cart drawer still 'Updating cart' has no Checkout button yet
    await wait_for_loading(page)  # a checkout section still behind its spinner has no options yet
    # A store's product page gets its own observe() instruction, so one cheap DOM scan (no model call) first.
    page_scan = await scan_dom(page) if entry.archetype == SiteArchetype.CATALOG_RETAIL else None
    if page_scan is not None and await _revalidate_stale(page, page_scan, context):
        page_scan = await scan_dom(page)
    instruction = observe_instruction(entry.archetype, page_scan)
    frame_pages: set[str] = context.setdefault("frame_pages", set())
    async def observe() -> Observation:
        return await cdp_observe(
            stagehand, page, instruction=instruction, from_dom=bool(context.get("observe_from_dom")), timeout=timeout,
            frame_page=bool(frame_pages) and bare_url(await _url(page)) in frame_pages,
        )  # fmt: skip

    elements = await _forward_back(page, await observe(), context, observe)
    if frame_holds_page(elements.dom):
        # Sticky for this page: the frame's next step can render a few controls at a time (5 of a shipping form), and
        # a list of the header and footer around it made the model declare the page blocked.
        frame_pages.add(bare_url(elements.url))
    tracker: StageTracker = context["stages"]
    tracker.see(page_stage(elements.dom, elements.url), elements.url)
    if entry.archetype in RETAIL_ARCHETYPES:
        retry_as_page_error(elements.dom, elements.url)
        undeliverable: Undeliverable = context.setdefault("undeliverable", Undeliverable())
        undeliverable.see(elements.dom, elements.url, tracker.product_url)
        context.setdefault("age_restricted", AgeRestricted()).see(elements.dom, elements.url)
        adds: CartAdds = context.setdefault("cart_adds", CartAdds())
        adds.see(elements.dom, elements.url, tracker.product_url)
        context["store_picker_for_stock"] = store_picker_for_stock(elements, context)
        context.setdefault("typed_fields", TypedFields()).see(elements)
        mark_address_fields(elements, context.get("persona") or {})
        drop_store_finders(elements)
    profile = entry.profile
    hint = profile.fallback(tracker.current, tracker.steps_in_current) if profile is not None else ""
    if hint and not context.get("stage_hint"):
        log.info("  Stage budget: %d steps in %s; %s", tracker.steps_in_current, tracker.current, hint[:80])
    context["stage_hint"] = hint
    if context.get("address_pending") and elements.url != context.get("address_pending_url"):
        context["address_pending"] = False  # a new page: the lookup was finished, or is not this page's
    return elements


async def _guard_stop(stagehand: Any, page: Any, step: int, context: dict[str, Any], entry: EntryClassification,
                      history: list[str]) -> dict[str, Any] | None:  # fmt: skip
    """The run guard's verdict before a step (run_guard.py): ERROR when the model plumbing is broken (judged on the
    decisions so far), TOKEN_BUDGET once the run has spent MAX_RUN_TOKENS, else None."""
    guard: RunGuard = context.setdefault("guard", RunGuard(max_tokens=int(context.get("max_run_tokens") or 0)))
    llm = context.get("llm")
    if (broken := guard.plumbing_failure(llm)) is not None:
        log.error("  Model plumbing looks broken (%s); stopping", broken)
        return _done("ERROR", step, await _url(page), error=f"model plumbing: {broken}", history=history, entry=entry)
    if (spent := await guard.over_budget(stagehand, llm)) is not None:
        log.warning("  Token budget spent: %s of %s tokens; stopping", f"{spent:,}", f"{guard.max_tokens:,}")
        reason = f"{spent:,} tokens spent (cap {guard.max_tokens:,}, MAX_RUN_TOKENS)"
        return _done("TOKEN_BUDGET", step, await _url(page), reason=reason, history=history, entry=entry)
    return None


async def _after_human_check(
    page: Any, step: int, decision: NextAction, context: dict[str, Any], history: list[str]
) -> NextAction:
    """A reported block that is a human check ('Press & Hold', a CAPTCHA) the page scan did not recognise: in a headed
    run the operator gets the same wait as for a recognised bot check, and once the page changes the run goes on (the
    decision becomes a stuck step: look again). Headless, or not solved in time, the block stands."""
    if not decision.blocked_reason or not names_human_check(decision.blocked_reason) or context.get("headless"):
        return decision
    if not await wait_for_operator_check(page, decision.blocked_reason):
        return dataclasses.replace(decision, blocked_reason=f"bot check not solved in time: {decision.blocked_reason}")
    history.append(f"step {step}: the page asked for human verification; the operator completed it")
    return dataclasses.replace(decision, blocked_reason=None, stuck=True, reason="the operator passed the human check")


def _decision_end(
    decision: NextAction, step: int, url: str, history: list[str], entry: EntryClassification, confirmed_by: str = "dom"
) -> dict[str, Any] | None:
    """The run's end when the decision is one: the model stopped short of a final-purchase button that is on the page
    (DONE), or reported a genuine block (BLOCKED). None otherwise."""
    if decision.purchase_next:
        return _done("DONE", step, url, stopped_by="purchase_next", refused=decision.reason[:200], history=history,
                     entry=entry, confirmed_by=confirmed_by)  # fmt: skip
    if decision.blocked_reason:
        return _done("BLOCKED", step, url, reason=decision.blocked_reason, history=history, entry=entry)
    return None


async def _verify_block_with_strong(
    stagehand: Any, page: Any, step: int, decision: NextAction, elements: Observation,
    context: dict[str, Any], history: list[str],
) -> NextAction:
    """Ask the strong tier for a second opinion when the fast tier reports a block."""
    llm = context.get("llm")
    if not (
        isinstance(llm, HybridLLM)
        and llm.config.escalate
        and context.get("decision_tier") == "fast"
        and decision.blocked_reason
    ):
        return decision
    llm.note_escalation("verify_block")
    log.info("Step %d: fast tier reported block (%s); verifying with strong tier",
             step + 1, decision.blocked_reason[:100])  # fmt: skip
    if (
        llm.config.escalation_image
        and llm.config.strong_vision
        and not context.get("step_image")
        and (jpeg := context.get("step_jpeg") or await capture(page)) is not None
    ):
        context["step_jpeg"] = jpeg
        context["step_image"] = scaled(jpeg, float(context.get("vision_step_scale") or 1.0))
        context["step_images"] = int(context.get("step_images") or 0) + 1
    context["decision_tier"] = "strong"
    return await determine_next_step(stagehand, elements, history, context)


async def _decide(
    stagehand: Any, page: Any, step: int, elements: Observation, context: dict[str, Any],
    entry: EntryClassification, history: list[str],
) -> tuple[NextAction | None, dict[str, Any] | None]:
    """Step 2: the model's decision. Returns (decision to act on, None), (None, the run's end), or (None, None) when
    the step is spent without acting (the model was stuck, or the step needed no act())."""
    hints: dict[str, Any] = context["hints"]
    llm = context.get("llm")
    if isinstance(llm, HybridLLM) and (escalation := context.get("escalation_reason")):
        llm.note_escalation(str(escalation))
        log.info("Step %d: escalating decision to strong tier (%s)", step + 1, escalation)
    decision = await determine_next_step(stagehand, elements, history, context)
    decision = await _verify_block_with_strong(stagehand, page, step, decision, elements, context, history)
    if (challenge := challenge_as_block(decision)) is not decision:
        history.append(f"step {step}: {decision.instruction} refused: that is a bot challenge: don't touch it; the run "
                       "waits for the operator or stops")  # fmt: skip
        decision = challenge
    decision = await _after_human_check(page, step, decision, context, history)
    log.info("Step %d: %s | %s", step + 1, decision.instruction or "", decision.reason)
    context["guard"].note_decision(decision.instruction, decision.reason)
    context["last_stuck"] = decision.stuck
    await snapshot(
        page, context, f"step-{step + 1:02d}_{decision.instruction or ('stuck' if decision.stuck else 'blocked')}",
        context.get("step_jpeg"),
    )
    if (result := await _second_look(page, step, decision, elements, context, history, entry)) is not None:
        return None, result
    confirmed_by = "dom"
    if decision.purchase_next:
        vetoed, confirmed_by = await _vision_vetoes(page, context, elements, "purchase_next", step,
                                                    "the model stopped short of a final-purchase button", history)  # fmt: skip
        if vetoed:
            return None, None
    if (result := _decision_end(decision, step, elements.url, history, entry, confirmed_by)) is not None:
        return None, result
    if decision.stuck:
        # Not a CAPTCHA or sign-in wall: the model just saw no way forward. Recover as for stagnation; the step
        # budget still bounds the loop, so a truly stuck run ends as MAX_STEPS_EXCEEDED.
        history.append(f"step {step}: model saw no way forward ({decision.reason[:100]}); scrolled to recover")
        await recover_from_stagnation(page, hints)
        return None, None
    if await _wait_instead(step, decision, elements, context, history):
        return None, None
    if await _without_acting(page, step, decision, hints, history, elements, context):
        return None, None
    return decision, None


async def _walk(stagehand: Any, page: Any, start_url: str, context: dict[str, Any]) -> dict[str, Any]:
    """The control loop behind `reach_checkout`."""
    context["hints"] = context.get("hints") or {}  # one dict: site_url is set in it below
    hints: dict[str, Any] = context["hints"]
    timeout = int(context.get("llm_timeout_ms") or 90_000)
    history: list[str] = []

    if (result := await _start(stagehand, page, start_url, context)) is not None:
        return result
    hints["site_url"] = start_url  # from here on a Microsoft sign-in back to this site is its own (is_site_sign_in)

    entry = await _step_zero(stagehand, page, start_url, context)
    if context.get("vision_done_check") and context.get("llm") is not None and _gate(context) is None:
        context["payment_gate"] = PaymentGate(context["llm"], timeout_ms=timeout)
    prev_state: tuple[str, str] | None = None
    stagnation = Stagnation()
    follow = AddressFollowUp()

    for step in range(int(context["max_steps"])):
        acted, result = await _before_decision(stagehand, page, step, context, entry, follow, history)
        if result is not None:
            return result
        if acted:
            stagnation.record(history[-1] if history else "")
            prev_state = None
            continue
        context["recent_steps"] = history[-3:]
        elements = await _observe(stagehand, page, entry, context, timeout)
        await _step_image(page, elements, context, prev_state)

        # 1. Are we at checkout? If yes: done (unless the screenshot shows otherwise). A closed shop ends the run first.
        if (result := await _page_end(stagehand, page, step, elements, context, history, entry)) is not None:
            return result

        if await _dismiss_cover(page, step, elements, context, history):
            prev_state = None
            continue

        # Stagnation guard: only when BOTH the URL and the interactive-DOM hash are unchanged since the last step.
        current_state = (elements.url, compute_dom_hash(elements))
        if current_state == prev_state and await _recover(
            page, step, elements.url, stagnation, context, history, elements
        ):
            prev_state = None
            continue
        prev_state = current_state

        # 2. If no, what must we do to get there?
        decision, result = await _decide(stagehand, page, step, elements, context, entry, history)
        if result is not None:
            return result
        if decision is None:  # stuck, or a step that needed no act()
            prev_state = None
            continue

        # 3. Do (behind the hard payment safety brake).
        if (result := await _act(stagehand, page, step, decision, elements, context, entry, history)) is not None:
            return result
        stagnation.record(history[-1] if history else "")
        await _after_typing_address(page, step, decision, context, follow, history)
        await _after_typing_locality(page, step, decision, context, follow, history)
        _after_manual_click(step, decision, context, history)
        _after_forward_or_tick(step, decision, elements, context, history)

    return await _final_look(stagehand, page, context, history, entry)


CLOSED_SHOP_CONTROLS = 8  # a shop-closed notice page lists a few links (a partner store, a catalogue, a phone number)
JS_PAGE_TEXT = "(() => (document.body ? document.body.innerText : '').slice(0, 3000))()"


async def _shop_closed(
    page: Any, step: int, observed: Observation, context: dict[str, Any], history: list[str],
    entry: EntryClassification,
) -> dict[str, Any] | None:  # fmt: skip
    """BLOCKED when the site says its online shop is closed ('<Store> online is temporarily unavailable') on a page
    with no product, cart or add to cart: the site's own reason to stop. A run spent 30 steps on such a notice and
    the in-store catalogue it linked to. A home page with products and a small 'some services are unavailable'
    banner goes on."""
    dom = observed.dom
    controls = [c for c in dom.get("controls") or [] if isinstance(c, dict)]
    if len(controls) > CLOSED_SHOP_CONTROLS or product_links(dom) or any(
        CART_NAME.search(scanned_name(c)) or ADD_TO_CART.search(scanned_name(c)) for c in controls
    ):
        return None
    headings = "\n".join(str(h) for h in dom.get("headings") or [])
    text = f"{headings}\n{await safe_evaluate(page, JS_PAGE_TEXT, default='') or ''}"
    if not (said := shop_closed(text)):
        return None
    log.warning("Step %d: the site says its online shop is closed: %r", step + 1, said)
    await snapshot(page, context, f"step-{step + 1:02d}_closed")
    context["stages"].see("browse", observed.url)
    return _done("BLOCKED", step, observed.url, reason=f"site says: '{said}'", history=history, entry=entry)


async def _page_end(
    stagehand: Any, page: Any, step: int, observed: Observation, context: dict[str, Any], history: list[str],
    entry: EntryClassification,
) -> dict[str, Any] | None:  # fmt: skip
    """The run's end read from this page: the site's own 'shop closed' notice, else the payment wall."""
    if (closed := await _shop_closed(page, step, observed, context, history, entry)) is not None:
        return closed
    return await _payment_wall(stagehand, page, step, observed, context, history, entry)


async def _payment_wall(
    stagehand: Any, page: Any, step: int, elements: Observation, context: dict[str, Any], history: list[str],
    entry: EntryClassification,
) -> dict[str, Any] | None:
    """Step 1: DONE when the page's payment signals fire and the screenshot check (if on) does not veto them."""
    if not await is_at_checkout(page, elements, stagehand):
        return None
    vetoed, by = await _vision_vetoes(page, context, elements, "wall", step, "the page's payment signals fired", history)
    if vetoed:
        return None
    await snapshot(page, context, f"step-{step + 1:02d}_checkout-reached", context.get("step_jpeg"))
    return _done("DONE", step, elements.url or await _url(page), history=history, entry=entry, confirmed_by=by)


async def _final_look(
    stagehand: Any, page: Any, context: dict[str, Any], history: list[str], entry: EntryClassification
) -> dict[str, Any]:
    """The last action may itself have landed on the payment wall: one model-free look before giving up."""
    steps = int(context["max_steps"])
    final = Observation(dom=await scan_dom(page), url=await _url(page))
    await snapshot(page, context, "final")
    if await is_at_checkout(page, final, stagehand):
        vetoed, by = await _vision_vetoes(page, context, final, "final", steps,
                                          "the page's payment signals fired after the last step", history)  # fmt: skip
        if not vetoed:
            return _done("DONE", steps, final.url, history=history, entry=entry, confirmed_by=by)
        return _done("MAX_STEPS_EXCEEDED", steps, final.url, history=history, entry=entry, vision_overruled=True,
                     **_pickup_stop(context))  # fmt: skip
    return _done("MAX_STEPS_EXCEEDED", steps, final.url, history=history, entry=entry, **_pickup_stop(context))


def _pickup_stop(context: dict[str, Any]) -> dict[str, Any]:
    """For a run that ends without a delivery checkout after a payment step set to pickup was refused."""
    return {"stopped_by": "pickup_only"} if context.get("pickup_seen") else {}


BANNER_WORDS = 8  # a final-purchase phrase in a sentence longer than this is a banner's copy, not a button's name
BANNER_REFUSAL = "this is a promo banner, not the product card or a button: choose a product card or link instead"


def promo_banner_brake(brake: CheckoutReachedInterrupt, observed: Observation, context: dict[str, Any]) -> bool:
    """The brake matched a phrase inside a banner's sentence ('Get it in time for Christmas: Place your order to
    ensure your gifts arrive...') on a page with no checkout: still browsing or on a product, not a checkout page, no
    checkout form. The click is refused either way; only the run's end differs (no DONE, no screenshot check)."""
    stage = str(getattr(context.get("stages"), "current", "") or "")
    if stage not in ("browse", "product") or on_checkout_page(observed.dom, observed.url) or has_checkout_form(
        observed.dom
    ):
        return False
    text = " ".join(brake.label.split())
    if own := OWN_NAME.match(text):
        text = own.group("name")
    at = text.lower().find(brake.matched.lower())
    if at < 0:
        return False
    follows_to = text[at + len(brake.matched):].lstrip().lower().startswith("to ")
    return len(text.split()) > BANNER_WORDS or follows_to


async def _brake_end(
    page: Any, step: int, brake: CheckoutReachedInterrupt, decision: NextAction, elements: Observation,
    context: dict[str, Any], history: list[str], entry: EntryClassification,
) -> dict[str, Any] | None:
    """The safety brake refused a pay or place-order click: DONE, unless the screenshot shows this is not the payment
    step. Then the click stays refused and the run goes on (None). A phrase in a promo banner on a page that is no
    checkout is refused as a banner, with no screenshot check."""
    if promo_banner_brake(brake, elements, context):
        log.info("  The phrase sits in a promo banner on a page that is no checkout; refused, the run goes on")
        history.append(f"step {step}: {decision.instruction} refused: {BANNER_REFUSAL}")
        return None
    vetoed, by = await _vision_vetoes(page, context, elements, "safety_brake", step,
                                      f"the next click ({brake.label[:60]!r}) would pay or place the order", history)  # fmt: skip
    if vetoed:
        history.append(f"step {step}: {decision.instruction} refused: {brake.label[:60]!r} would pay or place the "
                       "order, and this is not the payment step")  # fmt: skip
        return None
    await snapshot(page, context, f"step-{step + 1:02d}_safety-brake")
    return _done("DONE", step, await _url(page), stopped_by="safety_brake", refused=brake.label[:200],
                 history=history, entry=entry, confirmed_by=by)  # fmt: skip


def _escalation_reason(
    elements: Observation, context: dict[str, Any], prev_state: tuple[str, str] | None
) -> str | None:
    """Why this step's decision should escalate to the strong tier of a `HybridLLM`, or None for a routine fast step."""
    llm = context.get("llm")
    if not isinstance(llm, HybridLLM) or not llm.config.escalate:
        return None
    if context.get("last_stuck"):
        return "stuck"
    recent = context.get("recent_steps") or ()
    last_step = str(recent[-1]) if recent else ""
    if " refused:" in last_step or "not on this page" in last_step:
        return "refused"
    if prev_state is not None and prev_state == (elements.url, compute_dom_hash(elements)):
        return "unchanged"
    if context.get("stage_hint"):
        return "stage_budget"
    frame_page = frame_holds_page(elements.dom) or bare_url(elements.url) in (context.get("frame_pages") or set())
    if frame_page:
        return "frame_page"
    if elements.dom.get("overlay"):
        return "overlay"
    return None


async def _step_image(
    page: Any, elements: Observation, context: dict[str, Any], prev_state: tuple[str, str] | None
) -> None:
    """Choose this step's hybrid tier (if any) and capture the step's screenshot (`context['step_image']`, scaled,
    and `context['step_jpeg']`, full size) when VISION_PER_STEP or a hybrid escalation asks for one."""
    context["step_image"] = context["step_jpeg"] = None
    llm = context.get("llm")
    escalation = _escalation_reason(elements, context, prev_state)
    context["escalation_reason"] = escalation
    if isinstance(llm, HybridLLM):
        context["decision_tier"] = "strong" if escalation else "fast"
    else:
        context["decision_tier"] = None
    if llm is None:
        return
    mode = per_step_mode(context.get("vision_per_step"))
    tracker = context.get("stages")
    frame_page = frame_holds_page(elements.dom) or bare_url(elements.url) in (context.get("frame_pages") or set())
    escalate_shot = (
        isinstance(llm, HybridLLM)
        and escalation is not None
        and llm.config.escalation_image
        and llm.config.strong_vision
    )
    tier_sees_images = (
        llm.tier_sees_images(context["decision_tier"]) if isinstance(llm, HybridLLM) else True
    )
    wants_vision = tier_sees_images and mode != "0" and wants_step_image(
        mode,
        overlay=bool(elements.dom.get("overlay")),
        frame_page=frame_page,
        unchanged=prev_state == (elements.url, compute_dom_hash(elements)),
        stage=str(getattr(tracker, "current", "") or ""),
        stuck=bool(context.get("last_stuck")),
    )
    if not (escalate_shot or wants_vision):
        return
    jpeg = await capture(page)
    if jpeg is None:
        return
    context["step_jpeg"] = jpeg
    context["step_image"] = scaled(jpeg, float(context.get("vision_step_scale") or 1.0))
    context["step_images"] = int(context.get("step_images") or 0) + 1


for _name in [n for n, v in list(globals().items()) if n.startswith("JS_") and isinstance(v, str)]:
    globals()[_name] = shadow_aware(globals()[_name])  # xpath lookups that reach into shadow roots
