"""Runtime inspector: GC, memory, threads, process info."""

from __future__ import annotations

import gc
import os
import sys
import threading
import time
import tracemalloc
from typing import Any

from debug_agent.tool_registry import debug_tool, ToolParam

GC_COOLDOWN_SECONDS = 10.0
_gc_lock = threading.Lock()
_last_gc_at: float | None = None


def _gc_clock() -> float:
    return time.monotonic()


def reset_gc_cooldown() -> None:
    """Reset the trigger_gc cooldown timestamp (for tests)."""
    global _last_gc_at
    with _gc_lock:
        _last_gc_at = None


@debug_tool("get_gc_stats", "Garbage collector statistics: collections per generation, objects tracked, uncollectable garbage")
def get_gc_stats() -> dict:
    stats = gc.get_stats()  # one entry per generation: collections, collected, uncollectable
    generation_counts = {f"gen{i}": int(s["collections"]) for i, s in enumerate(stats)}
    allocations = gc.get_count()  # allocations since the last collection of each generation
    threshold = gc.get_threshold()
    return {
        "collection_count": sum(generation_counts.values()),
        "generation_counts": generation_counts,
        "pause_total_ms": None,  # the runtime reports no stop time of its collections
        "heap_size_bytes": None,  # the collector measures no live heap (get_memory_summary reports RSS)
        "last_gc": None,  # the runtime records no end time of the last collection
        "error": None,
        "garbage_count": len(gc.garbage),  # counts objects, not collections
        "total_objects": len(gc.get_objects()),  # counts objects, not collections
        "allocation_counts": {"gen0": allocations[0], "gen1": allocations[1], "gen2": allocations[2]},
        "python": {
            "generations": [
                {
                    "generation": i,
                    "collections": int(s["collections"]),
                    "collected": int(s["collected"]),
                    "uncollectable": int(s["uncollectable"]),
                }
                for i, s in enumerate(stats)
            ],
            "thresholds": {"gen0": threshold[0], "gen1": threshold[1], "gen2": threshold[2]},
            "debug_flags": gc.get_debug(),
        },
    }


@debug_tool("get_memory_summary", "Get process memory usage: RSS, VMS, and Python heap info")
def get_memory_summary() -> dict:
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports in bytes, Linux in KB
        if sys.platform == "darwin":
            rss_mb = rss / 1024 / 1024
        else:
            rss_mb = rss / 1024
    except ImportError:
        rss_mb = 0

    import ctypes
    info = {"rss_mb": round(rss_mb, 2)}

    # Python object counts
    counts = {}
    for obj in gc.get_objects():
        t = type(obj).__name__
        counts[t] = counts.get(t, 0) + 1
    top_types = sorted(counts.items(), key=lambda x: -x[1])[:15]
    info["top_object_types"] = {t: c for t, c in top_types}
    info["total_objects"] = sum(counts.values())

    return info


@debug_tool(
    "trigger_gc",
    "Trigger garbage collection and show before/after comparison",
    mutating=True,
)
def trigger_gc() -> dict:
    global _last_gc_at
    with _gc_lock:
        now = _gc_clock()
        if _last_gc_at is not None and (now - _last_gc_at) < GC_COOLDOWN_SECONDS:
            wait = round(GC_COOLDOWN_SECONDS - (now - _last_gc_at), 1)
            return {
                "error": f"trigger_gc is on cooldown ({GC_COOLDOWN_SECONDS:g}s between runs; retry in {wait}s)"
            }
        _last_gc_at = now
        before = len(gc.get_objects())
        collected = gc.collect()
        after = len(gc.get_objects())
    return {
        "objects_before": before,
        "objects_collected": collected,
        "objects_after": after,
        "freed": before - after,
    }


THREAD_SUMMARY_LIMIT = 100  # entries of `threads`; the rest is counted in threads_truncated


@debug_tool("get_thread_summary", "The threads of the process: how many, daemon or not, and the name and id of each (at most 100)")
def get_thread_summary() -> dict:
    threads = list(threading.enumerate())
    shown = threads[:THREAD_SUMMARY_LIMIT]
    return {
        "total_threads": len(threads),
        "threads": [
            {
                "name": t.name,
                "ident": t.ident,  # the key the tool had before M8
                "id": t.ident,
                "state": None,  # Python keeps no runnable / waiting state per thread
                "daemon": t.daemon,
                "alive": t.is_alive(),  # the key the tool had before M8
            }
            for t in shown
        ],
        "threads_truncated": len(threads) - len(shown),
        "thread_states": None,  # no state per thread, so nothing to count
        "daemon_threads": sum(1 for t in threads if t.daemon),
        "peak_threads": None,  # the runtime reports no peak
    }


@debug_tool("get_thread_dump", "Get stack traces for all threads")
def get_thread_dump() -> dict:
    frames = sys._current_frames()
    result = {}
    for tid, frame in frames.items():
        stack = []
        f = frame
        while f:
            stack.append({"file": f.f_code.co_filename, "line": f.f_lineno, "function": f.f_code.co_name})
            f = f.f_back
        # Find thread name
        tname = "unknown"
        for t in threading.enumerate():
            if t.ident == tid:
                tname = t.name
                break
        result[tname] = stack[:20]
    return result


@debug_tool("get_runtime_info", "Get Python runtime info: version, platform, uptime")
def get_runtime_info() -> dict:
    return {
        "python_version": sys.version,
        "platform": sys.platform,
        "executable": sys.executable,
        "pid": os.getpid(),
        "argv": sys.argv,
        "path_count": len(sys.path),
    }


@debug_tool("get_memory_allocations", "Get top memory allocations using tracemalloc (if enabled)")
def get_memory_allocations() -> dict:
    if not tracemalloc.is_tracing():
        return {"error": "tracemalloc is not enabled. Call tracemalloc.start() to enable."}
    snapshot = tracemalloc.take_snapshot()
    top = snapshot.statistics("lineno")
    return {
        "top_allocations": [
            {"file": str(s.traceback), "size_kb": round(s.size / 1024, 2), "count": s.count}
            for s in top[:20]
        ],
    }


@debug_tool("get_tracemalloc_status", "Check if tracemalloc is enabled and its configuration")
def get_tracemalloc_status() -> dict:
    traced_mb = 0.0
    if tracemalloc.is_tracing():
        # get_traced_memory() returns (current, peak) in bytes; the peak is not
        # the current usage and must not be summed as if they were blocks.
        current, _peak = tracemalloc.get_traced_memory()
        traced_mb = current / 1024 / 1024
    return {
        "enabled": tracemalloc.is_tracing(),
        "traced_memory_mb": round(traced_mb, 2),
    }
