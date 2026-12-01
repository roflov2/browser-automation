"""Together AI as Stagehand's model, through the `together` SDK.

Stagehand 4.4 does not know Together's model names, so, like Azure, Together is reached through Stagehand's LLM
callback. Together's chat completions API takes the same messages and `json_schema` response format as OpenAI's, so
the Azure adapter (`azure_llm.AzureLLM`) does the translation, schema repairs, re-asking, retries and token counting;
only the client differs. Calls are not paced: a throttle (429) is retried as the endpoint asks.

Configured by `checkout_navigator.config.TogetherConfig` (TOGETHER_API_KEY, TOGETHER_MODEL). Needs
`pip install -r requirements-together.txt`; the import is deferred so a Gemini-only install still works.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator

from checkout_navigator.config import ConfigError, TogetherConfig
from checkout_navigator.engine.azure_llm import AzureLLM

log = logging.getLogger(__name__)

PROVIDER = "Together AI"


@contextlib.asynccontextmanager
async def open_together_llm(together: TogetherConfig) -> AsyncIterator[AzureLLM]:
    """The Together AI callback for one session."""
    try:
        from together import AsyncTogether  # noqa: PLC0415 - optional extra
    except ImportError as error:
        raise ConfigError(
            f"Together AI needs its extras: pip install -r requirements-together.txt ({error})"
        ) from error

    client = AsyncTogether(api_key=together.api_key, max_retries=0)  # AzureLLM retries itself, and logs each one
    try:
        llm = AzureLLM(client, together.model, provider=PROVIDER)
        try:
            yield llm
        finally:
            log.info(f"  {PROVIDER}: {llm.total_tokens:,} tokens over {llm.calls} calls")
    finally:
        await client.close()
