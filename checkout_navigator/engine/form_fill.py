"""One decision fills a contact / address form (Phase 6 #6).

Every checkout spent a step per field: first name, last name, street, suburb, state, postcode and phone took 5-8
steps of each run, and one run ran out a single Continue short of payment. Once the model has typed one of the
shopper's details into a field, the other empty fields of the same form that ask for a detail the shopper has
(name, email, phone, street, suburb, state, postcode) are filled here, without a model call, and the step's history
line says which. A field the shopper has no value for (company, apartment) stays empty, an address lookup field is
left to the lookup path, and a form with a password field (a sign-in or account form) is never filled.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from checkout_navigator.engine.cdp_guard import safe_evaluate

log = logging.getLogger(__name__)

# The shopper details a typed placeholder can start a fill from, and those the fill types.
STARTS_FILL = frozenset(
    {"email", "phone", "first_name", "last_name", "full_name", "street_address", "suburb", "postcode"}
)
FILLED_KEYS = ("email", "phone", "first_name", "last_name", "full_name", "street_address", "suburb", "state", "postcode")
PLACEHOLDER = re.compile(r"^%(\w+)%$")

# Find the typed field's form (its <form>, else the nearest block holding three or more fields), then type the
# shopper's value into each empty, visible, enabled field there whose autocomplete / name / label asks for one.
# Native value setter and input / change events, so a framework-controlled field keeps the value.
JS_FILL_FORM = r"""((xpath, values) => {
    const typed = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
    if (!typed) return { filled: [], why: 'the typed field was not found' };
    const FIELDS = 'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="submit"]):not([type="button"]), select, textarea';
    let form = typed.closest('form');
    if (!form) {
        for (let n = typed.parentElement; n && n !== document.body; n = n.parentElement) {
            if (n.querySelectorAll(FIELDS).length >= 3) { form = n; break; }
        }
    }
    if (!form) return { filled: [], why: 'no form around the field' };
    if (form.querySelector('input[type="password"]')) return { filled: [], why: 'a sign-in form' };
    const clean = t => (t || '').replace(/\s+/g, ' ').trim();
    const shown = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
        return r.width > 2 && r.height > 2 && s.visibility !== 'hidden' && s.display !== 'none' && Number(s.opacity) > 0.05; };
    const labelOf = el => {
        const parts = [el.getAttribute('aria-label'), el.getAttribute('placeholder'), el.name, el.id];
        if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) parts.push(l.innerText); }
        const wrap = el.closest('label'); if (wrap) parts.push(wrap.innerText);
        const by = el.getAttribute('aria-labelledby');
        if (by) for (const id of by.split(/\s+/)) { const l = document.getElementById(id); if (l) parts.push(l.innerText); }
        return clean(parts.filter(Boolean).join(' | '));
    };
    // The field's name as a shopper reads it: its <label>, else its aria-label or placeholder, else its name.
    const nameOf = el => {
        const l = (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || el.closest('label');
        const own = l ? clean(Array.from(l.childNodes).filter(n => n.nodeType === 3).map(n => n.textContent).join(' ')) : '';
        return own || clean(l ? l.innerText : '') || clean(el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.name);
    };
    // Never a field the shopper has no value for, a second address line, a code or a card.
    const SKIP = /company|business|organi[sz]ation|apartment|\bunit\b|suite|\bline\s*2\b|address[-_\s]*2|address2|coupon|promo|voucher|gift|card|\bcvv\b|\bcvc\b|security|search|password|confirm|abn\b|instructions?|notes?|comment|\bdob\b|birth/i;
    const BY_AUTOCOMPLETE = { 'email': 'email', 'tel': 'phone', 'tel-national': 'phone', 'given-name': 'first_name',
        'family-name': 'last_name', 'name': 'full_name', 'address-line1': 'street_address', 'street-address': 'street_address',
        'address-level2': 'suburb', 'address-level1': 'state', 'postal-code': 'postcode' };
    const BY_NAME = [
        ['email', /e-?mail/i], ['phone', /phone|mobile|\btel\b/i],
        ['first_name', /first[\s_-]*name|given[\s_-]*name|\bfname\b|firstname/i],
        ['last_name', /last[\s_-]*name|surname|family[\s_-]*name|\blname\b|lastname/i],
        ['full_name', /full[\s_-]*name|^\s*name\s*(?:\||$)/i],
        ['postcode', /post[\s_-]*code|postal|\bzip\b/i],
        ['suburb', /suburb|\bcity\b|\btown\b|locality/i],
        ['state', /\bstate\b|province|\bregion\b|territory/i],
        ['street_address', /street|address[\s_-]*(?:line)?[\s_-]*1\b|address1|^\s*(?:delivery\s+|shipping\s+)?address\s*(?:\||$)/i],
    ];
    const keyOf = el => {
        const auto = clean(el.getAttribute('autocomplete')).toLowerCase().split(' ').pop();
        if (BY_AUTOCOMPLETE[auto]) return BY_AUTOCOMPLETE[auto];
        if (el.type === 'email') return 'email';
        if (el.type === 'tel') return 'phone';
        const label = labelOf(el);
        if (!label || SKIP.test(label)) return '';
        for (const [key, re] of BY_NAME) if (re.test(label)) return key;
        return '';
    };
    const lookup = el => el.getAttribute('role') === 'combobox' || el.hasAttribute('aria-autocomplete')
        || el.getAttribute('aria-haspopup') === 'listbox';
    const setValue = (el, value) => {
        const proto = el.tagName === 'SELECT' ? HTMLSelectElement.prototype
            : el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        el.focus();
        setter.call(el, value);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        el.blur();
    };
    const filled = [], used = new Set();
    for (const el of form.querySelectorAll(FIELDS)) {
        if (el === typed || el.disabled || el.readOnly || !shown(el)) continue;
        const key = keyOf(el);
        if (!key || !values[key] || used.has(key)) continue;
        if (el.tagName === 'SELECT') {
            if (el.value && el.selectedIndex > 0) continue;
            const want = values[key].toLowerCase(), long = (values[`${key}_name`] || '').toLowerCase();
            const option = Array.from(el.options).find(o => [clean(o.value).toLowerCase(), clean(o.text).toLowerCase()]
                .some(t => t && (t === want || (long && t === long))));
            if (!option) continue;
            setValue(el, option.value);
        } else {
            if (clean(el.value) || ((key === 'street_address' || key === 'suburb') && lookup(el))) continue;
            setValue(el, values[key]);
            if (clean(el.value) !== clean(values[key])) continue;
        }
        used.add(key);
        filled.push(nameOf(el).slice(0, 40) || key);
    }
    return { filled };
})"""

STATE_NAMES = {
    "ACT": "Australian Capital Territory", "NSW": "New South Wales", "NT": "Northern Territory", "QLD": "Queensland",
    "SA": "South Australia", "TAS": "Tasmania", "VIC": "Victoria", "WA": "Western Australia",
}  # fmt: skip


def starts_fill(instruction_text: str) -> bool:
    """The typed text is a placeholder for a shopper detail that belongs to a contact or address form."""
    match = PLACEHOLDER.fullmatch((instruction_text or "").strip())
    return match is not None and match.group(1).lower() in STARTS_FILL


def fill_values(persona: dict[str, str]) -> dict[str, str]:
    """The shopper's values the fill types, by key; a state also by its full name, for a dropdown that lists those."""
    values = {key: str(persona[key]) for key in FILLED_KEYS if persona.get(key)}
    if values.get("phone"):
        values["phone"] = "".join(values["phone"].split())  # a field of 10 characters cuts '0491 570 156' short
    if (state := values.get("state", "").upper()) in STATE_NAMES:
        values["state_name"] = STATE_NAMES[state]
    return values


async def fill_rest_of_form(page: Any, selector: str, persona: dict[str, str]) -> str | None:
    """After the shopper's detail was typed into the field at `selector`: fill the other empty fields of its form
    that ask for a detail the shopper has. Returns a note for the step's history naming them, or None."""
    xpath = selector.removeprefix("xpath=") if selector.startswith(("xpath=", "/")) else ""
    if not xpath or not (values := fill_values(persona)):
        return None
    try:
        result = await safe_evaluate(page, f"{JS_FILL_FORM}({json.dumps(xpath)}, {json.dumps(values)})", default=None)
    except Exception as error:  # noqa: BLE001 - the model fills the rest field by field, as before
        log.debug("  Could not fill the rest of the form: %r", error)
        return None
    filled = [str(name) for name in (result or {}).get("filled") or []] if isinstance(result, dict) else []
    if not filled:
        return None
    log.info("  Also filled %d fields of the same form: %s", len(filled), ", ".join(filled))
    names = ", ".join(f"'{name}'" for name in filled)
    return f"also filled the form's other fields with the shopper's details ({names}): don't type those again"
