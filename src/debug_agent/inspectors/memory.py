"""Memory profiler inspector: tracemalloc, object counts, GC details, reference cycles."""

from __future__ import annotations

import gc
import threading
import tracemalloc
from collections import Counter
from typing import Any

from debug_agent.tool_registry import ToolParam, debug_tool, positive_int

MAX_MEMORY_LIMIT = 200
_ref_cycles_lock = threading.Lock()


_DEF_OR_CLASS = __import__("re").compile(r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)")


def _function_at(filename: str, lineno: int) -> str | None:
    """The name of the function or class whose body holds *lineno*, read from the source.

    tracemalloc names a frame only from Python 3.13 (``Frame.name``); before that this walk up
    the file is what gives the allocating function.
    """
    import linecache

    lines = linecache.getlines(filename)
    if not lines or not 1 <= lineno <= len(lines):
        return None
    for index in range(lineno - 1, -1, -1):
        stripped = lines[index].strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("@"):
            continue
        match = _DEF_OR_CLASS.match(lines[index])
        if match:
            return match.group(1)
        if index < lineno - 1 and lines[index][:1] not in (" ", "\t"):
            return None  # a module-level statement above: the line is not inside a function
    return None


@debug_tool(
    "get_tracemalloc_stats",
    "Where the traced memory of the process sits: the sites (function, file, line) with the most bytes, most first",
    {
        "duration_seconds": ToolParam(
            "Accepted for the contract; tracemalloc has no window, so it changes nothing (the figures are since the host started it)",
            required=False,
        ),
        "limit": ToolParam("How many sites to return at most (default 20, 1 to 200)", required=False),
    },
)
def get_tracemalloc_stats(
    duration_seconds: int = ToolParam(
        "Accepted for the contract; tracemalloc has no window, so it changes nothing (the figures are since the host started it)",
        required=False, default=5,
    ),
    limit: int = ToolParam("How many sites to return at most (default 20, 1 to 200)", required=False, default=20),
) -> dict:
    n = min(positive_int(limit, 20), MAX_MEMORY_LIMIT)
    if not tracemalloc.is_tracing():
        # The host left the sampler off: it stays off. Switching it on here would count the
        # agent's own allocations as the application's hot spots.
        return {
            "available": False,
            "window_seconds": None,
            "since": None,
            "total_bytes": None,
            "sampled": False,
            "sites": [],
            "truncated": False,
            "message": (
                "tracemalloc is not tracing in this process, so there are no allocation figures. "
                "Switch it on in the host with tracemalloc.start(n) (n is the number of frames kept per "
                "allocation, 1 names only the line); this tool does not start it, because it would count "
                "its own allocations as the application's."
            ),
            "error": None,
            "traced_memory_mb": None,
            "peak_memory_mb": None,
            "top_allocations": [],
            "total_traced_blocks": None,
            "python": {"frames": None},
        }

    snapshot = tracemalloc.take_snapshot()
    top = snapshot.statistics("lineno")
    current, peak = tracemalloc.get_traced_memory()
    depth = max((len(trace.traceback) for trace in snapshot.traces), default=0)  # the deepest traceback seen

    allocations = []
    sites = []
    for stat in top[:n]:
        frame = stat.traceback[0]
        function = None
        if depth > 1:
            function = getattr(frame, "name", None) or _function_at(frame.filename, frame.lineno)
        allocations.append({
            "file": frame.filename,
            "line": frame.lineno,
            "size_kb": round(stat.size / 1024, 2),
            "count": stat.count,
        })
        sites.append({
            "function": function,
            "file": frame.filename,
            "line": frame.lineno,
            "bytes": stat.size,
            "count": stat.count,
        })

    return {
        "available": True,
        "window_seconds": None,  # tracemalloc counts every allocation since it started: there is no window
        "since": None,  # and it records no start time to report
        "total_bytes": current,
        "sampled": False,  # every allocation is counted, none is scaled up from a sample
        "sites": sites,
        "truncated": len(top) > n,
        "message": None,
        "error": None,
        # Keys this tool returned before stay, on the same figures.
        "traced_memory_mb": round(current / 1024 / 1024, 2),
        "peak_memory_mb": round(peak / 1024 / 1024, 2),
        "top_allocations": allocations,
        "total_traced_blocks": sum(s.count for s in top),
        "python": {
            "frames": depth or None,
            "since_note": (
                "tracemalloc keeps what is still allocated since the host started it; it records no start time. "
                "frames is the deepest traceback in the snapshot ( tracemalloc names a frame only from 3.13)"
            ),
        },
    }


@debug_tool(
    "get_object_counts",
    "Count live Python objects by type via gc.get_objects() summary",
)
def get_object_counts(limit: int = ToolParam("Max number of type entries to return (default 20)", required=False, default=20)) -> dict:
    all_objects = gc.get_objects()
    type_counter: Counter = Counter()
    for obj in all_objects:
        type_counter[type(obj).__name__] += 1

    n = min(positive_int(limit, 20), MAX_MEMORY_LIMIT)
    top_types = type_counter.most_common(n)
    return {
        "total_objects": len(all_objects),
        "unique_types": len(type_counter),
        "top_types": {t: c for t, c in top_types},
    }


# get_gc_stats lives in runtime.py (the M8 contract). An earlier registration of the
# same name here never reached the model: runtime.py's import came later and replaced
# it. Its per-generation collected / uncollectable counts, thresholds and debug flags
# are reported under the `python` key of that tool.


@debug_tool(
    "get_ref_cycles",
    "Count reference cycles detected by the garbage collector",
)
def get_ref_cycles() -> dict:
    with _ref_cycles_lock:
        # Save current debug flags
        old_flags = gc.get_debug()
        gc.set_debug(gc.DEBUG_SAVEALL)
        try:
            before = len(gc.get_objects())
            collected = gc.collect()
            after = len(gc.get_objects())

            # Analyze what was collected (stored in gc.garbage when DEBUG_SAVEALL)
            cycle_types: Counter = Counter()
            for obj in gc.garbage:
                cycle_types[type(obj).__name__] += 1
        finally:
            # Restore
            gc.set_debug(old_flags)
            gc.garbage.clear()

    return {
        "objects_collected": collected,
        "objects_freed": before - after,
        "reference_cycle_types": dict(cycle_types.most_common(15)),
        "total_cycles_found": sum(cycle_types.values()),
    }
