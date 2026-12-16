"""Check the environment before spending a run's tokens: Chrome, the profile, and one tiny model call.

    python -m checkout_navigator.preflight

Exits 0 when every check passes, 1 otherwise. Costs one structured model call (a few hundred tokens) with Azure,
GovAI or Together; with Stagehand's own model (Gemini) the model is not checked here.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from checkout_navigator.config import NavigatorConfig, load_config

CHROME_TIMEOUT_S = 20
MODEL_TIMEOUT_S = 60


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


class Ping(BaseModel):
    """The preflight's structured answer."""

    answer: str


def find_chrome(config: NavigatorConfig) -> str | None:
    """CHROME_PATH, or what Stagehand would find on its own."""
    if config.browser.chrome_path:
        return str(config.browser.chrome_path)
    try:
        from stagehand.browser import _find_chrome_path  # noqa: PLC0415 - private, as Stagehand resolves it

        return str(_find_chrome_path(None))
    except Exception:  # noqa: BLE001
        return None


def check_chrome(config: NavigatorConfig) -> Check:
    chrome = find_chrome(config)
    if chrome is None:
        return Check("chrome", False, "no Chrome found: set CHROME_PATH in .env")
    if not os.access(chrome, os.X_OK):
        return Check("chrome", False, f"{chrome} is not an executable file")
    try:
        done = subprocess.run([chrome, "--version"], capture_output=True, text=True, timeout=CHROME_TIMEOUT_S,
                              check=False)  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as error:
        return Check("chrome", False, f"{chrome} did not run: {error}")
    version = (done.stdout.strip().splitlines() or [""])[-1]
    if done.returncode != 0 or "chrom" not in version.lower():
        return Check("chrome", False, f"{chrome} --version failed: {(done.stderr or done.stdout).strip()[:200]}")
    return Check("chrome", True, f"{version} ({chrome})")


def check_profile(config: NavigatorConfig) -> Check:
    path = config.browser.user_data_dir.expanduser()
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".preflight-"):
            pass
    except OSError as error:
        return Check("profile", False, f"{path} is not writable: {error}")
    locked = (path / "SingletonLock").is_symlink() or (path / "SingletonLock").exists()
    return Check(
        "profile", True, f"{path} writable" + (" (a SingletonLock exists: Chrome may be open)" if locked else "")
    )


async def _ping_one(llm: Any, label: str) -> tuple[bool, str]:
    try:
        ping = await asyncio.wait_for(
            llm.structured("Answer in JSON.", 'Reply with {"answer": "ok"}.', Ping, "ping"), MODEL_TIMEOUT_S
        )
    except Exception as error:  # noqa: BLE001
        return False, f"{label}: call failed: {type(error).__name__}: {error}"
    if not llm.total_tokens:
        return False, f"{label}: answered {ping.answer!r} but reported no token usage (the response is not being read properly)"
    return True, f"{label}: answered {ping.answer!r}, {llm.total_tokens} tokens"


async def check_model(config: NavigatorConfig) -> Check:
    from checkout_navigator.engine.cdp_guard import _model_options  # noqa: PLC0415 - heavy import, only here
    from checkout_navigator.engine.hybrid_llm import HybridLLM  # noqa: PLC0415 - heavy import, only here

    async with contextlib.AsyncExitStack() as stack:
        try:
            _, llm = await _model_options(config, stack)
        except Exception as error:  # noqa: BLE001
            return Check("model", False, f"{config.llm.description}: could not open: {type(error).__name__}: {error}")
        if llm is None:
            return Check("model", True, f"{config.llm.description}: Stagehand's own model, not checked here")
        if isinstance(llm, HybridLLM):
            fast_ok, fast_msg = await _ping_one(llm.fast, f"fast ({llm.fast_name})")
            strong_ok, strong_msg = await _ping_one(llm.strong, f"strong ({llm.strong_name})")
            return Check("model", fast_ok and strong_ok, f"{fast_msg}; {strong_msg}")
        ok, msg = await _ping_one(llm, config.llm.description)
        return Check("model", ok, msg)


async def run_checks(config: NavigatorConfig) -> list[Check]:
    return [check_chrome(config), check_profile(config), await check_model(config)]


def main() -> None:
    checks = asyncio.run(run_checks(load_config()))
    for check in checks:
        print(f"{'ok  ' if check.ok else 'FAIL'}  {check.name:8} {check.detail}")  # noqa: T201 - CLI output
    sys.exit(0 if all(c.ok for c in checks) else 1)


if __name__ == "__main__":
    main()
