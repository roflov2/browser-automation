"""Replay the screenshot payment check on saved runs, before it decides any live run (docs/vision-plan.md, A6).

Each ledger run with a known answer is checked on the screenshot it ended on, and the verdict is compared with the
answer: a DONE noted `ok` should read as the payment step; a DONE noted `contract` (a false DONE) should not; a run
whose diagnosis says 'Missed DONE' should. No browser is opened; one model call per screenshot (~1.1k tokens).

    python -m checkout_navigator.vision_replay                       # every labelled run in logs/ledger.jsonl
    python -m checkout_navigator.vision_replay --since 2026-12-07    # only runs started on or after that day
    python -m checkout_navigator.vision_replay logs/<site>/<run> ...  # these runs only

Pass bar before going live: no false DONE read as the payment step, and at least 95% of real DONEs read as it.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import re
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from checkout_navigator.engine.vision import check_payment_page, confirms
from checkout_navigator.ledger import _posix, read
from checkout_navigator.run_log import DEFAULT_LOG_DIR

log = logging.getLogger(__name__)

MISSED_DONE = re.compile(r"\bmissed\s+done\b", re.IGNORECASE)
MIN_REAL_DONE_SHARE = 0.95
TIMEOUT_MS = 90_000


def expected(entry: dict[str, Any]) -> bool | None:
    """True: the run's last screen is the payment step; False: it is not; None: the ledger does not say."""
    if entry.get("status") == "DONE":
        return {"ok": True, "contract": False}.get(str(entry.get("category") or ""))
    if MISSED_DONE.search(str(entry.get("diagnosis") or "")):
        return True
    return None


def screenshot_of(run_dir: Path, done: bool) -> Path | None:
    """The screenshot the run ended on: for a DONE its checkout-reached or safety-brake shot, else final.jpg, else
    the last step's."""
    shots = run_dir / "screenshots"
    if not shots.is_dir():
        return None
    if done:
        for pattern in ("step-*_checkout-reached.jpg", "step-*_safety-brake.jpg"):
            if found := sorted(shots.glob(pattern)):
                return found[-1]
    if (final := shots / "final.jpg").exists():
        return final
    steps = sorted(shots.glob("step-*.jpg"))
    return steps[-1] if steps else None


def cases(entries: list[dict[str, Any]], runs: list[str], since: str) -> list[tuple[dict[str, Any], bool]]:
    wanted = {_posix(r).rstrip("/") for r in runs}
    out = []
    for entry in entries:
        answer = expected(entry)
        if answer is None or str(entry.get("started") or "") < since:
            continue
        if wanted and not any(_posix(entry["run"]).rstrip("/").endswith(w) for w in wanted):
            continue
        out.append((entry, answer))
    return out


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    checked = [r for r in rows if r.get("read_as") is not None]
    real = [r for r in checked if r["expected"]]
    false_done = [r for r in checked if not r["expected"]]
    real_ok = sum(1 for r in real if r["read_as"])
    false_passed = sum(1 for r in false_done if r["read_as"])
    share = real_ok / len(real) if real else 1.0
    return {
        "checked": len(checked),
        "skipped": len(rows) - len(checked),
        "real_done_confirmed": f"{real_ok}/{len(real)}",
        "false_done_passed": f"{false_passed}/{len(false_done)}",
        "passes_bar": false_passed == 0 and share >= MIN_REAL_DONE_SHARE,
    }


@contextlib.asynccontextmanager
async def _open_llm() -> AsyncIterator[Any]:
    from checkout_navigator.config import ConfigError, load_config  # noqa: PLC0415 - reads .env

    config = load_config()
    if config.llm.local is not None:
        from checkout_navigator.engine.local_llm import open_local_llm  # noqa: PLC0415 - optional extras

        async with open_local_llm(config.llm.local, config.llm.timeout_ms) as llm:
            yield llm
    elif config.llm.azure is not None:
        from checkout_navigator.engine.azure_llm import open_azure_llm  # noqa: PLC0415 - optional extras

        async with open_azure_llm(config.llm.azure) as llm:
            yield llm
    elif config.llm.govai is not None:
        from checkout_navigator.engine.govai_llm import open_govai_llm  # noqa: PLC0415

        async with open_govai_llm(config.llm.govai) as llm:
            yield llm
    elif config.llm.together is not None:
        from checkout_navigator.engine.together_llm import open_together_llm  # noqa: PLC0415 - optional extras

        async with open_together_llm(config.llm.together) as llm:
            yield llm
    else:
        raise ConfigError(
            "The replay needs a vision model: LOCAL=true, Azure OpenAI (AZURE_OPENAI_ENDPOINT), GovAI (GOVAI_API_KEY) "
            "or Together AI"
        )


async def replay(selected: list[tuple[dict[str, Any], bool]], llm: Any) -> list[dict[str, Any]]:
    rows = []
    for entry, answer in selected:
        shot = screenshot_of(Path(entry["run"]), entry.get("status") == "DONE")
        row: dict[str, Any] = {"run": entry["run"], "site": entry.get("site"), "expected": answer,
                               "screenshot": shot.as_posix() if shot else None, "read_as": None}  # fmt: skip
        if shot is not None:
            verdict = await check_payment_page(llm, shot.read_bytes(), str(entry.get("url") or ""),
                                               "replay of a saved run", TIMEOUT_MS)  # fmt: skip
            if verdict is not None:
                row |= {"read_as": confirms(verdict), "page_is": verdict.page_is, "evidence": verdict.evidence,
                        "reason": verdict.reason}  # fmt: skip
        mark = "-" if row["read_as"] is None else ("ok" if row["read_as"] == answer else "WRONG")
        print(f"{mark:5} {'payment' if answer else 'not payment':11} {row['site']}  {row.get('reason') or ''}")  # noqa: T201
        rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Replay the screenshot payment check on saved runs.")
    parser.add_argument("runs", nargs="*", help="Run folders (or unique suffixes); default: every labelled run")
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR)
    parser.add_argument("--since", default="", help="Only runs started on or after this date (YYYY-MM-DD)")
    parser.add_argument("--out", type=Path, default=None, help="Write the rows and summary as JSON here")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)

    selected = cases(read(args.log_dir), args.runs, args.since)
    if not selected:
        sys.exit("No labelled runs to replay")

    async def run() -> list[dict[str, Any]]:
        async with _open_llm() as llm:
            return await replay(selected, llm)

    rows = asyncio.run(run())
    result = summary(rows)
    print(json.dumps(result, indent=2))  # noqa: T201 - CLI output
    if args.out:
        args.out.write_text(json.dumps({"summary": result, "rows": rows}, indent=2), encoding="utf-8")
    sys.exit(0 if result["passes_bar"] else 1)


if __name__ == "__main__":
    main()
