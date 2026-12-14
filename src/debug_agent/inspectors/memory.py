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


@debug_tool(
    "get_tracemalloc_stats",
    "Get Python tracemalloc statistics: top allocations by file/line, traced memory",
)
def get_tracemalloc_stats(limit: int = ToolParam("Max number of top allocations to return (default 20)", required=False, default=20)) -> dict:
    if not tracemalloc.is_tracing():
        try:
            tracemalloc.start(10)
        except RuntimeError:
            return {"error": "tracemalloc could not be started"}

    snapshot = tracemalloc.take_snapshot()
    top = snapshot.statistics("lineno")
    current, peak = tracemalloc.get_traced_memory()

    allocations = []
    n = min(positive_int(limit, 20), MAX_MEMORY_LIMIT)
    for stat in top[:n]:
        frame = stat.traceback[0]
        allocations.append({
            "file": frame.filename,
            "line": frame.lineno,
            "size_kb": round(stat.size / 1024, 2),
            "count": stat.count,
        })

    return {
        "traced_memory_mb": round(current / 1024 / 1024, 2),
        "peak_memory_mb": round(peak / 1024 / 1024, 2),
        "top_allocations": allocations,
        "total_traced_blocks": sum(s.count for s in top),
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
