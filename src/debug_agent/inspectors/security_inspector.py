"""Security inspector: auth configurations, active sessions, and CORS.

Register auth configs and session stores at runtime:

    from debug_agent.inspectors.security_inspector import (
        register_auth_config, register_session_store,
    )
    register_auth_config("api_key", {"scheme": "api_key", ...})
    register_session_store("flask_session", my_session_backend)
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from debug_agent.redaction import hash_identifier, is_sensitive_key, redact_string, redact_value
from debug_agent.tool_registry import debug_tool, ToolParam
from debug_agent.tool_timeout import ToolTimeoutError, run_io_with_timeout

SESSION_STORE_TIMEOUT_SECONDS = 5.0


# ─── Registration registries ──────────────────────────────────────────────────

_auth_configs: dict[str, Any] = {}
_session_stores: dict[str, Any] = {}


def register_auth_config(name: str, config: Any) -> None:
    """Register an authentication configuration under *name*."""
    _auth_configs[name] = config


def register_session_store(name: str, store: Any) -> None:
    """Register a session backend under *name* so the inspector can query it."""
    _session_stores[name] = store


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _detect_scheme_type(config: Any) -> str:
    """Best-effort label for the auth scheme type."""
    if isinstance(config, dict):
        explicit = config.get("scheme") or config.get("type")
        if explicit:
            return str(explicit)
    cls = type(config).__name__.lower()
    for needle in ("jwt", "login", "basic", "apikey", "oauth", "token", "session"):
        if needle in cls:
            return needle
    return type(config).__name__


def _has_secret(config: Any) -> bool:
    """Return True if a secret-like key is present (value is never exposed)."""
    _SECRET_KEYS = (
        "secret", "secret_key", "api_key", "token", "password",
        "private_key", "signing_key",
    )
    if isinstance(config, dict):
        return any(
            bool(v) and (k in _SECRET_KEYS or is_sensitive_key(str(k)))
            for k, v in config.items()
        )
    return any(getattr(config, k, None) for k in _SECRET_KEYS)


def _extract_token_expiry(config: Any) -> Any:
    for key in ("token_expiry", "expiry", "expires_in", "token_expiration", "exp"):
        if isinstance(config, dict):
            if key in config:
                return config[key]
        else:
            val = getattr(config, key, None)
            if val is not None:
                return val
    return None


def _summarise_auth_config(name: str, config: Any) -> dict:
    return {
        "name": name,
        "scheme_type": _detect_scheme_type(config),
        "token_expiry": _extract_token_expiry(config),
        "secret_present": _has_secret(config),
    }


def _sanitize_session_entry(entry: Any) -> dict:
    """Normalise and sanitize a session entry returned by a callable or method store."""
    if isinstance(entry, dict):
        raw_sid = entry.get("session_id") or entry.get("id") or entry.get("sid")
        sanitized: dict[str, Any] = {}
        for k, v in entry.items():
            if k in ("session_id", "id", "sid") and v is not None:
                sanitized[k] = hash_identifier(v)
            else:
                sanitized[k] = redact_value({k: v})[k]
        if raw_sid is not None and "session_id" not in sanitized:
            sanitized["session_id"] = hash_identifier(raw_sid)
        return sanitized
    return {"session_id": hash_identifier(entry)}


def _query_session_store(name: str, store: Any) -> list[dict] | dict:
    """Try several common interfaces to extract sessions from *store*."""
    # Callable returning a list of sessions
    if callable(store):
        try:
            result = run_io_with_timeout(
                store, SESSION_STORE_TIMEOUT_SECONDS, label=f"session store '{name}'"
            )
            if isinstance(result, list):
                return [_sanitize_session_entry(item) for item in result]
            if isinstance(result, dict) and "sessions" in result:
                return [_sanitize_session_entry(item) for item in result["sessions"]]
        except ToolTimeoutError as exc:
            return {"name": name, "error": str(exc)}
        except Exception:
            pass

    # Objects with an explicit method
    for method in ("active_sessions", "get_sessions", "all_sessions", "list_sessions"):
        fn = getattr(store, method, None)
        if callable(fn):
            try:
                items = run_io_with_timeout(
                    fn, SESSION_STORE_TIMEOUT_SECONDS, label=f"session store '{name}.{method}'"
                )
                return [_sanitize_session_entry(item) for item in items]
            except ToolTimeoutError as exc:
                return {"name": name, "error": str(exc)}
            except Exception:
                continue

    # Dict-of-sessions store
    if isinstance(store, dict):
        sessions = []
        for sid, data in store.items():
            sessions.append(_normalise_session(sid, data))
        return sessions

    return {"name": name, "error": "Unsupported session store interface"}


def _normalise_session(sid: Any, data: Any) -> dict:
    hashed_sid = hash_identifier(sid)
    if isinstance(data, dict):
        return {
            "session_id": hashed_sid,
            "user": redact_value(data.get("user") or data.get("username") or data.get("user_id")),
            "created": data.get("created") or data.get("created_at"),
            "last_access": data.get("last_access") or data.get("last_activity") or data.get("updated"),
            "ip": data.get("ip") or data.get("remote_addr") or data.get("ip_address"),
        }
    return {"session_id": hashed_sid, "data": redact_string(str(data))}


def _detect_cors_from_frameworks() -> dict | None:
    """Auto-detect CORS configuration from common Flask / FastAPI / Django middleware."""
    # Flask-CORS
    try:
        import flask  # type: ignore

        # Flask-CORS stores its config on the extension object
        for ext_name in ("cors", "CORS"):
            for ref in _iter_flask_extensions():
                if hasattr(ref, "_options") or type(ref).__module__.startswith("flask_cors"):
                    opts = getattr(ref, "_options", {}) or {}
                    resources = getattr(ref, "resources", {})
                    return {
                        "source": "Flask-CORS",
                        "origins": opts.get("origins", resources.get("origins", [])),
                        "methods": opts.get("methods"),
                        "headers": opts.get("allow_headers"),
                        "expose_headers": opts.get("expose_headers"),
                        "allow_credentials": opts.get("supports_credentials"),
                        "max_age": opts.get("max_age"),
                        "supports_credentials": opts.get("supports_credentials"),
                        "resources": _as_list(resources),
                    }
    except Exception:
        pass

    # Django CORS headers
    try:
        from django.conf import settings  # type: ignore

        if getattr(settings, "CONFIGURED", False):
            allow_all = getattr(settings, "CORS_ALLOW_ALL_ORIGINS", getattr(settings, "CORS_ORIGIN_ALLOW_ALL", False))
            return {
                "source": "django-cors-headers",
                "origins": list(
                    getattr(settings, "CORS_ALLOWED_ORIGINS", getattr(settings, "CORS_ORIGIN_WHITELIST", [])) or []
                ),
                "allow_all": allow_all,
                "methods": list(getattr(settings, "CORS_ALLOW_METHODS", []) or []),
                "headers": list(getattr(settings, "CORS_ALLOW_HEADERS", []) or []),
                "expose_headers": list(getattr(settings, "CORS_EXPOSE_HEADERS", []) or []),
                "allow_credentials": getattr(settings, "CORS_ALLOW_CREDENTIALS", False),
                "max_age": getattr(settings, "CORS_PREFLIGHT_MAX_AGE", None),
                "resources": None,
            }
    except Exception:
        pass

    return None


def _iter_flask_extensions():
    """Yield Flask extension objects from any Flask app in scope."""
    try:
        import flask  # type: ignore
        ctx = flask.current_app
        if ctx is not None:
            yield from getattr(ctx, "extensions", {}).values()
    except Exception:
        pass


# ─── Tools ────────────────────────────────────────────────────────────────────


@debug_tool(
    "get_auth_config",
    "List registered authentication configurations (scheme type, token expiry, secret present)",
)
def get_auth_config() -> dict:
    if not _auth_configs:
        return {
            "registered": [],
            "count": 0,
            "message": "No auth configs registered. Use register_auth_config(name, config).",
        }
    return {
        "count": len(_auth_configs),
        "configs": [_summarise_auth_config(name, cfg) for name, cfg in _auth_configs.items()],
    }


@debug_tool(
    "get_active_sessions",
    "List active user sessions from registered session stores (session IDs are hashed)",
    {"store_name": ToolParam("Only this store. Omitted: every registered store.", required=False)},
)
def get_active_sessions(store_name: str | None = None) -> dict:
    stores = dict(_session_stores)
    if store_name:
        if store_name not in stores:
            return {
                "stores": [],
                "total_sessions": 0,
                "sessions": [],
                "message": (
                    f"No session store is registered under the name '{store_name}'. "
                    "Register it with register_session_store(name, store)."
                ),
            }
        stores = {store_name: stores[store_name]}

    if not stores:
        return {
            "stores": [],
            "total_sessions": 0,
            "sessions": [],
            "message": "No session stores registered. Use register_session_store(name, store).",
        }

    all_sessions: list[dict] = []
    stores_summary: list[dict] = []
    for name, store in stores.items():
        result = _query_session_store(name, store)
        if isinstance(result, list):
            sessions = [_with_common_session_keys(item) for item in result]
            all_sessions.extend(sessions)
            stores_summary.append({"name": name, "active_count": len(sessions), "sessions": sessions, "error": None})
        else:
            stores_summary.append({
                "name": name,
                "active_count": None,
                "sessions": None,
                "error": result.get("error"),
            })

    return {
        "total_sessions": len(all_sessions),
        "stores": stores_summary,
        "sessions": all_sessions,  # the flat list of every store's sessions
        "message": None,
    }


def _rfc3339(value: Any) -> Any:
    """A session timestamp as RFC 3339 when it can be converted; anything else as it came."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000.0 if value > 1e12 else value  # milliseconds or seconds since the epoch
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return value
    return value


def _with_common_session_keys(sanitized: dict) -> dict:
    """The common keys of one session (M8 contract of get_active_sessions) next to the store's own."""
    entry = dict(sanitized)
    entry["user"] = entry.get("user")
    entry["created_at"] = _rfc3339(entry.get("created_at") if entry.get("created_at") is not None else entry.get("created"))
    expires = next((entry[k] for k in ("expires_at", "expires", "expiry", "expiration") if entry.get(k) is not None), None)
    entry["expires_at"] = _rfc3339(expires)
    return entry


def _as_list(value: Any) -> list[str] | None:
    """A list of strings as written; one value on its own becomes a one-item list."""
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set, frozenset)):
        return [str(item) for item in value]
    if isinstance(value, dict):  # Flask-CORS resources: the patterns are the keys
        return [str(key) for key in value]
    return None


def _upper(value: Any) -> list[str] | None:
    items = _as_list(value)
    return [item.upper() for item in items] if items is not None else None


def _as_bool(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _as_max_age(value: Any) -> int | None:
    """Preflight cache time in seconds; a timedelta is accepted too."""
    if value is None:
        return None
    if isinstance(value, timedelta):
        return int(value.total_seconds())
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    return None


def _cors_from_registered() -> dict | None:
    """A policy the host registered with ``register_auth_config("cors", {...})``."""
    cfg = _auth_configs.get("cors")
    if not isinstance(cfg, dict):
        return None
    credentials = cfg.get("supports_credentials")
    if credentials is None:
        credentials = cfg.get("allow_credentials")
    return {
        "source": "register_auth_config",
        "origins": _as_list(cfg.get("origins")),
        "allow_all": _as_bool(cfg.get("allow_all")),
        "methods": cfg.get("methods") if cfg.get("methods") is not None else cfg.get("allow_methods"),
        "headers": cfg.get("allow_headers") if cfg.get("allow_headers") is not None else cfg.get("headers"),
        "expose_headers": cfg.get("expose_headers"),
        "allow_credentials": credentials,
        "max_age": cfg.get("max_age"),
        "supports_credentials": credentials,
        "resources": _as_list(cfg.get("resources")),
    }


def _cors_from_starlette() -> dict | None:
    """Starlette's CORSMiddleware on a FastAPI app registered with ``register_fastapi_app``."""
    try:
        from debug_agent.inspectors.fastapi_ext import _registered_apps
    except Exception:
        return None
    for app in list(_registered_apps.values()):
        for middleware in getattr(app, "user_middleware", None) or []:
            if getattr(middleware, "cls", None) is None or getattr(middleware.cls, "__name__", "") != "CORSMiddleware":
                continue
            kwargs = getattr(middleware, "kwargs", None) or {}
            options = getattr(middleware, "options", None) or kwargs
            credentials = _as_bool(options.get("allow_credentials"))
            return {
                "source": "Starlette CORSMiddleware",
                "origins": _as_list(options.get("allow_origins")),
                "allow_all": None,
                "methods": _upper(options.get("allow_methods")),
                "headers": _upper(options.get("allow_headers")),
                "expose_headers": _upper(options.get("expose_headers")),
                "allow_credentials": credentials,
                "max_age": _as_max_age(options.get("max_age")),
                "supports_credentials": credentials,
                "resources": None,
            }
    return None


_AGENT_CORS_METHODS = ["GET", "POST", "OPTIONS"]  # what cors_headers() in middleware.py answers
_AGENT_CORS_HEADERS = ["CONTENT-TYPE", "AUTHORIZATION", "X-API-KEY"]


@debug_tool(
    "get_cors_config",
    "Show the CORS policy in effect: allowed origins, methods, headers, credentials, max age and where it was read from",
)
def get_cors_config() -> dict:
    from debug_agent.config import AgentConfig

    result: dict[str, Any] = {
        "detected": False,
        "source": None,
        "origins": None,
        "allow_all_origins": None,
        "methods": None,
        "headers": None,
        "expose_headers": None,
        "allow_credentials": None,
        "max_age": None,
        "message": None,
    }

    policy = _cors_from_registered() or _cors_from_starlette() or _detect_cors_from_frameworks()
    if policy is not None:
        origins = _as_list(policy.get("origins"))
        allow_all = policy.get("allow_all")
        if allow_all is None and origins is not None:
            allow_all = "*" in origins
        credentials = policy.get("allow_credentials")
        if credentials is None:
            credentials = policy.get("supports_credentials")
        result.update({
            "detected": True,
            "source": policy.get("source"),
            "origins": origins,
            "allow_all_origins": _as_bool(allow_all),
            "methods": _upper(policy.get("methods")),
            "headers": _upper(policy.get("headers")),
            "expose_headers": _upper(policy.get("expose_headers")),
            "allow_credentials": _as_bool(credentials),
            "max_age": _as_max_age(policy.get("max_age")),
            # Keys this tool returned before M8 stay.
            "allow_all": _as_bool(policy.get("allow_all")),
            "supports_credentials": _as_bool(credentials),
            "resources": policy.get("resources"),
        })
        return result

    # Nothing from the host: the keys describe the debug agent's own endpoints.
    config = AgentConfig.from_env()
    origin = config.cors_origin or "*"
    same_origin_only = bool(config.api_key) and origin == "*"  # cors_headers() emits nothing then
    result.update({
        "detected": True,
        "source": "debug-agent",
        "origins": [origin],
        "allow_all_origins": origin == "*",
        "methods": list(_AGENT_CORS_METHODS),
        "headers": list(_AGENT_CORS_HEADERS),
        "expose_headers": None,
        "allow_credentials": False,
        "max_age": None,
        "message": (
            "No CORS policy of the application was found, so the keys describe the debug agent's "
            "own endpoints. Register the application's policy with register_auth_config('cors', {...}), "
            "or install Flask-CORS, django-cors-headers or Starlette's CORSMiddleware."
        ),
        "allow_all": origin == "*",
        "supports_credentials": False,
        "resources": None,
        "python": {
            "cors_origin": origin,
            "same_origin_only_when_api_key": same_origin_only,
            "headers_emitted": not same_origin_only,
        },
    })
    return result
