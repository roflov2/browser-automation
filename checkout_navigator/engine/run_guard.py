"""Guard rails that end a run early when it can no longer tell us anything about the site.

- Token cap (`MAX_RUN_TOKENS`): a run that has spent its budget ends as TOKEN_BUDGET, keeping its failure stage. A
  looping run is cut off long before it costs half a million tokens; an honest one never gets near the cap.
- Plumbing tripwire: the same decision error three steps in a row, or several model calls that report no token usage,
  means the model plumbing is broken (an SDK change, an un-awaited response), not that the page is hard. The run ends
  as ERROR (failure stage `infra`) instead of letting the fallback click its way through 30 blind steps.
- Contract counters: model answers that break the decision contract (a missing `instruction`, a `reason` that types
  while the `instruction` clicks) are counted, and the counts go into result.json, so runs show which model or provider
  keeps breaking it.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

SAME_ERROR_LIMIT = 3  # decisions failing with one error in a row
NO_USAGE_LIMIT = 5  # model calls with no token usage, when no call has reported any

DECISION_FAILED = "decision failed: "  # classifier._fallback's reason prefix
# A reason that says it will type or pick: the instruction should then not be a plain click.
TYPING_INTENT = re.compile(r"\b(?:type|enter|fill(?:\s+in)?|input|select|choose)\b\s+(?:a|an|the|'|\"|%|in|it)",
                           re.IGNORECASE)  # fmt: skip
CLICK_INSTRUCTION = re.compile(r"^\s*(?:click|tap|press)\b", re.IGNORECASE)


async def token_usage(stagehand: Any, llm: Any = None) -> dict[str, int] | None:
    """The model tokens the session spent. With Azure or Together, `AzureLLM`'s own count, which also covers the calls
    made outside Stagehand (decisions, Step 0); otherwise what Stagehand counted across its act, extract and observe."""
    if llm is not None:
        return {
            "input": llm.input_tokens,
            "cached_input": 0,
            "output": llm.output_tokens,
            "reasoning": 0,
            "total": llm.input_tokens + llm.output_tokens,
        }
    try:
        metrics = await stagehand.metrics()
        # Stagehand 4.4 returns a pydantic StagehandMetrics model; accept a plain dict too.
        fields = metrics if isinstance(metrics, dict) else metrics.model_dump()
        prompt = int(fields.get("total_prompt_tokens") or 0)
        completion = int(fields.get("total_completion_tokens") or 0)
        return {
            "input": prompt,
            "cached_input": int(fields.get("total_cached_input_tokens") or 0),
            "output": completion,
            "reasoning": int(fields.get("total_reasoning_tokens") or 0),
            "total": prompt + completion,
        }
    except Exception as error:  # noqa: BLE001 - the count is a nice-to-have; never let it replace the run's result
        log.debug("Could not read Stagehand metrics: %s", error)
        return None


def reason_contradicts(instruction: str | None, reason: str) -> bool:
    """True when the reason says it will type or pick something but the instruction is a plain click."""
    return bool(instruction and CLICK_INSTRUCTION.search(instruction) and TYPING_INTENT.search(reason or ""))


@dataclass
class RunGuard:
    """Per-run state behind the guard rails; lives in `context["guard"]`."""

    max_tokens: int = 0
    violations: Counter[str] = field(default_factory=Counter)
    _last_error: str = ""
    _error_streak: int = 0

    def note_violation(self, kind: str) -> None:
        self.violations[kind] += 1
        log.info("  Contract violation: %s (%d this run)", kind, self.violations[kind])

    def note_decision(self, instruction: str | None, reason: str) -> None:
        """Track decision failures (for the plumbing tripwire) and reason/instruction contradictions."""
        if reason.startswith(DECISION_FAILED):
            error = reason[len(DECISION_FAILED) :]
            self._error_streak = self._error_streak + 1 if error == self._last_error else 1
            self._last_error = error
            return
        self._last_error, self._error_streak = "", 0
        if reason_contradicts(instruction, reason):
            self.note_violation("reason_contradicts_instruction")

    def plumbing_failure(self, llm: Any = None) -> str | None:
        """Why the model plumbing looks broken, or None."""
        if self._error_streak >= SAME_ERROR_LIMIT:
            return f"the same decision error {self._error_streak} steps in a row: {self._last_error[:200]}"
        calls = int(getattr(llm, "calls", 0) or 0)
        if llm is not None and calls >= NO_USAGE_LIMIT and not getattr(llm, "total_tokens", 0):
            return f"{calls} model calls and none reported token usage"
        return None

    async def over_budget(self, stagehand: Any, llm: Any = None) -> int | None:
        """The tokens spent, when they have reached the cap; else None."""
        if self.max_tokens <= 0:
            return None
        usage = await token_usage(stagehand, llm)
        spent = int((usage or {}).get("total") or 0)
        return spent if spent >= self.max_tokens else None

    def report(self, llm: Any = None) -> dict[str, int]:
        """The contract counts for result.json, including the adapter's own schema re-asks."""
        counts = dict(self.violations)
        if reasks := int(getattr(llm, "schema_reasks", 0) or 0):
            counts["schema_reask"] = reasks
        return counts
