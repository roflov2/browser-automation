"""Guard rails: the token cap, the plumbing tripwire and the contract counters (run_guard.py)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from checkout_navigator.engine.run_guard import RunGuard, reason_contradicts


def _llm(calls: int = 0, tokens: int = 0) -> SimpleNamespace:
    return SimpleNamespace(calls=calls, total_tokens=tokens, input_tokens=tokens, output_tokens=0, schema_reasks=0)


def test_the_same_decision_error_three_times_trips_the_wire() -> None:
    guard = RunGuard()
    for _ in range(2):
        guard.note_decision("Click x", "decision failed: 'coroutine' object has no attribute 'choices'")
    assert guard.plumbing_failure() is None
    guard.note_decision("Click x", "decision failed: 'coroutine' object has no attribute 'choices'")
    assert "3 steps in a row" in (guard.plumbing_failure() or "")


def test_a_good_decision_resets_the_error_streak() -> None:
    guard = RunGuard()
    guard.note_decision("Click x", "decision failed: TimeoutError")
    guard.note_decision("Click x", "decision failed: TimeoutError")
    guard.note_decision("Click 'Add to cart'", "product page")
    guard.note_decision("Click x", "decision failed: TimeoutError")
    assert guard.plumbing_failure() is None


def test_different_errors_do_not_trip_the_wire() -> None:
    guard = RunGuard()
    for error in ("TimeoutError", "APITimeoutError", "TimeoutError"):
        guard.note_decision("Click x", f"decision failed: {error}")
    assert guard.plumbing_failure() is None


def test_calls_without_token_usage_trip_the_wire() -> None:
    guard = RunGuard()
    assert guard.plumbing_failure(_llm(calls=4)) is None
    assert "none reported token usage" in (guard.plumbing_failure(_llm(calls=5)) or "")
    assert guard.plumbing_failure(_llm(calls=5, tokens=900)) is None


def test_the_token_cap() -> None:
    assert asyncio.run(RunGuard(max_tokens=1000).over_budget(None, _llm(tokens=999))) is None
    assert asyncio.run(RunGuard(max_tokens=1000).over_budget(None, _llm(tokens=1000))) == 1000
    assert asyncio.run(RunGuard(max_tokens=0).over_budget(None, _llm(tokens=10**9))) is None


def test_a_reason_that_types_while_the_instruction_clicks_is_a_violation() -> None:
    assert reason_contradicts("Click Search textbox", "The field needs text; I'll type a product name into it")
    assert reason_contradicts("Click the 'Size' dropdown", "Select the first available size")
    assert not reason_contradicts("Type 'socks' into the 'Search' field", "I'll type a product name")
    assert not reason_contradicts("Click 'Add to cart'", "The size is selected; add the product")
    guard = RunGuard()
    guard.note_decision("Click Search textbox", "I'll type a search term into the box")
    assert guard.report() == {"reason_contradicts_instruction": 1}


def test_the_report_includes_schema_reasks() -> None:
    guard = RunGuard()
    guard.note_violation("missing_instruction")
    llm = _llm()
    llm.schema_reasks = 2
    assert guard.report(llm) == {"missing_instruction": 1, "schema_reask": 2}
