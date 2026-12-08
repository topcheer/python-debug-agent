"""Flight recorder (metric history and trends) through the REGISTRY path on a synthetic clock.

Mirrors go-debug-agent's inspector_history_test.go. Tools are executed with
``registry.execute`` the way the engine does; samples are fed through
``record_sample`` on a 10 s cadence and the clock is replaced, so nothing depends
on wall time (the one real-sampler test waits for the first sample, never longer
than a second).
"""

from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timezone

import pytest

from debug_agent import inspectors  # noqa: F401 - registers the built-in tools
from debug_agent.config import DEFAULT_METRICS_INTERVAL_SECONDS, MAX_METRICS_INTERVAL_SECONDS, AgentConfig, normalize_metrics_interval
from debug_agent.engine import DebugEngine
from debug_agent.inspectors import error_tracking
from debug_agent.inspectors import http_tracker
from debug_agent.inspectors import metric_history as mh
from debug_agent.system_prompt_builder import SystemPromptBuilder
from debug_agent.tool_registry import ToolParam, registry, set_allow_mutating_tools
from tests.conftest import make_config

HISTORY_BASE = int(datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)


def at(i: int, **fields) -> mh.MetricSample:
    """A sample at the i-th tick of a 10 s cadence with the given fields."""
    return mh.MetricSample(ts=HISTORY_BASE + i * 10_000, **fields)


def _write_state(interval: int, started: bool) -> None:
    """Replace the recorder's configuration (the ring is reset separately)."""
    with mh._lock:
        mh._interval = interval
        mh._started = started


def _reset(interval: int = 10) -> None:
    """Detach the real sampler, clear the buffer and mark the recorder started so
    no tool call launches the real sampler lazily."""
    mh.stop_metric_sampler()
    with mh._lock:
        mh._ring = [None] * mh.HISTORY_CAPACITY
        mh._len = 0
        mh._next = 0
        mh._interval = interval
        mh._started = True


@pytest.fixture
def history(monkeypatch):
    """Isolated recorder: synthetic clock/collector, no real sampler."""
    _reset()
    clock = {"now": HISTORY_BASE}
    monkeypatch.setattr(mh, "_clock", lambda: clock["now"])
    yield clock
    # Leave production behaviour behind: a not-started recorder with the default interval.
    mh.stop_metric_sampler()
    with mh._lock:
        mh._ring = [None] * mh.HISTORY_CAPACITY
        mh._len = 0
        mh._next = 0
        mh._interval = DEFAULT_METRICS_INTERVAL_SECONDS
        mh._started = False
    set_allow_mutating_tools(False)


def tool(name: str, args: dict | None = None) -> dict:
    """Run a tool the way the engine does and insist on a non-error answer."""
    result = registry.execute(name, dict(args or {}))
    assert isinstance(result, dict), result
    assert not result.get("error"), result
    return result


def point_values(result: dict) -> list:
    return result["points"]


def want_number(what: str, got, want: float, tolerance: float = 1e-3) -> None:
    assert isinstance(got, (int, float)) and not isinstance(got, bool), f"{what} = {got!r}, want a number"
    assert abs(got - want) <= tolerance, f"{what} = {got!r}, want {want}"


# ---------- get_metric_history ----------


def test_history_gauge_window_downsampling_and_rising_trend(history):
    for i in range(120):
        mh.record_sample(at(i, rss_bytes=float(100 + i)))
    history["now"] = at(120).ts

    res = tool("get_metric_history", {"metric": "rss_bytes", "last_minutes": 10, "max_points": 30})
    # The window covers the last 10 of the 20 minutes: samples 60..119.
    assert (res["sample_count"], res["total_samples"]) == (60, 120)
    pts = point_values(res)
    assert len(pts) == 30
    first, last = pts[0], pts[-1]
    assert first[0] < last[0] and first[1] < last[1], "points must be oldest-first and increasing"
    assert all(pts[i][0] < pts[i + 1][0] for i in range(len(pts) - 1))
    summary = res["summary"]
    assert summary["trend"] == "rising"
    # First third of the window averages 169.5, last third 209.5: +23.6%.
    want_number("change_percent", summary["change_percent"], 23.5988)
    want_number("summary.first", summary["first"], 160)
    want_number("summary.last", summary["last"], 219)
    want_number("summary.min", summary["min"], 160)
    want_number("summary.max", summary["max"], 219)
    want_number("window_minutes", res["window_minutes"], 10)
    want_number("retention_minutes", res["retention_minutes"], 120)
    assert res["sampling_interval_seconds"] == 10 and res["available"] is True
    assert res["unit"] == "bytes" and res["kind"] == "gauge" and res["metric"] == "rss_bytes"
    assert res["latest_sample_age_seconds"] == 10 and res["description"]  # clock is one tick past the last sample
    assert "note" not in res  # 60 samples and 20 minutes of history: nothing to warn about


def test_history_derives_interval_metrics_from_counters(history):
    counts = [0, 6, 6, 18]
    durations = [0, 600, 600, 5400]
    e5 = [0, 1, 1, 1]
    errs = [0, 0, 5, 5]
    for i in range(4):
        mh.record_sample(at(i, request_count=float(counts[i]), request_ms_total=float(durations[i]),
                           response_5xx=float(e5[i]), error_count=float(errs[i])))
    history["now"] = at(3).ts

    cases = {
        "request_rate": [0.6, 0, 1.2],
        "request_latency_ms": [100, None, 400],  # no request completed in the second interval
        "response_5xx_rate": [0.1, 0, 0],
        "error_rate": [0, 0.5, 0],
    }
    for metric, want in cases.items():
        res = tool("get_metric_history", {"metric": metric})
        pts = point_values(res)
        assert len(pts) == len(want), f"{metric}: {len(pts)} points, want {len(want)}"
        assert pts[0][0] == at(1).ts, "a per_interval series omits the first sample (no predecessor)"
        for i, expected in enumerate(want):
            if expected is None:
                assert pts[i][1] is None, f"{metric}[{i}] = {pts[i][1]}, want null"
            else:
                want_number(f"{metric}[{i}]", pts[i][1], expected)
        assert res["kind"] == "per_interval"
    # A window that only covers the last interval carries a single value.
    res = tool("get_metric_history", {"metric": "request_rate", "last_minutes": 0.1})
    assert [p[1] for p in point_values(res)] == [1.2]
    assert "only 1 sample(s) in the window" in res["note"]


def test_history_rejects_missing_and_unknown_metric(history):
    # The schema marks ``metric`` required: the registry answers with its own plain
    # validation message (same as every other tool), before the body runs.
    assert registry.execute("get_metric_history", {}) == {"error": "metric is required"}
    assert registry.execute("get_metric_history", {"metric": "   "}) == {"error": "metric is required"}
    assert registry.execute("get_metric_history", {"metric": None}) == {"error": "metric is required"}
    err = registry.execute("get_metric_history", {"metric": "nope"})["error"]
    assert 'unknown metric "nope"' in err and "gc_pause_ms" in err, err
    # The list names every metric the tools accept.
    listed = err.split("one of: ", 1)[1].split(", ")
    assert listed == [d.name for d in mh.METRIC_DEFS]
    assert listed[:13] == [
        "rss_bytes", "heap_used_bytes", "cpu_percent", "thread_count", "open_fds", "active_requests",
        "request_rate", "request_latency_ms", "response_5xx_rate", "response_4xx_rate", "error_rate",
        "gc_pause_ms", "gc_count",
    ]


def test_history_before_the_first_sample(history):
    res = tool("get_metric_history", {"metric": "heap_used_bytes"})
    assert "No metric samples yet" in res["message"]
    assert point_values(res) == [] and res["sample_count"] == 0 and res["total_samples"] == 0
    assert res["summary"] == {"trend": "unknown"}
    trends = tool("get_metric_trends")
    assert "No metric samples yet" in trends["message"] and trends["trends"] == [] and trends["sample_count"] == 0
    assert trends["total_samples"] == 0 and trends["trend_threshold_percent"] == 10.0
    assert trends["sampling_interval_seconds"] == 10 and trends["retention_minutes"] == 120


def test_history_reports_when_disabled(history):
    _write_state(0, True)
    res = registry.execute("get_metric_history", {"metric": "rss_bytes"})
    assert "DEBUG_AGENT_METRICS_INTERVAL_SECONDS=0" in res["error"]
    assert res["sampling_interval_seconds"] == 0 and res["window_minutes"] == 0
    trends = registry.execute("get_metric_trends", {})
    assert "DEBUG_AGENT_METRICS_INTERVAL_SECONDS=0" in trends["error"]
    assert trends["trends"] == []


def test_history_metric_unavailable_on_this_runtime(history):
    for i in range(3):
        mh.record_sample(at(i, heap_used_bytes=1.0))
    res = tool("get_metric_history", {"metric": "rss_bytes"})
    assert res["available"] is False
    assert res["message"] == "rss_bytes is not available on this platform or runtime"
    assert res["points"] == [[at(i).ts, None] for i in range(3)]
    assert res["summary"] == {"trend": "unknown"}


def test_history_no_value_in_the_window(history):
    # measurable, but null inside the window: the history-only note names the description.
    for i in range(6):
        mh.record_sample(at(i, rss_bytes=None if i >= 3 else float(i)))
    history["now"] = at(5).ts
    res = tool("get_metric_history", {"metric": "rss_bytes", "last_minutes": 0.25})  # samples 4 and 5
    assert res["available"] is True and res["sample_count"] == 2
    assert [p[1] for p in res["points"]] == [None, None]
    assert res["note"].startswith("no value in the window: Resident set size")
    assert res["summary"] == {"trend": "unknown"}


def test_history_young_history_note(history):
    for i in range(6):
        mh.record_sample(at(i, heap_used_bytes=float(i)))
    history["now"] = at(5).ts  # 50 s after mount
    history_res = registry.execute("get_metric_history", {"metric": "heap_used_bytes"})
    trends_res = registry.execute("get_metric_trends", {})
    for res in (history_res, trends_res):
        assert "history covers only 50 s since the agent was mounted" in res["note"], res
    assert "only 2 sample(s)" not in history_res["note"]  # six samples: no short-window warning
    # Once the buffer reaches back beyond two minutes the warning disappears.
    history["now"] = at(5).ts + 120_000
    res = tool("get_metric_trends")
    assert res["sample_count"] == 6 and "note" not in res


def test_history_ring_keeps_the_last_720_samples(history):
    for i in range(mh.HISTORY_CAPACITY + 10):
        mh.record_sample(at(i, heap_used_bytes=float(i)))
    samples, interval = mh.history_snapshot()
    assert len(samples) == mh.HISTORY_CAPACITY == 720 and interval == 10
    assert samples[0].ts == at(10).ts and samples[-1].ts == at(mh.HISTORY_CAPACITY + 9).ts
    history["now"] = at(mh.HISTORY_CAPACITY + 9).ts
    # A window larger than the retention is clamped to it.
    res = tool("get_metric_history", {"metric": "heap_used_bytes", "last_minutes": 100000})
    want_number("window_minutes", res["window_minutes"], 120)
    assert res["sample_count"] == 720 and res["total_samples"] == 720
    assert len(point_values(res)) == mh.HISTORY_DEFAULT_POINTS
    first, last = point_values(res)[0], point_values(res)[-1]
    # Buckets are stamped with their first timestamp: the last of 60 buckets starts
    # shortly before the newest sample.
    assert first[0] == at(10).ts and at(700).ts < last[0] <= at(729).ts and first[1] < last[1]


def test_history_clamps_max_points_and_window(history):
    for i in range(400):
        mh.record_sample(at(i, heap_used_bytes=float(i)))
    history["now"] = at(399).ts
    res = tool("get_metric_history", {"metric": "heap_used_bytes", "last_minutes": 120, "max_points": 5000})
    assert len(point_values(res)) == mh.HISTORY_MAX_POINTS == 300
    # Garbage max_points values keep the default; a window above 1440 min is capped.
    assert len(point_values(tool("get_metric_history", {"metric": "heap_used_bytes", "max_points": "x"}))) == 60
    assert len(point_values(tool("get_metric_history", {"metric": "heap_used_bytes", "max_points": None}))) == 60
    assert len(point_values(tool("get_metric_history", {"metric": "heap_used_bytes", "max_points": 7}))) == 7
    assert len(point_values(tool("get_metric_history", {"metric": "heap_used_bytes", "max_points": "20"}))) == 20
    want_number("window", tool("get_metric_history", {"metric": "heap_used_bytes", "last_minutes": 9999})["window_minutes"], 120)


# ---------- get_metric_trends ----------


def test_trends_most_changed_first_with_unavailable_list(history):
    for i in range(6):
        mh.record_sample(at(i, rss_bytes=float(100 + 20 * i), heap_used_bytes=50.0))
    history["now"] = at(5).ts

    res = tool("get_metric_trends")
    trends = res["trends"]
    assert [t["metric"] for t in trends] == ["rss_bytes", "heap_used_bytes"]
    top = trends[0]
    assert top["trend"] == "rising" and top["kind"] == "gauge" and top["unit"] == "bytes"
    # First third of the window averages 110, last third 190: +72.7%.
    want_number("rss change_percent", top["change_percent"], 72.7273)
    want_number("rss current", top["current"], 200)
    want_number("rss first", top["first"], 100)
    want_number("rss avg", top["avg"], 150)
    assert top["description"].startswith("Resident set size")
    calm = trends[1]
    assert calm["metric"] == "heap_used_bytes" and calm["trend"] == "flat" and calm["change_percent"] == 0
    assert calm["min"] == calm["max"] == 50 and calm["current"] == 50
    assert "note" not in calm
    assert res["unavailable_metrics"] == [d.name for d in mh.METRIC_DEFS if d.name not in ("rss_bytes", "heap_used_bytes")]
    for name in ("cpu_percent", "request_rate", "gc_pause_ms", "open_fds"):
        assert name in res["unavailable_metrics"]
    assert res["sample_count"] == 6 and res["total_samples"] == 6 and res["trend_threshold_percent"] == 10.0


def test_trends_unavailable_list_only_when_something_is_missing(history):
    # A sample with every field set produces no unavailable_metrics key at all.
    fields = [f for f in mh.MetricSample.__dataclass_fields__ if f != "ts"]
    for i in range(3):
        mh.record_sample(mh.MetricSample(ts=at(i).ts, **{f: 1.0 for f in fields}))
    history["now"] = at(2).ts
    res = tool("get_metric_trends")
    assert "unavailable_metrics" not in res
    assert sorted(t["metric"] for t in res["trends"]) == sorted(d.name for d in mh.METRIC_DEFS)
    # Every series is flat at a constant 1.0, except request_latency_ms: no request
    # completed (the count did not move), so it has no value and reports unknown.
    trends = {t["metric"]: t["trend"] for t in res["trends"]}
    assert trends.pop("request_latency_ms") == "unknown"
    assert set(trends.values()) == {"flat"}, trends


def test_trends_short_window_note_and_sample_count(history):
    for i in range(6):
        mh.record_sample(at(i, rss_bytes=float(100 + 20 * i), heap_used_bytes=50.0))
    history["now"] = at(5).ts
    # A window that only covers the last two samples says so instead of
    # presenting a two-point trend as a finding; both notes are joined.
    short = tool("get_metric_trends", {"last_minutes": 0.25})
    assert short["sample_count"] == 2
    assert short["note"].startswith("only 2 sample(s) in the window: trends become meaningful after a few minutes")
    assert "history covers only 50 s since the agent was mounted" in short["note"]
    # With six samples in the window and two minutes of history there is nothing to say.
    history["now"] = at(5).ts + 120_000
    full = tool("get_metric_trends")
    assert full["sample_count"] == 6 and "note" not in full


def test_trends_zero_start_is_rising_without_change_percent(history):
    for i in range(6):
        mh.record_sample(at(i, error_count=0.0 if i < 3 else float(i)))
    history["now"] = at(5).ts
    res = tool("get_metric_trends")
    row = next(t for t in res["trends"] if t["metric"] == "error_rate")
    assert row["trend"] == "rising" and row["change_percent"] is None
    assert row["note"] == "was zero at the start of the window"
    # It sorts as a 100% change, above a flat metric with a tiny change.
    for i in range(6):
        mh.record_sample(at(i, thread_count=float(10 + i)))
    rows = tool("get_metric_trends")["trends"]
    assert rows[0]["metric"] == "error_rate" and rows[1]["metric"] == "thread_count"


def test_trends_falling_and_ties_are_ordered_by_name(history):
    # heap = 2 x rss: identical change, so the tie is broken by metric name.
    for i in range(6):
        mh.record_sample(at(i, rss_bytes=float(200 - 20 * i), heap_used_bytes=float(400 - 40 * i)))
    history["now"] = at(5).ts
    rows = tool("get_metric_trends")["trends"]
    assert [(r["metric"], r["trend"]) for r in rows] == [("heap_used_bytes", "falling"), ("rss_bytes", "falling")]
    # First third (k = 2) averages 190, last third 110 for rss: -42.1%; heap scales the same.
    want_number("rss change", rows[1]["change_percent"], -42.1053)
    want_number("heap change", rows[0]["change_percent"], -42.1053)


# ---------- recorder mechanics ----------


def test_collector_failure_drops_the_sample_and_the_loop_continues(monkeypatch):
    _reset()
    calls = []
    history = {"now": HISTORY_BASE}

    def collector():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("collector exploded")
        history["now"] += 10_000
        return mh.MetricSample(ts=history["now"], heap_used_bytes=float(len(calls)))

    monkeypatch.setattr(mh, "_collect", collector)
    monkeypatch.setattr(mh, "_clock", lambda: history["now"])
    mh.sample_metrics()
    assert mh.history_snapshot()[0] == []  # a raising collector recorded nothing

    # The loop itself keeps going after a failure: 20 ms cadence, stopped after the second sample.
    stop = threading.Event()
    thread = threading.Thread(target=mh._run_sampler, args=(0.02, stop), daemon=True)
    thread.start()
    deadline = time.monotonic() + 2
    while len(mh.history_snapshot()[0]) < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    stop.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
    samples = mh.history_snapshot()[0]
    assert [s.heap_used_bytes for s in samples] == [2.0, 3.0]


def test_normalize_metrics_interval():
    cases = {0: 0, -5: 10, 5: 5, 3600: 3600, 3601: 10, 5000: 10}
    for raw, want in cases.items():
        assert normalize_metrics_interval(raw) == want, raw
    assert DEFAULT_METRICS_INTERVAL_SECONDS == 10 and MAX_METRICS_INTERVAL_SECONDS == 3600


def test_metrics_interval_comes_from_the_environment(monkeypatch):
    for raw, want in [("0", 0), ("1", 1), ("5", 5), ("3600", 3600), ("3601", 10), ("-5", 10), ("abc", 10), ("", 10)]:
        monkeypatch.setenv("DEBUG_AGENT_METRICS_INTERVAL_SECONDS", raw)
        assert AgentConfig.from_env().metrics_interval_seconds == want, raw
    monkeypatch.delenv("DEBUG_AGENT_METRICS_INTERVAL_SECONDS")
    assert AgentConfig.from_env().metrics_interval_seconds == 10
    assert AgentConfig().metrics_interval_seconds == 10


def test_engine_start_launches_the_sampler_once_per_process(history, monkeypatch):
    # Resolve the module the way DebugEngine does (``debug_agent.inspectors.metric_history``):
    # test_hardening_unit re-imports the package, after which a name bound at
    # collection time may point at the previous module generation.
    import debug_agent.inspectors

    target = debug_agent.inspectors.metric_history
    calls = []
    monkeypatch.setattr(target, "start_metric_sampler", lambda seconds: calls.append(seconds))
    DebugEngine(make_config(metrics_interval_seconds=7))
    DebugEngine(make_config(metrics_interval_seconds=9))
    assert calls == [7, 9]
    # Every framework factory builds an engine, so mounting starts the recorder.
    from debug_agent.middleware import create_flask_blueprint, create_fastapi_router

    create_flask_blueprint(make_config(metrics_interval_seconds=3600))
    create_fastapi_router(make_config(metrics_interval_seconds=3600))
    assert calls == [7, 9, 3600, 3600]
    # A disabled agent mounts nothing: no engine, no sampler.
    create_flask_blueprint(make_config(enabled=False))
    create_fastapi_router(make_config(enabled=False))
    assert len(calls) == 4


def test_tools_start_the_recorder_lazily_unless_disabled(monkeypatch):
    _reset()
    _write_state(DEFAULT_METRICS_INTERVAL_SECONDS, False)
    monkeypatch.setenv("DEBUG_AGENT_METRICS_INTERVAL_SECONDS", "0")
    res = registry.execute("get_metric_trends", {})
    assert "DEBUG_AGENT_METRICS_INTERVAL_SECONDS=0" in res["error"]
    assert mh.sampler_state() == (True, 0)  # explicitly disabled: stays disabled, no thread
    assert mh._thread is None


def test_tools_are_read_only_and_offered_to_the_model():
    offered = {s["function"]["name"] for s in registry.all_schemas()}
    builder = SystemPromptBuilder(registry)
    for name in ("get_metric_history", "get_metric_trends"):
        tool_def = registry.get(name)
        assert tool_def is not None and tool_def.mutating is False, name
        assert name not in registry.mutating_names()
        assert name in offered, f"{name} is not offered to the model"
        assert builder._extract_category(name) == "Metrics"
    params = registry.get("get_metric_history").schema()["function"]["parameters"]
    assert set(params["properties"]) == {"metric", "last_minutes", "max_points"}
    assert params["required"] == ["metric"]
    assert params["properties"]["metric"]["type"] == "string"
    assert params["properties"]["last_minutes"]["type"] == "number"
    assert params["properties"]["max_points"]["type"] == "integer"
    trends_params = registry.get("get_metric_trends").schema()["function"]["parameters"]
    assert set(trends_params["properties"]) == {"last_minutes"} and trends_params["required"] == []
    # ToolParam descriptors never reach the bodies: omitted optional arguments are None.
    seen = {}
    original = mh.get_metric_history

    def spy(metric=None, last_minutes=None, max_points=None):
        seen.update(metric=metric, last_minutes=last_minutes, max_points=max_points)
        return {"ok": True}

    registry.get("get_metric_history").func = spy
    try:
        assert registry.execute("get_metric_history", {"metric": "rss_bytes"}) == {"ok": True}
    finally:
        registry.get("get_metric_history").func = original
    assert seen == {"metric": "rss_bytes", "last_minutes": None, "max_points": None}
    assert not any(isinstance(v, ToolParam) for v in seen.values())


def test_counters_advance_by_the_expected_deltas(history):
    before = mh.collect_metric_sample()
    time.sleep(0.005)  # a measurable interval for cpu_percent
    http_tracker.record_request("GET", "/ok", 200, 5, "c")
    http_tracker.record_request("GET", "/boom", 500, 25, "c")
    http_tracker.record_request("GET", "/nf", 404, 1, "c")
    error_tracking.capture_error(RuntimeError, RuntimeError("captured"), None)
    end = http_tracker.begin_request("GET", "/slow", "c")
    after = mh.collect_metric_sample()
    end(200)

    want_number("request count delta", after.request_count - before.request_count, 3)
    want_number("5xx delta", after.response_5xx - before.response_5xx, 1)
    want_number("4xx delta", after.response_4xx - before.response_4xx, 1)
    want_number("duration delta", after.request_ms_total - before.request_ms_total, 31)
    want_number("error delta", after.error_count - before.error_count, 1)
    want_number("active delta", after.active_requests - before.active_requests, 1)
    # The end() callback goes through record_request and is counted too.
    final = mh.collect_metric_sample()
    want_number("request count after end", final.request_count - after.request_count, 1)
    want_number("duration after end", final.request_ms_total - after.request_ms_total, 0, tolerance=5_000)
    assert after.active_requests == 1 and final.active_requests == 0
    assert after.thread_count >= 1 and after.cpu_seconds_total > 0
    assert after.cpu_percent is None or after.cpu_percent >= 0  # first sample has no predecessor
    assert after.gc_count is not None and after.gc_pause_ms_total is not None
    assert after.gc_count >= before.gc_count
    assert after.gc_collected_total is not None
    assert "status4xx" in http_tracker.http_totals() and http_tracker.http_totals()["count"] >= 4
    assert error_tracking.error_count_total() >= 1


def test_start_is_idempotent_first_start_wins_and_samples_immediately():
    """Runs the REAL sampler: the first start wins, the first sample is immediate,
    and 0 disables without a thread. Leaves a not-started recorder behind."""
    mh.stop_metric_sampler()
    with mh._lock:
        mh._ring = [None] * mh.HISTORY_CAPACITY
        mh._len = mh._next = 0
        mh._interval = DEFAULT_METRICS_INTERVAL_SECONDS
        mh._started = False

    mh.start_metric_sampler(3600)
    mh.start_metric_sampler(1)  # ignored: the first start wins
    mh.start_metric_sampler(0)

    deadline = time.monotonic() + 2
    while True:
        samples, interval = mh.history_snapshot()
        if samples:
            break
        assert time.monotonic() < deadline, "the sampler took no first sample within 2 s"
        time.sleep(0.01)
    assert interval == 3600 and mh.sampler_state() == (True, 3600)
    first = samples[0]
    assert first.thread_count >= 1 and first.cpu_seconds_total > 0 and first.active_requests == 0
    assert first.request_count is not None and first.error_count is not None
    # stdlib fallbacks: without psutil, macOS still reports memory and descriptors.
    if sys.platform == "darwin":
        assert first.rss_bytes is not None and first.rss_bytes > 0  # getrusage ru_maxrss (peak)
        assert first.open_fds is not None and first.open_fds > 0  # /dev/fd
    thread = mh._thread
    assert thread.daemon and thread.name == mh.SAMPLER_THREAD_NAME and thread.is_alive()
    mh.stop_metric_sampler()
    assert not thread.is_alive()

    # The disabled recorder never starts a thread and says so through the tools.
    with mh._lock:
        mh._ring = [None] * mh.HISTORY_CAPACITY
        mh._len = mh._next = 0
        mh._started = False
    mh.start_metric_sampler(0)
    assert mh.sampler_state() == (True, 0) and mh._thread is None
    assert "DEBUG_AGENT_METRICS_INTERVAL_SECONDS=0" in registry.execute("get_metric_trends", {})["error"]

    with mh._lock:  # production state for the suites that run after this one
        mh._started = False
        mh._interval = DEFAULT_METRICS_INTERVAL_SECONDS
