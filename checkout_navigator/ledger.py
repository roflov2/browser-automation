"""The run ledger: one line per live run, so no run goes unrecorded.

`run.py` appends each run's summary to `<log dir>/ledger.jsonl` when it finishes, whatever its status (an ERROR at
start included). The run folders under `logs/` are not committed, but `logs/ledger.jsonl` is (the rest of `logs/` is
git-ignored), so the ledger moves between machines; it is rendered into a committed Markdown file with each run's
diagnosis. Run folders are stored with forward slashes on every OS, so a ledger written on Linux matches on Windows.

    python -m checkout_navigator.ledger backfill                 # add unrecorded runs from logs/ (killed ones too)
    python -m checkout_navigator.ledger note <run folder> --category page_state --diagnosis "..." [--fix <sha>]
    python -m checkout_navigator.ledger render                   # -> docs/retail-ledger.md
    python -m checkout_navigator.ledger guest                    # check recorded sign-in blocks for a guest path

A run that ended BLOCKED at a sign-in also records `guest_offered`: the guest-checkout wording its last page showed
('Checkout as guest', 'Continue as guest'...), [] when there was none. A non-empty list on a sign-in block means the
guest path was there and the run did not take it (BCF: a false one-time-code wait stopped it first).

Diagnosis categories, in the order a failed run is checked (docs/retail-hardening-plan.md): environment, contract,
loop, page_state, step0, cost (the token cap ran out while the run was still progressing), genuine_block, expected;
`ok` for a DONE run.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from checkout_navigator.run_log import DEFAULT_LOG_DIR

log = logging.getLogger(__name__)

LEDGER_NAME = "ledger.jsonl"
DEFAULT_MARKDOWN = Path("docs/retail-ledger.md")
CATEGORIES = ("ok", "environment", "contract", "loop", "page_state", "step0", "cost", "genuine_block", "expected")
MAX_REASON = 160
# A block at a sign-in, account or code wall (its reason), and the guest-checkout wording a page can offer instead.
SIGN_IN_BLOCK = re.compile(
    r"sign[\s-]?in|log[\s-]?in|account|password|member|one-time|passcode|\bcode\b", re.IGNORECASE
)
GUEST_PATH = re.compile(
    r"(?:continue|checkout|check\s+out|proceed|shop|buy)\s+as\s+(?:a\s+)?guest|guest\s+check\s*out", re.IGNORECASE
)
PAGE_NOISE = re.compile(r"<(script|style)\b.*?</\1>", re.IGNORECASE | re.DOTALL)


def guest_offered(run_dir: Path) -> list[str]:
    """The guest-checkout wording on the run's last page (`screenshots/final.html`), each once; [] if none."""
    try:
        page = (run_dir / "screenshots" / "final.html").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", PAGE_NOISE.sub(" ", page))).split())
    return sorted({" ".join(m.group(0).split()) for m in GUEST_PATH.finditer(text)}, key=str.lower)


def sign_in_block(entry: dict[str, Any]) -> bool:
    return entry.get("status") == "BLOCKED" and bool(SIGN_IN_BLOCK.search(str(entry.get("reason") or "")))


def entry_for(result: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    """The ledger line for one run's result.json."""
    url = str(result.get("url") or "")
    reason = str(result.get("reason") or result.get("error") or "")
    try:
        started = datetime.strptime(run_dir.name, "%Y-%m-%d_%H-%M-%S").isoformat(sep=" ")  # noqa: DTZ007 - local
    except ValueError:
        started = ""
    tokens = result.get("tokens") or {}
    entry: dict[str, Any] = {
        "run": run_dir.as_posix(),
        "started": started,
        "site": run_dir.parent.name or urlparse(url).hostname,  # the start site; `url` is where the run ended
        "url": url,
        "archetype": result.get("archetype") or "",
        "status": result.get("status") or "",
        "failure_stage": result.get("failure_stage") or "",
        "steps": result.get("steps"),
        "tokens": tokens.get("total") if isinstance(tokens, dict) else None,
        "contract_violations": result.get("contract_violations") or {},
        "code_version": result.get("code_version") or "",
        "reason": " ".join(reason.split())[:MAX_REASON],
        "category": "ok" if result.get("status") == "DONE" else "",
        "diagnosis": "",
        "fix": "",
    }
    if sign_in_block(entry):
        entry["guest_offered"] = guest_offered(run_dir)
    for key in ("confirmed_by", "vision_vetoes", "vision_overruled", "step_images"):  # docs/vision-plan.md
        if result.get(key):
            entry[key] = result[key]
    return entry


def read(log_dir: Path = DEFAULT_LOG_DIR) -> list[dict[str, Any]]:
    path = log_dir / LEDGER_NAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write(entries: list[dict[str, Any]], log_dir: Path = DEFAULT_LOG_DIR) -> None:
    path = log_dir / LEDGER_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e, default=str) + "\n" for e in entries), encoding="utf-8")


def record_run(result: dict[str, Any], run_dir: Path, log_dir: Path = DEFAULT_LOG_DIR) -> None:
    """Append this run to the ledger. Never raises: a ledger problem must not replace the run's own result."""
    try:
        path = log_dir / LEDGER_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry_for(result, run_dir), default=str) + "\n")
    except Exception as error:  # noqa: BLE001
        log.warning("Could not record the run in the ledger: %s", error)


def _posix(run: str) -> str:
    """A run folder with forward slashes, whichever OS wrote it."""
    return run.replace("\\", "/")


def backfill(log_dir: Path = DEFAULT_LOG_DIR) -> int:
    """Add every run folder with a result.json that the ledger does not list yet. Returns how many were added."""
    entries = read(log_dir)
    known = {_posix(e["run"]) for e in entries}
    added = []
    for run_log in sorted(log_dir.glob("*/*/run.log")):
        run_dir = run_log.parent
        if run_dir.as_posix() in known:
            continue
        added.append(entry_for(_result_of(run_dir), run_dir))
    write(sorted([*entries, *added], key=lambda e: (e.get("started") or "", e["run"])), log_dir)
    return len(added)


def _result_of(run_dir: Path) -> dict[str, Any]:
    """The run's result.json; a run killed before it could write one (a hang past the runner's time limit) is KILLED,
    with the URL its log names."""
    try:
        return dict(json.loads((run_dir / "result.json").read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        pass
    url = ""
    try:
        with (run_dir / "run.log").open(encoding="utf-8") as file:
            for line in file:
                if " Run: " in line:
                    url = line.split(" Run: ", 1)[1].strip()
                    break
    except OSError:
        pass
    return {"status": "KILLED", "url": url, "failure_stage": "infra",
            "reason": "the process was killed before it wrote result.json (a hang past the runner's time limit)"}  # fmt: skip


def note(run: str, category: str, diagnosis: str, fix: str = "", log_dir: Path = DEFAULT_LOG_DIR) -> dict[str, Any]:
    """Set a run's diagnosis. `run` is its folder, or any unique suffix of it (e.g. its timestamp)."""
    if category not in CATEGORIES:
        raise SystemExit(f"category must be one of {', '.join(CATEGORIES)}")
    entries = read(log_dir)
    wanted = _posix(run).rstrip("/")
    matches = [e for e in entries if _posix(e["run"]).rstrip("/").endswith(wanted)]
    if len(matches) != 1:
        raise SystemExit(f"{len(matches)} ledger runs match {run!r}; give more of the folder")
    matches[0].update(category=category, diagnosis=" ".join(diagnosis.split()), **({"fix": fix} if fix else {}))
    write(entries, log_dir)
    return matches[0]


def check_guest(log_dir: Path = DEFAULT_LOG_DIR) -> int:
    """Fill `guest_offered` on the recorded sign-in blocks that lack it. Returns how many were checked."""
    entries = read(log_dir)
    todo = [e for e in entries if sign_in_block(e) and "guest_offered" not in e]
    for e in todo:
        e["guest_offered"] = guest_offered(Path(e["run"]))
    if todo:
        write(entries, log_dir)
    return len(todo)


def _cell(value: Any) -> str:
    return str(value if value not in (None, "") else "-").replace("|", "\\|")


def render(entries: list[dict[str, Any]]) -> str:
    """The ledger as Markdown: a census by failure stage and category, then every run, newest first."""
    total_tokens = sum(int(e.get("tokens") or 0) for e in entries)
    done = sum(1 for e in entries if e.get("status") == "DONE")
    lines = [
        "# Retail run ledger",
        "",
        "Generated by `python -m checkout_navigator.ledger render` from `logs/ledger.jsonl`; do not edit by hand.",
        "Plan and diagnosis order: [retail-hardening-plan.md](retail-hardening-plan.md).",
        "",
        f"{len(entries)} runs, {done} DONE, {total_tokens:,} tokens in all.",
        "",
        "## Census",
        "",
    ]
    census = Counter((e.get("failure_stage") or ("-" if e.get("status") == "DONE" else "?"),
                      e.get("category") or "undiagnosed") for e in entries)  # fmt: skip
    lines += ["| Failure stage | Category | Runs |", "| --- | --- | --- |"]
    lines += [f"| {_cell(stage)} | {_cell(category)} | {n} |" for (stage, category), n in sorted(census.items())]
    blocks = [e for e in entries if sign_in_block(e)]
    if blocks:
        lines += ["", "## Sign-in blocks", "",
                  "Whether the last page offered a guest path the run did not take (`guest_offered`).", "",
                  "| Started | Site | Guest path on the page | Reason |", "| --- | --- | --- | --- |"]  # fmt: skip
        for e in sorted(blocks, key=lambda e: e.get("started") or "", reverse=True):
            offered = e.get("guest_offered")
            shown = "not checked" if offered is None else ("MISSED: " + "; ".join(offered) if offered else "none")
            lines.append("| " + " | ".join(_cell(c) for c in (e.get("started"), e.get("site"), shown,
                                                                  e.get("reason"))) + " |")  # fmt: skip
    by_vision = [e for e in entries if e.get("confirmed_by") == "vision" or e.get("vision_vetoes")]
    if by_vision:
        lines += ["", "## Screenshot checks", "",
                  "DONE on the screenshot alone (`confirmed_by: vision`, no page signal fired), and runs where the "
                  "screenshot vetoed a DONE the page signals gave (docs/vision-plan.md).", "",
                  "| Started | Site | Status | Confirmed by | Vetoes | Category | Diagnosis |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]  # fmt: skip
        for e in sorted(by_vision, key=lambda e: e.get("started") or "", reverse=True):
            cells = (e.get("started"), e.get("site"), e.get("status"), e.get("confirmed_by"), e.get("vision_vetoes"),
                     e.get("category"), e.get("diagnosis"))  # fmt: skip
            lines.append("| " + " | ".join(_cell(c) for c in cells) + " |")
    lines += [
        "",
        "## Runs",
        "",
        "| Started | Site | Archetype | Status | Stage | Steps | Tokens | Contract | Version | Category | Diagnosis | "
        "Fix | Reason |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for e in sorted(entries, key=lambda e: e.get("started") or "", reverse=True):
        contract = ", ".join(f"{k} {v}" for k, v in (e.get("contract_violations") or {}).items())
        tokens = f"{int(e['tokens']):,}" if e.get("tokens") is not None else ""
        cells = (e.get("started"), e.get("site"), e.get("archetype"), e.get("status"), e.get("failure_stage"),
                 e.get("steps"), tokens, contract, e.get("code_version"), e.get("category"), e.get("diagnosis"),
                 e.get("fix"), e.get("reason"))  # fmt: skip
        lines.append("| " + " | ".join(_cell(c) for c in cells) + " |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="The run ledger: backfill, annotate and render it.")
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("backfill", help="Add runs from the log dir that the ledger does not list yet")
    noting = commands.add_parser("note", help="Record a run's diagnosis")
    noting.add_argument("run", help="The run folder, or a unique suffix of it such as its timestamp")
    noting.add_argument("--category", required=True, choices=CATEGORIES)
    noting.add_argument("--diagnosis", required=True)
    noting.add_argument("--fix", default="", help="The commit that fixed it")
    commands.add_parser("guest", help="Record guest_offered on every sign-in block that lacks it")
    rendering = commands.add_parser("render", help="Write the Markdown ledger")
    rendering.add_argument("--out", type=Path, default=DEFAULT_MARKDOWN)
    args = parser.parse_args(argv)

    if args.command == "backfill":
        print(f"{backfill(args.log_dir)} runs added")  # noqa: T201 - CLI output
    elif args.command == "guest":
        print(f"{check_guest(args.log_dir)} sign-in blocks checked")  # noqa: T201 - CLI output
    elif args.command == "note":
        print(json.dumps(note(args.run, args.category, args.diagnosis, args.fix, args.log_dir), indent=2))  # noqa: T201
    else:
        args.out.write_text(render(read(args.log_dir)), encoding="utf-8")
        print(f"Wrote {args.out}")  # noqa: T201 - CLI output


if __name__ == "__main__":
    main()
