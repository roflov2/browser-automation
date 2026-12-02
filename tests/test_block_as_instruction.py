"""A block written into `instruction` ends the run; creating an account is never an action."""

from __future__ import annotations

import asyncio
import json

import pytest
from test_decision_call import NoStagehand, fake_llm, observation

from checkout_navigator.engine.cdp_guard import SelfExplainedRefusal
from checkout_navigator.engine.classifier import BLOCK_AS_INSTRUCTION, CREATE_ACCOUNT, determine_next_step
from checkout_navigator.engine.navigator import refuse_account_creation


@pytest.mark.parametrize(
    "instruction",
    ["report_blocked", "Report blocked: the flow requires an account", "Report as blocked: sign-in gate", "STOP",
     "STOP - the page cannot be advanced", "No permitted action exists on this page — stop the flow here.",
     "Blocked — cannot advance to the Payment step.",
     "Report the sign-in gate as a blocker — no guest checkout option is offered.",
     "No further action is possible on this page. STOP and report a blocker"],
)  # fmt: skip
def test_block_reports_are_recognised(instruction: str) -> None:
    assert BLOCK_AS_INSTRUCTION.search(instruction)


@pytest.mark.parametrize(
    "instruction", ["Click 'Stop & Shop deals'", "Click the 'Continue' button", "Type %email% into 'Email'"]
)
def test_actions_are_not(instruction: str) -> None:
    assert not BLOCK_AS_INSTRUCTION.search(instruction)


def _decide(instruction: str, reason: str) -> object:
    llm, _ = fake_llm([json.dumps({"target_index": None, "instruction": instruction, "reason": reason})])
    return asyncio.run(determine_next_step(NoStagehand(), observation(), [], {"llm": llm}))


def test_a_sign_in_gate_written_as_an_instruction_ends_the_run_blocked() -> None:
    decision = _decide("Report blocked: this is an account gate with no guest checkout path", "sign-in required")
    assert decision.blocked_reason and decision.instruction is None and not decision.stuck


def test_giving_up_without_a_real_block_is_stuck() -> None:
    decision = _decide("STOP - the page cannot be advanced", "nothing changes on this page")
    assert decision.stuck and decision.blocked_reason is None


@pytest.mark.parametrize(
    "label", ["Create an account", "Proceed to create an account", "Sign up", "Register", "Join now"]
)
def test_account_creation_is_refused(label: str) -> None:
    assert CREATE_ACCOUNT.search(label)
    with pytest.raises(SelfExplainedRefusal, match="never create an account"):
        refuse_account_creation(f"Click the '{label}' button", None)


def test_guest_checkout_is_not() -> None:
    refuse_account_creation("Click 'Continue as guest'", None)
    refuse_account_creation("Click 'Checkout'", None)
