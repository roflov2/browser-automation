"""Every setting the navigator uses, with deterministic defaults.

Values come from the dataclass defaults below, overridden by environment variables (or a `.env` file in the
working directory). Nothing here is site-specific: per-domain timing quirks live in `site_hints.yaml`.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).resolve().parent
SITE_HINTS_PATH = PACKAGE_DIR / "site_hints.yaml"

DEFAULT_MODEL = "google/gemini-3.8-flash"
DEFAULT_AZURE_API_VERSION = "2024-12-01-preview"
DEFAULT_AZURE_TPM = 150_000  # the deployment's rate limit (tokens per minute)
DEFAULT_AZURE_RPM = 900  # the deployment's rate limit (requests per minute)
DEFAULT_TOGETHER_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
DEFAULT_LOCAL_URL = "http://127.0.0.1:9292/v1"  # llama-swap's listener (not the llama-server port behind it)
DEFAULT_LOCAL_MODEL = "qwen4-35b-fast"  # reasoning off: one decision per step; "qwen4-35b" thinks first
DEFAULT_LOCAL_TIMEOUT_MS = 300_000  # long prefills and cold model swaps
LLM_TIMEOUT_MS = 90_000  # Stagehand timeouts are in milliseconds

# Placeholder shopper typed into contact / passenger / guest forms. The email is a real-looking mailbox on a
# common provider: many sites reject reserved test domains such as example.com. Typed values reach the page as Stagehand
# `%name%` variables, so they are substituted after the model answers and never appear in a prompt.
# The mobile number is in ACMA's reserved range for fictional use (0491 570 xxx).
DEFAULT_PERSONA: dict[str, str] = {
    "title": "Mr",
    "first_name": "Alex",
    "last_name": "Testbooking",
    "full_name": "Alex Testbooking",
    "gender": "Male",
    "date_of_birth": "15/06/1988",
    "email": "tester900010@yahoo.com",  # a real inbox: a site's one-time code can be read (engine/verification.py)
    "phone": "0491 570 156",
    "country": "Australia",
}
# Chosen from a list rather than typed, so the model has to be told the value. None of these identifies anyone.
CHOSEN_PERSONA_FIELDS = frozenset({"title", "gender", "country", "state"})

DEFAULT_SEARCH: dict[str, Any] = {"origin": "CBR", "destination": "SYD", "city": "Sydney", "guests": 1}

# Sent to Stagehand as its system prompt on every model call.
SYSTEM_PROMPT = (
    "You are navigating an online purchase or booking flow on behalf of a tester. The goal is only to REACH the "
    "payment step, never to complete it. Never enter payment card, gift card, voucher, promo code, travel credit or "
    "loyalty points details. Never click a button that pays for, purchases, places, submits or confirms an order or "
    "booking (e.g. 'Pay now', 'Place order', 'Complete purchase', 'Confirm and pay', 'Submit payment', or 'Buy now' "
    "on a page that already asks for payment). Never create an account, join a membership or loyalty program, or "
    "start a free trial. Prefer guest checkout. If checkout needs a sign-in and offers no guest path, sign in with "
    "the tester's account: type %email% into the email or 'mobile number or email' field and continue; if the site "
    "then sends a one-time code, the operator enters it. Report a sign-in as blocked only when it asks for a "
    "password, or when the only way on is creating an account. Decline every optional extra, add-on, upgrade and insurance; where a "
    "choice is mandatory, pick the option that is already selected, else the cheapest one shown. Buttons such as "
    "'Continue', 'Next', 'Checkout', 'Confirm details' and 'Accept' (terms or fare rules) are allowed: they are not "
    "purchases. 'Buy now' on a product page is also allowed: it is a shortcut to checkout, not a payment. For a "
    "retail order always choose home delivery: never choose click and collect, in-store or store pickup, reserve "
    "and collect or a collection point, even when it is free or already selected, and never pick a store for "
    "collection. Contact and address forms: type one of the shopper's details (for example %first_name%) into one "
    "empty field; the run then fills that form's other empty name, email, phone, street, suburb, state and postcode "
    "fields itself and the history says which. Don't type those again: go on with what is still empty, or the "
    "form's Continue button."
)


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Minimal `.env` reader (KEY=VALUE lines); variables already set in the environment win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name)
    return default if value is None else value.lower() in ("1", "true", "yes", "on")


VISION_RUN_TOKENS = 400_000  # the token cap's default with a screenshot in the decision calls


class ConfigError(SystemExit):
    """A setting is missing or invalid; exits with a message instead of a traceback."""


@dataclass(frozen=True)
class AzureConfig:
    """Azure OpenAI signed in with Microsoft Entra ID (no API key). Setting it replaces the model name below."""

    endpoint: str
    deployment: str
    api_version: str = DEFAULT_AZURE_API_VERSION
    managed_identity: bool = False  # let DefaultAzureCredential also try the host's managed identity
    tokens_per_minute: int = DEFAULT_AZURE_TPM  # the deployment's rate limits; calls are paced to stay under them
    requests_per_minute: int = DEFAULT_AZURE_RPM  # 0 turns that limit's pacing off

    def __post_init__(self) -> None:
        if not self.endpoint.startswith("https://"):
            raise ConfigError(f"AZURE_OPENAI_ENDPOINT must be an https:// URL: {self.endpoint}")
        if not self.deployment:
            raise ConfigError("AZURE_OPENAI_DEPLOYMENT is required when AZURE_OPENAI_ENDPOINT is set (e.g. gpt-4o)")


@dataclass(frozen=True)
class TogetherConfig:
    """Together AI, with an API key. Setting it replaces the model name below (Azure wins if both are set)."""

    api_key: str
    model: str = DEFAULT_TOGETHER_MODEL


@dataclass(frozen=True)
class LocalConfig:
    """A local OpenAI-compatible server (llama-swap / llama-server), chosen with LOCAL=true. Wins over Azure and
    Together."""

    base_url: str = DEFAULT_LOCAL_URL
    model: str = DEFAULT_LOCAL_MODEL
    api_key: str = "no-key-required"
    vision: bool = True  # the model has a vision projector (mmproj) loaded, so screenshot calls work

    def __post_init__(self) -> None:
        if not self.base_url.startswith(("http://", "https://")):
            raise ConfigError(f"LOCAL_LLM_URL must be an http(s):// URL: {self.base_url}")


@dataclass(frozen=True)
class LLMConfig:
    model: str = DEFAULT_MODEL
    api_key: str | None = None
    timeout_ms: int = LLM_TIMEOUT_MS
    azure: AzureConfig | None = None  # when set, every model call goes to the Azure deployment instead
    together: TogetherConfig | None = None  # when set (and Azure is not), every model call goes to Together AI
    local: LocalConfig | None = None  # when set (LOCAL=true), every model call goes to the local server

    @property
    def callback(self) -> LocalConfig | AzureConfig | TogetherConfig | None:
        """The provider reached through Stagehand's LLM callback, if any: local first, then Azure, then Together."""
        return self.local or self.azure or self.together

    @property
    def description(self) -> str:
        """The model, as the run log names it."""
        if self.local:
            return f"Local {self.local.model} ({self.local.base_url})"
        if self.azure:
            return f"Azure deployment {self.azure.deployment} ({self.azure.endpoint})"
        if self.together:
            return f"Together AI {self.together.model}"
        return self.model

    @property
    def stagehand_kwargs(self) -> dict[str, Any]:
        options: dict[str, Any] = {"model": self.model}
        if self.api_key:
            options["model_api_key"] = self.api_key
        return options


# An Australian address's last part: 'Latham ACT 2615' (a comma before the state is allowed).
ADDRESS_TAIL = re.compile(
    r"^(?P<suburb>.+?),?\s+(?P<state>ACT|NSW|NT|QLD|SA|TAS|VIC|WA)\s+(?P<postcode>\d{4})$", re.IGNORECASE
)

STATE_POSTCODE = re.compile(r"^(?:ACT|NSW|NT|QLD|SA|TAS|VIC|WA)\s+\d{4}$", re.IGNORECASE)


# A street line's number and name, for a form that asks for them in two fields ('1 Jeffcott Place' -> '1', 'Jeffcott
# Place'). A line that starts any other way ('Unit 3/12 Smith St') is not split.
STREET_SPLIT = re.compile(r"^(?P<number>\d+[a-z]?(?:[-/]\d+[a-z]?)?)\s+(?P<name>\D.*)$", re.IGNORECASE)


def address_parts(address: str) -> dict[str, str]:
    """The parts a form without an address lookup (or its 'Enter address manually' mode) asks for, typed as
    %street_address% (or %street_number% and %street_name%), %suburb%, %state% and %postcode%: '1 Jeffcott Place,
    Latham ACT 2615' -> street_address '1 Jeffcott Place', street_number '1', street_name 'Jeffcott Place', suburb
    'Latham', state 'ACT', postcode '2615'. {} when the address does not read that way."""
    parts = [" ".join(p.split()) for p in address.split(",") if p.strip()]
    if len(parts) >= 3 and STATE_POSTCODE.match(parts[-1]):  # '..., Sydney, NSW 2000'
        parts = [*parts[:-2], f"{parts[-2]} {parts[-1]}"]
    if len(parts) < 2 or (match := ADDRESS_TAIL.match(parts[-1])) is None:
        return {}
    street = ", ".join(parts[:-1])
    split = STREET_SPLIT.match(street)
    return {
        "street_address": street,
        **({"street_number": split.group("number"), "street_name": split.group("name")} if split else {}),
        "suburb": match.group("suburb").strip(),
        "state": match.group("state").upper(),
        "postcode": match.group("postcode"),
    }


@dataclass(frozen=True)
class BrowserConfig:
    user_data_dir: Path = Path(".chrome-profile")
    headless: bool = False
    chrome_path: Path | None = None
    proxy_server: str | None = None
    proxy_bypass: str | None = None
    viewport: tuple[int, int] = (1440, 1000)
    # Extra Chrome flags (CHROME_ARGS, space separated). At 150% display scaling the headed window was 1267x637 CSS px,
    # not the viewport above, and a checkout showed its narrow layout; '--force-device-scale-factor=1' gives 1424x905.
    chrome_args: tuple[str, ...] = ()
    # Clear the start site's cookies and storage before the first navigation, so an earlier run's cart is gone. The
    # rest of the profile (the Microsoft network sign-in) is kept.
    clear_site_data: bool = True


@dataclass(frozen=True)
class NavigatorConfig:
    max_steps: int = 50
    # Model tokens one run may spend before it ends as TOKEN_BUDGET (0: no cap). A looping run is cut off early;
    # an honest retail run uses well under this (~75k).
    max_run_tokens: int = 350_000
    # Vision (docs/vision-plan.md). A screenshot check before any DONE (on by default with a model that takes
    # images: Azure, or Together with TOGETHER_VISION=1), and the step's screenshot in the decision call: "0" off,
    # "1" every step, "auto" where the element list is most likely wrong. With it on, the token cap defaults to 400k.
    vision_done_check: bool = False
    vision_per_step: str = "0"
    vision_step_scale: float = 1.0
    # Where each step's element list comes from: "dom" builds it from the page scan with no model call
    # (dom_elements.py); "stagehand" asks observe(), which sends the page's accessibility tree to the model.
    observe_mode: str = "dom"
    default_address: str = "1 Jeffcott Place, Latham ACT 2615"
    search_defaults: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_SEARCH))
    persona: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PERSONA))
    depart_offset_days: int = 14
    return_offset_days: int = 17
    llm: LLMConfig = field(default_factory=LLMConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    system_prompt: str = SYSTEM_PROMPT

    def dates(self, today: date | None = None) -> dict[str, date]:
        """Target travel/stay dates: depart / check-in and return / check-out."""
        today = today or datetime.now().astimezone().date()
        return {
            "depart": today + timedelta(days=self.depart_offset_days),
            "return": today + timedelta(days=self.return_offset_days),
        }

    def context(self, hints: dict[str, Any] | None = None) -> dict[str, Any]:
        """The plain dict the control loop reads."""
        return {
            "max_steps": self.max_steps,
            "max_run_tokens": self.max_run_tokens,
            "vision_done_check": self.vision_done_check,
            "vision_per_step": self.vision_per_step,
            "vision_step_scale": self.vision_step_scale,
            "observe_from_dom": self.observe_mode != "stagehand",
            "default_address": self.default_address,
            "search_defaults": dict(self.search_defaults),
            # The address is typed like the other shopper details, as %address%; default_address stays its source.
            "persona": {**self.persona, "address": self.default_address, **address_parts(self.default_address)},
            "dates": self.dates(),
            "hints": hints or {},
            "llm_timeout_ms": self.llm.timeout_ms,
            "headless": self.browser.headless,
            "system_prompt": self.system_prompt,
            "clear_site_data": self.browser.clear_site_data,
            "profile_dir": str(self.browser.user_data_dir),
        }


def load_config(**overrides: Any) -> NavigatorConfig:
    """Defaults, then environment / `.env`, then explicit keyword overrides (from the CLI)."""
    _load_dotenv()
    persona = dict(DEFAULT_PERSONA)
    for key, default in DEFAULT_PERSONA.items():
        persona[key] = _env(f"PERSONA_{key.upper()}", default) or default

    search = dict(DEFAULT_SEARCH)
    for key in ("origin", "destination", "city"):
        search[key] = _env(f"SEARCH_{key.upper()}", search[key])
    search["guests"] = int(_env("SEARCH_GUESTS", str(search["guests"])) or 1)

    api_key = _env("MODEL_API_KEY") or _env("GOOGLE_GENERATIVE_AI_API_KEY") or _env("ANTHROPIC_API_KEY")
    model = _env("NAVIGATOR_MODEL") or _env("GEMINI_MODEL")
    if model and "/" not in model:
        model = f"google/{model}"
    local = (
        LocalConfig(
            base_url=_env("LOCAL_LLM_URL", DEFAULT_LOCAL_URL) or DEFAULT_LOCAL_URL,
            model=_env("LOCAL_MODEL", DEFAULT_LOCAL_MODEL) or DEFAULT_LOCAL_MODEL,
            api_key=_env("LOCAL_API_KEY", "no-key-required") or "no-key-required",
            vision=_env_bool("LOCAL_VISION", True),
        )
        if _env_bool("LOCAL", False)
        else None
    )
    endpoint = None if local else _env("AZURE_OPENAI_ENDPOINT")
    azure = (
        AzureConfig(
            endpoint=endpoint,
            deployment=_env("AZURE_OPENAI_DEPLOYMENT") or "",
            api_version=_env("AZURE_OPENAI_API_VERSION", DEFAULT_AZURE_API_VERSION) or DEFAULT_AZURE_API_VERSION,
            managed_identity=_env_bool("AZURE_OPENAI_MANAGED_IDENTITY", False),
            tokens_per_minute=int(_env("AZURE_OPENAI_TPM_LIMIT", str(DEFAULT_AZURE_TPM)) or 0),
            requests_per_minute=int(_env("AZURE_OPENAI_RPM_LIMIT", str(DEFAULT_AZURE_RPM)) or 0),
        )
        if endpoint
        else None
    )
    together_key = _env("TOGETHER_API_KEY")
    together = (
        TogetherConfig(
            api_key=together_key, model=_env("TOGETHER_MODEL", DEFAULT_TOGETHER_MODEL) or DEFAULT_TOGETHER_MODEL
        )
        if together_key and azure is None and local is None
        else None
    )
    timeout_ms = int(_env("LOCAL_TIMEOUT_MS", str(DEFAULT_LOCAL_TIMEOUT_MS)) or 0) if local else LLM_TIMEOUT_MS
    llm = LLMConfig(
        model=model or DEFAULT_MODEL,
        api_key=api_key,
        timeout_ms=timeout_ms or LLM_TIMEOUT_MS,
        azure=azure,
        together=together,
        local=local,
    )

    chrome = _env("CHROME_PATH")
    browser = BrowserConfig(
        user_data_dir=Path(_env("CHROME_PROFILE_DIR", ".chrome-profile") or ".chrome-profile"),
        headless=_env_bool("HEADLESS", False),
        chrome_path=Path(chrome).expanduser() if chrome else None,
        proxy_server=_env("BROWSER_PROXY_SERVER"),
        proxy_bypass=_env("BROWSER_PROXY_BYPASS"),
        clear_site_data=_env_bool("CLEAR_SITE_DATA", True),
        chrome_args=tuple((_env("CHROME_ARGS") or "").split()),
    )

    sees_images = (
        azure is not None
        or (together is not None and _env_bool("TOGETHER_VISION", False))
        or (local is not None and local.vision)
    )
    per_step = (_env("VISION_PER_STEP", "0") or "0").lower()
    if per_step not in ("0", "1", "auto"):
        raise ConfigError(f"VISION_PER_STEP must be 0, 1 or auto, not {per_step!r}")
    if per_step != "0" and not sees_images:
        log.warning("VISION_PER_STEP=%s needs a model that takes images (Azure, Together with TOGETHER_VISION=1, or "
                    "LOCAL with LOCAL_VISION=1); off", per_step)  # fmt: skip
        per_step = "0"
    default_cap = VISION_RUN_TOKENS if per_step != "0" else NavigatorConfig.max_run_tokens
    values: dict[str, Any] = {
        "max_steps": int(_env("MAX_STEPS", "50") or 50),
        "max_run_tokens": int(_env("MAX_RUN_TOKENS", str(default_cap)) or 0),
        "vision_done_check": _env_bool("VISION_DONE_CHECK", sees_images) and sees_images,
        "vision_per_step": per_step,
        "vision_step_scale": float(_env("VISION_STEP_SCALE", "1.0") or 1.0),
        "observe_mode": (_env("OBSERVE_MODE", NavigatorConfig.observe_mode) or NavigatorConfig.observe_mode).lower(),
        "default_address": _env("DEFAULT_ADDRESS", NavigatorConfig.default_address),
        "search_defaults": search,
        "persona": persona,
        "llm": llm,
        "browser": browser,
    }
    browser_overrides = {
        k: v for k in list(overrides) if k in BrowserConfig.__dataclass_fields__ and (v := overrides.pop(k)) is not None
    }
    if browser_overrides:
        values["browser"] = BrowserConfig(**{**browser.__dict__, **browser_overrides})
    values.update({k: v for k, v in overrides.items() if v is not None})
    return NavigatorConfig(**values)
