"""M2 prefix stability, prompt deduplication, and schema/prompt caching tests."""

from __future__ import annotations

import json

from debug_agent import inspectors  # noqa: F401 - registers the built-in tools
from debug_agent.engine import DebugEngine
from debug_agent.system_prompt_builder import SystemPromptBuilder
from debug_agent.tool_registry import (
    ToolDefinition,
    ToolParam,
    ToolRegistry,
    registry,
    set_allow_mutating_tools,
)
from tests.conftest import make_config


def _make_tool(name: str, desc: str = "diagnostic tool", *, mutating: bool = False) -> ToolDefinition:
    def _fn(limit: int = ToolParam("Max items", required=False, default=10)) -> dict:
        return {"tool": name, "limit": limit}

    return ToolDefinition(name=name, description=desc, func=_fn, mutating=mutating)


def test_all_schemas_sorted_regardless_of_registration_order():
    """(a) Any registration order produces the same name-sorted tool schema sequence."""
    reg_a = ToolRegistry()
    reg_b = ToolRegistry()

    tools_order_a = [
        _make_tool("zeta_check"),
        _make_tool("alpha_check"),
        _make_tool("mid_check"),
        _make_tool("beta_mut", mutating=True),
    ]
    tools_order_b = list(reversed(tools_order_a))

    for tool in tools_order_a:
        reg_a.register(tool)
    for tool in tools_order_b:
        reg_b.register(tool)

    names_a = [s["function"]["name"] for s in reg_a.all_schemas()]
    names_b = [s["function"]["name"] for s in reg_b.all_schemas()]
    assert names_a == ["alpha_check", "mid_check", "zeta_check"]
    assert names_a == names_b
    assert json.dumps(reg_a.all_schemas(), ensure_ascii=False) == json.dumps(
        reg_b.all_schemas(), ensure_ascii=False
    )

    all_names_a = [s["function"]["name"] for s in reg_a.all_schemas(include_disabled=True)]
    all_names_b = [s["function"]["name"] for s in reg_b.all_schemas(include_disabled=True)]
    assert all_names_a == ["alpha_check", "beta_mut", "mid_check", "zeta_check"]
    assert all_names_a == all_names_b

    # Global registry schemas are strictly sorted by name as well.
    global_names = [s["function"]["name"] for s in registry.all_schemas()]
    assert global_names == sorted(global_names)


def test_tool_definition_caches_schema_on_registration(monkeypatch):
    """ToolDefinition.schema() computes type/signature metadata once, not on every call."""
    import debug_agent.tool_registry as tr

    tool = _make_tool("cached_schema_tool")
    first = tool.schema()

    def boom(*_args, **_kwargs):
        raise AssertionError("schema metadata should have been cached at registration time")

    monkeypatch.setattr(tr, "get_type_hints", boom)
    monkeypatch.setattr(tr.pyinspect, "signature", boom)

    second = tool.schema()
    assert second is first


def test_consecutive_requests_reuse_identical_prompt_and_schemas(monkeypatch):
    """(b) Consecutive requests produce byte-for-byte identical prompt and tool definitions,
    and _run_tool_loop fetches tool schemas once per turn (outside the round loop)."""
    set_allow_mutating_tools(False)
    engine = DebugEngine(make_config(allow_mutating_tools=False))

    captured_prompts: list[bytes] = []
    captured_schemas: list[bytes] = []
    all_schemas_calls = 0
    orig_all_schemas = engine.tools.all_schemas

    def counting_all_schemas(*, include_disabled: bool = False):
        nonlocal all_schemas_calls
        all_schemas_calls += 1
        return orig_all_schemas(include_disabled=include_disabled)

    monkeypatch.setattr(engine.tools, "all_schemas", counting_all_schemas)

    rounds = {"n": 0}

    def fake_stream(self, messages, tools, tool_choice, handler):
        captured_prompts.append(messages[0]["content"].encode("utf-8"))
        captured_schemas.append(json.dumps(tools, ensure_ascii=False).encode("utf-8"))
        rounds["n"] += 1
        if rounds["n"] == 1:
            # Trigger a second round inside the same chat() turn.
            handler.on_complete(
                [{"id": "call_1", "type": "function", "function": {"name": "get_gc_stats", "arguments": "{}"}}],
                "tool_calls",
                None,
            )
        else:
            handler.on_content("done")
            handler.on_complete([], "stop", None)

    monkeypatch.setattr(type(engine.llm), "chat_stream_raw", fake_stream)

    # First request spans 2 rounds inside _run_tool_loop, but all_schemas is called once.
    engine.chat("check gc", "m2-session-1")
    assert all_schemas_calls == 1
    assert len(captured_prompts) == 2

    # Second request reuses cached prompt and schemas -> byte-for-byte identical prefix.
    engine.chat("check again", "m2-session-2")
    assert all_schemas_calls == 2
    assert len(captured_prompts) == 3

    assert captured_prompts[0] == captured_prompts[1] == captured_prompts[2]
    assert captured_schemas[0] == captured_schemas[1] == captured_schemas[2]


def test_system_prompt_contains_no_tool_names_and_lists_sorted_categories():
    """(c) System prompt omits individual tool names and descriptions, listing sorted categories only."""
    try:
        for allow_mutating in (False, True):
            set_allow_mutating_tools(allow_mutating)
            builder = SystemPromptBuilder(registry)
            prompt = builder.build()

            for name in registry.names():
                assert name not in prompt, f"tool name {name!r} should not appear in system prompt"

            # Verify sorted category names appear in the Capabilities section.
            expected_categories = sorted(
                {builder._extract_category(s["function"]["name"]) for s in registry.all_schemas()}
            )
            assert expected_categories
            assert ", ".join(expected_categories) + "." in prompt
    finally:
        set_allow_mutating_tools(False)


def test_cache_invalidates_when_registry_changes():
    """(d) Registering a new tool or toggling mutating visibility invalidates schema and prompt caches."""
    reg = ToolRegistry()
    reg.register(_make_tool("get_gc_info", "Inspect GC"))
    reg.register(_make_tool("clear_cache_entry", "Clear cache", mutating=True))
    builder = SystemPromptBuilder(reg)

    schemas_v1 = reg.all_schemas()
    prompt_v1 = builder.build()

    # Unchanged registry -> exact same cached objects reused.
    assert reg.all_schemas() is schemas_v1
    assert builder.build() is prompt_v1
    assert "Redis" not in prompt_v1
    assert "Cache" not in prompt_v1

    # Registering a new tool invalidates both schema cache and prompt cache.
    reg.register(_make_tool("get_redis_ping", "Ping Redis"))
    schemas_v2 = reg.all_schemas()
    prompt_v2 = builder.build()

    assert schemas_v2 is not schemas_v1
    assert [s["function"]["name"] for s in schemas_v2] == ["get_gc_info", "get_redis_ping"]
    assert prompt_v2 is not prompt_v1
    assert "Redis" in prompt_v2
    assert "get_redis_ping" not in prompt_v2

    # Enabling mutating tools invalidates both caches as well.
    reg.set_allow_mutating_tools(True)
    schemas_v3 = reg.all_schemas()
    prompt_v3 = builder.build()

    assert schemas_v3 is not schemas_v2
    assert [s["function"]["name"] for s in schemas_v3] == [
        "clear_cache_entry",
        "get_gc_info",
        "get_redis_ping",
    ]
    assert prompt_v3 is not prompt_v2
    assert "Cache" in prompt_v3
    assert "clear_cache_entry" not in prompt_v3
