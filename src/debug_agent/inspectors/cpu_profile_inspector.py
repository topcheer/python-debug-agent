"""CPU profiler inspector: a sampling profiler over every thread of the process (M8 contract).

The profiler samples the Python stack of every thread (``sys._current_frames()``) from its
own daemon thread, so it sees the request threads of a web application, not only the thread
that started it. Before M8 the tool enabled cProfile on the thread that called it (a worker
of the tool pool, which then goes idle), so a profile held almost nothing of the application,
and a ``stop`` that ran on another worker left the hook on the starting thread. No hook is
installed anywhere now: ``start`` returns at once, the profile runs in the background for
``duration_seconds`` or until ``stop_cpu_profile``, and the result is read with
``stop_cpu_profile`` or ``get_top_functions``.

What a sample costs: one call of ``sys._current_frames()`` per interval (about 15 to 20
microseconds with a handful of threads), on the sampler thread; nothing on the other threads.
"""

from __future__ import annotations

import sys
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from debug_agent import frame_inspect
from debug_agent.tool_registry import debug_tool, ToolParam, positive_int

MAX_PROFILE_DURATION_SECONDS = 120
MAX_TOP_FUNCTIONS_LIMIT = 200
SAMPLING_INTERVAL_SECONDS = 0.02  # one sample of every thread every 20 ms
STACK_FRAMES_PER_SAMPLE = 64
JOIN_TIMEOUT_SECONDS = 2.0

BACKEND = "thread-sampler"

_lock = threading.Lock()
# The profile that is running (None when idle) and the last one that finished. The name
# ``_profiler`` is the one the inspector had before M8.
_profiler: "_SamplingSession | None" = None
_last_profile: "_Profile | None" = None

_SORT_KEYS = {"self": "self_ms", "total": "total_ms", "samples": "samples", "calls": "samples"}
_SORT_ALIASES = {"cumulative": "total"}  # the spelling the tool used before M8


class _Profile:
    """The aggregates of one finished profile."""

    def __init__(
        self,
        started_at: str,
        elapsed_seconds: float,
        total_samples: int,
        self_counts: Counter,
        total_counts: Counter,
        per_thread: Counter,
        interval_seconds: float,
        idle_per_thread: Counter | None = None,
    ) -> None:
        self.started_at = started_at
        self.elapsed_seconds = elapsed_seconds
        self.total_samples = total_samples
        self.self_counts = self_counts
        self.total_counts = total_counts
        self.per_thread = per_thread
        self.idle_per_thread = idle_per_thread or Counter()
        self.interval_seconds = interval_seconds

    def entries(self) -> list[dict[str, Any]]:
        """One entry per function seen: self and inclusive time in ms, samples, no call count."""
        interval_ms = self.interval_seconds * 1000.0
        out: list[dict[str, Any]] = []
        for key in self.self_counts.keys() | self.total_counts.keys():
            name, filename, line = key
            self_samples = self.self_counts.get(key, 0)
            total_samples = self.total_counts.get(key, 0)
            out.append({
                "function": name,
                "file": filename,
                "line": line,
                "self_ms": round(self_samples * interval_ms, 3),
                "total_ms": round(total_samples * interval_ms, 3),
                "samples": self_samples,
                "calls": None,  # a sampler counts samples, not calls
                # The three keys the entry had before M8 stay, in seconds as they were.
                "cumulative_time": round(total_samples * interval_ms / 1000.0, 6),  # = total_ms
                "self_time": round(self_samples * interval_ms / 1000.0, 6),  # = self_ms
                "per_call_time": None,  # needs a call count, and the sampler has none
            })
        return out

    def top(self, limit: int, sort_by: str) -> list[dict[str, Any]]:
        """The best ``limit`` entries in the order ``sort_by`` asks for."""
        sort_key = _SORT_KEYS.get(sort_by, "total_ms")
        entries = self.entries()
        entries.sort(key=lambda e: (-e[sort_key], e["function"], e["file"], e["line"]))
        return entries[:limit]


class _SamplingSession:
    """One running profile: a daemon thread that samples every thread's stack."""

    def __init__(self, duration_seconds: float, interval_seconds: float = SAMPLING_INTERVAL_SECONDS) -> None:
        self.duration_seconds = duration_seconds
        self.interval_seconds = interval_seconds
        self.started_monotonic = time.monotonic()
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.deadline = self.started_monotonic + duration_seconds
        self.stop_event = threading.Event()
        self.self_counts: Counter = Counter()
        self.total_counts: Counter = Counter()
        self.per_thread: Counter = Counter()
        self.idle_per_thread: Counter = Counter()
        self.total_samples = 0
        self.finished: _Profile | None = None
        self.thread_id: int | None = None
        self.thread: threading.Thread | None = None
        self._finish_lock = threading.Lock()

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="debug-agent-cpu-sampler", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        self.thread_id = threading.get_ident()
        while True:
            self._sample()
            now = time.monotonic()
            if now >= self.deadline:
                break
            if self.stop_event.wait(min(self.interval_seconds, max(0.0, self.deadline - now))):
                break
        self.finish()

    def _sample(self) -> None:
        try:
            frames = sys._current_frames()
        except Exception:
            return
        names = {thread.ident: thread.name for thread in threading.enumerate()}
        for tid, frame in frames.items():
            if tid == self.thread_id:
                continue  # the sampler itself is not what the application spends time on
            if frame_inspect.is_idle_frame(frame):
                # A thread that waits (in sleep, on a lock, on a queue, in a read) shows its
                # last Python line; it is not using the CPU, so it is not a CPU sample.
                self.idle_per_thread[names.get(tid, f"thread-{tid}")] += 1
                continue
            keys: list[tuple[str, str, int]] = []
            seen: set[tuple[str, str, int]] = set()
            f: Any = frame
            while f is not None and len(keys) < STACK_FRAMES_PER_SAMPLE:
                code = f.f_code
                key = (code.co_name, code.co_filename, f.f_lineno)
                if key not in seen:
                    seen.add(key)
                    keys.append(key)
                f = f.f_back
            if not keys:
                continue
            self.self_counts[keys[0]] += 1
            for key in keys:
                self.total_counts[key] += 1
            self.per_thread[names.get(tid, f"thread-{tid}")] += 1
            self.total_samples += 1

    def finish(self) -> _Profile:
        """Turn the samples into a profile; safe to call from more than one thread."""
        with self._finish_lock:
            if self.finished is None:
                self.finished = _Profile(
                    self.started_at,
                    time.monotonic() - self.started_monotonic,
                    self.total_samples,
                    self.self_counts,
                    self.total_counts,
                    self.per_thread,
                    self.interval_seconds,
                    self.idle_per_thread,
                )
            profile = self.finished
        global _profiler, _last_profile
        with _lock:
            if _profiler is self:
                _profiler = None
            _last_profile = profile
        return profile


def _as_duration(value: int) -> int:
    return min(positive_int(value, 10), MAX_PROFILE_DURATION_SECONDS)


def _python_detail(profile: _Profile) -> dict[str, Any]:
    return {
        "per_thread": dict(sorted(profile.per_thread.items())),
        "idle_samples_per_thread": dict(sorted(profile.idle_per_thread.items())),
        "sampling_interval_ms": round(profile.interval_seconds * 1000.0, 3),
        "stack_frames_per_sample": STACK_FRAMES_PER_SAMPLE,
        "why_no_calls": _WHY_NO_CALLS,
    }


_WHY_NO_CALLS = (
    "a sampler counts samples, not calls: calls, per_call_time and total_calls are null; "
    "cumulative_time and self_time are total_ms and self_ms in seconds"
)


def _profile_answer(status: str, profile: _Profile) -> dict[str, Any]:
    return {
        "status": status,
        "elapsed_seconds": round(profile.elapsed_seconds, 3),
        "total_samples": profile.total_samples,
        "top_functions": profile.top(20, "total"),
        "message": None,
        "error": None,
        # Keys this tool returned before M8 stay: a sampler counts no calls.
        "total_calls": None,
        "limit": 20,
        "sort_by": "total",
        "python": _python_detail(profile),
    }


def _no_profile_answer(status: str, message: str) -> dict[str, Any]:
    return {
        "status": status,
        "elapsed_seconds": None,
        "total_samples": None,
        "top_functions": None,
        "message": message,
        "error": None,
        "total_calls": None,
        "limit": 20,
        "sort_by": "total",
    }


def _start_profile(duration_seconds: float) -> dict[str, Any]:
    """Start a profile that runs for *duration_seconds* (test hook; the tool clamps to 1..120)."""
    global _profiler
    with _lock:
        running = _profiler
        if running is None:
            _profiler = session = _SamplingSession(duration_seconds)
    if running is not None:
        return {
            "status": "already_running",
            "active": True,
            "duration_seconds": int(running.duration_seconds),
            "started_at": running.started_at,
            "message": (
                f"A profile has been running since {running.started_at}; call stop_cpu_profile "
                "to read it, or wait for its duration to end."
            ),
            "error": None,
            "backend": BACKEND,
        }
    session.start()
    return {
        "status": "started",
        "active": True,
        "duration_seconds": int(session.duration_seconds),
        "started_at": session.started_at,
        "message": None,
        "error": None,
        "backend": BACKEND,
    }


def _stop_profile() -> dict[str, Any]:
    """Stop the running profile (or read the last finished one)."""
    global _profiler
    with _lock:
        session = _profiler
    if session is None:
        with _lock:
            profile = _last_profile
        if profile is None:
            return _no_profile_answer("not_running", "No CPU profile has run. Call start_cpu_profile, then stop_cpu_profile.")
        return _profile_answer("completed", profile)

    session.stop_event.set()
    thread = session.thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=JOIN_TIMEOUT_SECONDS)
    profile = session.finish()  # also finishes the session when the join timed out
    return _profile_answer("stopped", profile)


def _top_functions(limit: int, sort_by: str | None) -> dict[str, Any]:
    """The top functions of the last profile, sorted as asked."""
    n = min(positive_int(limit, 20), MAX_TOP_FUNCTIONS_LIMIT)
    asked = str(sort_by or "total").lower()
    applied = _SORT_ALIASES.get(asked, asked)
    if applied not in _SORT_KEYS:
        applied = "total"
    with _lock:
        profile = _last_profile
    if profile is None:
        return {
            "count": 0,
            "sort_by": applied,
            "functions": None,
            "limit": n,
            "message": "No profile data available. Run start_cpu_profile, then stop_cpu_profile first.",
        }
    functions = profile.top(n, applied)
    return {"count": len(functions), "sort_by": applied, "functions": functions, "limit": n, "message": None,
            "python": {"why_no_calls": _WHY_NO_CALLS}}


# ─── Tools ────────────────────────────────────────────────────────────────────


@debug_tool(
    "start_cpu_profile",
    "Start sampling the CPU use of every thread and return at once; the profile runs in the background for duration_seconds or until stop_cpu_profile",
    {"duration_seconds": ToolParam("How long the profile runs, in seconds (default 10, 1 to 120)", required=False)},
)
def start_cpu_profile(
    duration_seconds: int = ToolParam(
        "How long the profile runs, in seconds (default 10, 1 to 120)", required=False, default=10
    ),
) -> dict:
    return _start_profile(_as_duration(duration_seconds))


@debug_tool(
    "stop_cpu_profile",
    "Stop the running CPU profile (or read the last finished one) and return the top 20 functions by inclusive time",
)
def stop_cpu_profile() -> dict:
    return _stop_profile()


@debug_tool(
    "get_top_functions",
    "Return the top functions of the last CPU profile, sorted by self time, inclusive (total) time or samples",
    {
        "limit": ToolParam("Max number of functions to return (default 20, 1 to 200)", required=False),
        "sort_by": ToolParam("Sort key: total (default), self or samples", required=False),
    },
)
def get_top_functions(
    limit: int = ToolParam("Max number of functions to return (default 20, 1 to 200)", required=False, default=20),
    sort_by: str = ToolParam("Sort key: total (default), self or samples", required=False, default="total"),
) -> dict:
    return _top_functions(limit, sort_by)
