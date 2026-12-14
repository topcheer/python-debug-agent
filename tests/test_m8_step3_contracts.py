"""M8 step 3 contracts for the Python port (tests written first, red on the old code).

- ``get_tracemalloc_stats`` under the contract of ``get_alloc_profile`` (an alias: the name stays)
- ``get_warnings`` under its contract
"""

from __future__ import annotations

import json
import sys
import tracemalloc
import types
import warnings
from datetime import datetime

import pytest

from debug_agent import inspectors  # noqa: F401  (registers the tools)
from debug_agent.tool_registry import registry


def _missing_keys(result: dict, keys) -> list[str]:
    return [k for k in keys if k not in result]


def _schema_params(name: str) -> tuple[set[str], set[str]]:
    parameters = registry.get(name).schema()["function"]["parameters"]
    return set(parameters.get("properties", {})), set(parameters.get("required") or [])


# ---------- get_tracemalloc_stats (the contract's get_alloc_profile) ----------

ALLOC_PROFILE_KEYS = [
    "available", "window_seconds", "since", "total_bytes", "sampled", "sites", "truncated", "message", "error",
]
SITE_KEYS = ["function", "file", "line", "bytes", "count"]


@pytest.fixture
def tracemalloc_off():
    """tracemalloc is off before the test and off after it, whatever the test did."""
    was_tracing = tracemalloc.is_tracing()
    if was_tracing:
        tracemalloc.stop()
    try:
        yield
    finally:
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        if was_tracing:
            tracemalloc.start(1)


def test_m8_tracemalloc_off_answers_how_to_switch_it_on_and_does_not_switch_it_on(tracemalloc_off):
    result = registry.execute("get_tracemalloc_stats", {})
    assert not _missing_keys(result, ALLOC_PROFILE_KEYS)
    assert result["available"] is False and result["sampled"] is False
    assert result["sites"] == [] and result["total_bytes"] is None
    assert result["window_seconds"] is None and result["since"] is None
    assert result["truncated"] is False and result["error"] is None
    assert "tracemalloc.start" in result["message"] and "host" in result["message"].lower()
    # The keys the tool had before stay, empty: nothing is traced.
    assert result["traced_memory_mb"] is None and result["peak_memory_mb"] is None
    assert result["top_allocations"] == [] and result["total_traced_blocks"] is None
    assert tracemalloc.is_tracing() is False  # the tool never switches the host's sampler on


def _allocate_here(amount: int) -> list:
    return [bytes(64) for _ in range(amount)]  # noqa: RET504  (allocated at this line on purpose)


def test_m8_tracemalloc_on_reports_sites_most_bytes_first(tracemalloc_off):
    tracemalloc.start(1)
    keep = _allocate_here(4000)
    result = registry.execute("get_tracemalloc_stats", {})
    del keep

    assert not _missing_keys(result, ALLOC_PROFILE_KEYS)
    assert result["available"] is True and result["sampled"] is False  # tracemalloc counts every allocation
    assert result["error"] is None and result["message"] is None
    assert result["window_seconds"] is None and result["since"] is None  # no window: since the host started it
    assert isinstance(result["total_bytes"], int) and result["total_bytes"] > 0
    assert result["python"]["frames"] == 1
    assert all(not _missing_keys(site, SITE_KEYS) for site in result["sites"])
    assert [site["bytes"] for site in result["sites"]] == sorted((s["bytes"] for s in result["sites"]), reverse=True)
    here = next(site for site in result["sites"] if site["line"] == _allocate_here.__code__.co_firstlineno + 1)
    assert here["file"].endswith("test_m8_step3_contracts.py") and here["bytes"] >= 4000 * 64
    assert here["count"] >= 4000
    assert here["function"] is None  # tracemalloc keeps one frame: it has no caller to name
    # The keys the tool had before stay, on the same figures.
    assert result["traced_memory_mb"] == round(result["total_bytes"] / 1024 / 1024, 2)
    assert result["peak_memory_mb"] >= result["traced_memory_mb"] and result["total_traced_blocks"] > 0
    assert result["top_allocations"][0] == {
        "file": result["sites"][0]["file"], "line": result["sites"][0]["line"],
        "size_kb": round(result["sites"][0]["bytes"] / 1024, 2), "count": result["sites"][0]["count"],
    }


def test_m8_tracemalloc_limit_depth_and_parameters(tracemalloc_off):
    tracemalloc.start(5)  # five frames: tracemalloc can name the function that allocated
    keep = _allocate_here(2000)
    many = registry.execute("get_tracemalloc_stats", {"limit": 5000})
    assert len(many["sites"]) <= 200  # 200 is the most the limit can ask for
    few = registry.execute("get_tracemalloc_stats", {"limit": 3})
    assert len(few["sites"]) == 3 and few["truncated"] is (len(many["sites"]) > 3)
    assert few["python"]["frames"] >= 2  # more than the one frame tracemalloc keeps at depth 1
    assert any(site["function"] == "_allocate_here" for site in few["sites"])  # named, now that frames > 1
    assert registry.execute("get_tracemalloc_stats", {"limit": 0})["sites"]  # an invalid limit is the default
    assert len(registry.execute("get_tracemalloc_stats", {"duration_seconds": 7})["sites"]) >= 1  # accepted; no window
    del keep

    properties, required = _schema_params("get_tracemalloc_stats")
    assert properties == {"duration_seconds", "limit"} and required == set()


# ---------- get_warnings ----------

WARNING_KEYS = ["count", "total_captured", "warnings", "filters", "file", "timestamp"]
WARNING_ENTRY_KEYS = ["message", "category", "file", "line", "timestamp", "filename", "source_line"]
WARNING_FILTER_KEYS = ["action", "category", "module", "message", "lineno"]


@pytest.fixture
def clean_warnings():
    from debug_agent.inspectors import warnings_inspector

    saved = list(warnings_inspector._warning_buffer)
    saved_filters = list(warnings.filters)
    warnings_inspector._warning_buffer.clear()
    try:
        yield warnings_inspector
    finally:
        warnings_inspector._warning_buffer.clear()
        warnings_inspector._warning_buffer.extend(saved)
        warnings.filters[:] = saved_filters


def test_m8_warnings_default_args_nothing_captured(clean_warnings):
    result = registry.execute("get_warnings", {})
    assert not _missing_keys(result, WARNING_KEYS)
    assert result["count"] == 0 and result["total_captured"] == 0 and result["warnings"] == []
    assert result["file"] is None and result["timestamp"] is None  # no file, and the hook sees no time
    assert isinstance(result["filters"], list)
    for warning_filter in result["filters"]:
        assert not _missing_keys(warning_filter, WARNING_FILTER_KEYS)
    # The keys the tool had before stay.
    assert result["buffer_capacity"] == 200 and result["returned"] == 0
    assert result["active_filters"] == result["filters"] and result["filter_count"] == len(result["filters"])


def test_m8_warnings_lists_newest_last_and_filters_by_category(clean_warnings, monkeypatch):
    # pytest's warnings plugin swaps warnings.showwarning for the duration of a test; put the
    # agent's hook back so the warnings of this test go where the process's would go.
    monkeypatch.setattr(warnings, "showwarning", clean_warnings._capture_showwarning)
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn("first: the old way is going away", DeprecationWarning, stacklevel=1)
        warnings.warn("second: unsupported use", UserWarning, stacklevel=1)
        warnings.warn("third: deprecated again", DeprecationWarning, stacklevel=1)

    result = registry.execute("get_warnings", {})
    assert not _missing_keys(result, WARNING_KEYS)
    assert result["count"] == 3 and result["total_captured"] == 3
    assert [w["message"] for w in result["warnings"]] == [
        "first: the old way is going away", "second: unsupported use", "third: deprecated again",
    ]  # newest last, as the contract says
    for warning in result["warnings"]:
        assert not _missing_keys(warning, WARNING_ENTRY_KEYS)
        assert warning["file"].endswith("test_m8_step3_contracts.py") and isinstance(warning["line"], int)
        assert warning["filename"] == warning["file"] and warning["timestamp"] is None
    assert result["warnings"][0]["category"] == "DeprecationWarning"
    assert result["returned"] == 3 and result["buffer_capacity"] == 200

    only = registry.execute("get_warnings", {"category": "deprecation"})
    assert [w["message"] for w in only["warnings"]] == ["first: the old way is going away", "third: deprecated again"]
    assert only["count"] == 2 and only["total_captured"] == 3

    last = registry.execute("get_warnings", {"limit": 1})
    assert [w["message"] for w in last["warnings"]] == ["third: deprecated again"]  # the newest one
    assert len(registry.execute("get_warnings", {"limit": 5000})["warnings"]) == 3
    assert len(registry.execute("get_warnings", {"limit": 0})["warnings"]) == 3  # an invalid limit is the default

    with warnings.catch_warnings():
        warnings.simplefilter("error", SyntaxWarning)
        filtered = registry.execute("get_warnings", {})
    syntax = next(f for f in filtered["filters"] if f["category"] == "SyntaxWarning")
    assert syntax == {"action": "error", "message": "", "category": "SyntaxWarning", "module": "", "lineno": 0}

    properties, required = _schema_params("get_warnings")
    assert properties == {"limit", "category"} and required == set()
