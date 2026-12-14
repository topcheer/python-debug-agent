"""M8 step 2: the tool contracts of ``docs/design/m8-rules.md`` ("Contracts") for python-debug-agent.

``contracts.json`` lives outside the repository (the workspace root is not a git repository
and CI cannot see it), so each test names the common keys of its contract here. Every
contracted tool is run through the registry with its default arguments and nothing
registered in the process: each common key must be present then (an empty list, null, or a
message that says why there is nothing to report and how to register something). That is
what the leader's key dump (rule K9) checks.
"""

from __future__ import annotations

import json
import math
import sys
import threading
import time
import types
from datetime import datetime

import pytest

from debug_agent import inspectors  # noqa: F401 - registers the built-in tools
from debug_agent.inspectors import (
    config_inspector,
    cpu_profile_inspector,
    health_inspector,
    locks_inspector,
    logging_inspector,
    pool_inspector,
    redis as redis_inspector,
    scheduler_inspector,
    security_inspector,
)
from debug_agent.tool_registry import registry


def _missing_keys(result: dict, common: list[str]) -> list[str]:
    return [key for key in common if key not in result]


def _schema_params(tool_name: str) -> tuple[set[str], set[str]]:
    """The parameter names the model sees, and which of them are required (rule K8)."""
    schema = registry.get(tool_name).schema()["function"]["parameters"]
    return set(schema.get("properties", {})), set(schema.get("required", []))


class _FakeQueuePool:
    """The surface of a SQLAlchemy QueuePool that the pool inspector reads."""

    def __init__(self, size=5, checkedin=4, checkedout=1, overflow=0, max_overflow=10, waiting=None):
        self._size, self._checkedin, self._checkedout, self._overflow = size, checkedin, checkedout, overflow
        self._max_overflow, self._timeout, self._waiting = max_overflow, 30, waiting
        self._pool = types.SimpleNamespace(maxsize=size)  # the idle queue of a QueuePool

    def size(self):
        return self._size

    def checkedin(self):
        return self._checkedin

    def checkedout(self):
        return self._checkedout

    def overflow(self):
        return self._overflow

    def waiting(self):
        if self._waiting is None:
            raise NotImplementedError  # what a QueuePool of SQLAlchemy 1.x does
        return self._waiting


@pytest.fixture
def clean_pools():
    """No pool registered before, none left after."""
    saved_pools, saved_meta = dict(pool_inspector._registered_pools), dict(pool_inspector._pool_meta)
    pool_inspector._registered_pools.clear()
    pool_inspector._pool_meta.clear()
    try:
        yield
    finally:
        pool_inspector._registered_pools.clear()
        pool_inspector._registered_pools.update(saved_pools)
        pool_inspector._pool_meta.clear()
        pool_inspector._pool_meta.update(saved_meta)


# ---------- detect_pool_leaks ----------

DETECT_POOL_LEAKS_KEYS = ["leak_detected", "threshold_seconds", "pools", "message"]
DETECT_POOL_LEAK_POOL_KEYS = ["name", "leak_detected", "risk_level", "issues", "long_held_connections", "stats"]
DETECT_POOL_LEAK_ISSUE_KEYS = ["type", "severity", "message"]
DETECT_POOL_LEAK_STAT_KEYS = ["total", "idle", "active", "waiting", "max"]


def test_m8_detect_pool_leaks_default_args_nothing_registered(clean_pools):
    result = registry.execute("detect_pool_leaks", {})
    assert not _missing_keys(result, DETECT_POOL_LEAKS_KEYS)
    assert result["leak_detected"] is False
    assert result["threshold_seconds"] == 30
    assert result["pools"] == []
    assert "register_pool" in result["message"]
    # Keys the tool returned before M8 stay.
    assert result["pools_inspected"] == 0
    assert result["leaks_suspected"] == 0


def test_m8_detect_pool_leaks_reports_every_pool_with_its_keys(clean_pools):
    import time

    leaky, healthy = _FakeQueuePool(size=4, checkedin=1, checkedout=3), _FakeQueuePool(waiting=2)
    pool_inspector.register_pool("leaky", leaky)
    pool_inspector.register_pool("healthy", healthy)
    pool_inspector.record_pool_checkout(healthy, conn_id="h-1")  # instrumented, held for a moment only
    pool_inspector.record_pool_checkout(leaky, conn_id="c-1")
    pool_inspector._pool_meta[id(leaky)]["checkouts"][0]["ts"] = time.time() - 95
    pool_inspector.record_pool_checkout(leaky, conn_id="c-2")  # held for a moment only

    result = registry.execute("detect_pool_leaks", {})
    assert result["leak_detected"] is True
    assert result["pools_inspected"] == 2
    assert result["leaks_suspected"] == 1
    by_name = {pool["name"]: pool for pool in result["pools"]}
    assert sorted(by_name) == ["healthy", "leaky"]

    leak = by_name["leaky"]
    assert not _missing_keys(leak, DETECT_POOL_LEAK_POOL_KEYS)
    assert leak["leak_detected"] is True
    assert leak["risk_level"] == "high"
    assert leak["leak_suspected"] is True  # the key the tool had before M8
    assert leak["type"] == "_FakeQueuePool" and leak["checked_out"] == 3 and leak["long_held_count"] == 1
    held = leak["long_held_connections"]
    assert [(c["conn_id"], c["held_seconds"] > 90, c["thread"]) for c in held] == [("c-1", True, "MainThread")]
    assert leak["issues"] and all(not _missing_keys(issue, DETECT_POOL_LEAK_ISSUE_KEYS) for issue in leak["issues"])
    assert {issue["type"] for issue in leak["issues"]} >= {"long_held_connection"}
    assert not _missing_keys(leak["stats"], DETECT_POOL_LEAK_STAT_KEYS)
    assert leak["stats"] == {"total": 4, "idle": 1, "active": 3, "waiting": None, "max": 14}

    ok = by_name["healthy"]
    assert ok["leak_detected"] is False
    assert ok["risk_level"] == "low"  # one connection out, nothing known about how long
    assert ok["long_held_connections"] == []  # instrumented, and no long hold
    assert ok["stats"] == {"total": 5, "idle": 4, "active": 1, "waiting": 2, "max": 15}
    assert ok["issues"] and all(issue["severity"] == "low" for issue in ok["issues"])


def test_m8_detect_pool_leaks_without_checkout_times_says_so(clean_pools):
    pool = _FakeQueuePool(checkedout=2)
    pool_inspector.register_pool("plain", pool)  # no record_pool_checkout call: no checkout times

    (pool_result,) = registry.execute("detect_pool_leaks", {})["pools"]
    assert pool_result["long_held_connections"] is None  # the driver reports no checkout time
    assert pool_result["long_held_count"] == 0
    assert pool_result["leak_detected"] is False
    assert pool_result["risk_level"] == "low"
    assert any(issue["type"] == "no_checkout_times" for issue in pool_result["issues"])


def test_m8_detect_pool_leaks_pool_name_selects_one_pool(clean_pools):
    import time

    leaky = _FakeQueuePool()
    pool_inspector.register_pool("leaky", leaky)
    pool_inspector.register_pool("other", _FakeQueuePool())
    pool_inspector.record_pool_checkout(leaky, conn_id="c-1")
    pool_inspector._pool_meta[id(leaky)]["checkouts"][0]["ts"] = time.time() - 60

    only = registry.execute("detect_pool_leaks", {"pool_name": "leaky"})
    assert [pool["name"] for pool in only["pools"]] == ["leaky"]
    assert only["pools_inspected"] == 1 and only["leak_detected"] is True

    unknown = registry.execute("detect_pool_leaks", {"pool_name": "no-such-pool"})
    assert not _missing_keys(unknown, DETECT_POOL_LEAKS_KEYS)
    assert unknown["pools"] == [] and unknown["leak_detected"] is False
    assert "no-such-pool" in unknown["message"] and "register_pool" in unknown["message"]
    assert unknown["error"]  # the answer the tool gave before M8 for an unknown name


def test_m8_detect_pool_leaks_threshold_parameter_and_schema(clean_pools):
    import time

    pool = _FakeQueuePool()
    pool_inspector.register_pool("p", pool)
    pool_inspector.record_pool_checkout(pool, conn_id="c-1")
    pool_inspector._pool_meta[id(pool)]["checkouts"][0]["ts"] = time.time() - 45

    assert registry.execute("detect_pool_leaks", {"threshold_seconds": 10})["leak_detected"] is True
    assert registry.execute("detect_pool_leaks", {"threshold_seconds": 120})["leak_detected"] is False
    assert registry.execute("detect_pool_leaks", {"threshold_seconds": 0})["threshold_seconds"] == 30

    properties, required = _schema_params("detect_pool_leaks")
    assert properties == {"pool_name", "threshold_seconds"} and required == set()


# ---------- get_pool_wait_stats ----------

POOL_WAIT_KEYS = ["pool_count", "pools", "message"]
POOL_WAIT_POOL_KEYS = [
    "name", "sample_count", "wait_count", "avg_wait_ms", "min_wait_ms", "max_wait_ms",
    "p95_wait_ms", "timeout_count", "threads_waiting", "estimated",
]


def test_m8_pool_wait_stats_default_args_nothing_registered(clean_pools):
    result = registry.execute("get_pool_wait_stats", {})
    assert not _missing_keys(result, POOL_WAIT_KEYS)
    assert result["pool_count"] == 0 and result["pools"] == []
    assert "register_pool" in result["message"]


def test_m8_pool_wait_stats_measured_waits(clean_pools):
    pool = _FakeQueuePool(waiting=3)
    pool_inspector.register_pool("db", pool)
    for i in range(25):
        pool_inspector.record_pool_wait(pool, float(i + 1))  # 1 .. 25 ms

    result = registry.execute("get_pool_wait_stats", {})
    assert not _missing_keys(result, POOL_WAIT_KEYS)
    assert result["message"] is None
    (entry,) = result["pools"]
    assert not _missing_keys(entry, POOL_WAIT_POOL_KEYS)
    assert entry["sample_count"] == 25
    assert entry["wait_count"] is None  # the driver counts no waits; the samples are instrumented
    assert entry["avg_wait_ms"] == 13.0 and entry["min_wait_ms"] == 1.0 and entry["max_wait_ms"] == 25.0
    assert entry["p95_wait_ms"] == 24.0  # nearest rank: the 24th of 25 sorted samples
    assert entry["timeout_count"] is None
    assert entry["threads_waiting"] == 3
    assert entry["estimated"] is False
    assert entry["last_wait_ms"] == 25.0  # the key the tool had before M8


def test_m8_pool_wait_stats_few_and_no_samples(clean_pools):
    few, none = _FakeQueuePool(), _FakeQueuePool()
    pool_inspector.register_pool("few", few)
    pool_inspector.register_pool("none", none)
    for i in range(5):
        pool_inspector.record_pool_wait(few, 2.0 * (i + 1))

    by_name = {entry["name"]: entry for entry in registry.execute("get_pool_wait_stats", {})["pools"]}
    assert by_name["few"]["sample_count"] == 5 and by_name["few"]["p95_wait_ms"] is None  # under 20 samples
    nothing = by_name["none"]
    assert not _missing_keys(nothing, POOL_WAIT_POOL_KEYS)
    assert nothing["sample_count"] == 0
    assert nothing["avg_wait_ms"] is None and nothing["min_wait_ms"] is None and nothing["max_wait_ms"] is None
    assert nothing["p95_wait_ms"] is None and nothing["estimated"] is False
    assert "record_pool_wait" in nothing["message"]


def test_m8_pool_wait_stats_pool_name_and_schema(clean_pools):
    pool_inspector.register_pool("db", _FakeQueuePool())
    pool_inspector.register_pool("other", _FakeQueuePool())
    pool_inspector.record_pool_wait(pool_inspector._registered_pools["db"], 4.0)

    only = registry.execute("get_pool_wait_stats", {"pool_name": "db"})
    assert [entry["name"] for entry in only["pools"]] == ["db"] and only["pool_count"] == 1
    assert only["pools"][0]["avg_wait_ms"] == 4.0

    unknown = registry.execute("get_pool_wait_stats", {"pool_name": "no-such-pool"})
    assert not _missing_keys(unknown, POOL_WAIT_KEYS)
    assert unknown["pool_count"] == 0 and unknown["pools"] == []
    assert "no-such-pool" in unknown["message"] and unknown["error"]

    properties, required = _schema_params("get_pool_wait_stats")
    assert properties == {"pool_name", "name"} and required == set()


def test_m8_pool_wait_stats_p95_is_the_nearest_rank():
    from debug_agent.inspectors.pool_inspector import _percentile

    samples = [float(i) for i in range(1, 101)]
    assert _percentile(samples, 0.95) == 95.0
    assert _percentile([1.0, 2.0, 3.0, 4.0], 0.95) == 4.0
    assert math.isnan(_percentile([], 0.95))


# ---------- get_active_sessions ----------

ACTIVE_SESSION_KEYS = ["total_sessions", "stores", "message"]
ACTIVE_SESSION_STORE_KEYS = ["name", "active_count", "sessions", "error"]
ACTIVE_SESSION_ENTRY_KEYS = ["session_id", "user", "created_at", "expires_at"]


@pytest.fixture
def clean_session_stores():
    # Bound at import time: the module object the registered tool function reads its registries from
    # (test_hardening_unit.py re-imports the package, which makes a lazy import a different module).
    saved = dict(security_inspector._session_stores)
    security_inspector._session_stores.clear()
    try:
        yield security_inspector
    finally:
        security_inspector._session_stores.clear()
        security_inspector._session_stores.update(saved)


def test_m8_active_sessions_default_args_nothing_registered(clean_session_stores):
    result = registry.execute("get_active_sessions", {})
    assert not _missing_keys(result, ACTIVE_SESSION_KEYS)
    assert result["total_sessions"] == 0 and result["stores"] == [] and result["sessions"] == []
    assert "register_session_store" in result["message"]


def test_m8_active_sessions_lists_every_store_with_its_sessions(clean_session_stores):
    def backend():
        return [
            {"session_id": "raw-session-1", "user": "alice", "created": 1700000000, "expires_at": "2026-12-14T10:00:00+00:00"},
            {"id": "raw-session-2", "user": "bob", "created_at": "2026-12-01T08:30:00Z"},
        ]

    class Unsupported:
        pass

    clean_session_stores.register_session_store("web", backend)
    clean_session_stores.register_session_store("mobile", Unsupported())

    result = registry.execute("get_active_sessions", {})
    assert not _missing_keys(result, ACTIVE_SESSION_KEYS)
    assert result["message"] is None
    assert result["total_sessions"] == 2  # the flat list stays
    assert [s["session_id"] for s in result["sessions"]] == [s["session_id"] for s in result["stores"][0]["sessions"]]

    web, mobile = result["stores"]
    assert not _missing_keys(web, ACTIVE_SESSION_STORE_KEYS)
    assert web["name"] == "web" and web["active_count"] == 2 and web["error"] is None
    first, second = web["sessions"]
    assert not _missing_keys(first, ACTIVE_SESSION_ENTRY_KEYS) and not _missing_keys(second, ACTIVE_SESSION_ENTRY_KEYS)
    assert len(first["session_id"]) == 8 and all(c in "0123456789abcdef" for c in first["session_id"])  # hashed
    assert "raw-session-1" not in json.dumps(result)
    assert first["user"] == "alice" and first["created_at"] == "2023-11-14T22:13:20+00:00"
    assert first["expires_at"] == "2026-12-14T10:00:00+00:00"
    assert second["user"] == "bob" and second["created_at"] == "2026-12-01T08:30:00Z" and second["expires_at"] is None

    assert mobile == {"name": "mobile", "active_count": None, "sessions": None, "error": "Unsupported session store interface"}


def test_m8_active_sessions_store_name_selects_one_store(clean_session_stores):
    clean_session_stores.register_session_store("a", lambda: [{"session_id": "s-1", "user": "u"}])
    clean_session_stores.register_session_store("b", lambda: [])

    only = registry.execute("get_active_sessions", {"store_name": "a"})
    assert [store["name"] for store in only["stores"]] == ["a"] and only["total_sessions"] == 1

    unknown = registry.execute("get_active_sessions", {"store_name": "no-such-store"})
    assert not _missing_keys(unknown, ACTIVE_SESSION_KEYS)
    assert unknown["stores"] == [] and unknown["total_sessions"] == 0
    assert "no-such-store" in unknown["message"] and "register_session_store" in unknown["message"]

    properties, required = _schema_params("get_active_sessions")
    assert properties == {"store_name"} and required == set()


# ---------- get_cors_config ----------

CORS_KEYS = [
    "detected", "source", "origins", "allow_all_origins", "methods", "headers",
    "expose_headers", "allow_credentials", "max_age", "message",
]


@pytest.fixture
def clean_cors(monkeypatch):
    saved = dict(security_inspector._auth_configs)
    security_inspector._auth_configs.clear()
    monkeypatch.delenv("DEBUG_AGENT_CORS_ORIGIN", raising=False)
    monkeypatch.delenv("DEBUG_AGENT_API_KEY", raising=False)
    try:
        yield security_inspector
    finally:
        security_inspector._auth_configs.clear()
        security_inspector._auth_configs.update(saved)


def test_m8_cors_config_default_args_describe_the_agent_policy(clean_cors):
    result = registry.execute("get_cors_config", {})
    assert not _missing_keys(result, CORS_KEYS)
    assert result["detected"] is True and result["source"] == "debug-agent"
    assert result["origins"] == ["*"] and result["allow_all_origins"] is True
    assert result["methods"] == ["GET", "POST", "OPTIONS"]
    assert result["headers"] == ["CONTENT-TYPE", "AUTHORIZATION", "X-API-KEY"]
    assert result["allow_credentials"] is False and result["max_age"] is None
    assert "register_auth_config" in result["message"]
    # Keys the tool returned before M8 stay.
    assert result["allow_all"] is True and result["supports_credentials"] is False and result["resources"] is None
    assert not _missing_keys(result["python"], ["cors_origin", "same_origin_only_when_api_key", "headers_emitted"])


def test_m8_cors_config_registered_policy(clean_cors):
    clean_cors.register_auth_config("cors", {
        "origins": ["https://app.example.com", "*"],
        "methods": ["get", "post"],
        "allow_headers": ["x-requested-with"],
        "expose_headers": ["x-total"],
        "supports_credentials": True,
        "max_age": 600,
    })

    result = registry.execute("get_cors_config", {})
    assert not _missing_keys(result, CORS_KEYS)
    assert result["detected"] is True and result["source"] == "register_auth_config"
    assert result["origins"] == ["https://app.example.com", "*"] and result["allow_all_origins"] is True
    assert result["methods"] == ["GET", "POST"] and result["headers"] == ["X-REQUESTED-WITH"]
    assert result["expose_headers"] == ["X-TOTAL"] and result["allow_credentials"] is True
    assert result["max_age"] == 600 and result["message"] is None
    assert result["supports_credentials"] is True and result["allow_all"] is None


def test_m8_cors_config_agent_policy_with_an_origin_and_a_key(clean_cors, monkeypatch):
    monkeypatch.setenv("DEBUG_AGENT_CORS_ORIGIN", "https://ops.example.com")
    monkeypatch.setenv("DEBUG_AGENT_API_KEY", "secret")
    result = registry.execute("get_cors_config", {})
    assert result["origins"] == ["https://ops.example.com"] and result["allow_all_origins"] is False
    assert result["python"] == {"cors_origin": "https://ops.example.com", "same_origin_only_when_api_key": False, "headers_emitted": True}

    monkeypatch.delenv("DEBUG_AGENT_CORS_ORIGIN")
    result = registry.execute("get_cors_config", {})
    assert result["python"]["same_origin_only_when_api_key"] is True and result["python"]["headers_emitted"] is False

    properties, required = _schema_params("get_cors_config")
    assert properties == set() and required == set()


# ---------- get_redis_latency ----------

REDIS_LATENCY_KEYS = ["client_count", "clients", "message"]
REDIS_LATENCY_CLIENT_KEYS = [
    "name", "samples", "successful_pings", "failed_pings", "min_ms", "avg_ms", "max_ms", "error", "budget_exceeded",
]


class _FastRedis:
    def ping(self):
        return True


class _HangingRedis:
    def ping(self):
        raise ConnectionError("connection refused")


@pytest.fixture
def clean_redis(monkeypatch):
    saved = dict(redis_inspector._registered_redis_clients)
    redis_inspector._registered_redis_clients.clear()
    monkeypatch.setattr(redis_inspector, "_redis_available", lambda: True)
    try:
        yield redis_inspector
    finally:
        redis_inspector._registered_redis_clients.clear()
        redis_inspector._registered_redis_clients.update(saved)


def test_m8_redis_latency_default_args_nothing_registered(clean_redis):
    result = registry.execute("get_redis_latency", {})
    assert not _missing_keys(result, REDIS_LATENCY_KEYS)
    assert result["client_count"] == 0 and result["clients"] == []
    assert result["registered_count"] == 0  # the key the tool had before M8
    assert "register_redis_client" in result["message"]


def test_m8_redis_latency_without_redis_py(monkeypatch):
    monkeypatch.setattr(redis_inspector, "_redis_available", lambda: False)
    result = registry.execute("get_redis_latency", {})
    assert not _missing_keys(result, REDIS_LATENCY_KEYS)
    assert result["error"] == "redis-py is not installed"  # the answer the tool gave before M8
    assert result["client_count"] == 0 and result["clients"] == [] and result["registered_count"] == 0
    assert "redis" in result["message"]


def test_m8_redis_latency_measures_each_client(clean_redis):
    clean_redis.register_redis_client("fast", _FastRedis())
    clean_redis.register_redis_client("down", _HangingRedis())

    result = registry.execute("get_redis_latency", {"samples": 5})
    assert not _missing_keys(result, REDIS_LATENCY_KEYS)
    assert result["message"] is None and result["client_count"] == 2 and result["registered_count"] == 2
    by_name = {entry["name"]: entry for entry in result["clients"]}
    assert sorted(by_name) == ["down", "fast"]

    fast = by_name["fast"]
    assert not _missing_keys(fast, REDIS_LATENCY_CLIENT_KEYS)
    assert fast["samples"] == 5 and fast["successful_pings"] == 5 and fast["failed_pings"] == 0
    assert fast["errors"] == 0  # the key the tool had before M8
    assert fast["min_ms"] <= fast["avg_ms"] <= fast["max_ms"] and fast["max_ms"] >= 0
    assert all(round(v, 3) == v for v in (fast["min_ms"], fast["avg_ms"], fast["max_ms"]))  # 3 decimals
    assert fast["error"] is None and fast["budget_exceeded"] is False

    down = by_name["down"]
    assert not _missing_keys(down, REDIS_LATENCY_CLIENT_KEYS)
    assert down["samples"] == 0 and down["successful_pings"] == 0 and down["failed_pings"] == 5 and down["errors"] == 5
    assert down["min_ms"] is None and down["avg_ms"] is None and down["max_ms"] is None
    assert down["error"] == "All PING attempts failed" and down["budget_exceeded"] is False


def test_m8_redis_latency_client_name_and_schema(clean_redis):
    clean_redis.register_redis_client("a", _FastRedis())
    clean_redis.register_redis_client("b", _FastRedis())

    only = registry.execute("get_redis_latency", {"client_name": "a", "samples": 2})
    assert [entry["name"] for entry in only["clients"]] == ["a"]
    assert only["client_count"] == 2 and only["registered_count"] == 2  # every registered client counts
    assert only["clients"][0]["samples"] == 2

    unknown = registry.execute("get_redis_latency", {"client_name": "no-such-client"})
    assert not _missing_keys(unknown, REDIS_LATENCY_KEYS)
    assert unknown["clients"] == [] and "no-such-client" in unknown["message"]
    assert "register_redis_client" in unknown["message"]

    properties, required = _schema_params("get_redis_latency")
    assert properties == {"client_name", "samples"} and required == set()


# ---------- get_job_history ----------

JOB_HISTORY_KEYS = ["job_count", "jobs", "available", "message"]
JOB_HISTORY_JOB_KEYS = [
    "job_name", "total_runs", "successful", "failed", "avg_duration_ms", "last_run", "last_status", "last_error", "history",
]
JOB_HISTORY_ENTRY_KEYS = ["started_at", "duration_ms", "status", "error"]


@pytest.fixture
def clean_jobs():
    saved = {name: dict(job) for name, job in scheduler_inspector._scheduled_jobs.items()}
    scheduler_inspector._scheduled_jobs.clear()
    try:
        yield scheduler_inspector
    finally:
        scheduler_inspector._scheduled_jobs.clear()
        scheduler_inspector._scheduled_jobs.update(saved)


def test_m8_job_history_default_args_nothing_registered(clean_jobs):
    result = registry.execute("get_job_history", {})
    assert not _missing_keys(result, JOB_HISTORY_KEYS)
    assert result["job_count"] == 0 and result["jobs"] == [] and result["available"] is None
    assert "register_scheduled_job" in result["message"]


def test_m8_job_history_reports_every_registered_job(clean_jobs):
    clean_jobs.register_scheduled_job("cleanup", "every 30s", job_fn=lambda: "ok")
    clean_jobs.register_scheduled_job("report", "daily")

    def boom():
        raise RuntimeError("report failed: disk full")

    clean_jobs.register_scheduled_job("boom", "hourly", job_fn=boom)
    clean_jobs.record_job_run("report", "success", details="done")            # no duration known
    clean_jobs.record_job_run("report", "failed", details="Traceback: lost")  # no duration known
    clean_jobs.run_job("cleanup")
    with pytest.raises(RuntimeError):
        clean_jobs.run_job("boom")

    result = registry.execute("get_job_history", {})
    assert not _missing_keys(result, JOB_HISTORY_KEYS)
    assert result["message"] is None and result["job_count"] == 3
    by_name = {job["job_name"]: job for job in result["jobs"]}
    assert sorted(by_name) == ["boom", "cleanup", "report"]

    cleanup = by_name["cleanup"]
    assert not _missing_keys(cleanup, JOB_HISTORY_JOB_KEYS)
    assert cleanup["total_runs"] == 1 and cleanup["successful"] == 1 and cleanup["failed"] == 0
    assert cleanup["last_status"] == "success" and cleanup["last_error"] is None
    assert datetime.fromisoformat(cleanup["last_run"]).utcoffset() is not None  # RFC 3339 with an offset
    assert cleanup["avg_duration_ms"] >= 0
    (run,) = cleanup["history"]
    assert not _missing_keys(run, JOB_HISTORY_ENTRY_KEYS)
    assert run["status"] == "success" and run["error"] is None and run["duration_ms"] >= 0
    assert run["started_at"] <= cleanup["last_run"] and run["details"] == "ok"  # the key the entry had before
    assert cleanup["schedule"] == "every 30s"  # the key the tool had before M8

    report = by_name["report"]
    assert report["total_runs"] == 2 and report["successful"] == 1 and report["failed"] == 1
    assert report["avg_duration_ms"] is None  # no run of this job reported a duration
    assert report["last_status"] == "failed" and report["last_error"] == "Traceback: lost"
    assert [run["status"] for run in report["history"]] == ["failed", "success"]  # newest first
    assert all(run["duration_ms"] is None for run in report["history"])

    failed = by_name["boom"]
    assert failed["successful"] == 0 and failed["failed"] == 1
    assert "disk full" in failed["last_error"] and "disk full" in failed["history"][0]["error"]


def test_m8_job_history_job_name_limit_and_unknown_name(clean_jobs):
    clean_jobs.register_scheduled_job("a", "*/5 * * * *")
    clean_jobs.register_scheduled_job("b", "daily")
    for i in range(30):
        clean_jobs.record_job_run("a", "success", details=f"run {i}", duration_ms=2.0)

    only = registry.execute("get_job_history", {"job_name": "a", "limit": 5})
    assert not _missing_keys(only, JOB_HISTORY_KEYS)
    assert only["job_count"] == 1 and [job["job_name"] for job in only["jobs"]] == ["a"]
    (job,) = only["jobs"]
    assert job["total_runs"] == 30 and len(job["history"]) == 5 and job["history"][0]["details"] == "run 29"
    assert job["avg_duration_ms"] == 2.0
    # The keys the tool returned before M8, when a job name was given.
    assert only["job_name"] == "a" and only["schedule"] == "*/5 * * * *" and only["total_runs"] == 30
    assert only["last_status"] == "success" and len(only["history"]) == 5 and only["last_run"] == job["last_run"]

    assert len(registry.execute("get_job_history", {"job_name": "a"})["jobs"][0]["history"]) == 30
    assert len(registry.execute("get_job_history", {"job_name": "a", "limit": 2000})["jobs"][0]["history"]) == 30
    assert len(registry.execute("get_job_history", {"job_name": "a", "limit": 0})["jobs"][0]["history"]) == 30

    unknown = registry.execute("get_job_history", {"job_name": "no-such-job"})
    assert not _missing_keys(unknown, JOB_HISTORY_KEYS)
    assert unknown["error"] == "No custom job registered for 'no-such-job'"  # the answer the tool gave before M8
    assert unknown["available"] == ["a", "b"] and unknown["job_count"] == 2 and unknown["jobs"] == []
    assert "no-such-job" in unknown["message"] and "register_scheduled_job" in unknown["message"]

    properties, required = _schema_params("get_job_history")
    assert properties == {"job_name", "limit"} and required == set()


# ---------- get_health_detail ----------

HEALTH_DETAIL_KEYS = ["name", "status", "latency_ms", "details", "available", "error", "timestamp"]


@pytest.fixture
def clean_health():
    saved = dict(health_inspector._health_checks)
    health_inspector._health_checks.clear()
    try:
        yield health_inspector
    finally:
        health_inspector._health_checks.clear()
        health_inspector._health_checks.update(saved)


def test_m8_health_detail_unknown_component(clean_health):
    result = registry.execute("get_health_detail", {"component_name": "m8-no-such-check"})  # the sample_args of the contract
    assert not _missing_keys(result, HEALTH_DETAIL_KEYS)
    assert result["name"] == "m8-no-such-check"
    assert result["status"] is None and result["latency_ms"] is None and result["details"] is None
    assert result["available"] == [] and result["timestamp"] is None
    assert result["error"] == "No health check registered for 'm8-no-such-check'"  # the answer the tool gave before M8
    assert "register_health_check" in result["message"]


def test_m8_health_detail_runs_the_check(clean_health):
    @clean_health.register_health_check("database")
    def check_database():
        return {"status": "DEGRADED", "details": {"latency_ms": 2.1}}

    @clean_health.register_health_check("raw")
    def check_raw():
        return {"status": "WARN", "details": "slow"}

    @clean_health.register_health_check("truthy")
    def check_truthy():
        return True

    @clean_health.register_health_check("broken")
    def check_broken():
        raise ConnectionError("refused")

    result = registry.execute("get_health_detail", {"component_name": "database"})
    assert not _missing_keys(result, HEALTH_DETAIL_KEYS)
    assert result["name"] == "database" and result["status"] == "DEGRADED"
    assert result["details"] == {"latency_ms": 2.1} and result["latency_ms"] >= 0
    assert result["error"] is None and result["available"] is None
    assert datetime.fromisoformat(result["timestamp"]).utcoffset() is not None

    raw = registry.execute("get_health_detail", {"component_name": "raw"})
    assert raw["status"] is None  # not one of UP, DOWN, DEGRADED
    assert raw["python"] == {"status_text": "WARN"} and raw["details"] == "slow"

    truthy = registry.execute("get_health_detail", {"component_name": "truthy"})
    assert truthy["status"] == "UP" and truthy["details"] is True and truthy["error"] is None

    broken = registry.execute("get_health_detail", {"component_name": "broken"})
    assert broken["status"] == "DOWN" and "refused" in broken["error"]
    assert broken["details"] is None and datetime.fromisoformat(broken["timestamp"]).utcoffset() is not None

    # The sibling tool keeps its behaviour: every component, overall status.
    status = registry.execute("get_health_status", {})
    assert status["overall"] == "DOWN" and status["components_checked"] == 4
    assert {component["status"] for component in status["components"]} == {"UP", "DOWN", "DEGRADED"}  # raw text mapped as before

    properties, required = _schema_params("get_health_detail")
    assert properties == {"component_name"} and required == set()  # a call without the name still gets the shape


def test_m8_health_detail_default_args_nothing_registered(clean_health):
    # The engine must not reject the call before the tool runs: the model gets every key.
    result = registry.execute("get_health_detail", {})
    assert not _missing_keys(result, HEALTH_DETAIL_KEYS)
    assert result["name"] is None and result["status"] is None and result["available"] == []
    assert result["error"] == "component_name is required"  # the engine's text; the tool explains under message
    assert "register_health_check" in result["message"]


# ---------- get_config_sources ----------

CONFIG_SOURCE_KEYS = ["count", "configs", "config_name", "hint", "message"]


@pytest.fixture
def clean_configs():
    saved_cfg, saved_src = dict(config_inspector._registered_configs), dict(config_inspector._config_sources)
    config_inspector._registered_configs.clear()
    config_inspector._config_sources.clear()
    try:
        yield config_inspector
    finally:
        config_inspector._registered_configs.clear()
        config_inspector._registered_configs.update(saved_cfg)
        config_inspector._config_sources.clear()
        config_inspector._config_sources.update(saved_src)


def test_m8_config_sources_default_args_nothing_registered(clean_configs):
    result = registry.execute("get_config_sources", {})
    assert not _missing_keys(result, CONFIG_SOURCE_KEYS)
    assert result["count"] == 0 and result["configs"] == {}
    assert result["config_name"] is None and result["name"] is None
    assert "register_config" in result["message"] and "register_config" in result["hint"]


def test_m8_config_sources_every_config_and_one(clean_configs):
    clean_configs.register_config("app", {"DEBUG": False, "RETRIES": 3, "TIMEOUT": 30}, sources={"DEBUG": "env", "TIMEOUT": "file"})
    clean_configs.register_config("other", {"A": 1})  # no sources given

    every = registry.execute("get_config_sources", {})
    assert not _missing_keys(every, CONFIG_SOURCE_KEYS)
    assert every["count"] == 2 and every["message"] is None and every["config_name"] is None
    assert every["configs"] == {
        "app": {"DEBUG": "env", "RETRIES": "default", "TIMEOUT": "file"},
        "other": {"A": "default"},
    }

    one = registry.execute("get_config_sources", {"config_name": "app"})
    assert not _missing_keys(one, CONFIG_SOURCE_KEYS)
    assert one["count"] == 1 and one["config_name"] == "app" and one["name"] == "app"
    assert one["configs"] == {"app": {"DEBUG": "env", "RETRIES": "default", "TIMEOUT": "file"}}
    assert one["sources"] == one["configs"]["app"]  # the key the tool returned before M8 for one config

    by_old_name = registry.execute("get_config_sources", {"name": "other"})
    assert by_old_name["config_name"] == "other" and by_old_name["configs"] == {"other": {"A": "default"}}

    unknown = registry.execute("get_config_sources", {"config_name": "no-such-config"})
    assert not _missing_keys(unknown, CONFIG_SOURCE_KEYS)
    assert unknown["error"] == "No config registered with name 'no-such-config'"  # the answer the tool gave before M8
    assert unknown["count"] == 0 and unknown["configs"] == {} and unknown["config_name"] == "no-such-config"
    assert "register_config" in unknown["message"]

    properties, required = _schema_params("get_config_sources")
    assert properties == {"config_name", "name"} and required == set()


# ---------- get_routes ----------

ROUTES_KEYS = ["framework", "route_count", "routes", "message"]
ROUTE_KEYS = ["framework", "path", "methods", "name"]


@pytest.fixture
def route_apps(monkeypatch):
    """Registered and module-level apps of several frameworks; nothing left after the test."""
    import sys

    from debug_agent.inspectors import fastapi_ext

    saved_apps = dict(fastapi_ext._registered_apps)
    fastapi_ext._registered_apps.clear()
    saved_modules = {name: sys.modules.get(name) for name in ("m8_routes_flask_app", "m8_routes_starlette_app")}
    try:
        yield fastapi_ext
    finally:
        fastapi_ext._registered_apps.clear()
        fastapi_ext._registered_apps.update(saved_apps)
        for name, mod in saved_modules.items():
            sys.modules.pop(name, None)
            if mod is not None:
                sys.modules[name] = mod


def _flask_app():
    import flask

    app = flask.Flask("m8app", static_folder=None)  # no automatic static route

    @app.route("/users/<int:uid>")
    def user(uid):
        return str(uid)

    @app.route("/orders", methods=["post", "GET"])
    def orders():
        return "[]"

    return app


def test_m8_routes_default_args_no_app(route_apps):
    result = registry.execute("get_routes", {})
    assert not _missing_keys(result, ROUTES_KEYS)
    assert result["framework"] is None and result["route_count"] == 0 and result["routes"] == []
    assert "register_fastapi_app" in result["message"]


def test_m8_routes_lists_every_framework(route_apps):
    import sys
    import types

    import fastapi
    from starlette.applications import Starlette
    from starlette.routing import Route

    flask_module = types.ModuleType("m8_routes_flask_app")
    flask_module.app = _flask_app()
    sys.modules["m8_routes_flask_app"] = flask_module

    api = fastapi.FastAPI()

    @api.get("/items/{item_id}")
    def read_item(item_id: int):
        return {"item_id": item_id}

    route_apps.register_fastapi_app("api", api)

    async def healthz(request):
        return b"ok"

    starlette_module = types.ModuleType("m8_routes_starlette_app")
    starlette_module.app = Starlette(routes=[Route("/healthz", healthz, methods=["GET", "HEAD"])])
    sys.modules["m8_routes_starlette_app"] = starlette_module

    result = registry.execute("get_routes", {})
    assert not _missing_keys(result, ROUTES_KEYS)
    assert result["message"] is None
    assert result["framework"] is None  # routes come from several frameworks
    assert result["route_count"] == len(result["routes"]) and result["route_count"] >= 4  # the frameworks add routes of their own
    by_framework = {}
    for route in result["routes"]:
        assert not _missing_keys(route, ROUTE_KEYS)
        by_framework.setdefault(route["framework"], []).append(route)
    assert set(by_framework) == {"fastapi", "flask", "starlette"}

    item = next(r for r in by_framework["fastapi"] if r["path"] == "/items/{item_id}")
    assert item == {"framework": "fastapi", "path": "/items/{item_id}", "methods": ["GET"], "name": "read_item", "endpoint": "read_item"}

    users = next(r for r in by_framework["flask"] if r["path"] == "/users/<int:uid>")
    assert users == {"framework": "flask", "path": "/users/<int:uid>", "methods": ["GET"], "name": "user", "endpoint": "user"}
    orders = next(r for r in by_framework["flask"] if r["path"] == "/orders")
    assert orders["methods"] == ["GET", "POST"]  # upper case, sorted, without the automatic HEAD and OPTIONS

    (healthz_route,) = by_framework["starlette"]
    assert healthz_route == {"framework": "starlette", "path": "/healthz", "methods": ["GET", "HEAD"], "name": "healthz", "endpoint": "healthz"}


def test_m8_routes_framework_filter(route_apps):
    import sys
    import types

    flask_module = types.ModuleType("m8_routes_flask_app")
    flask_module.app = _flask_app()
    sys.modules["m8_routes_flask_app"] = flask_module

    only = registry.execute("get_routes", {"framework": "flask"})
    assert not _missing_keys(only, ROUTES_KEYS)
    assert only["framework"] == "flask" and only["message"] is None
    assert sorted(route["path"] for route in only["routes"]) == ["/orders", "/users/<int:uid>"]

    nothing = registry.execute("get_routes", {"framework": "starlette"})
    assert nothing["framework"] is None and nothing["routes"] == [] and nothing["route_count"] == 0
    assert "starlette" in nothing["message"]

    unknown = registry.execute("get_routes", {"framework": "rails"})
    assert unknown["routes"] == [] and "rails" in unknown["message"]
    assert "fastapi" in unknown["message"] and "flask" in unknown["message"]

    properties, required = _schema_params("get_routes")
    assert properties == {"framework"} and required == set()


# ---------- get_thread_summary ----------

THREAD_SUMMARY_KEYS = ["total_threads", "threads", "threads_truncated", "thread_states", "daemon_threads", "peak_threads"]
THREAD_ENTRY_KEYS = ["name", "id", "state", "daemon"]


def test_m8_thread_summary_answers_every_common_key():
    result = registry.execute("get_thread_summary", {})
    assert not _missing_keys(result, THREAD_SUMMARY_KEYS)
    assert result["total_threads"] >= 1 and result["total_threads"] == len(result["threads"])
    assert result["threads_truncated"] == 0
    assert result["thread_states"] is None  # Python has no thread state
    assert result["peak_threads"] is None  # the runtime reports no peak
    assert isinstance(result["daemon_threads"], int) and result["daemon_threads"] >= 0
    for thread in result["threads"]:
        assert not _missing_keys(thread, THREAD_ENTRY_KEYS)
        assert isinstance(thread["name"], str) and isinstance(thread["id"], int)
        assert thread["state"] is None and isinstance(thread["daemon"], bool)
        assert thread["alive"] is True and thread["ident"] == thread["id"]  # the keys the tool had before M8
    main = next(t for t in result["threads"] if t["name"] == "MainThread")
    assert main["daemon"] is False


def test_m8_thread_summary_lists_at_most_100_threads(monkeypatch):
    from debug_agent.inspectors import runtime as runtime_inspector

    class _Thread:
        def __init__(self, i):
            self.name, self.ident, self.daemon = f"t-{i:03d}", 1000 + i, bool(i % 2)

        def is_alive(self):
            return True

    fake = [_Thread(i) for i in range(130)]
    monkeypatch.setattr(runtime_inspector.threading, "enumerate", lambda: list(fake))

    result = registry.execute("get_thread_summary", {})
    assert result["total_threads"] == 130 and len(result["threads"]) == 100
    assert result["threads_truncated"] == 30
    assert result["daemon_threads"] == 65
    assert [t["name"] for t in result["threads"]] == [f"t-{i:03d}" for i in range(100)]

    properties, required = _schema_params("get_thread_summary")
    assert properties == set() and required == set()


# ---------- get_recent_logs (the contract's get_log_buffer) ----------

LOG_BUFFER_KEYS = ["total", "returned", "entries", "filters"]
LOG_FILTER_KEYS = ["level", "source", "contains", "since_seconds", "limit"]
LOG_ENTRY_KEYS = ["timestamp", "level", "source", "message", "exception"]


@pytest.fixture
def clean_log_buffer():
    saved = list(logging_inspector._log_buffer)
    logging_inspector._log_buffer.clear()
    try:
        yield logging_inspector
    finally:
        logging_inspector._log_buffer.clear()
        logging_inspector._log_buffer.extend(saved)


def _emit(logger_name: str, level: int, message: str, exc_info=None) -> None:
    import logging

    logging.getLogger(logger_name).log(level, message, exc_info=exc_info)


def test_m8_recent_logs_default_args_empty_buffer(clean_log_buffer):
    result = registry.execute("get_recent_logs", {})
    assert not _missing_keys(result, LOG_BUFFER_KEYS)
    assert result["total"] == 0 and result["returned"] == 0 and result["entries"] == []
    assert not _missing_keys(result["filters"], LOG_FILTER_KEYS)
    assert result["filters"] == {"level": None, "source": None, "contains": None, "since_seconds": None, "limit": 20}


@pytest.fixture
def debug_loggers():
    """INFO and DEBUG records reach the root handler only when the logger's level allows them."""
    import logging

    names = ("m8.app", "other")
    levels = {name: logging.getLogger(name).level for name in names}
    for name in names:
        logging.getLogger(name).setLevel(logging.DEBUG)
    try:
        yield
    finally:
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)


def test_m8_recent_logs_entries_and_filters(clean_log_buffer, debug_loggers):
    import logging
    import time

    try:
        raise ValueError("disk full")
    except ValueError:
        _emit("m8.app.db", logging.WARNING, "Slow query on the Needle path", exc_info=True)
    _emit("m8.app.web", logging.INFO, "request served")
    _emit("m8.app.web", logging.DEBUG, "hidden by the warn filter")
    _emit("other", logging.ERROR, "request failed")
    _emit("m8.app.db", logging.INFO, "needle seen again")
    # Make the first entry old without sleeping: since_seconds reads `created`.
    clean_log_buffer._log_buffer[0]["created"] = time.time() - 120
    clean_log_buffer._log_buffer[0]["timestamp"] = "2026-12-14T00:00:00+00:00"

    result = registry.execute("get_recent_logs", {})
    assert not _missing_keys(result, LOG_BUFFER_KEYS)
    assert result["total"] == 5 and result["returned"] == 5
    newest = result["entries"]
    assert [entry["message"] for entry in newest] == [
        "needle seen again", "request failed", "hidden by the warn filter", "request served", "Slow query on the Needle path",
    ]
    for entry in newest:
        assert not _missing_keys(entry, LOG_ENTRY_KEYS)
        assert datetime.fromisoformat(entry["timestamp"]).utcoffset() is not None  # RFC 3339
        assert entry["exception"] is None or isinstance(entry["exception"], str)
        assert entry["logger"] == entry["source"] and isinstance(entry["module"], str) and isinstance(entry["line"], int)  # keys from before
        assert isinstance(entry["created"], float)  # the epoch time the entry had as `timestamp` before M8
    slow = newest[-1]
    assert slow["level"] == "WARNING" and slow["source"] == "m8.app.db"
    assert "ValueError: disk full" in slow["exception"]
    assert newest[1]["level"] == "ERROR" and newest[1]["source"] == "other"

    warn_and_up = registry.execute("get_recent_logs", {"level": "warn"})
    assert [entry["level"] for entry in warn_and_up["entries"]] == ["ERROR", "WARNING"]
    assert warn_and_up["filters"]["level"] == "warn" and warn_and_up["filters"]["limit"] == 20
    assert warn_and_up["total"] == 5  # total counts the buffer, not the filtered view

    app = registry.execute("get_recent_logs", {"source": "m8.app"})  # the logger and its children
    assert {entry["source"] for entry in app["entries"]} == {"m8.app.db", "m8.app.web"} and app["returned"] == 4

    needle = registry.execute("get_recent_logs", {"contains": "NEEDLE"})  # case-insensitive
    assert [entry["message"] for entry in needle["entries"]] == ["needle seen again", "Slow query on the Needle path"]

    recent = registry.execute("get_recent_logs", {"since_seconds": 60})
    assert recent["returned"] == 4 and all(entry["message"] != "Slow query on the Needle path" for entry in recent["entries"])

    limited = registry.execute("get_recent_logs", {"limit": 2})
    assert limited["returned"] == 2 and limited["filters"]["limit"] == 2
    assert [e["message"] for e in limited["entries"]] == ["needle seen again", "request failed"]
    assert registry.execute("get_recent_logs", {"limit": 0})["filters"]["limit"] == 20
    assert registry.execute("get_recent_logs", {"limit": 5000})["filters"]["limit"] == 200
    assert registry.execute("get_recent_logs", {"level": "nonsense"})["filters"]["level"] is None  # not a level: not applied

    properties, required = _schema_params("get_recent_logs")
    assert properties == {"limit", "level", "source", "contains", "since_seconds"} and required == set()


# ---------- get_gc_stats (rework) ----------

GC_STATS_KEYS = ["collection_count", "generation_counts", "pause_total_ms", "heap_size_bytes", "last_gc", "error"]


def test_m8_gc_stats_counts_collections_per_generation():
    import gc

    before = registry.execute("get_gc_stats", {})
    gc.collect(generation=0)  # at least one more collection of generation 0
    after = registry.execute("get_gc_stats", {})

    for result in (before, after):
        assert not _missing_keys(result, GC_STATS_KEYS)
        counts = result["generation_counts"]
        assert sorted(counts) == ["gen0", "gen1", "gen2"]
        assert all(isinstance(v, int) and v >= 0 for v in counts.values())
        assert result["collection_count"] == sum(counts.values())
        assert result["pause_total_ms"] is None  # Python reports no stop time
        assert result["heap_size_bytes"] is None  # the collector measures no live heap (get_memory_summary does)
        assert result["last_gc"] is None and result["error"] is None
        assert isinstance(result["garbage_count"], int) and isinstance(result["total_objects"], int)  # keys from before
        # allocation_counts is what generation_counts returned before M8: gc.get_count(), allocations since the last collection
        assert sorted(result["allocation_counts"]) == ["gen0", "gen1", "gen2"]
        assert result["allocation_counts"]["gen0"] >= 0

    assert after["generation_counts"]["gen0"] >= before["generation_counts"]["gen0"] + 1
    assert after["generation_counts"] == {f"gen{i}": s["collections"] for i, s in enumerate(gc.get_stats())}
    assert not _missing_keys(after["python"], ["generations", "thresholds", "debug_flags"])
    assert after["python"]["thresholds"] == {"gen0": gc.get_threshold()[0], "gen1": gc.get_threshold()[1], "gen2": gc.get_threshold()[2]}


# ---------- detect_deadlock (rework) ----------

DEADLOCK_KEYS = [
    "deadlock_detected", "detection", "blocked_thread_count", "deadlocked_threads", "waiting_threads",
    "cycle_count", "risk_level", "recommendation",
]
DEADLOCK_THREAD_KEYS = ["name", "state", "waiting_on_lock", "lock_owner", "stack_trace"]
DEADLOCK_WAITING_KEYS = ["thread_id", "thread_name", "waiting_on_lock", "lock_owner", "wait_ms"]


@pytest.fixture
def clean_locks():
    saved_locks, saved_meta = dict(locks_inspector._registered_locks), dict(locks_inspector._lock_meta)
    locks_inspector._registered_locks.clear()
    locks_inspector._lock_meta.clear()
    try:
        yield locks_inspector
    finally:
        locks_inspector._registered_locks.clear()
        locks_inspector._registered_locks.update(saved_locks)
        locks_inspector._lock_meta.clear()
        locks_inspector._lock_meta.update(saved_meta)


def test_m8_detect_deadlock_nothing_registered(clean_locks):
    result = registry.execute("detect_deadlock", {})
    assert not _missing_keys(result, DEADLOCK_KEYS)
    assert result["deadlock_detected"] is False and result["detection"] == "unavailable"
    assert result["blocked_thread_count"] == 0 and result["deadlocked_threads"] == [] and result["waiting_threads"] == []
    assert result["cycle_count"] == 0 and result["risk_level"] == "none"
    assert "register_lock" in result["recommendation"]
    assert result["cycles"] == [] and result["threads_waiting"] == {} and result["lock_ownership"] == {}  # keys from before


def test_m8_detect_deadlock_finds_a_real_cycle(clean_locks):
    import threading
    import time

    lock_a, lock_b = threading.Lock(), threading.Lock()
    clean_locks.register_lock("orders", lock_a)
    clean_locks.register_lock("stock", lock_b)
    both_held = threading.Barrier(3)  # both workers and the test thread

    def worker(name, held, wanted):
        with held:
            clean_locks.record_lock_acquire(held, owner=name)
            both_held.wait(timeout=5)
            wanted.acquire(timeout=2)  # a real circular wait, for up to 2 seconds
            if wanted.acquire(False):
                wanted.release()

    threads = [threading.Thread(target=worker, args=("t-orders", lock_a, lock_b), name="t-orders", daemon=True)]
    threads.append(threading.Thread(target=worker, args=("t-stock", lock_b, lock_a), name="t-stock", daemon=True))
    for t in threads:
        t.start()
    both_held.wait(timeout=5)
    time.sleep(0.1)  # let both threads reach the second acquire
    try:
        result = registry.execute("detect_deadlock", {})
    finally:
        for t in threads:
            t.join(timeout=4)

    assert not _missing_keys(result, DEADLOCK_KEYS)
    assert result["deadlock_detected"] is True and result["detection"] == "heuristic"
    assert result["cycle_count"] >= 1 and result["risk_level"] == "high"
    assert result["cycles"] and any("CYCLE DETECTED" in line for cycle in result["cycles"] for line in cycle)  # key from before
    assert result["blocked_thread_count"] == 2
    assert result["threads_waiting"] and result["lock_ownership"]  # keys from before

    deadlocked = {entry["name"]: entry for entry in result["deadlocked_threads"]}
    assert sorted(deadlocked) == ["t-orders", "t-stock"]
    for name, entry in deadlocked.items():
        assert not _missing_keys(entry, DEADLOCK_THREAD_KEYS)
        assert entry["state"] == "waiting" and 1 <= len(entry["stack_trace"]) <= 20
        assert entry["waiting_on_lock"] in ("orders", "stock") and entry["waiting_on_lock"] != entry["lock_owner"]
        assert entry["lock_owner"] in ("t-orders", "t-stock") and entry["lock_owner"] != name
    assert deadlocked["t-orders"]["waiting_on_lock"] == "stock" and deadlocked["t-orders"]["lock_owner"] == "t-stock"

    waiting = {entry["thread_name"]: entry for entry in result["waiting_threads"]}
    assert sorted(waiting) == ["t-orders", "t-stock"]
    for entry in waiting.values():
        assert not _missing_keys(entry, DEADLOCK_WAITING_KEYS)
        assert isinstance(entry["thread_id"], int) and entry["wait_ms"] is None  # Python measures no wait time
    assert "cycle" in result["recommendation"].lower() or "circular" in result["recommendation"].lower()


def test_m8_detect_deadlock_waiting_without_a_cycle(clean_locks):
    import threading
    import time

    guard = threading.Lock()  # the C implementation: the frame scan reads the call from the bytecode
    clean_locks.register_lock("guard", guard)
    guard.acquire()  # held by the test thread for real
    clean_locks.record_lock_acquire(guard, owner="MainThread")

    def waiter():
        with guard:  # blocked in the __enter__ of the with statement
            pass

    thread = threading.Thread(target=waiter, name="t-waiter", daemon=True)
    thread.start()
    time.sleep(0.15)
    try:
        result = registry.execute("detect_deadlock", {})
    finally:
        guard.release()
        thread.join(timeout=6)

    assert result["deadlock_detected"] is False and result["cycle_count"] == 0
    assert result["detection"] == "heuristic" and result["risk_level"] == "elevated"
    assert result["deadlocked_threads"] == []
    assert [entry["thread_name"] for entry in result["waiting_threads"]] == ["t-waiter"]
    assert result["waiting_threads"][0]["waiting_on_lock"] == "guard"
    assert result["waiting_threads"][0]["lock_owner"] == "MainThread"
    assert result["blocked_thread_count"] == 1
    assert result["recommendation"]

    properties, required = _schema_params("detect_deadlock")
    assert properties == set() and required == set()


# ---------- CPU profile family (rework) ----------

START_CPU_KEYS = ["status", "active", "duration_seconds", "started_at", "message", "error"]
STOP_CPU_KEYS = ["status", "elapsed_seconds", "total_samples", "top_functions"]
TOP_CPU_KEYS = ["count", "sort_by", "functions"]
CPU_FUNCTION_KEYS = [
    "function", "file", "line", "self_ms", "total_ms", "samples", "calls",
    "cumulative_time", "self_time", "per_call_time",  # the keys the entry had before M8 stay (K4)
]


def _cpu_busy_work(stop) -> int:
    n = 0
    while not stop.is_set():
        for i in range(200):  # a plain loop keeps this function the leaf frame of every sample
            n += i * i
    return n


class _BusyThread(threading.Thread):
    def __init__(self):
        super().__init__(name="m8-busy", daemon=True)
        self.stop = threading.Event()
        self.profile_after = "not finished"

    def run(self):
        _cpu_busy_work(self.stop)
        self.profile_after = sys.getprofile()


@pytest.fixture
def idle_profiler():
    # cpu_profile_inspector is bound at import time: the module the registered tool reads and writes.
    if cpu_profile_inspector._profiler is not None:
        registry.execute("stop_cpu_profile", {})
    saved = cpu_profile_inspector._last_profile
    cpu_profile_inspector._last_profile = None
    try:
        yield cpu_profile_inspector
    finally:
        if cpu_profile_inspector._profiler is not None:
            registry.execute("stop_cpu_profile", {})
        cpu_profile_inspector._last_profile = saved


def test_m8_start_cpu_profile_returns_at_once(idle_profiler):
    began = time.perf_counter()
    started = registry.execute("start_cpu_profile", {"duration_seconds": 5})
    assert time.perf_counter() - began < 1.0  # it returns at once; the profile runs in the background
    assert not _missing_keys(started, START_CPU_KEYS)
    assert started["status"] == "started" and started["active"] is True and started["duration_seconds"] == 5
    assert datetime.fromisoformat(started["started_at"]).utcoffset() is not None
    assert started["message"] is None and started["error"] is None
    assert started["backend"] == "thread-sampler"  # the key the tool had before M8
    assert idle_profiler._profiler is not None

    again = registry.execute("start_cpu_profile", {"duration_seconds": 30})
    assert again["status"] == "already_running" and again["active"] is True and again["duration_seconds"] == 5
    assert "stop_cpu_profile" in again["message"] and again["error"] is None

    stopped = registry.execute("stop_cpu_profile", {})
    assert stopped["status"] == "stopped" and idle_profiler._profiler is None
    # No hook anywhere: neither the thread that started nor the one that stopped carries one.
    assert sys.getprofile() is None and sys.gettrace() is None

    properties, required = _schema_params("start_cpu_profile")
    assert properties == {"duration_seconds"} and required == set()
    properties, required = _schema_params("stop_cpu_profile")
    assert properties == set() and required == set()


def test_m8_cpu_profile_sees_every_thread_and_leaves_no_hook(idle_profiler):
    busy = _BusyThread()
    busy.start()
    try:
        assert registry.execute("start_cpu_profile", {"duration_seconds": 30})["status"] == "started"
        # Wait for samples rather than for a fixed time: on a loaded machine a fixed 0.6 s
        # can hold too few of them. And for at least half a second: on a fast one (CI) 40
        # samples come in 0.2 s, less than the window the assertions below assume.
        started = time.time()
        deadline = started + 6
        session = idle_profiler._profiler
        while session is not None and time.time() < deadline:
            if session.total_samples >= 40 and time.time() - started >= 0.6:
                break
            time.sleep(0.05)
            session = idle_profiler._profiler
        stopped = registry.execute("stop_cpu_profile", {})
    finally:
        busy.stop.set()
        busy.join(timeout=5)

    assert not _missing_keys(stopped, STOP_CPU_KEYS)
    assert stopped["status"] == "stopped" and stopped["error"] is None
    assert 0.3 <= stopped["elapsed_seconds"] <= 3.0
    assert stopped["total_samples"] >= 10
    functions = stopped["top_functions"]
    assert functions and all(not _missing_keys(f, CPU_FUNCTION_KEYS) for f in functions)
    hot = next((f for f in functions if f["function"] == "_cpu_busy_work"), None)
    assert hot is not None, functions  # the application's thread, not the agent's own bookkeeping
    assert hot["samples"] >= 5 and hot["self_ms"] > 0 and hot["calls"] is None
    assert hot["file"].endswith("test_m8_contracts.py") and isinstance(hot["line"], int)
    assert hot["total_ms"] >= hot["self_ms"]
    assert hot["cumulative_time"] == round(hot["total_ms"] / 1000, 6)  # seconds, as before M8
    assert hot["self_time"] == round(hot["self_ms"] / 1000, 6)
    assert hot["per_call_time"] is None  # needs a call count; the sampler has none
    assert "per_call_time" in stopped["python"]["why_no_calls"]
    assert stopped["python"]["per_thread"].get("m8-busy", 0) >= 5
    # Keys the tool returned before M8 stay: a sampler counts no calls.
    assert stopped["total_calls"] is None and stopped["limit"] == 20 and stopped["sort_by"] == "total"
    assert busy.profile_after is None  # no hook left on the profiled thread
    assert sys.getprofile() is None


def test_m8_cpu_profile_finishes_on_its_own(idle_profiler):
    busy = _BusyThread()
    busy.start()
    try:
        assert registry.execute("start_cpu_profile", {"duration_seconds": 2})["status"] == "started"
        deadline = time.time() + 4
        while idle_profiler._profiler is not None and time.time() < deadline:
            time.sleep(0.1)  # the test thread's own polling must not out-sample the busy thread
        assert idle_profiler._profiler is None  # the duration ended: nothing keeps running

        later = registry.execute("stop_cpu_profile", {})
        assert later["status"] == "completed" and later["top_functions"]

        top = registry.execute("get_top_functions", {"limit": 5, "sort_by": "self"})
        assert not _missing_keys(top, TOP_CPU_KEYS)
        assert all(not _missing_keys(f, CPU_FUNCTION_KEYS) for f in top["functions"])
        assert all(f["cumulative_time"] == round(f["total_ms"] / 1000, 6) and f["per_call_time"] is None for f in top["functions"])
        assert "per_call_time" in top["python"]["why_no_calls"]
        assert 1 <= top["count"] <= 5 and top["sort_by"] == "self" and top["limit"] == 5
        assert top["functions"][0]["self_ms"] >= top["functions"][-1]["self_ms"]
        assert top["message"] is None
        # The busy thread's work is in the lead or right behind it: on a loaded machine the
        # test thread's own polling can take a sample or two more.
        busy_samples = [f["samples"] for f in top["functions"] if f["function"] == "_cpu_busy_work"]
        assert busy_samples and busy_samples[0] >= 3, top["functions"]
        assert top["functions"][0]["samples"] - busy_samples[0] <= 4, top["functions"]

        by_total = registry.execute("get_top_functions", {"limit": 5000, "sort_by": "cumulative"})
        assert by_total["limit"] == 200 and by_total["sort_by"] == "total"  # the spelling before M8
        assert by_total["count"] <= 200
        unknown = registry.execute("get_top_functions", {"sort_by": "nonsense"})
        assert unknown["sort_by"] == "total"
    finally:
        busy.stop.set()
        busy.join(timeout=5)


def test_m8_recent_logs_default_returns_20_entries(clean_log_buffer, debug_loggers):
    # The contract's default is 20 (not 50): 20 entries keep a typical answer inside the M6 budget.
    for i in range(30):
        _emit("m8.app", 20, f"entry {i}")
    result = registry.execute("get_recent_logs", {})
    assert result["total"] == 30 and result["returned"] == 20 and result["filters"]["limit"] == 20
    assert [entry["message"] for entry in result["entries"]] == [f"entry {i}" for i in range(29, 9, -1)]  # newest first
    assert len(registry.execute("get_recent_logs", {"limit": 30})["entries"]) == 30
    properties, required = _schema_params("get_recent_logs")
    assert properties == {"limit", "level", "source", "contains", "since_seconds"} and required == set()
    assert "(default 20, 1 to 200)" in registry.get("get_recent_logs").schema()["function"]["parameters"]["properties"]["limit"]["description"]


def test_m8_cpu_tools_without_a_profile(idle_profiler):
    stopped = registry.execute("stop_cpu_profile", {})
    assert not _missing_keys(stopped, STOP_CPU_KEYS)
    assert stopped["status"] == "not_running"
    assert stopped["elapsed_seconds"] is None and stopped["total_samples"] is None and stopped["top_functions"] is None
    assert "start_cpu_profile" in stopped["message"] and stopped["error"] is None
    assert stopped["total_calls"] is None and stopped["limit"] == 20 and stopped["sort_by"] == "total"

    top = registry.execute("get_top_functions", {})
    assert not _missing_keys(top, TOP_CPU_KEYS)
    assert top["count"] == 0 and top["functions"] is None and top["limit"] == 20 and top["sort_by"] == "total"
    assert "start_cpu_profile" in top["message"]

    properties, required = _schema_params("get_top_functions")
    assert properties == {"limit", "sort_by"} and required == set()


# ---------- the frame reader: read a call, or say that it cannot ----------


class _Frame:
    """What frame_inspect reads of a frame: its code, f_lasti, locals and globals."""

    f_back = None
    f_lineno = 1

    def __init__(self, code, lasti, locals_=None):
        self.f_code = code
        self.f_lasti = lasti
        self.f_locals = dict(locals_ or {})
        self.f_globals = {}


def _function_code(source):
    import dis

    from debug_agent import frame_inspect

    module = compile(source, "<m8 synthetic>", "exec")
    code = next(c for c in module.co_consts if hasattr(c, "co_code"))
    call = next(i for i in dis.get_instructions(code) if i.opname in frame_inspect.CALL_OPCODES and "__" not in i.opname)
    return code, call.offset


def _callee_replaced_by_an_unknown_instruction(code):
    """The same function with the instruction that loads the method swapped for one no call uses."""
    import dis

    raw = bytearray(code.co_code)
    for ins in dis.get_instructions(code):
        if ins.opname in ("LOAD_METHOD", "LOAD_ATTR"):
            raw[ins.offset] = dis.opmap["IMPORT_NAME"]  # takes an argument, like the one it replaces
            raw[ins.offset + 1] = 0
            break
    return code.replace(co_code=bytes(raw))


def test_m8_frame_reader_reads_a_call_or_says_it_cannot():
    import dis

    from debug_agent import frame_inspect as F

    code, call = _function_code("def f(lock):\n    lock.acquire()\n")
    held = object()
    frame = _Frame(code, call, {"lock": held})
    assert F.call_state(frame) == (F.METHOD, "acquire", "lock")
    assert F.call_target(frame) == ("acquire", "lock")
    assert F.unreadable_call(frame) is False and F.is_blocked_in_call(frame) is True

    # The callee is replaced by an instruction outside the known set: cannot tell, never a guess.
    broken = _callee_replaced_by_an_unknown_instruction(code)
    broken_call = next(i.offset for i in dis.get_instructions(broken) if i.opname in F.CALL_OPCODES and "__" not in i.opname)
    frame = _Frame(broken, broken_call, {"lock": held})
    assert F.call_state(frame) == (F.UNREADABLE, None, None)
    assert F.call_target(frame) is None and F.unreadable_call(frame) is True
    assert F.is_blocked_in_call(frame) is False  # not taken as waiting either

    # f_lasti inside the entries that follow a call instruction (3.11+ keeps caches there).
    offsets = {i.offset for i in dis.get_instructions(code)}
    if call + 2 not in offsets:
        inside = _Frame(code, call + 2, {"lock": held})
        assert F.call_state(inside) == (F.UNREADABLE, None, None) and F.unreadable_call(inside) is True

    # f_lasti on an instruction that is no call: not in a call at all.
    first = next(i.offset for i in dis.get_instructions(code))
    idle = _Frame(code, first, {})
    assert F.call_state(idle) is None and F.unreadable_call(idle) is False

    # An attribute handed to another call is not a method call.
    plain_code, plain_call = _function_code("def g(obj):\n    print(obj.lock)\n")
    plain = _Frame(plain_code, plain_call, {"obj": held})
    assert F.call_target(plain) is None and F.is_blocked_in_call(plain) is False
    assert F.call_state(plain) == (F.PLAIN, None, None)

    # An inner call among the arguments: the outer call cannot be attributed.
    outer_code, _ = _function_code("def h(lock, helper):\n    lock.acquire(helper(1))\n")
    calls = [i for i in dis.get_instructions(outer_code) if i.opname in F.CALL_OPCODES and "__" not in i.opname]
    assert len(calls) in (2, 4)  # 3.11 writes a PRECALL before every CALL
    inner, outer = calls[: len(calls) // 2], calls[len(calls) // 2 :]
    assert all(F.call_state(_Frame(outer_code, c.offset, {})) == (F.PLAIN, None, None) for c in inner)  # helper(1)
    # The outer call has the inner one among its arguments: read as acquire, or "cannot tell";
    # never another name.
    assert all(F.call_state(_Frame(outer_code, c.offset, {}))[0] in (F.METHOD, F.UNREADABLE) for c in outer)
    assert all(F.call_target(_Frame(outer_code, c.offset, {})) in (None, ("acquire", "lock")) for c in outer)


def test_m8_detect_deadlock_says_when_it_cannot_read_a_thread(clean_locks, monkeypatch):
    threading_lock = threading.Lock()
    clean_locks.register_lock("guard", threading_lock)

    class _Thread:
        ident = 424242
        name = "t-unreadable"

    code, call = _function_code("def f(lock):\n    lock.acquire()\n")
    broken = _callee_replaced_by_an_unknown_instruction(code)
    import dis

    broken_call = next(i.offset for i in dis.get_instructions(broken) if i.opname.startswith("CALL"))
    frame = _Frame(broken, broken_call, {"lock": threading_lock})  # the lock is right there, and must not be used
    monkeypatch.setattr(sys, "_current_frames", lambda: {_Thread.ident: frame})
    monkeypatch.setattr(threading, "enumerate", lambda: [_Thread()])

    result = registry.execute("detect_deadlock", {})
    assert result["detection"] == "heuristic"
    assert result["deadlock_detected"] is False and result["cycle_count"] == 0
    assert result["blocked_thread_count"] == 0 and result["deadlocked_threads"] == [] and result["waiting_threads"] == []
    assert result["threads_waiting"] == {}  # nothing attributed: no lock, no owner
    assert result["risk_level"] == "low"
    assert result["python"]["unreadable_top_frames"] == 1
    assert result["python"]["unreadable_threads"] == ["t-unreadable: f (<m8 synthetic>:1)"]  # which thread, where
    assert "cannot be read" in result["recommendation"] and "nothing is attributed" in result["recommendation"]

    # The same thread with an intact call is read: blocked, on the lock its variable holds.
    monkeypatch.setattr(sys, "_current_frames", lambda: {_Thread.ident: _Frame(code, call, {"lock": threading_lock})})
    result = registry.execute("detect_deadlock", {})
    assert result["python"]["unreadable_top_frames"] == 0 and result["blocked_thread_count"] == 1
    assert result["waiting_threads"][0]["thread_name"] == "t-unreadable"
    assert result["waiting_threads"][0]["waiting_on_lock"] == "guard"
