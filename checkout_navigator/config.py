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

DEFAULT_MODEL = "google/gemini-4-neon"
DEFAULT_AZURE_API_VERSION = "2024-12-01-preview"
DEFAULT_AZURE_TPM = 150_000  # the deployment's rate limit (tokens per minute)
DEFAULT_AZURE_RPM = 900  # the deployment's rate limit (requests per minute)
DEFAULT_LOCAL_URL = "http://127.0.0.1:9292/v1"  # llama-swap's listener (not the llama-server port behind it)
DEFAULT_LOCAL_MODEL = "moe-30b-fast"  # a small MoE model (~30B params), reasoning off: one decision per step
DEFAULT_LOCAL_TIMEOUT_MS = 300_000  # long prefills and cold model swaps
DEFAULT_GOVAI_MODEL = "gpt-5.2"
DEFAULT_GOVAI_ROUTE = "/azure-openai/onshore/reserved/v1/responses"
DEFAULT_GOVAI_TIMEZONE = "Australia/Sydney"  # the clock the onshore reserved route's 7pm-7am window runs on
LLM_PROVIDERS = ("local", "azure", "govai", "together", "stagehand")
# The hybrid set-up's strong (escalation) model: any callback provider, or any OpenAI-compatible endpoint ("openai":
# OpenAI itself, Gemini's OpenAI-compatible endpoint, a vLLM server...).
STRONG_PROVIDERS = ("azure", "govai", "together", "openai", "local")
DEFAULT_STRONG_URL = "https://api.openai.com/v1"
HYBRID_STAGEHAND_TIERS = ("strong", "fast")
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
    """Together AI, with an API key and a model ID. Setting it replaces the model name below (Azure wins if both are
    set)."""

    api_key: str
    model: str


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
class GovAIConfig:
    """The GovAI AI brokerage's Responses API, with an API key. Setting it replaces the model name below.

    The onshore reserved route only answers our organisation from 7pm to 7am (`timezone`); outside that window it
    returns 403 OrgAccessRestricted.
    """

    api_key: str
    base_url: str
    model: str = DEFAULT_GOVAI_MODEL
    route: str = DEFAULT_GOVAI_ROUTE
    reasoning_effort: str | None = None  # sent as reasoning.effort when set; temperature is then left out
    timezone: str = DEFAULT_GOVAI_TIMEZONE
    tokens_per_minute: int = 0  # the brokerage's rate limits, if known; 0 is not paced
    requests_per_minute: int = 0

    def __post_init__(self) -> None:
        if not self.base_url.startswith(("https://", "http://")):
            raise ConfigError(f"GOVAI_BASE_URL must be an http(s):// URL, not {self.base_url!r}")
        if not self.route.startswith("/"):
            raise ConfigError(f"GOVAI_ROUTE must start with '/': {self.route!r}")

    @property
    def url(self) -> str:
        return f"{self.base_url.rstrip('/')}{self.route}"


ProviderConfig = LocalConfig | AzureConfig | GovAIConfig | TogetherConfig


def provider_kind(provider: ProviderConfig) -> str:
    """'local', 'azure', 'govai' or 'together', by the config's type."""
    kinds: dict[type, str] = {LocalConfig: "local", AzureConfig: "azure", GovAIConfig: "govai", TogetherConfig: "together"}
    return kinds[type(provider)]


def describe_provider(provider: ProviderConfig) -> str:
    """One provider, as the run log names it."""
    if isinstance(provider, LocalConfig):
        return f"Local {provider.model} ({provider.base_url})"
    if isinstance(provider, AzureConfig):
        return f"Azure deployment {provider.deployment} ({provider.endpoint})"
    if isinstance(provider, GovAIConfig):
        return f"GovAI {provider.model} ({provider.url})"
    return f"Together AI {provider.model}"


@dataclass(frozen=True)
class HybridConfig:
    """Two tiers: the primary provider (LLMConfig.callback) is the fast, cheap model that makes the routine decisions;
    `strong` is the big model for the calls that decide a run: the screenshot payment check, decisions on a stuck,
    refused or over-budget step, a second opinion before a BLOCKED, and Stagehand's own observe() / act() calls."""

    strong: ProviderConfig
    strong_vision: bool = True
    fast_vision: bool = True
    escalate: bool = True  # HYBRID_ESCALATE: decisions on hard steps go to the strong model
    escalation_image: bool = True  # HYBRID_ESCALATION_IMAGE: an escalated decision gets the step's screenshot
    stagehand_tier: str = "strong"  # HYBRID_STAGEHAND: who answers Stagehand's observe() / act() / extract()

    def __post_init__(self) -> None:
        if self.stagehand_tier not in HYBRID_STAGEHAND_TIERS:
            raise ConfigError(f"HYBRID_STAGEHAND must be one of {', '.join(HYBRID_STAGEHAND_TIERS)}")


@dataclass(frozen=True)
class LLMConfig:
    model: str = DEFAULT_MODEL
    api_key: str | None = None
    timeout_ms: int = LLM_TIMEOUT_MS
    azure: AzureConfig | None = None  # when set, every model call goes to the Azure deployment instead
    together: TogetherConfig | None = None  # when set (and Azure is not), every model call goes to Together AI
    local: LocalConfig | None = None  # when set (LOCAL=true), every model call goes to the local server
    govai: GovAIConfig | None = None  # when set, every model call goes to the GovAI brokerage
    hybrid: HybridConfig | None = None  # when set (STRONG_LLM_PROVIDER), the callback is the fast tier of two

    @property
    def callback(self) -> LocalConfig | AzureConfig | GovAIConfig | TogetherConfig | None:
        """The provider reached through Stagehand's LLM callback, if any (load_config sets at most one). With a hybrid
        set-up, the fast tier."""
        return self.local or self.azure or self.govai or self.together

    @property
    def description(self) -> str:
        """The model, as the run log names it."""
        primary = describe_provider(self.callback) if self.callback is not None else self.model
        if self.hybrid is not None:
            return f"Hybrid: fast {primary} + strong {describe_provider(self.hybrid.strong)}"
        return primary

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


def _local_config() -> LocalConfig | None:
    if not _env_bool("LOCAL", False):
        return None
    return LocalConfig(
        base_url=_env("LOCAL_LLM_URL", DEFAULT_LOCAL_URL) or DEFAULT_LOCAL_URL,
        model=_env("LOCAL_MODEL", DEFAULT_LOCAL_MODEL) or DEFAULT_LOCAL_MODEL,
        api_key=_env("LOCAL_API_KEY", "no-key-required") or "no-key-required",
        vision=_env_bool("LOCAL_VISION", True),
    )


def _azure_config() -> AzureConfig | None:
    endpoint = _env("AZURE_OPENAI_ENDPOINT")
    if not endpoint:
        return None
    return AzureConfig(
        endpoint=endpoint,
        deployment=_env("AZURE_OPENAI_DEPLOYMENT") or "",
        api_version=_env("AZURE_OPENAI_API_VERSION", DEFAULT_AZURE_API_VERSION) or DEFAULT_AZURE_API_VERSION,
        managed_identity=_env_bool("AZURE_OPENAI_MANAGED_IDENTITY", False),
        tokens_per_minute=int(_env("AZURE_OPENAI_TPM_LIMIT", str(DEFAULT_AZURE_TPM)) or 0),
        requests_per_minute=int(_env("AZURE_OPENAI_RPM_LIMIT", str(DEFAULT_AZURE_RPM)) or 0),
    )


def _govai_config() -> GovAIConfig | None:
    api_key = _env("GOVAI_API_KEY")
    if not api_key or api_key == "your-api-key-here":
        return None
    base_url = _env("GOVAI_BASE_URL")
    if not base_url:
        raise ConfigError("GOVAI_BASE_URL is required when GOVAI_API_KEY is set")
    effort = (_env("GOVAI_REASONING_EFFORT") or "").lower() or None
    return GovAIConfig(
        api_key=api_key,
        base_url=base_url,
        model=_env("GOVAI_MODEL", DEFAULT_GOVAI_MODEL) or DEFAULT_GOVAI_MODEL,
        route=_env("GOVAI_ROUTE", DEFAULT_GOVAI_ROUTE) or DEFAULT_GOVAI_ROUTE,
        reasoning_effort=effort,
        timezone=_env("GOVAI_TIMEZONE", DEFAULT_GOVAI_TIMEZONE) or DEFAULT_GOVAI_TIMEZONE,
        tokens_per_minute=int(_env("GOVAI_TPM_LIMIT", "0") or 0),
        requests_per_minute=int(_env("GOVAI_RPM_LIMIT", "0") or 0),
    )


def _together_config() -> TogetherConfig | None:
    api_key = _env("TOGETHER_API_KEY")
    if not api_key:
        return None
    model = _env("TOGETHER_MODEL")
    if not model:
        raise ConfigError("TOGETHER_MODEL is required when TOGETHER_API_KEY is set (a Together model ID)")
    return TogetherConfig(api_key=api_key, model=model)


def _strong_config(primary: dict[str, Any]) -> HybridConfig | None:
    """The hybrid set-up from STRONG_LLM_PROVIDER, or None without it.

    `azure`, `govai`, `together` and `local` reuse that provider's own settings; `openai` is any OpenAI-compatible
    endpoint: STRONG_LLM_URL (default OpenAI's), STRONG_LLM_MODEL (required) and STRONG_LLM_API_KEY. Gemini's is
    https://generativelanguage.googleapis.com/v1beta/openai/ with a Gemini API key.
    """
    kind = (_env("STRONG_LLM_PROVIDER") or "").lower()
    if not kind or kind in ("0", "off", "none", "false"):
        return None
    if kind not in STRONG_PROVIDERS:
        raise ConfigError(f"STRONG_LLM_PROVIDER must be one of {', '.join(STRONG_PROVIDERS)}, not {kind!r}")
    if not primary:
        raise ConfigError(
            "STRONG_LLM_PROVIDER needs a fast model reached through the LLM callback too (LOCAL=true, Azure, GovAI or "
            "Together): Stagehand's own model cannot be the fast tier"
        )
    (primary_kind, fast), = primary.items()
    strong: ProviderConfig | None
    if kind == "openai":
        model = _env("STRONG_LLM_MODEL")
        if not model:
            raise ConfigError("STRONG_LLM_PROVIDER=openai needs STRONG_LLM_MODEL (e.g. gemini-4-neon or gpt-4o)")
        base_url = _env("STRONG_LLM_URL", DEFAULT_STRONG_URL) or DEFAULT_STRONG_URL
        gemini_key = (
            _env("GOOGLE_GENERATIVE_AI_API_KEY") or _env("GEMINI_API_KEY")
            if "generativelanguage.googleapis.com" in base_url
            else None
        )
        strong = LocalConfig(
            base_url=base_url,
            model=model,
            api_key=_env("STRONG_LLM_API_KEY") or gemini_key or _env("OPENAI_API_KEY") or "no-key-required",
            vision=_env_bool("STRONG_LLM_VISION", True),
        )
    else:
        if kind == primary_kind:
            raise ConfigError(f"STRONG_LLM_PROVIDER={kind} is already the fast model; choose another provider")
        builders = {"local": _local_config_forced, "azure": _azure_config, "govai": _govai_config,
                    "together": _together_config}  # fmt: skip
        strong = builders[kind]()
        if strong is None:
            needs = {"local": "LOCAL_LLM_URL / LOCAL_MODEL", "azure": "AZURE_OPENAI_ENDPOINT",
                     "govai": "GOVAI_API_KEY", "together": "TOGETHER_API_KEY"}  # fmt: skip
            raise ConfigError(f"STRONG_LLM_PROVIDER={kind} needs {needs[kind]}")
    stagehand_tier = (_env("HYBRID_STAGEHAND", "strong") or "strong").lower()
    return HybridConfig(
        strong=strong,
        strong_vision=provider_sees_images(strong),
        fast_vision=provider_sees_images(fast),
        escalate=_env_bool("HYBRID_ESCALATE", True),
        escalation_image=_env_bool("HYBRID_ESCALATION_IMAGE", True),
        stagehand_tier=stagehand_tier,
    )


def _local_config_forced() -> LocalConfig:
    """The local server's settings whatever LOCAL says (the strong tier names it with STRONG_LLM_PROVIDER=local)."""
    return LocalConfig(
        base_url=_env("LOCAL_LLM_URL", DEFAULT_LOCAL_URL) or DEFAULT_LOCAL_URL,
        model=_env("LOCAL_MODEL", DEFAULT_LOCAL_MODEL) or DEFAULT_LOCAL_MODEL,
        api_key=_env("LOCAL_API_KEY", "no-key-required") or "no-key-required",
        vision=_env_bool("LOCAL_VISION", True),
    )


def provider_sees_images(provider: ProviderConfig | None) -> bool:
    """Whether the provider's model takes screenshots: Azure and GovAI do; Together only with TOGETHER_VISION=1; a
    local / OpenAI-compatible one as its `vision` setting says."""
    if provider is None:
        return False
    if isinstance(provider, LocalConfig):
        return provider.vision
    if isinstance(provider, TogetherConfig):
        return _env_bool("TOGETHER_VISION", False)
    return True


def _callback_provider() -> dict[str, Any]:
    """The one callback provider to use, as LLMConfig keyword arguments ({} for Stagehand's own model).

    LLM_PROVIDER (local, azure, govai, together or stagehand) picks one explicitly; its settings must then be present
    (local: LOCAL=true). Without it, the first one configured wins: local (LOCAL=true), Azure, GovAI, then Together.
    """
    builders = {
        "local": _local_config,
        "azure": _azure_config,
        "govai": _govai_config,
        "together": _together_config,
    }
    chosen = (_env("LLM_PROVIDER") or "").lower()
    if chosen and chosen not in LLM_PROVIDERS:
        raise ConfigError(f"LLM_PROVIDER must be one of {', '.join(LLM_PROVIDERS)}, not {chosen!r}")
    if chosen == "stagehand":
        return {}
    if chosen:
        provider = builders[chosen]()
        if provider is None:
            needs = {
                "local": "LOCAL=true",
                "azure": "AZURE_OPENAI_ENDPOINT",
                "govai": "GOVAI_API_KEY",
                "together": "TOGETHER_API_KEY",
            }
            raise ConfigError(f"LLM_PROVIDER={chosen} needs {needs[chosen]}")
        return {chosen: provider}
    for name, build in builders.items():
        if (provider := build()) is not None:
            return {name: provider}
    return {}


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
    provider = _callback_provider()
    hybrid = _strong_config(provider)
    timeout_ms = LLM_TIMEOUT_MS
    if "local" in provider or (hybrid is not None and isinstance(hybrid.strong, LocalConfig)):
        timeout_ms = int(_env("LOCAL_TIMEOUT_MS", str(DEFAULT_LOCAL_TIMEOUT_MS)) or 0) or LLM_TIMEOUT_MS
    llm = LLMConfig(model=model or DEFAULT_MODEL, api_key=api_key, timeout_ms=timeout_ms, hybrid=hybrid, **provider)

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

    # With a hybrid set-up, screenshot calls go to whichever tier takes images (hybrid_llm.HybridLLM routes them).
    sees_images = provider_sees_images(llm.callback) or (hybrid is not None and hybrid.strong_vision)
    per_step = (_env("VISION_PER_STEP", "0") or "0").lower()
    if per_step not in ("0", "1", "auto"):
        raise ConfigError(f"VISION_PER_STEP must be 0, 1 or auto, not {per_step!r}")
    if per_step != "0" and not sees_images:
        log.warning("VISION_PER_STEP=%s needs a model that takes images (Azure, GovAI, Together with TOGETHER_VISION=1, "
                    "or LOCAL with LOCAL_VISION=1); off", per_step)  # fmt: skip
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
