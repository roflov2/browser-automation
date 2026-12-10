"""The GovAI AI brokerage as Stagehand's model, through its Responses API route.

GovAI fronts Azure OpenAI models (gpt-5.2 on the onshore reserved route) behind an API key and a Responses API
(`POST {GOVAI_BASE_URL}/azure-openai/onshore/reserved/v1/responses`), not Chat Completions. Like Azure and Together it
is reached through Stagehand's LLM callback, and it reuses the Azure adapter (`azure_llm.AzureLLM`) for schema repairs,
the re-ask, retries, pacing and token counting: `GovAIClient` below looks like the OpenAI client's
`chat.completions.with_raw_response.create`, turns each chat request into a Responses request, and turns the reply back
into a chat completion.

The onshore reserved route only answers our organisation from 7pm to 7am; outside those hours it returns
403 OrgAccessRestricted, which is reported as such and not retried.

Configured by `checkout_navigator.config.GovAIConfig` (the GOVAI_* environment variables). Uses only the standard
library (each request runs in a worker thread), so it needs no extra install; `jsonschema` (requirements-govai.txt)
lets answers be checked against their schema before Stagehand sees them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from checkout_navigator.config import LLM_TIMEOUT_MS, GovAIConfig
from checkout_navigator.engine.azure_llm import AzureLLM, RateLimiter

log = logging.getLogger(__name__)

PROVIDER = "GovAI"
REQUEST_TIMEOUT_S = LLM_TIMEOUT_MS / 1000
OPEN_HOUR, CLOSE_HOUR = 19, 7  # the onshore reserved route's access window: 7pm to 7am
ACCESS_RESTRICTED = "OrgAccessRestricted"
ACCESS_HINT = "GovAI onshore reserved access is only available 7pm-7am; try again inside that window"
# Responses API `incomplete_details.reason` as a chat completion's finish_reason.
FINISH_REASONS = {"max_output_tokens": "length", "content_filter": "content_filter"}


class GovAIError(Exception):
    """An HTTP error from the brokerage, shaped like the OpenAI SDK's APIStatusError (`status_code`,
    `response.headers`, `body`), so `AzureLLM` logs and retries it the same way."""

    def __init__(self, status_code: int, reason: str, headers: Any, body: Any) -> None:
        self.status_code = status_code
        self.response = SimpleNamespace(headers=headers, status_code=status_code)
        self.body = body
        message = _error_message(body) or reason
        super().__init__(f"HTTP {status_code} {reason}: {message}")


class APIConnectionError(Exception):
    """The request did not get a response. Named like the OpenAI SDK's, which `AzureLLM` retries."""


class APITimeoutError(APIConnectionError):
    """The request timed out. Named like the OpenAI SDK's, which `AzureLLM` retries."""


def _error_message(body: Any) -> str | None:
    if isinstance(body, dict):
        nested = body.get("error")
        inner: dict[str, Any] = nested if isinstance(nested, dict) else body
        message = inner.get("message")
        return str(message) if message else None
    return str(body)[:300] if body else None


def _error_body(text: str) -> Any:
    """The error body as JSON (endpoint_message reads `error.code` and `error.message`), else the text. A 403
    OrgAccessRestricted gets the access window added to its message, so the log says what to do."""
    try:
        body: Any = json.loads(text)
    except json.JSONDecodeError:
        body = text
    if ACCESS_RESTRICTED in text:
        inner = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else None
        if inner is not None:
            inner["message"] = f"{inner.get('message') or ACCESS_RESTRICTED} ({ACCESS_HINT})"
            inner.setdefault("code", ACCESS_RESTRICTED)
        else:
            body = {"error": {"code": ACCESS_RESTRICTED, "message": f"{str(body)[:300]} ({ACCESS_HINT})"}}
    return body


# ---------------------------------------------------------------------------
# Chat Completions request -> Responses API request
# ---------------------------------------------------------------------------
def _input_part(part: Any) -> dict[str, Any]:
    if isinstance(part, str):
        return {"type": "input_text", "text": part}
    if part.get("type") == "text":
        return {"type": "input_text", "text": part["text"]}
    if part.get("type") == "image_url":
        image = part["image_url"]
        converted = {"type": "input_image", "image_url": image["url"]}
        if image.get("detail"):
            converted["detail"] = image["detail"]
        return converted
    raise ValueError(f"GovAI adapter does not translate {part.get('type')!r} content")


def response_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chat messages as Responses API input items: system and assistant turns keep their text; user parts become
    input_text / input_image."""
    items: list[dict[str, Any]] = []
    for message in messages:
        role, content = message["role"], message.get("content")
        if role in ("system", "developer", "assistant"):
            text = content if isinstance(content, str) else "".join(p.get("text", "") for p in content or [])
            items.append({"role": role, "content": text})
        else:
            parts = content if isinstance(content, list) else [content or ""]
            items.append({"role": "user", "content": [_input_part(p) for p in parts]})
    return items


def response_payload(
    model: str, messages: list[dict[str, Any]], options: dict[str, Any], reasoning_effort: str | None = None
) -> dict[str, Any]:
    """The Responses API request for one chat completion request (`options` as `completion_options` builds them)."""
    payload: dict[str, Any] = {"model": model, "input": response_input(messages)}
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}
    # gpt-5.x only takes a temperature when it is not reasoning.
    if options.get("temperature") is not None and reasoning_effort in (None, "none"):
        payload["temperature"] = options["temperature"]
    if options.get("max_tokens"):
        payload["max_output_tokens"] = options["max_tokens"]
    if options.get("stop"):
        log.debug("  GovAI: the Responses API takes no stop sequences; %r left out", options["stop"])
    response_format = options.get("response_format")
    if response_format and response_format.get("type") == "json_schema":
        schema = response_format["json_schema"]
        text_format = {"type": "json_schema", "name": schema["name"], "schema": schema["schema"],
                       "strict": bool(schema.get("strict", False))}  # fmt: skip
        if schema.get("description"):
            text_format["description"] = schema["description"]
        payload["text"] = {"format": text_format}
    elif response_format and response_format.get("type") == "json_object":
        payload["text"] = {"format": {"type": "json_object"}}
    return payload


# ---------------------------------------------------------------------------
# Responses API reply -> chat completion
# ---------------------------------------------------------------------------
def output_text(data: dict[str, Any]) -> tuple[str, str | None]:
    """The assistant's text and its refusal, if any."""
    if data.get("output_text"):
        return str(data["output_text"]), None
    texts, refusals = [], []
    for item in data.get("output") or []:
        for content in item.get("content") or []:
            if content.get("type") == "output_text":
                texts.append(content.get("text", ""))
            elif content.get("type") == "refusal":
                refusals.append(content.get("refusal", ""))
    return "".join(texts), ("".join(refusals) or None)


def _usage(usage: dict[str, Any] | None) -> SimpleNamespace | None:
    if not usage:
        return None
    prompt, completion = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    return SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=int(usage.get("total_tokens") or prompt + completion),
        prompt_tokens_details=SimpleNamespace(
            cached_tokens=(usage.get("input_tokens_details") or {}).get("cached_tokens")
        ),
        completion_tokens_details=SimpleNamespace(
            reasoning_tokens=(usage.get("output_tokens_details") or {}).get("reasoning_tokens")
        ),
    )


def chat_completion(data: dict[str, Any]) -> SimpleNamespace:
    """A Responses API result as the chat completion `AzureLLM` reads (choices[0].message, finish_reason, usage)."""
    status = data.get("status")
    if status == "failed":
        error = data.get("error") or {}
        raise RuntimeError(f"GovAI response failed: [{error.get('code')}] {error.get('message')}")
    text, refusal = output_text(data)
    reason = str((data.get("incomplete_details") or {}).get("reason") or "incomplete")
    finish = FINISH_REASONS.get(reason, reason) if status == "incomplete" else "stop"
    message = SimpleNamespace(content=text, refusal=refusal)
    return SimpleNamespace(
        id=data.get("id"),
        model=data.get("model"),
        choices=[SimpleNamespace(index=0, message=message, finish_reason=finish)],
        usage=_usage(data.get("usage")),
    )


class _RawResponse:
    """What `with_raw_response.create` returns: headers now, the completion on `parse()`. A body that is not a JSON
    response object parses to its text, which `AzureLLM` retries as "no completion"."""

    def __init__(self, headers: Any, body: str) -> None:
        self.headers = headers
        self._body = body

    def parse(self) -> Any:
        try:
            data = json.loads(self._body)
        except json.JSONDecodeError:
            return self._body
        if not isinstance(data, dict) or ("output" not in data and "output_text" not in data):
            return self._body
        return chat_completion(data)


class GovAIClient:
    """Looks like `AsyncOpenAI` to `AzureLLM` (`client.chat.completions.with_raw_response.create(...)`, `close()`),
    and sends each request to the brokerage's Responses API route."""

    def __init__(self, govai: GovAIConfig, timeout_s: float = REQUEST_TIMEOUT_S, opener: Any = None) -> None:
        self.url = govai.url
        self._api_key = govai.api_key
        self._reasoning_effort = govai.reasoning_effort
        self._timeout_s = timeout_s
        self._open = opener or urllib.request.urlopen  # honours HTTPS_PROXY like the rest of urllib
        self.chat = SimpleNamespace(completions=SimpleNamespace(with_raw_response=SimpleNamespace(create=self.create)))

    async def create(self, *, model: str, messages: list[dict[str, Any]], **options: Any) -> _RawResponse:
        payload = response_payload(model, messages, options, self._reasoning_effort)
        return await asyncio.to_thread(self._post, payload)

    def _post(self, payload: dict[str, Any]) -> _RawResponse:
        request = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._open(request, timeout=self._timeout_s) as resp:
                return _RawResponse(resp.headers, resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as error:
            text = error.read().decode("utf-8", errors="replace")
            raise GovAIError(error.code, str(error.reason), error.headers, _error_body(text)) from None
        except TimeoutError as error:
            raise APITimeoutError(f"GovAI request timed out after {self._timeout_s:.0f}s") from error
        except urllib.error.URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise APITimeoutError(f"GovAI request timed out after {self._timeout_s:.0f}s") from error
            raise APIConnectionError(f"GovAI request failed: {error.reason}") from error

    async def close(self) -> None:
        """Nothing to close: each request opens its own connection."""


def inside_access_window(govai: GovAIConfig, now: datetime | None = None) -> bool | None:
    """Whether `now` is inside the onshore reserved route's 7pm-7am window, on GOVAI_TIMEZONE's clock. None when
    the time zone is unknown."""
    try:
        zone = ZoneInfo(govai.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    hour = (now or datetime.now(zone)).astimezone(zone).hour
    return hour >= OPEN_HOUR or hour < CLOSE_HOUR


@contextlib.asynccontextmanager
async def open_govai_llm(govai: GovAIConfig, client: Any = None) -> AsyncIterator[AzureLLM]:
    """The GovAI callback for one session."""
    if "onshore/reserved" in govai.route and inside_access_window(govai) is False:
        log.warning(
            f"  {ACCESS_HINT} ({govai.timezone} time); calls are likely to be refused with 403 {ACCESS_RESTRICTED}"
        )
    client = client or GovAIClient(govai)
    limiter = (
        RateLimiter(govai.tokens_per_minute, govai.requests_per_minute, provider=PROVIDER)
        if govai.tokens_per_minute or govai.requests_per_minute
        else None
    )
    try:
        llm = AzureLLM(client, govai.model, limiter=limiter, provider=PROVIDER)
        try:
            yield llm
        finally:
            log.info(f"  {PROVIDER}: {llm.total_tokens:,} tokens over {llm.calls} calls")
    finally:
        await client.close()
