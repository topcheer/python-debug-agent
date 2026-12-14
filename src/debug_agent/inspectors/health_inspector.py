"""Health inspector: pluggable health checks with UP / DOWN / DEGRADED status.

Register health checks via decorator:

    from debug_agent.inspectors.health_inspector import register_health_check

    @register_health_check("database")
    def check_database():
        # ... run check ...
        return {"status": "UP", "details": {"latency_ms": 2.1}}
"""

from __future__ import annotations

import time
from typing import Any, Callable

from debug_agent.tool_registry import debug_tool, ToolParam
from debug_agent.tool_timeout import ToolTimeoutError, run_io_with_timeout

HEALTH_CHECK_TIMEOUT_SECONDS = 5.0


# ─── Registration ─────────────────────────────────────────────────────────────

_health_checks: dict[str, Callable[..., Any]] = {}


def register_health_check(name: str):
    """Decorator: register *fn* as a health check under *name*."""

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        _health_checks[name] = fn
        return fn

    return decorator


# ─── Helpers ──────────────────────────────────────────────────────────────────


_VALID_STATUSES = {"UP", "DOWN", "DEGRADED"}


def _run_check(name: str, fn: Callable[..., Any]) -> dict:
    """Run one check: name, status (one of UP, DOWN, DEGRADED), latency_ms and what it returned.

    ``status_text`` is the status exactly as the check returned it (it differs from
    ``status`` when the text is none of the three); get_health_detail reports it under
    the platform key.
    """
    start = time.time()
    try:
        result = run_io_with_timeout(fn, HEALTH_CHECK_TIMEOUT_SECONDS, label=f"health check '{name}'")
        elapsed_ms = round((time.time() - start) * 1000, 2)

        if isinstance(result, dict):
            status = str(result.get("status", "UP")).upper()
            if status not in _VALID_STATUSES:
                status = "UP"
            return {
                "name": name,
                "status": status,
                "status_text": str(result.get("status", "UP")),
                "latency_ms": elapsed_ms,
                "details": result.get("details", {k: v for k, v in result.items() if k != "status"}),
            }

        # Non-dict truthy / falsy results
        if result in _VALID_STATUSES:
            status = result
        elif result:
            status = "UP"
        else:
            status = "DOWN"
        return {"name": name, "status": status, "status_text": status, "latency_ms": elapsed_ms, "details": result}

    except ToolTimeoutError as exc:
        elapsed_ms = round((time.time() - start) * 1000, 2)
        return {
            "name": name,
            "status": "DOWN",
            "status_text": "DOWN",
            "latency_ms": elapsed_ms,
            "details": None,
            "error": str(exc),
        }
    except Exception as exc:
        elapsed_ms = round((time.time() - start) * 1000, 2)
        return {
            "name": name,
            "status": "DOWN",
            "status_text": "DOWN",
            "latency_ms": elapsed_ms,
            "details": None,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _iso_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


# ─── Tools ────────────────────────────────────────────────────────────────────


@debug_tool(
    "get_health_status",
    "Run all registered health checks and return UP/DOWN/DEGRADED per component",
)
def get_health_status() -> dict:
    if not _health_checks:
        return {
            "components": [],
            "overall": "UNKNOWN",
            "message": "No health checks registered. Use @register_health_check(name).",
        }

    results = [_run_check(name, fn) for name, fn in _health_checks.items()]

    statuses = [r["status"] for r in results]
    if all(s == "UP" for s in statuses):
        overall = "UP"
    elif any(s == "DOWN" for s in statuses):
        overall = "DOWN"
    else:
        overall = "DEGRADED"

    return {
        "overall": overall,
        "components_checked": len(results),
        "components": [{k: v for k, v in r.items() if k != "status_text"} for r in results],
    }


@debug_tool(
    "get_health_detail",
    "Run one registered health check by name and return its status, how long it took and what it produced",
    # The name is what makes the answer useful, but a call without it must still get the tool's
    # shape (the registered names and how to register): so the tool takes the call, not the
    # engine's "parameter is required" rejection.
    {"component_name": ToolParam("Name of the health check component to inspect", required=False)},
)
def get_health_detail(
    component_name: str | None = ToolParam("Name of the health check component to inspect", required=False),
) -> dict:
    if component_name is None or str(component_name).strip() == "":
        return {
            "name": None,
            "status": None,
            "latency_ms": None,
            "details": None,
            "available": list(_health_checks.keys()),
            "error": "component_name is required",  # the same answer the engine's validation gives
            "timestamp": None,
            "message": (
                "No component name was given: pass the name of the health check to run. Registered checks: "
                + (", ".join(_health_checks) if _health_checks else "none")
                + ". Register one with @register_health_check(name)."
            ),
        }

    fn = _health_checks.get(component_name)
    if fn is None:
        return {
            "name": component_name,
            "status": None,
            "latency_ms": None,
            "details": None,
            "available": list(_health_checks.keys()),
            "error": f"No health check registered for '{component_name}'",
            "timestamp": None,
            "message": (
                f"No health check is registered under the name '{component_name}'. "
                "Register one with @register_health_check(name)."
            ),
        }

    result: dict[str, Any] = {"available": None, "error": None, **_run_check(component_name, fn)}
    result["timestamp"] = _iso_now()
    # A status text that is none of UP, DOWN and DEGRADED is not a status of the contract:
    # the common key is null and the text stays under the platform key.
    status_text = result.pop("status_text", None)
    if status_text is not None and status_text.upper() not in _VALID_STATUSES:
        result["status"] = None
    if status_text is not None and status_text.upper() != result.get("status"):
        result["python"] = {"status_text": status_text}
    return result
