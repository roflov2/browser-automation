"""Azure OpenAI as Stagehand's model, signed in with Microsoft Entra ID instead of an API key.

Stagehand 4.4's model settings only accept OpenAI, Anthropic, Google, Groq and Cerebras model names and take no
endpoint, so an Azure deployment is reached through Stagehand's LLM callback instead: Stagehand hands every model
request to `AzureLLM`, which sends it to the deployment as a chat completion and returns the reply in Stagehand's shape.

Configured by `checkout_navigator.config.AzureConfig` (the AZURE_OPENAI_* environment variables). Needs the Azure extras
(`pip install -r requirements-azure.txt`); the imports are deferred so a Gemini-only install
still works.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import random
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from checkout_navigator.config import AzureConfig, ConfigError

if TYPE_CHECKING:
    from pydantic import BaseModel

ModelT = TypeVar("ModelT", bound="BaseModel")

log = logging.getLogger(__name__)

SCOPE = "https://cognitiveservices.azure.com/.default"
REFRESH_MARGIN_SECONDS = 300  # fetch a new token this long before the current one expires
FENCED_JSON = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)
MAX_ATTEMPTS = 4  # one call plus three retries on a server error or a dropped connection
MAX_WAIT_SECONDS = 60.0
# A throttle (429) is retried until this long after the first one, not a fixed number of times: an observe that gives
# up leaves the next decision blind, which costs a whole step anyway.
RATE_LIMIT_BUDGET_SECONDS = 90.0
MAX_JITTER_SECONDS = 1.0
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
RETRY_ERRORS = {"APIConnectionError", "APITimeoutError"}  # by name: openai is an optional import
WINDOW_SECONDS = 60.0  # Azure's rate limits are per minute
CHARS_PER_TOKEN = 4  # rough prompt-size estimate, used only until the reply reports the real count
LOW_DETAIL_IMAGE_TOKENS = 85  # an image at detail "low" costs a fixed 85 tokens
OTHER_IMAGE_TOKENS = 1_100  # any other detail: a conservative bound for a viewport screenshot
DEFAULT_REPLY_TOKENS = 1_000  # what a reply is assumed to cost before it arrives (Azure also counts max_tokens)
MAX_REPORTED_ERRORS = 5  # schema errors quoted back to the model when it is asked again
REASK_HINT = (
    "Reply again with JSON that matches the schema exactly: no keys the schema does not list, booleans must be "
    "true or false (never null unless the schema allows null), and every elementId must be copied exactly as shown "
    "in square brackets in the accessibility tree, frame number included, like 0-18372."
)


class UnsupportedRequest(ValueError):
    """Stagehand asked for something this adapter does not translate (tool calls: only agent mode uses them)."""


class TokenCredential(Protocol):
    """The part of an azure-identity credential used here."""

    def get_token(self, *scopes: str) -> Any: ...


class EntraToken:
    """An async bearer-token provider for the OpenAI client, cached until shortly before it expires.

    The credential is the synchronous azure-identity one (as in the usual `get_bearer_token_provider` recipe); its
    blocking `get_token` runs in a worker thread so it never stalls Stagehand's event loop.
    """

    def __init__(self, credential: TokenCredential, scope: str = SCOPE) -> None:
        self._credential = credential
        self._scope = scope
        self._token: str | None = None
        self._expires_on = 0.0
        self._lock = asyncio.Lock()

    async def __call__(self) -> str:
        async with self._lock:
            if self._token is None or time.time() > self._expires_on - REFRESH_MARGIN_SECONDS:
                access = await asyncio.to_thread(self._credential.get_token, self._scope)
                self._token, self._expires_on = access.token, float(access.expires_on)
            return self._token


def as_dict(params: Any) -> dict[str, Any]:
    """Stagehand passes its request as a pydantic model; tests may pass a plain dict."""
    if isinstance(params, dict):
        return params
    dumped: dict[str, Any] = params.model_dump(mode="json", by_alias=True, exclude_none=True)
    return dumped


def _blocks(content: Any) -> list[dict[str, Any]]:
    return content if isinstance(content, list) else [content]


def _user_part(block: dict[str, Any]) -> dict[str, Any]:
    if block["type"] == "text":
        return {"type": "text", "text": block["text"]}
    if block["type"] == "image":
        # The only screenshot the navigator sends is the Step-0 landing-page classification, which reads layout
        # (hero search bars, product grids, address inputs): low detail is enough and costs a fixed ~85 tokens.
        url = f"data:{block['mime_type']};base64,{block['data']}"
        return {"type": "image_url", "image_url": {"url": url, "detail": "low"}}
    raise UnsupportedRequest(f"Azure adapter does not translate {block['type']!r} content (Stagehand agent mode)")


def _assistant_text(block: dict[str, Any]) -> str:
    if block["type"] == "text":
        return str(block["text"])
    raise UnsupportedRequest(f"Azure adapter does not translate assistant {block['type']!r} content")


def chat_messages(request: dict[str, Any]) -> list[dict[str, Any]]:
    """Stagehand's system prompt and messages as Chat Completions messages."""
    messages: list[dict[str, Any]] = []
    if request.get("system_prompt"):
        messages.append({"role": "system", "content": request["system_prompt"]})
    for message in request["messages"]:
        blocks = _blocks(message["content"])
        if message["role"] == "assistant":
            messages.append({"role": "assistant", "content": "".join(_assistant_text(b) for b in blocks)})
        else:
            messages.append({"role": "user", "content": [_user_part(b) for b in blocks]})
    return messages


def completion_options(request: dict[str, Any]) -> dict[str, Any]:
    """Everything but the messages: sampling settings and, for extract/observe/act, the JSON schema to answer in."""
    if request.get("tools"):
        raise UnsupportedRequest("Azure adapter does not translate tool calls (Stagehand agent mode)")
    options: dict[str, Any] = {}
    if request.get("temperature") is not None:
        options["temperature"] = request["temperature"]
    if request.get("stop_sequences"):
        options["stop"] = request["stop_sequences"]
    response_format = request.get("response_format") or {"type": "text"}
    if response_format["type"] == "json_schema":
        schema = response_format.get("schema", response_format.get("schema_"))
        json_schema: dict[str, Any] = {"name": response_format["name"], "schema": schema, "strict": False}
        if response_format.get("description"):
            json_schema["description"] = response_format["description"]
        # Not strict: OpenAI's strict mode rejects schemas that leave out additionalProperties or optional fields.
        options["response_format"] = {"type": "json_schema", "json_schema": json_schema}
    return options


def parse_json(text: str) -> Any:
    """The structured answer; tolerates a ```json fence, which models sometimes add despite the response format."""
    fenced = FENCED_JSON.match(text)
    try:
        return json.loads(fenced.group(1) if fenced else text)
    except json.JSONDecodeError as error:
        raise ValueError(f"The model did not return valid JSON: {text[:200]!r}") from error


def _resolve(schema: Any, root: dict[str, Any]) -> Any:
    """Follows a local `$ref` (`#/$defs/...` or `#/definitions/...`); other schemas come back as they are."""
    seen = 0
    while isinstance(schema, dict) and isinstance(schema.get("$ref"), str) and schema["$ref"].startswith("#/"):
        target: Any = root
        for part in schema["$ref"][2:].split("/"):
            target = target.get(part) if isinstance(target, dict) else None
        if target is None or (seen := seen + 1) > 32:
            return schema
        schema = target
    return schema


def _variants(schema: Any, root: dict[str, Any]) -> list[dict[str, Any]]:
    """The schema and, through anyOf/oneOf/allOf, every alternative it allows (refs resolved)."""
    schema = _resolve(schema, root)
    if not isinstance(schema, dict):
        return []
    found = [schema]
    for key in ("anyOf", "oneOf", "allOf"):
        for option in schema.get(key) or []:
            found.extend(_variants(option, root))
    return found


def _allows_null(schema: Any, root: dict[str, Any]) -> bool:
    for variant in _variants(schema, root):
        kind = variant.get("type")
        if kind == "null" or (isinstance(kind, list) and "null" in kind) or variant.get("nullable") is True:
            return True
        if "const" in variant and variant["const"] is None:
            return True
        if None in (variant.get("enum") or []):
            return True
    return False


def fill_missing_nulls(value: Any, schema: Any, root: dict[str, Any] | None = None) -> Any:
    """Sets every required-but-nullable key the model left out to null, at any depth; changes `value` in place.

    The schema is sent without strict mode, so the model may drop a key it has nothing for instead of answering null,
    and Stagehand's check of the answer then fails on `undefined`. Keys that cannot be null are left alone, so a real
    gap still fails that check.
    """
    root = root if root is not None else (schema if isinstance(schema, dict) else {})
    for variant in _variants(schema, root):
        if isinstance(value, dict):
            properties = variant.get("properties") or {}
            for key in variant.get("required") or []:
                if key not in value and key in properties and _allows_null(properties[key], root):
                    value[key] = None
            for key, child in properties.items():
                if key in value:
                    fill_missing_nulls(value[key], child, root)
        elif isinstance(value, list):
            items = variant.get("items")
            if isinstance(items, list):  # tuple form
                for element, child in zip(value, items, strict=False):
                    fill_missing_nulls(element, child, root)
            elif items is not None:
                for element in value:
                    fill_missing_nulls(element, items, root)
    return value


def drop_unknown_keys(value: Any, schema: Any, root: dict[str, Any] | None = None) -> Any:
    """Removes keys an object schema forbids (`additionalProperties: false`), at any depth; changes `value` in place.

    Without strict mode gpt-4o sometimes adds a key of its own (an "explanation" next to observe's elements), and
    Stagehand's check rejects the whole answer for it. Only keys the schema rules out are removed: where extra keys
    are allowed (Stagehand's extract schemas send `additionalProperties: {}`) they are kept. Nothing is invented.
    """
    root = root if root is not None else (schema if isinstance(schema, dict) else {})
    variants = _variants(schema, root)
    if isinstance(value, dict):
        closed = [v for v in variants if v.get("type") in ("object", None) and v.get("additionalProperties") is False]
        if closed:
            allowed = set().union(*((v.get("properties") or {}).keys() for v in closed))
            for key in [k for k in value if k not in allowed]:
                del value[key]
        for variant in variants:
            for key, child in (variant.get("properties") or {}).items():
                if key in value:
                    drop_unknown_keys(value[key], child, root)
    elif isinstance(value, list):
        for variant in variants:
            items = variant.get("items")
            if isinstance(items, dict):
                for element in value:
                    drop_unknown_keys(element, items, root)
    return value


def schema_errors(value: Any, schema: Any) -> list[str]:
    """What is wrong with `value` against `schema`, one line per error ('elements/2/elementId: ...'); [] if it fits.

    Uses jsonschema (part of the azure extra). Without it nothing is checked here and Stagehand's own check decides.
    """
    if not isinstance(schema, dict):
        return []
    try:
        import jsonschema  # noqa: PLC0415 - optional extra
    except ImportError:
        log.debug("jsonschema is not installed: the model's answers are not checked before Stagehand sees them")
        return []
    validator_class = jsonschema.validators.validator_for(schema, default=jsonschema.Draft202012Validator)
    try:
        validator = validator_class(schema)
        errors = sorted(validator.iter_errors(value), key=lambda e: list(e.absolute_path))
    except jsonschema.exceptions.SchemaError as error:  # a schema we cannot read is left to Stagehand
        log.debug("Could not check the answer against its schema: %s", error.message)
        return []
    return [f"{'/'.join(str(p) for p in e.absolute_path) or '(root)'}: {e.message}" for e in errors]


def structured_answer(text: str, schema: Any) -> Any:
    """The model's JSON answer with the safe repairs made: left-out nullable keys as null, forbidden keys removed."""
    answer = parse_json(text)
    if schema is not None:
        fill_missing_nulls(answer, schema)
        drop_unknown_keys(answer, schema)
    return answer


def _usage(usage: Any) -> dict[str, int] | None:
    if usage is None:
        return None
    result = {
        "input_tokens": usage.prompt_tokens,
        "output_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
    }
    cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None)
    if cached:
        result["cached_input_tokens"] = cached
    reasoning = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
    if reasoning:
        result["reasoning_tokens"] = reasoning
    return result


def reply_text(response: Any) -> str:
    """The text of a chat completion's first choice; raises if the model refused."""
    choice = response.choices[0]
    if getattr(choice.message, "refusal", None):
        raise ValueError(f"The model refused the request: {choice.message.refusal}")
    return str(choice.message.content or "")


def add_usage(result: dict[str, Any], earlier: Any) -> dict[str, Any]:
    """`result` with an earlier call's tokens added in, so a re-asked answer is billed for both calls."""
    first = _usage(earlier)
    if not first:
        return result
    usage = dict(result.get("usage") or {})
    for key, tokens in first.items():
        usage[key] = usage.get(key, 0) + tokens
    return {**result, "usage": usage}


def stagehand_result(response: Any, structured: bool, schema: Any = None) -> dict[str, Any]:
    """A chat completion as Stagehand's LLM result; a structured answer gets the safe repairs (see above)."""
    choice = response.choices[0]
    text = reply_text(response)
    result: dict[str, Any] = {"role": "assistant", "content": {"type": "text", "text": text}}
    if choice.finish_reason:
        result["stop_reason"] = choice.finish_reason
    usage = _usage(response.usage)
    if usage:
        result["usage"] = usage
    if structured:
        return {**result, "output_format": "json_schema", "structured_content": structured_answer(text, schema)}
    return {**result, "output_format": "text"}


def _header(headers: Any, name: str) -> str | None:
    value = headers.get(name) if headers is not None else None
    return str(value) if value is not None else None


def _int_header(headers: Any, name: str) -> int | None:
    value = _header(headers, name)
    try:
        return int(float(value)) if value is not None else None
    except ValueError:
        return None


def _seconds(value: str | None, scale: float = 1.0) -> float | None:
    """A Retry-After value in seconds: a number (times `scale`) or an HTTP date. None if it is neither."""
    if value is None:
        return None
    try:
        return max(0.0, float(value) * scale)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def retry_after(headers: Any) -> float | None:
    """How long the endpoint asked us to wait, in seconds: the longer of retry-after-ms and retry-after (seconds or
    an HTTP date). A gateway in front of Azure can send a small retry-after-ms next to a much longer retry-after;
    the longer one is the one that holds."""
    waits = [
        w
        for w in (_seconds(_header(headers, "retry-after-ms"), 0.001), _seconds(_header(headers, "retry-after")))
        if w is not None
    ]
    return max(waits) if waits else None


def endpoint_message(error: BaseException) -> str:
    """The endpoint's own error text (Azure: body.error.message or body.message), else the exception's."""
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        nested = body.get("error")
        inner: dict[str, Any] = nested if isinstance(nested, dict) else body
        code, message = inner.get("code"), inner.get("message")
        if message:
            return f"[{code}] {message}" if code else str(message)
    return str(error) or type(error).__name__


def _image_tokens(part: dict[str, Any]) -> int:
    """What an image part costs: fixed for `detail: "low"`, a conservative bound for any other detail."""
    detail = (part.get("image_url") or {}).get("detail")
    return LOW_DETAIL_IMAGE_TOKENS if detail == "low" else OTHER_IMAGE_TOKENS


def estimate_tokens(messages: list[dict[str, Any]], options: dict[str, Any]) -> int:
    """A request's likely token cost, before it is sent: the prompt's size plus room for the reply.

    Text is estimated from its JSON length. An image is not text: its base64 data would count as ~100k tokens that
    way, so each `image_url` part counts at its fixed cost instead (`_image_tokens`).
    """
    images = 0
    text_only: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            text_only.append(message)
            continue
        pictures = [p for p in content if isinstance(p, dict) and p.get("type") == "image_url"]
        images += sum(_image_tokens(p) for p in pictures)
        text_only.append({**message, "content": [p for p in content if p not in pictures]})
    prompt = len(json.dumps(text_only, default=str)) + len(json.dumps(options.get("response_format", ""), default=str))
    return prompt // CHARS_PER_TOKEN + images + int(options.get("max_tokens") or DEFAULT_REPLY_TOKENS)


class RateLimiter:
    """Keeps calls under the deployment's per-minute token and request limits, over a rolling 60-second window.

    `acquire` waits until a call of the estimated size fits, then books it; `settle` swaps the estimate for the
    tokens the reply reports. A limit of 0 is not paced. A single call bigger than the token limit is let through
    once the window is empty, so it is never blocked forever.
    """

    def __init__(
        self,
        tokens_per_minute: int,
        requests_per_minute: int,
        sleep: Any = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        provider: str = "Azure OpenAI",
    ) -> None:
        self.provider = provider  # named in log lines
        self.tokens_per_minute = tokens_per_minute
        self.requests_per_minute = requests_per_minute
        self._sleep = sleep
        self._clock = clock
        self._booked: deque[list[float]] = deque()  # [time, tokens] per call in the window
        self._lock = asyncio.Lock()
        self._cool_until = 0.0  # no call starts before this (the endpoint said to back off)
        self.waited_seconds = 0.0

    def cool_down(self, seconds: float) -> None:
        """The endpoint throttled a call and asked for `seconds` of quiet: every call waits until then, not only the
        one that failed (Stagehand's observe and the direct decision calls share this limiter)."""
        self._cool_until = max(self._cool_until, self._clock() + seconds)

    def used_tokens(self) -> int:
        """Tokens booked in the last minute."""
        self._expire(self._clock())
        return int(sum(entry[1] for entry in self._booked))

    def _expire(self, now: float) -> None:
        while self._booked and self._booked[0][0] <= now - WINDOW_SECONDS:
            self._booked.popleft()

    def _wait_for(self, tokens: int, now: float) -> float:
        """Seconds until a call of `tokens` fits in the window (0 when it fits now)."""
        waits = [0.0]
        if self.requests_per_minute and len(self._booked) >= self.requests_per_minute:
            oldest = self._booked[len(self._booked) - self.requests_per_minute]
            waits.append(oldest[0] + WINDOW_SECONDS - now)
        if self.tokens_per_minute and self._booked:
            excess = sum(entry[1] for entry in self._booked) + tokens - self.tokens_per_minute
            for entry in self._booked:  # oldest first: wait until enough of them have left the window
                if excess <= 0:
                    break
                excess -= entry[1]
                waits.append(entry[0] + WINDOW_SECONDS - now)
        return max(waits)

    async def acquire(self, tokens: int, call: int) -> list[float]:
        async with self._lock:
            while True:
                now = self._clock()
                self._expire(now)
                cooling = self._cool_until - now
                wait = max(self._wait_for(tokens, now), cooling)
                if wait <= 0:
                    entry = [now, float(tokens)]
                    self._booked.append(entry)
                    return entry
                if cooling >= wait:
                    log.info(f"  {self.provider} call {call}: waiting {wait:.1f}s, as the endpoint asked (Retry-After)")
                    self.waited_seconds += wait
                    await self._sleep(wait)
                    continue
                used = int(sum(entry[1] for entry in self._booked))
                counts = []
                if self.tokens_per_minute:
                    counts.append(f"{used:,}/{self.tokens_per_minute:,} tokens")
                if self.requests_per_minute:
                    counts.append(f"{len(self._booked)}/{self.requests_per_minute} requests")
                log.info(
                    f"  {self.provider} call {call}: pausing {wait:.1f}s to stay under the rate limit "
                    f"({', '.join(counts)} in the last minute; this call ~{tokens:,} tokens)"
                )
                self.waited_seconds += wait
                await self._sleep(wait + 0.05)

    @staticmethod
    def settle(entry: list[float], tokens: int | None) -> None:
        if tokens is not None:
            entry[1] = float(tokens)


class AzureLLM:
    """The Stagehand LLM callback: one chat completion on the Azure deployment per Stagehand model request.

    Throttles (429), server errors and dropped connections are retried here rather than inside the OpenAI client
    (which retries silently), so each one is printed with the endpoint's message. A 429's Retry-After becomes a
    cool-down every call waits out (`RateLimiter.cool_down`), and 429s are retried within a time budget
    (RATE_LIMIT_BUDGET_SECONDS). Before each attempt the call waits, if it must, to stay under the deployment's
    per-minute token and request limits (`RateLimiter`).
    Tokens are counted across every call of the session (`total_tokens`) and the total is logged with each call.

    A structured answer is checked against the request's schema before Stagehand sees it (Stagehand's own check
    ends the step on any mismatch). After the safe repairs, one that still does not fit is sent back to the model
    once, with the errors; the second answer is returned whatever it is, and Stagehand's check has the last word.
    """

    def __init__(
        self,
        client: Any,
        deployment: str,
        sleep: Any = asyncio.sleep,
        limiter: RateLimiter | None = None,
        clock: Callable[[], float] = time.monotonic,
        provider: str = "Azure OpenAI",
    ) -> None:
        self.client = client
        self.deployment = deployment
        self.provider = provider  # named in log lines; the adapter also drives Together AI (together_llm.py)
        self._sleep = sleep
        self._clock = clock
        self.limiter = limiter
        self._warned_throttle = False
        self.calls = 0
        self.schema_reasks = 0  # answers that did not fit their schema and were asked again (run_guard reports it)
        self.total_tokens = 0
        self.input_tokens = 0
        self.output_tokens = 0

    async def _complete(self, messages: list[dict[str, Any]], options: dict[str, Any]) -> Any:
        self.calls += 1
        call = self.calls
        estimate = estimate_tokens(messages, options)
        attempt, first_throttle = 0, None
        while True:
            attempt += 1
            booking = await self.limiter.acquire(estimate, call) if self.limiter else None
            started = time.monotonic()
            try:
                raw = await self.client.chat.completions.with_raw_response.create(
                    model=self.deployment, messages=messages, **options
                )
            except asyncio.CancelledError:
                log.warning(
                    f"  {self.provider} call {call} abandoned after {time.monotonic() - started:.1f}s "
                    f"(attempt {attempt}): the caller timed out or was cancelled"
                )
                raise
            except Exception as error:
                status = getattr(error, "status_code", None)
                headers = getattr(getattr(error, "response", None), "headers", None)
                if status == 429:
                    first_throttle = self._clock() if first_throttle is None else first_throttle
                    self._note_throttle()
                wait = self._retry_wait(error, status, headers, attempt, first_throttle)
                request_id = _header(headers, "apim-request-id") or _header(headers, "x-request-id")
                limit = "" if status == 429 else f"/{MAX_ATTEMPTS}"
                detail = (
                    f"{self.provider} call {call} failed after {time.monotonic() - started:.1f}s "
                    f"(attempt {attempt}{limit}): {status or type(error).__name__} {endpoint_message(error)}"
                    + (f" | request id {request_id}" if request_id else "")
                )
                if wait is None:
                    log.warning(f"  {detail} | giving up")
                    raise
                log.warning(f"  {detail} | retrying in {wait:.1f}s")
                if status == 429 and self.limiter is not None:
                    self.limiter.cool_down(wait)  # every call waits, in acquire(), not only this one
                else:
                    await self._sleep(wait)
                continue
            response = raw.parse()
            if inspect.isawaitable(response):  # Together's AsyncAPIResponse.parse() is async; openai's is not
                response = await response
            if not getattr(response, "choices", None):  # a str body, or a completion with choices null / []
                if booking is not None:
                    RateLimiter.settle(booking, None)
                await self._sleep(self._no_completion_wait(response, call, attempt))
                continue
            usage = getattr(response, "usage", None)
            used = getattr(usage, "total_tokens", None) if usage is not None else None
            if used is not None:
                self.total_tokens += used
                self.input_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
                self.output_tokens += int(getattr(usage, "completion_tokens", 0) or 0)
            if booking is not None:
                RateLimiter.settle(booking, used)
            tokens = f"{used:,} tokens" if used is not None else "tokens unknown"
            log.debug(
                f"  {self.provider} call {call}: {time.monotonic() - started:.1f}s, {tokens}"
                f" | {self.total_tokens:,} tokens over {call} calls so far"
            )
            return response

    def _no_completion_wait(self, response: Any, call: int, attempt: int) -> float:
        """A 200 whose body is not a completion (Together once sent 28 bytes of text/html, which the SDK hands back as
        a str, and once a completion whose choices were null) is retried like a 5xx, instead of failing in the caller as "'str' object has no attribute 'choices'"
        and acting on a fallback element. The seconds to wait; raises after MAX_ATTEMPTS."""
        body = str(response)[:80]
        if attempt >= MAX_ATTEMPTS:
            log.warning(f"  {self.provider} call {call} returned no completion ({body!r}) | giving up")
            raise RuntimeError(f"{self.provider} returned no completion after {attempt} attempts: {body!r}")
        wait = min(2.0**attempt, MAX_WAIT_SECONDS)
        log.warning(
            f"  {self.provider} call {call} returned no completion (attempt {attempt}/{MAX_ATTEMPTS}): {body!r}"
            f" | retrying in {wait:.1f}s"
        )
        return wait

    def _retry_wait(
        self, error: BaseException, status: int | None, headers: Any, attempt: int, first_throttle: float | None
    ) -> float | None:
        """Seconds to wait before trying again, or None to give up. A throttle (429) waits at least what the endpoint
        asked (Retry-After), plus jitter, and is retried until RATE_LIMIT_BUDGET_SECONDS after the first one; other
        retryable errors get MAX_ATTEMPTS."""
        if status == 429:
            if first_throttle is not None and self._clock() - first_throttle >= RATE_LIMIT_BUDGET_SECONDS:
                return None
            asked = max(retry_after(headers) or 0.0, 2.0**attempt)
            return min(asked, MAX_WAIT_SECONDS) + random.uniform(0, MAX_JITTER_SECONDS)
        retryable = status in RETRY_STATUSES or type(error).__name__ in RETRY_ERRORS
        if not retryable or attempt >= MAX_ATTEMPTS:
            return None
        return min(retry_after(headers) or 2.0**attempt, MAX_WAIT_SECONDS)

    def _note_throttle(self) -> None:
        """Once per session: a 429 while the limiter still sees headroom means the deployment's real limit is lower
        than configured, or shared with other users."""
        limiter = self.limiter
        if self._warned_throttle or limiter is None or not limiter.tokens_per_minute:
            return
        used = limiter.used_tokens()  # the throttled call's own booking included
        if used < limiter.tokens_per_minute:
            self._warned_throttle = True
            log.warning(
                f"  The endpoint is throttling at {used:,} tokens in the last minute, below the configured "
                f"AZURE_OPENAI_TPM_LIMIT={limiter.tokens_per_minute}; the quota may be shared or lower than configured. "
                f"Set AZURE_OPENAI_TPM_LIMIT just under {used:,} so calls are paced before the endpoint refuses them"
            )

    async def _checked(self, messages: list[dict[str, Any]], options: dict[str, Any]) -> tuple[Any, Any | None]:
        """One structured completion checked against its schema, re-asked once with the errors if it does not fit.

        Returns the first response and, when it was re-asked, the second one (else None). The second answer is
        returned whatever it is: the caller's own check has the last word.
        """
        format_ = options["response_format"]["json_schema"]
        schema, name = format_["schema"], format_.get("name", "answer")
        response = await self._complete(messages, options)
        text = reply_text(response)
        errors = schema_errors(structured_answer(text, schema), schema)
        if not errors:
            return response, None
        self.schema_reasks += 1
        log.warning(
            f"  {self.provider} call {self.calls}: the {name} answer does not fit its schema "
            f"({'; '.join(errors[:MAX_REPORTED_ERRORS])}); asking once more"
        )
        again = [
            *messages,
            {"role": "assistant", "content": text},
            {
                "role": "user",
                "content": "Your JSON did not match the schema: "
                f"{'; '.join(errors[:MAX_REPORTED_ERRORS])}. {REASK_HINT}",
            },
        ]
        retried = await self._complete(again, options)
        if still := schema_errors(structured_answer(reply_text(retried), schema), schema):
            log.warning(
                f"  {self.provider} call {self.calls}: the second {name} answer does not fit either ({still[0]})"
            )
        return response, retried

    async def __call__(self, params: Any) -> dict[str, Any]:
        request = as_dict(params)
        options = completion_options(request)
        messages = chat_messages(request)
        format_ = options.get("response_format")
        if format_ is None:
            return stagehand_result(await self._complete(messages, options), structured=False)
        schema = format_["json_schema"]["schema"]
        response, retried = await self._checked(messages, options)
        if retried is None:
            return stagehand_result(response, structured=True, schema=schema)
        return add_usage(stagehand_result(retried, structured=True, schema=schema), response.usage)

    async def structured(self, system: str, user: str | list[dict[str, Any]], model: type[ModelT], name: str) -> ModelT:
        """One direct structured call, outside Stagehand: no accessibility snapshot is attached, only `user`.

        `user` is the prompt text, or a list of Chat Completions content parts (text and `image_url`). Same rate
        limiting, retries, token counting, schema check and single re-ask as the Stagehand callback. Raises
        pydantic's ValidationError if even the second answer does not fit `model`.
        """
        schema = model.model_json_schema()
        options = {
            "response_format": {
                "type": "json_schema",
                # Not strict, as in completion_options: strict mode rejects schemas with optional fields.
                "json_schema": {"name": name, "schema": schema, "strict": False},
            }
        }
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        response, retried = await self._checked(messages, options)
        return model.model_validate(structured_answer(reply_text(retried or response), schema))


@contextlib.asynccontextmanager
async def open_azure_llm(azure: AzureConfig) -> AsyncIterator[AzureLLM]:
    """The Azure callback for one session. Gets a token up front, so a sign-in problem stops the run straight away."""
    try:
        from azure.core.exceptions import ClientAuthenticationError  # noqa: PLC0415 - optional extra
        from azure.identity import DefaultAzureCredential  # noqa: PLC0415 - optional extra
        from openai import AsyncAzureOpenAI  # noqa: PLC0415 - optional extra
    except ImportError as error:
        raise ConfigError(f"Azure OpenAI needs its extras: pip install -r requirements-azure.txt ({error})") from error

    endpoint, deployment = azure.endpoint, azure.deployment
    credential = DefaultAzureCredential(exclude_managed_identity_credential=not azure.managed_identity)
    token = EntraToken(credential)
    client = AsyncAzureOpenAI(
        api_version=azure.api_version,
        azure_endpoint=endpoint,
        azure_ad_token_provider=token,
        max_retries=0,  # AzureLLM retries itself, so that throttling is reported rather than silent
    )
    try:
        try:
            await token()
        except ClientAuthenticationError as error:
            raise ConfigError(
                "Could not get a Microsoft Entra ID token for Azure OpenAI. Sign in with `az login`, or set "
                f"AZURE_CLIENT_ID, AZURE_TENANT_ID and AZURE_CLIENT_SECRET for a service principal.\n{error}"
            ) from error
        limiter = RateLimiter(azure.tokens_per_minute, azure.requests_per_minute)
        llm = AzureLLM(client, deployment, limiter=limiter)
        try:
            yield llm
        finally:
            paused = f", {limiter.waited_seconds:.0f}s paused for the rate limit" if limiter.waited_seconds else ""
            log.info(f"  Azure OpenAI: {llm.total_tokens:,} tokens over {llm.calls} calls{paused}")
    finally:
        await client.close()
        credential.close()
