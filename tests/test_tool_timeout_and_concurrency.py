"""M5 tests: registry timeout backstop, bounded workers, per-tool I/O caps, and concurrency."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from debug_agent import (
    inspectors,  # noqa: F401 - registers built-in tools
    tool_timeout,
)
from debug_agent.config import AgentConfig
from debug_agent.engine import DebugEngine
from debug_agent.inspectors import celery as celery_inspector
from debug_agent.inspectors import (
    cpu_profile_inspector,
    endpoint_test_inspector,
    feature_flag_inspector,
    health_inspector,
    migration_inspector,
    resource_limits,
)
from debug_agent.inspectors import redis as redis_inspector
from debug_agent.inspectors import runtime as runtime_inspector
from debug_agent.middleware import StreamingSseCallback
from debug_agent.tool_registry import (
    ToolDefinition,
    registry,
    set_allow_mutating_tools,
)
from tests.conftest import make_config


def _register_temp_tool(
    name: str,
    func,
    *,
    mutating: bool = False,
    timeout_seconds: float | None = None,
):
    prev = registry.get(name)
    kwargs = {"name": name, "description": "m5 test tool", "func": func, "mutating": mutating}
    if timeout_seconds is not None:
        kwargs["timeout_seconds"] = timeout_seconds
    registry.register(ToolDefinition(**kwargs))

    def _cleanup():
        with registry._lock:
            if prev is not None:
                registry._tools[name] = prev
            else:
                registry._tools.pop(name, None)
            registry._invalidate_cache()

    return _cleanup


# ---------- Item 1: config, registry backstop, cooperative cancel, bounded workers ----------


def test_config_tool_timeout_env_default_and_override(monkeypatch):
    monkeypatch.delenv("DEBUG_AGENT_TOOL_TIMEOUT_SECONDS", raising=False)
    assert AgentConfig().tool_timeout_seconds == 30
    assert AgentConfig.from_env().tool_timeout_seconds == 30

    monkeypatch.setenv("DEBUG_AGENT_TOOL_TIMEOUT_SECONDS", "45")
    assert AgentConfig.from_env().tool_timeout_seconds == 45

    for bad in ("0", "-10", "not-a-number"):
        monkeypatch.setenv("DEBUG_AGENT_TOOL_TIMEOUT_SECONDS", bad)
        assert AgentConfig.from_env().tool_timeout_seconds == 30


def test_slow_tool_returns_timeout_error_and_threads_do_not_grow():
    """Un-cancellable stuck tools time out cleanly, saturate with clear rejection, and cap thread count."""
    release = threading.Event()

    def stuck_tool() -> dict:
        release.wait(timeout=5.0)
        return {"ok": True}

    cleanup = _register_temp_tool("m5_stuck_tool", stuck_tool)
    before_threads = threading.active_count()
    try:
        results = [registry.execute("m5_stuck_tool", {}, timeout=0.03) for _ in range(tool_timeout.MAX_INFLIGHT_TOOL_WORKERS + 6)]
        timed_out = [r for r in results if "timed out after 0.03 seconds" in str(r.get("error", ""))]
        rejected = [r for r in results if "rejected: too many timed-out tool calls still running" in str(r.get("error", ""))]
        assert len(timed_out) >= 1
        assert len(rejected) >= 1
        assert len(timed_out) + len(rejected) == len(results)
        # Worker pool is strictly bounded: thread count never grows past MAX_INFLIGHT_TOOL_WORKERS.
        after_threads = threading.active_count()
        assert after_threads <= before_threads + tool_timeout.MAX_INFLIGHT_TOOL_WORKERS + 2
    finally:
        release.set()
        time.sleep(0.05)  # let released daemon workers exit their semaphore permits
        cleanup()


def test_cooperative_tool_receives_cancel_event_and_remaining_timeout():
    """Cooperative tools receive ctx (excluded from LLM schema) and observe cancel on timeout."""
    cancelled = threading.Event()
    seen_remaining: list[float] = []

    def coop_tool(ctx) -> dict:
        seen_remaining.append(ctx.remaining_seconds())
        if ctx.sleep(2.0):
            cancelled.set()
            return {"cancelled": True}
        return {"cancelled": False}

    cleanup = _register_temp_tool("m5_coop_tool", coop_tool)
    try:
        schema = registry.get("m5_coop_tool").schema()
        assert "ctx" not in schema["function"]["parameters"]["properties"]

        res = registry.execute("m5_coop_tool", {}, timeout=0.05)
        assert res == {"error": "tool 'm5_coop_tool' timed out after 0.05 seconds"}
        assert cancelled.wait(timeout=1.0), "cooperative tool did not receive cancel signal"
        assert seen_remaining and 0 < seen_remaining[0] <= 0.05
    finally:
        cleanup()


def test_per_tool_timeout_override_and_take_heap_snapshot_limit():
    """Per-tool timeout overrides the global default (e.g. take_heap_snapshot=120s)."""
    assert registry.get("take_heap_snapshot").timeout_seconds == 120.0

    def slow_with_override() -> dict:
        time.sleep(0.12)
        return {"done": True}

    cleanup = _register_temp_tool("m5_override_tool", slow_with_override, timeout_seconds=1.0)
    prev_timeout = registry.get_default_timeout()
    registry.set_default_timeout(0.03)
    try:
        res = registry.execute("m5_override_tool", {})
        assert res == {"done": True}
    finally:
        registry.set_default_timeout(prev_timeout)
        cleanup()


def test_async_execute_timeout_does_not_block_event_loop():
    """On the async/ASGI path, waiting for a slow tool never blocks the asyncio event loop."""
    release = threading.Event()

    def slow_blocking() -> dict:
        release.wait(timeout=2.0)
        return {"ok": True}

    cleanup = _register_temp_tool("m5_async_slow", slow_blocking)

    async def _run():
        ticks = 0

        async def _heartbeat():
            nonlocal ticks
            for _ in range(6):
                await asyncio.sleep(0.015)
                ticks += 1

        hb_task = asyncio.create_task(_heartbeat())
        res = await registry.execute_async("m5_async_slow", {}, timeout=0.12)
        await hb_task
        return res, ticks

    try:
        res, ticks = asyncio.run(_run())
        assert res == {"error": "tool 'm5_async_slow' timed out after 0.12 seconds"}
        assert ticks >= 4, f"event loop was blocked; heartbeat ticked only {ticks} times"
    finally:
        release.set()
        time.sleep(0.03)
        cleanup()


# ---------- Items 2, 3, 4, 5: in-tool timeouts, caps, callbacks, GC cooldown ----------


def test_redis_in_tool_timeouts_and_samples_clamped(monkeypatch):
    """Redis latency clamps samples to 50 and bounds hanging INFO/CONFIG/PING calls."""
    monkeypatch.setattr(redis_inspector, "_redis_available", lambda: True)
    monkeypatch.setattr(redis_inspector, "REDIS_OP_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(redis_inspector, "REDIS_LATENCY_TOTAL_BUDGET_SECONDS", 0.15)
    monkeypatch.setattr(redis_inspector, "REDIS_PING_TIMEOUT_SECONDS", 0.05)

    saved = dict(redis_inspector._registered_redis_clients)
    redis_inspector._registered_redis_clients.clear()
    release = threading.Event()

    class _FastRedis:
        def __init__(self):
            self.pings = 0

        def ping(self):
            self.pings += 1
            return True

    class _HangingRedis:
        def info(self):
            release.wait(timeout=2.0)
            return {}

        def config_get(self):
            release.wait(timeout=2.0)
            return {}

        def ping(self):
            release.wait(timeout=2.0)
            return True

    try:
        # Clamp check under a generous budget: how many fast PINGs complete must not
        # depend on machine speed or load (a 0.15 s budget flaked under load).
        monkeypatch.setattr(redis_inspector, "REDIS_LATENCY_TOTAL_BUDGET_SECONDS", 5.0)
        fast = _FastRedis()
        redis_inspector.register_redis_client("fast", fast)
        lat = registry.execute("get_redis_latency", {"samples": 500})
        assert fast.pings == 50  # clamped to max 50
        assert lat["clients"][0]["samples"] == 50

        # A hanging client under a tight total budget: no sample succeeds, at least one error.
        monkeypatch.setattr(redis_inspector, "REDIS_LATENCY_TOTAL_BUDGET_SECONDS", 0.15)
        redis_inspector._registered_redis_clients.clear()
        redis_inspector.register_redis_client("hang", _HangingRedis())
        info_res = registry.execute("get_redis_info", {})
        assert "timed out" in info_res["clients"][0]["error"].lower()
        cfg_res = registry.execute("get_redis_config", {})
        assert "timed out" in cfg_res["clients"][0]["error"].lower()
        lat_hang = registry.execute("get_redis_latency", {"samples": 5})
        assert lat_hang["clients"][0]["samples"] == 0
        assert lat_hang["clients"][0]["errors"] >= 1
    finally:
        release.set()
        time.sleep(0.03)
        redis_inspector._registered_redis_clients.clear()
        redis_inspector._registered_redis_clients.update(saved)


def test_batch_endpoint_caps_count_and_total_budget(monkeypatch):
    """batch_test_endpoints caps test count at 20 and stops when total budget expires."""
    hits: list[str] = []

    class _SlowHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path.startswith("/slow"):
                time.sleep(0.06)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        # Count cap: 25 entries -> only 20 executed
        many = [{"path": f"/fast/{i}"} for i in range(25)]
        res = registry.execute("batch_test_endpoints", {"base_url": base_url, "tests": many})
        assert res["total"] == 20
        assert res["passed"] == 20
        assert len(hits) == 20

        # Total budget cap: stops once budget exhausted
        hits.clear()
        monkeypatch.setattr(endpoint_test_inspector, "BATCH_TOTAL_BUDGET_SECONDS", 0.1)
        slows = [{"path": f"/slow/{i}"} for i in range(10)]
        res_budget = registry.execute("batch_test_endpoints", {"base_url": base_url, "tests": slows})
        assert res_budget["total"] == 10
        assert res_budget["failed"] >= 1
        assert any("budget" in str(r.get("error", "")).lower() for r in res_budget["results"])
        assert len(hits) < 10
    finally:
        server.shutdown()
        server.server_close()


def test_cpu_profile_duration_clamped():
    """start_cpu_profile clamps duration_seconds to 1..120."""
    try:
        res = registry.execute("start_cpu_profile", {"duration_seconds": 99999})
        assert res["status"] == "started" and res["error"] is None, res  # M8: error is a key that stays null
        assert res["duration_seconds"] == 120
    finally:
        registry.execute("stop_cpu_profile", {})
        assert cpu_profile_inspector._profiler is None


def test_health_migration_and_feature_flag_callbacks_time_out(monkeypatch):
    """Host callbacks in health checks, migration providers, and feature flags run with a timeout."""
    release = threading.Event()
    monkeypatch.setattr(health_inspector, "HEALTH_CHECK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(migration_inspector, "MIGRATION_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(feature_flag_inspector, "EVALUATOR_TIMEOUT_SECONDS", 0.05)

    saved_checks = dict(health_inspector._health_checks)
    saved_provider = migration_inspector._migration_provider
    saved_flags = dict(feature_flag_inspector._feature_flags)
    health_inspector._health_checks.clear()
    feature_flag_inspector._feature_flags.clear()

    try:
        @health_inspector.register_health_check("hang_db")
        def _hang_health():
            release.wait(timeout=2.0)
            return {"status": "UP"}

        h_res = registry.execute("get_health_status", {})
        assert h_res["overall"] == "DOWN"
        assert "timed out" in h_res["components"][0]["error"].lower()

        @migration_inspector.register_migration_provider
        def _hang_migration():
            release.wait(timeout=2.0)
            return {"current_version": "1"}

        m_res = registry.execute("get_migration_status", {})
        assert "timed out" in m_res["error"].lower()

        feature_flag_inspector.register_feature_flag(
            "hang_flag", enabled=False, evaluator=lambda _ctx: release.wait(timeout=2.0)
        )
        f_res = registry.execute("evaluate_flag", {"flag_name": "hang_flag"})
        assert "timed out" in f_res["error"].lower()
    finally:
        release.set()
        time.sleep(0.03)
        health_inspector._health_checks.clear()
        health_inspector._health_checks.update(saved_checks)
        migration_inspector._migration_provider = saved_provider
        feature_flag_inspector._feature_flags.clear()
        feature_flag_inspector._feature_flags.update(saved_flags)


def test_trigger_gc_enforces_cooldown(monkeypatch):
    """trigger_gc rejects back-to-back calls within the cooldown window."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(runtime_inspector, "_gc_clock", lambda: clock["now"])
    runtime_inspector.reset_gc_cooldown()
    set_allow_mutating_tools(True)
    try:
        first = registry.execute("trigger_gc", {})
        assert "error" not in first, first

        second = registry.execute("trigger_gc", {})
        assert "cooldown" in second["error"].lower()

        clock["now"] += runtime_inspector.GC_COOLDOWN_SECONDS
        third = registry.execute("trigger_gc", {})
        assert "error" not in third, third
    finally:
        runtime_inspector.reset_gc_cooldown()
        set_allow_mutating_tools(False)


# ---------- Item 6: concurrency (max 4 read-only, call order preserved, mutating serial) ----------


def test_sync_engine_six_readonly_concurrent_and_mutating_serial(monkeypatch):
    """Sync engine runs 6 read-only calls concurrently (max 4, call order preserved) and keeps mutating serial."""
    lock = threading.Lock()
    in_flight = {"cur": 0, "max": 0}
    events: list[tuple[str, str]] = []

    def ro_tool(idx: int = 0) -> dict:
        with lock:
            in_flight["cur"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["cur"])
            events.append(("start", f"ro-{idx}"))
        time.sleep(0.08)
        with lock:
            events.append(("end", f"ro-{idx}"))
            in_flight["cur"] -= 1
        return {"idx": idx}

    def mut_tool(idx: int = 0) -> dict:
        with lock:
            assert in_flight["cur"] == 0, "mutating tool overlapped with another tool"
            in_flight["cur"] += 1
            events.append(("start", f"mut-{idx}"))
        time.sleep(0.04)
        with lock:
            events.append(("end", f"mut-{idx}"))
            in_flight["cur"] -= 1
        return {"mut": idx}

    c1 = _register_temp_tool("m5_ro_sync", ro_tool, mutating=False)
    c2 = _register_temp_tool("m5_mut_sync", mut_tool, mutating=True)
    try:
        # Part A: 6 read-only calls finish concurrently (max 4) in exact call order.
        engine = DebugEngine(make_config(allow_mutating_tools=True))
        rounds = {"n": 0}

        def fake_stream_6ro(self, messages, tools, tool_choice, handler):
            rounds["n"] += 1
            if rounds["n"] == 1:
                calls = [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "m5_ro_sync", "arguments": json.dumps({"idx": i})},
                    }
                    for i in range(6)
                ]
                handler.on_complete(calls, "tool_calls", None)
            else:
                handler.on_content("done")
                handler.on_complete([], "stop", None)

        monkeypatch.setattr(type(engine.llm), "chat_stream_raw", fake_stream_6ro)
        t0 = time.monotonic()
        engine.chat("run 6 read-only tools", "m5-sync-6ro")
        elapsed = time.monotonic() - t0

        tool_msgs = [m for m in engine._sessions["m5-sync-6ro"].messages if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == [f"call_{i}" for i in range(6)]
        assert [json.loads(m["content"])["idx"] for m in tool_msgs] == list(range(6))
        assert 2 <= in_flight["max"] <= 4, f"expected max concurrency in 2..4, got {in_flight['max']}"
        assert elapsed < 0.42, f"expected concurrent execution (< 0.42s for 6 x 0.08s), took {elapsed:.3f}s"

        # Part B: mixed [ro, ro, mut, mut, ro, ro] keeps mutating strictly serial.
        events.clear()
        in_flight["cur"] = 0
        in_flight["max"] = 0
        rounds["n"] = 0

        def fake_stream_mixed(self, messages, tools, tool_choice, handler):
            rounds["n"] += 1
            if rounds["n"] == 1:
                calls = [
                    {"id": "c0", "type": "function", "function": {"name": "m5_ro_sync", "arguments": '{"idx": 0}'}},
                    {"id": "c1", "type": "function", "function": {"name": "m5_ro_sync", "arguments": '{"idx": 1}'}},
                    {"id": "c2", "type": "function", "function": {"name": "m5_mut_sync", "arguments": '{"idx": 0}'}},
                    {"id": "c3", "type": "function", "function": {"name": "m5_mut_sync", "arguments": '{"idx": 1}'}},
                    {"id": "c4", "type": "function", "function": {"name": "m5_ro_sync", "arguments": '{"idx": 2}'}},
                    {"id": "c5", "type": "function", "function": {"name": "m5_ro_sync", "arguments": '{"idx": 3}'}},
                ]
                handler.on_complete(calls, "tool_calls", None)
            else:
                handler.on_content("done")
                handler.on_complete([], "stop", None)

        monkeypatch.setattr(type(engine.llm), "chat_stream_raw", fake_stream_mixed)
        engine.chat("run mixed tools", "m5-sync-mixed")

        mixed_msgs = [m for m in engine._sessions["m5-sync-mixed"].messages if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in mixed_msgs] == ["c0", "c1", "c2", "c3", "c4", "c5"]

        # Verify strict barrier ordering around mutating calls.
        mut0_start = events.index(("start", "mut-0"))
        mut0_end = events.index(("end", "mut-0"))
        mut1_start = events.index(("start", "mut-1"))
        mut1_end = events.index(("end", "mut-1"))
        assert events.index(("end", "ro-0")) < mut0_start
        assert events.index(("end", "ro-1")) < mut0_start
        assert mut0_end < mut1_start
        assert mut1_end < events.index(("start", "ro-2"))
        assert mut1_end < events.index(("start", "ro-3"))
    finally:
        set_allow_mutating_tools(False)
        c1()
        c2()


def test_async_engine_six_readonly_concurrent_and_mutating_serial():
    """Async engine path runs 6 read-only calls concurrently (max 4, call order preserved)
    and keeps mutating calls strictly serial without blocking the event loop."""
    lock = threading.Lock()
    in_flight = {"cur": 0, "max": 0}
    events: list[tuple[str, str]] = []

    def ro_tool(idx: int = 0) -> dict:
        with lock:
            in_flight["cur"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["cur"])
            events.append(("start", f"ro-{idx}"))
        time.sleep(0.08)
        with lock:
            events.append(("end", f"ro-{idx}"))
            in_flight["cur"] -= 1
        return {"idx": idx}

    def mut_tool(idx: int = 0) -> dict:
        with lock:
            assert in_flight["cur"] == 0, "mutating tool overlapped with another tool"
            in_flight["cur"] += 1
            events.append(("start", f"mut-{idx}"))
        time.sleep(0.04)
        with lock:
            events.append(("end", f"mut-{idx}"))
            in_flight["cur"] -= 1
        return {"mut": idx}

    c1 = _register_temp_tool("m5_ro_async", ro_tool, mutating=False)
    c2 = _register_temp_tool("m5_mut_async", mut_tool, mutating=True)

    async def _run():
        engine = DebugEngine(make_config(allow_mutating_tools=True))

        # 6 read-only calls concurrently alongside an asyncio heartbeat
        ticks = 0

        async def _heartbeat():
            nonlocal ticks
            for _ in range(8):
                await asyncio.sleep(0.015)
                ticks += 1

        ro_calls = [
            {
                "id": f"ac_{i}",
                "type": "function",
                "function": {"name": "m5_ro_async", "arguments": json.dumps({"idx": i})},
            }
            for i in range(6)
        ]
        hb = asyncio.create_task(_heartbeat())
        t0 = time.monotonic()
        ro_results = await engine.execute_tool_calls_async(ro_calls)
        elapsed = time.monotonic() - t0
        await hb

        assert [tc["id"] for tc, _ in ro_results] == [f"ac_{i}" for i in range(6)]
        assert [json.loads(res)["idx"] for _, res in ro_results] == list(range(6))
        assert 2 <= in_flight["max"] <= 4
        assert elapsed < 0.42
        assert ticks >= 4

        # Mixed read-only + mutating calls
        events.clear()
        in_flight["cur"] = 0
        in_flight["max"] = 0
        mixed_calls = [
            {"id": "m0", "type": "function", "function": {"name": "m5_ro_async", "arguments": '{"idx": 0}'}},
            {"id": "m1", "type": "function", "function": {"name": "m5_ro_async", "arguments": '{"idx": 1}'}},
            {"id": "m2", "type": "function", "function": {"name": "m5_mut_async", "arguments": '{"idx": 0}'}},
            {"id": "m3", "type": "function", "function": {"name": "m5_mut_async", "arguments": '{"idx": 1}'}},
            {"id": "m4", "type": "function", "function": {"name": "m5_ro_async", "arguments": '{"idx": 2}'}},
            {"id": "m5", "type": "function", "function": {"name": "m5_ro_async", "arguments": '{"idx": 3}'}},
        ]
        mixed_results = await engine.execute_tool_calls_async(mixed_calls)
        assert [tc["id"] for tc, _ in mixed_results] == ["m0", "m1", "m2", "m3", "m4", "m5"]

        mut0_start = events.index(("start", "mut-0"))
        mut0_end = events.index(("end", "mut-0"))
        mut1_start = events.index(("start", "mut-1"))
        mut1_end = events.index(("end", "mut-1"))
        assert events.index(("end", "ro-0")) < mut0_start
        assert events.index(("end", "ro-1")) < mut0_start
        assert mut0_end < mut1_start
        assert mut1_end < events.index(("start", "ro-2"))
        assert mut1_end < events.index(("start", "ro-3"))

    try:
        asyncio.run(_run())
    finally:
        set_allow_mutating_tools(False)
        c1()
        c2()


def test_endpoint_post_classified_mutating_and_celery_plus_netstat_timeouts(monkeypatch):
    """Non-safe HTTP methods classify as mutating; Celery inspect & netstat subprocess respect timeouts."""
    # Endpoint mutating classification for concurrency scheduling
    assert registry.is_call_mutating("test_endpoint", {"method": "GET", "path": "/x"}) is False
    assert registry.is_call_mutating("test_endpoint", {"method": "POST", "path": "/x"}) is True
    assert registry.is_call_mutating("batch_test_endpoints", {"tests": [{"method": "GET", "path": "/a"}]}) is False
    assert registry.is_call_mutating("batch_test_endpoints", {"tests": [{"method": "DELETE", "path": "/a"}]}) is True

    # Celery inspect timeout
    monkeypatch.setattr(celery_inspector, "_celery_available", lambda: True)
    monkeypatch.setattr(celery_inspector, "CELERY_INSPECT_TIMEOUT_SECONDS", 0.05)
    release = threading.Event()
    saved_celery = dict(celery_inspector._registered_celery_apps)
    celery_inspector._registered_celery_apps.clear()
    seen_timeout: list[float] = []

    class _HangingInspect:
        def active(self):
            release.wait(timeout=2.0)
            return {}

        reserved = scheduled = stats = ping = active

    class _FakeControl:
        def inspect(self, timeout=None):
            seen_timeout.append(timeout)
            return _HangingInspect()

    class _FakeCeleryApp:
        control = _FakeControl()

    try:
        celery_inspector.register_celery_app("hang", _FakeCeleryApp())
        q_res = registry.execute("get_celery_queues", {})
        assert q_res["registered_count"] == 1
        assert seen_timeout and 0 < seen_timeout[0] <= 0.05
    finally:
        release.set()
        time.sleep(0.03)
        celery_inspector._registered_celery_apps.clear()
        celery_inspector._registered_celery_apps.update(saved_celery)

    # Netstat subprocess timeout handled cleanly through the registry path
    def _timeout_run(*args, **kwargs):
        assert kwargs.get("timeout", 0) > 0
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

    monkeypatch.setattr(resource_limits.subprocess, "run", _timeout_run)
    monkeypatch.setattr(resource_limits.sys, "platform", "darwin")
    tcp_res = registry.execute("get_tcp_connection_states", {})
    assert tcp_res["available"] is False
    assert tcp_res["source"] == "netstat"
    assert "netstat failed" in str(tcp_res.get("reason", ""))


def test_asgi_sse_astream_does_not_block_event_loop():
    """StreamingSseCallback.astream() yields SSE frames asynchronously without blocking the loop."""
    async def _run():
        cb = StreamingSseCallback()
        ticks = 0

        def _producer():
            time.sleep(0.06)
            cb.on_content("hello")
            cb.on_complete()

        async def _heartbeat():
            nonlocal ticks
            for _ in range(4):
                await asyncio.sleep(0.015)
                ticks += 1

        threading.Thread(target=_producer, daemon=True).start()
        hb = asyncio.create_task(_heartbeat())
        chunks = [chunk async for chunk in cb.astream()]
        await hb
        return chunks, ticks

    chunks, ticks = asyncio.run(_run())
    assert any("event: content" in c for c in chunks)
    assert any("event: done" in c for c in chunks)
    assert ticks >= 2


def test_cooperative_tool_raising_after_cancel_returns_unified_timeout_error():
    """If a tool raises its own exception once cancelled/expired, callers still see the unified timeout error."""
    def raise_on_cancel(ctx) -> dict:
        ctx.sleep(2.0)
        raise RuntimeError("tool-internal-abort-error")

    def raise_on_explicit_cancel(ctx) -> dict:
        ctx.cancel()
        raise RuntimeError("tool-internal-abort-error")

    c1 = _register_temp_tool("m5_raise_on_timeout", raise_on_cancel)
    c2 = _register_temp_tool("m5_raise_on_cancel", raise_on_explicit_cancel)
    try:
        # Deadline expiry race (sync & async)
        assert registry.execute("m5_raise_on_timeout", {}, timeout=0.05) == {
            "error": "tool 'm5_raise_on_timeout' timed out after 0.05 seconds"
        }
        assert asyncio.run(registry.execute_async("m5_raise_on_timeout", {}, timeout=0.05)) == {
            "error": "tool 'm5_raise_on_timeout' timed out after 0.05 seconds"
        }
        # Tool raises immediately after cancel before outer wait finishes (sync & async)
        assert registry.execute("m5_raise_on_cancel", {}, timeout=1.0) == {
            "error": "tool 'm5_raise_on_cancel' timed out after 1 seconds"
        }
        assert asyncio.run(registry.execute_async("m5_raise_on_cancel", {}, timeout=1.0)) == {
            "error": "tool 'm5_raise_on_cancel' timed out after 1 seconds"
        }
    finally:
        c1()
        c2()

