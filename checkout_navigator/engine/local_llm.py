"""A local model (llama-swap in front of llama-server) as Stagehand's model, through the `openai` SDK.

llama-swap serves the OpenAI chat completions API (messages, image_url parts, the `json_schema` response format) on
its listener port and starts or swaps the llama-server for the requested model name. Like Together, it is reached
through Stagehand's LLM callback and reuses the Azure adapter (`azure_llm.AzureLLM`) for the translation, schema
repairs, re-asking, retries and token counting; only the client differs. Calls are not paced.

Configured by `checkout_navigator.config.LocalConfig` (LOCAL=true, LOCAL_LLM_URL, LOCAL_MODEL, LOCAL_API_KEY,
LOCAL_VISION, LOCAL_TIMEOUT_MS). Needs `pip install -r requirements-local.txt`; the import is deferred so a
Gemini-only install still works.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator

from checkout_navigator.config import DEFAULT_LOCAL_TIMEOUT_MS, ConfigError, LocalConfig
from checkout_navigator.engine.azure_llm import AzureLLM

log = logging.getLogger(__name__)

PROVIDER = "Local model"


@contextlib.asynccontextmanager
async def open_local_llm(local: LocalConfig, timeout_ms: int = DEFAULT_LOCAL_TIMEOUT_MS) -> AsyncIterator[AzureLLM]:
    """The local-model callback for one session."""
    try:
        from openai import AsyncOpenAI  # noqa: PLC0415 - optional extra
    except ImportError as error:
        raise ConfigError(
            f"The local model needs its extras: pip install -r requirements-local.txt ({error})"
        ) from error

    client = AsyncOpenAI(
        base_url=local.base_url,
        api_key=local.api_key,
        timeout=timeout_ms / 1000,  # a cold swap loads the weights before the first token
        max_retries=0,  # AzureLLM retries itself, and logs each one
    )
    try:
        llm = AzureLLM(client, local.model, provider=PROVIDER)
        try:
            yield llm
        finally:
            log.info(f"  {PROVIDER}: {llm.total_tokens:,} tokens over {llm.calls} calls")
    finally:
        await client.close()
