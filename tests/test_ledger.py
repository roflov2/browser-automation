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


def test_run_folders_match_across_operating_systems(tmp_path: Path) -> None:
    folder = tmp_path / "shop.example" / "2026-12-02_09-00-00"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(_result("DONE")), encoding="utf-8")
    (folder / "run.log").write_text("", encoding="utf-8")
    other_os = folder.as_posix().replace("/", "\\")  # the same run, recorded on Windows
    ledger.write([{**ledger.entry_for(_result("DONE"), folder), "run": other_os}], tmp_path)
    assert ledger.backfill(tmp_path) == 0
    ledger.note("shop.example/2026-12-02_09-00-00", "ok", "reached payment", log_dir=tmp_path)
    ledger.note("shop.example\\2026-12-02_09-00-00", "ok", "reached payment again", log_dir=tmp_path)
    assert "/" in ledger.entry_for(_result("DONE"), folder)["run"]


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


LOGIN_PAGE = """<html><head><script>var guest = "Checkout as guest";</script></head><body><h1>Login to Club</h1>
<input type="password"><p>Already have an account? Sign in</p><a href="/guest">Checkout as
  guest</a></body></html>"""


def _blocked_run(tmp_path: Path, page: str | None, reason: str) -> Path:
    run_dir = tmp_path / "logs" / "www.shop.example" / "2026-12-03_09-47-33"
    (run_dir / "screenshots").mkdir(parents=True)
    if page is not None:
        (run_dir / "screenshots" / "final.html").write_text(page, encoding="utf-8")
    ledger.record_run({"status": "BLOCKED", "reason": reason, "url": "https://www.shop.example/login"}, run_dir,
                      tmp_path / "logs")  # fmt: skip
    return run_dir


def test_a_sign_in_block_records_the_guest_path_it_left_untaken(tmp_path: Path) -> None:
    """BCF: the login page also said 'Checkout as guest' (script text does not count)."""
    _blocked_run(tmp_path, LOGIN_PAGE, "Sign-in is required: the page asks for a password")
    [entry] = ledger.read(tmp_path / "logs")
    assert entry["guest_offered"] == ["Checkout as guest"]
    assert "MISSED: Checkout as guest" in ledger.render([entry])


def test_a_sign_in_block_without_a_guest_path_says_none(tmp_path: Path) -> None:
    _blocked_run(tmp_path, "<html><body><input type='password'></body></html>", "account required, no guest path")
    [entry] = ledger.read(tmp_path / "logs")
    assert entry["guest_offered"] == [] and "| none |" in ledger.render([entry])


def test_other_blocks_are_not_checked(tmp_path: Path) -> None:
    _blocked_run(tmp_path, LOGIN_PAGE, "bot check not solved in time: Just a moment")
    [entry] = ledger.read(tmp_path / "logs")
    assert "guest_offered" not in entry and "## Sign-in blocks" not in ledger.render([entry])


def test_recorded_sign_in_blocks_are_checked_afterwards(tmp_path: Path) -> None:
    run_dir = _blocked_run(tmp_path, LOGIN_PAGE, "Sign-in required")
    entries = ledger.read(tmp_path / "logs")
    for e in entries:
        e.pop("guest_offered")
    ledger.write(entries, tmp_path / "logs")
    assert ledger.check_guest(tmp_path / "logs") == 1
    assert ledger.read(tmp_path / "logs")[0]["guest_offered"] == ["Checkout as guest"]
    assert ledger.check_guest(tmp_path / "logs") == 0 and run_dir.exists()
