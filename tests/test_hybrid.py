"""Hybrid two-tier LLM routing: config, HybridLLM adapter, escalation triggers, block verification and telemetry."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.config import (
    AzureConfig,
    ConfigError,
    HybridConfig,
    LocalConfig,
    load_config,
)
from checkout_navigator.engine.archetype import EntryClassification, SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation
from checkout_navigator.engine.classifier import NextActionModel, determine_next_step
from checkout_navigator.engine.hybrid_llm import HybridLLM
from checkout_navigator.engine.navigator import _decide, _escalation_reason, _step_image
from checkout_navigator.engine.run_guard import RunGuard, token_usage
from checkout_navigator.engine.vision import PaymentVerdict, check_payment_page

HYBRID_ENV = (
    "LLM_PROVIDER",
    "LOCAL",
    "LOCAL_LLM_URL",
    "LOCAL_MODEL",
    "LOCAL_API_KEY",
    "LOCAL_VISION",
    "LOCAL_TIMEOUT_MS",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_DEPLOYMENT",
    "GOVAI_API_KEY",
    "GOVAI_BASE_URL",
    "GOVAI_MODEL",
    "TOGETHER_API_KEY",
    "TOGETHER_MODEL",
    "TOGETHER_VISION",
    "STRONG_LLM_PROVIDER",
    "STRONG_LLM_URL",
    "STRONG_LLM_MODEL",
    "STRONG_LLM_API_KEY",
    "STRONG_LLM_VISION",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "HYBRID_ESCALATE",
    "HYBRID_ESCALATION_IMAGE",
    "HYBRID_STAGEHAND",
    "VISION_DONE_CHECK",
    "VISION_PER_STEP",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in HYBRID_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


class FakeTier:
    """Minimal stand-in for `AzureLLM` recording calls, prompts, images and synthetic token counts."""

    def __init__(self, answers: list[Any] | None = None, *, tokens_per_call: tuple[int, int] = (1000, 100)) -> None:
        self.answers = list(answers or [])
        self.tokens_per_call = tokens_per_call
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_tokens = 0
        self.schema_reasks = 0
        self.structured_calls: list[tuple[str, Any, str]] = []
        self.stagehand_calls: list[Any] = []

    def _charge(self) -> None:
        inp, out = self.tokens_per_call
        self.calls += 1
        self.input_tokens += inp
        self.output_tokens += out
        self.total_tokens += inp + out

    async def __call__(self, params: Any) -> dict[str, Any]:
        self._charge()
        self.stagehand_calls.append(params)
        return {"data": {"ok": True}}

    async def structured(self, system: str, user: Any, model: type[Any], name: str) -> Any:
        self._charge()
        self.structured_calls.append((system, user, name))
        if self.answers:
            return self.answers.pop(0)
        return model.model_validate({"answer": "ok"})


def _make_hybrid(
    fast_answers: list[Any] | None = None,
    strong_answers: list[Any] | None = None,
    *,
    fast_vision: bool = True,
    strong_vision: bool = True,
    escalate: bool = True,
    escalation_image: bool = True,
    stagehand_tier: str = "strong",
) -> tuple[HybridLLM, FakeTier, FakeTier]:
    fast = FakeTier(fast_answers, tokens_per_call=(2000, 80))
    strong = FakeTier(strong_answers, tokens_per_call=(3000, 120))
    cfg = HybridConfig(
        strong=AzureConfig(endpoint="https://example.openai.azure.com", deployment="gpt-4o"),
        strong_vision=strong_vision,
        fast_vision=fast_vision,
        escalate=escalate,
        escalation_image=escalation_image,
        stagehand_tier=stagehand_tier,
    )
    hybrid = HybridLLM(fast, strong, cfg, fast_name="Local qwen4-35b-fast", strong_name="Azure gpt-4o")
    return hybrid, fast, strong


def _obs(url: str = "https://shop.example/item", *, overlay: bool = False, controls: list[dict[str, Any]] | None = None) -> Observation:
    action = SimpleNamespace(description="'Add to cart' button", selector="xpath=//button", method="click")
    dom = {"url": url, "overlay": overlay, "controls": controls or [{"tag": "button", "text": "Add to cart", "xpath": "//button"}]}
    return Observation(actions=[action], dom=dom, url=url)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def test_config_hybrid_local_plus_azure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL", "true")
    monkeypatch.setenv("LOCAL_VISION", "0")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
    monkeypatch.setenv("STRONG_LLM_PROVIDER", "azure")

    cfg = load_config()
    assert isinstance(cfg.llm.callback, LocalConfig)
    assert cfg.llm.hybrid is not None
    assert isinstance(cfg.llm.hybrid.strong, AzureConfig)
    assert not cfg.llm.hybrid.fast_vision
    assert cfg.llm.hybrid.strong_vision
    assert cfg.vision_done_check  # strong tier sees images even though local doesn't
    assert "Hybrid: fast Local" in cfg.llm.description
    assert "strong Azure deployment gpt-4o" in cfg.llm.description


def test_config_hybrid_openai_compatible(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL", "true")
    monkeypatch.setenv("STRONG_LLM_PROVIDER", "openai")
    monkeypatch.setenv("STRONG_LLM_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    monkeypatch.setenv("STRONG_LLM_MODEL", "gemini-4-neon")
    monkeypatch.setenv("GOOGLE_GENERATIVE_AI_API_KEY", "gemini-secret-key")
    monkeypatch.setenv("HYBRID_STAGEHAND", "fast")

    cfg = load_config()
    assert cfg.llm.hybrid is not None
    assert isinstance(cfg.llm.hybrid.strong, LocalConfig)
    assert cfg.llm.hybrid.strong.model == "gemini-4-neon"
    assert cfg.llm.hybrid.strong.api_key == "gemini-secret-key"
    assert cfg.llm.hybrid.stagehand_tier == "fast"


def test_config_hybrid_rejects_same_provider_or_missing_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRONG_LLM_PROVIDER", "azure")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
    with pytest.raises(ConfigError, match="already the fast model"):
        load_config()

    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT")
    monkeypatch.delenv("AZURE_OPENAI_DEPLOYMENT")
    monkeypatch.setenv("LLM_PROVIDER", "stagehand")
    with pytest.raises(ConfigError, match="needs a fast model"):
        load_config()


# ---------------------------------------------------------------------------
# HybridLLM routing & telemetry
# ---------------------------------------------------------------------------
def test_hybrid_llm_stagehand_and_structured_routing() -> None:
    hybrid, fast, strong = _make_hybrid(
        fast_answers=[NextActionModel(target_index=0, instruction="Click 'Add to cart'", reason="Add item")],
        strong_answers=[NextActionModel(target_index=0, instruction="Click 'Checkout'", reason="Proceed")],
        fast_vision=False,
        strong_vision=True,
        stagehand_tier="strong",
    )

    async def run() -> None:
        # Stagehand observe() callback routes to strong
        await hybrid({"messages": []})
        assert len(strong.stagehand_calls) == 1 and len(fast.stagehand_calls) == 0

        # Text-only structured() defaults to fast
        ans_fast = await hybrid.structured("sys", "text prompt", NextActionModel, "next_action")
        assert ans_fast.instruction == "Click 'Add to cart'"
        assert len(fast.structured_calls) == 1

        # Image structured() auto-routes to strong when fast_vision=False
        img_user = [{"type": "text", "text": "classify"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA"}}]
        ans_strong = await hybrid.structured("sys", img_user, NextActionModel, "landing_page")
        assert ans_strong.instruction == "Click 'Checkout'"
        assert len(strong.structured_calls) == 1

        # Token aggregation + breakdown
        usage = await token_usage(None, hybrid)
        assert usage is not None
        assert usage["total"] == fast.total_tokens + strong.total_tokens
        breakdown = hybrid.token_breakdown()
        assert breakdown["fast"]["calls"] == 1
        assert breakdown["strong"]["calls"] == 2

    asyncio.run(run())


def test_payment_check_always_uses_strong_tier() -> None:
    verdict = PaymentVerdict(
        payment_step_open=True, evidence=["Card number"], page_is="payment", fulfilment="delivery", reason="Card fields"
    )
    hybrid, fast, strong = _make_hybrid(strong_answers=[verdict])

    async def run() -> None:
        res = await check_payment_page(hybrid, b"\xff\xd8\xff", "https://shop.example/pay", "wall", 10_000)
        assert res is not None and res.payment_step_open
        assert strong.calls == 1 and fast.calls == 0

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Escalation triggers & block verification
# ---------------------------------------------------------------------------
def test_escalation_reasons() -> None:
    hybrid, _, _ = _make_hybrid()
    obs = _obs()
    base_ctx: dict[str, Any] = {"llm": hybrid}

    assert _escalation_reason(obs, base_ctx, None) is None
    assert _escalation_reason(obs, {**base_ctx, "last_stuck": True}, None) == "stuck"
    assert _escalation_reason(obs, {**base_ctx, "recent_steps": ["step 1: Click X refused: covered"]}, None) == "refused"
    assert _escalation_reason(obs, {**base_ctx, "stage_hint": "TAKING TOO LONG"}, None) == "stage_budget"
    assert _escalation_reason(_obs(overlay=True), base_ctx, None) == "overlay"


def test_step_image_attaches_screenshot_on_escalation() -> None:
    hybrid, _, _ = _make_hybrid(fast_vision=False, strong_vision=True, escalation_image=True)
    obs = _obs()

    class FakePage:
        def __init__(self) -> None:
            self.shots = 0

        async def screenshot(self, **_kwargs: Any) -> bytes:
            self.shots += 1
            return b"fake-jpeg-bytes"

    async def run() -> None:
        page = FakePage()
        # Routine step: fast tier, no screenshot (VISION_PER_STEP=0)
        ctx: dict[str, Any] = {"llm": hybrid, "vision_per_step": "0"}
        await _step_image(page, obs, ctx, None)
        assert ctx["decision_tier"] == "fast"
        assert ctx["step_image"] is None
        assert page.shots == 0

        # Escalated step (stuck): strong tier + screenshot
        ctx["last_stuck"] = True
        await _step_image(page, obs, ctx, None)
        assert ctx["decision_tier"] == "strong"
        assert ctx["escalation_reason"] == "stuck"
        assert ctx["step_image"] == b"fake-jpeg-bytes"
        assert page.shots == 1

    asyncio.run(run())


def test_decide_verifies_fast_blocked_with_strong_tier() -> None:
    fast_block = NextActionModel(
        target_index=None,
        instruction=None,
        blocked_reason="Sign-in required, no guest checkout",
        reason="Looks like a login wall",
    )
    strong_rescue = NextActionModel(
        target_index=0,
        instruction="Click 'Continue as guest'",
        blocked_reason=None,
        reason="Guest checkout button is available below the sign-in form",
    )
    hybrid, fast, strong = _make_hybrid(fast_answers=[fast_block], strong_answers=[strong_rescue])
    action = SimpleNamespace(description="'Continue as guest' button", selector="xpath=//button", method="click")
    obs = Observation(
        actions=[action],
        dom={
            "url": "https://shop.example/checkout/login",
            "overlay": False,
            "controls": [
                {"tag": "input", "type": "password", "label": "Password", "xpath": "//input"},
                {"tag": "button", "text": "Continue as guest", "xpath": "//button"},
            ],
        },
        url="https://shop.example/checkout/login",
    )
    entry = EntryClassification(SiteArchetype.CATALOG_RETAIL, "store")

    class FakePage:
        async def screenshot(self, **_kwargs: Any) -> bytes:
            return b"jpeg"

    async def run() -> None:
        ctx: dict[str, Any] = {
            "llm": hybrid,
            "hints": {},
            "guard": RunGuard(),
            "decision_tier": "fast",
            "escalation_reason": None,
            "headless": True,
        }
        history: list[str] = []
        decision, end = await _decide(None, FakePage(), 0, obs, ctx, entry, history)
        assert end is None  # rescued! did not end BLOCKED
        assert decision is not None and decision.instruction == "Click 'Continue as guest'"
        assert fast.calls == 1 and strong.calls == 1
        assert hybrid.escalations["verify_block"] == 1
        # Strong verification call received the screenshot
        _, strong_user, _ = strong.structured_calls[0]
        assert isinstance(strong_user, list) and any(p.get("type") == "image_url" for p in strong_user)

    asyncio.run(run())


def test_determine_next_step_respects_decision_tier() -> None:
    fast_ans = NextActionModel(target_index=0, instruction="Click 'Add to cart'", reason="routine")
    strong_ans = NextActionModel(target_index=0, instruction="Click 'Add to cart'", reason="escalated")
    hybrid, fast, strong = _make_hybrid(fast_answers=[fast_ans], strong_answers=[strong_ans])
    obs = _obs()

    async def run() -> None:
        d1 = await determine_next_step(None, obs, (), {"llm": hybrid, "decision_tier": "fast"})
        assert d1.reason == "routine" and fast.calls == 1 and strong.calls == 0

        d2 = await determine_next_step(None, obs, (), {"llm": hybrid, "decision_tier": "strong"})
        assert d2.reason == "escalated" and fast.calls == 1 and strong.calls == 1

    asyncio.run(run())
