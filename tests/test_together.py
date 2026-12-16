"""Together AI as the model: TOGETHER_API_KEY switches every call to the Together client, through the Azure adapter."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from checkout_navigator.config import ConfigError, load_config
from checkout_navigator.engine.azure_llm import AzureLLM
from checkout_navigator.engine.together_llm import open_together_llm

together = pytest.importorskip("together")

MODEL = "meta-models/Muse-Spark-Open-816B-A42B"
MODEL_ENV = ("TOGETHER_API_KEY", "TOGETHER_MODEL", "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_DEPLOYMENT", "LOCAL")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in MODEL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env


def test_no_key_means_no_together() -> None:
    llm = load_config().llm
    assert llm.together is None and llm.callback is None


def test_key_selects_together(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    monkeypatch.setenv("TOGETHER_MODEL", MODEL)
    llm = load_config().llm
    assert llm.together is not None and llm.callback is llm.together
    assert (llm.together.api_key, llm.together.model) == ("tg-key", MODEL)
    assert llm.description == f"Together AI {MODEL}"


def test_key_without_a_model_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    with pytest.raises(ConfigError, match="TOGETHER_MODEL"):
        load_config()


def test_key_from_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(f"TOGETHER_API_KEY=from-dotenv\nTOGETHER_MODEL={MODEL}\n", encoding="utf-8")
    try:
        assert load_config().llm.together.api_key == "from-dotenv"  # type: ignore[union-attr]
    finally:
        for name in ("TOGETHER_API_KEY", "TOGETHER_MODEL"):
            os.environ.pop(name, None)  # _load_dotenv writes into os.environ


def test_azure_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
    llm = load_config().llm
    assert llm.together is None and llm.callback is llm.azure


class FakeTogether:
    """Stands in for AsyncTogether: answers every chat completion with `answer`."""

    def __init__(self, answer: str, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=10, total_tokens=110)
        message = SimpleNamespace(content=answer, refusal=None)
        self._response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=usage)
        self.chat = SimpleNamespace(completions=SimpleNamespace(with_raw_response=SimpleNamespace(create=self._create)))

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(headers={}, parse=lambda: self._response)

    async def close(self) -> None:
        self.closed = True


class Total(BaseModel):
    total: str


def test_open_together_llm(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    built: list[FakeTogether] = []

    def make_client(**kwargs: Any) -> FakeTogether:
        built.append(FakeTogether(json.dumps({"total": "$1"}), **kwargs))
        return built[0]

    monkeypatch.setattr(together, "AsyncTogether", make_client)
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    monkeypatch.setenv("TOGETHER_MODEL", MODEL)
    config = load_config().llm.together
    assert config is not None

    async def session() -> Total:
        async with open_together_llm(config) as llm:
            assert isinstance(llm, AzureLLM) and llm.provider == "Together AI"
            return await llm.structured("system", "user", Total, "total")

    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(session()) == Total(total="$1")
    client = built[0]
    assert client.kwargs == {"api_key": "tg-key", "max_retries": 0}
    assert client.calls[0]["model"] == MODEL
    assert client.calls[0]["response_format"]["type"] == "json_schema"
    assert client.closed
    assert any("Together AI call 1" in r.getMessage() for r in caplog.records)
    assert any("Together AI: 110 tokens over 1 calls" in r.getMessage() for r in caplog.records)
