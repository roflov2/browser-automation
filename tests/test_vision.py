"""The screenshot payment check and the step image (docs/vision-plan.md). No site is named: the cases are the shapes
of the false and missed DONEs in the Phase 3 ledger."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_decision_call import NoStagehand, fake_llm, observation

from checkout_navigator import ledger
from checkout_navigator.config import ConfigError, load_config
from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import EntryClassification, SiteArchetype
from checkout_navigator.engine.cdp_guard import CheckoutReachedInterrupt, Observation
from checkout_navigator.engine.classifier import NextAction, determine_next_step
from checkout_navigator.engine.vision import (
    MAX_VETOES,
    STEP_IMAGE_NOTE,
    PaymentGate,
    PaymentVerdict,
    confirms,
    scaled,
    wants_step_image,
)
from checkout_navigator.vision_replay import cases, expected, screenshot_of, summary

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"
OPEN = PaymentVerdict(payment_step_open=True, evidence=["Card number", "Expiry date"], page_is="payment",
                      reason="Card form with the order total")  # fmt: skip
NOT_OPEN = PaymentVerdict(payment_step_open=False, evidence=[], page_is="login",
                          reason="A login step with Apple Pay and PayPal buttons")  # fmt: skip
ENTRY = EntryClassification(archetype=SiteArchetype.CATALOG_RETAIL, reasoning="a store")


class FakeLLM:
    """`structured()` answers from a list (an Exception is raised), and records each call's user message."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[Any] = []

    async def structured(self, system: str, user: Any, model: type, name: str) -> Any:
        self.calls.append(user)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakePage:
    def __init__(self, shot: bytes | None = JPEG) -> None:
        self.shot = shot
        self.shots = 0

    async def screenshot(self, **_options: Any) -> bytes:
        self.shots += 1
        if self.shot is None:
            raise RuntimeError("screenshot failed")
        return self.shot

    async def url(self) -> str:
        return "https://shop.example/checkout"


def _page_state(n: int = 1) -> Observation:
    button = SimpleNamespace(description=f"'Continue {n}' button", method="click", selector=f"xpath=/html/body/b[{n}]")
    return Observation(actions=[button], dom={"controls": [], "headings": [f"Step {n}"]}, url="https://shop.example/checkout")


# ---- the verdict --------------------------------------------------------------------------------------------------
def test_a_yes_must_name_a_payment_element_it_sees() -> None:
    assert confirms(OPEN)
    assert not confirms(NOT_OPEN)
    assert not confirms(PaymentVerdict(payment_step_open=True, evidence=[], page_is="payment", reason="yes"))
    assert not confirms(PaymentVerdict(payment_step_open=True, evidence=["Email", "Continue"], page_is="other",
                                       reason="a form"))  # fmt: skip


def test_the_check_sends_one_full_detail_image() -> None:
    llm = FakeLLM(OPEN)
    gate = PaymentGate(llm)
    assert asyncio.run(gate.judge(FakePage(), "k", "https://shop.example/checkout", "wall", 3, "signals")) == "open"
    parts = llm.calls[0]
    assert [p["type"] for p in parts] == ["text", "image_url"]
    assert parts[1]["image_url"]["detail"] == "high" and parts[1]["image_url"]["url"].startswith("data:image/jpeg")
    assert gate.checks == [{"step": 4, "source": "wall", "answer": "open", "page_is": "payment",
                            "evidence": ["Card number", "Expiry date"], "reason": "Card form with the order total"}]  # fmt: skip


def test_one_page_state_is_asked_once_and_a_failure_is_unknown() -> None:
    llm = FakeLLM(RuntimeError("timeout"))
    gate = PaymentGate(llm)
    page = FakePage()
    assert asyncio.run(gate.judge(page, "k", "u", "wall", 0, "w")) == "unknown"
    assert asyncio.run(gate.judge(page, "k", "u", "wall", 1, "w")) == "unknown"
    assert len(llm.calls) == 1
    assert asyncio.run(PaymentGate(FakeLLM()).judge(FakePage(shot=None), "k", "u", "wall", 0, "w")) == "unknown"


# ---- the DONE exits -----------------------------------------------------------------------------------------------
def _gated(*answers: Any) -> tuple[dict[str, Any], FakeLLM]:
    llm = FakeLLM(*answers)
    return {"payment_gate": PaymentGate(llm)}, llm


def test_without_the_check_a_done_stands() -> None:
    assert asyncio.run(navigator._vision_vetoes(FakePage(), {}, _page_state(), "wall", 0, "w", [])) == (False, "dom")


def test_signals_and_screenshot_agreeing_is_dom_plus_vision() -> None:
    context, _ = _gated(OPEN)
    assert asyncio.run(navigator._vision_vetoes(FakePage(), context, _page_state(), "wall", 0, "w", [])) == (
        False, "dom+vision")  # fmt: skip


def test_a_veto_writes_one_note_and_holds_on_the_same_page() -> None:
    context, llm = _gated(NOT_OPEN)
    history: list[str] = []
    state = _page_state()
    assert asyncio.run(navigator._vision_vetoes(FakePage(), context, state, "wall", 5, "w", history)) == (True, "")
    assert asyncio.run(navigator._vision_vetoes(FakePage(), context, state, "wall", 6, "w", history)) == (True, "")
    assert len(llm.calls) == 1 and len(history) == 1
    assert "not the payment step" in history[0] and "login step" in history[0]
    assert context["payment_gate"].vetoes == 1


def test_after_the_last_veto_the_page_decides() -> None:
    context, _ = _gated(*[NOT_OPEN] * (MAX_VETOES + 1))
    results = [asyncio.run(navigator._vision_vetoes(FakePage(), context, _page_state(n), "wall", n, "w", []))
               for n in range(MAX_VETOES + 1)]  # fmt: skip
    assert results[:MAX_VETOES] == [(True, "")] * MAX_VETOES
    assert results[MAX_VETOES] == (False, "dom")
    assert context["payment_gate"].report()["vision_vetoes_exhausted"]


def test_the_wall_check_reuses_the_step_screenshot() -> None:
    context, llm = _gated(OPEN)
    context["step_jpeg"] = b"\xff\xd8step-shot"
    page = FakePage()
    asyncio.run(navigator._vision_vetoes(page, context, _page_state(), "wall", 0, "w", []))
    assert page.shots == 0 and llm.calls[0][1]["image_url"]["url"].endswith("/9hzdGVwLXNob3Q=")


def _second_look(monkeypatch: pytest.MonkeyPatch, signals: bool, context: dict[str, Any]) -> dict[str, Any] | None:
    async def scan(_page: Any) -> dict[str, Any]:
        return {"controls": []}

    async def at_checkout(*_args: Any) -> bool:
        return signals

    async def no_wait(_s: float) -> None:
        return None

    monkeypatch.setattr(navigator, "scan_dom", scan)
    monkeypatch.setattr(navigator, "is_at_checkout", at_checkout)
    monkeypatch.setattr(navigator.asyncio, "sleep", no_wait)
    decision = NextAction(instruction=None, reason="The payment step is showing on this page")
    return asyncio.run(navigator._second_look(FakePage(), 7, decision, _page_state(), context, [], ENTRY))


def test_a_payment_step_no_signal_caught_is_done_on_the_screenshot(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _gated(OPEN)
    result = _second_look(monkeypatch, signals=False, context=context)
    assert result is not None and result["status"] == "DONE" and result["confirmed_by"] == "vision"


def test_without_the_screenshot_saying_so_it_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _gated(NOT_OPEN)
    assert _second_look(monkeypatch, signals=False, context=context) is None
    assert _second_look(monkeypatch, signals=False, context={}) is None


def test_a_brake_on_a_page_that_is_not_payment_refuses_the_click_and_goes_on() -> None:
    context, _ = _gated(NOT_OPEN)
    history: list[str] = []
    brake = CheckoutReachedInterrupt("Don't Pay $499", "pay $4")
    decision = NextAction(instruction="Click the 'Don't Pay $499' link")
    result = asyncio.run(navigator._brake_end(FakePage(), 2, brake, decision, _page_state(), context, history, ENTRY))
    assert result is None and "refused" in history[-1] and "not the payment step" in history[-1]


def test_a_brake_on_the_payment_step_is_done() -> None:
    context, _ = _gated(OPEN)
    brake = CheckoutReachedInterrupt("Place order", "place order")
    decision = NextAction(instruction="Click the 'Place order' button")
    result = asyncio.run(navigator._brake_end(FakePage(), 9, brake, decision, _page_state(), context, [], ENTRY))
    assert result is not None and result["status"] == "DONE" and result["confirmed_by"] == "dom+vision"
    assert result["stopped_by"] == "safety_brake"


def test_the_final_look_vetoed_is_not_done(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scan(_page: Any) -> dict[str, Any]:
        return {"controls": []}

    async def at_checkout(*_args: Any) -> bool:
        return True

    monkeypatch.setattr(navigator, "scan_dom", scan)
    monkeypatch.setattr(navigator, "is_at_checkout", at_checkout)
    context, _ = _gated(NOT_OPEN)
    context["max_steps"] = 30
    result = asyncio.run(navigator._final_look(None, FakePage(), context, [], ENTRY))
    assert result["status"] == "MAX_STEPS_EXCEEDED" and result["vision_overruled"]


# ---- the step image -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("mode", "triggers", "wanted"),
    [("0", {"overlay": True}, False), ("1", {}, True), ("auto", {}, False), ("auto", {"overlay": True}, True),
     ("auto", {"frame_page": True}, True), ("auto", {"unchanged": True}, True), ("auto", {"stuck": True}, True),
     ("auto", {"stage": "address"}, True), ("auto", {"stage": "browse"}, False)],
)  # fmt: skip
def test_which_steps_get_the_screenshot(mode: str, triggers: dict[str, Any], wanted: bool) -> None:
    flags = {"overlay": False, "frame_page": False, "unchanged": False, "stage": "product", "stuck": False, **triggers}
    assert wants_step_image(mode, **flags) is wanted


def test_the_step_image_is_taken_only_when_asked() -> None:
    elements = _page_state()
    off: dict[str, Any] = {"vision_per_step": "0", "llm": object()}
    page = FakePage()
    asyncio.run(navigator._step_image(page, elements, off, None))
    assert off["step_image"] is None and page.shots == 0
    on: dict[str, Any] = {"vision_per_step": "1", "llm": object()}
    asyncio.run(navigator._step_image(page, elements, on, None))
    assert on["step_image"] == JPEG and on["step_jpeg"] == JPEG and on["step_images"] == 1
    failed: dict[str, Any] = {"vision_per_step": "1", "llm": object()}
    asyncio.run(navigator._step_image(FakePage(shot=None), elements, failed, None))
    assert failed["step_image"] is None


def test_the_decision_call_carries_the_image_only_when_there_is_one() -> None:
    reply = json.dumps({"target_index": 0, "instruction": "Click the 'Continue' button", "blocked_reason": None,
                        "reason": "cart"})  # fmt: skip
    llm, completions = fake_llm([reply, reply])
    asyncio.run(determine_next_step(NoStagehand(), observation(), ["step 1: earlier"], {"llm": llm}))
    asyncio.run(determine_next_step(NoStagehand(), observation(), ["step 1: earlier"],
                                    {"llm": llm, "step_image": JPEG}))  # fmt: skip
    plain, with_image = completions.requests
    assert isinstance(plain["messages"][1]["content"], str)
    assert STEP_IMAGE_NOTE.strip() not in plain["messages"][0]["content"]
    parts = with_image["messages"][1]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url"] and "step 1: earlier" in parts[0]["text"]
    assert STEP_IMAGE_NOTE.strip() in with_image["messages"][0]["content"]


def test_a_scaled_screenshot_is_smaller() -> None:
    image = pytest.importorskip("PIL.Image")
    out = io.BytesIO()
    image.new("RGB", (1440, 1000), "white").save(out, format="JPEG")
    small = scaled(out.getvalue(), 0.71)
    with image.open(io.BytesIO(small)) as resized:
        assert resized.size == (1022, 710)
    assert scaled(out.getvalue(), 1.0) == out.getvalue()


# ---- config -------------------------------------------------------------------------------------------------------
def _vision_env(monkeypatch: pytest.MonkeyPatch, **env: str) -> None:
    for name in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_DEPLOYMENT", "TOGETHER_API_KEY", "TOGETHER_MODEL", "TOGETHER_VISION",
                 "VISION_DONE_CHECK", "VISION_PER_STEP", "MAX_RUN_TOKENS", "LOCAL"):  # fmt: skip
        monkeypatch.setenv(name, env.get(name, ""))  # set, so a machine's .env cannot fill it in


def test_with_azure_the_done_check_is_on_and_the_step_image_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _vision_env(monkeypatch, AZURE_OPENAI_ENDPOINT="https://x.example", AZURE_OPENAI_DEPLOYMENT="gpt-4o")
    config = load_config()
    assert config.vision_done_check and config.vision_per_step == "0" and config.max_run_tokens == 350_000


def test_the_step_image_raises_the_token_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _vision_env(monkeypatch, AZURE_OPENAI_ENDPOINT="https://x.example", AZURE_OPENAI_DEPLOYMENT="gpt-4o",
                VISION_PER_STEP="1")  # fmt: skip
    assert load_config().max_run_tokens == 400_000
    _vision_env(monkeypatch, AZURE_OPENAI_ENDPOINT="https://x.example", AZURE_OPENAI_DEPLOYMENT="gpt-4o",
                VISION_PER_STEP="auto", MAX_RUN_TOKENS="450000")  # fmt: skip
    assert load_config().max_run_tokens == 450_000


def test_without_a_model_that_takes_images_vision_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _vision_env(monkeypatch, TOGETHER_API_KEY="k", TOGETHER_MODEL="m", VISION_PER_STEP="1", VISION_DONE_CHECK="1")
    config = load_config()
    assert not config.vision_done_check and config.vision_per_step == "0"
    _vision_env(monkeypatch, TOGETHER_API_KEY="k", TOGETHER_MODEL="m", TOGETHER_VISION="1")
    assert load_config().vision_done_check


def test_a_bad_step_image_mode_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _vision_env(monkeypatch, VISION_PER_STEP="always")
    with pytest.raises(ConfigError):
        load_config()


# ---- ledger and replay --------------------------------------------------------------------------------------------
def test_the_ledger_keeps_the_vision_fields_and_lists_them(tmp_path: Path) -> None:
    run = tmp_path / "shop.example" / "2026-12-09_10-00-00"
    entry = ledger.entry_for({"status": "DONE", "confirmed_by": "vision", "vision_vetoes": 1}, run)
    assert entry["confirmed_by"] == "vision" and entry["vision_vetoes"] == 1
    plain = ledger.entry_for({"status": "DONE"}, run)
    assert "confirmed_by" not in plain
    assert "## Screenshot checks" in ledger.render([entry])
    assert "## Screenshot checks" not in ledger.render([plain])


def test_the_replay_labels_and_scores_runs(tmp_path: Path) -> None:
    assert expected({"status": "DONE", "category": "ok"}) is True
    assert expected({"status": "DONE", "category": "contract"}) is False
    assert expected({"status": "BLOCKED", "diagnosis": "Missed DONE. The payment section was open"}) is True
    assert expected({"status": "BLOCKED", "category": "genuine_block"}) is None
    entries = [{"run": "logs/a/1", "started": "2026-12-08 09:00:00", "status": "DONE", "category": "ok"},
               {"run": "logs/b/2", "started": "2026-12-01 09:00:00", "status": "DONE", "category": "contract"}]  # fmt: skip
    assert [e["run"] for e, _ in cases(entries, [], "2026-12-07")] == ["logs/a/1"]
    assert [e["run"] for e, _ in cases(entries, ["b/2"], "")] == ["logs/b/2"]
    shots = tmp_path / "screenshots"
    shots.mkdir()
    for name in ("step-03_click.jpg", "step-04_checkout-reached.jpg", "final.jpg"):
        (shots / name).write_bytes(JPEG)
    assert screenshot_of(tmp_path, done=True).name == "step-04_checkout-reached.jpg"
    assert screenshot_of(tmp_path, done=False).name == "final.jpg"
    rows = [{"expected": True, "read_as": True}, {"expected": False, "read_as": False},
            {"expected": True, "read_as": None}]  # fmt: skip
    assert summary(rows) == {"checked": 2, "skipped": 1, "real_done_confirmed": "1/1", "false_done_passed": "0/1",
                             "passes_bar": True}  # fmt: skip
    assert not summary([{"expected": False, "read_as": True}])["passes_bar"]
