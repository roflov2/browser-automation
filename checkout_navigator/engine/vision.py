"""What the screen shows, for two decisions the DOM gets wrong (docs/vision-plan.md).

Part A, the payment check: before a run ends DONE, one model call on a full-detail screenshot asks whether the payment
step is open. The DOM's payment signals fired on login and contact steps (hidden card frames, express-pay buttons,
footer logos) and ended runs DONE there; and a payment section that rendered late, or sat in a frame the scan could
not read, was open on screen while no signal fired. `PaymentGate` keeps the verdicts of one run: one check per page
state, at most `MAX_VETOES` fresh vetoes, and a report for the run's result.

Part B, the step image: the decision call can carry the step's screenshot beside the element list
(`VISION_PER_STEP`): `1` on every step, `auto` only where the list is most likely wrong (an open dialog, a page a frame
holds, a click that changed nothing, a form, address or cart step, a stuck model).

A failed screenshot or model call never stops a run: the caller goes on as it would without vision.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

SHOT_QUALITY = 70  # JPEG, as the step snapshots
SHOT_TIMEOUT_S = 10.0
MAX_VETOES = 3  # fresh 'not the payment step' verdicts per run; after that the DOM signals decide alone
PER_STEP_MODES = ("0", "1", "auto")
AUTO_STAGES = frozenset({"form", "address", "cart"})


class PaymentVerdict(BaseModel):
    """The model's answer on one screenshot."""

    payment_step_open: bool = Field(
        description="True only when card-entry fields (card number, expiry, security code) or a list of payment "
        "methods to choose from is the current step of the checkout"
    )
    evidence: list[str] = Field(
        default_factory=list,
        description="The payment elements you can see, quoted as shown (e.g. 'Card number', 'Expiry date', "
        "'Select your payment: Google Pay / Card'). Empty when there are none",
    )
    page_is: Literal["payment", "login", "contact_or_delivery", "cart", "product_or_listing", "other"] = Field(
        description="What the page is"
    )
    fulfilment: Literal["delivery", "pickup", "unknown"] = Field(
        default="unknown",
        description="How the order is set to reach the shopper: 'pickup' when the checkout shows it is being "
        "collected from a store (Click & Collect, pickup, collection details), 'delivery' for home delivery or "
        "shipping, 'unknown' when the screenshot does not show it",
    )
    reason: str = Field(description="One short sentence: what the screenshot shows")


VISION_SYSTEM = (
    "You look at one screenshot of an online shop and say whether the checkout's PAYMENT step is open: card-entry "
    "fields (card number, expiry, security code) or a list of payment methods to choose from, as the current step of "
    "the checkout, usually with the order total beside it.\n"
    "It is NOT open on: a login, sign-in, contact, delivery or shipping step, even when express-pay buttons (Apple "
    "Pay, Google Pay, PayPal, Shop Pay, Afterpay) are shown above it; payment logos in a footer, banner or product "
    "page; a cart or bag page; a product page or a product listing; a later step that is still closed or greyed out.\n"
    "It IS open on: a page whose current step or heading is 'Payment' and that lists payment methods to choose from "
    "(radio buttons or tiles such as Credit Card, PayPal, Afterpay), even if no method is selected yet and no card "
    "fields are showing; a checkout progress bar whose current step is Payment is strong evidence. On a single-page "
    "checkout, a visible, open card section (card number, expiry, security code, or a card frame) IS the payment "
    "step, whatever contact or address fields above it are still empty. A card's billing address shown right under "
    "the card fields is part of the payment step, not a delivery step.\n"
    "If the checkout shows the order is being collected from a store (Click & Collect, pickup, collection "
    "details), say pickup in `fulfilment`.\n"
    "Quote in `evidence` only the payment elements you can actually see. Answer in English, in the JSON schema given."
)
# Evidence that names a card field or a payment-method choice; a 'yes' without it is read as no.
PAYMENT_EVIDENCE = re.compile(
    r"card|expir|\bcvv\b|\bcvc\b|\bcvn\b|security\s*code|payment|\bpay\b|paypal|afterpay|klarna|\bzip\b"
    r"|apple\s*pay|google\s*pay|gift\s*card",
    re.IGNORECASE,
)
STEP_IMAGE_NOTE = (
    "\n\nA screenshot of the browser viewport is attached. Use it to see which dialog, panel or checkout section is "
    "open, what is covered, and what a field shows. Act only on listed elements, by their [index]. If what you need "
    "is visible in the screenshot but not in the list, say so in `reason` and name it as it is shown. Pictures of "
    "products inside an image, a flyer, a catalogue or a banner are not controls: only listed elements can be acted "
    "on. If the product you want appears only in the picture, go somewhere that lists products (the site search, a "
    "category link) instead."
)


def per_step_mode(value: str | None) -> str:
    mode = (value or "0").strip().lower()
    return mode if mode in PER_STEP_MODES else "0"


def scaled(jpeg: bytes, scale: float) -> bytes:
    """The JPEG resized by `scale` (1024 wide from a 1440 viewport at 0.71: 4 image tiles instead of 6). Unchanged
    when the scale is 1 or Pillow is not installed."""
    if scale >= 1.0 or scale <= 0:
        return jpeg
    try:
        from PIL import Image  # noqa: PLC0415 - optional: only VISION_STEP_SCALE needs it
    except ImportError:
        log.debug("  VISION_STEP_SCALE needs Pillow; sending the screenshot at full size")
        return jpeg
    with Image.open(io.BytesIO(jpeg)) as image:
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        out = io.BytesIO()
        image.convert("RGB").resize(size).save(out, format="JPEG", quality=SHOT_QUALITY)
        return out.getvalue()


async def capture(page: Any, scale: float = 1.0) -> bytes | None:
    """The viewport as JPEG bytes, or None when the screenshot fails."""
    try:
        jpeg = await asyncio.wait_for(page.screenshot(type="jpeg", quality=SHOT_QUALITY), SHOT_TIMEOUT_S)
    except Exception as error:  # noqa: BLE001 - vision is best effort
        log.debug("  Vision screenshot failed: %r", error)
        return None
    if not isinstance(jpeg, bytes | bytearray) or not jpeg:
        return None
    try:
        return scaled(bytes(jpeg), scale)
    except Exception as error:  # noqa: BLE001 - a resize problem sends the full-size image
        log.debug("  Vision resize failed: %r", error)
        return bytes(jpeg)


def image_part(jpeg: bytes, detail: str = "high") -> dict[str, Any]:
    url = f"data:image/jpeg;base64,{base64.b64encode(jpeg).decode('ascii')}"
    return {"type": "image_url", "image_url": {"url": url, "detail": detail}}


async def check_payment_page(
    llm: Any, jpeg: bytes, url: str, why: str, timeout_ms: int, found: str = ""
) -> PaymentVerdict | None:
    """One model call on the screenshot. None when the call fails. `found`: what the page's own fields include, as a
    hint of where to look (the answer must still come from what the screenshot shows)."""
    text = f"Page address: {url}\nWhy we ask: {why}\n"
    if found:
        text += f"The page's own fields include: {found}. Answer from what you see in the screenshot.\n"
    text += "Is the checkout's payment step open in this screenshot?"
    target = llm.for_tier("strong") if hasattr(llm, "for_tier") else llm
    try:
        verdict: PaymentVerdict = await asyncio.wait_for(
            target.structured(VISION_SYSTEM, [{"type": "text", "text": text}, image_part(jpeg)], PaymentVerdict, "check"),
            timeout_ms / 1000,
        )
    except Exception as error:  # noqa: BLE001 - the DOM signals decide instead
        log.warning("  Payment check on the screenshot failed (%s: %s); the page signals decide",
                    type(error).__name__, str(error)[:160])  # fmt: skip
        return None
    return verdict


def payment_evidence(verdict: PaymentVerdict) -> bool:
    """The verdict quotes a card field or a payment-method choice it can see."""
    return any(PAYMENT_EVIDENCE.search(str(e)) for e in verdict.evidence)


def confirms(verdict: PaymentVerdict) -> bool:
    """A 'yes' that names a card field or payment choice it can see; a bare 'yes' is read as no. A 'no' that
    contradicts itself (the page is the payment page, and it quotes a payment choice or card field) is read as yes:
    the model took 'open' to mean 'card fields are showing'."""
    if not payment_evidence(verdict):
        return False
    if verdict.payment_step_open:
        return True
    if verdict.page_is == "payment":
        log.info("  vision: page_is=payment with evidence; read as open")
        return True
    return False


def weak_no(verdict: PaymentVerdict | None) -> bool:
    """A 'not open' that still says the page is the payment page or quotes payment elements: not enough to veto
    strong page signals (card fields, or payment choices beside a pay button)."""
    return verdict is not None and (verdict.page_is == "payment" or payment_evidence(verdict))


Answer = Literal["open", "not_open", "unknown"]


@dataclass
class PaymentGate:
    """One run's payment checks: what each page state was judged, the vetoes, and what to report.

    A verdict is kept per page state (`key`: in practice the page and its payment signals), so typing into a field
    does not ask again. A veto is spent per page (`veto(page)`: the address and the page's structure without field
    values), so a contact form filled one field at a time is one veto, not one per field; at most `MAX_VETOES` pages
    are vetoed in a run."""

    llm: Any
    timeout_ms: int = 90_000
    verdicts: dict[str, Answer] = field(default_factory=dict)
    details: dict[str, PaymentVerdict] = field(default_factory=dict)
    vetoed_pages: list[str] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)

    @property
    def vetoes(self) -> int:
        return len(self.vetoed_pages)

    @property
    def vetoes_left(self) -> bool:
        return self.vetoes < MAX_VETOES

    async def judge(self, page: Any, key: str, url: str, source: str, step: int, why: str,
                    jpeg: bytes | None = None, found: str = "") -> Answer:  # fmt: skip
        """'open', 'not_open', or 'unknown' (no screenshot or no answer). A page state judged before (`key`) is not
        asked again."""
        if key in self.verdicts:
            return self.verdicts[key]
        jpeg = jpeg or await capture(page)
        verdict = await check_payment_page(self.llm, jpeg, url, why, self.timeout_ms, found) if jpeg else None
        answer: Answer = "unknown" if verdict is None else ("open" if confirms(verdict) else "not_open")
        self.verdicts[key] = answer
        if verdict is not None:
            self.details[key] = verdict
        record: dict[str, Any] = {"step": step + 1, "source": source, "answer": answer}
        if verdict is not None:
            record |= {"page_is": verdict.page_is, "evidence": verdict.evidence[:6], "reason": verdict.reason[:200]}
            if verdict.fulfilment != "unknown":
                record["fulfilment"] = verdict.fulfilment
            log.info("  Payment check (%s): %s, %s: %s", source, answer, verdict.page_is, verdict.reason[:120])
        self.checks.append(record)
        return answer

    def veto(self, page: str = "") -> bool:
        """Veto on `page`: free on a page vetoed before, else one of the run's `MAX_VETOES`. False when none are left
        (the DOM signals then decide alone)."""
        if page and page in self.vetoed_pages:
            return True
        if not self.vetoes_left:
            return False
        self.vetoed_pages.append(page or f"page-{len(self.vetoed_pages)}")
        return True

    def report(self) -> dict[str, Any]:
        out: dict[str, Any] = {"vision_checks": self.checks, "vision_vetoes": self.vetoes}
        if not self.vetoes_left:
            out["vision_vetoes_exhausted"] = True
        return out


def wants_step_image(mode: str, *, overlay: bool, frame_page: bool, unchanged: bool, stage: str, stuck: bool) -> bool:
    """Whether this step's decision call gets the screenshot."""
    if mode == "1":
        return True
    if mode != "auto":
        return False
    return overlay or frame_page or unchanged or stuck or stage in AUTO_STAGES


def veto_note(answer_reason: str) -> str:
    return (
        "the page's payment signals fired, but the screenshot shows this is not the payment step"
        + (f" ({answer_reason[:120]})" if answer_reason else "")
        + ": carry on with this step's own fields and its Continue button"
    )
