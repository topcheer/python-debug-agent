"""HTTP request tracker: in-memory ring buffer for recent requests."""

from __future__ import annotations

import time
import threading
from collections import deque
from datetime import datetime, timezone

from debug_agent.tool_registry import debug_tool, ToolParam, positive_int


# Global ring buffer for request tracking
_buffer_lock = threading.Lock()
_request_buffer: deque = deque(maxlen=500)

# In-flight requests between begin_request() and its end() callback.
_active_lock = threading.Lock()
_active_by_id: dict[int, dict] = {}
_active_seq = 0

# Cumulative counters for the flight recorder (request_rate, request_latency_ms,
# response_4xx_rate, response_5xx_rate). Unlike the 500-entry ring buffer they never
# wrap, so rates stay correct under any load. Advanced by record_request only,
# which the begin_request end() callback also goes through.
_totals_lock = threading.Lock()
_totals: dict[str, float] = {"count": 0, "duration_ms": 0.0, "status5xx": 0, "status4xx": 0}

# Age beyond which an in-flight request counts as stuck (> 30 s).
STUCK_REQUEST_MS = 30000.0
TRACKING_HINT = "in-flight tracking needs handlers wrapped with debug_agent.inspectors.http_tracker.begin_request"


def record_request(method: str, path: str, status: int, duration_ms: float, client: str = ""):
    """Record an HTTP request. Call this from your middleware."""
    with _buffer_lock:
        _request_buffer.append({
            "timestamp": time.time(),
            "method": method,
            "path": path,
            "status": status,
            "duration_ms": round(duration_ms, 2),
            "client": client,
        })
    _count_request(status, duration_ms)


def _count_request(status, duration_ms) -> None:
    """Advance the cumulative totals (flight recorder); never raises."""
    try:
        code = int(status)
    except (TypeError, ValueError):
        code = 0
    try:
        duration = float(duration_ms)
    except (TypeError, ValueError):
        duration = 0.0
    with _totals_lock:
        _totals["count"] += 1
        _totals["duration_ms"] += duration
        if 500 <= code < 600:
            _totals["status5xx"] += 1
        elif 400 <= code < 500:
            _totals["status4xx"] += 1


def http_totals() -> dict[str, float]:
    """Snapshot of the cumulative request counters: count, duration_ms, status5xx, status4xx."""
    with _totals_lock:
        return dict(_totals)


def active_request_count() -> int:
    """Number of HTTP requests currently in flight (begin_request without end)."""
    with _active_lock:
        return len(_active_by_id)


def _get_all() -> list[dict]:
    with _buffer_lock:
        return list(_request_buffer)


def begin_request(method: str, path: str, client: str = ""):
    """Register an in-flight HTTP request and return the ``end(status)`` callback.

    The end function removes the request from the in-flight table (what
    ``get_active_requests`` reports) and records it with ``record_request`` using
    its real duration; calling it more than once is a no-op. Thread-safe.
    Wrap your handlers with it::

        end = begin_request(request.method, request.path, request.remote_addr)
        try:
            ...  # handle the request
        finally:
            end(response.status_code)
    """
    global _active_seq
    with _active_lock:
        _active_seq += 1
        req_id = _active_seq
        started = time.time()
        _active_by_id[req_id] = {"method": method, "path": path, "client": client, "started": started}
    done = False

    def end(status: int) -> None:
        nonlocal done
        with _active_lock:
            if done:
                return
            done = True
            _active_by_id.pop(req_id, None)
            finished = time.time()
        record_request(method, path, status, (finished - started) * 1000.0, client)

    return end


def _active_snapshot() -> list[dict]:
    with _active_lock:
        return list(_active_by_id.values())


def _positive_number(value, default: float) -> float:
    """A threshold is honoured only when it is a positive number; else the default."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value) if value > 0 else default


def _iso_utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


@debug_tool(
    "get_active_requests",
    "HTTP requests in flight right now, oldest first, with age; only requests wrapped with "
    "begin_request are tracked. Long-lived entries point at stuck handlers or slow downstream calls",
    {
        "limit": ToolParam("Max requests to return (default 20)", required=False),
        "min_duration_ms": ToolParam("Only requests in flight for at least this long (ms)", required=False),
    },
)
def get_active_requests(limit: int = 20, min_duration_ms: float = 0) -> dict:
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit <= 0:
        limit = 20
    min_ms = _positive_number(min_duration_ms, 0.0)
    now = time.time()
    active = _active_snapshot()
    total = len(active)
    oldest = 0.0
    stuck = 0
    entries: list[dict] = []
    for req in active:
        age_ms = (now - req["started"]) * 1000.0
        oldest = max(oldest, age_ms)
        if age_ms > STUCK_REQUEST_MS:
            stuck += 1
        if age_ms >= min_ms:
            entries.append({
                "method": req["method"],
                "path": req["path"],
                "client": req["client"],
                "age_ms": round(age_ms, 2),
                "started_at": _iso_utc(req["started"]),
            })
    # Oldest first (stable: ties keep start order).
    entries.sort(key=lambda e: -e["age_ms"])
    entries = entries[: int(limit)]
    warnings: list[str] = []
    if stuck > 0:
        warnings.append(f"{stuck} request(s) in flight for more than 30 s")
    return {
        "total": total,
        "oldest_age_ms": round(oldest, 2),
        "requests": entries,
        "tracking_hint": TRACKING_HINT,
        "warnings": warnings,
    }


@debug_tool("get_recent_requests", "Get recent HTTP requests from the in-memory ring buffer")
def get_recent_requests(limit: int = ToolParam("Max results to return (default 50)", required=False, default=50)) -> dict:
    reqs = _get_all()
    n = positive_int(limit, 0)
    if n:
        reqs = reqs[-n:]
    return {"total": len(_request_buffer), "requests": list(reversed(reqs))}


@debug_tool("get_slow_requests", "Get slowest HTTP requests sorted by duration")
def get_slow_requests(threshold_ms: float = ToolParam("Minimum duration in ms (default 0 = all)", required=False, default=0)) -> dict:
    reqs = _get_all()
    threshold = _positive_number(threshold_ms, 0.0)
    if threshold > 0:
        reqs = [r for r in reqs if r["duration_ms"] >= threshold]
    reqs.sort(key=lambda x: -x["duration_ms"])
    return {"count": len(reqs), "requests": reqs[:20]}


@debug_tool("get_error_requests", "Get all error requests (4xx/5xx status codes)")
def get_error_requests() -> dict:
    reqs = [r for r in _get_all() if r["status"] >= 400]
    reqs.sort(key=lambda x: -x["duration_ms"])
    return {"count": len(reqs), "requests": reqs}


@debug_tool("get_request_stats", "Get HTTP request statistics: count, P50/P95/P99 latency, error rate")
def get_request_stats() -> dict:
    import math

    reqs = _get_all()
    if not reqs:
        return {"message": "No requests recorded yet"}

    durations = sorted([r["duration_ms"] for r in reqs])
    n = len(durations)

    def percentile(p: float) -> float:
        idx = min(int(math.ceil(p * n)) - 1, n - 1)
        return round(durations[idx], 2)

    errors = sum(1 for r in reqs if r["status"] >= 400)

    # Group by path
    by_path: dict[str, int] = {}
    for r in reqs:
        by_path[r["path"]] = by_path.get(r["path"], 0) + 1

    return {
        "total_requests": n,
        "error_count": errors,
        "error_rate": f"{errors / n * 100:.1f}%",
        "latency_ms": {
            "min": durations[0],
            "p50": percentile(0.5),
            "p95": percentile(0.95),
            "p99": percentile(0.99),
            "max": durations[-1],
        },
        "top_paths": dict(sorted(by_path.items(), key=lambda x: -x[1])[:10]),
    }
