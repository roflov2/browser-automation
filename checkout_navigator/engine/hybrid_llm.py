"""Two-tier LLM routing: a fast/cheap model for routine steps, and a strong model for hard ones.

`HybridLLM` wraps two `AzureLLM` instances (`fast` and `strong`) behind the same interface (`__call__` for Stagehand's
callback and `structured()` for direct calls), so the rest of the engine treats it like a single adapter unless it
asks for a specific tier:

- Routine `determine_next_step` calls go to `fast` (e.g. a local small MoE model of about 30B parameters).
- Step-0 archetype classification goes to `fast` when it sees images, else `strong`.
- Visual payment-wall checks (`vision.py`) go to `strong`.
- Escalated decisions (stuck, unchanged page, refusal, over stage budget, frame page, or verifying a `BLOCKED`
  verdict) go to `strong`, with a screenshot attached when `HYBRID_ESCALATION_IMAGE` is on.
- Stagehand's own `observe()` / `act()` fallback calls (heavy accessibility trees) go to `strong` by default
  (`HYBRID_STAGEHAND=strong`).

Token counts and schema re-asks aggregate across both tiers so `RunGuard` and `MAX_RUN_TOKENS` cap the combined spend,
while `token_breakdown()` reports `fast` vs `strong` separately in `result.json`.
"""

from __future__ import annotations

import contextlib
import logging
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any, Literal, TypeVar

from pydantic import BaseModel

from checkout_navigator.config import (
    LLM_TIMEOUT_MS,
    AzureConfig,
    GovAIConfig,
    HybridConfig,
    LocalConfig,
    ProviderConfig,
    TogetherConfig,
    describe_provider,
)

ModelT = TypeVar("ModelT", bound=BaseModel)
Tier = Literal["fast", "strong"]

log = logging.getLogger(__name__)


def _has_image(user: str | list[dict[str, Any]]) -> bool:
    return isinstance(user, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in user)


class HybridLLM:
    """Two-tier adapter implementing the same `__call__` / `structured()` interface as `AzureLLM`."""

    def __init__(
        self,
        fast: Any,
        strong: Any,
        config: HybridConfig,
        *,
        fast_name: str = "fast",
        strong_name: str = "strong",
    ) -> None:
        self.fast = fast
        self.strong = strong
        self.config = config
        self.fast_name = fast_name
        self.strong_name = strong_name
        self.escalations: Counter[str] = Counter()

    @property
    def calls(self) -> int:
        return int(getattr(self.fast, "calls", 0) or 0) + int(getattr(self.strong, "calls", 0) or 0)

    @property
    def input_tokens(self) -> int:
        return int(getattr(self.fast, "input_tokens", 0) or 0) + int(getattr(self.strong, "input_tokens", 0) or 0)

    @property
    def output_tokens(self) -> int:
        return int(getattr(self.fast, "output_tokens", 0) or 0) + int(getattr(self.strong, "output_tokens", 0) or 0)

    @property
    def total_tokens(self) -> int:
        return int(getattr(self.fast, "total_tokens", 0) or 0) + int(getattr(self.strong, "total_tokens", 0) or 0)

    @property
    def schema_reasks(self) -> int:
        return int(getattr(self.fast, "schema_reasks", 0) or 0) + int(getattr(self.strong, "schema_reasks", 0) or 0)

    def note_escalation(self, reason: str) -> None:
        self.escalations[reason] += 1

    def for_tier(self, tier: Tier) -> Any:
        return self.strong if tier == "strong" else self.fast

    def tier_sees_images(self, tier: Tier) -> bool:
        return self.config.strong_vision if tier == "strong" else self.config.fast_vision

    async def __call__(self, params: Any) -> dict[str, Any]:
        """Stagehand's LLM callback (observe / act / extract): routed by `config.stagehand_tier`."""
        target = self.strong if self.config.stagehand_tier == "strong" else self.fast
        result: dict[str, Any] = await target(params)
        return result

    async def structured(
        self,
        system: str,
        user: str | list[dict[str, Any]],
        model: type[ModelT],
        name: str,
        *,
        tier: Tier | None = None,
    ) -> ModelT:
        """One direct structured call routed to `tier` ('fast' or 'strong').

        When `tier` is omitted, defaults to 'fast' unless `user` carries an image that `fast` cannot see and `strong`
        can.
        """
        chosen: Tier = tier or ("strong" if _has_image(user) and not self.config.fast_vision and self.config.strong_vision else "fast")
        if chosen == "fast" and _has_image(user) and not self.config.fast_vision and self.config.strong_vision:
            chosen = "strong"
        target = self.for_tier(chosen)
        answer: ModelT = await target.structured(system, user, model, name)
        return answer

    def token_breakdown(self) -> dict[str, dict[str, Any]]:
        """Per-tier call and token counts, for result.json and run summaries."""
        return {
            "fast": {
                "model": self.fast_name,
                "calls": int(getattr(self.fast, "calls", 0) or 0),
                "input": int(getattr(self.fast, "input_tokens", 0) or 0),
                "output": int(getattr(self.fast, "output_tokens", 0) or 0),
                "total": int(getattr(self.fast, "total_tokens", 0) or 0),
            },
            "strong": {
                "model": self.strong_name,
                "calls": int(getattr(self.strong, "calls", 0) or 0),
                "input": int(getattr(self.strong, "input_tokens", 0) or 0),
                "output": int(getattr(self.strong, "output_tokens", 0) or 0),
                "total": int(getattr(self.strong, "total_tokens", 0) or 0),
            },
        }

    def report(self) -> dict[str, Any]:
        """Summary dict for `result["hybrid"]`."""
        out: dict[str, Any] = {"tiers": self.token_breakdown()}
        if self.escalations:
            out["escalations"] = dict(self.escalations)
        return out


@contextlib.asynccontextmanager
async def open_provider_llm(provider: ProviderConfig, timeout_ms: int = LLM_TIMEOUT_MS) -> AsyncIterator[Any]:
    """Open one callback provider (`LocalConfig`, `AzureConfig`, `GovAIConfig`, or `TogetherConfig`)."""
    if isinstance(provider, LocalConfig):
        from checkout_navigator.engine.local_llm import open_local_llm  # noqa: PLC0415 - optional extras

        async with open_local_llm(provider, timeout_ms) as llm:
            yield llm
    elif isinstance(provider, AzureConfig):
        from checkout_navigator.engine.azure_llm import open_azure_llm  # noqa: PLC0415 - optional extras

        async with open_azure_llm(provider) as llm:
            yield llm
    elif isinstance(provider, GovAIConfig):
        from checkout_navigator.engine.govai_llm import open_govai_llm  # noqa: PLC0415 - keeps start-up light

        async with open_govai_llm(provider) as llm:
            yield llm
    elif isinstance(provider, TogetherConfig):
        from checkout_navigator.engine.together_llm import open_together_llm  # noqa: PLC0415 - optional extras

        async with open_together_llm(provider) as llm:
            yield llm
    else:  # pragma: no cover - exhaustive over ProviderConfig
        raise TypeError(f"Unknown provider config: {type(provider).__name__}")


@contextlib.asynccontextmanager
async def open_hybrid_llm(
    fast_provider: ProviderConfig, hybrid: HybridConfig, timeout_ms: int = LLM_TIMEOUT_MS
) -> AsyncIterator[HybridLLM]:
    """Open both tiers and wrap them in a `HybridLLM`."""
    async with (
        open_provider_llm(fast_provider, timeout_ms) as fast,
        open_provider_llm(hybrid.strong, timeout_ms) as strong,
    ):
        llm = HybridLLM(
            fast,
            strong,
            hybrid,
            fast_name=describe_provider(fast_provider),
            strong_name=describe_provider(hybrid.strong),
        )
        try:
            yield llm
        finally:
            total = llm.total_tokens
            fast_pct = (100.0 * llm.fast.total_tokens / total) if total else 0.0
            log.info(
                "  Hybrid LLM: %s tokens (%s fast [%.0f%%] over %d calls, %s strong over %d calls)",
                f"{total:,}",
                f"{llm.fast.total_tokens:,}",
                fast_pct,
                llm.fast.calls,
                f"{llm.strong.total_tokens:,}",
                llm.strong.calls,
            )
