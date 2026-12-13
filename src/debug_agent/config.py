"""Configuration for Debug Agent."""

from __future__ import annotations

import os
import re
from dataclasses import InitVar, dataclass, field

_TRUE_VALUES = {"1", "t", "true", "yes", "on"}
_FALSE_VALUES = {"0", "f", "false", "no", "off"}

# Flight recorder cadence (DEBUG_AGENT_METRICS_INTERVAL_SECONDS): 0 disables sampling,
# anything else outside 1..3600 falls back to the default.
DEFAULT_METRICS_INTERVAL_SECONDS = 10
MAX_METRICS_INTERVAL_SECONDS = 3600
METRICS_INTERVAL_ENV = "DEBUG_AGENT_METRICS_INTERVAL_SECONDS"
TRUSTED_PROXIES_ENV = "DEBUG_AGENT_TRUSTED_PROXIES"
TOOL_TIMEOUT_ENV = "DEBUG_AGENT_TOOL_TIMEOUT_SECONDS"
DEFAULT_TOOL_TIMEOUT_SECONDS = 30
TOOL_RESULT_MAX_CHARS_ENV = "DEBUG_AGENT_TOOL_RESULT_MAX_CHARS"
DEFAULT_TOOL_RESULT_MAX_CHARS = 12000
MIN_TOOL_RESULT_MAX_CHARS = 1000
MAX_TOOL_RESULT_MAX_CHARS = 100000
# The budget is an integer only when it is exactly an optional sign and ASCII digits
# (shared M6 ruling): no trimming, no underscores, no non-ASCII digits.
_INTEGER_RE = re.compile(r"[+-]?[0-9]+")


def normalize_metrics_interval(seconds: int) -> int:
    """Map a configured sampling interval onto a sane value.

    ``0`` disables sampling (both flight-recorder tools then answer with an error
    naming the variable); negative values and anything above 3600 fall back to
    the default. Same contract as go-debug-agent's normalizeMetricsInterval.
    """
    if seconds == 0:
        return 0
    if seconds < 0 or seconds > MAX_METRICS_INTERVAL_SECONDS:
        return DEFAULT_METRICS_INTERVAL_SECONDS
    return seconds


def metrics_interval_from_env() -> int:
    """The normalised sampling interval from ``DEBUG_AGENT_METRICS_INTERVAL_SECONDS``.

    Unset, malformed or out-of-range values fall back to the default; ``0`` is
    honoured (sampling disabled).
    """
    raw = os.getenv(METRICS_INTERVAL_ENV)
    if not raw:
        return DEFAULT_METRICS_INTERVAL_SECONDS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_METRICS_INTERVAL_SECONDS
    return normalize_metrics_interval(value)


def tool_timeout_from_env() -> int:
    """Read ``DEBUG_AGENT_TOOL_TIMEOUT_SECONDS``; unset, invalid, or <= 0 -> 30."""
    raw = os.getenv(TOOL_TIMEOUT_ENV)
    if not raw:
        return DEFAULT_TOOL_TIMEOUT_SECONDS
    try:
        value = int(raw.strip())
    except ValueError:
        return DEFAULT_TOOL_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TOOL_TIMEOUT_SECONDS


def tool_result_max_chars_from_env() -> int:
    """Read ``DEBUG_AGENT_TOOL_RESULT_MAX_CHARS``, clamped to 1000..100000.

    Unset, empty, or anything but ``[+-]?[0-9]+`` (never trimmed) -> 12000;
    an integer below 1000 -> 1000, above 100000 -> 100000.
    """
    raw = os.getenv(TOOL_RESULT_MAX_CHARS_ENV)
    if raw is None or not _INTEGER_RE.fullmatch(raw):
        return DEFAULT_TOOL_RESULT_MAX_CHARS
    value = int(raw)
    if value < MIN_TOOL_RESULT_MAX_CHARS:
        return MIN_TOOL_RESULT_MAX_CHARS
    if value > MAX_TOOL_RESULT_MAX_CHARS:
        return MAX_TOOL_RESULT_MAX_CHARS
    return value


def _env_int(key: str, default: int) -> int:
    """Read an integer env var; unset, malformed or negative values fall back to the default."""
    raw = os.getenv(key)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _env_bool(key: str, default: bool) -> bool:
    """Read a boolean env var; unset or unrecognised values fall back to the default."""
    raw = os.getenv(key)
    if not raw:
        return default
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    return default


def _install_secret_accessor(cls, doc: str):
    """Make ``cls.api_key`` both an init parameter and a read/write attribute.

    The key is declared as an ``InitVar`` so it is not a dataclass field (it is
    excluded from ``dataclasses.asdict`` and ``repr``) and is stored as
    ``_api_key`` by ``__post_init__``. dataclasses resets the class attribute of
    an InitVar to its default while it processes the class, so the accessor
    cannot live inside the class body and is installed afterwards.
    """

    def _get(self) -> str:
        return self._api_key

    def _set(self, value):
        self._api_key = value or ""

    setattr(cls, "api_key", property(_get, _set, doc=doc))


@dataclass
class LLMConfig:
    """LLM provider settings. ``api_key`` is init-only and never serialised (see AgentConfig)."""

    base_url: str = "https://open.bigmodel.cn/api/coding/paas/v4"
    # LLM secret. Init-only (InitVar), stored as ``_api_key``: not a dataclass
    # field, so excluded from dataclasses.asdict and repr. Accessor installed below.
    api_key: InitVar[str] = ""
    model: str = "glm-5.2"
    temperature: float = 0.3
    max_tokens: int = 4096
    max_tool_rounds: int = 25
    timeout_seconds: int = 120
    max_retries: int = 3
    retry_base_delay_ms: int = 1000
    retry_max_delay_ms: int = 30000
    context_window_tokens: int = 100000

    def __post_init__(self, api_key: str):
        self._api_key = api_key or ""


@dataclass
class AgentConfig:
    """All configuration for the debug agent (agent-level hardening + LLM settings).

    ``api_key`` is an init-only value: it can be passed to the constructor (or
    ``dataclasses.replace``) but is stored as ``_api_key`` so that neither ``repr``
    nor ``dataclasses.asdict`` ever serialises the secret.
    """

    # false -> every agent endpoint answers 404 (nothing is mounted).
    enabled: bool = True
    base_path: str = "/agent"

    # When non-empty, the UI page and ALL /api/* require the key. Empty = no auth.
    # InitVar, stored as ``_api_key``: neither a dataclass field (so excluded
    # from dataclasses.asdict) nor part of repr. Accessor installed below.
    api_key: InitVar[str] = ""

    # Access-Control-Allow-Origin. With api_key set, "*" emits no CORS headers.
    cors_origin: str = "*"

    # In-memory session table cap (LRU eviction; 0 = unlimited) and idle TTL in
    # seconds after which a session starts with fresh history (0 = never).
    max_sessions: int = 200
    session_ttl_seconds: int = 3600

    # Stored messages per session; oldest whole rounds dropped (0 = unlimited).
    max_history_messages: int = 100

    # POST body size limit in bytes (413 beyond; 0 = unlimited).
    max_body_bytes: int = 1048576

    # POST /api/chat requests per client IP per minute (0 = unlimited).
    rate_limit_per_minute: int = 60

    # Seconds between flight-recorder samples (0 = sampling disabled; other
    # values outside 1..3600 fall back to 10). 720 samples are kept.
    metrics_interval_seconds: int = DEFAULT_METRICS_INTERVAL_SECONDS

    # Opt in to tools with side effects (trigger_gc, set_log_level, clear_cache
    # and non-GET/HEAD/OPTIONS requests through test_endpoint). Off by default:
    # troubleshooting is read-only.
    allow_mutating_tools: bool = False

    # Opt in to switching the agent on and off while the process runs
    # (DEBUG_AGENT_RUNTIME_TOGGLE): set_enabled() or a switch file can then close
    # the process-wide gate. Without the opt-in the switch is inert and the
    # agent behaves exactly as before; DEBUG_AGENT_ENABLED=false stays a hard-off.
    runtime_toggle: bool = False

    # Switch file (DEBUG_AGENT_ENABLED_FILE) polled once a second while
    # runtime_toggle is on: content true/false, 1/0, yes/no, on/off,
    # enabled/disabled. It decides the initial state too. Empty = no file polling.
    enabled_file: str = ""

    # Comma-separated extra trusted reverse proxy IPs or CIDRs
    # (DEBUG_AGENT_TRUSTED_PROXIES). Loopback and RFC 1918/ULA/link-local peers
    # are trusted by default; public reverse proxies must be listed here.
    trusted_proxies: str = ""

    # Per-tool timeout backstop in seconds (DEBUG_AGENT_TOOL_TIMEOUT_SECONDS).
    # Individual tools may declare their own override (e.g. 120s for heap snapshots).
    tool_timeout_seconds: int = DEFAULT_TOOL_TIMEOUT_SECONDS

    # Character budget for the final string of a tool result, measured after
    # redaction (DEBUG_AGENT_TOOL_RESULT_MAX_CHARS, clamped to 1000..100000).
    # Results within budget are returned unchanged; larger ones are trimmed by shape.
    tool_result_max_chars: int = DEFAULT_TOOL_RESULT_MAX_CHARS

    llm: LLMConfig = field(default_factory=LLMConfig)

    def __post_init__(self, api_key: str):
        self._api_key = api_key or ""

    @classmethod
    def from_env(cls) -> AgentConfig:
        return cls(
            enabled=_env_bool("DEBUG_AGENT_ENABLED", True),
            base_path=os.getenv("DEBUG_AGENT_BASE_PATH", "/agent"),
            api_key=os.getenv("DEBUG_AGENT_API_KEY", ""),
            cors_origin=os.getenv("DEBUG_AGENT_CORS_ORIGIN", "*"),
            max_sessions=_env_int("DEBUG_AGENT_MAX_SESSIONS", 200),
            session_ttl_seconds=_env_int("DEBUG_AGENT_SESSION_TTL_SECONDS", 3600),
            max_history_messages=_env_int("DEBUG_AGENT_MAX_HISTORY", 100),
            max_body_bytes=_env_int("DEBUG_AGENT_MAX_BODY_BYTES", 1048576),
            rate_limit_per_minute=_env_int("DEBUG_AGENT_RATE_LIMIT", 60),
            metrics_interval_seconds=metrics_interval_from_env(),
            allow_mutating_tools=_env_bool("DEBUG_AGENT_ALLOW_MUTATING_TOOLS", False),
            runtime_toggle=_env_bool("DEBUG_AGENT_RUNTIME_TOGGLE", False),
            enabled_file=os.getenv("DEBUG_AGENT_ENABLED_FILE", ""),
            trusted_proxies=os.getenv(TRUSTED_PROXIES_ENV, ""),
            tool_timeout_seconds=tool_timeout_from_env(),
            tool_result_max_chars=tool_result_max_chars_from_env(),
            llm=LLMConfig(
                base_url=os.getenv("LLM_BASE_URL", "https://open.bigmodel.cn/api/coding/paas/v4"),
                api_key=os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY", ""),
                model=os.getenv("LLM_MODEL", "glm-5.2"),
                temperature=float(os.getenv("LLM_TEMPERATURE", "0.3")),
                max_tokens=int(os.getenv("LLM_MAX_TOKENS", "4096")),
                max_tool_rounds=int(os.getenv("LLM_MAX_TOOL_ROUNDS", "25")),
                timeout_seconds=int(os.getenv("LLM_TIMEOUT_SECONDS", "120")),
                max_retries=int(os.getenv("LLM_MAX_RETRIES", "3")),
                retry_base_delay_ms=int(os.getenv("LLM_RETRY_BASE_DELAY_MS", "1000")),
                retry_max_delay_ms=int(os.getenv("LLM_RETRY_MAX_DELAY_MS", "30000")),
                context_window_tokens=int(os.getenv("LLM_CONTEXT_WINDOW_TOKENS", "100000")),
            ),
        )


def _get_api_key(self: AgentConfig) -> str:
    return self._api_key


def _set_api_key(self: AgentConfig, value: str):
    self._api_key = value or ""


_install_secret_accessor(LLMConfig, "The LLM provider API key (never included in repr/asdict).")

AgentConfig.api_key = property(
    _get_api_key, _set_api_key, doc="The configured agent API key (never included in repr/asdict)."
)
