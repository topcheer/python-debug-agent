"""Tool registry: one bad tool never takes down the request — mirrors tool_registry_test.go."""

from __future__ import annotations

from debug_agent import inspectors  # noqa: F401 — registers the built-in tools
from debug_agent.tool_registry import ToolDefinition, ToolParam, registry
from debug_agent.tool_timeout import ToolContext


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
    """Mirrors the registry assertion CI runs (ci.yml, "Verify tool registry")."""
    # 0.16.0 offers 116 tools; the floor is one under that, as in CI.
    assert len(registry.all_schemas()) >= 115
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


# ---------- argument binding: ToolParam descriptors never reach a tool body ----------


def _bind_tool(name, func, params=None):
    registry.register(ToolDefinition(name=name, description="binding test", func=func, params=params or {}))
    return name


def test_inline_toolparam_default_is_substituted_when_omitted():
    def tool(limit: int = ToolParam("Max rows", required=False, default=7)) -> dict:
        return {"limit": limit}

    name = _bind_tool("test_bind_default", tool)
    assert registry.execute(name, {}) == {"limit": 7}
    assert registry.execute(name, {"limit": 3}) == {"limit": 3}  # an explicit value always wins
    assert registry.execute(name, {"limit": None}) == {"limit": None}


def test_inline_toolparam_without_default_becomes_none():
    def tool(name_filter: str = ToolParam("Optional filter", required=False)) -> dict:
        return {"filter": name_filter, "is_param": isinstance(name_filter, ToolParam)}

    name = _bind_tool("test_bind_none", tool)
    assert registry.execute(name, {}) == {"filter": None, "is_param": False}


def test_required_params_missing_yield_plain_error_not_exception():
    def tool(
        query: str = ToolParam("Required via descriptor"),
        rows: int = ToolParam("Optional", required=False, default=5),
    ) -> dict:
        return {"query": query, "rows": rows}

    name = _bind_tool("test_bind_required", tool)
    assert registry.execute(name, {}) == {"error": "query is required"}
    # None / blank are what the model sends for "omitted"; they are not values.
    for blank in (None, "", "   "):
        assert registry.execute(name, {"query": blank, "rows": 2}) == {"error": "query is required"}
    assert registry.execute(name, {"query": "x"}) == {"query": "x", "rows": 5}

    def plain(value: int) -> dict:  # no ToolParam at all: a bare required positional
        return {"value": value}

    name = _bind_tool("test_bind_plain", plain)
    assert registry.execute(name, {}) == {"error": "value is required"}
    assert registry.execute(name, {"value": 1}) == {"value": 1}


def test_required_declared_in_params_dict_is_honoured():
    def tool(key: str) -> dict:
        return {"key": key}

    name = _bind_tool("test_bind_params_dict", tool, {"key": ToolParam("Flag key")})
    assert registry.execute(name, {}) == {"error": "key is required"}


def test_kwargs_and_ctx_are_not_validated():
    def tool(ctx, **rest) -> dict:
        return {"rest": rest, "ctx": ctx}

    name = _bind_tool("test_bind_kwargs", tool)
    # ctx is reserved for a call-context object and **kwargs forwards whatever the model sent.
    res = registry.execute(name, {"anything": 1})
    assert res["rest"] == {"anything": 1}
    assert isinstance(res["ctx"], ToolContext)


def test_schema_describes_inline_toolparam():
    def tool(limit: int = ToolParam("Max rows to return", required=False, default=7)) -> dict:
        return {"limit": limit}

    name = _bind_tool("test_schema_inline", tool)
    params = registry.get(name).schema()["function"]["parameters"]
    assert params["required"] == []
    assert params["properties"]["limit"] == {"type": "integer", "description": "Max rows to return"}

    def needs(key: str = ToolParam("Required key"), extra: int = 0) -> dict:
        return {"key": key}

    name = _bind_tool("test_schema_inline_required", needs)
    params = registry.get(name).schema()["function"]["parameters"]
    assert params["required"] == ["key"]  # the descriptor is a default, but the model must send it
    assert params["properties"]["key"] == {"type": "string", "description": "Required key"}
    assert params["properties"]["extra"] == {"type": "integer", "description": ""}
