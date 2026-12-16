"""A local model: LOCAL=true switches every call to llama-swap's OpenAI-compatible endpoint, through the Azure adapter."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from checkout_navigator.config import (
    DEFAULT_LOCAL_MODEL,
    DEFAULT_LOCAL_TIMEOUT_MS,
    DEFAULT_LOCAL_URL,
    LLM_TIMEOUT_MS,
    ConfigError,
    load_config,
)
from checkout_navigator.engine.azure_llm import AzureLLM

MODEL_ENV = (
    "LOCAL", "LOCAL_LLM_URL", "LOCAL_MODEL", "LOCAL_API_KEY", "LOCAL_VISION", "LOCAL_TIMEOUT_MS",
    "TOGETHER_API_KEY", "TOGETHER_MODEL", "TOGETHER_VISION", "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_DEPLOYMENT",
    "VISION_DONE_CHECK",
)  # fmt: skip


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in MODEL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env


def test_off_by_default() -> None:
    llm = load_config().llm
    assert llm.local is None and llm.timeout_ms == LLM_TIMEOUT_MS


def test_local_true_selects_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL", "true")
    config = load_config()
    llm = config.llm
    assert llm.local is not None and llm.callback is llm.local
    assert (llm.local.base_url, llm.local.model) == (DEFAULT_LOCAL_URL, DEFAULT_LOCAL_MODEL)
    assert llm.timeout_ms == DEFAULT_LOCAL_TIMEOUT_MS
    assert llm.description == f"Local {DEFAULT_LOCAL_MODEL} ({DEFAULT_LOCAL_URL})"
    assert config.vision_done_check  # the mmproj projector takes screenshots
    monkeypatch.setenv("LOCAL_MODEL", "moe-30b")
    monkeypatch.setenv("LOCAL_VISION", "0")
    monkeypatch.setenv("LOCAL_TIMEOUT_MS", "120000")
    config = load_config()
    assert config.llm.local.model == "moe-30b" and not config.vision_done_check  # type: ignore[union-attr]
    assert config.llm.timeout_ms == 120_000


def test_local_false_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL", "false")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    monkeypatch.setenv("TOGETHER_MODEL", "meta-models/Muse-Spark-Open-816B-A42B")
    llm = load_config().llm
    assert llm.local is None and llm.callback is llm.together


def test_local_wins_over_azure_and_together(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL", "1")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    monkeypatch.setenv("TOGETHER_MODEL", "meta-models/Muse-Spark-Open-816B-A42B")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
    llm = load_config().llm
    assert llm.azure is None and llm.together is None and llm.callback is llm.local


def test_bad_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL", "true")
    monkeypatch.setenv("LOCAL_LLM_URL", "127.0.0.1:8080/v1")
    with pytest.raises(ConfigError):
        load_config()


class FakeOpenAI:
    """Stands in for AsyncOpenAI: answers every chat completion with `answer`."""

    def __init__(self, answer: str, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        completion = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=answer, refusal=None), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10, total_tokens=110),
        )

        async def create(**request: Any) -> Any:
            self.calls.append(request)
            return SimpleNamespace(headers={}, parse=lambda: completion)

        self.chat = SimpleNamespace(completions=SimpleNamespace(with_raw_response=SimpleNamespace(create=create)))

    async def close(self) -> None:
        self.closed = True


class Total(BaseModel):
    total: str


def test_open_local_llm(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    openai = pytest.importorskip("openai")
    from checkout_navigator.engine.local_llm import open_local_llm  # noqa: PLC0415

    built: list[FakeOpenAI] = []

    def make_client(**kwargs: Any) -> FakeOpenAI:
        built.append(FakeOpenAI(json.dumps({"total": "$1"}), **kwargs))
        return built[0]

    monkeypatch.setattr(openai, "AsyncOpenAI", make_client)
    monkeypatch.setenv("LOCAL", "true")
    config = load_config().llm
    assert config.local is not None

    async def session() -> Total:
        async with open_local_llm(config.local, config.timeout_ms) as llm:  # type: ignore[arg-type]
            assert isinstance(llm, AzureLLM) and llm.provider == "Local model"
            return await llm.structured("system", "user", Total, "total")

    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(session()) == Total(total="$1")
    client = built[0]
    assert client.kwargs == {
        "base_url": DEFAULT_LOCAL_URL, "api_key": "no-key-required", "timeout": 300.0, "max_retries": 0,
    }  # fmt: skip
    assert client.calls[0]["model"] == DEFAULT_LOCAL_MODEL
    assert client.calls[0]["response_format"]["type"] == "json_schema"
    assert client.closed
    assert any("Local model: 110 tokens over 1 calls" in r.getMessage() for r in caplog.records)
