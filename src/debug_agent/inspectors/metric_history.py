"""Flight recorder: metric history and trends (mirrors go-debug-agent inspector_history.go).

Every other inspector reports the present. The flight recorder samples a fixed
set of process metrics every ``DEBUG_AGENT_METRICS_INTERVAL_SECONDS`` seconds from
the moment the agent is mounted (``DebugEngine`` starts it), keeps the last 720
samples in a bounded ring buffer and serves them through ``get_metric_history``
and ``get_metric_trends``, so the model can answer "is it growing", "when did it
start" and "is it getting worse" instead of only "how is it right now".

The recorder only observes: one daemon thread, a fixed-size buffer, no allocation
proportional to the load of the host, never a child process, and a collector that
raises has its sample dropped instead of propagated. Metric names and their
meaning are shared verbatim with the other debug-agent ports; keep them aligned.
"""

from __future__ import annotations

import gc
import logging
import math
import os
import sys
import threading
import time
import tracemalloc
from dataclasses import dataclass
from typing import Any, Callable

from debug_agent.config import (
    DEFAULT_METRICS_INTERVAL_SECONDS,
    METRICS_INTERVAL_ENV,
    MAX_METRICS_INTERVAL_SECONDS,
    metrics_interval_from_env,
    normalize_metrics_interval,
)
from debug_agent.inspectors import error_tracking, http_tracker
from debug_agent.runtime_switch import is_enabled
from debug_agent.tool_registry import ToolParam, debug_tool

logger = logging.getLogger("debug_agent")

HISTORY_CAPACITY = 720  # samples kept (2 h at the default interval)
HISTORY_DEFAULT_WINDOW_MIN = 10.0
HISTORY_MAX_WINDOW_MIN = 1440.0
HISTORY_DEFAULT_POINTS = 60
HISTORY_MAX_POINTS = 300
HISTORY_TREND_THRESHOLD_PERCENT = 10.0
HISTORY_YOUNG_SECONDS = 120  # below this age the buffer still reflects start-up
SAMPLER_THREAD_NAME = "debug-agent-metric-sampler"


# ─── Sample and metric definitions ─────────────────────────────────────────────


@dataclass
class MetricSample:
    """One tick of the flight recorder.

    ``None`` is a value the platform cannot provide (reported as null); the
    cumulative ``*_total`` fields feed the ``per_interval`` metrics, which
    describe the interval that ended at ``ts``.
    """

    ts: int  # unix milliseconds
    rss_bytes: float | None = None            # resident set size
    heap_used_bytes: float | None = None      # bytes traced by tracemalloc
    cpu_seconds_total: float | None = None    # cumulative user+system CPU time of the process
    cpu_percent: float | None = None          # CPU time since the previous sample, percent of one core
    thread_count: float | None = None         # Python threads alive
    open_fds: float | None = None             # open file descriptors
    active_requests: float | None = None      # HTTP requests in flight (0 when nothing is wrapped)
    gc_count: float | None = None             # GC cycles completed since the agent was mounted
    gc_pause_ms_total: float | None = None    # cumulative GC pause time, ms
    gc_collected_total: float | None = None   # cumulative Python objects freed by the GC
    ctx_switches_total: float | None = None   # cumulative involuntary context switches
    request_count: float | None = None        # HTTP requests recorded by the tracker, cumulative
    request_ms_total: float | None = None     # their total duration, ms, cumulative
    response_5xx: float | None = None         # cumulative 5xx responses
    response_4xx: float | None = None         # cumulative 4xx responses
    error_count: float | None = None          # errors captured by capture_error, cumulative


@dataclass
class MetricDef:
    name: str
    kind: str  # "gauge" (sampled) or "per_interval" (for the interval ending at the sample)
    unit: str
    desc: str
    present: Callable[[MetricSample], bool]                 # the runtime/platform can measure it
    at: Callable[[int, list[MetricSample]], float | None]   # value of sample i (None = no value)


def sampled(get: Callable[[MetricSample], float | None]) -> Callable[[int, list[MetricSample]], float | None]:
    def read(i: int, samples: list[MetricSample]) -> float | None:
        return get(samples[i])

    return read


def since_previous(f: Callable[[MetricSample, MetricSample], float | None]) -> Callable[[int, list[MetricSample]], float | None]:
    """Derive an interval value from two consecutive samples; the first sample has no predecessor."""

    def read(i: int, samples: list[MetricSample]) -> float | None:
        if i == 0:
            return None
        return f(samples[i - 1], samples[i])

    return read


def per_second(counter: Callable[[MetricSample], float | None]) -> Callable[[MetricSample, MetricSample], float | None]:
    """Turn a cumulative counter into a rate over the interval."""

    def read(prev: MetricSample, cur: MetricSample) -> float | None:
        a, b = counter(prev), counter(cur)
        if a is None or b is None:
            return None
        secs = (cur.ts - prev.ts) / 1000
        if secs <= 0:
            return None
        return max(0.0, b - a) / secs

    return read


def delta(total: Callable[[MetricSample], float | None]) -> Callable[[MetricSample, MetricSample], float | None]:
    """Difference of a cumulative counter between two samples (never negative)."""

    def read(prev: MetricSample, cur: MetricSample) -> float | None:
        a, b = total(prev), total(cur)
        if a is None or b is None:
            return None
        return max(0.0, b - a)

    return read


def has(get: Callable[[MetricSample], float | None]) -> Callable[[MetricSample], bool]:
    def check(sample: MetricSample) -> bool:
        return get(sample) is not None

    return check


def _latency(prev: MetricSample, cur: MetricSample) -> float | None:
    """Average duration of the requests completed over the interval; None when none completed."""
    if prev.request_count is None or cur.request_count is None:
        return None
    if prev.request_ms_total is None or cur.request_ms_total is None:
        return None
    n = cur.request_count - prev.request_count
    if n <= 0:
        return None
    return (cur.request_ms_total - prev.request_ms_total) / n


# METRIC_DEFS lists every metric the tools accept, in reporting order. The first
# thirteen names are the cross-port contract; the two after them are Python-specific.
METRIC_DEFS: list[MetricDef] = [
    MetricDef("rss_bytes", "gauge", "bytes",
              "Resident set size of the process (/proc/self/statm on Linux, psutil when importable; "
              "elsewhere the peak resident set size, getrusage ru_maxrss, where /proc is absent)",
              has(lambda s: s.rss_bytes), sampled(lambda s: s.rss_bytes)),
    MetricDef("heap_used_bytes", "gauge", "bytes",
              "Bytes currently allocated by Python objects as traced by tracemalloc (null unless tracemalloc.start() was called)",
              has(lambda s: s.heap_used_bytes), sampled(lambda s: s.heap_used_bytes)),
    MetricDef("cpu_percent", "per_interval", "percent_of_one_core",
              "Process CPU time (user+system, time.process_time) over the interval as a percent of one core; 100 = one full core, can exceed 100",
              has(lambda s: s.cpu_seconds_total), sampled(lambda s: s.cpu_percent)),
    MetricDef("thread_count", "gauge", "count",
              "Python threads alive at the sample (threading.active_count())",
              has(lambda s: s.thread_count), sampled(lambda s: s.thread_count)),
    MetricDef("open_fds", "gauge", "count",
              "Open file descriptors (Linux /proc/self/fd, psutil when importable, macOS/BSD /dev/fd; null elsewhere)",
              has(lambda s: s.open_fds), sampled(lambda s: s.open_fds)),
    MetricDef("active_requests", "gauge", "count",
              "HTTP requests in flight at the sample; only requests wrapped with begin_request are tracked",
              has(lambda s: s.active_requests), sampled(lambda s: s.active_requests)),
    MetricDef("request_rate", "per_interval", "per_second",
              "HTTP requests recorded by the tracker (record_request / begin_request) per second over the interval",
              has(lambda s: s.request_count), since_previous(per_second(lambda s: s.request_count))),
    MetricDef("request_latency_ms", "per_interval", "ms",
              "Average duration of the requests completed over the interval; null when no request completed",
              has(lambda s: s.request_ms_total), since_previous(_latency)),
    MetricDef("response_5xx_rate", "per_interval", "per_second",
              "5xx responses recorded by the tracker per second over the interval",
              has(lambda s: s.response_5xx), since_previous(per_second(lambda s: s.response_5xx))),
    MetricDef("response_4xx_rate", "per_interval", "per_second",
              "4xx responses recorded by the tracker per second over the interval",
              has(lambda s: s.response_4xx), since_previous(per_second(lambda s: s.response_4xx))),
    MetricDef("error_rate", "per_interval", "per_second",
              "Errors captured by capture_error / the sys.excepthook per second over the interval",
              has(lambda s: s.error_count), since_previous(per_second(lambda s: s.error_count))),
    MetricDef("gc_pause_ms", "per_interval", "ms",
              "Total garbage-collection pause time during the interval (wall time inside gc.callbacks start/stop, all generations)",
              has(lambda s: s.gc_pause_ms_total), since_previous(delta(lambda s: s.gc_pause_ms_total))),
    MetricDef("gc_count", "gauge", "count",
              "Garbage collections completed since the agent was mounted (cumulative, all generations)",
              has(lambda s: s.gc_count), sampled(lambda s: s.gc_count)),
    MetricDef("gc_collected_objects", "per_interval", "count",
              "Python objects freed by the garbage collector over the interval (all generations)",
              has(lambda s: s.gc_collected_total), since_previous(delta(lambda s: s.gc_collected_total))),
    MetricDef("involuntary_ctx_switches", "per_interval", "per_second",
              "Involuntary context switches per second (resource.getrusage): the process was preempted; null on Windows",
              has(lambda s: s.ctx_switches_total), since_previous(per_second(lambda s: s.ctx_switches_total))),
]


def find_metric_def(name: str) -> MetricDef | None:
    for definition in METRIC_DEFS:
        if definition.name == name:
            return definition
    return None


def metric_names() -> str:
    return ", ".join(d.name for d in METRIC_DEFS)


# ─── Ring buffer and sampler ───────────────────────────────────────────────────


_lock = threading.Lock()
_ring: list[MetricSample | None] = [None] * HISTORY_CAPACITY
_len = 0
_next = 0
_interval = DEFAULT_METRICS_INTERVAL_SECONDS  # seconds between samples; 0 = disabled
_started = False                               # the sampler was started (or explicitly disabled)
_stop: threading.Event | None = None           # set to end a running sampler loop
_thread: threading.Thread | None = None

# Swapped by tests so the recorder and the tools run on a synthetic clock. The
# collector is bound at the bottom of this module (collect_metric_sample).
_clock: Callable[[], int] = lambda: int(time.time() * 1000)
_collect: Callable[[], MetricSample]


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def start_metric_sampler(interval_seconds: int) -> None:
    """Begin sampling once per process.

    The first start wins: a later call with another interval neither restarts the
    loop nor changes the reported cadence. ``0`` disables the recorder (the tools
    then say so). The thread is a daemon so it never keeps the process alive.
    """
    global _interval, _started, _stop, _thread
    interval = normalize_metrics_interval(_as_int(interval_seconds, DEFAULT_METRICS_INTERVAL_SECONDS))
    with _lock:
        if _started:
            return
        _started = True
        _interval = interval
        if interval == 0:
            return
        _stop = threading.Event()
        _thread = threading.Thread(
            target=_run_sampler, args=(float(interval), _stop), name=SAMPLER_THREAD_NAME, daemon=True
        )
        _thread.start()


def _run_sampler(every: float, stop: threading.Event) -> None:
    # The first sample is taken immediately so there is data right after mount.
    sample_metrics()
    while not stop.wait(every):
        sample_metrics()


def stop_metric_sampler() -> None:
    """End a running loop (used by tests and hosts with a lifecycle; production never stops)."""
    global _stop, _thread
    with _lock:
        stop, thread = _stop, _thread
        _stop, _thread = None, None
    if stop is not None:
        stop.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=2)


def sample_metrics() -> None:
    """Take one sample.

    A collector that raises has its sample dropped: the recorder must never
    change how the host application fails.

    The runtime gate comes first: no sample is taken while the agent is switched
    off (``DEBUG_AGENT_RUNTIME_TOGGLE``). The retained history is kept and
    sampling resumes when the gate opens.
    """
    if not is_enabled():
        return
    try:
        sample = _collect()
    except Exception:  # noqa: BLE001 - observation must never propagate into the host
        logger.debug("flight recorder: sample dropped, the collector raised", exc_info=True)
        return
    if isinstance(sample, MetricSample):
        record_sample(sample)


def record_sample(sample: MetricSample) -> None:
    global _len, _next
    with _lock:
        _ring[_next] = sample
        _next = (_next + 1) % HISTORY_CAPACITY
        if _len < HISTORY_CAPACITY:
            _len += 1


def history_snapshot() -> tuple[list[MetricSample], int]:
    """The retained samples, oldest first, and the sampling interval."""
    with _lock:
        out: list[MetricSample] = []
        start = (_next - _len) % HISTORY_CAPACITY
        for i in range(_len):
            sample = _ring[(start + i) % HISTORY_CAPACITY]
            if sample is not None:
                out.append(sample)
        return out, _interval


def sampler_state() -> tuple[bool, int]:
    """(started, interval): tests and diagnostics read the recorder's configuration."""
    with _lock:
        return _started, _interval


def ensure_history_started() -> None:
    """Cover callers that use the registry without an engine (execute from their
    own loop): the recorder starts lazily with the environment interval. An
    engine that disabled it stays disabled."""
    with _lock:
        started = _started
    if not started:
        start_metric_sampler(metrics_interval_from_env())


# ─── Series helpers ────────────────────────────────────────────────────────────


@dataclass
class HistoryPoint:
    ts: int
    value: float | None


def series_of(definition: MetricDef, samples: list[MetricSample]) -> list[HistoryPoint]:
    """The metric's points over the samples, oldest first.

    A per-interval metric has no value before the second sample (no predecessor);
    only a platform gap leaves a null inside a series.
    """
    pts: list[HistoryPoint] = []
    for i, sample in enumerate(samples):
        if i == 0 and definition.kind == "per_interval":
            continue
        pts.append(HistoryPoint(sample.ts, definition.at(i, samples)))
    return pts


def window_of(pts: list[HistoryPoint], cutoff: int) -> list[HistoryPoint]:
    return [p for p in pts if p.ts >= cutoff]


def values_of(pts: list[HistoryPoint]) -> list[float]:
    return [p.value for p in pts if p.value is not None]


def downsample(pts: list[HistoryPoint], max_points: int) -> list[HistoryPoint]:
    """Average the points into at most ``max_points`` time buckets so the model
    never receives more than a few hundred numbers. A bucket without any value
    keeps its place on the time axis with a null at its first timestamp."""
    if len(pts) <= max_points:
        return pts
    out: list[HistoryPoint] = []
    t0, t1 = pts[0].ts, pts[-1].ts
    span = float(t1 - t0) + 1
    i = 0
    for b in range(max_points):
        if i >= len(pts):
            break
        end = t0 + int(span * (b + 1) / max_points)
        first = pts[i]
        total = 0.0
        n = 0
        while i < len(pts) and pts[i].ts < end:
            if pts[i].value is not None:
                total += pts[i].value
                n += 1
            i += 1
        out.append(HistoryPoint(first.ts, total / n if n else None))
    return out


def round4(value: float) -> float:
    """Round to 4 decimals, half away from zero (same arithmetic as the Go port)."""
    scaled = value * 1e4
    rounded = math.floor(scaled + 0.5) if scaled >= 0 else -math.floor(-scaled + 0.5)
    return rounded / 1e4


def mean(values: list[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def summarize(values: list[float]) -> dict[str, Any]:
    """Describe a series.

    The trend compares the average of the first third of the window with the
    average of the last third: "rising" or "falling" once they differ by at least
    HISTORY_TREND_THRESHOLD_PERCENT percent, "flat" otherwise, "unknown" without
    any value. A metric that leaves zero is reported as rising without a change
    percent. Identical to every other port.
    """
    out: dict[str, Any] = {"trend": "unknown"}
    n = len(values)
    if n == 0:
        return out
    out["first"] = round4(values[0])
    out["last"] = round4(values[n - 1])
    out["min"] = round4(min(values))
    out["max"] = round4(max(values))
    out["avg"] = round4(mean(values))

    k = n // 3
    first, last = values[0], values[n - 1]
    if k > 0:
        first, last = mean(values[:k]), mean(values[n - k:])
    if first == 0 and last == 0:
        out["change_percent"] = 0.0
        out["trend"] = "flat"
    elif first == 0:
        out["change_percent"] = None
        out["trend"] = "rising"
        out["note"] = "was zero at the start of the window"
    else:
        change = (last - first) / abs(first) * 100
        out["change_percent"] = round4(change)
        if change >= HISTORY_TREND_THRESHOLD_PERCENT:
            out["trend"] = "rising"
        elif change <= -HISTORY_TREND_THRESHOLD_PERCENT:
            out["trend"] = "falling"
        else:
            out["trend"] = "flat"
    return out


def arg_number(value: Any) -> float | None:
    """A numeric tool argument as float (numbers and numeric strings); None otherwise.

    ``None``, booleans, blank strings and a stray ``ToolParam`` descriptor all
    yield None so the caller falls back to its default.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def history_window(last_minutes: Any, interval: int) -> float:
    """Resolve the requested window (minutes) against the retention."""
    retention_min = interval * HISTORY_CAPACITY / 60
    window = HISTORY_DEFAULT_WINDOW_MIN
    requested = arg_number(last_minutes)
    if requested is not None and requested > 0:
        window = requested
    if window > HISTORY_MAX_WINDOW_MIN:
        window = HISTORY_MAX_WINDOW_MIN
    if window > retention_min:
        window = retention_min
    return window


def points_json(pts: list[HistoryPoint]) -> list[list[Any]]:
    return [[p.ts, None if p.value is None else round4(p.value)] for p in pts]


def young_history_note(samples: list[MetricSample], now: int) -> str:
    """Warn while the buffer still starts at the agent's mount: imports, caches
    and JIT-like warm-up dominate the first minutes."""
    if not samples:
        return ""
    age = (now - samples[0].ts) / 1000
    if age >= HISTORY_YOUNG_SECONDS:
        return ""
    return f"history covers only {age:.0f} s since the agent was mounted: start-up effects can dominate trends"


def _short_window_note(count: int) -> str:
    return f"only {count} sample(s) in the window: trends become meaningful after a few minutes"


NO_SAMPLES_MESSAGE = (
    "No metric samples yet: the flight recorder takes its first sample when the agent is mounted "
    "and then every sampling_interval_seconds."
)
DISABLED_ERROR = f"metric history is disabled: {METRICS_INTERVAL_ENV}=0"


# ─── Tools ─────────────────────────────────────────────────────────────────────


@debug_tool(
    "get_metric_history",
    "Time series of one process metric sampled by the agent's flight recorder every "
    "DEBUG_AGENT_METRICS_INTERVAL_SECONDS (default 10 s, up to 2 h kept): " + metric_names()
    + ". Returns points (oldest first, averaged when there are more than max_points) and a summary "
    "with a trend: rising/falling when the last third of the window differs from the first third by "
    "10% or more. Use it to answer \"is it growing\", \"when did it start\" and \"is it getting worse\"; "
    "start with get_metric_trends to see which metric changed.",
    {
        "metric": ToolParam("Metric name: " + metric_names()),
        "last_minutes": ToolParam("Window ending now, in minutes (default 10, capped at the retention)", required=False),
        "max_points": ToolParam("Max points returned; older points are averaged into buckets (default 60, max 300)", required=False),
    },
)
def get_metric_history(
    metric: str = ToolParam("Metric name"),
    last_minutes: float = ToolParam("Window in minutes", required=False),
    max_points: int = ToolParam("Max points", required=False),
) -> dict:
    ensure_history_started()
    # The registry already refuses an absent or blank required ``metric`` with
    # "metric is required"; the body check covers direct calls and keeps the
    # accepted names in the message.
    name = metric.strip() if isinstance(metric, str) else ""
    if not name:
        return {"error": "metric is required; one of: " + metric_names()}
    definition = find_metric_def(name)
    if definition is None:
        return {"error": f'unknown metric "{name}"; one of: {metric_names()}'}
    samples, interval = history_snapshot()
    window = history_window(last_minutes, interval)
    base: dict[str, Any] = {
        "metric": definition.name,
        "kind": definition.kind,
        "unit": definition.unit,
        "description": definition.desc,
        "window_minutes": window,
        "sampling_interval_seconds": interval,
        "retention_minutes": round4(interval * HISTORY_CAPACITY / 60),
        "total_samples": len(samples),
    }
    if interval == 0:
        base["error"] = DISABLED_ERROR
        return base
    if not samples:
        base["message"] = NO_SAMPLES_MESSAGE
        base["sample_count"] = 0
        base["points"] = []
        base["summary"] = summarize([])
        return base
    now = _clock()
    cutoff = now - int(window * 60000)
    pts = window_of(series_of(definition, samples), cutoff)
    values = values_of(pts)
    limit = HISTORY_DEFAULT_POINTS
    requested = arg_number(max_points)
    if requested is not None and requested >= 1:
        limit = int(min(requested, HISTORY_MAX_POINTS))

    base["sample_count"] = len(pts)
    base["latest_sample_age_seconds"] = round4((now - samples[-1].ts) / 1000)
    base["points"] = points_json(downsample(pts, limit))
    base["summary"] = summarize(values)

    available = any(definition.present(s) for s in samples)
    base["available"] = available
    notes: list[str] = []
    if not available:
        base["message"] = definition.name + " is not available on this platform or runtime"
    elif not values:
        notes.append("no value in the window: " + definition.desc)
    elif len(values) < 3:
        notes.append(_short_window_note(len(values)))
    young = young_history_note(samples, now)
    if young:
        notes.append(young)
    if notes:
        base["note"] = "; ".join(notes)
    return base


@debug_tool(
    "get_metric_trends",
    "Trends of every sampled process metric over a window: current, min, max, average, change percent "
    "and trend (rising/falling at 10%, flat), most changed first. One call shows what is abnormal "
    "before drilling in with get_metric_history. Trends need a few minutes of samples after the agent was mounted.",
    {
        "last_minutes": ToolParam("Window ending now, in minutes (default 10, capped at the retention)", required=False),
    },
)
def get_metric_trends(last_minutes: float = ToolParam("Window in minutes", required=False)) -> dict:
    ensure_history_started()
    samples, interval = history_snapshot()
    window = history_window(last_minutes, interval)
    out: dict[str, Any] = {
        "window_minutes": window,
        "sampling_interval_seconds": interval,
        "retention_minutes": round4(interval * HISTORY_CAPACITY / 60),
        "total_samples": len(samples),
        "trend_threshold_percent": HISTORY_TREND_THRESHOLD_PERCENT,
        "trends": [],
    }
    if interval == 0:
        out["error"] = DISABLED_ERROR
        return out
    if not samples:
        out["message"] = NO_SAMPLES_MESSAGE
        out["sample_count"] = 0
        return out
    now = _clock()
    cutoff = now - int(window * 60000)
    in_window = sum(1 for s in samples if s.ts >= cutoff)
    out["sample_count"] = in_window
    out["latest_sample_age_seconds"] = round4((now - samples[-1].ts) / 1000)

    rows: list[tuple[float, str, dict[str, Any]]] = []
    unavailable: list[str] = []
    notes: list[str] = []
    for definition in METRIC_DEFS:
        if not any(definition.present(s) for s in samples):
            unavailable.append(definition.name)
            continue
        values = values_of(window_of(series_of(definition, samples), cutoff))
        row: dict[str, Any] = {
            "metric": definition.name, "kind": definition.kind,
            "unit": definition.unit, "description": definition.desc,
        }
        summary = summarize(values)
        row.update(summary)
        if values:
            row["current"] = round4(values[-1])
        rows.append((_sort_key(summary), definition.name, row))
    # Most changed first; a metric rising from zero counts as a 100% change.
    rows.sort(key=lambda r: (-r[0], r[1]))
    out["trends"] = [row for _, _, row in rows]
    if unavailable:
        out["unavailable_metrics"] = unavailable
    if in_window < 3:
        notes.append(_short_window_note(in_window))
    young = young_history_note(samples, now)
    if young:
        notes.append(young)
    if notes:
        out["note"] = "; ".join(notes)
    return out


def _sort_key(summary: dict[str, Any]) -> float:
    change = summary.get("change_percent")
    if not isinstance(change, (int, float)) or isinstance(change, bool):
        return 100.0 if summary.get("trend") == "rising" else 0.0  # left zero during the window
    return abs(float(change))


# ─── Collector ─────────────────────────────────────────────────────────────────


@dataclass
class _CollectorState:
    """The previous sample's cumulative values and the mount-time GC baseline."""

    valid: bool = False
    ts: int = 0
    cpu_seconds: float = 0.0
    gc_collections: int = 0
    gc_cycles: float = 0.0


_collector = _CollectorState()

_gc_lock = threading.Lock()
_gc_callback_installed = False
_gc_depth = 0
_gc_started_at = 0.0
_gc_pause_ns = 0.0

_psutil_module: Any = None
_psutil_checked = False


def _psutil() -> Any:
    """The ``psutil`` module when importable (never installed by the agent); None otherwise."""
    global _psutil_module, _psutil_checked
    if not _psutil_checked:
        _psutil_checked = True
        try:
            import psutil  # type: ignore[import-not-found]
            _psutil_module = psutil
        except Exception:  # noqa: BLE001 - ImportError or a broken install: report nothing
            _psutil_module = None
    return _psutil_module


def _resident_set_size() -> float | None:
    """Resident set size in bytes: /proc/self/statm on Linux, psutil elsewhere, then the
    stdlib's getrusage peak; None when nothing is readable.

    ru_maxrss is the PEAK resident set size (bytes on macOS/BSD, kilobytes on Linux,
    where /proc wins anyway) - a high-water mark rather than the current size.
    """
    try:
        with open("/proc/self/statm", "rb") as fh:
            fields = fh.read().split()
        if len(fields) > 1:
            return float(int(fields[1]) * os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError):
        pass
    psutil = _psutil()
    if psutil is not None:
        try:
            return float(psutil.Process(os.getpid()).memory_info().rss)
        except Exception:  # noqa: BLE001 - observation only
            return None
    try:
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except (ImportError, OSError, ValueError, AttributeError):
        return None
    if peak <= 0:
        return None
    return float(peak) if sys.platform == "darwin" else float(peak) * 1024


def _heap_used_bytes() -> float | None:
    """Bytes traced by tracemalloc; None unless tracing is on (the host decides that)."""
    try:
        if not tracemalloc.is_tracing():
            return None
        return float(tracemalloc.get_traced_memory()[0])
    except Exception:  # noqa: BLE001 - observation only
        return None


def _open_fd_count() -> float | None:
    """Open file descriptors: /proc/self/fd, psutil, then /dev/fd on macOS/BSD
    (which lists the calling process's descriptors); None elsewhere."""
    try:
        return float(len(os.listdir("/proc/self/fd")))
    except OSError:
        pass
    psutil = _psutil()
    if psutil is not None:
        try:
            return float(psutil.Process(os.getpid()).num_fds())
        except Exception:  # noqa: BLE001 - not supported on this platform (e.g. Windows)
            pass
    if sys.platform in ("darwin", "freebsd", "openbsd", "netbsd"):
        try:
            return float(len(os.listdir("/dev/fd")))
        except OSError:
            return None
    return None


def _involuntary_ctx_switches() -> float | None:
    try:
        import resource
    except ImportError:  # Windows
        return None
    try:
        return float(resource.getrusage(resource.RUSAGE_SELF).ru_nivcsw)
    except (OSError, ValueError, AttributeError):
        return None


def _on_gc_event(phase: str, info: dict) -> None:  # noqa: ANN001 - gc.callbacks signature
    """Accumulate the wall time spent inside collections (start -> stop, nested runs counted once)."""
    global _gc_depth, _gc_started_at, _gc_pause_ns
    try:
        if phase == "start":
            _gc_depth += 1
            if _gc_depth == 1:
                _gc_started_at = time.perf_counter()
        elif phase == "stop" and _gc_depth > 0:
            _gc_depth -= 1
            if _gc_depth == 0:
                _gc_pause_ns += (time.perf_counter() - _gc_started_at) * 1e9
    except Exception:  # noqa: BLE001 - never let the recorder break a collection
        pass


def _ensure_gc_callback() -> None:
    global _gc_callback_installed
    with _gc_lock:
        if _gc_callback_installed:
            return
        gc.callbacks.append(_on_gc_event)
        _gc_callback_installed = True


def gc_pause_ms_total() -> float:
    return _gc_pause_ns / 1e6


def collect_metric_sample() -> MetricSample:
    """Read every metric once. Cheap: no child process, a few syscalls and counters."""
    sample = MetricSample(ts=_clock())
    rss = _resident_set_size()
    if rss is not None:
        sample.rss_bytes = rss
    heap = _heap_used_bytes()
    if heap is not None:
        sample.heap_used_bytes = heap

    cpu = time.process_time()
    sample.cpu_seconds_total = cpu
    if _collector.valid and sample.ts > _collector.ts:
        sample.cpu_percent = max(0.0, cpu - _collector.cpu_seconds) / ((sample.ts - _collector.ts) / 1000) * 100

    sample.thread_count = float(threading.active_count())
    fds = _open_fd_count()
    if fds is not None:
        sample.open_fds = fds
    sample.active_requests = float(http_tracker.active_request_count())

    _ensure_gc_callback()
    stats = gc.get_stats()
    collections = sum(int(s.get("collections", 0)) for s in stats)
    collected = sum(int(s.get("collected", 0)) for s in stats)
    if _collector.valid:
        # The per-generation counts only ever grow; accumulate the deltas so the
        # first sample reports zero cycles "since the agent was mounted".
        _collector.gc_cycles += max(0, collections - _collector.gc_collections)
    sample.gc_count = _collector.gc_cycles
    sample.gc_pause_ms_total = gc_pause_ms_total()
    sample.gc_collected_total = float(collected)
    ctx = _involuntary_ctx_switches()
    if ctx is not None:
        sample.ctx_switches_total = ctx

    totals = http_tracker.http_totals()
    sample.request_count = float(totals["count"])
    sample.request_ms_total = float(totals["duration_ms"])
    sample.response_5xx = float(totals["status5xx"])
    sample.response_4xx = float(totals["status4xx"])
    sample.error_count = float(error_tracking.error_count_total())

    _collector.valid, _collector.ts, _collector.cpu_seconds, _collector.gc_collections = (
        True, sample.ts, cpu, collections
    )
    return sample


_collect = collect_metric_sample
