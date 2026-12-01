"""CLI entrypoint: walk any purchase / booking funnel from --url to the payment wall, then stop.

    python -m checkout_navigator.run --url https://example-shop.com.au
    python checkout_navigator/run.py --url https://example-shop.com.au --max-steps 20 --headless

Prints the terminal status dictionary as JSON (status DONE, BLOCKED, MAX_STEPS_EXCEEDED or ERROR) and exits 0 for DONE,
1 for anything else. It never fills payment details and never submits an order.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # run as a script: make the package importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from checkout_navigator.config import load_config
from checkout_navigator.engine.cdp_guard import load_site_hints, open_session
from checkout_navigator.engine.navigator import reach_checkout
from checkout_navigator.run_log import DEFAULT_LOG_DIR, RunLog, code_version

log = logging.getLogger(__name__)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Navigate any checkout funnel to the payment wall, then stop.")
    parser.add_argument("--url", required=True, help="Starting URL (a home, product, store, event or search page)")
    parser.add_argument("--max-steps", type=int, default=None, help="Step budget (default 30, or MAX_STEPS)")
    parser.add_argument("--headless", action="store_true", default=None, help="Run Chrome without a window")
    parser.add_argument("--profile-dir", type=Path, default=None, help="Persistent Chrome userDataDir")
    parser.add_argument(
        "--keep-site-data",
        action="store_true",
        help="Keep the start site's cookies and storage from earlier runs (by default they are cleared, so an "
        "earlier run's cart is gone; CLEAR_SITE_DATA=0 does the same)",
    )
    parser.add_argument(
        "--address", default=None, help="Delivery address to use (default: the Latham ACT address, residential)"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Debug logging on the console too")
    parser.add_argument(
        "--log-dir", type=Path, default=DEFAULT_LOG_DIR, help="Where each run's folder (<site>/<timestamp>/) is written"
    )
    return parser.parse_args(argv)


async def main_async(args: argparse.Namespace, screenshot_dir: Path | None = None) -> dict[str, Any]:
    url = args.url if args.url.startswith(("http://", "https://")) else f"https://{args.url}"
    config = load_config(
        max_steps=args.max_steps,
        default_address=args.address,
        headless=args.headless,
        user_data_dir=args.profile_dir,
        clear_site_data=False if args.keep_site_data else None,
    )
    if config.llm.azure is None and not config.llm.api_key:
        log.warning(
            "No model API key found (MODEL_API_KEY / GOOGLE_GENERATIVE_AI_API_KEY / ANTHROPIC_API_KEY); "
            "Stagehand will rely on its own environment lookup"
        )
    llm = config.llm
    model = f"Azure deployment {llm.azure.deployment} ({llm.azure.endpoint})" if llm.azure else llm.model
    log.info("Run: %s", url)
    log.info(
        "  model %s | max steps %d | %s", model, config.max_steps, "headless" if config.browser.headless else "headed"
    )
    log.debug("  profile %s | address %s", config.browser.user_data_dir, config.default_address)
    context = config.context(load_site_hints(url))
    context["screenshot_dir"] = screenshot_dir
    async with open_session(config) as (stagehand, page, llm):
        context["llm"] = llm
        try:
            result = await reach_checkout(stagehand, page, url, context)
        except Exception as error:  # noqa: BLE001 - still report the tokens spent before the failure
            result = error_result(url, error)
        tokens = await token_usage(stagehand, llm)
        if tokens is not None:
            result["tokens"] = tokens
        return result


def error_result(url: str, error: BaseException) -> dict[str, Any]:
    log.error("Run failed: %s: %s", type(error).__name__, error)
    log.debug("Traceback", exc_info=error)
    return {"status": "ERROR", "url": url, "error": f"{type(error).__name__}: {error}", "failure_stage": "infra"}


async def token_usage(stagehand: Any, llm: Any = None) -> dict[str, int] | None:
    """The model tokens the session spent. With Azure, `AzureLLM`'s own count, which also covers the calls made
    outside Stagehand (decisions, Step 0); otherwise what Stagehand counted across its act, extract and observe."""
    if llm is not None:
        return {
            "input": llm.input_tokens,
            "cached_input": 0,
            "output": llm.output_tokens,
            "reasoning": 0,
            "total": llm.input_tokens + llm.output_tokens,
        }
    try:
        metrics = await stagehand.metrics()
        # Stagehand 4.4 returns a pydantic StagehandMetrics model; accept a plain dict too.
        fields = metrics if isinstance(metrics, dict) else metrics.model_dump()
        prompt = int(fields.get("total_prompt_tokens") or 0)
        completion = int(fields.get("total_completion_tokens") or 0)
        return {
            "input": prompt,
            "cached_input": int(fields.get("total_cached_input_tokens") or 0),
            "output": completion,
            "reasoning": int(fields.get("total_reasoning_tokens") or 0),
            "total": prompt + completion,
        }
    except Exception as error:  # noqa: BLE001 - the count is a nice-to-have; never let it replace the run's result
        log.debug("Could not read Stagehand metrics: %s", error)
        return None


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    run_log = RunLog(args.url, verbose=args.verbose, log_dir=args.log_dir)
    log.info("Logging to %s", run_log.directory)
    result: dict[str, Any]
    try:
        result = asyncio.run(main_async(args, run_log.directory / "screenshots"))
    except KeyboardInterrupt:
        result = {"status": "INTERRUPTED", "url": args.url}
    except Exception as error:  # noqa: BLE001 - any failure becomes the ERROR status
        result = error_result(args.url, error)
    result["code_version"] = code_version()
    print(json.dumps(result, indent=2, default=str))
    summary = f"Finished: {result.get('status')} after {result.get('steps', '?')} steps in {run_log.elapsed():.0f}s"
    if tokens := result.get("tokens"):
        summary += f" | tokens {tokens['total']:,} ({tokens['input']:,} in, {tokens['output']:,} out)"
    log.info(summary)
    log.info("Log: %s", run_log.path)
    run_log.close(result)
    sys.exit(0 if result.get("status") == "DONE" else 1)


if __name__ == "__main__":
    main()
