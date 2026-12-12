"""Config inspector: configuration snapshots, env vars, and provenance.

Register config dicts at runtime so they can be introspected:

    from debug_agent.inspectors.config_inspector import register_config
    register_config("flask", {"DEBUG": True, "SQLALCHEMY_DATABASE_URI": "..."})

Sensitive keys and secret value patterns are automatically masked as ``"[REDACTED]"``.
"""

from __future__ import annotations

import os
from typing import Any

from debug_agent.redaction import (
    REDACTED,
    is_sensitive_key,
    redact_string,
    redact_value_with_count,
)
from debug_agent.tool_registry import debug_tool, ToolParam


# ─── Registration ──────────────────────────────────────────────────────────────

_registered_configs: dict[str, dict[str, Any]] = {}

# Optional provenance tracking: config name -> { key -> source }
_config_sources: dict[str, dict[str, str]] = {}


def register_config(
    name: str,
    config_dict: dict[str, Any],
    sources: dict[str, str] | None = None,
) -> None:
    """Register a config dict under *name*.

    *sources* optionally maps keys to provenance labels (``"env"``,
    ``"file"``, ``"default"``, ...).
    """
    _registered_configs[name] = dict(config_dict)
    if sources:
        _config_sources[name] = dict(sources)


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _is_sensitive(key: str) -> bool:
    return is_sensitive_key(key)


def _mask(key: str, value: Any) -> Any:
    if _is_sensitive(key):
        if value is None or isinstance(value, bool):
            return value
        return REDACTED
    masked, _ = redact_value_with_count(value)
    return masked


def _mask_config(config: dict[str, Any]) -> dict[str, Any]:
    masked, _ = redact_value_with_count(config)
    return masked


# ─── Tools ────────────────────────────────────────────────────────────────────


@debug_tool(
    "get_config_snapshot",
    "Get all registered config values with sensitive keys masked",
)
def get_config_snapshot() -> dict:
    if not _registered_configs:
        return {
            "count": 0,
            "configs": {},
            "message": "No configs registered. Use register_config(name, config_dict).",
        }

    snapshot: dict[str, Any] = {}
    masked_total = 0
    for name, config in _registered_configs.items():
        masked_cfg, count = redact_value_with_count(config)
        snapshot[name] = masked_cfg
        masked_total += count

    return {
        "count": len(snapshot),
        "masked_values": masked_total,
        "configs": snapshot,
    }


@debug_tool(
    "get_env_vars",
    "Dump os.environ with optional prefix filter; sensitive values are masked",
)
def get_env_vars(
    prefix: str | None = None,
) -> dict:
    env: dict[str, str] = {}
    masked: list[str] = []

    for key in sorted(os.environ):
        if prefix and not key.startswith(prefix):
            continue
        raw_val = os.environ[key]
        if _is_sensitive(key):
            env[key] = REDACTED
            masked.append(key)
        else:
            redacted_val = redact_string(raw_val)
            env[key] = redacted_val
            if redacted_val != raw_val:
                masked.append(key)

    return {
        "prefix": prefix or None,
        "total": len(env),
        "masked_count": len(masked),
        "masked_keys": masked,
        "variables": env,
    }


@debug_tool(
    "get_config_sources",
    "Get config provenance — where each value came from (env, file, default)",
)
def get_config_sources(
    name: str | None = None,
) -> dict:
    if name:
        if name not in _registered_configs:
            return {"error": f"No config registered with name '{name}'"}
        sources = _config_sources.get(name, {})
        result: dict[str, Any] = {}
        for key in _registered_configs[name]:
            result[key] = sources.get(key, "default")
        return {"name": name, "sources": result}

    if not _registered_configs:
        return {
            "count": 0,
            "configs": {},
            "message": "No configs registered.",
        }

    all_sources: dict[str, dict[str, str]] = {}
    for cfg_name, config in _registered_configs.items():
        sources = _config_sources.get(cfg_name, {})
        all_sources[cfg_name] = {
            key: sources.get(key, "default") for key in config
        }

    return {
        "count": len(all_sources),
        "configs": all_sources,
    }
