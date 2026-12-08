"""A bot vendor's block page ('Access to this page has been denied', 'Press & Hold') is a bot check, read from its
markup and title and not only from its text (cdp_guard.bot_check), and a model answer naming human verification goes
to the same operator wait instead of ending the run.

A store's product link led to such a page. No 'Bot check' line was logged, the model clicked 'Press & Hold' (a click,
not a hold) and the run ended BLOCKED after 44 s with no operator hand-off.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import bot_check
from checkout_navigator.engine.classifier import names_human_check

BLOCK = """<!doctype html><html lang="en"><head><meta name="description" content="px-captcha">
<title>Access to this page has been denied</title></head><body>
<div id="px-captcha-wrapper" dir="auto"><div class="px-captcha-container">
 <div class="px-captcha-header">Before we continue...</div>
 <div class="px-captcha-message">Press &amp; Hold to confirm you are<br>a human (and not a bot).</div>
 <div id="px-captcha" style="display: block; min-width: 253px;"><iframe title="Human verification challenge" style="width:253px;height:60px"></iframe></div>
 <p>Reference ID 0761dff0-0000</p></div></div>{filler}</body></html>"""
# The same page with a long hidden block (a vendor's script text, translations) that pushes innerText past the limit.
FILLER = '<div style="position:absolute;left:-9999px">' + "Lorem ipsum dolor sit amet. " * 120 + "</div>"


@needs_chrome
@pytest.mark.parametrize("filler", ["", FILLER])
def test_the_block_page_is_a_bot_check(tmp_path: Path, filler: str) -> None:
    assert on_page(BLOCK.replace("{filler}", filler), tmp_path, bot_check)


@needs_chrome
def test_the_title_alone_is_enough(tmp_path: Path) -> None:
    html = "<!doctype html><html><head><title>Access to this page has been denied</title></head><body><div id='root'></div></body></html>"
    assert on_page(html, tmp_path, bot_check)


@needs_chrome
def test_a_page_that_is_only_the_vendor_challenge_frame(tmp_path: Path) -> None:
    """The store's address with a body that is nothing but the vendor's frame ('Additional security check is
    required' and an hCaptcha inside it): no block title, no text of its own. The model clicked the hCaptcha for 5
    steps before reporting the block."""
    html = ('<!doctype html><html><head><meta name="robots" content="noindex,nofollow"></head><body style="margin:0">'
            '<iframe id="main-iframe" src="/_Incapsula_Resource?SWUDNSAI=31&amp;xinfo=1" frameborder="0" '
            'width="100%" height="100%">Request unsuccessful.</iframe></body></html>')  # fmt: skip
    assert on_page(html, tmp_path, bot_check)


@pytest.mark.parametrize(
    ("reason", "named"),
    [("Human verification is required via a 'Press and Hold' button.", True),
     ("The page is blocked by a CAPTCHA.", True),
     ("Sign in is required to continue; there is no guest checkout.", False)],
)  # fmt: skip
def test_a_reason_naming_human_verification(reason: str, named: bool) -> None:
    assert names_human_check(reason) is named


class SolvedPage:
    """A page whose human check the operator passes after a few polls."""

    def __init__(self) -> None:
        self.polls = 0

    async def evaluate(self, expression: str) -> object:
        if "location.href, document.title" in expression:
            self.polls += 1
            return ["https://shop.example/p/1", "Access denied" if self.polls < 3 else "Product", ""]
        if "wait_for_load" in expression or "readyState" in expression:
            return True
        return ""  # JS_BOT_CHECK: nothing left

    async def url(self) -> str:
        return "https://shop.example/p/1"


def test_a_reported_human_check_waits_for_the_operator_when_headed(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio  # noqa: PLC0415

    from checkout_navigator.engine import cdp_guard, navigator  # noqa: PLC0415
    from checkout_navigator.engine.classifier import NextAction  # noqa: PLC0415

    async def no_sleep(_s: float) -> None:
        return None

    async def no_settle(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(cdp_guard.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(cdp_guard, "settle", no_settle)
    blocked = NextAction(blocked_reason="Human verification is required via a 'Press and Hold' button.")
    history: list[str] = []
    after = asyncio.run(navigator._after_human_check(SolvedPage(), 1, blocked, {"headless": False}, history))
    assert after.blocked_reason is None and after.stuck and "operator" in history[-1]
    headless = asyncio.run(navigator._after_human_check(SolvedPage(), 1, blocked, {"headless": True}, []))
    assert headless.blocked_reason


# ---- never act on the challenge (Phase 5 #16: 28 clicks on 'Press & Hold') ----------------------------------------
@pytest.mark.parametrize(
    ("instruction", "description", "refused"),
    [("Click the 'Press & Hold' button.", "", True),
     ("Click the button that starts the check.", "Verification button labeled 'Press & Hold' part of a human "
      "verification challenge.", True),
     ("Tick the 'I'm not a robot' box", "", True),
     ("Click the 'Add to cart' button", "'Add to cart' button", False),
     ("Type %cvv% into the 'Security code' field", "'Security code' text field", False)],
)  # fmt: skip
def test_an_action_on_the_challenge_becomes_a_block(instruction: str, description: str, refused: bool) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from checkout_navigator.engine.classifier import NextAction, challenge_as_block  # noqa: PLC0415

    target = SimpleNamespace(description=description, selector="xpath=/html/body/div[1]") if description else None
    after = challenge_as_block(NextAction(instruction=instruction, target=target, reason="r"))
    assert bool(after.blocked_reason) is refused
    if refused:
        assert after.instruction is None and names_human_check(after.blocked_reason)


def test_a_model_that_keeps_pressing_the_button_ends_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Headless, no operator: the first decision to press the button ends the run BLOCKED, with no click."""
    import asyncio  # noqa: PLC0415

    from checkout_navigator.engine import navigator  # noqa: PLC0415
    from checkout_navigator.engine.archetype import EntryClassification, SiteArchetype  # noqa: PLC0415
    from checkout_navigator.engine.cdp_guard import Observation  # noqa: PLC0415
    from checkout_navigator.engine.classifier import NextAction  # noqa: PLC0415
    from checkout_navigator.engine.run_guard import RunGuard  # noqa: PLC0415

    async def press(*_args: object) -> NextAction:
        return NextAction(instruction="Click the 'Press & Hold' button.", reason="human verification")

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(navigator, "determine_next_step", press)
    monkeypatch.setattr(navigator, "snapshot", nothing)
    entry = EntryClassification(archetype=SiteArchetype.CATALOG_RETAIL, reasoning="a store")
    context = {"headless": True, "hints": {}, "guard": RunGuard()}
    history: list[str] = []
    observed = Observation(actions=[], dom={"controls": []}, url="https://shop.example/p/1")
    decision, result = asyncio.run(navigator._decide(None, SolvedPage(), 1, observed, context, entry, history))
    assert decision is None and result is not None and result["status"] == "BLOCKED"
    assert "bot check" in result["reason"] and "refused" in history[0]
