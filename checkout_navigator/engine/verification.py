"""A one-time code the site sends to the shopper's email or phone ('Authentication required: we've sent a One Time
Password to ... Enter security code'): only a person can read it.

Checked before every step, ahead of the model, so the model never types into the code field (it would make one up).
A headed run waits for the operator to enter the code in the browser window, then carries on; a headless run ends
BLOCKED. A site the operator has entered a code for is remembered in the Chrome profile, and its cookies are kept from
then on (`clear_site_data` is skipped for it), so the sign-in carries over and the code is asked only the first time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from checkout_navigator.engine.cdp_guard import LoginWallBlocked, safe_evaluate, site_domain

log = logging.getLogger(__name__)

CODE_WAIT_S = 300.0  # how long a headed run waits for the operator (site hint `code_wait_s` overrides)
POLL_S = 2.0
REMEMBERED_FILE = "verified_sites.json"  # in the Chrome profile directory

# The page asks for a code that was sent to the shopper: an `autocomplete="one-time-code"` field, or wording about a
# one-time password / a code that was sent, beside a visible text or number field. Not a card's security code: a page
# with a card-number field is never a code prompt.
JS_CODE_PROMPT = r"""(() => {
    const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
        return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none'; };
    const fields = Array.from(document.querySelectorAll('input')).filter(el => vis(el)
        && /^(|text|tel|number|password)$/i.test(el.getAttribute('type') || ''));
    const name = el => [el.getAttribute('autocomplete'), el.getAttribute('name'), el.id, el.getAttribute('aria-label'),
                        el.getAttribute('placeholder')].join(' ');
    // A field named for the code itself ('Enter passcode', name="passcode", 'Verification code') is one, whatever the
    // page says around it: a 'Sign in with passcode' step was handed to the model, which cannot read the email.
    const CODE_FIELD = /pass\s*code|one[\s-]?time[\s-]?(?:code|password|pin)|verification[\s_-]?code|\botp\b/i;
    const label = el => { const l = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
        return `${name(el)} ${l ? l.innerText : ''} ${el.closest('label') ? el.closest('label').innerText : ''}`; };
    // A discount or gift-card box ('Apply discount code' opened 'Enter the code without any space between letters') is
    // the shopper's own code, never one the site sent: its field is not a code field, and while one shows, the generic
    // 'enter the code' wording is its own (a checkout waited 300 s for an operator, then ended BLOCKED).
    const PROMO = /discount|promo|voucher|coupon|gift\s*-?\s*card|reward\s*code|redeem/i;
    const promo = fields.filter(el => PROMO.test(label(el)));
    const own = fields.filter(el => !promo.includes(el));
    if (own.some(el => /cc-number|card.?number|cardnumber/i.test(name(el)))) return '';
    const otp = own.find(el => /one-time-code/i.test(el.getAttribute('autocomplete') || ''))
        || own.find(el => (el.getAttribute('type') || '').toLowerCase() !== 'password' && CODE_FIELD.test(label(el)));
    // A login form that only offers a one-time passcode as another way in ('LOGIN WITH ONE TIME PASSCODE', BCF) has a
    // password field and no code was sent: not a prompt.
    if (!otp && own.some(el => (el.getAttribute('type') || '').toLowerCase() === 'password')) return '';
    const text = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').slice(0, 4000);
    const SENT = /\bOTP\b|verification code|we(?:'ve| have)? (?:just )?(?:sent|emailed|texted) (?:a|an|the|you a)\b[^.]{0,40}\b(?:code|passcode|password)|enter the (?:security |verification |one[- ]time )(?:code|passcode)|authentication required/i;
    const GENERIC = /enter the (?:code|passcode)/i;
    const asks = promo.length ? SENT : new RegExp(`${SENT.source}|${GENERIC.source}`, 'i');
    if (!otp && !(own.length && asks.test(text))) return '';
    const match = text.match(asks);
    return (match ? text.slice(Math.max(0, match.index - 60), match.index + 140) : 'one-time code field').trim();
})()"""


async def code_requested(page: Any) -> str:
    """The page's words asking for a one-time code, or '' when it asks for none."""
    found = await safe_evaluate(page, JS_CODE_PROMPT, default="")
    return found if isinstance(found, str) else ""


def _remembered_path(profile_dir: str | Path | None) -> Path | None:
    return Path(profile_dir).expanduser() / REMEMBERED_FILE if profile_dir else None


def remembered(profile_dir: str | Path | None, url: str) -> bool:
    """True when the operator has entered a code for this site before (its cookies are then kept)."""
    path = _remembered_path(profile_dir)
    try:
        return bool(path and site_domain(url) in json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, TypeError):
        return False


def remember(profile_dir: str | Path | None, url: str) -> None:
    path, domain = _remembered_path(profile_dir), site_domain(url)
    if path is None or not domain:
        return
    try:
        sites = set(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else set()
        sites.add(domain)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sorted(sites)), encoding="utf-8")
    except (OSError, json.JSONDecodeError, TypeError) as error:
        log.warning("  Could not remember %s as verified: %s", domain, error)


async def wait_for_code(page: Any, prompt: str, context: dict[str, Any], start_url: str) -> None:
    """Wait for the operator to enter the code (headed), or raise LoginWallBlocked (headless, or not entered in time)."""
    if context.get("headless"):
        raise LoginWallBlocked(f"the site sent a one-time code that only a person can read ({prompt[:120]}); run "
                               "headed once to enter it")  # fmt: skip
    seconds = float((context.get("hints") or {}).get("code_wait_s") or CODE_WAIT_S)
    log.warning("  [CODE REQUIRED] %s", prompt[:200])
    log.warning("  Enter the code in the open browser window; waiting up to %ds.", int(seconds))
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL_S)
        if not await code_requested(page):
            remember(context.get("profile_dir"), start_url)
            log.info("  Code entered; this site's cookies are kept on later runs, so it is asked only once")
            return
    raise LoginWallBlocked("the one-time code was not entered in time")
