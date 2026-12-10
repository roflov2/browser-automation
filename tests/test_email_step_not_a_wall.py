"""A guest checkout's email step is not a login wall, and a pop-up is not a block (Phase 6 #15). At '/checkout-login'
the page was 'Secure Checkout / My Details' with one 'Your Email' field (named 'username'), a loyalty tick box and a
Continue button, no password; the model reported a sign-in BLOCKED. Elsewhere a voucher sign-up pop-up was reported
as blocking, with its close known."""

from __future__ import annotations

from typing import Any

from checkout_navigator.engine.cdp_guard import Observation
from checkout_navigator.engine.classifier import NextActionModel, _blocked_outcome

EMAIL_STEP = [
    {"tag": "input", "type": "text", "label": "username | Your Email", "value": "tester900010@yahoo.com"},
    {"tag": "input", "type": "checkbox", "label": "I would like to join the store's loyalty program"},
    {"tag": "button", "text": "Continue"},
]
URL = "https://shop.example/checkout-login"
REASON = "This checkout process requires signing into an account or creating one, which blocks guest checkout."


def _outcome(controls: list[dict[str, Any]], reason: str, context: dict[str, Any], dom: dict[str, Any] | None = None) -> Any:
    decision = NextActionModel(target_index=None, instruction=None, reason="r", blocked_reason=reason)
    observed = Observation(dom={"controls": controls, "headings": ["Secure Checkout", "My Details"], **(dom or {})},
                           url=URL)  # fmt: skip
    return _blocked_outcome(decision, observed, context, [])


def test_an_email_only_step_is_refused_as_a_login_block_once() -> None:
    context: dict[str, Any] = {}
    first = _outcome(EMAIL_STEP, REASON, context)
    assert first.stuck and not first.blocked_reason and "only for an email" in first.reason
    again = _outcome(EMAIL_STEP, REASON, context)
    assert again.blocked_reason == REASON  # refused once only


def test_a_password_field_is_still_a_wall() -> None:
    controls = [*EMAIL_STEP, {"tag": "input", "type": "password", "label": "Password"}]
    assert _outcome(controls, REASON, {}).blocked_reason == REASON


def test_a_pop_up_reported_as_a_block_is_closed_instead() -> None:
    context: dict[str, Any] = {}
    reason = "A pop-up overlay requesting sign-up for a voucher blocks further interaction. The button is not listed"
    dom = {"overlay": True, "cover_closes": [{"name": "×", "cover": "Get $10 off", "xpath": "/html[1]/body[1]/div[1]/b[1]"}]}
    outcome = _outcome([{"tag": "button", "text": "Add to Cart"}], reason, context, dom)
    assert outcome.stuck and "'×'" in outcome.reason and context.get("force_cover_close")


def test_a_forced_cover_close_clicks_it_without_the_model() -> None:
    import asyncio  # noqa: PLC0415
    from types import SimpleNamespace  # noqa: PLC0415

    from checkout_navigator.engine import navigator  # noqa: PLC0415

    clicked: list[str] = []

    class Page:
        async def evaluate(self, expression: str) -> bool:
            clicked.append(expression)
            return True

    async def settle(*_args: Any) -> None:
        return None

    close = {"name": "×", "cover": "Get $10 off", "xpath": "/html[1]/body[1]/div[1]/b[1]", "box": "/html[1]/body[1]/div[1]"}
    link = SimpleNamespace(description="'Add to Cart' button", selector="xpath=/html[1]/body[1]/main[1]/button[1]")
    observed = Observation(actions=[link], dom={"cover_closes": [close]}, url=URL)
    navigator.settle, original = settle, navigator.settle  # type: ignore[assignment]
    try:
        assert not asyncio.run(navigator._dismiss_cover(Page(), 3, observed, {}, []))
        history: list[str] = []
        assert asyncio.run(navigator._dismiss_cover(Page(), 3, observed, {"force_cover_close": True}, history))
    finally:
        navigator.settle = original  # type: ignore[assignment]
    assert clicked and "no model call" in history[0]
