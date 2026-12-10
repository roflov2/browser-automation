"""Browser stability, DOM-state hashing and the hard payment safety brake.

Everything that touches Stagehand's observe()/act() goes through `cdp_observe` and `cdp_act` here, so that:

* a CDP frame or session replaced mid-call (an SPA swapping views, a navigation) is retried, not fatal;
* the page is given a bounded, early-exiting chance to settle after every action;
* no click or keystroke can reach a final-purchase control: `cdp_act` checks the instruction, the model's chosen
  element and the element's live text against final-purchase keywords, and raises `CheckoutReachedInterrupt`
  instead of acting. The loop treats that as "we are at the payment wall" and stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import sys
import time
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO, Any, TypeVar, cast
from urllib.parse import unquote, urlparse

from stagehand import LLMGenerateCallback, Stagehand, local_browser

from checkout_navigator.config import SITE_HINTS_PATH, NavigatorConfig
from checkout_navigator.engine.dom_elements import MAX_ELEMENTS, dom_actions, frame_holds_page

log = logging.getLogger(__name__)

T = TypeVar("T")

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
BROWSER_ERRORS: tuple[type[Exception], ...] = (RuntimeError, TimeoutError, OSError)
NOISY_CDP_PHRASES = (
    "CDP response failed",
    "Frame with the given id was not found",
    "Cannot find context with specified id",
    "Session with given id not found",
)
# The page (or one of its frames) went away under us: a hiccup to retry, not a bug.
TRANSIENT_ERRORS = (
    *NOISY_CDP_PHRASES,
    "Execution context was destroyed",
    "Inspected target navigated or closed",
    "Target closed",
    "No frame for given id",
    "frame was detached",
    "Frame has been detached",
)
SCHEMA_REJECTED = "structuredContent"  # Stagehand's "the model's answer did not fit the schema" error
HICCUP_PAUSE_S = 1.0
MAX_HICCUP_RETRIES = 2


# The browser window or its CDP connection is gone (the user closed it, Chrome crashed): no later step can work.
BROWSER_GONE = re.compile(
    r"rpc client is closed|target (?:page, context or browser has been )?closed|browser has been closed"
    r"|cdp connection closed",
    re.IGNORECASE,
)


def is_transient(error: BaseException) -> bool:
    return any(phrase in str(error) for phrase in TRANSIENT_ERRORS)


class CheckoutReachedInterrupt(Exception):
    """The next action would pay, place or submit the order: the navigator has reached the payment wall."""

    def __init__(self, label: str, matched: str) -> None:
        super().__init__(f"refused final-purchase action {label!r} (matched {matched!r})")
        self.label = label
        self.matched = matched


class LoginWallBlocked(Exception):
    """A mandatory sign-in, CAPTCHA or bot check stands in the way and there is no guest path."""


class BrowserGone(Exception):
    """The browser or its connection closed: the run ends as ERROR ('browser closed'), never as a sign-in wall."""


class ActionRefused(Exception):
    """The chosen element is on the never-click list (sign-up, trial, loyalty...). Not a stop, just not done."""


class SelfExplainedRefusal(ActionRefused):
    """A refusal whose message is the whole correction for the model (no 'choose a different element')."""


class UnknownPlaceholder(SelfExplainedRefusal):
    """The instruction types a %name% placeholder the persona does not define: Stagehand would type it literally."""


class TargetDisabled(SelfExplainedRefusal):
    """The click names a disabled button: it cannot work until the form is finished. The navigator re-raises it with
    what blocks the form."""

    def __init__(self, name: str) -> None:
        super().__init__(f"'{name}' is disabled")
        self.name = name


class TargetNotClickable(SelfExplainedRefusal):
    """The element is covered by a popup or off-screen (a closed panel, or a carousel slide): clicking it would hit
    something else or nothing at all."""


# ---------------------------------------------------------------------------
# Hard payment safety brake
# ---------------------------------------------------------------------------
NEGATIVE_CONSTRAINT = (
    " NEVER click Pay, Place Order, Complete Purchase, Confirm & Pay, or Submit Payment, and never type into a "
    "payment card, expiry, CVV or card-holder field."
)
FINAL_PURCHASE = re.compile(
    r"\bpay\s*now\b|\bplace\s*(my\s*|your\s*)?order\b|\bcomplete\s*(my\s*|the\s*)?(purchase|order|booking|payment)\b"
    r"|\bsubmit\s*(my\s*)?(payment|order)\b|\bconfirm\s*(and|&|\+)\s*pay\b|\bpay\s*(securely|and\s*book)\b"
    # "Buy now" is deliberately absent: on product pages it is an express route TO checkout, not a payment.
    # 'Pay $42.49', but not a product card's price line, read live where negations stay: 'Don't Pay $499' (a promo)
    # braked on a listing and ended the run as DONE; nor an instalment offer ('or pay $11.25 per fortnight').
    r"|\bpurchase\s*now\b"
    r"|(?<!n't )(?<!n’t )(?<!not )\bpay\s*(?:\$|a\$|aud|usd)\s*[\d.,]++"
    r"(?!\s*(?:/|per\b|a\s+(?:week|fortnight|month)|weekly|fortnightly|monthly|x\s*\d|in\s+\d|over\b|for\s+\d"
    r"|instal|interest|today\b))"
    r"|\bconfirm\s*(the\s*)?booking\b"
    r"|\bbook\s*and\s*pay\b|\bauthori[sz]e\s*payment\b"
    # A checkout's 'CONFIRM ORDER' places it (it was clicked on a payment page), but not 'Confirm order details'.
    r"|\bconfirm\s*(?:my\s*|your\s*|the\s*)?order\b(?!\s*(?:details|summary|information|below)\b)",
    re.IGNORECASE,
)
# Fields that take payment details: never typed into.
PAYMENT_FIELD = re.compile(
    r"card\s*(number|no\b|holder)|name\s*on\s*card|\bcvv\b|\bcvc\b|\bcsc\b|security\s*code|expir(y|ation)"
    r"|\bmm\s*/\s*yy\b|cc-(number|exp|csc|name)",
    re.IGNORECASE,
)
# Wording in which the model tells us what NOT to do; stripped before the keyword check so that a
# sentence like "Click Continue (do not click Place Order)" is not mistaken for a purchase.
NEGATED_CLAUSE = re.compile(
    r"\b(never|do\s*not|don'?t|without|avoid|not|instead\s*of|rather\s*than)\b[^.;:()\n]*", re.IGNORECASE
)
# A label that declines something ("No thanks, I don't want points") is not what the never-click list targets.
DECLINE_WORDS = re.compile(
    r"^\s*(no\b|no,|no thanks|not now|decline|skip|remove|without|continue without|maybe later|remind me later"
    r"|close\b|dismiss\b|i don'?t)",
    re.IGNORECASE,
)
# An element list entry names the control first and then its surroundings: "'Remind me later' button for 'New
# marketing subscribers get $10 off...' (in the open dialog)". Only the control's own words are its action.
OWN_NAME = re.compile(r"^'(?P<name>.+?)' (?:[a-z]+ ){0,2}?(?:[a-z]+)(?= for '| \(|$)")
TYPING_METHODS = frozenset({"fill", "type", "press", "selectOptionFromDropdown"})


def final_purchase_match(text: str | None, *, strip_negations: bool = True) -> str | None:
    """The final-purchase phrase `text` asks for, if any (negated clauses ignored)."""
    if not text:
        return None
    haystack = NEGATED_CLAUSE.sub(" ", text) if strip_negations else text
    found = FINAL_PURCHASE.search(" ".join(haystack.split()))
    return found.group(0) if found else None


def never_click_match(text: str | None, pattern: re.Pattern[str] | None) -> str | None:
    """The never-click phrase in `text`, judged on the control's own name when `text` is an element list entry
    (Target: 'Remind me later' was refused for the 'subscribers' in the popup it sits in). None for a decline."""
    if text and (own := OWN_NAME.match(text)):
        text = own.group("name")
    if not text or pattern is None or DECLINE_WORDS.search(text):
        return None
    found = pattern.search(text)
    return found.group(0) if found else None


# ---------------------------------------------------------------------------
# Site hints (data, not code)
# ---------------------------------------------------------------------------
def load_site_hints(url: str, path: Path = SITE_HINTS_PATH) -> dict[str, Any]:
    """The `default` hints merged with every entry whose key is the URL's host or a parent domain of it."""
    try:
        import yaml  # noqa: PLC0415 - optional dependency
    except ImportError:
        log.warning("PyYAML is not installed; site_hints.yaml is ignored (pip install pyyaml)")
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as error:
        log.warning("Could not read %s (%s); using no site hints", path, error)
        return {}
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    merged: dict[str, Any] = dict(data.get("default") or {})
    for key, hints in data.items():
        if key == "default" or not isinstance(hints, dict):
            continue
        domain = str(key).lower().removeprefix("www.")
        if host == domain or host.endswith("." + domain):
            for name, value in hints.items():
                if name == "never_click" and merged.get(name):
                    merged[name] = f"{merged[name]}|{value}"
                else:
                    merged[name] = value
    if merged.get("never_click"):
        try:
            merged["never_click_re"] = re.compile(str(merged["never_click"]), re.IGNORECASE)
        except re.error as error:
            log.warning("never_click hint is not a valid regex (%s); ignored", error)
    return merged


# ---------------------------------------------------------------------------
# CDP noise
# ---------------------------------------------------------------------------
NOISY_LOGGERS = ("", "stagehand", "stagehand.cdp_client", "websockets")


def _is_noise(text: str) -> bool:
    return any(phrase in text for phrase in NOISY_CDP_PHRASES)


class _NoiseFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _is_noise(record.getMessage())


class _FilteredStream:
    def __init__(self, stream: IO[str]) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        kept = "".join(line for line in text.splitlines(keepends=True) if not _is_noise(line))
        if kept:
            self._stream.write(kept)
        return len(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


@contextlib.contextmanager
def cdp_noise_filtered() -> Iterator[None]:
    """Hide the harmless CDP frame/context race errors Stagehand prints while pages navigate."""
    noise = _NoiseFilter()
    stdout, stderr = sys.stdout, sys.stderr
    for name in NOISY_LOGGERS:
        logging.getLogger(name).addFilter(noise)
    sys.stdout, sys.stderr = cast(IO[str], _FilteredStream(stdout)), cast(IO[str], _FilteredStream(stderr))
    try:
        yield
    finally:
        sys.stdout, sys.stderr = stdout, stderr
        for name in NOISY_LOGGERS:
            logging.getLogger(name).removeFilter(noise)


# ---------------------------------------------------------------------------
# Environment: persistent profile, proxy, sandbox
# ---------------------------------------------------------------------------
PROFILE_LOCKS = ("SingletonLock", "SingletonCookie", "SingletonSocket")


def _lock_owner_alive(lock: Path) -> bool:
    """Chrome's SingletonLock is a symlink to '<hostname>-<pid>'. True if that process still runs on this host."""
    try:
        target = str(lock.readlink())
    except OSError:
        return False
    host, _, pid = target.rpartition("-")
    if host and host != socket.gethostname():
        return True  # another machine (a shared/network profile): never assume it is stale
    try:
        os.kill(int(pid), 0)
    except (ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def prepare_user_data_dir(path: Path) -> Path:
    """Create the persistent Chrome profile, clearing a stale lock left by a crashed run.

    A Chrome that was killed leaves SingletonLock/SingletonCookie/SingletonSocket behind and the next launch on the
    same profile fails ("profile in use"). They are removed only when the process that owns them is gone.
    """
    path = path.expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True)
    lock = path / "SingletonLock"
    if lock.is_symlink() or lock.exists():
        if _lock_owner_alive(lock):
            raise RuntimeError(
                f"The Chrome profile {path} is in use by a running browser; close it or set CHROME_PROFILE_DIR"
            )
        for name in PROFILE_LOCKS:
            with contextlib.suppress(OSError):
                (path / name).unlink()
        log.info("Removed a stale Chrome profile lock in %s", path)
    return path


def keep_loopback_off_proxy() -> None:
    """The local browser is driven over a loopback CDP socket: keep loopback out of any HTTP(S) proxy."""
    current = [h.strip() for h in (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").split(",") if h]
    merged = ",".join(dict.fromkeys([*filter(None, current), "127.0.0.1", "localhost"]))
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = merged


@contextlib.asynccontextmanager
async def open_session(config: NavigatorConfig) -> AsyncIterator[tuple[Any, Any, Any]]:
    """Launch local Chrome on the persistent profile and a Stagehand client on it. Yields (stagehand, page, llm).

    `llm` is the session's `AzureLLM` when Azure OpenAI, GovAI or Together AI is configured (the decision and Step-0 calls go to it
    directly, without Stagehand's accessibility snapshot), else None.
    """
    keep_loopback_off_proxy()
    browser_cfg = config.browser
    options: dict[str, Any] = {
        "headless": browser_cfg.headless,
        "user_data_dir": str(prepare_user_data_dir(browser_cfg.user_data_dir)),
        "viewport_width": browser_cfg.viewport[0],
        "viewport_height": browser_cfg.viewport[1],
    }
    if browser_cfg.chrome_path:
        options["executable_path"] = str(browser_cfg.chrome_path)
    if browser_cfg.chrome_args:
        options["args"] = list(browser_cfg.chrome_args)
    if browser_cfg.proxy_server:
        options["proxy_server"] = browser_cfg.proxy_server
        if browser_cfg.proxy_bypass:
            options["proxy_bypass"] = browser_cfg.proxy_bypass
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        options["chromium_sandbox"] = False  # Chrome refuses to start sandboxed as root (containers, CI)

    with cdp_noise_filtered():
        async with contextlib.AsyncExitStack() as stack:  # closed in reverse: Stagehand, Chrome, then Azure
            model, llm = await _model_options(config, stack)  # an Azure sign-in failure stops before Chrome opens
            browser = await local_browser.launch(**options)
            stack.push_async_callback(_close_quietly, browser)
            stagehand = await Stagehand.create(browser=browser, system_prompt=config.system_prompt, **model)
            stack.push_async_callback(_close_quietly, stagehand)
            page = await _fresh_tab(browser)
            yield stagehand, page, llm


async def _close_quietly(resource: Any) -> None:
    with contextlib.suppress(*BROWSER_ERRORS):
        await resource.close()


async def _model_options(config: NavigatorConfig, stack: contextlib.AsyncExitStack) -> tuple[dict[str, Any], Any]:
    """Stagehand's model arguments: the configured callback provider (local, Azure OpenAI, GovAI or Together AI; see
    config.LLMConfig.callback), else a model name. Also returns the callback itself (an `AzureLLM`, or None without
    one), for the calls made outside Stagehand."""
    local, azure, govai, together = config.llm.local, config.llm.azure, config.llm.govai, config.llm.together
    if local is not None:
        from checkout_navigator.engine.local_llm import open_local_llm  # noqa: PLC0415 - optional extras

        llm = await stack.enter_async_context(open_local_llm(local, config.llm.timeout_ms))
        log.info("Model: local %s at %s", local.model, local.base_url)
    elif azure is not None:
        from checkout_navigator.engine.azure_llm import open_azure_llm  # noqa: PLC0415 - optional extras

        llm = await stack.enter_async_context(open_azure_llm(azure))
        log.info("Model: Azure OpenAI deployment %s", azure.deployment)
    elif govai is not None:
        from checkout_navigator.engine.govai_llm import open_govai_llm  # noqa: PLC0415 - keeps start-up light

        llm = await stack.enter_async_context(open_govai_llm(govai))
        log.info("Model: GovAI %s (%s)", govai.model, govai.url)
    elif together is not None:
        from checkout_navigator.engine.together_llm import open_together_llm  # noqa: PLC0415 - optional extras

        llm = await stack.enter_async_context(open_together_llm(together))
        log.info("Model: Together AI %s", together.model)
    else:
        return config.llm.stagehand_kwargs, None
    # AzureLLM returns plain dicts shaped like Stagehand's result TypedDicts; Stagehand validates them.
    return {"model": cast(LLMGenerateCallback, llm)}, llm


async def _fresh_tab(browser: Any) -> Any:
    """One new tab, with every tab the persistent profile restored closed."""
    old = await browser.context.pages()
    page = await browser.context.new_page()
    for tab in old:
        with contextlib.suppress(*BROWSER_ERRORS):
            await tab.close()
    await browser.context.set_active_page(page)
    return page


# ---------------------------------------------------------------------------
# A clean start: the target site's data cleared, the rest of the profile kept
# ---------------------------------------------------------------------------
SITE_DATA_TYPES = "cookies,local_storage,session_storage,indexeddb,cache_storage,service_workers"
CDP_CALL_TIMEOUT_S = 10.0


def site_domain(url: str) -> str:
    """The start URL's host without a leading 'www.' ('www.shop.example' -> 'shop.example')."""
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def site_origins(url: str) -> list[str]:
    """The origins whose storage is cleared: the start URL's own, plus https://www.<domain> and https://<domain>."""
    parsed = urlparse(url)
    domain = site_domain(url)
    if not domain:
        return []
    own = f"{parsed.scheme or 'https'}://{parsed.netloc.lower()}"
    if domain.replace(".", "").isdigit() or ":" in domain or "." not in domain:  # an IP address or a bare host name
        return [own]
    return list(dict.fromkeys([own, f"https://www.{domain}", f"https://{domain}"]))


def _websocket_url(cdp_url: str) -> str:
    """The browser's DevTools websocket, from its HTTP endpoint (loopback: never through a proxy)."""
    if cdp_url.startswith(("ws://", "wss://")):
        return cdp_url
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(cdp_url.rstrip("/") + "/json/version", timeout=CDP_CALL_TIMEOUT_S) as response:
        return str(json.loads(response.read())["webSocketDebuggerUrl"])


PROBE_TIMEOUT_S = 3.0


def _page_targets(cdp_url: str) -> list[dict[str, Any]]:
    """The browser's open tabs (DevTools /json/list), Stagehand's own extension pages left out."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = cdp_url.replace("ws://", "http://").replace("wss://", "https://").split("/devtools/")[0]
    with opener.open(base.rstrip("/") + "/json/list", timeout=PROBE_TIMEOUT_S) as response:
        targets = json.loads(response.read())
    return [
        t for t in targets
        if isinstance(t, dict) and t.get("type") == "page" and not str(t.get("url") or "").startswith("chrome-extension:")
    ]  # fmt: skip


async def browser_close_cause(stagehand: Any) -> str:
    """Who ended a run with 'browser closed', told apart by asking the browser itself (Stagehand's page objects
    report no close event): 'browser process gone' (the window was closed or Chrome crashed), 'tab closed' (Chrome
    still runs but has no page open: a tab closed by hand), or 'connection dropped' (Chrome and its tab are still
    there: the driver's socket went away). 'unknown' without a DevTools endpoint."""
    cdp_url = getattr(getattr(stagehand, "browser", None), "cdp_url", None)
    if not cdp_url:
        return "unknown"
    try:
        pages = await asyncio.to_thread(_page_targets, str(cdp_url))
    except Exception:  # noqa: BLE001 - an unreachable endpoint is the answer
        return "browser process gone"
    return "connection dropped" if pages else "tab closed"


CDPCall = Callable[..., Awaitable[dict[str, Any]]]


def _pick_target(targets: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A target that takes Storage.clearDataForOrigin in its session: a page (a site's tab before Stagehand's own
    chrome-extension blank tab, which is often the only one before the first navigation), else a tab target (newer
    Chrome lists a `tab` that owns each page)."""
    pages = [t for t in targets if t.get("type") == "page"]
    pages.sort(key=lambda t: str(t.get("url") or "").startswith("chrome-extension:"))
    tabs = [t for t in targets if t.get("type") == "tab"]
    return next(iter(pages + tabs), None)


async def _clear_in_session(call: CDPCall, origins: list[str]) -> int:
    """Storage.clearDataForOrigin for each origin, in a session on one page or tab target (Chrome answers 'Internal
    error' when it is sent to the browser target itself). With no such target, a blank one is opened for it and
    closed afterwards. Returns how many origins were cleared."""
    targets = (await call("Target.getTargets", {"filter": [{}]})).get("targetInfos") or []
    for target in targets:
        log.debug("  CDP target: %s %s", target.get("type"), str(target.get("url") or "")[:120])
    target = _pick_target(targets)
    created = None
    if target is None:
        created = (await call("Target.createTarget", {"url": "about:blank", "background": True}))["targetId"]
        target = {"targetId": created, "type": "page", "url": "about:blank"}
        log.debug("  No page or tab target; opened a blank one to clear site data through")
    session = (await call("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True}))["sessionId"]
    cleared = 0
    try:
        for origin in origins:  # one origin Chrome refuses does not keep the others from being cleared
            try:
                await call("Storage.clearDataForOrigin", {"origin": origin, "storageTypes": SITE_DATA_TYPES}, session)
                cleared += 1
            except RuntimeError as error:
                log.debug("  Could not clear %s: %s", origin, error)
    finally:
        with contextlib.suppress(Exception):
            await call("Target.detachFromTarget", {"sessionId": session})
        if created is not None:
            with contextlib.suppress(Exception):
                await call("Target.closeTarget", {"targetId": created})
    return cleared


# The fields a cross-origin frame shows (a hosted checkout's card form), read in the frame's own process: each visible
# field's label, placeholder, name and autocomplete, which classifier.checkout_signals reads as it reads frame titles.
JS_FRAME_FIELDS = r"""(() => {
    const clean = s => String(s || '').replace(/\s+/g, ' ').trim();
    const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
        return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
    const fields = [];
    for (const el of document.querySelectorAll('input, select, textarea')) {
        if (fields.length >= 30) break;
        if (/^(hidden|submit|button|image|checkbox|radio)$/i.test(el.type || '') || !vis(el)) continue;
        const label = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
        const words = [el.getAttribute('aria-label'), el.getAttribute('placeholder'), el.getAttribute('name'),
                       el.getAttribute('autocomplete'), label && label.innerText, el.closest('label') && el.closest('label').innerText];
        const name = clean(words.filter(Boolean).join(' ')).slice(0, 80);
        if (name) fields.push(name);
    }
    return { url: location.href, fields };
})()"""
MAX_FRAME_TARGETS = 8


def _no_fragment(url: str) -> str:
    return str(url or "").split("#", 1)[0]


def _origin(url: str) -> str:
    parts = urlparse(str(url or ""))
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


async def _frame_fields_in_session(
    call: CDPCall, page_url: str, shown: Sequence[str] | None = None, hidden: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """The fields of each cross-origin frame of the page at `page_url`: its iframe targets (Chrome runs each in its
    own process and lists it with the parentId of the page, or of the frame holding it), attached one at a time. With
    `shown`, the page's own frames are only those whose address is in it (a frame hidden in the page still lays out
    its fields, so they read as shown inside it); the frames inside them are all read."""
    targets = (await call("Target.getTargets", {"filter": [{}]})).get("targetInfos") or []
    page_ids = {t.get("targetId") for t in targets if t.get("type") == "page" and t.get("url") == page_url}
    allowed = {_no_fragment(u) for u in shown} if shown is not None else None
    # A shown frame that navigated since its src was set (a hosted checkout's /init?token=... -> /form) is matched by
    # origin, unless a hidden frame of the page has that origin too.
    hidden_origins = {_origin(u) for u in hidden}
    shown_origins = {_origin(u) for u in shown or []} - hidden_origins - {""}

    def page_frame_shown(url: str) -> bool:
        return allowed is None or _no_fragment(url) in allowed or _origin(url) in shown_origins

    owners = set(page_ids)
    frames: list[dict[str, Any]] = []
    for _ in range(4):  # frames in frames: each round takes the next level down
        found = [t for t in targets if t.get("type") == "iframe" and t.get("parentId") in owners
                 and t.get("targetId") not in owners
                 and (t.get("parentId") not in page_ids or page_frame_shown(str(t.get("url") or "")))]  # fmt: skip
        owners |= {t.get("targetId") for t in found}
        frames += found
    results = []
    for frame in frames[:MAX_FRAME_TARGETS]:
        try:
            session = (await call("Target.attachToTarget", {"targetId": frame["targetId"], "flatten": True}))["sessionId"]
        except RuntimeError as error:
            log.debug("  Could not attach to frame %s: %s", str(frame.get("url"))[:80], error)
            continue
        try:
            reply = await call("Runtime.evaluate", {"expression": JS_FRAME_FIELDS, "returnByValue": True}, session)
            value = (reply.get("result") or {}).get("value")
            if isinstance(value, dict):
                results.append(value)
        except RuntimeError as error:
            log.debug("  Could not read frame %s: %s", str(frame.get("url"))[:80], error)
        finally:
            with contextlib.suppress(Exception):
                await call("Target.detachFromTarget", {"sessionId": session})
    return results


async def _over_cdp(cdp_url: str, work: Callable[[CDPCall], Awaitable[T]]) -> T:
    """`work` over a DevTools websocket of our own (Stagehand's page objects send no raw CDP)."""
    import websockets  # noqa: PLC0415 - Stagehand's own dependency, only needed here

    ws_url = await asyncio.to_thread(_websocket_url, cdp_url)
    async with websockets.connect(ws_url, max_size=None, proxy=None) as socket_:
        ids = iter(range(1, 10_000))

        async def call(method: str, params: dict[str, Any], session: str | None = None) -> dict[str, Any]:
            message: dict[str, Any] = {"id": next(ids), "method": method, "params": params}
            if session:
                message["sessionId"] = session
            await socket_.send(json.dumps(message))
            while True:
                reply = json.loads(await asyncio.wait_for(socket_.recv(), CDP_CALL_TIMEOUT_S))
                if reply.get("id") == message["id"]:
                    if "error" in reply:
                        raise RuntimeError(f"{method}: {reply['error'].get('message')}")
                    return dict(reply.get("result") or {})

        return await work(call)


async def cross_origin_frame_fields(
    stagehand: Any, page_url: str, shown: Sequence[str] | None = None, hidden: Sequence[str] = ()
) -> list[str]:
    """The fields shown in the page's cross-origin frames (with `shown`, only frames at those addresses and the frames
    inside them), one string per frame ('<url> | Card number | MM / YY'), for checkout_signals. [] when the browser
    has no DevTools endpoint or the frames cannot be read."""
    cdp_url = getattr(getattr(stagehand, "browser", None), "cdp_url", None)
    if not cdp_url or not page_url:
        return []
    try:
        found = await _over_cdp(str(cdp_url), lambda call: _frame_fields_in_session(call, page_url, shown, hidden))
    except Exception as error:  # noqa: BLE001 - best effort: the page's own signals still stand
        log.debug("  Cross-origin frames not read: %s", str(error)[:160])
        return []
    return [" | ".join([str(f.get("url") or ""), *(str(x) for x in f.get("fields") or [])])
            for f in found if f.get("fields")]  # fmt: skip


async def _clear_origins(cdp_url: str, origins: list[str]) -> int:
    """`_clear_in_session` over a DevTools websocket of our own (Stagehand's page objects send no raw CDP)."""
    return await _over_cdp(cdp_url, lambda call: _clear_in_session(call, origins))


async def clear_site_data(stagehand: Any, url: str) -> None:
    """Clear the start site's data before the first navigation, so an earlier run's cart does not carry over.

    Cookies, local and session storage, IndexedDB, Cache Storage and service workers are cleared for
    `site_origins(url)`: the start URL's origin, https://www.<domain> and https://<domain>. Cookies are also cleared
    for the domain and every subdomain of it (a cart cookie set for .<domain> or on checkout.<domain>). Storage
    kept on any other host (a checkout.<domain> or shop.<domain> origin, a third-party cart service) is NOT
    cleared. The rest of the persistent profile, including the Microsoft (Azure) network sign-in, is kept.
    The storage and the cookie clears are tried separately (most carts live in cookies, so the cookie clear alone
    often empties the cart). Best effort: a failure is logged and the run goes on.
    """
    domain, origins = site_domain(url), site_origins(url)
    browser = getattr(stagehand, "browser", None)
    if not domain or browser is None:
        return
    cdp_url = getattr(browser, "cdp_url", None)
    try:
        if not cdp_url:
            raise RuntimeError("the browser has no DevTools endpoint")
        cleared = await _clear_origins(str(cdp_url), origins)
        log.info("  Cleared %s's storage (%d of %d origins: %s)", domain, cleared, len(origins), ", ".join(origins))
    except Exception as error:  # noqa: BLE001 - a clean start is a nicety; never let it stop the run
        log.warning("  Could not clear %s's storage before the run (%s); an earlier cart may remain", domain, error)
    try:
        await browser.context.clear_cookies(domain=re.compile(rf"(^|\.){re.escape(domain)}$", re.IGNORECASE))
        log.info("  Cleared %s's cookies (the domain and its subdomains)", domain)
    except Exception as error:  # noqa: BLE001 - as above
        log.warning("  Could not clear %s's cookies before the run (%s); an earlier cart may remain", domain, error)


# ---------------------------------------------------------------------------
# Waits
# ---------------------------------------------------------------------------
LOAD_TIMEOUT_MS = 15_000
POLL_MS = 250
JS_QUIET = r"""() => {
    const body = document.body;
    const now = [document.readyState, location.href, document.getElementsByTagName('*').length,
                 body ? body.innerText.length : 0].join('|');
    const seen = window.__navQuiet || { sample: null, repeats: 0 };
    window.__navQuiet = { sample: now, repeats: seen.sample === now ? seen.repeats + 1 : 0 };
    return document.readyState === 'complete' && window.__navQuiet.repeats >= 2;
}"""
JS_RENDERED = r"""() => document.readyState === 'complete' && !!document.body
    && document.body.innerText.trim().length > 200
    && !Array.from(document.querySelectorAll('[class*="spinner" i], [class*="loader" i], [aria-busy="true"]'))
        .some(el => el.offsetParent !== null)"""
JS_IN_QUEUE = r"""() => {
    const t = (document.body ? document.body.innerText : '').slice(0, 4000);
    return /queue-it|you are (now )?in (the )?(line|queue)|virtual (waiting room|queue)|waiting room|your estimated wait/i.test(t)
        || /queue-it\.net/i.test(location.host);
}"""


# A loading indicator in the page's main content (not the header or footer, not a carousel): aria-busy, a progress
# bar, or a spinner / loader / skeleton at least 24 px, shown. A checkout's delivery options sat behind one while the
# scan listed only footer links, and the model clicked 'Privacy Policy' because it could not wait.
JS_LOADING = r"""() => Array.from(document.querySelectorAll('[aria-busy="true"], [role="progressbar"], '
        + '[class*="spinner" i], [class*="loader" i], [class*="loading" i], [class*="skeleton" i], '
        + '[id*="spinner" i], [id*="loader" i], [id*="loading" i]')).some(el => {
    if (el.closest('header, footer, nav, [role="banner"], [role="contentinfo"]')) return false;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') < 0.05) return false;
    if (r.width < 24 || r.height < 24 || r.bottom < 0 || r.top > innerHeight) return false;
    return el.getAttribute('aria-busy') === 'true' || el.getAttribute('role') === 'progressbar' || r.width < 0.9 * innerWidth;
})"""
LOADING_WAIT_MS = 8000


async def wait_for_loading(page: Any, timeout_ms: int = LOADING_WAIT_MS) -> float:
    """Up to `timeout_ms` for a loading indicator in the main content to go before the scan. The seconds waited (0
    when there was none)."""
    if page is None or not await safe_evaluate(page, f"({JS_LOADING})()", default=False):
        return 0.0
    started = time.monotonic()
    await wait_until(page, f"() => !({JS_LOADING})()", timeout_ms)
    waited = time.monotonic() - started
    log.info("  waited %.0fs for a loading indicator", waited)
    await settle(page, 800)
    return waited


async def wait_until(page: Any, condition: str, timeout_ms: int) -> bool:
    try:
        await page.wait_for_function(condition, timeout=timeout_ms, polling=POLL_MS)
    except BROWSER_ERRORS as error:
        log.debug("Stopped waiting after up to %d ms: %s", timeout_ms, error)
        return False
    return True


async def settle(page: Any, ms: int = 1500) -> None:
    """Wait for the load event, then until the DOM stops changing, for at most `ms` more."""
    try:
        await page.wait_for_load_state("load", timeout=LOAD_TIMEOUT_MS)
    except BROWSER_ERRORS as error:
        log.debug("Load event not seen: %s", error)
    with contextlib.suppress(*BROWSER_ERRORS):
        await page.evaluate("window.__navQuiet = null")
    await wait_until(page, JS_QUIET, ms)


async def wait_for_hydration(page: Any, seconds: float = 10) -> bool:
    """Wait for an SPA to render its content and drop its loading spinners. False if it never does."""
    return await wait_until(page, JS_RENDERED, int(seconds * 1000))


# An open dialog or drawer still filling in ('My Cart Updating cart...', 'Loading...', 'Adding to bag'): what it ends with
# (The Good Guys' 'CHECKOUT NOW') is not there yet. Only a dialog / popup's first words count, not the whole page.
JS_PANEL_BUSY = r"""() => {
    const BUSY = /\b(?:updating|loading|adding to (?:your )?(?:cart|bag|basket|trolley)|please wait)\b/i;
    const panels = document.querySelectorAll('[role="dialog"], [aria-modal="true"], [aria-busy="true"], '
        + '[class*="drawer" i], [class*="minicart" i], [class*="mini-cart" i], [class*="flyout" i]');
    return Array.from(panels).some(el => {
        const r = el.getBoundingClientRect();
        if (r.width < 50 || r.height < 50 || r.bottom < 0 || r.top > innerHeight) return false;
        if (el.getAttribute('aria-busy') === 'true') return true;
        return BUSY.test((el.innerText || '').replace(/\s+/g, ' ').slice(0, 120));
    });
}"""
PANEL_BUSY_WAIT_MS = 6000


async def wait_for_panel(page: Any, timeout_ms: int = PANEL_BUSY_WAIT_MS) -> None:
    """Up to `timeout_ms` for an open dialog or drawer that says it is updating / loading to finish."""
    if page is not None and await safe_evaluate(page, f"({JS_PANEL_BUSY})()", default=False):
        log.info("  A dialog / drawer is still updating; waiting for it")
        await wait_until(page, f"() => !({JS_PANEL_BUSY})()", timeout_ms)
        await settle(page, 800)


async def wait_out_queue(page: Any, seconds: float = 300) -> bool:
    """Sit in a virtual waiting room until it lets us through. True if we are (now) out of any queue."""
    if not await safe_evaluate(page, f"({JS_IN_QUEUE})()", default=False):
        return True
    log.info("  In a virtual queue / waiting room; waiting up to %ds", int(seconds))
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(10)
        if not await safe_evaluate(page, f"({JS_IN_QUEUE})()", default=True):
            await settle(page, 3000)
            return True
    return False


# A bot-check interstitial ('Just a moment... We're checking your browser', 'Verification Required: slide to secure
# your access', 'Press & hold'): a short page that stands in for the one asked for. The self-clearing kind reloads on
# its own after a few seconds; the interactive kind needs a person. Only a short page counts: a store page that mentions
# 'security check' in its footer is not one.
JS_BOT_CHECK = r"""() => {
    // An image challenge shown over the page ('Select all squares with bicycles' in a reCAPTCHA / hCaptcha frame):
    // its words are in a cross-origin frame, so the frame itself is what is read. The challenge frame sits hidden off
    // screen until it is shown; only a visible one on screen counts.
    const CHALLENGE = 'iframe[title*="challenge" i], iframe[src*="recaptcha"][src*="bframe"], iframe[src*="hcaptcha"][src*="challenge"]';
    for (const f of document.querySelectorAll(CHALLENGE)) {
        const r = f.getBoundingClientRect(), s = getComputedStyle(f);
        let shown = s.visibility !== 'hidden' && s.display !== 'none';
        for (let n = f.parentElement; shown && n && n !== document.body; n = n.parentElement) {
            const ps = getComputedStyle(n);
            if (ps.visibility === 'hidden' || ps.display === 'none' || parseFloat(ps.opacity || '1') < 0.05) shown = false;
        }
        if (shown && r.width >= 200 && r.height >= 200 && r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth)
            return `image challenge over the page (${f.getAttribute('title') || 'captcha'})`;
    }
    // A bot vendor's block page, by its markup and title rather than its text: the text route missed one ('Access to
    // this page has been denied', 'Press & Hold') with no 'Bot check' line logged, so no operator hand-off was given.
    // A page whose body is only the vendor's challenge frame (Imperva's '_Incapsula_Resource') has no title or text
    // of its own to read: the frame is the marker.
    const BLOCK_TITLE = /^\s*(?:access to this page has been denied|access denied|attention required|just a moment|pardon our interruption|are you a robot)/i;
    const marker = document.querySelector('#px-captcha, [id^="px-captcha"], [class^="px-captcha"], #challenge-form, #cf-challenge-running, [id^="sec-cpt"], #captcha-container[data-captcha], iframe[src*="_Incapsula_Resource"]');
    if (marker || BLOCK_TITLE.test(document.title || '')) {
        const said = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').trim().slice(0, 160);
        return `${document.title || 'bot check'}${said ? ': ' + said : ''}`.slice(0, 200);
    }
    const t = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').trim();
    if (t.length > 1500) return '';
    const m = t.match(/just a moment|checking (?:your|the) browser|verif(?:y|ying) (?:that )?you are (?:a )?human|are you a robot|please wait while we (?:check|verify)|ddos protection|browser check|pardon (?:our|the) interruption|press (?:&|and) hold|verification required|slide (?:right )?to (?:verify|secure)|security check(?:point)?\b|access to this page has been denied/i);
    return m ? t.slice(Math.max(0, m.index - 40), m.index + 120) : '';
}"""
BOT_CHECK_WAIT_S = 30.0  # a self-clearing check is gone well within this
BOT_CHECK_OPERATOR_S = 300.0  # then, in a headed run, the operator may solve an interactive one


async def bot_check(page: Any) -> str:
    """The bot-check page's words, or '' when the page is not one."""
    found = await safe_evaluate(page, f"({JS_BOT_CHECK})()", default="")
    return found if isinstance(found, str) else ""


async def wait_out_bot_check(page: Any, headless: bool, seconds: float = BOT_CHECK_WAIT_S,
                             operator_seconds: float = BOT_CHECK_OPERATOR_S) -> None:  # fmt: skip
    """Wait for a bot check to clear: `seconds` on its own, then (headed) `operator_seconds` more for the operator to
    solve it in the browser window. Raises LoginWallBlocked if it is still there."""
    if not (words := await bot_check(page)):
        return
    log.info("  Bot check (%r); waiting up to %ds for it to clear", words[:80], int(seconds))
    if await _bot_check_cleared(page, seconds):
        return
    if headless:
        raise LoginWallBlocked(f"bot check that did not clear on its own: {words[:100]}")
    log.warning("  The bot check is still showing. Solve it in the browser window (%d s): %s",
                int(operator_seconds), words[:100])  # fmt: skip
    if not await _bot_check_cleared(page, operator_seconds):
        raise LoginWallBlocked(f"bot check not solved in time: {words[:100]}")


JS_PAGE_MARK = "(() => [location.href, document.title, (document.body ? document.body.innerText : '').slice(0, 300)])()"


async def wait_for_operator_check(page: Any, words: str, seconds: float = BOT_CHECK_OPERATOR_S) -> bool:
    """A human check the model reported (a 'Press & Hold' the scan did not recognise): in a headed run the operator
    may solve it in the browser window. True once the page has changed (address, title or opening text) within
    `seconds`, False if it has not."""
    before = await safe_evaluate(page, JS_PAGE_MARK, default=None)
    log.warning("  [HUMAN CHECK] The page asks for human verification. Solve it in the browser window (%d s): %s",
                int(seconds), words[:100])  # fmt: skip
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(2)
        now = await safe_evaluate(page, JS_PAGE_MARK, default=None)
        if now is not None and before is not None and now != before and not await bot_check(page):
            await settle(page, 3000)
            log.info("  Human check passed")
            return True
    return False


async def _bot_check_cleared(page: Any, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(2)
        if not await bot_check(page):
            await settle(page, 3000)
            log.info("  Bot check cleared")
            return True
    return False


# Microsoft Entra ID (Azure AD) sign-in hosts. A corporate network or proxy can bounce the browser through one of
# these before it reaches the site; with a valid session in the profile the bounce returns on its own.
MICROSOFT_LOGIN_HOSTS = ("login.microsoftonline.com", "login.windows.net", "login.microsoft.com", "login.live.com")
JS_OFF_MICROSOFT_LOGIN = f"() => !{json.dumps(list(MICROSOFT_LOGIN_HOSTS))}.includes(location.hostname.toLowerCase())"


def is_microsoft_login(url: str | None) -> bool:
    """True when `url` is on a Microsoft (Azure) sign-in host. Matches the host only, never a path or query."""
    host = (urlparse(url or "").hostname or "").lower()
    return host in MICROSOFT_LOGIN_HOSTS


def is_site_sign_in(url: str | None, site_url: str) -> bool:
    """A Microsoft sign-in page that is the site's own sign-in, not the network's: the consumer account host
    (login.live.com, which no network SSO uses), or a sign-in whose query sends the browser back to the site's own
    host. Judged like any other sign-in wall, instead of waiting for the operator as for the network's."""
    if not is_microsoft_login(url):
        return False
    parts = urlparse(url or "")
    if (parts.hostname or "").lower() == "login.live.com":
        return True
    site = (urlparse(site_url).hostname or "").lower().removeprefix("www.")
    return bool(site) and site in unquote(unquote(parts.query)).lower()


async def wait_out_microsoft_login(page: Any, timeout_ms: int = 5000) -> bool:
    """Give a Microsoft (Azure) sign-in bounce up to `timeout_ms` to return to the site.

    True if the browser is not (or no longer) on a Microsoft sign-in page; False if it is still there, i.e. the
    network wants an actual sign-in.

    Raises BrowserGone when the browser's URL cannot be read because the browser or its connection closed: that is
    not a sign-in. Any other failure to read the URL counts as not being on a sign-in page (the next step looks again).
    """
    url = await _current_url(page)
    if url is None or not is_microsoft_login(url):
        return True
    log.info("  On a Microsoft (Azure) sign-in page; waiting up to %d ms for it to return to the site", timeout_ms)
    if await wait_until(page, JS_OFF_MICROSOFT_LOGIN, timeout_ms):
        await settle(page)
        return True
    await _current_url(page)  # a browser closed while we waited is an error, not a sign-in left undone
    return False


async def _current_url(page: Any) -> str | None:
    """The page's URL; None if it cannot be read. Raises BrowserGone when the browser or its connection closed."""
    try:
        return str(await page.url())
    except BROWSER_ERRORS as error:
        if BROWSER_GONE.search(str(error)):
            raise BrowserGone(str(error)) from error
        log.debug("Could not read the URL: %s", error)
        return None


# Text cut to a length in the page (`.slice(0, 100)`) can split an emoji and leave half of it, a lone UTF-16
# surrogate, which the reply's JSON cannot carry (Spotlight: "Invalid JSON: lone leading surrogate", and Step 0 died).
# The expression is run once more with every string in its result made well-formed.
WELL_FORMED = (
    "(async () => {{ const fix = x => typeof x === 'string' ? (x.toWellFormed ? x.toWellFormed() : x) "
    ": Array.isArray(x) ? x.map(fix) : (x && typeof x === 'object') "
    "? Object.fromEntries(Object.entries(x).map(([k, y]) => [k, fix(y)])) : x; "
    "return fix(await ({expression})); }})()"
)


def _bad_json(error: Exception) -> bool:
    return "Invalid JSON" in str(error) or "surrogate" in str(error)


async def safe_evaluate(page: Any, expression: str, default: Any = None) -> Any:
    """page.evaluate that returns `default` when the page navigated away mid-script."""
    for attempt in range(MAX_HICCUP_RETRIES + 1):
        try:
            try:
                value = await page.evaluate(expression)
            except Exception as error:
                if not _bad_json(error):
                    raise
                log.debug("evaluate returned text JSON cannot carry (%s); making its strings well-formed", error)
                value = await page.evaluate(WELL_FORMED.format(expression=expression))
        except BROWSER_ERRORS as error:
            if is_transient(error) and attempt < MAX_HICCUP_RETRIES:
                await asyncio.sleep(HICCUP_PAUSE_S / 2)
                continue
            log.debug("evaluate failed: %s", error)
            return default
        return default if value is None else value
    return default


async def with_frame_retry(call: Callable[[], Awaitable[T]], what: str) -> T:
    """Run a Stagehand call, retrying when a frame/session was detached under it or the answer was off-schema."""
    for attempt in range(MAX_HICCUP_RETRIES + 1):
        try:
            return await call()
        except Exception as error:
            retryable = is_transient(error) or SCHEMA_REJECTED in str(error)
            if not retryable or attempt == MAX_HICCUP_RETRIES:
                raise
            log.warning("  %s: browser hiccup (%s); retrying", what, str(error)[:120])
            await asyncio.sleep(HICCUP_PAUSE_S * (attempt + 1))
    raise AssertionError("unreachable")  # pragma: no cover


# ---------------------------------------------------------------------------
# Observation: one deterministic DOM scan + one observe() call
# ---------------------------------------------------------------------------
# Retail option controls (size buttons, colour swatches, variant radios, product tiles) that cannot be chosen: the
# shared in-page check every scan, default-picker and click brake uses. It returns a short reason, '' when available.
# Signals: disabled / aria-disabled; 'sold out', 'out of stock', 'unavailable', 'notify me' in the text or labels;
# availability data attributes; disabled/unavailable/sold-out CSS classes; a greyed-out look (faded opacity,
# not-allowed cursor); a struck-through label (a struck PRICE is a sale's was-price, not unavailability); and the
# diagonal line many swatches draw across themselves with a thin rotated ::before/::after. A native <select>'s own
# options are checked one by one (`dropdownOptions`): disabled (or in a disabled <optgroup>), sold-out wording in the
# text, label or title, or an unavailable class; the 'Select a size' placeholder is not an option.
# A transparent click target laid over its own styled label (an <input type="submit"> at opacity 0.01 on top of a
# "Add to cart" span): it is what gets clicked, so its own near-zero opacity does not make it hidden or greyed out.
JS_OVERLAY_TARGET = r"""
    // Transparent on purpose, drawn over or under a styled widget: a native button or select laid over a custom one,
    // and a radio or checkbox hidden under its styled label (opacity 0), which is not greyed out.
    const OVERLAY_TARGET = 'input[type="submit"], input[type="button"], input[type="image"], button, select, '
        + 'input[type="radio"], input[type="checkbox"]';
    const ownOpacity = (n, s) => {
        const o = parseFloat(s.opacity || '1');
        return o < 0.05 && n.matches && n.matches(OVERLAY_TARGET) ? 1 : o;
    };
"""

JS_UNAVAILABLE = (
    JS_OVERLAY_TARGET
    + r"""
    const SOLD_OUT = /\b(sold\s*out|out\s*of\s*stock|unavailable|not\s*available|no\s*stock|notify\s*me|email\s*me\s*when)\b/i;
    const UNAVAILABLE_CLASS = /(^|[\s_-])(disabled|unavailable|not-?available|sold-?out|soldout|out-?of-?stock|oos|crossed(-?out)?|strike(-?through)?|struck)($|[\s_-])/i;
    const optionReason = o => {
        if (o.disabled || (o.parentElement && o.parentElement.tagName === 'OPTGROUP' && o.parentElement.disabled)) return 'disabled';
        if (SOLD_OUT.test([o.text, o.label, o.title, o.getAttribute('data-availability')].filter(Boolean).join(' '))) return 'sold out';
        if (UNAVAILABLE_CLASS.test(o.getAttribute('class') || '')) return 'greyed out';
        return '';
    };
    const dropdownOptions = s => Array.from(s.options)
        .filter((o, i) => !(i === 0 && (!o.value || /^\s*(-+|select|choose|please|pick)\b/i.test(o.text))))
        .map(o => ({ text: (o.text || '').replace(/\s+/g, ' ').trim().slice(0, 40), value: o.value, reason: optionReason(o) }));
    const unavailableReason = el => {
        if (!el || el.nodeType !== 1) return '';
        const doc = el.ownerDocument, view = doc.defaultView;
        const PRICE = /[$£€¥]\s*\d|\b\d+[.,]\d{2}\b/;
        let label = el.closest('label');
        if (!label && el.id) { try { label = doc.querySelector(`label[for="${CSS.escape(el.id)}"]`); } catch (e) {} }
        const nodes = [el, label, el.parentElement].filter(Boolean);
        if (el.disabled || el.closest('fieldset[disabled]')) return 'disabled';
        if (nodes.some(n => n.getAttribute('aria-disabled') === 'true')) return 'disabled';
        for (const n of nodes) {
            const attrs = ['aria-label', 'title', 'data-availability', 'data-stock', 'data-status', 'data-tooltip']
                .map(a => n.getAttribute(a)).filter(Boolean).join(' ');
            if (SOLD_OUT.test(attrs)) return 'sold out';
            if (/^false$/i.test(n.getAttribute('data-available') || n.getAttribute('data-in-stock') || '')) return 'sold out';
        }
        const own = el.tagName === 'SELECT' ? '' : (el.innerText || '');  // a <select>'s text is all its options
        if (SOLD_OUT.test((own + ' ' + (label ? label.innerText : '')).slice(0, 200))) return 'sold out';
        // A utility class with a state variant ('disabled:cursor-not-allowed', 'disabled:bg-...-disabled') styles the
        // element only while it is disabled: not a state. Every button on a page built that way read as greyed out.
        const cls = n => (typeof n.className === 'string' ? n.className : (n.getAttribute('class') || ''))
            .split(/\s+/).filter(t => !t.includes(':')).join(' ');
        if (nodes.some(n => UNAVAILABLE_CLASS.test(cls(n)))) return 'greyed out';
        let opacity = 1;
        for (let n = el, i = 0; n && n.nodeType === 1 && i < 4; n = n.parentElement, i++) opacity *= ownOpacity(n, view.getComputedStyle(n));
        if (opacity < 0.55) return 'greyed out';
        if (view.getComputedStyle(el).cursor === 'not-allowed') return 'greyed out';
        const struck = n => /line-through/.test(view.getComputedStyle(n).textDecorationLine || '');
        const textNodes = [el, label, ...Array.from(el.querySelectorAll('*')).slice(0, 15)].filter(Boolean);
        if (textNodes.some(n => { const t = (n.innerText || '').trim(); return t && !PRICE.test(t) && (struck(n) || n.closest('s, del, strike')); }))
            return 'crossed out';
        const box = el.getBoundingClientRect();
        if (box.width <= 160 && box.height <= 160) {
            for (const n of nodes) for (const pseudo of ['::before', '::after']) {
                const cs = view.getComputedStyle(n, pseudo);
                if (!cs.content || cs.content === 'none' || !cs.transform || cs.transform === 'none') continue;
                const m = cs.transform.match(/matrix\(([^)]+)\)/);
                const b = m ? Math.abs(parseFloat(m[1].split(',')[1])) : 0;
                const w = parseFloat(cs.width) || 0, h = parseFloat(cs.height) || 0;
                const span = Math.min(box.width, box.height) * 0.6;
                if (b > 0.3 && ((h <= 4 && w >= span) || (w <= 4 && h >= span))) return 'crossed out';
            }
        }
        return '';
    };
"""
)

# Popups that no class, id or role names, found by geometry (used by JS_SCAN; `findPopups(doc)` returns, for each,
# its text, its buttons and the panel element). The viewport is sampled on a grid with elementFromPoint; the
# outermost fixed (or high z-index sticky) ancestor of each hit is a candidate when it is visible, at least 15% of
# the viewport or 300x200 px, and holds a close control (a multiplication-sign x, Close, Dismiss, No thanks, Not now,
# Maybe later, an aria-label with "close", or a text-less button whose id, class, name or data-* attribute has the word
# close or dismiss, listed as 'Close'). The site's own chrome is left out: a short box (under half the
# viewport's height) touching the top edge across 90% of the width (sticky header, promo bar) or holding the cart
# link, and any box holding the search box. A full-screen wrapper (a dimmed backdrop holding a cart drawer) is a
# popup when it leaves some backdrop showing: its text and buttons are read from its largest visible child panel.
# Carousels (shared by JS_SCAN and JS_CLICKABLE): CAROUSEL selects a carousel's root, inCarousel tells whether an
# element is inside one.
JS_CAROUSEL = r"""
    const CAROUSEL = '[aria-roledescription="carousel" i], [role="region"][aria-live]:has([aria-roledescription="slide" i]), '
        + '.swiper, .slick-slider, .splide, .flickity-enabled, .glide, .owl-carousel';
    const carouselOf = el => { try { return el.closest(CAROUSEL); } catch (e) { return null; } };
    const inCarousel = el => !!carouselOf(el);
"""
# Choice-like controls (a size or colour picker, a shipping method), shared by JS_SCAN and the after-click check
# (JS_CHOICE_STATE) so the two never disagree. isChoice: radios, options, toggle buttons and buttons inside a radio
# group, listbox or fieldset (checkboxes too). isSingleChoice: one option of a pick-one group, not a checkbox
# (`_is_single_choice` in classifier.py). isChecked: checked / aria-checked / aria-selected / aria-pressed, or
# data-state 'checked' / 'on' (some libraries set only that). choiceOf: the choice control an element belongs to (the
# element, the choice control around it (a click often lands on the <span> inside), or a <label>'s control); null if
# none.
JS_CHOICE = r"""
    const groupBox = '[role="radiogroup"], [role="listbox"], fieldset';
    const CHOICE = 'input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"], [role="option"], '
        + 'button[aria-pressed], [role="button"][aria-pressed], button, [role="button"]';
    // A control that moves the purchase on is never one option of a group: a bag page's '<a href role="button"
    // aria-pressed="true"> Checkout </a>' was listed as a selected option, a product's 'add to cart' button in its
    // form's <fieldset> as an option of 'Add to cart options'. A link that goes somewhere is not a choice either.
    const FORWARD = /^\s*(?:add\s+to\s+(?:cart|bag|basket|trolley)|check\s?out|continue|proceed|buy\s+now|place\s+(?:my\s+|your\s+)?order|next)\b/i;
    const isForward = el => {
        if (['tab', 'option', 'radio', 'checkbox', 'menuitemradio'].includes(el.getAttribute('role') || '')) return false;
        if (el.tagName === 'A') { const href = (el.getAttribute('href') || '').trim();
            if (href && !href.startsWith('#') && !/^javascript:/i.test(href)) return true; }
        return FORWARD.test((el.innerText || el.value || '').replace(/\s+/g, ' '));
    };
    // Inside a <fieldset> (a form's grouping, not always a pick-one group) a button is a choice only beside another
    // button of its kind: the same class, or all short labels ('S | M | L').
    const fieldsetChoice = (el, box) => {
        const buttons = Array.from(box.querySelectorAll('button, [role="button"]')).filter(b => !isForward(b));
        if (buttons.length < 2) return false;
        const short = b => (b.innerText || '').trim().length <= 20;
        return buttons.every(b => b.className === el.className) || buttons.every(short);
    };
    const isChoice = el => { const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
        const role = el.getAttribute('role') || '';
        if ((tag === 'input' && (type === 'radio' || type === 'checkbox')) || ['radio', 'checkbox', 'option'].includes(role)) return true;
        if (!(tag === 'button' || role === 'button') || isForward(el)) return false;
        if (el.hasAttribute('aria-pressed')) return true;
        const box = el.closest(groupBox);
        return !!box && (box.tagName !== 'FIELDSET' || fieldsetChoice(el, box)); };
    const isSingleChoice = el => isChoice(el)
        && !(el.tagName === 'INPUT' && (el.getAttribute('type') || '').toLowerCase() === 'checkbox')
        && el.getAttribute('role') !== 'checkbox';
    // A native radio or checkbox knows its own state: Priceline hard-codes aria-checked="true" on all three
    // unchosen delivery radios, so the model was told Standard Delivery was already selected.
    // A size or colour box drawn as a link or button says it is chosen in other ways: aria-current, a whole class token
    // ('selected', 'active', 'is-selected', 'checked'), the input of the label it is, or the group's own 'Size: 8' /
    // 'Colour: Black' line naming it. (Every size listed '(not selected)' after it was chosen, and the run re-picked
    // sizes for 29 steps.)
    const SELECTED_CLASS = /(?:^|\s)(?:selected|active|is-selected|checked)(?:\s|$)/;
    // Same line only: in 'Size:\n6\n8\n10' (nothing chosen) the next line is the first option, not a choice.
    const CHOSEN_LINE = /\b(?:size|colou?r)[ \t]*:[ \t]*([^\n:]{1,24})/i;
    const namedAsChosen = el => {
        const own = (el.innerText || el.getAttribute('aria-label') || el.value || '').replace(/\s+/g, ' ').trim().toLowerCase();
        if (!own || own.length > 24) return false;
        for (let n = el.parentElement, i = 0; n && i < 4; n = n.parentElement, i++) {
            const m = (n.innerText || '').slice(0, 400).match(CHOSEN_LINE);
            if (m) return m[1].replace(/\s+/g, ' ').trim().toLowerCase() === own;
        }
        return false;
    };
    const otherwiseChosen = el => {
        if (el.getAttribute('aria-current') === 'true' || SELECTED_CLASS.test(el.getAttribute('class') || '')) return true;
        const label = el.tagName === 'LABEL' ? el : el.closest('label');
        if (label && label.control && label.control.checked) return true;
        try { if (el.matches(':checked')) return true; } catch (e) {}
        return namedAsChosen(el);
    };
    const isChecked = el => (el.tagName === 'INPUT' && /^(radio|checkbox)$/i.test(el.type)) ? el.checked
        : isForward(el) ? false
        : !!(el.checked || el.getAttribute('aria-checked') === 'true'
        || el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-pressed') === 'true'
        || ['checked', 'on'].includes(el.getAttribute('data-state') || '') || otherwiseChosen(el));
    const choiceOf = el => {
        if (!el || el.nodeType !== 1) return null;
        if (isChoice(el)) return el;
        for (let n = el.parentElement; n && n.nodeType === 1; n = n.parentElement) {
            let hit = null;
            try { hit = n.closest(CHOICE); } catch (e) {}
            if (!hit) break;
            if (isChoice(hit)) return hit;
            n = hit;
        }
        const label = el.closest('label');
        return label && label.control && isChoice(label.control) ? label.control : null;
    };
"""
JS_CLOSE_CONTROL = r"""
    const CLOSE_TEXT = /^(×|✕|✖|x|close|dismiss|no thanks|not now|maybe later)$/i;
    // 'close' or 'dismiss' as a word of an id, class, name or data-* value: slide-panel-close-button, btnClose,
    // closeIcon. Not 'closed', 'disclose' or 'enclosure'.
    const CLOSE_ATTR = /(?:^|[\s_-])(?:[cC]lose|[dD]ismiss)(?=$|[\s_A-Z-])|[a-z](?:Close|Dismiss)(?=$|[\s_A-Z-])/;
    const CLOSE_ATTR_CONTROL = 'button, [role="button"]';
    // A close icon that is not a button at all: a small text-less <div>/<span> whose class or id names it
    // (<div class="widget-closeButton"><svg/></div> on a cross-sell drawer). Small, so a 'close-up' gallery is not one.
    const CLOSE_ICON = '[class*="close" i], [class*="dismiss" i], [id*="close" i], [id*="dismiss" i]';
    const CLOSE_ICON_MAX_PX = 64;
    const smallIcon = el => { const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && r.width <= CLOSE_ICON_MAX_PX && r.height <= CLOSE_ICON_MAX_PX; };
    const isCloseControl = el => {
        const own = (el.innerText || el.value || '').replace(/\s+/g, ' ').trim();
        const label = (el.getAttribute('aria-label') || el.getAttribute('title') || '').trim();
        if (CLOSE_TEXT.test(own) || CLOSE_TEXT.test(label) || /close/i.test(el.getAttribute('aria-label') || '')) return true;
        // An icon-only button (an svg x in <button data-automation="slide-panel-close-button">) has no text or label:
        // its attributes name it. So do a small icon element's (CLOSE_ICON).
        if (own || label || !(el.matches(CLOSE_ATTR_CONTROL) || (el.matches(CLOSE_ICON) && smallIcon(el)))) return false;
        return Array.from(el.attributes).some(a =>
            (a.name === 'id' || a.name === 'class' || a.name === 'name' || a.name.startsWith('data-')) && CLOSE_ATTR.test(a.value));
    };
"""
JS_POPUP = (
    JS_CLOSE_CONTROL
    + r"""
    const SEARCH_BOX = 'input[type="search"], [role="search"], [role="searchbox"], input[name*="search" i], input[placeholder*="search" i]';
    const CART_LINK = /\b(cart|bag|basket|trolley)\b/i;
    const POPUP_BUTTONS = 'button, a, [role="button"]';
    const isSiteChrome = (box, view) => {
        const r = box.getBoundingClientRect();
        const short = r.height < 0.5 * view.innerHeight;  // a header or promo bar; a full-screen wrapper is not
        if (short && r.top <= 1 && r.width >= 0.9 * view.innerWidth) return true;
        if (box.querySelector(SEARCH_BOX)) return true;
        // The header's cart link. A cart drawer's 'Review cart' is not: the drawer is tall.
        return short && Array.from(box.querySelectorAll('a, button')).some(a =>
            CART_LINK.test(`${a.getAttribute('aria-label') || ''} ${a.getAttribute('href') || ''} ${(a.innerText || '').slice(0, 40)}`));
    };
    const popupBox = (hit, view) => {
        let found = null;  // the outermost: a drawer fixed inside a fixed backdrop wrapper counts as the wrapper
        for (let n = hit; n && n.nodeType === 1 && n !== n.ownerDocument.body; n = n.parentElement) {
            const s = view.getComputedStyle(n);
            // A sticky box narrower than half the window is a sidebar in the page's flow (an order summary beside
            // the checkout form), not something laid over the page.
            const sidebar = s.position === 'sticky' && n.getBoundingClientRect().width < view.innerWidth / 2;
            if (s.position === 'fixed' || (s.position === 'sticky' && !sidebar && (parseInt(s.zIndex, 10) || 0) >= 10)) found = n;
        }
        return found;
    };
    const shownArea = (el, view) => {
        const r = el.getBoundingClientRect(), s = view.getComputedStyle(el);
        if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') < 0.05) return 0;
        const w = Math.max(0, Math.min(r.right, view.innerWidth) - Math.max(r.left, 0));
        const h = Math.max(0, Math.min(r.bottom, view.innerHeight) - Math.max(r.top, 0));
        return w * h;
    };
    // The box itself, or for a full-screen wrapper its largest visible child panel (the one holding a close control,
    // else the most buttons, else the most visible area), descending through wrappers that fill it. null when the
    // wrapper's content fills the screen (an app shell, not a popup over the page).
    const popupPanel = (box, view) => {
        const screen = view.innerWidth * view.innerHeight;
        if (shownArea(box, view) < 0.9 * screen) return box;
        let panel = box;
        for (let depth = 0; depth < 6 && shownArea(panel, view) >= 0.85 * screen; depth++) {
            const kids = Array.from(panel.children).filter(k => shownArea(k, view) > 0);
            if (!kids.length) return null;
            const score = k => [Array.from(k.querySelectorAll('button, [role="button"], a, [aria-label], ' + CLOSE_ICON)).some(isCloseControl) ? 1 : 0,
                                k.querySelectorAll(POPUP_BUTTONS).length, shownArea(k, view)];
            kids.sort((a, b) => { const x = score(a), y = score(b);
                return (y[0] - x[0]) || (y[1] - x[1]) || (y[2] - x[2]); });
            panel = kids[0];
        }
        return shownArea(panel, view) < 0.85 * screen ? panel : null;
    };
    // A popup lies over the page's content. An order summary fixed beside the checkout form lies over an empty column
    // (it was read as an overlay, and the model left the checkout by the header's 'Back' to close it). Sampled on a
    // grid: under the box, the first element that is not the box's own nor one of its ancestors is content when it
    // holds text of its own, or is a control or a picture; a wrapper's empty space is not.
    const coversContent = (box, view) => {
        const doc = box.ownerDocument, r = box.getBoundingClientRect();
        const left = Math.max(r.left, 0), right = Math.min(r.right, view.innerWidth);
        const top = Math.max(r.top, 0), bottom = Math.min(r.bottom, view.innerHeight);
        if (right <= left || bottom <= top) return false;
        const ownText = el => Array.from(el.childNodes).some(n => n.nodeType === 3 && n.nodeValue.trim());
        for (let i = 1; i < 5; i++) for (let j = 1; j < 5; j++) {
            const x = left + (right - left) * i / 5, y = top + (bottom - top) * j / 5;
            // Only where the box is on top: a fixed header over the card's scrolled-up top is not under it.
            const stack = doc.elementsFromPoint(x, y);
            const own = stack.findIndex(e => box.contains(e) || e === box);
            if (own < 0 || stack.slice(0, own).some(e => !e.contains(box))) continue;
            const under = stack.slice(own).find(e => !box.contains(e) && !e.contains(box));
            if (!under || under === doc.documentElement || under === doc.body) continue;
            if (ownText(under) || under.matches('input, select, textarea, button, a, img, svg, video, canvas, iframe')) return true;
        }
        return false;
    };
    // A card in the layout's own column (narrow, off the window's side edges) over nothing: a sidebar, also when
    // scrolled up under a fixed header. A drawer is pinned to a side edge, and counts even over an empty page.
    const isSidebarCard = (box, view) => {
        const r = box.getBoundingClientRect();
        const inColumn = r.width < view.innerWidth / 2 && r.left > 4 && r.right < view.innerWidth - 4;
        return inColumn && !coversContent(box, view);
    };
    // Its own close control, drawn: an order summary's mobile 'Close' (display: none on a wide window) made the card
    // a popup, and the model left the checkout by the header's 'Back' to close it.
    const hasDrawnClose = (box, view) => Array.from(box.querySelectorAll('button, [role="button"], a, [aria-label], ' + CLOSE_ICON))
        .some(el => {
            if (!isCloseControl(el)) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && view.getComputedStyle(el).visibility !== 'hidden';
        });
    const isPopup = (box, view) => {
        const r = box.getBoundingClientRect(), s = view.getComputedStyle(box);
        if (s.visibility === 'hidden' || parseFloat(s.opacity || '1') < 0.05 || r.width < 2 || r.height < 2) return false;
        const big = r.width * r.height >= 0.15 * view.innerWidth * view.innerHeight || (r.width >= 300 && r.height >= 200);
        if (!big || isSiteChrome(box, view) || isSidebarCard(box, view)) return false;
        return hasDrawnClose(box, view);
    };
    const popupXpath = el => {
        const parts = [];
        for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
            let i = 1;
            for (let sib = n.previousElementSibling; sib; sib = sib.previousElementSibling) if (sib.tagName === n.tagName) i++;
            parts.unshift(`${n.tagName.toLowerCase()}[${i}]`);
        }
        return '/' + parts.join('/');
    };
    // The popup's own buttons and links (and labelled close icons), visible ones only, up to 12.
    const popupControls = (panel, view) => {
        const clean = s => (s || '').replace(/\s+/g, ' ').trim();
        const found = [];
        const nodes = Array.from(panel.querySelectorAll(POPUP_BUTTONS + ', [aria-label], ' + CLOSE_ICON))
            .filter(el => el.matches(POPUP_BUTTONS) || isCloseControl(el));
        for (const el of nodes) {
            if (found.length >= 12) break;
            if (nodes.some(other => other !== el && other.contains(el))) continue;  // the button, not its inner icon
            const r = el.getBoundingClientRect(), s = view.getComputedStyle(el);
            if (r.width < 2 || r.height < 2 || s.visibility === 'hidden' || s.display === 'none') continue;
            const text = clean(el.innerText || el.value || '').slice(0, 60);
            // An icon-only close button named only by its attributes is listed as 'Close'.
            const label = clean(el.getAttribute('aria-label') || el.getAttribute('title') || '').slice(0, 60)
                || (!text && isCloseControl(el) ? 'Close' : '');
            if (text || label) found.push({ text, label, xpath: popupXpath(el) });
        }
        return found;
    };
    const findPopups = doc => {
        const view = doc.defaultView, seen = new Set(), found = [];
        for (let i = 1; i < 8; i++) for (let j = 1; j < 6; j++) {
            const hit = doc.elementFromPoint(view.innerWidth * i / 8, view.innerHeight * j / 6);
            const box = hit ? popupBox(hit, view) : null;
            if (!box || seen.has(box)) continue;
            seen.add(box);
            if (!isPopup(box, view)) continue;
            const panel = popupPanel(box, view);
            if (!panel) continue;
            // The panel's text without a close glyph in front of it ('× Item added to your cart!').
            const text = (panel.innerText || panel.getAttribute('aria-label') || box.innerText || '').replace(/\s+/g, ' ')
                .trim().replace(/^(?:[×✕✖]\s*)+/, '').slice(0, 60).trim();
            const long = (panel.innerText || panel.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim().slice(0, 400);
            found.push({ text, long, controls: popupControls(panel, view), panel });
        }
        // A cart drawer: a fixed or absolutely placed box taller than half the window, not as wide as it, with a close
        // control, whose class
        // says minicart / cart-container / cart-drawer or whose first heading says cart, bag or basket. One that sits
        // inside the site's fixed <header> has the header as its outermost fixed box, which is site chrome, so the
        // pass above never finds it (a 'SHOPPING CART' drawer's 'Proceed to Checkout' read as a header link).
        const CART_BOX = '[class*="minicart" i], [id*="minicart" i], [class*="mini-cart" i], [class*="cart-container" i], '
            + '[class*="cart-drawer" i], [class*="cart-flyout" i], [class*="cart-panel" i], [class*="bag-drawer" i]';
        const CART_HEAD = /^\s*(?:your\s+|my\s+)?(?:shopping\s+)?(?:cart|bag|basket|trolley)\b/i;
        const candidates = new Set();
        for (const el of doc.querySelectorAll(CART_BOX)) candidates.add(el);
        for (const h of doc.querySelectorAll('h1, h2, h3, h4, [role="heading"]'))
            if (CART_HEAD.test(h.innerText || '')) candidates.add(h);
        for (const start of candidates) {
            for (let n = start, i = 0; n && n.nodeType === 1 && n !== doc.body && i < 8; n = n.parentElement, i++) {
                const s = view.getComputedStyle(n), r = n.getBoundingClientRect();
                if (s.position !== 'fixed' && s.position !== 'absolute') continue;
                if (r.height <= view.innerHeight / 2 || r.width >= 0.9 * view.innerWidth || shownArea(n, view) < 1) continue;
                if (found.some(p => p.panel === n || p.panel.contains(n) || n.contains(p.panel))) break;
                // Like any popup, it has its own close control (an x link, 'Close'), drawn; and a card in the page's own
                // column over nothing is a sidebar (an order summary whose item list is classed 'mini-cart').
                if (isSidebarCard(n, view) || !hasDrawnClose(n, view)) break;
                const text = (n.innerText || '').replace(/\s+/g, ' ').trim().replace(/^(?:[×✕✖]\s*)+/, '').slice(0, 60).trim();
                const long = (n.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 400);
                found.push({ text, long, controls: popupControls(n, view), panel: n });
                break;
            }
        }
        return found;
    };
"""
)

# Everything the classifier and the stagnation guard need, read in one evaluate. Iframes are read from their
# parent (src/name/title work across origins); same-origin frames are descended into for controls.
JS_SCAN = (
    "(() => {"
    + JS_UNAVAILABLE
    + JS_CAROUSEL
    + JS_CHOICE
    + r"""
    const clean = s => (s || '').replace(/\s+/g, ' ').trim();
"""
    + JS_POPUP
    + r"""
    const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
        return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none' && ownOpacity(el, s) > 0.05; };
    // A click-and-collect store finder's box ('postcode_search', 'Find a store'), by its own id / name / class or
    // a collection block around it: a home-delivery order never needs it.
    const FINDER = /postcode[_-]?search|store[_-]?(?:search|finder|locator|select)|find[_-]?a[_-]?store|pick[_-]?up[_-]?(?:search|location)/i;
    const COLLECT_BLOCK = /click[_-]?(?:and|&)?[_-]?collect|collect[_-]?in[_-]?store|store[_-]?pick[_-]?up/i;
    const storeFinder = el => {
        if (FINDER.test([el.id, el.getAttribute('name'), el.className].join(' '))) return true;
        for (let n = el.parentElement, i = 0; n && n !== el.ownerDocument.body && i < 6; n = n.parentElement, i++) {
            if (COLLECT_BLOCK.test(`${n.id} ${typeof n.className === 'string' ? n.className : ''}`)) return true;
        }
        return false;
    };
    const labelOf = (el, doc) => {
        const parts = [el.getAttribute('aria-label'), el.getAttribute('placeholder'), el.getAttribute('name'),
                       el.getAttribute('autocomplete'), el.getAttribute('title')];
        (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
            .forEach(id => { const n = doc.getElementById(id); if (n) parts.push(n.innerText); });
        if (el.id) { const l = doc.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) parts.push(l.innerText); }
        const wrap = el.closest('label'); if (wrap) parts.push(wrap.innerText);
        // A tick box named only by the text beside it ('I'm 18 or over. Learn more' next to an unlabelled box above
        // Add to cart): the next sibling's words, a level or two up while the block holds no other field.
        if (!clean(parts.filter(Boolean).join('')) && /^(checkbox|radio)$/i.test(el.type || '')) {
            for (let n = el, i = 0; n && i < 3 && !parts.some(Boolean); n = n.parentElement, i++) {
                if (i > 0 && n.querySelectorAll('input, select, textarea').length > 1) break;
                const next = n.nextElementSibling, text = next ? clean(next.innerText) : '';
                if (text && text.length <= 120) parts.push(text);
            }
        }
        return clean(parts.filter(Boolean).join(' | ')).slice(0, 160);
    };
    // Choice-like controls (isChoice, groupBox: JS_CHOICE). Checkboxes get a group too, but never count as one choice.
    const short = s => clean(s).replace(/:.*$/, '').slice(0, 40);
    const labelText = (el, doc) => { const ids = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
        const byId = ids.map(id => (doc.getElementById(id) || {}).innerText || '').join(' ');
        return clean(el.getAttribute('aria-label') || byId); };
    const groupOf = (el, doc) => {
        const box = el.closest(groupBox);
        if (box) { const legend = box.tagName === 'FIELDSET' ? box.querySelector('legend') : null;
            const name = legend ? clean(legend.innerText) : labelText(box, doc); if (name) return short(name); }
        const name = el.getAttribute('name'); if (name && name !== 'on') return short(name);
        // A label-like element just before the options ('Size:'), a few levels up.
        let node = el;
        for (let i = 0; i < 5 && node && node !== doc.body; i++, node = node.parentElement) {
            const prev = node.previousElementSibling, text = prev ? clean(prev.innerText) : '';
            if (text && text.length <= 40 && /[a-z]/i.test(text) && !prev.matches(sel) && !prev.querySelector(sel)) return short(text);
        }
        return '';
    };
    const optionOf = (el, doc) => {
        let text = labelText(el, doc);
        if (!text && el.id) { const l = doc.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) text = clean(l.innerText); }
        if (!text) { const wrap = el.closest('label'); if (wrap) text = clean(wrap.innerText); }
        if (!text) text = clean(el.innerText || '');
        if (!text && !['on', 'true', ''].includes(String(el.value || '').toLowerCase())) text = clean(String(el.value));
        return text.slice(0, 40);
    };
    // A text field that searches as you type (an address finder): a combobox, aria-autocomplete / aria-expanded, a
    // datalist, or a search icon beside it.
    const SEARCH_ICON = '[class*="search" i]:not(input), [aria-label*="search" i]:not(input), [data-icon*="search" i], '
        + 'img[alt*="search" i], [class*="magnif" i]';
    const isLookup = el => {
        if (el.tagName !== 'INPUT' || /^(checkbox|radio|submit|button|hidden|image|reset)$/i.test(el.type || '')) return false;
        if (el.getAttribute('role') === 'combobox' || el.hasAttribute('aria-autocomplete') || el.hasAttribute('aria-expanded')
            || el.hasAttribute('list')) return true;
        // Only the field's own wrapper (it holds no other field): a form's search icon is not this field's.
        for (let n = el.parentElement, i = 0; n && i < 2; n = n.parentElement, i++) {
            if (n.querySelectorAll('input:not([type="hidden"]), select, textarea').length > 1) break;
            // Only a weak sign: 'icon', so the lookup refusals do not send the model to a lookup that may not be
            // one (a street field with a search icon showed no suggestion).
            try { if (Array.from(n.querySelectorAll(SEARCH_ICON)).some(x => x !== el && !x.contains(el))) return 'icon'; } catch (e) {}
        }
        return false;
    };
    // A field's validation error, as a shopper sees it: the text an aria-errormessage / aria-describedby points at
    // (aria-describedby only for an invalid field, or text that looks like an error), else a visible alert, live
    // region or error-styled text in the field's own group (the wrapper holding no other field). 'invalid' when the
    // field is marked invalid (aria-invalid, or :user-invalid after a submit) with no text to show. '' if none.
    const ERROR_BOX = '[role="alert"], [aria-live]:not([aria-live="off"]), [class*="error" i], [class*="invalid" i], '
        + '[id*="error" i], [data-error]';
    const FIELDS = 'input:not([type="hidden"]), select, textarea';
    const errorText = n => { const t = clean(n && vis(n) ? n.innerText : ''); return t.length <= 200 ? t : ''; };
    const fieldError = (el, doc) => {
        const tag = el.tagName;
        if (!/^(INPUT|SELECT|TEXTAREA)$/.test(tag) && el.getAttribute('role') !== 'combobox') return '';
        if (/^(submit|button|hidden|image|reset)$/i.test(el.getAttribute('type') || '')) return '';
        let invalid = el.getAttribute('aria-invalid') === 'true';
        // The browser's own check only where the page uses it: a form marked novalidate checks fields in its own
        // code, and Anaconda's empty pattern="" made every typed name ':user-invalid' while the form held it valid.
        const native = !(el.form && el.form.noValidate);
        try { invalid = invalid || (native && el.matches(':user-invalid')); } catch (e) {}
        const own = clean(labelOf(el, doc)).toLowerCase();
        // Promo copy beside a field ('Get 20% off! With code: NEW') is not its error.
        const PROMO = /\b(?:get|save)\s+\d+\s*%|\bcode\s*:/i;
        const ok = t => t && t.toLowerCase() !== own && !own.startsWith(t.toLowerCase()) && !PROMO.test(t);
        const byIds = attr => (el.getAttribute(attr) || '').split(/\s+/).filter(Boolean).map(id => doc.getElementById(id));
        for (const n of byIds('aria-errormessage')) { const t = errorText(n); if (ok(t)) return t.slice(0, 80); }
        for (const n of byIds('aria-describedby')) {
            if (!n) continue;
            const t = errorText(n);
            if (ok(t) && (invalid || n.matches(ERROR_BOX) || n.closest('[class*="error" i]'))) return t.slice(0, 80);
        }
        let group = null;
        for (let n = el.parentElement, i = 0; n && n !== doc.body && i < 4; n = n.parentElement, i++) {
            if (n.querySelectorAll(FIELDS).length > 1) break;
            group = n;
        }
        if (group) {
            for (const n of group.querySelectorAll(ERROR_BOX)) {
                if (n === el || n.contains(el) || n.matches(FIELDS)) continue;
                const t = errorText(n);
                if (ok(t)) return t.slice(0, 80);
            }
        }
        return invalid ? 'invalid' : '';
    };
    // A text-less <a> with no href in a payment block (a checkout's logo tile, its click handler bound by a framework).
    const sel = 'button, a[href], a:not([href])[class*="btn" i], a:not([href])[class*="button" i], a:not([href])[onclick], a:not([href])[tabindex], [role="button"], [role="link"], [role="tab"], [role="option"], [role="radio"], '
        + '[class*="payment" i] a:not([href]), '
        + '[role="checkbox"], [role="combobox"], input:not([type="hidden"]), select, textarea';
    // A logo's name: its alt, and the words its alt leaves out from its file name and from the BEM modifier classes
    // around it ('Pay Now' on PayPalBrainTree-logo.svg in .payment-option--paypalbraintree reads
    // 'Pay Now (PayPalBrainTree, paypalbraintree)'). '' for no image.
    const LOGO_NOISE = /^(?:logo|logos|icon|image|img|payment|checkout|default|svg|png|jpg|webp|aunz|\d+)$/i;
    // An icon-only button (an SVG or icon-font magnifier beside a postcode box): named by the icon's <title>, a class
    // word ('search', 'submit', 'go'), or the text field it sits beside ('Search icon next to <field>'). '' if none.
    const ICON_WORD = /\b(search|submit|go|find|locate)\b|(?:^|[-_])(search|submit|find)(?:$|[-_])/i;
    const iconName = (el, doc) => {
        const title = el.querySelector('svg title');
        if (title && clean(title.textContent)) return clean(title.textContent);
        let word = '';
        for (const n of [el, ...el.querySelectorAll('*')].slice(0, 8)) {
            const cls = typeof n.className === 'string' ? n.className : (n.getAttribute('class') || '');
            const m = cls.match(ICON_WORD);
            if (m) { word = (m[1] || m[2]).toLowerCase(); break; }
        }
        let field = null;
        const form = el.closest('form');
        const TEXT = 'input[type="text"], input[type="search"], input:not([type])';
        if (form) field = form.querySelector(TEXT);
        for (let n = el.parentElement, i = 0; !field && n && i < 3; n = n.parentElement, i++) field = n.querySelector(TEXT);
        const name = word ? word[0].toUpperCase() + word.slice(1) : (field ? 'Search' : '');
        if (!name) return '';
        const near = field ? clean(field.getAttribute('aria-label') || field.getAttribute('placeholder') || labelOf(field, doc).split(' | ')[0]) : '';
        return near ? `${name} icon next to ${near.slice(0, 50)}` : `${name} icon`;
    };
    const logoName = img => {
        if (!img) return '';
        const alt = clean(img.getAttribute('alt') || '');
        const squash = t => t.toLowerCase().replace(/[^a-z0-9]/g, '');
        const have = new Set([squash(alt)]);
        const extras = [];
        const add = word => { const w = clean(word); if (w && !LOGO_NOISE.test(w) && !have.has(squash(w))) { have.add(squash(w)); extras.push(w); } };
        const file = (img.getAttribute('src') || '').split(/[?#]/)[0].split('/').pop().replace(/\.[a-z0-9]+$/i, '');
        file.split(/[-_.\s]+/).forEach(add);
        for (let n = img, i = 0; n && i < 6; n = n.parentElement, i++)
            for (const c of n.classList || []) { const m = c.match(/--(.+)$/); if (m) add(m[1]); }
        if (!alt && !extras.length) return '';
        return extras.length ? `${alt || extras.shift()}${extras.length ? ` (${extras.slice(0, 3).join(', ')})` : ''}` : alt;
    };
    // Auto-rotating carousels change the page on their own; their controls, headings and text are kept out of the
    // stagnation hash (in_carousel, headings_stable, text_len_stable). CAROUSEL and inCarousel: JS_CAROUSEL.
    const out = { url: location.href, title: document.title, iframes: [], controls: [], dialogs: 0, overlay: false,
                  headings: [], text_len: 0, a11y_hidden_count: 0 };
    const docs = [document];
    for (const f of document.querySelectorAll('iframe, frame')) {
        let readable = false;
        try { if (f.contentDocument && f.contentDocument.body) { docs.push(f.contentDocument); readable = true; } } catch (e) {}
        out.iframes.push({ src: f.src || f.getAttribute('src') || '', name: f.name || '', title: f.title || '',
                           visible: vis(f), readable });
        // A large frame the scan cannot read (another site's hosted checkout form filling the page): its controls
        // are not in the scan, so cdp_observe asks observe(), which reads frames, when the scan has little else.
        const fr = f.getBoundingClientRect();
        if (!readable && vis(f) && fr.width * fr.height >= 0.2 * innerWidth * innerHeight) {
            out.opaque_frame = true;
            // Held in a fixed box and on top where it sits: a popup drawn in another site's frame (a sign-up form over
            // the cart dialog), whose close button the scan cannot see.
            let fixed = null;
            for (let n = f.parentElement; n && n !== document.body; n = n.parentElement)
                if (getComputedStyle(n).position === 'fixed') { fixed = n; break; }
            const top = document.elementFromPoint(fr.left + fr.width / 2, fr.top + fr.height / 2);
            if (fixed && top && (top === f || fixed.contains(top))) out.frame_popup = true;
        }
    }
    // A popup no selector below names (a 'PERKS $10 coupon' box fixed in a corner, a cart drawer over a dimmed
    // backdrop): found by where it sits. Its buttons are listed, and tagged in_popup among the controls.
    const popups = findPopups(document);
    const inPopup = el => popups.some(p => p.panel.contains(el));
    // Header, nav and footer controls (a rendered mega-menu has hundreds) are capped, so the 200 controls always reach
    // the page body: its products, form and buttons.
    const CHROME_SEL = 'header, nav, footer, [role="navigation"], [role="banner"], [role="menubar"], [role="contentinfo"]';
    let chromeCount = 0;
    // A generic button or link inside a product card ('Add to Cart', 'Compare', 'Quick view') is named by its card:
    // the nearest ancestor (a few levels up) that shows a price, by its first heading or link text.
    const PRICE_RE = /\$\s?\d/;
    const letters = t => (t.match(/[a-z]/gi) || []).length;
    const cardOf = el => {
        // The largest box around the control that holds no other visible control like it (past that: the grid).
        const own = clean(el.innerText || '');
        let card = null;
        let node = el.parentElement;
        for (let i = 0; i < 8 && node && node !== document.body; i++, node = node.parentElement) {
            const same = Array.from(node.querySelectorAll(el.tagName))
                .some(n => n !== el && vis(n) && clean(n.innerText || '') === own);
            // One product shows one price, or two (was / now); three or more: several products. Unit prices
            // ('$5.26 / 100 g') and reference prices ('RRP: $9.99') are the same product's, and a price split for
            // styling ('$5 . 00') is one price: compared by whole dollars.
            const priced = (node.innerText || '').replace(/\$\s?[\d.,\s]+\/\s*\d*\s*[a-z]+/gi, ' ')
                .replace(/\b(?:rrp|typical|was|save|from)\b[:\s]*(?:null\s*)?\$\s?[\d.,]+/gi, ' ');
            const prices = new Set((priced.match(/\$\s?[\d,]+/g) || []).map(p => p.replace(/[$,\s]/g, '')));
            if ((own && same) || prices.size >= 3) break;
            card = node;
        }
        const text = card ? card.innerText || '' : '';
        if (!PRICE_RE.test(text) || text.length > 1500) return null;
        // Its name: a heading or title first, else the name or link text with the most letters (not a badge such as
        // 'Red Hot Deal', not 'FREE delivery Mon, 7 Dec').
        const texts = q => Array.from(card.querySelectorAll(q)).filter(n => n !== el)
            .map(n => clean(n.innerText || '')).filter(t => letters(t) >= 3 && t.length <= 120)
            .sort((a, b) => letters(b) - letters(a));
        const name = texts('h1, h2, h3, h4, [class*="title" i]')[0] || texts('[class*="name" i], a[href]')[0] || '';
        const price = (text.match(/\$\s?[\d,]+(?:\.\d{2})?/) || [''])[0];
        const label = letters(name) ? `${name.slice(0, 60)}${price && !name.includes(price) ? ' ' + price : ''}` : price;
        return { label, xpath: popupXpath(card) };
    };
    // Controls inside open shadow roots (a search app's results drawn by a web component): querySelectorAll does not
    // reach them and their xpath cannot be acted on, so they are only counted; dom_elements asks observe() instead
    // when a page has enough of them.
    // Controls inside open shadow roots (a size picker or buy box drawn by a web component): listed like the others,
    // with a shadow-hop xpath ('/html[1]/body[1]/hp-product[1]//div[1]/button[1]': '//' enters the host's shadow
    // root), the form Stagehand resolves and SHADOW_XPATH below resolves for the page scripts.
    // Past 300, the walk goes on for add to cart / buy now buttons only: a header component of hundreds of links came
    // before the buy box.
    const BUY_WORDS = /\badd(?:ed)?\s+to\s+(?:my\s+|your\s+|the\s+)?(?:shopping\s+)?(?:cart|bag|basket|trolley)\b|\bbuy\s+(?:it\s+)?now\b/i;
    const isBuy = el => BUY_WORDS.test(`${el.innerText || el.value || ''} ${el.getAttribute('aria-label') || ''}`);
    const shadowFound = [];
    const walkShadows = (root, depth = 0) => {
        if (depth > 30) return;
        for (const host of root.querySelectorAll('*')) {
            if (!host.shadowRoot) continue;
            for (const el of host.shadowRoot.querySelectorAll(sel))
                if ((shadowFound.length < 300 || isBuy(el)) && vis(el) && shadowFound.length < 400) shadowFound.push(el);
            walkShadows(host.shadowRoot, depth + 1);
        }
    };
    try { walkShadows(document); } catch (e) {}
    const hopXpath = el => {
        const segs = [];
        for (let n = el; n; ) {
            const parts = [];
            for (let cur = n; cur && cur.nodeType === 1; cur = cur.parentElement) {
                let i = 1;
                for (let sib = cur.previousElementSibling; sib; sib = sib.previousElementSibling) if (sib.tagName === cur.tagName) i++;
                parts.unshift(`${cur.tagName.toLowerCase()}[${i}]`);
            }
            segs.unshift(parts.join('/'));
            const root = n.getRootNode();
            n = root && root.host ? root.host : null;
        }
        return '/' + segs.join('//');
    };
    const inShadow = el => el.getRootNode() !== el.ownerDocument;
    out.shadow_controls = 0;  // all listed; kept for callers that fall back to observe() on unlisted ones
    // Anchors with no href count when they are buttons in all but markup ('<a class="btn" id="kleber-use-suggestion">Yes,
    // use this address</a>' in David Jones' Australia Post popup): a btn / button class, an onclick or a tabindex.
    // Which visible controls to describe, at most 200. A page with more (a marketplace product page under hundreds of
    // recommendation links) keeps its buttons and fields first, up to 120, and fills the rest with links, so the
    // product's own buy box is not cut off by the carousels before it. Page order is kept.
    const isLink = el => el.tagName === 'A' || el.getAttribute('role') === 'link';
    // A radio or checkbox hidden for screen readers only ('sr-only': 1x1, clipped) inside a visible <label> card
    // (Bunnings' Delivery / Click & Collect shopping method): the label is what a shopper clicks, and clicking it
    // checks the input. Listed by the label's text, box and xpath, with the input's checked state.
    const cardLabel = (el, doc) => {
        if (el.tagName !== 'INPUT' || !/^(radio|checkbox)$/i.test(el.type || '')) return null;
        let label = el.closest('label');
        if (!label && el.id) { try { label = doc.querySelector(`label[for="${CSS.escape(el.id)}"]`); } catch (e) {} }
        return label && vis(label) && clean(label.innerText || '') ? label : null;
    };
    // A styled dropdown: the native <select> hidden, the box a shopper clicks drawn as its next sibling (a focusable
    // <div>, <span> or <button>). The select is listed, with the box as its position and click proxy.
    const styledBox = el => {
        if (el.tagName !== 'SELECT') return null;
        const box = el.nextElementSibling;
        if (!box || !vis(box)) return null;
        const focusable = box.tabIndex >= 0 || box.matches('button, [role="combobox"], [role="button"], [role="listbox"], [aria-haspopup]');
        return focusable ? box : null;
    };
    // A recommendation block beside the product ('Often Bought Together' with its own 'Select Size' dropdowns, Target):
    // its options are other products', never this product's. Found as the nearest section, a few levels up, that
    // opens with a heading in that wording; '' when there is none.
    const CROSS_SELL = /^\s*(?:often|frequently)\s+bought\s+together|^\s*(?:you\s+(?:may|might)\s+also\s+(?:like|love)|complete\s+the\s+look|customers\s+(?:also|who)\s+(?:bought|viewed)|pairs?\s+(?:well\s+)?with|recommended\s+for\s+you|similar\s+(?:items|products)|related\s+products|shop\s+the\s+look)\b/i;
    // The climb stops at a box holding the page's own title (<h1>): a grid whose left column (gallery, then 'You May
    // Also Like') comes before the product's title and 'Add to Cart' opens with the recommendation's heading.
    const crossSell = el => {
        for (let n = el.parentElement, i = 0; n && n !== n.ownerDocument.body && i < 8; n = n.parentElement, i++) {
            const title = n.querySelector('h1');
            if (title && !CROSS_SELL.test(title.innerText || '')) return '';
            const head = n.querySelector('h1, h2, h3, h4, h5, [role="heading"], [class*="title" i], [class*="heading" i]');
            if (head && !head.contains(el) && CROSS_SELL.test(head.innerText || '')) return clean(head.innerText).slice(0, 40);
        }
        return '';
    };
    const inOpenPanel = el => !!el.closest('[role="dialog"], [aria-modal="true"]') || inPopup(el);
    // A newsletter / loyalty sign-up band ('Join ... to enjoy treats and rewards [Enter your email address] [Go]'): an
    // email field and its button in a small block, outside any form with a password or several fields, whose text says
    // join / subscribe / newsletter / rewards / sign up. Not part of the checkout.
    const SIGNUP_WORDS = /\b(?:join|subscribe|subscription|newsletter|rewards?|sign\s*up|loyalty|membership|offers\s+and\s+news|latest\s+news)\b/i;
    const CHECKOUT_WORDS = /\border\s+summary\b|\bsub-?total\b|\bpayment\b|\bcheck\s*out\b/i;
    // An email the order is sent to ('A confirmation email and tax invoice will be sent to this address', under a
    // checkout's 'Email address*' beside a 'join our rewards' tick box): the checkout's own field, never a sign-up.
    const ORDER_WORDS = /\b(?:confirmation|invoice|receipt|order\s+(?:updates?|status|details|information)|tracking|track\s+(?:your|the)\s+order)\b/i;
    const isRequired = f => !!(f.required || f.getAttribute('aria-required') === 'true');
    // A band's own button sends the sign-up ('Go', 'Subscribe'); a checkout step's button moves the order on.
    const STEP_BUTTON = /^\s*(?:continue|next|proceed|check\s*out|checkout|save|confirm|deliver|ship|use\s+this)/i;
    // An identify-yourself checkout step ('Enter your email address so we can find your account (if you have one) or
    // help you sign up'): its 'sign up' is not a newsletter's.
    const ACCOUNT_LOOKUP = /find\s+your\s+.{0,20}account|sign\s+in\s+or\s+(?:create|sign\s*up)|continue\s+as\s+(?:a\s+)?guest|guest\s+check\s*out/i;
    // A checkout page by its address and its heading or step list ('Guest Checkout', '1. Order Details - 2. Payment'):
    // nothing on it is a sign-up band.
    let checkoutPage = null;
    const onCheckoutPage = () => {
        if (checkoutPage === null) {
            const heads = Array.from(document.querySelectorAll('h1, h2, [role="heading"], ol, [class*="progress" i], [class*="step" i]'))
                .slice(0, 40).map(h => clean(h.innerText || '').slice(0, 200)).join(' | ');
            checkoutPage = /check-?out/i.test(location.pathname) && /check\s*-?\s*out|\bpayment\b|order\s+details/i.test(heads);
        }
        return checkoutPage;
    };
    const signupBlocks = new Map();
    const signupBlock = el => {
        if (!el.closest('form, section, div, footer, aside') || el.closest('[role="dialog"], [aria-modal="true"]')) return null;
        if (onCheckoutPage()) return null;
        for (let n = el.parentElement, i = 0; n && n !== document.body && i < 5; n = n.parentElement, i++) {
            if (signupBlocks.has(n)) return signupBlocks.get(n);
            const fields = n.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]), select, textarea');
            if (fields.length > 3 || n.querySelector('input[type="password"]')) return null;
            const emails = Array.from(fields).filter(f => /email/i.test(`${f.type} ${f.name} ${f.id} ${f.getAttribute('placeholder') || ''} ${f.getAttribute('aria-label') || ''}`));
            const text = clean(n.innerText || '');
            // Past the checkout's own step: a short checkout page ('Details: Let's start with your email address
            // [Continue]' beside an order summary that says 'Log in during checkout or sign up') fits in 400 characters
            // and its sign-up line is not the email field's.
            if (CHECKOUT_WORDS.test(text)) return null;
            if (emails.length && text.length <= 400 && SIGNUP_WORDS.test(text)) {
                if (emails.some(f => ORDER_WORDS.test(labelOf(f, document))) || ORDER_WORDS.test(text)) return null;
                if (ACCOUNT_LOOKUP.test(text)) return null;
                // A block whose own button moves a step on ('Next', 'Continue') is a checkout step, required email or
                // not; a required email is also the form's own unless it is a band's one field beside the band's own
                // button (a loyalty band's '<input required>' and 'Go').
                const buttons = Array.from(n.querySelectorAll('button, input[type="submit"], [role="button"]'));
                if (buttons.some(b => STEP_BUTTON.test(b.innerText || b.value || ''))) return null;
                const band = fields.length === 1 && buttons.length > 0;
                if (emails.some(isRequired) && !band) return null;
                signupBlocks.set(n, n); return n;
            }
            if (text.length > 400) return null;
        }
        return null;
    };
    const seen = [];
    for (const doc of docs) {
        for (const el of doc.querySelectorAll(sel)) {
            if (seen.length >= 3000) break;
            const proxy = vis(el) ? null : (cardLabel(el, doc) || styledBox(el));
            if (!vis(el) && !proxy) continue;
            // A dialog rendered inside the footer or header (Showpo's bag drawer sits in a <footer> of 400 links) is
            // not page chrome: its controls are neither capped nor ranked as chrome.
            if (el.closest(CHROME_SEL) && !inOpenPanel(el)) { if (chromeCount >= 60) continue; chromeCount++; }
            seen.push([el, doc, proxy]);
        }
    }
    for (const el of shadowFound) if (seen.length < 3000 || isBuy(el)) seen.push([el, document, null]);
    // A tab or option drawn as a plain element with only a pointer cursor: <div class="tab"> ('Click & Collect |
    // Standard Delivery | Fast Delivery' over a cart whose checkout waits for one of them), <li class="size-item">
    // ('4 | 6 | 8' on a product that says 'Please select a size'), an add-new tile. No tag, role, tabindex or onclick names it, so the
    // selector above misses it. Short text, a pointer cursor, and no control inside or around it.
    const POINTER_CHOICE = '[class~="tab" i], [class*="-tab" i], [class*="tab-" i], [class*="_tab" i], '
        + '[class*="size-item" i], [class*="size-option" i], [class*="swatch" i], [class*="variant-item" i], '
        + '[class*="variant-option" i], li[class*="size" i], '
        // A selectable tile ('+ ADD NEW ADDRESS' in <div class="box-container add-new-address"> on a checkout's
        // delivery step that showed no address form until it was clicked).
        + '[class*="selectable" i], [class*="add-new" i], [class*="add-address" i], [data-test*="add" i], '
        + '[data-testid*="add" i]';
    for (const el of document.querySelectorAll(POINTER_CHOICE)) {
        if (seen.length >= 3000) break;
        const t = clean(el.innerText || '');
        if (!t || t.length > 40 || !vis(el) || el.matches(sel) || el.closest(sel) || el.querySelector(sel)) continue;
        if (getComputedStyle(el).cursor !== 'pointer') continue;
        seen.push([el, document, null]);
    }
    // A header cart icon drawn as a <span aria-label="0 items currently in your cart"> with only a pointer cursor: no
    // text, so the pass above skips it, and an added item had no way to the bag.
    for (const el of document.querySelectorAll('[aria-label]')) {
        if (seen.length >= 3000) break;
        if (!/\b(?:cart|bag|basket|trolley)\b/i.test(el.getAttribute('aria-label') || '')) continue;
        if (!vis(el) || el.matches(sel) || el.closest(sel) || el.querySelector(sel)) continue;
        if (getComputedStyle(el).cursor !== 'pointer' && getComputedStyle(el.parentElement || el).cursor !== 'pointer') continue;
        seen.push([el, document, null]);
    }
    // A short action drawn as plain text with only a pointer cursor: <span class="chg-loc">Change location</span>
    // beside a cart's 'Set your location' (checkout stays disabled until a postcode is set). The innermost element
    // holding the words, found by its text, not its class.
    const POINTER_ACTION = /^(?:change|set|select|choose|enter|edit|update|add)\b[\w\s&'/-]{0,30}$/i;
    if (document.body) {
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        const picks = new Set();
        for (let node = walker.nextNode(), n = 0; node && n < 20000 && seen.length < 3000; node = walker.nextNode(), n++) {
            const el = node.parentElement, t = clean(node.nodeValue);
            if (!el || !POINTER_ACTION.test(t) || picks.has(el) || clean(el.innerText || '') !== t) continue;
            if (el.matches(sel) || el.closest(sel) || el.querySelector(sel) || !vis(el)) continue;
            if (getComputedStyle(el).cursor !== 'pointer') continue;
            picks.add(el);
            seen.push([el, document, null]);
        }
    }
    let picked = seen;
    if (seen.length > 200) {
        // What is on screen or in an open dialog / popup first (Officeworks' shopping-method slide-out comes last in
        // the page, after hundreds of carousel buttons: its 'Continue' was cut), then the rule above for the rest.
        const onScreen = ([el, doc, proxy]) => {
            if (doc !== document) return false;
            const r = (proxy || el).getBoundingClientRect();
            return r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth;
        };
        // An open dialog's controls before the rest of the screen: Showpo's bag drawer comes last in the page, and
        // the product page's own on-screen controls had taken all 120 places before its 'Checkout'.
        const panel = seen.filter(([el, doc]) => doc === document && inOpenPanel(el));
        // The header's cart / bag control too, on screen or not: after an add it is the way to the bag, and a header
        // that slid away on scroll left it out of the list.
        const CART_WORD = /\b(?:cart|bag|basket|trolley)\b/i;
        const headerCart = seen.filter(([el, doc]) => doc === document && el.closest(CHROME_SEL)
            && CART_WORD.test(`${el.getAttribute('aria-label') || ''} ${el.innerText || ''}`)).slice(0, 3);
        // The product's own add to cart / buy now, wherever it is: a long page's controls took every place before it.
        const buy = seen.filter(([el, doc]) => doc === document && !el.closest(CHROME_SEL) && isBuy(el)).slice(0, 4);
        const panelSet = new Set([...panel, ...headerCart, ...buy]);
        const first = [...panel, ...[...headerCart, ...buy].filter(pair => !panel.includes(pair)),
                       ...seen.filter(pair => !panelSet.has(pair) && onScreen(pair))].slice(0, 120);
        const firstSet = new Set(first);
        const rest = seen.filter(pair => !firstSet.has(pair)), room = 200 - first.length;
        const others = rest.filter(([el]) => !isLink(el)), links = rest.filter(([el]) => isLink(el));
        const nOthers = Math.min(others.length, Math.max(Math.min(120, room), room - links.length));
        const keep = new Set([...first, ...others.slice(0, nOthers), ...links.slice(0, Math.max(0, room - nOthers))]);
        picked = seen.filter(pair => keep.has(pair));
    }
    for (const [el, doc, proxy] of picked) {
        {
            const tag = el.tagName.toLowerCase();
            const text = clean(proxy && tag !== 'select' ? proxy.innerText : (el.innerText || el.value || '')).slice(0, 100);
            // An input's type as the browser treats it: Priceline's type="name" is a text field (the attribute
            // made the listing call First name and Last name buttons, and the model clicked them to no effect).
            const type = tag === 'input' ? String(el.type || 'text').toLowerCase() : (el.getAttribute('type') || '');
            const control = { tag, role: el.getAttribute('role') || '', type,
                text: tag === 'input' || tag === 'textarea' ? '' : text, label: labelOf(el, doc),
                value: tag === 'input' || tag === 'select' || tag === 'textarea' ? clean(String(el.value || '')).slice(0, 60) : '',
                checked: isChecked(el),
                disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                required: !!(el.required || el.getAttribute('aria-required') === 'true'),
                unavailable: unavailableReason(el),
                in_dialog: !!el.closest('[role="dialog"], [aria-modal="true"]'), in_popup: inPopup(el),
                popup: el.hasAttribute('aria-haspopup') || el.hasAttribute('aria-controls'),
                // Visible but removed from the accessibility tree (a closed modal can leave this behind), so
                // observe(), which reads that tree, cannot see it.
                a11y_hidden: !!el.closest('[aria-hidden="true"], [inert]'), in_carousel: inCarousel(el),
                cross_sell: crossSell(el) };
            // Where it is, so the element list built from this scan (dom_elements.py) can act on it and rank it:
            // its xpath (main document only: a frame's xpath cannot be acted on from the page), the page chrome it
            // sits in, and its position.
            if (doc === document) control.xpath = inShadow(el) ? hopXpath(el) : popupXpath(proxy || el);
            else {
                // Read from a same-origin frame: its xpath is the frame element's, then the element's in the frame
                // ('/html[1]/body[1]/iframe[1]/html[1]/body[1]/input[1]'), the deep-xpath form act() resolves by
                // hopping into the frame, and SHADOW_XPATH too.
                control.in_frame = true;
                const host = doc.defaultView && doc.defaultView.frameElement;
                if (host && host.ownerDocument === document && !inShadow(el)) control.xpath = popupXpath(host) + popupXpath(proxy || el);
            }
            if (tag === 'a') control.href = (el.getAttribute('href') || '').slice(0, 200);
            if (proxy) control.text = text;  // the card's words: the input itself has none
            if (proxy && tag === 'select') control.styled = true;  // chosen by setting its value (cdp_act)
            const chrome = inOpenPanel(el) ? ''
                : el.closest('footer, [role="contentinfo"]') ? 'footer'
                : el.closest('header, nav, [role="navigation"], [role="banner"], [role="menubar"]') ? 'nav' : '';
            if (chrome) control.region = chrome;
            // A copy of a page button in a bar pinned to the screen (a sticky 'Add to cart' bar that shows only once
            // the page's own button scrolls away): dom_elements keeps the page's own button instead.
            if (!chrome && !control.in_dialog && !control.in_popup && doc === document && tag !== 'a') {
                for (let n = el.parentElement; n && n !== document.body; n = n.parentElement) {
                    const pos = getComputedStyle(n).position;
                    if (pos === 'fixed' || pos === 'sticky') { control.pinned = true; break; }
                }
            }
            const box = (proxy || el).getBoundingClientRect();
            control.y = Math.round(box.top + (doc.defaultView || window).scrollY);
            const view = doc.defaultView || window;
            control.in_view = box.bottom > 0 && box.top < view.innerHeight && box.right > 0 && box.left < view.innerWidth;
            if (!chrome && doc === document && (text.length <= 25 || tag === 'a') && tag !== 'input' && tag !== 'select') {
                const card = cardOf(el);
                if (card && card.label && card.label !== text) { control.card = card.label; control.card_id = card.xpath; }
            }
            if (tag === 'select') {
                const opts = dropdownOptions(el), bad = opts.filter(o => o.reason);
                // Its real options (not the 'Please select' placeholder), so the model can name one.
                if (opts.length) control.options = opts.slice(0, 12).map(o => o.reason ? `${o.text} (${o.reason})` : o.text);
                if (bad.length) {
                    control.unavailable_options = bad.slice(0, 10).map(o => `${o.text} (${o.reason})`);
                    control.all_options_unavailable = bad.length === opts.length;
                    control.options_sold_out = bad.some(o => o.reason === 'sold out');
                }
            }
            if (doc === document && !inOpenPanel(el) && (tag === 'input' || tag === 'button' || control.role === 'button'
                || (tag === 'a' && !control.href)) && signupBlock(el)) control.newsletter = true;
            if (isChoice(el)) { control.choice = true; control.group = groupOf(el, doc); control.option = optionOf(el, doc); }
            const lookup = isLookup(el);
            if (lookup) control.lookup = lookup;
            if ((tag === 'input' || tag === 'textarea') && storeFinder(el)) control.store_finder = true;
            const error = fieldError(el, doc);
            if (error) control.error = error;
            if (!control.text && !control.label && (tag === 'a' || tag === 'button' || control.role === 'button'))
                control.text = logoName(el.querySelector('img')).slice(0, 100);
            if (!control.text && !control.label && (tag === 'button' || control.role === 'button'))
                control.text = iconName(el, doc).slice(0, 100);
            if (!control.text && !control.label && !control.option) continue;
            if (control.a11y_hidden) out.a11y_hidden_count++;
            out.controls.push(control);
        }
    }
    // An address finder drawn by a web component whose input sits in a closed shadow root (<gmp-place-autocomplete>
    // under 'Your set location *' on a cart that would not check out without a postcode): no input reaches the scan,
    // so the host is listed as the lookup field, and typing into it clicks it and types on the keyboard (cdp_act).
    for (const host of document.querySelectorAll('*')) {
        const tag = host.tagName.toLowerCase();
        if (!tag.includes('-') || !/autocomplete|address|postcode|location/.test(tag) || host.shadowRoot) continue;
        if (host.querySelector('input, textarea') || !vis(host) || host.closest('[aria-hidden="true"]')) continue;
        // The innermost component: a site's own wrapper elements around it are not fields.
        if (Array.from(host.querySelectorAll('*')).some(d => d.tagName.includes('-'))) continue;
        const box = host.getBoundingClientRect();
        if (box.width < 60 || box.height < 16 || box.height > 120) continue;
        let label = clean(host.getAttribute('placeholder') || host.getAttribute('aria-label') || '');
        for (let n = host, i = 0; !label && n && i < 4; n = n.parentElement, i++)
            for (let sib = n.previousElementSibling; sib && !label; sib = sib.previousElementSibling) {
                const t = clean(sib.innerText || '');
                if (/[a-z]/i.test(t)) label = t.slice(0, 60);  // not a lone '*' required mark
            }
        out.controls.push({ tag: 'input', type: 'text', role: '', text: '', label: label || 'Address or postcode',
                            value: '', lookup: true, closed_field: true, xpath: popupXpath(host), y: Math.round(box.top + scrollY),
                            in_view: box.bottom > 0 && box.top < innerHeight });
    }
    // Messages that belong to no field (Bunnings' red "Please select a shopping method" under two cards that are not
    // inputs, Myer's "Something went wrong, please retry."): alerts and error-styled boxes that hold no field, and any
    // visible text that reads as a form prompt or failure whatever its styling. Not a label, button or link ("Please
    // enter your mobile" as a label is not a message), not a field's own error, not a legend such as "Fields marked *
    // are required". Up to 4, the shorter kept when one contains another.
    const PAGE_ERROR = /please|required|must|select|choose|invalid|wrong|error|unable|cannot|can't|try again|retry|not available/i;
    const PAGE_PROMPT = /^(please (select|choose|enter|provide|pick|add|fill|complete)\b|.{0,60}\b(is|are) required\b|something went wrong|.{0,80}\b(please try again|please retry)\b)/i;
    const LEGEND = /\*|\bmarked\b|\bindicates?\b|\bdenotes?\b/i;
    const ownErrors = out.controls.map(c => (c.error || '').toLowerCase()).filter(e => e && e !== 'invalid');
    const pageErrors = [];
    const addPageError = raw => {
        const t = clean(raw).replace(/^[^a-z]+/i, ''), low = t.toLowerCase();
        if (t.length < 4 || t.length > 160 || LEGEND.test(t)) return;
        if (ownErrors.some(e => low === e || low.startsWith(e) || e.startsWith(low))) return;
        if (pageErrors.some(p => low.includes(p.toLowerCase()))) return;
        for (let i = pageErrors.length - 1; i >= 0; i--) if (pageErrors[i].toLowerCase().includes(low)) pageErrors.splice(i, 1);
        pageErrors.push(t);
    };
    const MESSAGE_BOX = '[role="alert"], [aria-live="assertive"], [class*="error" i], [id*="error" i], [data-error]';
    const NOT_MESSAGE = 'script, style, noscript, option, select, label, button, a';
    for (const doc of docs) {
        for (const n of doc.querySelectorAll(MESSAGE_BOX)) {
            if (pageErrors.length >= 12) break;
            if (n.matches(FIELDS) || n.querySelector(FIELDS) || n.closest(NOT_MESSAGE) || !vis(n)) continue;
            const t = errorText(n);
            if (t && PAGE_ERROR.test(t)) addPageError(t);
        }
    }
    // A same-origin frame's own validation text, in the boxes its form code uses besides alerts: a polite live region,
    // an 'invalid' / 'validation' / 'warning' class (a checkout frame's 'Next' did nothing with no alert outside).
    const FRAME_MESSAGE = '[aria-live], [class*="invalid" i], [class*="validation" i], [class*="warning" i], [class*="feedback" i]';
    for (const doc of docs.slice(1)) {
        for (const n of doc.querySelectorAll(FRAME_MESSAGE)) {
            if (pageErrors.length >= 12) break;
            if (n.matches(FIELDS) || n.querySelector(FIELDS) || n.closest(NOT_MESSAGE) || !vis(n)) continue;
            const t = errorText(n);
            if (t && PAGE_ERROR.test(t)) addPageError(t);
        }
    }
    let walked = 0;
    for (const doc of docs) {
        if (!doc.body) continue;
        const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT);
        for (let node = walker.nextNode(); node && walked < 20000 && pageErrors.length < 12; node = walker.nextNode(), walked++) {
            const own = clean(node.nodeValue);
            if (own.length < 4) continue;
            const parent = node.parentElement;
            if (!parent || parent.closest(NOT_MESSAGE)) continue;
            // The whole short line the text sits in: "Please select a <b>shopping method</b>".
            const line = clean(parent.innerText || '');
            const t = (line.length <= 160 ? line : own).replace(/^[^a-z]+/i, '');
            if (!PAGE_PROMPT.test(t) || !vis(parent)) continue;
            addPageError(t);
        }
    }
    out.page_errors = pageErrors.slice(0, 4);
    // A page-level alert tied to no field ('Please enter your delivery address to calculate shipping options' in a red
    // banner over the checkout's main column): an alert or live region, or a red banner, outside the page's chrome.
    // It is kept apart from the page errors (which stop at four), so the form state always shows it.
    const reddish = c => { const m = (c || '').match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?/);
        return !!m && (m[4] === undefined || Number(m[4]) > 0.2) && +m[1] >= 150 && +m[2] <= 110 && +m[3] <= 110; };
    const alerts = [];
    for (const n of document.querySelectorAll('[role="alert"], [aria-live="assertive"], [aria-live="polite"], [class*="alert" i], [class*="banner" i], [class*="notification" i], [class*="message" i]')) {
        if (alerts.length >= 3) break;
        if (n.closest(CHROME_SEL) || n.closest(NOT_MESSAGE) || n.matches(FIELDS) || n.querySelector(FIELDS) || !vis(n)) continue;
        const t = clean(n.innerText || '');
        if (t.length < 8 || t.length > 200 || alerts.some(a => a.includes(t) || t.includes(a))) continue;
        const s = getComputedStyle(n);
        const alertish = n.matches('[role="alert"], [aria-live]') || reddish(s.color) || reddish(s.backgroundColor)
            || reddish(s.borderLeftColor) || reddish(s.borderTopColor);
        if (alertish && PAGE_ERROR.test(t)) alerts.push(t);
    }
    if (alerts.length) out.page_alerts = alerts;
    // A delivery minimum the order is under (IKEA: 'Shop for $15 or more to qualify for delivery. Spend $8.01 more to
    // qualify for delivery'): only collection is open until it is met. Not a free-delivery nudge ('Spend $87 more to
    // get FREE standard delivery'), which delivery does not need.
    const DELIVERY_MIN = /(?:spend|add|shop for)\s+(?:another\s+)?\$\s?[\d,.]+(?:\s+or)?\s+more\s+to\s+(?:qualify\s+for|be\s+eligible\s+for|unlock|get)\s+(?!free)(?:home\s+|standard\s+)?delivery\b|minimum\s+(?:order|spend)\s+(?:of\s+)?\$\s?[\d,.]+\s+(?:is\s+required\s+)?(?:for|to\s+qualify\s+for)\s+(?!free)(?:home\s+)?delivery\b|order\s+must\s+include\s+\$\s?\d[\d,]*(?:\.\d{2})?(?:\s+or\s+more)?(?:\s+of\s+shippable\s+items)?|minimum\s+order\s+(?:of\s+|is\s+)?\$\s?\d[\d,]*(?:\.\d{2})?(?![\d,]|\.\d)(?!\s+(?:for|to\s+get|to\s+unlock)\s+free)/i;
    // A payment step whose heading is a styled <div> ('5. PAYMENT METHODS' in a checkout accordion) and whose options
    // are tiles the scan does not list: the text of the block right after the heading, if it shows (a collapsed
    // step's block is display: none, so it reads empty).
    const PAY_HEAD = /^\s*(?:\d+\.?\s*)?(?:(?:select|choose)\s+(?:(?:your|a)\s+)?|your\s+)?(?:secure\s+)?payment(?:\s+(?:method|methods|details|information|options?))?\s*:?\s*$/i;
    // The page's chrome, and a footer built from divs (a basket page's 'Payment options' logo row).
    const PAY_SKIP = CHROME_SEL + ', [class*="footer" i], [id*="footer" i]';
    const payWalker = document.body ? document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT) : null;
    for (let node = payWalker && payWalker.nextNode(), n = 0; node && n < 20000; node = payWalker.nextNode(), n++) {
        if (!PAY_HEAD.test(node.nodeValue || '') || !node.parentElement || !vis(node.parentElement)) continue;
        // A footer's 'Payment Options' link or a carousel card is the site telling you how you can pay, not a
        // checkout's payment step: two home pages ended their runs as DONE before the first step.
        if (node.parentElement.closest(PAY_SKIP) || inCarousel(node.parentElement)) continue;
        let head = node.parentElement;
        while (head.parentElement && head !== document.body && !head.nextElementSibling) head = head.parentElement;
        const block = head.nextElementSibling;
        const text = block && vis(block) ? clean(block.innerText || '').slice(0, 1500) : '';
        if (text) { out.payment_section = text; break; }
    }
    // Logos in a payment block ('.payment-options' tiles that carry no text): what payment_options reads beside the
    // controls, under a payment heading only (a footer's 'We accept' logos have none).
    const logos = new Set();
    for (const img of document.querySelectorAll('[class*="payment" i] img, [id*="payment" i] img')) {
        if (logos.size >= 20) break;
        if (img.closest(PAY_SKIP) || inCarousel(img)) continue;  // a footer's 'we accept' row
        const name = vis(img) ? logoName(img) : '';
        if (name) logos.add(name.slice(0, 80));
    }
    if (logos.size) out.payment_logos = [...logos];
    // The item went in (dom_elements.ADDED_STATE): a bag panel with no dialog role, a header mini-bag, or the message
    // under a greyed-out add button. And the page's cart link, for when no bag control is listed.
    const ADDED = /\badded\s+to\s+(?:your\s+|my\s+|the\s+)?(?:shopping\s+)?(?:cart|bag|basket|trolley)\b|\bit'?s\s+in\s+(?:the|your)\s+(?:bag|cart|basket|trolley)\b|\b(?:items?\s+)?successfully\s+added\b|\bmaximum\s+quantity\b.{0,40}?\bin\s+your\s+(?:bag|cart|basket|trolley)\b/i;
    const added = clean(document.body ? document.body.innerText : '').slice(0, 30000).match(ADDED);
    if (added) out.added_to_cart = added[0];
    for (const a of document.querySelectorAll('a[href]')) {
        let path = '';
        try { path = new URL(a.href, location.href).pathname; } catch (e) { continue; }
        if (/(?:^|\/)(?:shopping[-_]?)?(?:cart|bag|basket|trolley)(?:\/|\.\w+)?$/i.test(path)) { out.cart_href = a.href; break; }
    }
    // And its checkout link, visible or not: a cart page can keep its own 'Checkout' hidden (visibility: hidden, no
    // size) while the bag drawer's copy does nothing for us, so the run sat on the cart with no way on.
    for (const a of document.querySelectorAll('a[href]')) {
        let url = null;
        try { url = new URL(a.href, location.href); } catch (e) { continue; }
        if (url.origin === location.origin && /(?:^|\/)(?:secure[-_]?)?check[-_]?out\/?$/i.test(url.pathname)) { out.checkout_href = url.href; break; }
    }
    const bodyText = clean(document.body ? document.body.innerText : '').slice(0, 30000);
    // A cart's delivery line that names its minimum another way ('Delivery to 2615 Available when you spend $8.50 or
    // more'), and the bag's subtotal, so the form state can say how many of the item reach it.
    const SPEND_MIN = /available\s+when\s+you\s+spend\s+\$\s?[\d,.]+(?:\s*\$\s?[\d,.]+)?\s+or\s+more/i;
    // A page that asks to be refreshed or retried ('Unable to check stock. Refresh to try again.').
    const RETRY = /[^.!?]{0,60}\b(?:refresh\s+(?:the\s+page\s+)?to\s+try\s+again|please\s+(?:refresh|retry|try\s+again)|went\s+wrong,?\s+please\s+(?:retry|try\s+again)|something\s+went\s+wrong|try\s+again\s+later)\b[^.!?]{0,20}[.!?]?/i;
    const retry = bodyText.match(RETRY);
    if (retry) out.retry_message = retry[0].trim().slice(0, 120);
    // A line saying the bag cannot be delivered, wherever it sits ('All products in your bag are unavailable for Ship
    // To Address' in red under a saved address card; a delivery tile's '1/1 items unavailable').
    const UNDELIVERABLE = /[^.!?\n]{0,60}(?:unavailable\s+for\s+(?:ship(?:ping)?|deliver(?:y)?)\b|not\s+available\s+for\s+(?:home\s+)?delivery|(?:cannot|can'?t)\s+be\s+(?:shipped|delivered)|\b\d+\s*\/\s*\d+\s+items?\s+unavailable\b)[^.!?\n]{0,40}/i;
    const undeliverable = bodyText.match(UNDELIVERABLE);
    if (undeliverable) out.undeliverable = undeliverable[0].trim().slice(0, 140);
    const minimum = bodyText.match(DELIVERY_MIN) || bodyText.match(SPEND_MIN);
    if (minimum) out.delivery_minimum = minimum[0];
    const subtotal = bodyText.match(/\bsub-?\s?total\b[^$\d]{0,40}\$\s?([\d,]+(?:\.\d{2})?)/i);
    if (subtotal) out.subtotal = subtotal[1].replace(/,/g, '');
    const overlaySel = '[role="dialog"], [aria-modal="true"], [class*="popup" i], [class*="modal" i], '
        + '[class*="newsletter" i], [id*="klaviyo" i], [class*="cookie" i], [id*="cookie" i], [id*="consent" i], '
        + '[class*="consent" i], [class*="age-gate" i], [id*="onetrust" i]';
    for (const el of document.querySelectorAll(overlaySel)) {
        const r = el.getBoundingClientRect();
        if (vis(el) && r.width > 120 && r.height > 50) {
            out.overlay = true;
            if (el.matches('[role="dialog"], [aria-modal="true"]')) {
                out.dialogs++;
                if (!out.overlay_long) out.overlay_long = clean(el.innerText).slice(0, 400);
            }
        }
    }
    if (popups.length) {
        out.overlay = true; out.overlay_text = popups[0].text; out.popup_controls = popups[0].controls.slice(0, 12);
        out.overlay_long = popups[0].long;
    }
    // A checkout progress indicator ('1 Bag ● 2 Deliver/Collect ○ 3 Address ○ 4 Payment'): a short step list that
    // names Payment and at least two other checkout steps. A checkout step whose address says nothing of checkout
    // (a '/default.aspx?action=delivery' page) is still a checkout step.
    const STEP_WORDS = [/\b(?:bag|cart|basket|trolley)\b/i, /\b(?:deliver(?:y)?|shipping|collect(?:ion)?)\b/i,
        /\b(?:address|details|customer|contact|information)\b/i, /\b(?:review|confirm(?:ation)?)\b/i];
    for (const el of document.querySelectorAll('ol, ul, nav, [class*="progress" i], [class*="stepper" i], [class*="steps" i], [aria-label*="progress" i], [aria-label*="step" i]')) {
        if (!vis(el) || el.closest('footer, [class*="footer" i]')) continue;
        const t = clean(el.innerText || '');
        if (t.length < 12 || t.length > 160 || !/\bpayment\b/i.test(t)) continue;
        if (STEP_WORDS.filter(w => w.test(t)).length >= 2) { out.checkout_progress = t.slice(0, 120); break; }
    }
    const headings = Array.from(document.querySelectorAll('h1, h2, [role="heading"]')).filter(vis);
    out.headings = headings.map(h => clean(h.innerText).slice(0, 80)).filter(Boolean).slice(0, 8);
    out.headings_stable = headings.filter(h => !inCarousel(h)).map(h => clean(h.innerText).slice(0, 80))
        .filter(Boolean).slice(0, 8);
    out.text_len = document.body ? document.body.innerText.length : 0;
    let carouselText = 0;
    try {
        for (const c of document.querySelectorAll(CAROUSEL))
            if (!c.parentElement || !inCarousel(c.parentElement)) carouselText += (c.innerText || '').length;
    } catch (e) {}
    out.text_len_stable = Math.max(0, out.text_len - carouselText);
    return out;
})()"""
)

# The observe() instruction is built from these parts. `OBSERVE_INSTRUCTION` is the default; an archetype can swap
# the form clause and the leave-out list (`observe_instruction` in archetype.py, beside the other per-archetype text).
OBSERVE_LEAD = (
    "Find the elements a shopper would interact with next to move this purchase or booking towards checkout. "
    "First, the close/accept/dismiss button of any cookie banner, popup or modal covering the page. Then the "
    "options of any open suggestion or autocomplete list under a field (the first matching one first). "
)
OBSERVE_FORM = (
    "Then, if the page has a main search or booking form (from/to, destination, dates, guests, passengers, "
    "location), EVERY field of that form, including ones already filled and fields that look like buttons (e.g. "
    "'Select dates'), and its submit button. "
)
OBSERVE_CTA = (
    "Then the primary call-to-action buttons (Continue, Next, Checkout, Add to cart, Buy now, Select, Book), "
    "required form fields or option choices still empty, open date-picker days, and sign-in or 'continue as guest' "
    "choices. "
)
OBSERVE_LEAVE_OUT = (
    "Leave out navigation menus, header and footer links, log in / account, cart, help, language or region, and "
)
OBSERVE_LIMIT = "Return at most 15 elements, most important first."
OBSERVE_INSTRUCTION = (
    f"{OBSERVE_LEAD}{OBSERVE_FORM}{OBSERVE_CTA}{OBSERVE_LEAVE_OUT}promotional banners or deal tiles. {OBSERVE_LIMIT}"
)


DESCRIBE_LIMIT = 15  # observed elements shown to the model (and checked for clickability)
# Visible controls in open shadow roots that make a step ask observe(), which reads the accessibility tree and so sees
# them, instead of building the list from the scan, which cannot act on them.
SHADOW_CONTROLS_FOR_OBSERVE = 5
FEW_ELEMENTS_BESIDE_A_FRAME = 6  # a page that is a header around another site's checkout frame


@dataclass
class Observation:
    """What the page offers right now: the model's observed actions plus a deterministic DOM scan."""

    actions: list[Any] = field(
        default_factory=list
    )  # stagehand Action objects (selector, description, method, arguments)
    dom: dict[str, Any] = field(default_factory=dict)  # JS_SCAN output
    url: str = ""
    unavailable: dict[int, str] = field(default_factory=dict)  # action index -> why it cannot be chosen
    blocked: dict[int, str] = field(default_factory=dict)  # action index -> why it cannot be clicked (JS_CLICKABLE)
    twins: dict[int, str] = field(default_factory=dict)  # action index -> xpath of the visible twin of a hidden element
    describe_limit: int = DESCRIBE_LIMIT  # how many actions the decision prompt lists (all of a DOM-built list)

    @property
    def controls(self) -> list[dict[str, Any]]:
        return list(self.dom.get("controls") or [])

    def describe(self, limit: int | None = None) -> str:
        """Numbered list of the observed actions, for the decision prompt. An unavailable option is flagged as such;
        otherwise an element that cannot be clicked (covered, off-screen, hidden) is flagged NOT CLICKABLE."""
        lines = []
        for index, action in enumerate(self.actions[: limit or self.describe_limit]):
            method = getattr(action, "method", "") or ""
            flag = ""
            if index in self.unavailable:
                flag = f" [UNAVAILABLE: {self.unavailable[index]}; do not choose]"
            elif index in self.blocked:
                flag = f" [NOT CLICKABLE: {not_clickable_hint(self.blocked[index])}]"
            lines.append(f"[{index}] {getattr(action, 'description', '')} ({method}){flag}")
        return "\n".join(lines) or "(no elements observed)"


UNDER_SUGGESTIONS = "under an open suggestion list"  # JS_CLICKABLE's reason for a control an address list lies over
SUGGESTIONS_COVER = (
    "a suggestion list covers this button ({first}); pick the suggestion that matches the address, or press Escape "
    "to close the list first"
)
OFF_SCREEN = "off-screen"  # JS_CLICKABLE's reasons for an element past the viewport's or a clipping box's edge
OFF_SCREEN_IN_CAROUSEL = "off-screen in a carousel"


def is_off_screen(reason: str) -> bool:
    """The JS_CLICKABLE reason is either off-screen reason (in a carousel or not)."""
    return reason.startswith(OFF_SCREEN)


def not_clickable_hint(reason: str) -> str:
    """The NOT CLICKABLE flag's text for a JS_CLICKABLE reason."""
    if reason.startswith(UNDER_SUGGESTIONS):
        return f"{reason}: pick a suggestion or press Escape first; do not choose"
    if reason.startswith("covered by"):
        return f"{reason}; do not choose"  # not 'close that first': a cart drawer is used, not closed
    if reason == OFF_SCREEN_IN_CAROUSEL:
        return "off-screen in a carousel; do not choose"
    if is_off_screen(reason):
        return "off-screen (a closed panel or hidden section); do not choose"
    return f"{reason}; do not choose"


async def scan_dom(page: Any) -> dict[str, Any]:
    scanned = await safe_evaluate(page, JS_SCAN, default={})
    return scanned if isinstance(scanned, dict) else {}


JS_FRAME_POPUP_BACKDROP = r"""(() => {
    // A point on the fixed box that holds the popup's frame, outside the frame itself: its dimmed backdrop.
    for (const f of document.querySelectorAll('iframe')) {
        let fixed = null;
        for (let n = f.parentElement; n && n !== document.body; n = n.parentElement)
            if (getComputedStyle(n).position === 'fixed') { fixed = n; break; }
        if (!fixed) continue;
        const w = fixed.getBoundingClientRect(), r = f.getBoundingClientRect();
        for (const [x, y] of [[w.left + 12, w.top + 12], [w.right - 12, w.bottom - 12], [w.left + 12, w.bottom - 12]]) {
            if (x >= r.left && x <= r.right && y >= r.top && y <= r.bottom) continue;
            const hit = document.elementFromPoint(x, y);
            if (hit && fixed.contains(hit) && !hit.closest('a, button, input')) return { x, y };
        }
    }
    return null;
})()"""
_ASKED_FRAME_POPUP: set[str] = set()


async def _dismiss_frame_popup(page: Any) -> bool:
    """A popup in another site's frame, closed without a model call: Escape, then a click on its backdrop beside the
    frame. True once the scan no longer finds it. (observe() for its close button read the whole page each time:
    ~46k tokens a call, four calls, the run's budget.)"""
    with contextlib.suppress(*BROWSER_ERRORS):
        await page.key_press("Escape")
    await asyncio.sleep(0.8)
    if not (await scan_dom(page)).get("frame_popup"):
        log.info("  the popup in a frame closed on Escape")
        return True
    point = await safe_evaluate(page, JS_FRAME_POPUP_BACKDROP, default=None)
    if isinstance(point, dict):
        try:
            await page.click(float(point["x"]), float(point["y"]))
        except BROWSER_ERRORS:
            return False
        await asyncio.sleep(0.8)
        if not (await scan_dom(page)).get("frame_popup"):
            log.info("  the popup in a frame closed on a click beside it")
            return True
    return False


async def _first_ask_on(page: Any) -> bool:
    """True the first time per page address: observe() is asked for a frame popup's close button once per page."""
    try:
        url = str(await page.url())
    except BROWSER_ERRORS:
        url = ""
    if url in _ASKED_FRAME_POPUP:
        return False
    _ASKED_FRAME_POPUP.add(url)
    return True


FRAME_POPUP_INSTRUCTION = "Find the close (X) or 'No thanks' button of the popup shown over the page"


async def _frame_popup_close(stagehand: Any, options: dict[str, Any]) -> list[Any]:
    """A popup drawn in another site's frame covers the page: observe() reads frames, so it is asked for that popup's
    close button alone, put first among the scan's elements. Empty if it finds none."""
    log.info("  a popup in a frame covers the page; asking observe() for its close button")
    try:
        result = await with_frame_retry(lambda: stagehand.observe(FRAME_POPUP_INSTRUCTION, **options), "observe")
    except BROWSER_ERRORS as error:
        log.warning("  observe failed (%s)", str(error)[:160])
        return []
    return list(result.data or [])[:2]


def _frame_listed(action: Any, dom: dict[str, Any]) -> bool:
    """The action is a same-origin frame's control the scan gave a deep xpath (so the scan's list can act on it)."""
    xpath = str(getattr(action, "selector", "") or "").removeprefix("xpath=")
    return any(c.get("in_frame") and c.get("xpath") == xpath for c in dom.get("controls") or [] if isinstance(c, dict))


async def _scan_actions(
    stagehand: Any, page: Any, dom: dict[str, Any], options: dict[str, Any], frame_page: bool = False
) -> tuple[dict[str, Any], list[Any]]:
    """The element list built from the scan (and the scan, read again after a frame popup closed), or an empty list
    when observe() must be asked: controls in shadow DOM, or a frame that holds the page (now, or earlier on this
    page: `frame_page`)."""
    shadow = int(dom.get("shadow_controls") or 0)
    actions: list[Any] = dom_actions(dom, DOM_CANDIDATES) if shadow < SHADOW_CONTROLS_FOR_OBSERVE else []
    if dom.get("opaque_frame") and len(actions) < FEW_ELEMENTS_BESIDE_A_FRAME:
        log.info("  a large frame the scan cannot read fills the page (%d other elements); asking observe()",
                 len(actions))  # fmt: skip
        actions = []
    if actions and (frame_page or frame_holds_page(dom)) and not any(_frame_listed(a, dom) for a in actions):
        log.info("  a frame holds the page's own controls and the page beside it has few of its own; asking observe()")
        actions = []
    if actions and dom.get("frame_popup"):
        if await _dismiss_frame_popup(page):
            dom = await scan_dom(page)
            actions = dom_actions(dom, DOM_CANDIDATES) if shadow < SHADOW_CONTROLS_FOR_OBSERVE else []
        elif await _first_ask_on(page):
            actions = [*(await _frame_popup_close(stagehand, options)), *actions]
    return dom, actions


async def cdp_observe(
    stagehand: Any, page: Any, instruction: str = OBSERVE_INSTRUCTION, *, from_dom: bool = False,
    frame_page: bool = False, **options: Any,
) -> Observation:
    """The page's actionable elements plus the DOM scan.

    `from_dom`: the elements come from the scan itself (dom_elements.py), with no model call; observe() is asked only
    when the scan offers no usable element (a page drawn in frames or a canvas, or one whose frame held the page
    earlier: `frame_page`). Otherwise observe() with frame-retry;
    an observe that fails outright leaves `actions` empty."""
    options.setdefault("timeout", 90_000)
    dom = await scan_dom(page) if from_dom else None
    shadow = int((dom or {}).get("shadow_controls") or 0)
    dom, actions = await _scan_actions(stagehand, page, dom, options, frame_page) if dom else (dom, [])
    from_scan = bool(from_dom and actions)
    if from_scan:
        log.debug("  elements from the DOM scan: %d (no observe call)", len(actions))
    else:
        if from_dom and shadow >= SHADOW_CONTROLS_FOR_OBSERVE:
            log.info("  %d controls are in shadow DOM, which the scan cannot act on; asking observe()", shadow)
        elif from_dom:
            log.info("  the DOM scan offers no usable element; asking observe()")
        try:
            result = await with_frame_retry(lambda: stagehand.observe(instruction, **options), "observe")
            actions = list(result.data or [])
        except BROWSER_ERRORS as error:
            log.warning("  observe failed (%s); deciding from the DOM scan alone", str(error)[:160])
            actions = []
        dom = await scan_dom(page)
    dom = dom or {}
    limit = max(len(actions), DESCRIBE_LIMIT) if from_dom else DESCRIBE_LIMIT
    try:
        url = await page.url()
    except BROWSER_ERRORS:
        url = str(dom.get("url") or "")
    log.debug(
        "  observe: %d actions, %d DOM controls, a11y_hidden_count=%s, dialogs=%s, overlay=%s",
        len(actions), len(dom.get("controls") or []), dom.get("a11y_hidden_count"), dom.get("dialogs"),
        dom.get("overlay"),
    )  # fmt: skip
    actions, unavailable, blocked, twins = await _checked_list(page, actions, limit, from_scan)
    actions, unavailable, blocked, twins = await with_cover_closes(page, actions, unavailable, blocked, twins, dom)
    limit = max(len(actions), DESCRIBE_LIMIT) if from_scan else limit
    if blocked:
        log.debug("  not clickable: %s", "; ".join(
            f"[{i}] {_short_description(actions[i])!r} {r}" for i, r in sorted(blocked.items()) if i < len(actions)
        ))  # fmt: skip
    if twins:
        log.debug("  hidden copies with a visible twin: %s", "; ".join(
            f"[{i}] {_short_description(actions[i])!r} -> {x}" for i, x in sorted(twins.items()) if i < len(actions)
        ))  # fmt: skip
    mark_not_clickable(dom, actions, blocked)
    observed = Observation(actions=actions, dom=dom, url=url, unavailable=unavailable, blocked=blocked, twins=twins,
                           describe_limit=limit)  # fmt: skip
    log.debug("  observed elements:\n%s", observed.describe())  # the only record of what the model was offered
    return observed


def mark_not_clickable(dom: dict[str, Any], actions: list[Any], blocked: dict[int, str]) -> None:
    """Feed the clickable check back into the scan: a control it found hidden or off-screen carries `not_clickable`
    (its reason), so the form and stage checks do not count it. A covered control is left alone: it is there, under a
    pop-up. (A hidden sign-up pop-up's name, email and mobile fields made a collection page read as a checkout.)"""
    reasons = {
        str(getattr(actions[i], "selector", "") or "").removeprefix("xpath="): reason
        for i, reason in blocked.items()
        if i < len(actions) and not reason.startswith(("covered by", UNDER_SUGGESTIONS))
    }
    for control in dom.get("controls") or []:
        if isinstance(control, dict) and (reason := reasons.get(str(control.get("xpath") or ""))):
            control["not_clickable"] = reason


MAX_FLAGGED = 5  # NOT CLICKABLE entries kept in a DOM-built list: covered or off-screen cards took 20 of 40 places
DOM_CANDIDATES = 2 * MAX_ELEMENTS  # ranked controls checked for clickability before the list is cut to MAX_ELEMENTS


def cap_flagged(
    actions: list[Any], unavailable: dict[int, str], blocked: dict[int, str], twins: dict[int, str],
    limit: int = MAX_ELEMENTS, max_flagged: int = MAX_FLAGGED,
) -> tuple[list[Any], dict[int, str], dict[int, str], dict[int, str]]:
    """The first `limit` actions in rank order, keeping at most `max_flagged` of those that cannot be clicked, with the
    unavailable / blocked / twin maps re-indexed to the kept list."""
    kept: list[int] = []
    flagged = 0
    for index in range(len(actions)):
        if len(kept) >= limit:
            break
        if index in blocked:
            if flagged >= max_flagged:
                continue
            flagged += 1
        kept.append(index)
    where = {old: new for new, old in enumerate(kept)}

    def remap(found: dict[int, str]) -> dict[int, str]:
        return {where[i]: v for i, v in found.items() if i in where}

    return [actions[i] for i in kept], remap(unavailable), remap(blocked), remap(twins)


async def _checked_list(
    page: Any, actions: list[Any], limit: int, from_scan: bool
) -> tuple[list[Any], dict[int, str], dict[int, str], dict[int, str]]:
    """The actions with their clickable checks; a list built from the scan is cut to MAX_ELEMENTS (cap_flagged)."""
    unavailable, blocked, twins = await actions_checked(page, actions, limit)
    if from_scan:
        return cap_flagged(actions, unavailable, blocked, twins)
    return actions, unavailable, blocked, twins


def _short_description(action: Any, limit: int = 50) -> str:
    """An observed action's description for the log, cut to `limit` characters."""
    text = " ".join(str(getattr(action, "description", "") or "").split()) or "(no description)"
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


MOVING = "moving"
MOVING_RECHECK_S = 0.4  # how long a sliding drawer or fading panel gets to come to rest before it is checked again


async def actions_checked(
    page: Any, actions: list[Any], clickable_limit: int = DESCRIBE_LIMIT
) -> tuple[dict[int, str], dict[int, str], dict[int, str]]:
    """In one evaluate: which observed actions are unavailable options (all of them), which of the first
    `clickable_limit` cannot be clicked (JS_CLICKABLE), and which of those are hidden copies of one visible, clickable
    twin (the twin's xpath; not flagged), each by index. Main-frame xpaths only.

    An element still moving (a cart drawer sliding in) is not judged where it is: the whole list is checked once
    more after MOVING_RECHECK_S, and whatever is still moving then counts as clickable."""
    xpaths = [_xpath(str(getattr(a, "selector", "") or "")) or "" for a in actions]
    if not any(xpaths):
        return {}, {}, {}
    script = f"{JS_ELEMENTS_CHECKED}({json.dumps(xpaths)}, {int(clickable_limit)})"
    found = await safe_evaluate(page, script, default=[])
    if isinstance(found, list) and any(isinstance(p, list) and len(p) >= 2 and p[1] == MOVING for p in found):
        log.debug("  clickable check: an element is still moving; checking again in %.1fs", MOVING_RECHECK_S)
        await asyncio.sleep(MOVING_RECHECK_S)
        found = await safe_evaluate(page, script, default=[])
    unavailable: dict[int, str] = {}
    blocked: dict[int, str] = {}
    twins: dict[int, str] = {}
    for index, entry in enumerate(found if isinstance(found, list) else []):
        if isinstance(entry, list) and len(entry) >= 2:
            if entry[0]:
                unavailable[index] = str(entry[0])
            if entry[1] and entry[1] != MOVING:
                blocked[index] = str(entry[1])
            if len(entry) >= 3 and entry[2]:
                twins[index] = str(entry[2])
    return unavailable, blocked, twins


async def action_blocked(page: Any, action: Any) -> str:
    """Why one action's element cannot be clicked (JS_CLICKABLE), '' if it can or cannot be found."""
    return (await actions_checked(page, [action], clickable_limit=1))[1].get(0, "")


COVER_CLOSE = re.compile(r"\(its close: '(.+?)'\)$")
COVER_TEXT = re.compile(r"^covered by '(.*?)'(?: \(its close: '.+?'\))?$")
# The close control a NOT CLICKABLE note names: a close control by that name inside a fixed or sticky box (or drawn
# over one). Its xpath, or ''.
JS_FIND_COVER_CLOSE = (
    "((name) => {"
    + JS_CLOSE_CONTROL
    + r"""
    const label = c => {
        const own = (c.innerText || '').replace(/\s+/g, ' ').trim();
        const aria = (c.getAttribute('aria-label') || c.getAttribute('title') || '').trim();
        return ((/[a-z0-9]/i.test(own) ? own : '') || aria || own || 'x').slice(0, 30);
    };
    const fixedBox = el => { for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
        const p = getComputedStyle(n).position; if (p === 'fixed' || p === 'sticky') return n; } return null; };
    const xpathOf = el => {
        const parts = [];
        for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
            let i = 1;
            for (let sib = n.previousElementSibling; sib; sib = sib.previousElementSibling) if (sib.tagName === n.tagName) i++;
            parts.unshift(`${n.tagName.toLowerCase()}[${i}]`);
        }
        return '/' + parts.join('/');
    };
    for (const c of document.querySelectorAll('button, [role="button"], a, [aria-label], ' + CLOSE_ICON)) {
        const b = c.getBoundingClientRect();
        if (b.width < 1 || b.height < 1 || !isCloseControl(c) || label(c) !== name || !fixedBox(c)) continue;
        // The outermost fixed box around it: the pop-up whose own controls are not 'covered' by it.
        let box = fixedBox(c);
        for (let n = box.parentElement; n && n.nodeType === 1; n = n.parentElement)
            if (['fixed', 'sticky'].includes(getComputedStyle(n).position)) box = n;
        return { xpath: xpathOf(c), box: xpathOf(box) };
    }
    return null;
})"""
)


async def with_cover_closes(
    page: Any, actions: list[Any], unavailable: dict[int, str], blocked: dict[int, str], twins: dict[int, str],
    dom: dict[str, Any] | None = None,
) -> tuple[list[Any], dict[int, str], dict[int, str], dict[int, str]]:
    """When a NOT CLICKABLE note names a cover's close ('covered by ... (its close: 'x')'), that close control is
    listed first, as its own entry, unless an entry already names it: the note told the model to click an 'x' that was
    never listed, and the model's 15 requests for it were refused as 'not on this page'."""
    covers: dict[str, str] = {}
    for reason in blocked.values():
        if (close := COVER_CLOSE.search(reason)) is not None and (over := COVER_TEXT.match(reason)) is not None:
            covers.setdefault(close.group(1), over.group(1))
    added: list[Any] = []
    listed = [str(getattr(a, "description", "") or "") for a in actions]
    selectors = {str(getattr(a, "selector", "") or "") for a in actions}
    for name, cover in covers.items():
        found = await safe_evaluate(page, f"{JS_FIND_COVER_CLOSE}({json.dumps(name)})", default=None)
        if not isinstance(found, dict) or not found.get("xpath"):
            continue
        xpath = str(found["xpath"])
        if dom is not None:  # for the model-free dismissal (navigator._dismiss_cover)
            dom.setdefault("cover_closes", []).append({"name": name, "cover": cover, "xpath": xpath,
                                                       "box": str(found.get("box") or "")})  # fmt: skip
        if f"xpath={xpath}" in selectors or any(d.startswith(f"'{name}'") for d in listed):
            continue
        from stagehand import Action  # noqa: PLC0415 - the same type the element lists are built from

        added.append(Action(selector=f"xpath={xpath}", description=f"'{name}' button (closes the pop-up '{cover[:40]}')",
                            method="click", arguments=[]))  # fmt: skip
    if not added:
        return actions, unavailable, blocked, twins
    shift = len(added)

    def moved(found: dict[int, str]) -> dict[int, str]:
        return {i + shift: v for i, v in found.items()}

    log.info("  Listed the cover's close control first: %s", ", ".join(repr(a.description) for a in added))
    return [*added, *actions], moved(unavailable), moved(blocked), moved(twins)


async def _refuse_if_blocked(page: Any, action: Any) -> None:
    """TargetNotClickable for a target covered by a popup or off-screen (a closed panel, or a carousel slide): the
    click would land on the popup or on nothing. Hidden targets are left to Stagehand (it may still reach them)."""
    reason = await action_blocked(page, action)
    name = _short_description(action)
    if reason.startswith(UNDER_SUGGESTIONS):
        log.info("  Not acting: %r is %s", name, reason)
        raise TargetNotClickable(SUGGESTIONS_COVER.format(first=reason[len(UNDER_SUGGESTIONS):].strip(" ()")))
    if reason.startswith("covered by"):
        log.info("  Not acting: %r is %s", name, reason)
        if (close := COVER_CLOSE.search(reason)) is not None:
            raise TargetNotClickable(
                f"the target is {reason}: click that box's close '{close.group(1)}' first, then this target again"
            )
        raise TargetNotClickable(f"the target is {reason}; choose an element that is not flagged NOT CLICKABLE")
    if reason == OFF_SCREEN_IN_CAROUSEL:
        log.info("  Not acting: %r is off-screen in a carousel", name)
        raise TargetNotClickable(
            "the target is off-screen in a carousel; choose a visible item or use the carousel's arrows"
        )
    if is_off_screen(reason):
        log.info("  Not acting: %r is off-screen", name)
        raise TargetNotClickable("the target is off-screen (likely a closed panel); choose a visible element")


async def actions_unavailable(page: Any, actions: list[Any]) -> dict[int, str]:
    """Which observed actions point at an option that cannot be chosen, by index (main-frame xpaths only)."""
    xpaths = [_xpath(str(getattr(a, "selector", "") or "")) or "" for a in actions]
    if not any(xpaths):
        return {}
    reasons = await safe_evaluate(page, f"{JS_ELEMENTS_UNAVAILABLE}({json.dumps(xpaths)})", default=[])
    if not isinstance(reasons, list):
        return {}
    return {i: str(r) for i, r in enumerate(reasons) if r}


# What makes two scans of the same screen differ; a11y_hidden is diagnostic only, not hashed.
HASHED_CONTROL_KEYS = (
    "tag", "role", "text", "label", "value", "checked", "disabled", "unavailable", "unavailable_options", "error",
)  # fmt: skip


def compute_dom_hash(observed: Observation | list[Any]) -> str:
    """A stable hash of what the user can interact with, for stagnation detection on SPAs.

    Built from the deterministic DOM scan (control text, label, value, checked/disabled state, dialogs, headings) so
    that the same screen always hashes the same even when the model's observe() returns a different subset. Filling
    a field, opening a drawer or ticking a box changes it. Controls, headings and text inside an auto-rotating
    carousel are left out (the scan's `in_carousel`, `headings_stable`, `text_len_stable`): the carousel changes them
    on its own, and that is not the page responding to a step. A bare list of observed actions is hashed by their
    normalised descriptions and selectors.
    """
    parts: list[str] = []
    if isinstance(observed, Observation) and observed.dom:
        dom = observed.dom
        for c in dom.get("controls") or []:
            if not c.get("in_carousel"):
                parts.append("|".join(str(c.get(k, "")) for k in HASHED_CONTROL_KEYS))
        parts.append(f"dialogs={dom.get('dialogs')}|overlay={dom.get('overlay')}")
        parts.extend(f"page_error={e}" for e in dom.get("page_errors") or [])
        parts.extend(dom.get("headings_stable", dom.get("headings")) or [])
        parts.append(f"text≈{int(dom.get('text_len_stable', dom.get('text_len')) or 0) // 50}")
    else:
        actions = observed.actions if isinstance(observed, Observation) else observed
        for action in actions:
            description = " ".join(str(getattr(action, "description", "")).lower().split())
            parts.append(f"{description}|{getattr(action, 'selector', '')}")
        parts.sort()
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Address lookups: the suggestion to pick and the 'Use this address' confirmation (no model call)
# ---------------------------------------------------------------------------
# A suggestion list is found from the field that was typed into, not by its class names (Myer's showed
# "1 Jeffcott Place, LATHAM ACT 2615" under the field and matched none of them), in this order:
#   aria      the field's (or its combobox wrapper's) aria-controls / aria-owns / aria-activedescendant
#   selector  the usual item markup: role=option, a listbox's items, Google's .pac-item, a 'suggestion' class
#   geometry  elements that appeared after typing (`mark_visible` ran just before), within 400 px below or above
#             the field and overlapping it horizontally
# Each route keeps only rows whose text contains `street` (case-insensitive): the innermost element showing it,
# widened to its row (an li / option / tr, or up while the parent shows no other match and stays short), up to 5,
# with an absolute xpath for acting on it. `confirm`: a visible button or link reading 'Use this address' / 'Yes, use
# this address' / 'Use suggested address' / 'Confirm address'. `manual`: an 'Enter address manually' / 'Can't find
# your address?' link near the field. `field`: the typed field's xpath, value, and whether it is an ARIA combobox
# that still has the focus (ArrowDown + Enter can pick its first suggestion).
CONFIRM_ADDRESS = re.compile(
    r"^(?:yes,?\s*)?use this address$|^use (?:the )?suggested address$|^confirm (?:the )?address$", re.IGNORECASE
)
MANUAL_ADDRESS = re.compile(
    r"(?:enter|add|type|input)\s+(?:(?:the|your|an|my)\s+)?(?:address\s+)?manually|manual(?:ly)?\s+(?:address|entry)"
    r"|(?:can'?t|can’t|cannot|unable\s+to|didn'?t|did\s+not)\s+(?:you\s+)?find\s+(?:your\s+|the\s+|my\s+)?address",
    re.IGNORECASE,
)
JS_MARK_VISIBLE = r"""(() => {
    const seen = new WeakSet();
    for (const el of document.querySelectorAll('*')) {
        const r = el.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) continue;
        if (el.checkVisibility && !el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
        seen.add(el);
    }
    window.__cnSeen = seen;
    return true;
})()"""
JS_ADDRESS_CONTROLS = r"""((street, confirmPattern, fieldXpath, manualPattern) => {
    const clean = s => (s || '').replace(/\s+/g, ' ').trim();
    const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
        return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity || '1') > 0.05; };
    const xpathOf = el => {
        const parts = [];
        for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
            let i = 1;
            for (let sib = n.previousElementSibling; sib; sib = sib.previousElementSibling) if (sib.tagName === n.tagName) i++;
            parts.unshift(`${n.tagName.toLowerCase()}[${i}]`);
        }
        return '/' + parts.join('/');
    };
    const byXpath = x => { if (!x) return null;
        try { return document.evaluate(x, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
        catch (e) { return null; } };
    const TEXT_INPUT = 'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="submit"])'
        + ':not([type="button"]), textarea';
    const want = String(street || '').toLowerCase();
    let field = byXpath(fieldXpath);
    if (field && field.nodeType === 1 && !field.matches(TEXT_INPUT)) field = field.querySelector(TEXT_INPUT);
    const active = document.activeElement;
    if (!field && active && active.matches && active.matches(TEXT_INPUT)) field = active;
    if (!field && want) field = Array.from(document.querySelectorAll(TEXT_INPUT))
        .find(i => vis(i) && String(i.value || '').toLowerCase().includes(want)) || null;

    const ROW = 'li, [role="option"], tr, .pac-item';
    const LIST = 'ul, ol, [role="listbox"], [role="list"], table, tbody';
    const shows = el => !!want && clean(el.innerText).toLowerCase().includes(want);
    const rowsOf = nodes => {
        // A hit whose text is a whole list (the dropdown around a row scrolled out of reach, Fantastic Furniture's
        // nine suburbs of 2615) is not a row: a row is a line or two, a list is many.
        const lines = el => (el.innerText || '').split('\n').filter(t => t.trim()).length;
        const hits = nodes.filter(el => el.nodeType === 1 && vis(el) && shows(el) && lines(el) <= 3
            && !(field && (el === field || el.contains(field))));
        const inner = hits.filter(el => !hits.some(o => o !== el && el.contains(o)));
        const out = [];
        for (let el of inner) {
            for (let p = el.parentElement; p && p !== document.body && !el.matches(ROW); p = p.parentElement) {
                if (p.matches(LIST) || clean(p.innerText).length > 160 || (field && p.contains(field))) break;
                if (inner.some(o => o !== el && p.contains(o))) break;
                el = p;
            }
            if (!out.includes(el)) out.push(el);
        }
        return out;
    };
    let route = '', rows = [];
    if (field) {
        const owners = [field, field.closest('[role="combobox"]')].filter(Boolean);
        const boxes = [];
        for (const owner of owners) for (const attr of ['aria-controls', 'aria-owns'])
            for (const id of (owner.getAttribute(attr) || '').split(/\s+/).filter(Boolean)) {
                const box = document.getElementById(id); if (box) boxes.push(box); }
        const activeId = field.getAttribute('aria-activedescendant');
        const activeItem = activeId ? document.getElementById(activeId) : null;
        if (activeItem) boxes.push(activeItem.closest(LIST) || activeItem.parentElement || activeItem);
        for (const box of boxes) for (const row of rowsOf([box, ...box.querySelectorAll('*')])) if (!rows.includes(row)) rows.push(row);
        if (rows.length) route = 'aria';
    }
    if (!rows.length) {
        const items = Array.from(document.querySelectorAll('[role="option"], [role="listbox"] li, .pac-item, [class*="suggestion" i]')).filter(vis);
        rows = items.filter(el => !items.some(o => o !== el && el.contains(o))).filter(shows)
            .filter(el => !(field && el.contains(field)));
        if (rows.length) route = 'selector';
    }
    if (!rows.length && field && window.__cnSeen) {
        const f = field.getBoundingClientRect();
        const near = el => { const r = el.getBoundingClientRect();
            const below = r.top >= f.top && r.top <= f.bottom + 400, above = r.bottom <= f.bottom && r.bottom >= f.top - 400;
            return (below || above) && r.left < f.right && r.right > f.left; };
        rows = rowsOf(Array.from(document.body.querySelectorAll('*')).filter(el => !window.__cnSeen.has(el) && near(el)));
        if (rows.length) route = 'geometry';
    }
    const suggestions = rows.slice(0, 5).map(el => ({ text: clean(el.innerText).slice(0, 80), xpath: xpathOf(el) }));

    const CONFIRM = new RegExp(confirmPattern, 'i'), MANUAL = new RegExp(manualPattern, 'i');
    const buttons = Array.from(document.querySelectorAll('button, [role="button"], a[href], a:not([href])[class*="btn" i], a:not([href])[class*="button" i], a:not([href])[onclick], a:not([href])[tabindex], a[role="link"], [role="link"], '
        + 'input[type="submit"], input[type="button"]')).filter(el => vis(el) && !el.disabled);
    const name = el => clean(el.innerText || el.value || el.getAttribute('aria-label'));
    const button = buttons.find(el => CONFIRM.test(name(el)));
    const confirm = button ? { text: name(button).slice(0, 60), xpath: xpathOf(button) } : null;
    const nearField = el => { if (!field) return true;
        const form = field.closest('form'); if (form && form.contains(el)) return true;
        const a = field.getBoundingClientRect(), b = el.getBoundingClientRect();
        return Math.abs((a.top + a.bottom) / 2 - (b.top + b.bottom) / 2) <= 600; };
    const link = buttons.find(el => MANUAL.test(name(el)) && nearField(el));
    const manual = link ? { text: name(link).slice(0, 60), xpath: xpathOf(link) } : null;
    const combobox = !!field && (field.getAttribute('role') === 'combobox' || field.hasAttribute('aria-autocomplete')
        || !!field.closest('[role="combobox"]'));
    return { suggestions, confirm, manual, route,
             field: field ? { xpath: xpathOf(field), value: String(field.value || ''), combobox,
                              focused: document.activeElement === field } : null };
})"""


async def mark_visible(page: Any) -> None:
    """Remember what is on screen now, so `address_controls` can tell which elements appeared after typing."""
    await safe_evaluate(page, JS_MARK_VISIBLE, default=None)


async def address_controls(page: Any, street: str = "", field_xpath: str = "") -> dict[str, Any]:
    """`JS_ADDRESS_CONTROLS` on the page: {'suggestions': [{text, xpath}...], 'confirm': {text, xpath} | None,
    'manual': {text, xpath} | None, 'route': 'aria' | 'selector' | 'geometry' | '', 'field': {...} | None}."""
    script = (
        f"{JS_ADDRESS_CONTROLS}({json.dumps(street)}, {json.dumps(CONFIRM_ADDRESS.pattern)}, "
        f"{json.dumps(field_xpath)}, {json.dumps(MANUAL_ADDRESS.pattern)})"
    )
    found = await safe_evaluate(page, script, default={})
    if not isinstance(found, dict):
        found = {}
    return {
        "suggestions": list(found.get("suggestions") or []),
        "confirm": found.get("confirm") or None,
        "manual": found.get("manual") or None,
        "route": str(found.get("route") or ""),
        "field": found.get("field") or None,
    }


# ---------------------------------------------------------------------------
# Acting
# ---------------------------------------------------------------------------
JS_ELEMENT_TEXT = r"""(xpath => {
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return null; }
    if (!el || el.nodeType !== 1) return null;
    const clean = s => (s || '').replace(/\s+/g, ' ').trim();
    const control = el.closest('button, a, [role="button"], input, select, textarea, label') || el;
    return clean([control.innerText, control.value, control.getAttribute('aria-label'), control.getAttribute('name'),
                  control.getAttribute('placeholder'), control.getAttribute('autocomplete'), control.getAttribute('id'),
                  control.getAttribute('title')].filter(Boolean).join(' | ')).slice(0, 300);
})"""
JS_ELEMENTS_UNAVAILABLE = (
    "(xpaths => {"
    + JS_UNAVAILABLE
    + r"""
    return xpaths.map(xpath => {
        if (!xpath) return '';
        let el = null;
        try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
        catch (e) { return ''; }
        if (!el || el.nodeType !== 1) return '';
        const control = el.closest('button, a, [role="button"], [role="option"], [role="radio"], input, select, label') || el;
        return unavailableReason(control) || (control !== el ? unavailableReason(el) : '');
    });
})"""
)
# Whether the option a dropdown choice names (by text or value) is unavailable: its reason, '' if not or not found.
# Whether an element can actually be clicked where it is: '' if so, else a short reason.
#   hidden      inert, display:none or invisible (an ancestor's opacity), visibility:hidden or no size
#   moving      it or an ancestor is in a running, finite animation or transition (a cart drawer sliding in): where
#               it is now is not where it will be. `actions_checked` waits and checks again, then never flags it.
#   off-screen  its centre is outside the viewport horizontally or outside an overflow:hidden/clip ancestor: a
#               closed off-canvas panel or drawer parked off the edge, a hidden section. Vertical position is ignored:
#               Stagehand scrolls an element into view before clicking.
#   off-screen in a carousel  the same, for a slide of a carousel that is itself on screen (its arrows can bring the
#               slide in): inside a CAROUSEL root, or clipped by a narrow, overflowing horizontal track of 3+ items.
#               A carousel inside a closed panel is plain off-screen. Kept strict: a false "carousel" sends the model
#               looking for arrows that do not exist.
#   covered by '<text>'  after scrolling it to the vertical centre, the point at its centre belongs to a fixed or
#               sticky element that does not contain it (a popup), and that is not part of the element's own fixed
#               box (a drawer's sticky header over its own close button). The scroll positions are restored.
#   under an open suggestion list ('<first option>')  the point at its centre belongs to a field's suggestion list
#               (a listbox, an autocomplete dropdown) laid over the form: a click there would pick a suggestion.
# aria-hidden alone does not count: a closed modal can leave it on a page whose controls still work.
JS_CLICKABLE = (
    JS_CAROUSEL
    + JS_CLOSE_CONTROL
    + r"""
    // The close control of a box covering the target: a close button inside it, else one drawn over its box (an 'x'
    // placed beside the banner rather than in it). Its name, or '' when it has none.
    const closeOf = (cover, doc) => {
        const name = c => {
            const own = (c.innerText || '').replace(/\s+/g, ' ').trim();
            const label = (c.getAttribute('aria-label') || c.getAttribute('title') || '').trim();
            return (/[a-z0-9]/i.test(own) ? own : '') || label || own || 'x';  // a worded label over a bare '×'
        };
        const shown = c => { const b = c.getBoundingClientRect(); return b.width >= 1 && b.height >= 1; };
        const QUERY = 'button, [role="button"], a, [aria-label], ' + CLOSE_ICON;
        for (const c of cover.querySelectorAll(QUERY)) if (shown(c) && isCloseControl(c)) return name(c).slice(0, 30);
        const r = cover.getBoundingClientRect();
        for (const c of doc.querySelectorAll(QUERY)) {
            if (!shown(c) || !isCloseControl(c)) continue;
            const b = c.getBoundingClientRect(), cx = (b.left + b.right) / 2, cy = (b.top + b.bottom) / 2;
            if (cx >= r.left && cx <= r.right && cy >= r.top && cy <= r.bottom) return name(c).slice(0, 30);
        }
        return '';
    };
    // A slide off-screen in a carousel that is on screen, `clipper` being the ancestor whose edge it is past (null:
    // the viewport's).
    const offScreenInCarousel = (el, clipper, view) => {
        const shown = n => { const r = n.getBoundingClientRect();
            return r.width >= 1 && r.height >= 1 && r.right > 0 && r.left < view.innerWidth; };
        const carousel = carouselOf(el);
        if (carousel) return shown(carousel);
        if (!clipper || clipper === el.ownerDocument.body || !shown(clipper)) return false;
        if (clipper.scrollWidth <= clipper.clientWidth + 1) return false;  // not a track holding more than it shows
        if (clipper.getBoundingClientRect().width >= 0.9 * view.innerWidth) return false;  // a page-wide wrapper
        for (let n = el.parentElement; n; n = n.parentElement) {
            if (n.childElementCount >= 3) return true;  // a row of slides
            if (n === clipper) break;
        }
        return false;
    };
    const SUGGESTION_LIST = '[role="listbox"], [role="option"], .pac-container, [class*="suggestion" i], [class*="autocomplete" i]';
    const UNDER_SUGGESTIONS = 'under an open suggestion list';  // UNDER_SUGGESTIONS
    const clickableReason = el => {
        if (!el || el.nodeType !== 1 || !el.isConnected) return '';
        const doc = el.ownerDocument, view = doc.defaultView;
        const clean = s => (s || '').replace(/\s+/g, ' ').trim();
        if (el.closest('[inert]')) return 'hidden';
        let opacity = 1;
        for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
            const s = view.getComputedStyle(n);
            if (s.display === 'none') return 'hidden';
            const own = parseFloat(s.opacity || '1');  // a transparent submit over its label: JS_OVERLAY_TARGET
            opacity *= own < 0.05 && n.matches('input[type="submit"], input[type="button"], input[type="image"], button, select, input[type="radio"], input[type="checkbox"]') ? 1 : own;
        }
        if (opacity < 0.02 || view.getComputedStyle(el).visibility === 'hidden') return 'hidden';
        const box = el.getBoundingClientRect();
        if (box.width < 1 || box.height < 1) return 'hidden';
        // Infinite animations (a spinner, a marquee) never settle, and a pseudo-element's own animation does not
        // move the element: neither counts.
        const moving = typeof doc.getAnimations === 'function' && doc.getAnimations().some(a => {
            const effect = a.effect, target = effect && effect.target;
            if (a.playState !== 'running' || !target || target.nodeType !== 1 || effect.pseudoElement) return false;
            const timing = typeof effect.getComputedTiming === 'function' ? effect.getComputedTiming() : {};
            return timing.iterations !== Infinity && (target === el || target.contains(el));
        });
        if (moving) return 'moving';
        let left = 0, right = view.innerWidth, clipLeft = null, clipRight = null;
        for (let n = el.parentElement; n && n !== doc.documentElement; n = n.parentElement) {
            const s = view.getComputedStyle(n);
            if (/^(hidden|clip)$/.test(s.overflowX)) {
                const r = n.getBoundingClientRect();
                if (r.left > left) { left = r.left; clipLeft = n; }
                if (r.right < right) { right = r.right; clipRight = n; }
            }
            if (s.position === 'fixed') break;  // nothing above a fixed box clips it
        }
        const cx = (box.left + box.right) / 2;
        if (cx < left || cx > right) {
            let carousel = false;
            try { carousel = offScreenInCarousel(el, cx < left ? clipLeft : clipRight, view); } catch (e) { carousel = false; }
            return carousel ? 'off-screen in a carousel' : 'off-screen';
        }
        if (el.getRootNode() !== doc) return '';  // inside a shadow root: the hit test below cannot tell
        const scrolled = [];
        for (let n = el.parentElement; n; n = n.parentElement) scrolled.push([n, n.scrollLeft, n.scrollTop]);
        const sx = view.scrollX, sy = view.scrollY;
        let reason = '';
        try {
            el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
            const r = el.getBoundingClientRect();
            const x = Math.min(Math.max((r.left + r.right) / 2, 0), view.innerWidth - 1);
            const y = Math.min(Math.max((r.top + r.bottom) / 2, 0), view.innerHeight - 1);
            const hit = doc.elementFromPoint(x, y);
            if (hit && hit !== el && !el.contains(hit) && !hit.contains(el)) {
                let cover = null;
                for (let n = hit; n && n.nodeType === 1; n = n.parentElement) {
                    const position = view.getComputedStyle(n).position;
                    if (position === 'fixed' || position === 'sticky') { cover = n; break; }
                }
                // A drawer's own fixed parts (a sticky header bar, a nested fixed footer) do not cover its buttons:
                // the cover sits inside the element's own fixed box. A full-screen app shell does not count as one.
                let own = null;
                for (let n = el.parentElement; n && n.nodeType === 1; n = n.parentElement) {
                    const position = view.getComputedStyle(n).position;
                    if (position === 'fixed' || position === 'sticky') { own = n; break; }
                }
                const ownBox = own ? own.getBoundingClientRect() : null;
                const shell = ownBox && ownBox.width * ownBox.height >= 0.95 * view.innerWidth * view.innerHeight;
                const selfCover = !!(cover && own && !shell && own.contains(cover));
                if (cover && !cover.contains(el) && !selfCover) {
                    const text = clean(cover.innerText || cover.getAttribute('aria-label') || '').slice(0, 40);
                    const framed = !text && cover.querySelector('iframe');
                    reason = `covered by '${text || (framed ? 'a popup in a frame; close it first' : 'a fixed element')}'`;
                    const close = closeOf(cover, doc);
                    if (close) reason += ` (its close: '${close}')`;
                }
                // An address field's suggestion list, laid over the form below it (not fixed, so not a cover above):
                // a click there picks a suggestion, not this control.
                const list = reason ? null : hit.closest(SUGGESTION_LIST);
                if (list && !list.contains(el)) {
                    const first = clean((list.querySelector('[role="option"], li') || list).innerText).slice(0, 40);
                    reason = `${UNDER_SUGGESTIONS} ('${first}')`;
                }
            }
        } finally {
            for (const [n, l, t] of scrolled) { if (n.scrollLeft !== l) n.scrollLeft = l; if (n.scrollTop !== t) n.scrollTop = t; }
            view.scrollTo({ left: sx, top: sy, behavior: 'instant' });
        }
        return reason;
    };
"""
)
# A hidden element's visible twin: many carts render a second, mobile-only 'Checkout' (display: none) beside the one
# on screen, and observe() may point at the hidden copy. The twin has the same tag (or role) and the same text (or
# aria-label). Only when exactly one such element is visible, and it is clickable, is it returned; else null.
JS_TWIN = r"""
    const twinXpath = el => {
        const parts = [];
        for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
            let i = 1;
            for (let sib = n.previousElementSibling; sib; sib = sib.previousElementSibling) if (sib.tagName === n.tagName) i++;
            parts.unshift(`${n.tagName.toLowerCase()}[${i}]`);
        }
        return '/' + parts.join('/');
    };
    const visibleTwin = el => {
        const control = el.closest('button, a, [role="button"], [role="link"], input, select, textarea') || el;
        const norm = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
        const nameOf = c => norm(c.textContent || c.value || '') || norm(c.getAttribute('aria-label'));
        const want = nameOf(control);
        if (!want) return null;
        const tag = control.tagName.toLowerCase(), role = control.getAttribute('role');
        const query = role ? `${tag}, [role="${role}"]` : tag;
        const shown = Array.from(control.ownerDocument.querySelectorAll(query)).filter(c => {
            if (c === control || c.contains(control) || control.contains(c) || nameOf(c) !== want) return false;
            const r = c.getBoundingClientRect();
            return r.width >= 1 && r.height >= 1;
        });
        if (shown.length !== 1 || clickableReason(shown[0]) !== '') return null;
        return twinXpath(shown[0]);
    };
"""
# Per xpath: [unavailable reason, not-clickable reason, visible twin's xpath]; the second and third only for the
# first `clickableCount` xpaths. A hidden element with one visible, clickable twin is not flagged: its twin is given.
JS_ELEMENTS_CHECKED = (
    "((xpaths, clickableCount) => {"
    + JS_UNAVAILABLE
    + JS_CLICKABLE
    + JS_TWIN
    + r"""
    return xpaths.map((xpath, i) => {
        if (!xpath) return ['', '', ''];
        let el = null;
        try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
        catch (e) { return ['', '', '']; }
        if (!el || el.nodeType !== 1) return ['', '', ''];
        const control = el.closest('button, a, [role="button"], [role="option"], [role="radio"], input, select, label') || el;
        let unavailable = unavailableReason(control) || (control !== el ? unavailableReason(el) : '');
        let blocked = '', twin = '';
        if (i < clickableCount) { try { blocked = clickableReason(el); } catch (e) { blocked = ''; } }
        if (blocked === 'hidden') {
            try { twin = visibleTwin(el) || ''; } catch (e) { twin = ''; }
            // A hidden copy of a usable button (a second 'ADD TO CART' kept for another layout) is not greyed out:
            // its visible twin is what is pressed.
            if (twin) { blocked = ''; unavailable = ''; }
        }
        return [unavailable, blocked, twin];
    });
})"""
)
JS_DROPDOWN_OPTION_UNAVAILABLE = (
    "((xpath, choice) => {"
    + JS_UNAVAILABLE
    + r"""
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return ''; }
    const before = el && el.nodeType === 1 ? el.previousElementSibling : null;
    const select = el && el.nodeType === 1 ? (el.tagName === 'SELECT' ? el : el.closest('select') || el.querySelector('select')
        || (before && before.tagName === 'SELECT' ? before : null)) : null;
    if (!select) return '';
    const want = String(choice || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const opts = dropdownOptions(select);
    const hit = opts.find(o => o.text.toLowerCase() === want || String(o.value).toLowerCase() === want)
        || opts.find(o => want && o.text.toLowerCase().startsWith(want));
    return hit ? hit.reason : '';
})"""
)
# Where a click on a quoted label really lands (Bunnings: observe() called the text block beside 'Continue to
# checkout', the one holding its Terms & Conditions link, "A button labeled 'Continue to checkout'", and the click
# opened the Terms page). null when the click is fine: no label quoted, a label about terms / privacy, the element is
# in a control named by a label (a name matches when it equals the label, or starts with it and is at most 30
# characters longer), it is in some other control (the other checks handle that), or it is plain text that looks
# clickable (a pointer cursor) or holds a control. Otherwise {what, legal, xpath, name}: `legal` when the element is
# a Terms / Privacy / Policy link or holds one, `xpath` the visible, enabled, non-legal button or link named by a
# label that is nearest to it ('' if none).
JS_CLICK_TARGET = (
    "((xpath, labels) => {"
    + JS_TWIN
    + r"""
    const norm = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const LEGAL = /terms|conditions|privacy|polic(y|ies)|legal/i;
    const wanted = labels.map(norm).filter(Boolean);
    if (!wanted.length || wanted.some(l => LEGAL.test(l))) return null;
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return null; }
    if (!el || el.nodeType !== 1) return null;
    const CONTROL = 'button, a[href], a:not([href])[class*="btn" i], a:not([href])[class*="button" i], a:not([href])[onclick], a:not([href])[tabindex], [role="button"], [role="link"], [role="tab"], [role="radio"], [role="option"], '
        + '[role="checkbox"], [role="menuitem"], input, select, textarea, label, summary';
    const BUTTON = 'button, a[href], a:not([href])[class*="btn" i], a:not([href])[class*="button" i], a:not([href])[onclick], a:not([href])[tabindex], [role="button"], input[type="submit"], input[type="button"]';
    const nameOf = c => norm(c.innerText || c.value || '') || norm(c.getAttribute('aria-label'));
    const named = c => { const n = nameOf(c); return wanted.some(l => n === l || (n.startsWith(l) && n.length - l.length <= 30)); };
    const shown = c => { const r = c.getBoundingClientRect(), s = getComputedStyle(c);
        return r.width >= 1 && r.height >= 1 && s.visibility !== 'hidden' && s.display !== 'none'; };
    const isLegal = c => c.matches('a, [role="link"]') && (LEGAL.test(nameOf(c)) || LEGAL.test(c.getAttribute('href') || ''));
    const control = el.closest(CONTROL);
    let what = '', legal = false;
    if (control) {
        if (named(control) || !isLegal(control)) return null;
        what = `the '${(control.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40)}' link`;
        legal = true;
    } else {
        const link = Array.from(el.querySelectorAll('a, [role="link"]')).find(a => shown(a) && isLegal(a));
        if (link) {
            what = `text holding the '${(link.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40)}' link`;
            legal = true;
        } else if (getComputedStyle(el).cursor === 'pointer' || el.querySelector(CONTROL)) {
            return null;
        } else {
            what = 'plain text';
        }
    }
    const box = el.getBoundingClientRect(), cx = box.left + box.width / 2, cy = box.top + box.height / 2;
    let best = null, bestDistance = Infinity;
    for (const c of document.querySelectorAll(BUTTON)) {
        if (c === el || !shown(c) || c.disabled || c.getAttribute('aria-disabled') === 'true' || isLegal(c) || !named(c)) continue;
        const r = c.getBoundingClientRect();
        const d = Math.hypot(r.left + r.width / 2 - cx, r.top + r.height / 2 - cy);
        if (d < bestDistance) { best = c; bestDistance = d; }
    }
    return { what, legal, xpath: best ? twinXpath(best) : '', name: best ? nameOf(best).slice(0, 60) : '' };
})"""
)
# The text field a typing step meant, when observe() named something that is not one (Bunnings: the search icon's
# <svg> inside the address combobox's wrapper; the fill "succeeded" and nothing was typed). '' when the element is a
# field itself (input, textarea, select, contenteditable), or no single field is near it: walking up from the element
# (at most 5 ancestors), the first box holding visible, enabled text fields gives the field if it holds exactly one,
# '' if it holds more (which one is meant is unknown).
JS_FIELD_FOR = (
    "(xpath => {"
    + JS_TWIN
    + r"""
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return ''; }
    if (!el || el.nodeType !== 1) return '';
    if (el.matches('input, textarea, select, [contenteditable]:not([contenteditable="false"])') || el.isContentEditable) return '';
    const TEXT = 'input:not([type]), input[type="text" i], input[type="search" i], input[type="email" i], '
        + 'input[type="tel" i], input[type="number" i], input[type="url" i], textarea, '
        + '[contenteditable]:not([contenteditable="false"])';
    const usable = f => { const r = f.getBoundingClientRect(), s = getComputedStyle(f);
        return r.width >= 1 && r.height >= 1 && s.visibility !== 'hidden' && s.display !== 'none'
            && !f.disabled && !f.readOnly && f.getAttribute('aria-disabled') !== 'true'; };
    for (let box = el, i = 0; box && box !== document.body && i <= 5; box = box.parentElement, i++) {
        const fields = Array.from(box.querySelectorAll(TEXT)).filter(usable);
        if (fields.length === 1) return twinXpath(fields[0]);
        if (fields.length > 1) return '';
    }
    return '';
})"""
)
# Whether the button (or link) an xpath names is disabled: natively, or by aria-disabled on it or its button.
JS_DISABLED = r"""(xpath => {
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return false; }
    if (!el || el.nodeType !== 1) return false;
    const control = el.closest('button, [role="button"], input[type="submit"], input[type="button"], a') || el;
    return !!(control.disabled || control.getAttribute('aria-disabled') === 'true');
})"""
# Whether the option an xpath names (or the choice control around it: JS_CHOICE's choiceOf) is chosen:
# {checked, name}. null when the element is missing, or is not one option of a pick-one group whose state the DOM
# shows: a radio, or a control with aria-checked / aria-selected / aria-pressed or a checked/unchecked data-state.
# A button picker that marks its choice only with a CSS class, a plain button in a <fieldset> and a stand-alone
# aria-pressed toggle (it toggles back like a checkbox) are not checked: their state cannot be read reliably.
JS_CHOICE_STATE = (
    "(xpath => {"
    + JS_CHOICE
    + r"""
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return null; }
    const choice = choiceOf(el);
    if (!choice || !isSingleChoice(choice)) return null;
    const tag = choice.tagName, role = choice.getAttribute('role') || '';
    const radio = tag === 'INPUT' && (choice.getAttribute('type') || '').toLowerCase() === 'radio';
    const stated = ['aria-checked', 'aria-selected'].some(a => choice.hasAttribute(a))
        || ['checked', 'unchecked', 'on', 'off'].includes(choice.getAttribute('data-state') || '')
        || (choice.hasAttribute('aria-pressed') && (role === 'radio' || role === 'option' || !!choice.closest(groupBox)));
    if (!radio && !stated) return null;
    const clean = s => (s || '').replace(/\s+/g, ' ').trim();
    const label = (choice.labels && choice.labels[0]) || choice.closest('label');
    const name = clean(choice.getAttribute('aria-label')) || (label ? clean(label.innerText) : '')
        || clean(radio ? '' : choice.value) || clean(choice.innerText) || clean(choice.value);
    return { checked: isChecked(choice), name: name.slice(0, 40) };
})"""
)
# One direct (JS) click on the choice control an xpath names: the radio or option itself, not the <span> inside it.
JS_CLICK_CHOICE = (
    "(xpath => {"
    + JS_CHOICE
    + r"""
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return false; }
    const choice = choiceOf(el);
    if (!choice || !isSingleChoice(choice)) return false;
    choice.click();
    return true;
})"""
)
JS_PAGE_STATE = r"""(() => {
    const text = document.body ? document.body.innerText : '';
    let hash = 0;
    for (let i = 0; i < text.length; i++) hash = (hash * 31 + text.charCodeAt(i)) | 0;
    return location.href + '|' + text.length + '|' + hash;
})()"""


def _xpath(selector: str) -> str | None:
    if not selector:
        return None
    if selector.startswith("xpath="):
        return selector.removeprefix("xpath=")
    return selector if selector.startswith("/") else None


async def element_text(page: Any, selector: str) -> str:
    """The live text/labels of the element a selector names (main frame only); '' when it cannot be read."""
    xpath = _xpath(selector)
    if not xpath:
        return ""
    value = await safe_evaluate(page, f"{JS_ELEMENT_TEXT}({json.dumps(xpath)})", default="")
    return value if isinstance(value, str) else ""


async def element_disabled(page: Any, selector: str) -> bool:
    """True when the element a selector names is a disabled button (main frame only)."""
    xpath = _xpath(selector)
    if not xpath:
        return False
    return bool(await safe_evaluate(page, f"{JS_DISABLED}({json.dumps(xpath)})", default=False))


async def choice_state(page: Any, selector: str) -> dict[str, Any] | None:
    """{'checked': bool, 'name': str} for one option of a pick-one group (a size, a colour, a shipping method) whose
    chosen state the DOM shows, the element itself or the choice control around it; None for anything else, or
    when it cannot be read (main frame only)."""
    xpath = _xpath(selector)
    if not xpath:
        return None
    value = await safe_evaluate(page, f"{JS_CHOICE_STATE}({json.dumps(xpath)})", default=None)
    if not isinstance(value, dict):
        return None
    return {"checked": bool(value.get("checked")), "name": str(value.get("name") or "")}


CLICK_METHODS = frozenset({"click", "doubleClick"})
FILL_METHODS = frozenset({"fill", "type"})


async def retarget_click(page: Any, action: Any, labels: Sequence[str]) -> Any:
    """A click whose element is beside the button its instruction quotes (`JS_CLICK_TARGET`): moved to that button
    when one is near. Raises TargetNotClickable when there is none and the click would open a terms / privacy page.
    Any other action, or a click that is fine, is returned unchanged."""
    if action is None or not labels or str(getattr(action, "method", "") or "") not in CLICK_METHODS:
        return action
    xpath = _xpath(str(getattr(action, "selector", "") or ""))
    if not xpath:
        return action
    script = f"{JS_CLICK_TARGET}({json.dumps(xpath)}, {json.dumps(list(labels))})"
    found = await safe_evaluate(page, script, default=None)
    if not isinstance(found, dict):
        return action
    label = str(labels[0])
    if found.get("xpath") and hasattr(action, "model_copy"):
        log.info("  %r is %s, not the '%s' button; clicking that button", _short_description(action),
                 found.get("what"), label)  # fmt: skip
        return action.model_copy(update={"selector": f"xpath={found['xpath']}"})
    if found.get("legal"):
        log.info("  Not acting: %r is %s", _short_description(action), found.get("what"))
        raise TargetNotClickable(
            f"the element found for '{label}' is {found.get('what')}, not the '{label}' button: clicking it would open "
            f"that page. Choose the '{label}' button itself (scroll to it if it is not listed)"
        )
    return action


async def retarget_typing(page: Any, action: Any) -> Any:
    """A typing step whose element is not a text field (an icon inside the field's wrapper): moved to the one field
    beside it (`JS_FIELD_FOR`). Anything else is returned unchanged."""
    if action is None or str(getattr(action, "method", "") or "") not in FILL_METHODS:
        return action
    xpath = _xpath(str(getattr(action, "selector", "") or ""))
    if not xpath or not hasattr(action, "model_copy"):
        return action
    field_xpath = await safe_evaluate(page, f"{JS_FIELD_FOR}({json.dumps(xpath)})", default="")
    if not isinstance(field_xpath, str) or not field_xpath:
        return action
    log.info("  %r is not a text field; typing into the field beside it", _short_description(action))
    return action.model_copy(update={"selector": f"xpath={field_xpath}"})


async def _refuse_if_disabled(page: Any, action: Any) -> None:
    """TargetDisabled for a click on a disabled button: the press cannot do anything."""
    if str(getattr(action, "method", "") or "") not in CLICK_METHODS:
        return
    if await element_disabled(page, str(getattr(action, "selector", "") or "")):
        log.info("  Not acting: %r is disabled", _short_description(action))
        raise TargetDisabled(_short_description(action, 60))


async def brake_check(page: Any, action: Any, instruction: str | None, never_click: re.Pattern[str] | None) -> None:
    """Raise CheckoutReachedInterrupt if the action would pay; ActionRefused if it is on the never-click list or
    is an unavailable option (greyed out, crossed out, sold out: `JS_UNAVAILABLE`).

    Checked, in order: the caller's instruction (negated clauses ignored), the model's description of the element
    it chose, and the element's live text in the page. Typing into a payment-card field is refused as a purchase too.
    """
    description = str(getattr(action, "description", "") or "") if action is not None else ""
    method = str(getattr(action, "method", "") or "") if action is not None else ""
    live = await element_text(page, str(getattr(action, "selector", "") or "")) if action is not None else ""

    for label, text, strip in (
        ("instruction", instruction, True),
        ("element", description, True),
        ("page", live, False),
    ):
        matched = final_purchase_match(text, strip_negations=strip)
        if matched:
            log.warning("  SAFETY BRAKE (%s): %r matched %r", label, (text or "")[:120], matched)
            raise CheckoutReachedInterrupt(text or "", matched)
    if method in TYPING_METHODS and (PAYMENT_FIELD.search(description) or PAYMENT_FIELD.search(live)):
        log.warning("  SAFETY BRAKE: refusing to type into a payment field (%s)", description[:120])
        raise CheckoutReachedInterrupt(description, "payment field")
    # A key press (Escape on a sign-up popup) subscribes to nothing; the never-click list is about what gets clicked or
    # typed into. Its target can be the whole popup, whose text names the sign-up.
    for text in (description, live) if method != "press" else ():
        refused = never_click_match(text, never_click)
        if refused:
            raise ActionRefused(f"{text[:120]!r} is on the never-click list ({refused!r})")
    if method == "selectOptionFromDropdown":
        await _dropdown_check(page, action, description)
    if action is not None and method not in TYPING_METHODS:
        reason = (await actions_unavailable(page, [action])).get(0)
        if reason:
            raise ActionRefused(
                f"{(description or live)[:120]!r} is unavailable ({reason}); greyed-out, crossed-out and sold-out "
                "options cannot be chosen, pick an available one"
            )


# A native dropdown set by the automation is never focused, so a form that checks its fields when they lose focus
# (Angular's updateOn 'blur') does not take the choice: Priceline's State read 'Australian Capital Territory', stayed
# ng-untouched, and 'Continue to payment' stayed disabled. Focus it and move on, as a person does.
JS_TOUCH_SELECT = r"""(xpath => {
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return false; }
    if (!el || el.tagName !== 'SELECT') return false;
    el.focus({ preventScroll: true });
    el.blur();
    return true;
})"""


async def _touch_select(page: Any, action: Any, outcome: ActOutcome) -> None:
    """After a dropdown choice, focus and leave the select (`JS_TOUCH_SELECT`)."""
    if outcome.success and str(getattr(action, "method", "") or "") == "selectOptionFromDropdown":
        await safe_evaluate(page, f"{JS_TOUCH_SELECT}({json.dumps(_xpath(outcome.selector))})", default=False)


async def _dropdown_check(page: Any, action: Any, description: str) -> None:
    """ActionRefused if a native dropdown choice names an option that is disabled, sold out or greyed out."""
    xpath = _xpath(str(getattr(action, "selector", "") or ""))
    arguments = list(getattr(action, "arguments", None) or [])
    if not xpath or not arguments:
        return
    choice = str(arguments[0])
    reason = await safe_evaluate(
        page, f"{JS_DROPDOWN_OPTION_UNAVAILABLE}({json.dumps(xpath)}, {json.dumps(choice)})", default=""
    )
    if reason:
        raise ActionRefused(
            f"dropdown option {choice[:60]!r} in {description[:80]!r} is unavailable ({reason}); choose an available "
            "option from the list"
        )


@dataclass(frozen=True)
class ActOutcome:
    success: bool
    description: str
    selector: str = ""
    unchosen: str = ""  # a pick-one option clicked (and clicked again directly) that is still not selected: its name


async def _page_state(page: Any) -> str | None:
    value = await safe_evaluate(page, JS_PAGE_STATE, default=None)
    return value if isinstance(value, str) else None


JS_CLOSED_FIELD = r"""(xpath => {
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return null; }
    if (!el || el.nodeType !== 1 || !el.tagName.includes('-') || el.shadowRoot || el.querySelector('input, textarea')) return null;
    el.scrollIntoView({ block: 'center', behavior: 'instant' });
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 ? { x: r.left + Math.min(r.width / 2, 120), y: r.top + r.height / 2 } : null;
})"""
CLOSED_FIELD_DELAY_MS = 60.0
CLOSED_FIELD_SUGGESTION_WAIT_S = 2.5
CLOSED_FIELD_CLEAR_KEYS = 60  # Backspaces before typing: more than an address finder's text


# A styled dropdown's box (the scan lists it for its hidden <select>, `styled`): choosing from it sets the select's
# value and sends input and change, as the page's own script does when its list is clicked. The option is matched by
# its text or value, exactly, then by the start of its text. null when the element is not such a box or no option
# matches.
JS_STYLED_SELECT = r"""((xpath, choice) => {
    let el = null;
    try { el = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue; }
    catch (e) { return null; }
    if (!el || el.nodeType !== 1 || el.tagName === 'SELECT') return null;
    const select = el.previousElementSibling;
    if (!select || select.tagName !== 'SELECT') return null;
    const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const want = norm(choice), opts = Array.from(select.options);
    const hit = opts.find(o => norm(o.text) === want || norm(o.value) === want)
        || opts.find(o => want && norm(o.text).startsWith(want));
    if (!hit || hit.disabled) return null;
    select.value = hit.value;
    hit.selected = true;
    select.dispatchEvent(new Event('input', { bubbles: true }));
    select.dispatchEvent(new Event('change', { bubbles: true }));
    return hit.text.replace(/\s+/g, ' ').trim();
})"""


async def _choose_styled_option(page: Any, action: Any) -> ActOutcome | None:
    """A dropdown choice on a styled dropdown's box: set its hidden select (`JS_STYLED_SELECT`). None otherwise."""
    if str(getattr(action, "method", "") or "") != "selectOptionFromDropdown":
        return None
    selector = str(getattr(action, "selector", "") or "")
    arguments = list(getattr(action, "arguments", None) or [])
    if not selector.removeprefix("xpath=").startswith("/") or not arguments:
        return None
    script = f"{JS_STYLED_SELECT}({json.dumps(_xpath(selector))}, {json.dumps(str(arguments[0]))})"
    chosen = await safe_evaluate(page, script, default=None)
    if not chosen:
        return None
    return ActOutcome(True, f"chose '{chosen}' in a styled dropdown (its hidden select set, change sent)", selector)


async def _type_into_closed_field(page: Any, action: Any, variables: dict[str, Any]) -> ActOutcome | None:
    """A typing step on a web component whose input is in a closed shadow root (an address finder): fill cannot
    reach it, so click it, empty it, type the text key by key and take its first suggestion with ArrowDown and Enter.
    None when the target is an ordinary field."""
    if str(getattr(action, "method", "") or "") not in ("fill", "type"):
        return None
    selector = str(getattr(action, "selector", "") or "")
    xpath = selector.removeprefix("xpath=")
    if not xpath.startswith("/"):
        return None
    point = await safe_evaluate(page, f"{JS_CLOSED_FIELD}({json.dumps(xpath)})", default=None)
    if not isinstance(point, dict):
        return None
    arguments = list(getattr(action, "arguments", None) or [])
    text = re.sub(r"%(\w+)%", lambda m: str(variables.get(m.group(1), m.group(0))), str(arguments[0] if arguments else ""))
    log.info("  The field is inside a closed component: clicking it, clearing it and typing on the keyboard")
    await page.click(float(point["x"]), float(point["y"]))
    # Its value is out of the scan's reach too, so the field always reads empty and a second typing step would add to
    # the first ('26152615', which no suggestion matched, typed again on every step). Empty it first, key by key:
    # End, then Backspace past any text a lookup field holds.
    await page.key_press("End")
    for _ in range(CLOSED_FIELD_CLEAR_KEYS):
        await page.key_press("Backspace")
    await page.type(text, delay=CLOSED_FIELD_DELAY_MS)
    # Its suggestions are inside the closed component too, out of the model's reach: pick the first with the keyboard
    # (a cart's postcode finder then showed 'to Fraser, 2615' and dropped its 'Please enter your postcode').
    await asyncio.sleep(CLOSED_FIELD_SUGGESTION_WAIT_S)
    await page.key_press("ArrowDown")
    await asyncio.sleep(0.3)
    await page.key_press("Enter")
    return ActOutcome(True, "typed on the keyboard into a closed address finder and picked its first suggestion", selector)


# A step that asks to add to the cart, and a control that only saves the product for later.
ADD_TO_CART_STEP = re.compile(r"\badd(?:ing)?\s+(?:it\s+|this\s+|the\s+item\s+)?to\s+(?:the\s+|my\s+|your\s+)?(?:shopping\s+)?(?:cart|bag|basket|trolley)\b", re.IGNORECASE)
SAVE_FOR_LATER = re.compile(r"wish\s*-?list|favou?rite|\bsave\s+(?:for\s+later|to\s+(?:my\s+)?list|item)\b|\bheart\b|\bsaved\s+items\b",
                            re.IGNORECASE)  # fmt: skip


def refuse_saved_for_later(instruction: str, action: Any) -> None:
    """observe() answered an add-to-cart step with a wishlist / favourite / save control (the 'Add to wishlist' heart
    beside the size links, when no add button was listed): refused, before it opens a sign-in drawer."""
    description = str(getattr(action, "description", "") or "")
    if ADD_TO_CART_STEP.search(instruction) and SAVE_FOR_LATER.search(description):
        raise SelfExplainedRefusal(
            f"the element found for that ('{description[:60]}') saves the product to a wishlist; it does not add it to "
            "the cart. Choose the product's options (size, colour) first, then scroll to the add-to-cart button"
        )


async def _resolve(
    stagehand: Any, page: Any, instruction: str, guarded: str, action: Any, options: dict[str, Any],
    labels: Sequence[str], retail: bool,
) -> Any:
    """The element to act on: `action`, else observe()'s first match for the guarded instruction (on a retail order,
    never a wishlist control for an add-to-cart step), moved to the button or field it sits beside. None when
    observe() finds nothing."""
    if action is None:
        found = await with_frame_retry(lambda: stagehand.observe(guarded, **options), "observe")
        if not found.data:
            log.debug("Nothing to act on for %r", instruction)
            return None
        action = found.data[0]
        if retail:
            refuse_saved_for_later(instruction, action)
    action = await retarget_click(page, action, labels)
    return await retarget_typing(page, action)


async def cdp_act(
    stagehand: Any,
    page: Any,
    instruction: str,
    *,
    action: Any = None,
    variables: dict[str, Any] | None = None,
    hints: dict[str, Any] | None = None,
    timeout_ms: int = 90_000,
    settle_after: bool = True,
    labels: Sequence[str] = (),
    retail: bool = False,
) -> ActOutcome:
    """One atomic, safety-checked action.

    With `action` (an element already returned by observe()), it is acted on directly: no extra model call. Without,
    the instruction (plus NEGATIVE_CONSTRAINT) is observed first so the chosen element can be checked before it is
    touched. Raises CheckoutReachedInterrupt instead of acting on anything that would pay.

    A click is moved to the button its quoted `labels` name when its element is beside it (`retarget_click`), and a
    typing step to the field beside a non-field element (`retarget_typing`), both before the brake: the brake checks
    the element that is acted on.
    """
    hints = hints or {}
    never_click = hints.get("never_click_re")
    options: dict[str, Any] = {"timeout": timeout_ms}
    if variables:
        options["variables"] = variables

    # 1. The instruction itself (before the constraint is appended: it names the forbidden buttons).
    await brake_check(page, None, instruction, None)
    guarded = instruction.rstrip() + NEGATIVE_CONSTRAINT

    # 2. Resolve the element.
    action = await _resolve(stagehand, page, instruction, guarded, action, options, labels, retail)
    if action is None:
        return ActOutcome(False, "no matching element found")

    # 3. Check the element, then act, retrying once after a detached frame without ever clicking twice.
    await brake_check(page, action, None, never_click)
    await _refuse_if_blocked(page, action)
    await _refuse_if_disabled(page, action)
    choice_selector = str(getattr(action, "selector", "") or "")
    clicking = str(getattr(action, "method", "") or "") in CLICK_METHODS
    before_choice = await choice_state(page, choice_selector) if clicking else None
    before = await _page_state(page)
    if (typed := (await _type_into_closed_field(page, action, variables or {}))
                 or (await _choose_styled_option(page, action))) is not None:
        return typed
    try:
        result = await stagehand.act(action, **options)
    except Exception as error:
        if not is_transient(error):
            raise
        log.warning("  act: browser hiccup (%s); checking whether it took effect", str(error)[:120])
        await asyncio.sleep(HICCUP_PAUSE_S)
        after = await _page_state(page)
        if before is not None and after is not None and after != before:
            outcome = ActOutcome(True, "acted (page changed despite a CDP error)", str(action.selector or ""))
        else:
            again = await with_frame_retry(lambda: stagehand.observe(guarded, **options), "observe")
            if not again.data:
                return ActOutcome(False, "element gone after a browser hiccup")
            action = again.data[0]
            await brake_check(page, action, None, never_click)
            await _refuse_if_blocked(page, action)
            result = await stagehand.act(action, **options)
            outcome = _outcome(result, action)
    else:
        outcome = _outcome(result, action)
    await _touch_select(page, action, outcome)
    if settle_after:
        await settle(page, int(hints.get("settle_ms") or 1500))
    after_choice = None
    if before_choice is not None and outcome.success and outcome.selector == choice_selector:
        outcome, after_choice = await _verify_choice(page, outcome, before_choice)
    log.debug("  acted on %s%s", outcome.selector or "(no selector)", _choice_text(before_choice, after_choice))
    return outcome


CHOICE_RECHECK_S = 0.5  # a picker that marks its choice a moment after the page settles gets this long more
CHOICE_SETTLE_MS = 1000


def _choice_text(before: dict[str, Any] | None, after: dict[str, Any] | None) -> str:
    """The acted-on log line's " (choice 'Bath Towel': unchecked -> checked)"; '' for anything but an option."""
    if before is None:
        return ""

    def word(state: dict[str, Any] | None) -> str:
        return "?" if state is None else ("checked" if state["checked"] else "unchecked")

    return f" (choice {before['name']!r}: {word(before)} -> {word(after)})"


async def _verify_choice(
    page: Any, outcome: ActOutcome, before: dict[str, Any]
) -> tuple[ActOutcome, dict[str, Any] | None]:
    """After a click on an unchosen option of a pick-one group (a size, a colour): if the option is still not
    selected, click the choice control once directly (a JS click, on the control the brake already passed: the
    clicked element or the radio / option around it). Still not selected: the outcome names it in `unchosen`.
    Never for checkboxes (a second click unticks them): `choice_state` reads only single choices. Returns the
    outcome and the option's last state read (None: gone or unreadable)."""
    after = await choice_state(page, outcome.selector)
    if before["checked"] or after is None or after["checked"]:
        return outcome, after  # chosen already, now chosen, or gone (a list that closed on the choice)
    await asyncio.sleep(CHOICE_RECHECK_S)
    after = await choice_state(page, outcome.selector)
    if after is None or after["checked"]:
        return outcome, after
    name = after["name"] or before["name"]
    log.info("  %r was clicked but is still not selected; trying a direct click", name)
    if await safe_evaluate(page, f"{JS_CLICK_CHOICE}({json.dumps(_xpath(outcome.selector))})", default=False):
        await settle(page, CHOICE_SETTLE_MS)
    after = await choice_state(page, outcome.selector)
    if after is not None and after["checked"]:
        log.info("  %r selected by a direct click", name)
        return outcome, after
    if after is None:
        return outcome, after  # the picker re-rendered without it: nothing known to be wrong
    log.info("  %r is still not selected after a direct click", name)
    return replace(outcome, unchosen=name), after


def _outcome(result: Any, action: Any) -> ActOutcome:
    data = getattr(result, "data", None)
    return ActOutcome(
        bool(getattr(data, "success", False)),
        str(getattr(data, "action_description", "") or getattr(action, "description", "")),
        str(getattr(action, "selector", "") or ""),
    )


# Every page script resolves the xpaths it is given through SHADOW_XPATH, so a control inside a shadow root (listed by
# the scan as '<host xpath>//<path in its shadow root>', the shadow-hop form Stagehand also resolves) is found like any
# other. Applied once, at import, to each JS_ script's `document.evaluate(<x>, document, null, ...).singleNodeValue`.
SHADOW_XPATH = r"""(x => {
    x = String(x || '').replace(/^xpath=/, '');
    const first = (p, root) => { try { return document.evaluate(p, root, null, 9, null).singleNodeValue; }
                                 catch (e) { return null; } };
    // Only the scan's own form is a hop path: absolute, every step tag[n]. Anything else ('//*[@id="x"]//a[1]',
    // a descendant search from observe()) is an ordinary xpath.
    // A deep xpath through a same-origin frame (the scan's form, as act() reads it): the frame element's path, then
    // the element's path in the frame's own document.
    const hop = x.match(/^((?:\/[\w-]+\[\d+\])*?\/i?frame\[\d+\])(\/html\[\d+\](?:\/[\w-]+\[\d+\])*)$/i);
    if (hop) {
        const frame = first(hop[1], document);
        let inner = null;
        try { inner = frame && frame.contentDocument; } catch (e) { inner = null; }
        if (!inner) return null;
        try { return inner.evaluate(hop[2], inner, null, 9, null).singleNodeValue; } catch (e) { return null; }
    }
    if (!/^\/[\w-]+\[\d+\](?:\/\/?[\w-]+\[\d+\])*$/.test(x) || x.indexOf('//') < 0) return first(x, document);
    const segs = x.split('//');
    let node = first(segs[0], document);
    for (const seg of segs.slice(1)) {
        if (!node || !node.shadowRoot) return null;
        let cur = node.shadowRoot;
        for (const step of seg.split('/').filter(Boolean)) {
            const m = step.match(/^([\w-]+)\[(\d+)\]$/);
            if (!m) return null;
            cur = Array.from(cur.children).filter(c => c.tagName.toLowerCase() === m[1])[Number(m[2]) - 1];
            if (!cur) return null;
        }
        node = cur;
    }
    return node;
})"""
_DOC_EVALUATE = re.compile(
    r"document\.evaluate\((\w+), document, null, XPathResult\.FIRST_ORDERED_NODE_TYPE, null\)\.singleNodeValue"
)


def shadow_aware(script: str) -> str:
    """`script` with its xpath lookups going through SHADOW_XPATH."""
    return _DOC_EVALUATE.sub(lambda m: f"{SHADOW_XPATH}({m.group(1)})", script)


for _name in [n for n, v in list(globals().items()) if n.startswith("JS_") and isinstance(v, str)]:
    globals()[_name] = shadow_aware(globals()[_name])
