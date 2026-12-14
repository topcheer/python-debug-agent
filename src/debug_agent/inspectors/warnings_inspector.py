"""Warnings inspector: capture and list runtime warnings via a custom showwarning hook."""

from __future__ import annotations

import builtins
import threading
import warnings
from collections import deque
from typing import Any

from debug_agent.tool_registry import debug_tool, ToolParam, positive_int


# ─── Capture buffer ──────────────────────────────────────────────────────────

_warnings_lock = threading.Lock()
_warning_buffer: deque = deque(maxlen=200)

# Save the original hook so we can chain to it (e.g. print to stderr).
_orig_showwarning = warnings.showwarning


def _capture_showwarning(message, category, filename, lineno, file=None, line=None):
    """Custom showwarning hook that records warnings into the ring buffer."""
    entry = {
        "message": str(message),
        "category": getattr(category, "__name__", str(category)),
        "filename": filename,
        "line": lineno,
        "source_line": line,
    }
    with _warnings_lock:
        _warning_buffer.append(entry)

    # Chain to the original behaviour so warnings still appear on stderr.
    try:
        _orig_showwarning(message, category, filename, lineno, file, line)
    except Exception:
        pass


# Install our hook.
warnings.showwarning = _capture_showwarning


# ─── Tools ───────────────────────────────────────────────────────────────────


WARNINGS_LIMIT_DEFAULT = 50
WARNINGS_LIMIT_MAX = 200


@debug_tool(
    "get_warnings",
    "The warnings the process emitted and the agent captured, newest last, and the warning filters in force",
    {
        "limit": ToolParam("How many warnings to return at most, the newest ones (default 50, 1 to 200)", required=False),
        "category": ToolParam("Only the warnings whose category contains this text, case-insensitive", required=False),
    },
)
def get_warnings(
    limit: int = ToolParam(
        "How many warnings to return at most, the newest ones (default 50, 1 to 200)", required=False, default=WARNINGS_LIMIT_DEFAULT
    ),
    category: str | None = ToolParam(
        "Only the warnings whose category contains this text, case-insensitive", required=False
    ),
) -> dict:
    with _warnings_lock:
        entries = list(_warning_buffer)

    total = len(entries)  # before limit and category were applied
    needle = str(category).strip().lower() if category else None
    if needle:
        entries = [entry for entry in entries if needle in str(entry.get("category", "")).lower()]
    n = min(positive_int(limit, WARNINGS_LIMIT_DEFAULT), WARNINGS_LIMIT_MAX)
    chosen = entries[-n:]  # the newest ones, newest last
    listed = [
        {
            "message": entry.get("message"),
            "category": entry.get("category"),
            "file": entry.get("filename"),  # the file the warning points at
            "line": entry.get("line"),
            "timestamp": None,  # the hook Python calls is given no time
            "filename": entry.get("filename"),  # the key the entry had before
            "source_line": entry.get("source_line"),  # the key the entry had before
        }
        for entry in chosen
    ]

    # The warning filters in force
    filters = []
    for f in warnings.filters:
        action, msg, cat, mod, lineno = f
        filters.append(
            {
                "action": action,
                "message": str(msg) if msg else "",
                "category": getattr(cat, "__name__", str(cat)) if cat else "",
                "module": str(mod) if mod else "",
                "lineno": lineno if lineno else 0,
            }
        )

    return {
        "count": len(listed),
        "total_captured": total,
        "warnings": listed,
        "filters": filters,
        "file": None,  # Python shows warnings through the hook (stderr by default): there is no file
        "timestamp": None,
        # Keys this tool returned before stay.
        "returned": len(listed),
        "buffer_capacity": _warning_buffer.maxlen,
        "active_filters": filters,
        "filter_count": len(filters),
    }
