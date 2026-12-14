"""Every offered tool survives the registry path - mirrors TestOfferedToolsSurviveRegistryCall (Go).

The LLM engine calls ``registry.execute(name, args)`` with String-keyed arguments. The older
tests called tool functions directly, which hid registry-path defects (parameter descriptors
leaking into bodies, raw exception text for missing arguments). This suite goes through the
registry the way the engine does and pins the invariant: a tool answers with data or a plain
validation / dependency message, never an exception.
"""

from __future__ import annotations

import re
import tracemalloc
from typing import Any

import pytest

from debug_agent import inspectors  # noqa: F401 - registers the built-in tools
from debug_agent.inspectors import framework
from debug_agent.inspectors import http_tracker
from debug_agent.inspectors import scheduler_inspector
from debug_agent.tool_registry import registry, set_allow_mutating_tools

# Every tool that is offered to the LLM with mutating tools off (default). Bumping this is
# fine; dropping below it means the library lost tools.
MIN_OFFERED_TOOLS = 114

# Substrings that mark an error as raw exception text rather than a plain message.
FORBIDDEN_ERROR_SUBSTRINGS = (
    "ToolParam",
    "unhashable",
    "unexpected return",
    "LocalJumpError",
    "nil pointer",
    "null reference",
    "Object reference not set",
    "IndexOutOfRange",
    "KeyError",
    "AttributeError",
    "TypeError",
    "ValueError",
    "ArgumentNull",
    "InvalidCast",
    "StackTrace",
    "Exception",
    "undefined local variable",
    "NoMethodError",
    "NameError",
    "panic",
)

# An error with empty arguments is acceptable only when it is a plain validation or
# dependency message (anything else is unexpected exception text).
ALLOWED_ERROR_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"\bis required$",  # validation: the model omitted a required argument
        r"not installed",  # optional dependency missing
        r"not configured",
        r"is not enabled",
        r"not available",
        r"on cooldown",
        r"(?i)^no .+ (registered|found|available)\b",  # nothing registered / no app found / no data yet
    )
)

# get_dns_info's error mirrors the host's resolver ("gaierror: ..." on a host without a
# working resolver); it is still subject to the forbidden-substring check.
ENVIRONMENT_DEPENDENT_ERRORS = {"get_dns_info"}


@pytest.fixture(autouse=True)
def _restore_runtime_state():
    """The registry and the profilers are process-wide: leave them as the test found them."""
    was_tracing = tracemalloc.is_tracing()
    set_allow_mutating_tools(False)
    yield
    registry.execute("stop_cpu_profile", {})  # never leave the profiler running
    if tracemalloc.is_tracing() and not was_tracing:
        tracemalloc.stop()
    set_allow_mutating_tools(False)


def _tool_names(schemas: list[dict]) -> set[str]:
    return {s["function"]["name"] for s in schemas}


def _problems(name: str, result: Any) -> list[str]:
    """Problems with *result* (empty when the tool answered with data or a plain message)."""
    if not isinstance(result, dict):
        return [f"{name} returned {type(result).__name__}, want a JSON object: {result!r}"]
    error = result.get("error")
    if error is None or error == "":
        return []
    error = str(error)
    problems = []
    lowered = error.lower()
    for forbidden in FORBIDDEN_ERROR_SUBSTRINGS:
        if forbidden.lower() in lowered:
            problems.append(f"{name} returned an exception-style error: {error!r}")
    if name not in ENVIRONMENT_DEPENDENT_ERRORS and not any(p.search(error) for p in ALLOWED_ERROR_PATTERNS):
        problems.append(f"{name} returned an unexpected error message: {error!r}")
    return problems


def test_offered_tools_survive_registry_call_with_empty_arguments():
    names = [s["function"]["name"] for s in registry.all_schemas()]
    assert len(names) >= MIN_OFFERED_TOOLS, f"only {len(names)} offered tools; the library lost tools"
    assert len(names) == len(set(names)), "a tool name is registered twice"

    problems: list[str] = []
    for name in names:
        problems.extend(_problems(name, registry.execute(name, {})))
    assert not problems, "\n".join(problems)


def test_mutating_tools_survive_registry_call_once_enabled():
    set_allow_mutating_tools(True)
    names = _tool_names(registry.all_schemas())
    assert set(registry.mutating_names()) <= names, "mutating tools are offered once the gate is on"
    problems: list[str] = []
    for name in registry.mutating_names():
        problems.extend(_problems(name, registry.execute(name, {})))
    assert not problems, "\n".join(problems)


def test_required_arguments_are_validated_against_the_schema():
    """Every tool whose schema declares a required parameter answers 'x is required', never a crash."""
    seen = 0
    for name in _tool_names(registry.all_schemas()):
        declared = registry.get(name).schema()["function"]["parameters"]["required"]
        if not declared:
            continue
        result = registry.execute(name, {})
        if isinstance(result, dict) and str(result.get("error", "")).endswith("is required"):
            seen += 1
            assert result["error"] == f"{declared[0]} is required", name
    # 10 before M8 step 2: get_health_detail now takes a call without its name itself, so that
    # the model gets the tool's shape (the registered names) instead of a bare rejection.
    assert seen >= 9, "the required-argument path is barely exercised; expected more tools"


# ---------- regressions for the body bugs the audit exposed ----------


def test_get_process_info_reads_cgroup_without_failing():
    """Used to fail with ValueError from open(path, 't'): 't' is not a file mode."""
    result = registry.execute("get_process_info", {})
    assert "error" not in result
    assert result["pid"] > 0
    assert isinstance(result["in_container"], bool)


def test_get_tracemalloc_status_reports_traced_memory():
    """get_traced_memory() returns (current, peak) ints, not allocatable blocks."""
    result = registry.execute("get_tracemalloc_status", {})
    assert "error" not in result
    assert isinstance(result["enabled"], bool)
    assert isinstance(result["traced_memory_mb"], (int, float))
    assert result["traced_memory_mb"] >= 0


class _RaisesOnAttributeAccess:
    """Like Django's unconfigured LazySettings: any attribute access, even __class__, raises."""

    def __getattribute__(self, name):
        raise RuntimeError("Requested settings, but settings are not configured")


def test_get_routes_skips_objects_that_raise_on_isinstance(monkeypatch):
    flask = pytest.importorskip("flask")
    app = flask.Flask(__name__)

    @app.route("/health")
    def health():
        return "ok"

    poison = [_RaisesOnAttributeAccess()]
    try:
        from django.conf import LazySettings  # the real-world trigger

        poison.append(LazySettings())
    except Exception:
        pass

    monkeypatch.setattr(framework, "_walk_module_objects", lambda: iter([*poison, app]))
    result = registry.execute("get_routes", {})
    assert "error" not in result, result
    assert result["framework"] == "flask"
    assert "/health" in [r["path"] for r in result["routes"]]  # Flask also registers /static
    assert "error" not in registry.execute("get_middleware", {})


def test_endpoint_tools_report_missing_required_arguments():
    assert registry.execute("test_endpoint", {}) == {"error": "path is required"}
    assert registry.execute("test_endpoint", {"path": "   "}) == {"error": "path is required"}
    assert registry.execute("batch_test_endpoints", {}) == {"error": "tests is required"}
    assert registry.execute("batch_test_endpoints", {"tests": {}})["error"].startswith("tests must be a list")
    result = registry.execute("batch_test_endpoints", {"tests": ["/not-an-object"]})
    assert (result["passed"], result["failed"]) == (0, 1)
    assert result["results"][0]["error"] == "test entry must be an object with at least a 'path'"


def test_optional_toolparam_defaults_reach_the_body():
    buffer = http_tracker._request_buffer
    saved = list(buffer)
    buffer.clear()
    try:
        for i in range(60):
            http_tracker.record_request("GET", f"/{i}", 200, 1.0)
        assert len(registry.execute("get_recent_requests", {})["requests"]) == 50  # default limit
        assert len(registry.execute("get_recent_requests", {"limit": "5"})["requests"]) == 5
        assert len(registry.execute("get_recent_requests", {"limit": None})["requests"]) == 60
        assert len(registry.execute("get_recent_logs", {})["entries"]) <= 20  # default limit (M8 contract)
    finally:
        buffer.clear()
        buffer.extend(saved)


def test_run_scheduled_job_now_is_mutating():
    assert registry.get("run_scheduled_job_now").mutating is True
    assert "run_scheduled_job_now" in registry.mutating_names()
    assert "run_scheduled_job_now" not in _tool_names(registry.all_schemas())
    assert "disabled" in registry.execute("run_scheduled_job_now", {"job_name": "cleanup"})["error"]

    set_allow_mutating_tools(True)
    assert registry.execute("run_scheduled_job_now", {}) == {"error": "job_name is required"}
    calls: list[str] = []
    scheduler_inspector.register_scheduled_job("smoke-cleanup", "every 30s", lambda: calls.append("run") or "done")
    try:
        result = registry.execute("run_scheduled_job_now", {"job_name": "smoke-cleanup"})
        assert result == {"job_name": "smoke-cleanup", "status": "success", "result": "done"}
        assert calls == ["run"]
    finally:
        scheduler_inspector._scheduled_jobs.pop("smoke-cleanup", None)
