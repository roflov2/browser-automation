"""The run ledger: every run recorded, annotated and rendered (ledger.py)."""

from __future__ import annotations

import json
from pathlib import Path

from checkout_navigator import ledger


def _result(status: str, **extra: object) -> dict[str, object]:
    return {"status": status, "url": "https://shop.example/", "code_version": "abc1234", **extra}


def test_a_run_is_appended_and_rendered(tmp_path: Path) -> None:
    run = tmp_path / "shop.example" / "2026-12-02_10-00-00"
    ledger.record_run(_result("MAX_STEPS_EXCEEDED", steps=30, failure_stage="browse", tokens={"total": 590_000},
                              contract_violations={"missing_instruction": 4}), run, tmp_path)  # fmt: skip
    ledger.record_run(_result("ERROR", error="RuntimeError: Chrome installation not found"), run.with_name("x"),
                      tmp_path)  # fmt: skip
    entries = ledger.read(tmp_path)
    assert [e["status"] for e in entries] == ["MAX_STEPS_EXCEEDED", "ERROR"]
    assert entries[0]["started"] == "2026-12-02 10:00:00" and entries[0]["site"] == "shop.example"
    text = ledger.render(entries)
    assert "590,000" in text and "missing_instruction 4" in text and "Chrome installation not found" in text


def test_a_run_is_noted_by_its_timestamp(tmp_path: Path) -> None:
    run = tmp_path / "shop.example" / "2026-12-02_10-00-00"
    ledger.record_run(_result("BLOCKED", failure_stage="cart"), run, tmp_path)
    ledger.note("2026-12-02_10-00-00", "page_state", "cart item not deliverable", "a62b262", tmp_path)
    entry = ledger.read(tmp_path)[0]
    assert (entry["category"], entry["diagnosis"], entry["fix"]) == (
        "page_state",
        "cart item not deliverable",
        "a62b262",
    )
    assert "| cart | page_state | 1 |" in ledger.render([entry])


def test_backfill_adds_only_unrecorded_runs(tmp_path: Path) -> None:
    for name, status in (("2026-12-02_09-00-00", "DONE"), ("2026-12-02_09-30-00", "ERROR")):
        folder = tmp_path / "shop.example" / name
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps(_result(status)), encoding="utf-8")
        (folder / "run.log").write_text("", encoding="utf-8")
    assert ledger.backfill(tmp_path) == 2
    assert ledger.backfill(tmp_path) == 0
    entries = ledger.read(tmp_path)
    assert [e["status"] for e in entries] == ["DONE", "ERROR"] and entries[0]["category"] == "ok"


def test_recording_never_raises(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")
    ledger.record_run(_result("DONE"), tmp_path / "run", blocker)  # the log dir is a file: logged, not raised


def test_backfill_records_a_killed_run(tmp_path: Path) -> None:
    folder = tmp_path / "shop.example" / "2026-12-02_11-16-22"
    folder.mkdir(parents=True)
    (folder / "run.log").write_text("2026-12-02 11:16:22.1 INFO    checkout_navigator.run: Run: https://shop.example/\n")
    assert ledger.backfill(tmp_path) == 1
    entry = ledger.read(tmp_path)[0]
    assert (entry["status"], entry["failure_stage"], entry["url"]) == ("KILLED", "infra", "https://shop.example/")
