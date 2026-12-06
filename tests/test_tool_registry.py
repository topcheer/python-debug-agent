"""Tool registry: one bad tool never takes down the request — mirrors tool_registry_test.go."""

from __future__ import annotations

from debug_agent import inspectors  # noqa: F401 — registers the built-in tools
from debug_agent.tool_registry import ToolDefinition, ToolParam, registry


def _register(name, func):
    registry.register(ToolDefinition(name=name, description="test tool", func=func, params={}))


def test_raising_tool_yields_structured_error():
    def boom():
        raise RuntimeError("deliberate failure")

    _register("test_raising_tool", boom)
    assert registry.execute("test_raising_tool", {}) == {"error": "deliberate failure"}


def test_tool_with_bad_arguments_yields_error_not_exception():
    def needs_int(value: int):
        return {"value": value}

    _register("test_bad_args_tool", needs_int)
    result = registry.execute("test_bad_args_tool", {"unexpected_kw": 1})
    assert "error" in result


def test_unknown_tool_yields_error():
    result = registry.execute("no_such_tool_exists", {})
    assert "Unknown tool" in result["error"]


def test_healthy_tool_still_returns_its_result():
    _register("test_ok_tool", lambda: {"ok": True})
    assert registry.execute("test_ok_tool", {}) == {"ok": True}


def test_registry_count():
    """Mirrors the registry assertion the other agents run in CI."""
    assert len(registry.all_schemas()) >= 25
    # names() lists everything registered; all_schemas() hides the mutating tools
    # while they are off (the default).
    assert len(registry.names()) == len(registry.all_schemas()) + len(registry.mutating_names())
    assert len(registry.all_schemas(include_disabled=True)) == len(registry.names())
    assert all(s["type"] == "function" for s in registry.all_schemas())


def test_schema_marks_required_params():
    def tool(query: str, limit: int = 10):
        return query

    registry.register(ToolDefinition("test_schema_tool", "d", tool, {"limit": ToolParam("rows", required=False)}))
    params = registry.get("test_schema_tool").schema()["function"]["parameters"]
    assert params["required"] == ["query"]
    assert params["properties"]["limit"]["type"] == "integer"
