"""Pool inspector: deep-dive into database connection pools.

Register pools at runtime for introspection:

    from debug_agent.inspectors.pool_inspector import register_pool
    register_pool("default", engine.pool)

Also auto-detects SQLAlchemy engine pools via ``engine.pool``.
"""

from __future__ import annotations

import math
import time
import warnings
from typing import Any

from debug_agent.tool_registry import debug_tool, ToolParam


# ─── Registration ──────────────────────────────────────────────────────────────

_registered_pools: dict[str, Any] = {}

# Per-pool metadata for wait-time and checkout tracking.
#   pool id() -> { instrumented: bool, checkouts: [(conn_id, thread, ts), ...], wait_times: [ms, ...] }
# ``instrumented`` turns true with the first recorded checkout or wait: only then does the
# tool know how long connections are held.
_pool_meta: dict[int, dict[str, Any]] = {}


def register_pool(name: str, pool: Any) -> None:
    """Register a connection pool (SQLAlchemy pool or custom) under *name*."""
    _registered_pools[name] = pool
    key = id(pool)
    if key not in _pool_meta:
        _pool_meta[key] = {
            "instrumented": False,
            "checkouts": [],  # list of {conn_id, thread, ts}
            "wait_times": [],  # list of floats (ms)
        }


def record_pool_checkout(pool: Any, conn_id: Any = None) -> None:
    """Record a connection checkout from *pool* (call from instrumented code)."""
    meta = _pool_meta.get(id(pool))
    if meta is None:
        return
    import threading
    meta["instrumented"] = True
    meta["checkouts"].append({
        "conn_id": str(conn_id) if conn_id is not None else None,
        "thread": threading.current_thread().name,
        "ts": time.time(),
    })
    # Cap history
    if len(meta["checkouts"]) > 500:
        meta["checkouts"] = meta["checkouts"][-500:]


def record_pool_wait(pool: Any, wait_ms: float) -> None:
    """Record a connection-acquire wait time (ms) for *pool*."""
    meta = _pool_meta.get(id(pool))
    if meta is None:
        return
    meta["instrumented"] = True
    meta["wait_times"].append(wait_ms)
    if len(meta["wait_times"]) > 500:
        meta["wait_times"] = meta["wait_times"][-500:]


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _detect_sqlalchemy_pools() -> list[tuple[str, Any]]:
    """Find SQLAlchemy engine pools via engine.pool attribute."""
    import sys

    pools: list[tuple[str, Any]] = []
    seen: set[int] = set()

    try:
        from sqlalchemy.engine import Engine  # type: ignore
    except ImportError:
        return pools

    for mod in list(sys.modules.values()):
        if mod is None or mod.__name__.startswith("debug_agent"):
            continue
        for attr_name in dir(mod):
            if attr_name.startswith("_"):
                continue
            try:
                with warnings.catch_warnings():  # introspection must not surface library deprecations
                    warnings.simplefilter("ignore")
                    obj = getattr(mod, attr_name)
                if isinstance(obj, Engine):
                    pool = getattr(obj, "pool", None)
                    if pool is not None and id(pool) not in seen:
                        seen.add(id(pool))
                        pools.append((f"{attr_name}_pool", pool))
            except Exception:
                continue
    return pools


def _pool_stats(pool: Any) -> dict[str, Any]:
    """Extract stats from a pool object (SQLAlchemy QueuePool or custom)."""
    stats: dict[str, Any] = {"type": type(pool).__name__}

    # SQLAlchemy QueuePool / SingletonThreadPool / AssertionPool
    for attr, label in [
        ("size", "pool_size"),
        ("checkedin", "checked_in"),
        ("checkedout", "checked_out"),
        ("overflow", "overflow"),
    ]:
        fn = getattr(pool, attr, None)
        if callable(fn):
            try:
                stats[label] = fn()
            except Exception:
                pass

    try:
        status = pool.status()
        stats["status"] = status
    except Exception:
        pass

    # Generic fallback attributes
    for attr in ("_pool", "_overflow", "_max_overflow", "_timeout"):
        val = getattr(pool, attr, None)
        if val is not None and not callable(val):
            if attr == "_pool":
                try:
                    stats["idle_connections"] = len(val)
                except Exception:
                    pass
            elif attr == "_overflow":
                stats["current_overflow"] = val
            elif attr == "_max_overflow":
                stats["max_overflow"] = val
            elif attr == "_timeout":
                stats["timeout"] = val

    return stats


def _all_pools() -> list[tuple[str, Any]]:
    """Combine registered and auto-detected pools (deduplicated by id)."""
    combined: dict[str, Any] = {}
    seen: set[int] = set()

    for name, pool in _registered_pools.items():
        combined[name] = pool
        seen.add(id(pool))

    for name, pool in _detect_sqlalchemy_pools():
        if id(pool) not in seen:
            combined[name] = pool
            seen.add(id(pool))

    return list(combined.items())


# ─── Tools ────────────────────────────────────────────────────────────────────


@debug_tool(
    "get_pool_details",
    "Get connection pool stats: pool size, checked out, overflow, checked in",
)
def get_pool_details(
    name: str | None = None,
) -> dict:
    if name:
        pool = _registered_pools.get(name)
        if pool is None:
            return {"error": f"No pool registered with name '{name}'"}
        return {"name": name, **_pool_stats(pool)}

    pools = _all_pools()
    if not pools:
        return {
            "pool_count": 0,
            "message": (
                "No connection pools found. Use register_pool(name, pool) or "
                "ensure SQLAlchemy engines are loaded."
            ),
        }

    details = []
    for pool_name, pool in pools:
        try:
            details.append({"name": pool_name, **_pool_stats(pool)})
        except Exception as exc:
            details.append({"name": pool_name, "error": str(exc)})

    return {"pool_count": len(details), "pools": details}


@debug_tool(
    "detect_pool_leaks",
    "Heuristic leak check of each registered pool: connections held longer than threshold_seconds, a pool at capacity with nothing idle, a growing wait queue",
    {
        "pool_name": ToolParam("Only this pool. Omitted: every registered pool.", required=False),
        "threshold_seconds": ToolParam(
            "How long a connection may be checked out before it counts as long held (default 30)", required=False
        ),
    },
)
def detect_pool_leaks(
    pool_name: str | None = None,
    threshold_seconds: float = ToolParam(
        "How long a connection may be checked out before it counts as long held (default 30)",
        required=False,
        default=30,
    ),
) -> dict:
    threshold = float(threshold_seconds) if threshold_seconds and threshold_seconds > 0 else 30.0
    now = time.time()

    pools = _all_pools()
    if pool_name:
        pools = [(name, pool) for name, pool in pools if name == pool_name]
        if not pools:
            return {
                "error": f"No pool registered with name '{pool_name}'",
                "leak_detected": False,
                "threshold_seconds": threshold,
                "pools": [],
                "pools_inspected": 0,
                "leaks_suspected": 0,
                "message": (
                    f"No pool is registered under the name '{pool_name}'. "
                    "Register it with register_pool(name, pool) from debug_agent.inspectors.pool_inspector."
                ),
            }

    checked = [_leak_report(name, pool, threshold, now) for name, pool in pools]
    leaks = [report for report in checked if report["leak_detected"]]

    return {
        "threshold_seconds": threshold,
        "pools_inspected": len(checked),
        "leaks_suspected": len(leaks),
        "leak_detected": bool(leaks),
        "pools": checked,
        "message": None if checked else (
            "No connection pools found. Register one with register_pool(name, pool) "
            "(debug_agent.inspectors.pool_inspector), or load the application's SQLAlchemy engines."
        ),
    }


@debug_tool(
    "get_pool_wait_stats",
    "Get connection-acquire wait-time statistics for registered pools: samples, average, p95, maximum, requests waiting",
    {
        "pool_name": ToolParam("Only this pool. Omitted: every registered pool.", required=False),
        "name": ToolParam("Same as pool_name (the parameter's earlier name).", required=False),
    },
)
def get_pool_wait_stats(
    pool_name: str | None = None,
    name: str | None = None,
) -> dict:
    wanted = pool_name or name
    pools_to_check: list[tuple[str, Any]] = []

    if wanted:
        pool = dict(_all_pools()).get(wanted)
        if pool is None:
            return {
                "error": f"No pool registered with name '{wanted}'",
                "pool_count": 0,
                "pools": [],
                "message": (
                    f"No pool is registered under the name '{wanted}'. "
                    "Register it with register_pool(name, pool) from debug_agent.inspectors.pool_inspector."
                ),
            }
        pools_to_check.append((wanted, pool))
    else:
        pools_to_check = _all_pools()

    if not pools_to_check:
        return {
            "pool_count": 0,
            "pools": [],
            "message": "No pools registered. Use register_pool(name, pool) from debug_agent.inspectors.pool_inspector.",
        }

    results = [_wait_report(pool_name_, pool) for pool_name_, pool in pools_to_check]
    return {"pool_count": len(results), "pools": results, "message": None}


# ─── Contract helpers (M8: detect_pool_leaks and get_pool_wait_stats) ──────────


def _percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile of *values*; NaN when there is nothing to rank."""
    if not values:
        return math.nan
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def _common_stats(pool: Any) -> dict[str, Any] | None:
    """`total`, `idle`, `active`, `waiting`, `max` of a pool; null for a pool that reports none."""
    def _call(fn_name: str) -> Any:
        fn = getattr(pool, fn_name, None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                return None
        return None

    active = _call("checkedout")
    idle = _call("checkedin")
    if idle is None and isinstance(getattr(pool, "_pool", None), (list, dict)):
        idle = len(pool._pool)
    total = _call("size")
    if total is None and idle is not None and active is not None:
        total = idle + active
    queue_max = getattr(getattr(pool, "_pool", None), "maxsize", None)  # SQLAlchemy: the size of the idle queue
    max_overflow = getattr(pool, "_max_overflow", 0)
    maximum = (queue_max + max_overflow) if isinstance(queue_max, int) and isinstance(max_overflow, int) else None
    if idle is None and active is None and total is None and maximum is None:
        return None
    return {"total": total, "idle": idle, "active": active, "waiting": _call("waiting"), "max": maximum}


def _leak_report(name: str, pool: Any, threshold: float, now: float) -> dict[str, Any]:
    """One pool under the contract of ``detect_pool_leaks`` (M8)."""
    meta = _pool_meta.get(id(pool), {})
    checkouts: list[dict[str, Any]] | None = meta.get("checkouts") if meta.get("instrumented") else None
    stats = _common_stats(pool)
    active = stats["active"] if stats else None
    idle = stats["idle"] if stats else None
    total = stats["total"] if stats else None
    maximum = stats["max"] if stats else None

    long_held: list[dict[str, Any]] = []
    if checkouts is not None:
        for co in checkouts:
            held = now - co["ts"]
            if held > threshold:
                long_held.append({
                    "conn_id": co["conn_id"],
                    "thread": co["thread"],
                    "held_seconds": round(held, 1),
                })

    issues: list[dict[str, str]] = []
    if long_held:
        worst = max(c["held_seconds"] for c in long_held)
        issues.append({
            "type": "long_held_connection",
            "severity": "high",
            "message": f"{len(long_held)} connection(s) checked out for more than {threshold:g} seconds, the longest for {worst:g}.",
        })
    elif checkouts is None:
        issues.append({
            "type": "no_checkout_times",
            "severity": "low",
            "message": (
                "This pool reports no checkout times. Call record_pool_checkout(pool, conn_id) from the "
                "checkout path to learn how long connections are held."
            ),
        })
    if active and not long_held:
        issues.append({
            "type": "connections_checked_out",
            "severity": "low",
            "message": f"{active} connection(s) are checked out right now; nothing says they are leaking.",
        })
    if total is not None and maximum and idle == 0 and total >= maximum:
        issues.append({
            "type": "at_capacity",
            "severity": "elevated",
            "message": f"The pool is at capacity ({total} of {maximum}) with no idle connection.",
        })
    wait_times: list[float] = meta.get("wait_times", [])
    if len(wait_times) >= 10:
        recent, earlier = wait_times[-5:], wait_times[:-5]
        if earlier and sum(recent) / len(recent) > 2 * (sum(earlier) / len(earlier)) and sum(recent) / len(recent) > 5:
            issues.append({
                "type": "growing_wait_queue",
                "severity": "elevated",
                "message": "The last waits are more than twice the earlier average: requests queue up for a connection.",
            })

    severities = {issue["severity"] for issue in issues}
    if "high" in severities:
        risk = "high"
    elif "elevated" in severities:
        risk = "elevated"
    elif severities:
        risk = "low"
    else:
        risk = "none"

    report: dict[str, Any] = {
        "name": name,
        "leak_detected": risk in ("high", "elevated"),
        "risk_level": risk,
        "issues": issues,
        "long_held_connections": long_held if checkouts is not None else None,
        "stats": stats,
        # Keys this tool returned before M8 stay as they were.
        "type": type(pool).__name__,
        "checked_out": active if active is not None else 0,
        "long_held_count": len(long_held),
        "leak_suspected": bool(long_held),
    }
    if checkouts is None and active:
        report["note"] = "High checked-out count; enable instrumentation (record_pool_checkout) for time-based leak detection."
    return report


def _wait_report(name: str, pool: Any) -> dict[str, Any]:
    """One pool under the contract of ``get_pool_wait_stats`` (M8)."""
    wait_times: list[float] = _pool_meta.get(id(pool), {}).get("wait_times", [])
    measured = bool(wait_times)
    waiting = None
    waiting_fn = getattr(pool, "waiting", None)
    if callable(waiting_fn):
        try:
            waiting = waiting_fn()
        except Exception:
            waiting = None

    report: dict[str, Any] = {
        "name": name,
        "sample_count": len(wait_times),
        "wait_count": None,  # the driver counts no waits: these are instrumented samples
        "avg_wait_ms": round(sum(wait_times) / len(wait_times), 2) if measured else None,
        "min_wait_ms": round(min(wait_times), 2) if measured else None,
        "max_wait_ms": round(max(wait_times), 2) if measured else None,
        "p95_wait_ms": round(_percentile(wait_times, 0.95), 2) if len(wait_times) >= 20 else None,
        "timeout_count": None,  # the driver reports no acquire timeouts
        "threads_waiting": waiting,
        "estimated": False,  # every figure comes from a measured sample
        "message": None,
    }
    if measured:
        report["last_wait_ms"] = round(wait_times[-1], 2)  # the key the tool had before M8
    else:
        report["message"] = "No wait times recorded. Call record_pool_wait(pool, ms) from instrumented acquire paths."
    return report
