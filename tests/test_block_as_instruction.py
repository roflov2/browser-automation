"""A block written into `instruction` ends the run; creating an account is never an action."""

from __future__ import annotations

import asyncio
import json

import pytest
from test_decision_call import NoStagehand, fake_llm, observation

from checkout_navigator.engine.cdp_guard import SelfExplainedRefusal
from checkout_navigator.engine.classifier import BLOCK_AS_INSTRUCTION, CREATE_ACCOUNT, determine_next_step
from checkout_navigator.engine.navigator import refuse_account_creation, refuse_account_path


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


def test_a_server_refusal_written_as_an_instruction_ends_the_run_blocked() -> None:
    """A CDN's error page in place of the store: the model said so on every step, and the run scrolled it for 30."""
    decision = _decide("Report blocked The site returned a 403 ERROR page ('The request could not be satisfied')",
                       "no elements, no navigation and no way to browse")  # fmt: skip
    assert decision.blocked_reason and not decision.stuck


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


def test_closing_a_sign_up_popup_is_not_signing_up() -> None:
    refuse_account_creation("Click the 'Close' button in the 'Sign up to get first dibs, extra savings' popup", None)
    refuse_account_creation("Click 'No thanks' on the 'Join now' banner", None)
    with pytest.raises(SelfExplainedRefusal):
        refuse_account_creation("Click 'Sign up' in the popup, then 'Close'", None)


def _sign_in_page(*extra: dict[str, object]) -> object:
    from stagehand._generated.models import Action  # noqa: PLC0415

    from checkout_navigator.engine.cdp_guard import Observation  # noqa: PLC0415

    field = Action(selector="xpath=//input[1]", description="'Enter mobile number or email' text field (empty)",
                   method="fill", arguments=[])  # fmt: skip
    button = Action(selector="xpath=//button[1]", description="'Continue' button", method="click", arguments=[])
    controls = [{"tag": "input", "type": "email", "label": "Enter mobile number or email"}, *extra]
    return Observation(actions=[field, button], dom={"controls": controls})


def _decide_on(observed: object, blocked_reason: str) -> object:
    reply = {"target_index": None, "instruction": None, "blocked_reason": blocked_reason, "reason": "sign-in page"}
    llm, _ = fake_llm([json.dumps(reply)])
    return asyncio.run(determine_next_step(NoStagehand(), observed, [], {"llm": llm}))


def test_an_email_only_sign_in_is_signed_in_not_blocked() -> None:
    decision = _decide_on(_sign_in_page(), "Sign in or create account page with no guest checkout")
    assert decision.instruction == "Type %email% into the 'Enter mobile number or email' field"
    assert decision.blocked_reason is None and decision.target is not None


def test_a_password_field_keeps_it_blocked() -> None:
    password = {"tag": "input", "type": "password", "label": "Password"}
    decision = _decide_on(_sign_in_page(password), "Sign in required: password")
    assert decision.blocked_reason and decision.instruction is None


def test_a_captcha_is_still_a_block() -> None:
    decision = _decide_on(_sign_in_page(), "CAPTCHA: verify you are human")
    assert decision.blocked_reason and decision.instruction is None


def test_the_reason_inside_an_instruction_is_not_what_is_clicked() -> None:
    """Best & Less: a size click explained with 'did not register as selected' was refused as registering."""
    refuse_account_creation(
        "Click the available size option '13-3' in the 'Select size' group, since '5-8' and '2-5' did not register "
        "as selected.", None,
    )  # fmt: skip


def test_a_quoted_or_targeted_sign_up_is_still_refused() -> None:
    from stagehand._generated.models import Action  # noqa: PLC0415

    with pytest.raises(SelfExplainedRefusal):
        refuse_account_creation("Click the 'Register' button to continue", None)
    with pytest.raises(SelfExplainedRefusal):
        refuse_account_creation("Click sign up now", None)
    target = Action(selector="xpath=/b", description="'Create an account' button for 'Checkout'", method="click",
                    arguments=[])  # fmt: skip
    with pytest.raises(SelfExplainedRefusal):
        refuse_account_creation("Click the button to continue", target)


def _account_step(*labels: str) -> object:
    from checkout_navigator.engine.cdp_guard import Observation  # noqa: PLC0415

    return Observation(dom={"controls": [{"tag": "button", "text": label} for label in labels]})


@pytest.mark.parametrize("label", ["Continue with Email", "Sign In", "Log in", "Continue with Google"])
def test_the_account_path_is_refused_while_the_page_offers_a_guest_checkout(label: str) -> None:
    """'We'll check if you have an account' over 'Continue with Email', with 'Checkout As Guest' below: the email path
    opened a loyalty sign-up form, and the run ended BLOCKED as sign-in only."""
    observed = _account_step("Continue with Email", "Sign In", "Checkout As Guest")
    with pytest.raises(SelfExplainedRefusal, match="Checkout As Guest"):
        refuse_account_path(f"Click the '{label}' button", None, observed)


def test_the_guest_button_and_a_page_without_one_are_left_alone() -> None:
    refuse_account_path("Click the 'Checkout As Guest' button", None, _account_step("Continue with Email", "Checkout As Guest"))
    refuse_account_path("Click the 'Continue with Email' button", None, _account_step("Continue with Email"))
    refuse_account_path("Click the 'Continue' button", None, _account_step("Continue", "Continue as guest"))
    disabled = _account_step("Sign In")
    disabled.dom["controls"].append({"tag": "button", "text": "Guest checkout", "disabled": True})
    refuse_account_path("Click the 'Sign In' button", None, disabled)
