"""The GovAI brokerage as the model: GOVAI_API_KEY switches every call to its Responses API route, through the Azure
adapter."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel

from checkout_navigator.config import DEFAULT_GOVAI_MODEL, DEFAULT_GOVAI_ROUTE, ConfigError, load_config
from checkout_navigator.engine.azure_llm import AzureLLM, completion_options, endpoint_message
from checkout_navigator.engine.govai_llm import (
    GovAIClient,
    GovAIError,
    chat_completion,
    inside_access_window,
    open_govai_llm,
    response_payload,
)

MODEL_ENV = (
    "LOCAL", "LLM_PROVIDER", "GOVAI_API_KEY", "GOVAI_BASE_URL", "GOVAI_MODEL", "GOVAI_ROUTE", "GOVAI_REASONING_EFFORT",
    "GOVAI_TIMEZONE", "GOVAI_TPM_LIMIT", "GOVAI_RPM_LIMIT", "TOGETHER_API_KEY", "TOGETHER_MODEL", "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_DEPLOYMENT", "VISION_PER_STEP", "VISION_DONE_CHECK",
)  # fmt: skip


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in MODEL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env


def _govai_env(monkeypatch: pytest.MonkeyPatch, base_url: str = "https://govai.example") -> None:
    monkeypatch.setenv("GOVAI_API_KEY", "gk")
    monkeypatch.setenv("GOVAI_BASE_URL", base_url)


# --- configuration ------------------------------------------------------------------------------------------------
def test_key_selects_govai(monkeypatch: pytest.MonkeyPatch) -> None:
    _govai_env(monkeypatch)
    config = load_config()
    llm = config.llm
    assert llm.govai is not None and llm.callback is llm.govai
    assert (llm.govai.model, llm.govai.route) == (DEFAULT_GOVAI_MODEL, DEFAULT_GOVAI_ROUTE)
    assert llm.govai.url == f"https://govai.example{DEFAULT_GOVAI_ROUTE}"
    assert llm.description == f"GovAI gpt-5.2 (https://govai.example{DEFAULT_GOVAI_ROUTE})"
    assert config.vision_done_check  # gpt-5.2 takes images


def test_placeholder_key_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOVAI_API_KEY", "your-api-key-here")
    assert load_config().llm.govai is None


def test_base_url_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOVAI_API_KEY", "gk")
    with pytest.raises(ConfigError, match="GOVAI_BASE_URL"):
        load_config()


def test_precedence_and_explicit_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    _govai_env(monkeypatch)
    monkeypatch.setenv("TOGETHER_API_KEY", "tg")
    monkeypatch.setenv("TOGETHER_MODEL", "meta-models/Muse-Spark-Open-816B-A42B")
    llm = load_config().llm
    assert llm.govai is not None and llm.together is None  # GovAI beats Together
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o")
    llm = load_config().llm
    assert llm.azure is not None and llm.govai is None  # Azure beats GovAI
    monkeypatch.setenv("LOCAL", "true")
    llm = load_config().llm
    assert llm.local is not None and llm.callback is llm.local  # LOCAL=true beats everything
    monkeypatch.setenv("LLM_PROVIDER", "govai")
    llm = load_config().llm
    assert llm.govai is not None and llm.azure is None and llm.together is None
    monkeypatch.setenv("LLM_PROVIDER", "stagehand")
    assert load_config().llm.callback is None
    monkeypatch.setenv("LLM_PROVIDER", "bogus")
    with pytest.raises(ConfigError, match="LLM_PROVIDER"):
        load_config()


def test_explicit_choice_needs_its_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "govai")
    with pytest.raises(ConfigError, match="GOVAI_API_KEY"):
        load_config()


def test_access_window(monkeypatch: pytest.MonkeyPatch) -> None:
    _govai_env(monkeypatch)
    monkeypatch.setenv("GOVAI_TIMEZONE", "UTC")
    govai = load_config().llm.govai
    assert govai is not None
    assert inside_access_window(govai, datetime(2026, 12, 10, 20, tzinfo=UTC)) is True
    assert inside_access_window(govai, datetime(2026, 12, 10, 6, 59, tzinfo=UTC)) is True
    assert inside_access_window(govai, datetime(2026, 12, 10, 12, tzinfo=UTC)) is False


# --- translation --------------------------------------------------------------------------------------------------
SCHEMA = {"type": "object", "properties": {"total": {"type": "string"}}, "required": ["total"]}


def test_request_translation() -> None:
    request = {
        "system_prompt": "sys",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "look"},
                                         {"type": "image", "mime_type": "image/jpeg", "data": "QUJD"}]},
            {"role": "assistant", "content": {"type": "text", "text": "earlier"}},
        ],
        "temperature": 0.1,
        "stop_sequences": ["END"],
        "response_format": {"type": "json_schema", "name": "total", "schema": SCHEMA},
    }  # fmt: skip
    from checkout_navigator.engine.azure_llm import chat_messages  # noqa: PLC0415

    payload = response_payload("gpt-5.2", chat_messages(request), completion_options(request))
    assert payload["model"] == "gpt-5.2"
    assert payload["temperature"] == 0.1 and "stop" not in payload
    assert payload["input"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [
            {"type": "input_text", "text": "look"},
            {"type": "input_image", "image_url": "data:image/jpeg;base64,QUJD", "detail": "low"},
        ]},
        {"role": "assistant", "content": "earlier"},
    ]  # fmt: skip
    assert payload["text"] == {"format": {"type": "json_schema", "name": "total", "schema": SCHEMA, "strict": False}}


def test_reasoning_effort_drops_temperature() -> None:
    payload = response_payload("gpt-5.2", [{"role": "user", "content": "hi"}], {"temperature": 0.2}, "medium")
    assert payload["reasoning"] == {"effort": "medium"} and "temperature" not in payload
    assert payload["input"] == [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]


def test_reply_translation() -> None:
    data = {
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "content": [{"type": "output_text", "text": '{"total": '},
                                            {"type": "output_text", "text": '"$1"}'}]},
        ],
        "usage": {"input_tokens": 100, "output_tokens": 12, "total_tokens": 112,
                  "input_tokens_details": {"cached_tokens": 64}, "output_tokens_details": {"reasoning_tokens": 4}},
    }  # fmt: skip
    completion = chat_completion(data)
    assert completion.choices[0].message.content == '{"total": "$1"}'
    assert completion.choices[0].finish_reason == "stop"
    assert (completion.usage.prompt_tokens, completion.usage.completion_tokens, completion.usage.total_tokens) == (
        100, 12, 112,
    )  # fmt: skip
    incomplete = chat_completion(
        {**data, "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
    )
    assert incomplete.choices[0].finish_reason == "length"


# --- against a local stand-in for the brokerage -------------------------------------------------------------------
class Brokerage(BaseHTTPRequestHandler):
    replies: ClassVar[list[tuple[int, dict[str, Any]]]] = []
    requests: ClassVar[list[tuple[str, dict[str, str], dict[str, Any]]]] = []

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Brokerage.requests.append((self.path, dict(self.headers), body))
        status, reply = Brokerage.replies.pop(0)
        data = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture
def brokerage(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    Brokerage.replies, Brokerage.requests = [], []
    server = HTTPServer(("127.0.0.1", 0), Brokerage)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


class Total(BaseModel):
    total: str


def _reply(text: str) -> dict[str, Any]:
    return {
        "id": "resp_1", "model": "gpt-5.2", "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    }  # fmt: skip


def test_structured_call_end_to_end(
    monkeypatch: pytest.MonkeyPatch, brokerage: str, caplog: pytest.LogCaptureFixture
) -> None:
    _govai_env(monkeypatch, brokerage)
    govai = load_config().llm.govai
    assert govai is not None
    Brokerage.replies = [(200, _reply(json.dumps({"total": "$1"})))]

    async def session() -> Total:
        async with open_govai_llm(govai) as llm:
            assert isinstance(llm, AzureLLM) and llm.provider == "GovAI"
            return await llm.structured("system", "user", Total, "total")

    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(session()) == Total(total="$1")
    path, headers, body = Brokerage.requests[0]
    assert path == DEFAULT_GOVAI_ROUTE
    assert headers["Authorization"] == "Bearer gk"
    assert body["model"] == "gpt-5.2" and body["text"]["format"]["type"] == "json_schema"
    assert any("GovAI: 110 tokens over 1 calls" in r.getMessage() for r in caplog.records)


def test_access_restricted_is_explained_and_not_retried(monkeypatch: pytest.MonkeyPatch, brokerage: str) -> None:
    _govai_env(monkeypatch, brokerage)
    govai = load_config().llm.govai
    assert govai is not None
    Brokerage.replies = [(403, {"error": {"code": "OrgAccessRestricted", "message": "Access restricted"}})]
    client = GovAIClient(govai)

    async def call() -> None:
        await AzureLLM(client, govai.model, provider="GovAI").structured("s", "u", Total, "total")

    with pytest.raises(GovAIError) as raised:
        asyncio.run(call())
    assert raised.value.status_code == 403
    assert "7pm-7am" in endpoint_message(raised.value) and "OrgAccessRestricted" in endpoint_message(raised.value)
    assert len(Brokerage.requests) == 1  # a 403 is not retried
