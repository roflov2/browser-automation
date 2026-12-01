"""Per-run logging: everything a run prints, and more, saved under logs/<site>/<timestamp>/.

    logs/www.qantas.com/2026-11-30_14-05-09/
        run.log       every log record at DEBUG, timestamped, plus Stagehand's own lines (it writes to stderr)
        result.json   the final status dictionary, as printed

The console keeps its usual short INFO lines (DEBUG with -v), now with the time; the noisy per-request
"HTTP Request: POST ..." lines go to the file only.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlparse

DEFAULT_LOG_DIR = Path("logs")
FILE_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s %(name)s: %(message)s"
CONSOLE_FORMAT = "%(asctime)s %(message)s"
TIME_FORMAT = "%H:%M:%S"
FILE_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
CONSOLE_ONLY_ABOVE_INFO = ("httpx", "httpcore", "openai", "azure")  # per-request chatter: file only, unless -v


REPO_ROOT = Path(__file__).resolve().parent.parent
GIT_TIMEOUT_S = 5.0


def _git(*args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S, check=True
    )
    return done.stdout.strip()


def code_version() -> str:
    """The commit this run's code came from, for result.json: 'baaf7a8', or 'baaf7a8-dirty' with uncommitted
    changes to tracked files. 'unknown' outside a git checkout."""
    try:
        commit = _git("rev-parse", "--short", "HEAD")
        dirty = bool(_git("status", "--porcelain", "--untracked-files=no"))
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{commit}-dirty" if dirty else commit


class _BelowWarningFromChattyLibraries(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        chatty = record.name.split(".")[0] in CONSOLE_ONLY_ABOVE_INFO
        return not chatty or record.levelno >= logging.WARNING


class _Tee:
    """A stream that also copies each line into the run log, timestamped and labelled (e.g. Stagehand's stderr)."""

    def __init__(self, stream: IO[str], log_file: IO[str], label: str) -> None:
        self._stream = stream
        self._file = log_file
        self._label = label
        self._partial = ""

    def write(self, text: str) -> int:
        written = self._stream.write(text)
        self._partial += text
        *lines, self._partial = self._partial.split("\n")
        stamp = datetime.now(UTC).astimezone().strftime(FILE_TIME_FORMAT + ".%f")[:-3]
        for line in lines:
            if line.strip():
                self._file.write(f"{stamp} {self._label:<7} {line}\n")
        self._file.flush()
        return written

    def flush(self) -> None:
        self._stream.flush()
        self._file.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def site_name(url: str) -> str:
    """The site's host, safe as a folder name: 'https://www.qantas.com/au/en' -> 'www.qantas.com'."""
    host = urlparse(url if "://" in url else f"https://{url}").hostname or "unknown-site"
    return re.sub(r"[^A-Za-z0-9.-]", "_", host)


class RunLog:
    """Sets up console + file logging for one run; `close()` writes result.json and restores the streams."""

    def __init__(self, url: str, verbose: bool = False, log_dir: Path = DEFAULT_LOG_DIR) -> None:
        self.started = time.monotonic()
        self.directory = log_dir / site_name(url) / datetime.now(UTC).astimezone().strftime("%Y-%m-%d_%H-%M-%S")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "run.log"
        self._file = self.path.open("a", encoding="utf-8")
        self._stdout, self._stderr = sys.stdout, sys.stderr

        console = logging.StreamHandler(self._stderr)  # the real stderr: console lines are not copied twice
        console.setLevel(logging.DEBUG if verbose else logging.INFO)
        console.setFormatter(logging.Formatter(CONSOLE_FORMAT, TIME_FORMAT))
        if not verbose:
            console.addFilter(_BelowWarningFromChattyLibraries())
        file = logging.StreamHandler(self._file)
        file.setLevel(logging.DEBUG)
        file.setFormatter(logging.Formatter(FILE_FORMAT, FILE_TIME_FORMAT))

        root = logging.getLogger()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        root.setLevel(logging.DEBUG)
        root.addHandler(console)
        root.addHandler(file)
        self._handlers = (console, file)
        for name in ("asyncio", "websockets", "urllib3", "azure.identity", "azure.core"):
            logging.getLogger(name).setLevel(logging.INFO)  # their DEBUG floods even the file

        # Stagehand writes its own log lines straight to stderr; copy them (and stdout) into run.log too.
        sys.stdout = _Tee(self._stdout, self._file, "STDOUT")
        sys.stderr = _Tee(self._stderr, self._file, "STDERR")

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def close(self, result: dict[str, Any]) -> None:
        (self.directory / "result.json").write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
        sys.stdout, sys.stderr = self._stdout, self._stderr
        root = logging.getLogger()
        for handler in self._handlers:
            root.removeHandler(handler)
            handler.close()
        self._file.close()
