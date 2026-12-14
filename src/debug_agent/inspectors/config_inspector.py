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


_SOURCE_HINT = (
    "Each key's source is the label given to register_config(name, config_dict, sources={key: source}) "
    "(env, file, default or override); a key without a label reads 'default'."
)


def _sources_of(cfg_name: str) -> dict[str, str]:
    """Key to source for one registered configuration."""
    sources = _config_sources.get(cfg_name, {})
    return {key: sources.get(key, "default") for key in _registered_configs[cfg_name]}


@debug_tool(
    "get_config_sources",
    "Where the value of each key of each registered configuration comes from (env, file, default, override)",
    {
        "config_name": ToolParam("Only this configuration. Omitted: every registered one.", required=False),
        "name": ToolParam("Same as config_name (the parameter's earlier name).", required=False),
    },
)
def get_config_sources(
    config_name: str | None = None,
    name: str | None = None,
) -> dict:
    wanted = config_name or name
    result: dict[str, Any] = {
        "count": 0,
        "configs": {},
        "config_name": wanted,
        "name": wanted,  # the parameter's earlier spelling
        "hint": _SOURCE_HINT,
        "message": None,
    }

    if wanted is not None:
        if wanted not in _registered_configs:
            result.update({
                "error": f"No config registered with name '{wanted}'",
                "message": f"No configuration is registered under the name '{wanted}'. Register it with register_config(name, config_dict).",
            })
            return result
        sources = _sources_of(wanted)
        result.update({"count": 1, "configs": {wanted: sources}, "sources": sources})  # sources: as before M8
        return result

    if not _registered_configs:
        result["message"] = "No configs registered. Use register_config(name, config_dict, sources={key: source})."
        return result

    result.update({"count": len(_registered_configs), "configs": {cfg_name: _sources_of(cfg_name) for cfg_name in _registered_configs}})
    return result
