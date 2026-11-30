"""Runtime configuration loader (DV-020).

Reads ``contracts/config.yaml`` (or the file named by ``DV_CONFIG_PATH``), substitutes
``${VAR}`` placeholders from the environment, and validates the result against strict
models that mirror the contract. Any problem raises :class:`ConfigError` whose message
lists every bad key path, so a bad config fails startup with one readable message.

Secrets never pass through this module: the config names the environment variables that
hold them (``*_env`` keys) and only those names are validated, never the values.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

CONFIG_PATH_ENV = "DV_CONFIG_PATH"
DEFAULT_CONFIG_PATH = Path("config.yaml")

_PLACEHOLDER = re.compile(r"\$\{([^}]*)\}")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


class ConfigError(Exception):
    """The configuration file is missing, unreadable, or invalid."""

    def __init__(self, source: str, problems: list[str]) -> None:
        self.source = source
        self.problems = problems
        lines = "\n".join(f"  - {problem}" for problem in problems)
        super().__init__(f"Invalid configuration in {source}:\n{lines}")


# ---------------------------------------------------------------------------
# Models: one per top-level section of contracts/config.yaml.
# ---------------------------------------------------------------------------

NonEmptyStr = Annotated[str, StringConstraints(min_length=1)]
UrlPath = Annotated[str, StringConstraints(pattern=r"^/[^\s]*[^/\s]$")]
HttpUrl = Annotated[str, StringConstraints(pattern=r"^https?://[^\s/]+(/[^\s]*)?$")]
EnvName = Annotated[str, StringConstraints(pattern=rf"^{_ENV_NAME.pattern}$")]
PosInt = Annotated[int, Field(gt=0)]
NonNegInt = Annotated[int, Field(ge=0)]
PosFloat = Annotated[float, Field(gt=0)]
Ratio = Annotated[float, Field(ge=0, le=1)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class AppConfig(_Section):
    public_base_url: HttpUrl
    base_path: UrlPath
    api_base_path: UrlPath
    owner_demo_path: UrlPath

    @model_validator(mode="after")
    def _paths_under_base(self) -> AppConfig:
        for name in ("api_base_path", "owner_demo_path"):
            if not getattr(self, name).startswith(self.base_path + "/"):
                raise ValueError(f"{name} must sit under base_path {self.base_path!r}")
        return self


class MaxOutputTokens(_Section):
    classifier: PosInt
    adversary: PosInt


class TokenPrices(_Section):
    input: PosFloat
    output: PosFloat


class LlmConfig(_Section):
    classifier_model: NonEmptyStr
    adversary_model: NonEmptyStr
    max_output_tokens: MaxOutputTokens
    timeout_seconds: PosFloat
    retries: NonNegInt
    prices_usd_per_mtok: dict[NonEmptyStr, TokenPrices]

    @model_validator(mode="after")
    def _models_have_prices(self) -> LlmConfig:
        # Model IDs come from the environment, so the message names the keys, not the values.
        unpriced = [
            name
            for name in ("classifier_model", "adversary_model")
            if getattr(self, name) not in self.prices_usd_per_mtok
        ]
        if unpriced:
            raise ValueError(f"no prices_usd_per_mtok entry for {', '.join(unpriced)}")
        return self


class CandidatesConfig(_Section):
    mode: Literal["recall", "all_active"]
    k: PosInt
    recall_timeout_seconds: PosFloat
    fallback: Literal["all_active"]
    max_all_active: PosInt


class ClassifierConfig(_Section):
    max_message_chars: PosInt
    floor: Ratio
    auto_apply: Ratio
    review_all: bool
    candidates: CandidatesConfig

    @model_validator(mode="after")
    def _floor_below_auto_apply(self) -> ClassifierConfig:
        if self.floor > self.auto_apply:
            raise ValueError(
                f"floor ({self.floor}) must not be greater than auto_apply ({self.auto_apply})"
            )
        return self


class ReviewConfig(_Section):
    ghost_ttl_seconds: PosInt
    max_pending_ghosts_per_sandbox: PosInt
    expire_sweep_seconds: PosInt


class AdversaryConfig(_Section):
    enabled: bool
    max_chars: PosInt
    per_ghost: PosInt


class RetainConfig(_Section):
    extraction_mode: Literal["verbatim", "concise"]
    async_: bool = Field(alias="async")


class ConsolidationConfig(_Section):
    poll_interval_seconds: PosFloat
    give_up_seconds: PosFloat
    trigger_after_retain: bool


class CloneConfig(_Section):
    include_data: bool
    include_bank_config: bool
    include_history: bool
    warm_pool_size: NonNegInt


class HindsightConfig(_Section):
    base_url: HttpUrl
    bank_prefix: NonEmptyStr
    timeout_seconds: PosFloat
    retries: NonNegInt
    retain: RetainConfig
    consolidation: ConsolidationConfig
    clone: CloneConfig


class SandboxConfig(_Section):
    idle_ttl_seconds: PosInt
    max_active_visitor_sandboxes: PosInt
    provision_timeout_seconds: PosFloat
    sweep_seconds: PosInt


class SessionsConfig(_Section):
    cookie_name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_\-]+$")]
    cookie_path: UrlPath
    cookie_ttl_seconds: PosInt
    new_sessions_per_ip_per_hour: PosInt


class RateLimitsConfig(_Section):
    messages_per_session_per_minute: PosInt
    messages_per_session_per_hour: PosInt
    review_actions_per_session_per_minute: PosInt


class BudgetConfig(_Section):
    per_session_usd: PosFloat
    near_cap_ratio: Ratio
    global_daily_usd: PosFloat
    count_failed_attempts: bool


class EventsConfig(_Section):
    stream_maxlen: PosInt
    outbox_sweep_seconds: PosFloat
    sse_heartbeat_seconds: PosFloat


class SlackConfig(_Section):
    enabled: bool
    channel_id: NonEmptyStr
    signing_secret_env: EnvName
    bot_token_env: EnvName
    timestamp_tolerance_seconds: PosInt
    owner_demo_sandbox: NonEmptyStr
    review_all: bool


class MonitoringConfig(_Section):
    synthetic_interval_seconds: PosInt
    synthetic_message: NonEmptyStr
    failures_before_alert: PosInt
    failures_before_resting: PosInt
    counted_in_budget: bool


class SeedConfig(_Section):
    path: NonEmptyStr
    seed_bank_id: NonEmptyStr


class Config(_Section):
    app: AppConfig
    llm: LlmConfig
    classifier: ClassifierConfig
    review: ReviewConfig
    adversary: AdversaryConfig
    hindsight: HindsightConfig
    sandbox: SandboxConfig
    sessions: SessionsConfig
    rate_limits: RateLimitsConfig
    budget: BudgetConfig
    events: EventsConfig
    slack: SlackConfig
    monitoring: MonitoringConfig
    seed: SeedConfig

    @model_validator(mode="after")
    def _cross_section(self) -> Config:
        if self.sessions.cookie_path != self.app.base_path:
            raise ValueError(
                f"sessions.cookie_path ({self.sessions.cookie_path!r}) must equal "
                f"app.base_path ({self.app.base_path!r})"
            )
        if not self.seed.seed_bank_id.startswith(self.hindsight.bank_prefix):
            raise ValueError(
                f"seed.seed_bank_id ({self.seed.seed_bank_id!r}) must start with "
                f"hindsight.bank_prefix ({self.hindsight.bank_prefix!r})"
            )
        return self


# ---------------------------------------------------------------------------
# Loading.
# ---------------------------------------------------------------------------


def substitute_env(
    data: object,
    env: Mapping[str, str],
    problems: list[str],
    substituted: set[str],
    path: str = "",
) -> object:
    """Replace ``${VAR}`` in every string value.

    Unset or malformed names are appended to ``problems``; the key path of every value that
    took text from the environment is added to ``substituted`` so errors never echo it.
    """
    if isinstance(data, dict):
        return {
            key: substitute_env(
                value, env, problems, substituted, f"{path}.{key}" if path else str(key)
            )
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [
            substitute_env(item, env, problems, substituted, f"{path}[{i}]")
            for i, item in enumerate(data)
        ]
    if not isinstance(data, str) or not _PLACEHOLDER.search(data):
        return data
    substituted.add(path)

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if not _ENV_NAME.fullmatch(name):
            problems.append(f"{path}: invalid environment variable name ${{{name}}}")
            return ""
        value = env.get(name, "")
        if value == "":
            problems.append(f"{path}: environment variable {name} is not set")
        return value

    return _PLACEHOLDER.sub(replace, data)


def _format_validation_error(
    error: ValidationError, substituted: set[str], already_reported: set[str]
) -> list[str]:
    problems = []
    for item in error.errors():
        loc = ".".join(str(part) for part in item["loc"]) or "(top level)"
        if loc in already_reported:
            continue
        message = item["msg"].removeprefix("Value error, ")
        value = item.get("input")
        if item["type"] == "missing":
            problems.append(f"{loc}: required key is missing")
        elif item["type"] == "extra_forbidden":
            problems.append(f"{loc}: unknown key")
        elif loc.endswith("_env"):
            # Whatever sits here may be a pasted secret, so it must not reach the logs.
            problems.append(f"{loc}: must be the name of an environment variable (value not shown)")
        elif loc in substituted:
            problems.append(f"{loc}: {message} (value comes from the environment)")
        elif isinstance(value, dict | list):
            problems.append(f"{loc}: {message}")
        else:
            problems.append(f"{loc}: {message} (got {value!r})")
    return problems


def parse_config(text: str, env: Mapping[str, str], source: str = "<string>") -> Config:
    """Parse YAML text, substitute the environment, and validate. Raises ConfigError."""
    try:
        raw = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: e.g. an impossible date
        raise ConfigError(source, [f"not valid YAML: {exc}"]) from None
    if not isinstance(raw, dict):
        raise ConfigError(source, ["top level must be a mapping of sections"])

    problems: list[str] = []
    substituted: set[str] = set()
    data = substitute_env(raw, env, problems, substituted)
    try:
        config = Config.model_validate(data)
    except ValidationError as exc:
        reported = {problem.split(": ", 1)[0] for problem in problems}
        problems.extend(_format_validation_error(exc, substituted, reported))
    if problems:
        raise ConfigError(source, problems)
    return config


def config_path(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get(CONFIG_PATH_ENV) or DEFAULT_CONFIG_PATH)


def load_config(path: Path | None = None, env: Mapping[str, str] | None = None) -> Config:
    """Load and validate the config file. Defaults: ``$DV_CONFIG_PATH`` and ``os.environ``."""
    env = os.environ if env is None else env
    path = config_path(env) if path is None else path
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(str(path), [f"cannot read file: {exc.strerror}"]) from None
    except UnicodeDecodeError:
        raise ConfigError(str(path), ["file is not valid UTF-8"]) from None
    return parse_config(text, env, source=str(path))
