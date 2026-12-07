"""CHROME_ARGS: extra Chrome flags for a machine whose display scaling shrinks the headed window.

At 150% display scaling the headed window was 1267x637 CSS px, not the configured 1440x1000, and a checkout showed its
narrow layout (an order summary fixed over the lower half of the form). '--force-device-scale-factor=1' gives
1424x905.
"""

from __future__ import annotations

import pytest

from checkout_navigator.config import load_config


def test_chrome_args_are_split_on_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHROME_ARGS", " --force-device-scale-factor=1   --lang=en-AU ")
    assert load_config().browser.chrome_args == ("--force-device-scale-factor=1", "--lang=en-AU")


def test_no_chrome_args_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHROME_ARGS", "")  # set, so a machine's .env (loaded with setdefault) cannot fill it in
    assert load_config().browser.chrome_args == ()
