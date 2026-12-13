"""M6 tests: budgeted, shape-aware formatting of tool results (rules 1-14).

The contract's truncation marker uses the single character U+2026 (horizontal
ellipsis). It is spelled as an escape here so the exact character is pinned
without relying on a non-ASCII literal in the source file.
"""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from debug_agent import config as config_module
from debug_agent.config import AgentConfig
from debug_agent.engine import DebugEngine
from debug_agent.tool_registry import ToolDefinition, registry
from debug_agent.tool_result_format import format_tool_result
from tests.conftest import make_config

ELLIPSIS = "\u2026"  # the exact truncation marker required by the contract
CJK = "\u6f22"
EMOJI = "\U0001f600"  # a supplementary-plane character (surrogate pair in UTF-16)


def suffix(total: int) -> str:
    return f"{ELLIPSIS} [truncated, total {total} chars]"


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def fmt(result, max_chars: int = 12000, **kwargs) -> str:
    return format_tool_result(result, max_chars, **kwargs)


def _rows(count: int = 100, pad: int = 80) -> list[dict]:
    return [{"id": i, "pad": "p" * pad} for i in range(count)]


def _huge_result(count: int = 100, pad: int = 80) -> dict:
    return {"rows": _rows(count, pad), "status": "ok"}


# ---------- rule 1 / 3: budget and "within budget: unchanged" ----------


def test_within_budget_returns_identical_string_without_truncated_key():
    result = {"a": 1, "b": [1, 2, 3], "c": "x" * 100, "d": {"e": None, "f": True}, "g": CJK + EMOJI}
    out = fmt(result, 12000)
    assert out == dumps(result)
    assert "truncated" not in json.loads(out)
    assert "\\u6f22" not in out  # non-ASCII stays unescaped (ensure_ascii=False)


def test_within_budget_list_of_60_short_items_stays_complete():
    items = [f"item-{i:03d}-" + "x" * 24 for i in range(60)]  # 60 items, about 2 KB
    raw = dumps(items)
    assert len(items) == 60
    assert 1500 <= len(raw) <= 4000
    out = fmt(items, 12000)
    assert out == raw
    assert len(json.loads(out)) == 60


# ---------- rule 4a: lists over 50 items keep K, sibling <field>_truncated ----------


def test_over_budget_list_in_dict_keeps_20_with_sibling_truncated_key():
    result = {"rows": _rows(100, 120), "status": "ok"}  # about 14 KB, over the default budget
    assert len(dumps(result)) > 12000
    snapshot = copy.deepcopy(result)

    out = fmt(result, 12000)
    parsed = json.loads(out)

    assert len(out) <= 12000
    assert len(parsed["rows"]) == 20
    assert parsed["rows_truncated"] == 80
    assert parsed["truncated"] is True
    assert parsed["status"] == "ok"
    keys = list(parsed.keys())
    assert keys.index("rows_truncated") == keys.index("rows") + 1  # sibling key right after the field
    assert result == snapshot and len(result["rows"]) == 100  # input not mutated


def test_nested_lists_are_trimmed_at_every_level_and_list_in_list_uses_items_wrapper():
    big = _rows(100, 120)
    result = {"a": {"b": {"c": list(big)}}}
    out = fmt(result, 12000)
    parsed = json.loads(out)
    assert len(parsed["a"]["b"]["c"]) == 20
    assert parsed["a"]["b"]["c_truncated"] == 80
    assert parsed["truncated"] is True

    result2 = {"outer": [list(big)]}  # the inner list has no field name to hang _truncated on
    out2 = fmt(result2, 12000)
    parsed2 = json.loads(out2)
    assert len(parsed2["outer"]) == 1  # outer list (1 item) is not trimmed
    assert len(parsed2["outer"][0]["items"]) == 20
    assert parsed2["outer"][0]["items_truncated"] == 80
    assert "outer_truncated" not in parsed2
    assert parsed2["truncated"] is True


def test_list_boundary_50_left_alone_51_trimmed():
    fifty = {"small": [f"s{i:03d}-" + "x" * 50 for i in range(50)], "filler": "y" * 13000}
    parsed = json.loads(fmt(fifty, 12000))
    assert len(parsed["small"]) == 50 and "small_truncated" not in parsed
    assert parsed["filler"] == "y" * 2000 + suffix(13000)

    fifty_one = {"l": ["x" * 200 for _ in range(51)]}
    assert len(dumps(fifty_one)) > 5000
    parsed51 = json.loads(fmt(fifty_one, 5000))
    assert len(parsed51["l"]) == 20
    assert parsed51["l_truncated"] == 31
    assert parsed51["truncated"] is True


# ---------- rule 4b: long string values ----------


def test_long_string_value_keeps_first_2000_with_exact_suffix_and_keys_are_never_trimmed():
    out = fmt({"text": "x" * 5000}, 3000)
    parsed = json.loads(out)
    assert parsed["text"] == "x" * 2000 + suffix(5000)
    assert parsed["truncated"] is True
    assert len(out) <= 3000

    long_key = "k" * 2500
    result = {long_key: "v", "filler": "y" * 5000}
    assert len(dumps(result)) > 5000
    parsed_keys = json.loads(fmt(result, 5000))
    assert parsed_keys[long_key] == "v"  # key untouched
    assert parsed_keys["filler"] == "y" * 2000 + suffix(5000)


# ---------- rule 4c / 7: depth ----------


def test_depth_level_7_replaced_and_level_6_kept():
    level7 = {"l7": "deep", "sib": 1}
    result = {"l1": {"l2": {"l3": {"l4": {"l5": {"l6": level7}}}}}, "filler": "z" * 13000}
    out = fmt(result, 12000)
    parsed = json.loads(out)
    assert parsed["l1"]["l2"]["l3"]["l4"]["l5"] == {"l6": "[object, depth limit]"}  # level 6 dict kept
    assert parsed["filler"] == "z" * 2000 + suffix(13000)
    assert parsed["truncated"] is True
    assert result["l1"]["l2"]["l3"]["l4"]["l5"]["l6"]["l7"] == "deep"  # input not mutated

    # a list at level 7 is replaced as well
    result_list = {"l1": {"l2": {"l3": {"l4": {"l5": {"l6": [1, 2, 3]}}}}}, "filler": "z" * 13000}
    parsed_list = json.loads(fmt(result_list, 12000))
    assert parsed_list["l1"]["l2"]["l3"]["l4"]["l5"] == {"l6": "[object, depth limit]"}


# ---------- rule 4 / 6: rounds start from the original ----------


@pytest.mark.parametrize(
    ("pad", "list_count", "expected_keep"),
    [
        (180, 4, 10),  # K=20 over budget, K=10 fits
        (540, 4, 5),  # K=20 and K=10 over budget, K=5 fits
        (1880, 2, 2),  # K=20, 10, 5 over budget, K=2 fits
    ],
)
def test_rounds_pick_the_first_fitting_keep(pad, list_count, expected_keep):
    result = {f"list{i}": _rows(100, pad) for i in range(list_count)}
    assert len(dumps(result)) > 12000
    out = fmt(result, 12000)
    parsed = json.loads(out)
    assert len(out) <= 12000
    for i in range(list_count):
        assert len(parsed[f"list{i}"]) == expected_keep
        assert parsed[f"list{i}_truncated"] == 100 - expected_keep
    assert parsed["truncated"] is True


def test_each_round_starts_from_the_original_so_suffixes_never_stack():
    result = {"a": ["s" * 3000 for _ in range(60)], "b": "y" * 4000}
    snapshot = copy.deepcopy(result)
    out = fmt(result, 50000)
    parsed = json.loads(out)
    marker = suffix(3000)
    assert len(parsed["a"]) == 20
    assert all(s == "s" * 2000 + marker for s in parsed["a"])
    assert out.count(marker) == 20
    assert "total 2029 chars" not in out  # a second pass would re-trim the already trimmed string
    assert parsed["a_truncated"] == 40
    assert parsed["b"] == "y" * 2000 + suffix(4000)
    assert result == snapshot


# ---------- rule 5 / 6: top-level shapes and key conflicts ----------


def test_top_level_list_and_string_wrappers_and_scalars_untouched():
    big = _rows(100, 120)
    out = fmt(list(big), 12000)
    assert json.loads(out) == {"items": big[:20], "items_truncated": 80, "truncated": True}

    out_str = fmt("x" * 15000, 12000)
    assert json.loads(out_str) == {"result": "x" * 2000 + suffix(15000), "truncated": True}

    assert fmt(12345, 1000) == "12345"
    assert fmt(True, 1000) == "true"
    assert fmt(None, 1000) == "null"


def test_top_level_list_with_only_inner_trims_is_wrapped_without_items_truncated():
    result = ["short", "y" * 5000, "z" * 5000]
    out = fmt(result, 6000)
    parsed = json.loads(out)
    # Nothing omitted at this level, but strings inside were trimmed: the wrapper
    # carries "truncated": true and NO items_truncated key (shared M6 rule 5).
    assert parsed == {
        "items": ["short", "y" * 2000 + suffix(5000), "z" * 2000 + suffix(5000)],
        "truncated": True,
    }
    assert "items_truncated" not in parsed
    assert list(parsed) == ["items", "truncated"]


def test_formatter_keys_win_over_the_tools_own_keys_only_when_trimming():
    # The formatter's value wins whatever the key order in the tool's own result.
    stale_after = {"rows": _rows(100, 120), "rows_truncated": "stale"}
    stale_before = {"rows_truncated": "stale", "truncated": False, "rows": _rows(100, 120)}
    for result in (stale_after, stale_before):
        assert len(dumps(result)) > 12000
        parsed = json.loads(fmt(result, 12000))
        assert parsed["rows_truncated"] == 80
        assert parsed["truncated"] is True

    untouched = {"truncated": "custom", "rows_truncated": 7, "x": 1}
    assert json.loads(fmt(untouched, 12000)) == untouched


# ---------- rule 7 / 8: fallback and multibyte safety ----------


def test_fallback_when_no_round_fits():
    result = {f"k{i:02d}": "v" * 1900 for i in range(10)}  # nothing shape-trimmable
    original = dumps(result)
    assert len(original) > 12000
    out = fmt(result, 12000)
    parsed = json.loads(out)
    assert len(out) <= 12000
    assert parsed["error"] == "result too large"
    assert parsed["chars"] == len(original)
    assert parsed["preview"] == original[:2000] + ELLIPSIS
    assert "truncated" not in parsed
    assert result["k00"] == "v" * 1900


def test_fallback_with_budget_1000_uses_budget_minus_400_preview():
    result = {f"k{i:02d}": "v" * 1900 for i in range(10)}
    original = dumps(result)
    out = fmt(result, 1000)
    parsed = json.loads(out)
    assert len(out) <= 1000
    assert parsed["chars"] == len(original)
    assert parsed["preview"] == original[:600] + ELLIPSIS


def test_fallback_preview_is_halved_until_it_fits_like_every_other_agent():
    noisy = {f"k{i:02d}": '"' * 1900 for i in range(10)}  # every quote escapes to \" on the wire
    original = dumps(noisy)

    # The shared loop (m6-rules.md rule 7): start from budget - 400 and, while the
    # fallback object still exceeds the budget, halve the preview and rebuild.
    n = 1000 - 400
    while True:
        n = max(n, 0)
        shared = json.dumps(
            {"error": "result too large", "chars": len(original), "preview": original[:n] + ELLIPSIS},
            ensure_ascii=False,
        )
        if len(shared) <= 1000 or n == 0:
            break
        n //= 2
    shared_preview = json.loads(shared)["preview"]
    assert len(shared_preview) < 601  # escaping really did force at least one halving

    out = fmt(noisy, 1000)
    parsed = json.loads(out)
    assert len(out) <= 1000
    assert parsed == {"error": "result too large", "chars": len(original), "preview": shared_preview}


def test_budget_1000_really_bounds_trimmed_output():
    trimmed = fmt({"rows": _rows(100, 80)}, 1000)
    parsed_trimmed = json.loads(trimmed)
    assert len(trimmed) <= 1000
    assert parsed_trimmed["truncated"] is True
    assert len(parsed_trimmed["rows"]) == 5  # K=20 (about 2.1 KB) and K=10 (about 1.1 KB) exceed 1000; K=5 fits
    assert parsed_trimmed["rows_truncated"] == 95


def test_multibyte_text_and_emoji_are_never_split_and_output_always_parses():
    text = CJK * 1999 + EMOJI + "x" * 500
    out = fmt({"text": text}, 2400)
    parsed = json.loads(out)
    assert "\ufffd" not in out
    assert EMOJI in out
    assert parsed["text"] == CJK * 1999 + EMOJI + suffix(2500)
    assert parsed["truncated"] is True
    assert out.count(ELLIPSIS + " [truncated") == 1


# ---------- rule 10: default hook for non-serializable objects ----------


def test_default_hook_for_non_serializable_objects_is_kept():
    class _Opaque:
        def __str__(self) -> str:
            return "opaque-value"

    out = fmt({"obj": _Opaque(), "rows": _rows(100, 120)}, 12000, default=lambda o: "D:" + str(o))
    parsed = json.loads(out)
    assert parsed["obj"] == "D:opaque-value"
    assert len(parsed["rows"]) == 20


# ---------- rule 1: environment parsing ----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Integers are clamped to 1000..100000.
        ("100", 1000),
        ("0", 1000),
        ("-5", 1000),
        ("+500", 1000),
        ("0500", 1000),
        ("5000", 5000),
        ("+7000", 7000),
        ("1000", 1000),
        ("100000", 100000),
        ("999999", 100000),
        # Anything else is not an integer: the default (leader's ruling, m6-rules.md rule 1).
        ("abc", 12000),
        ("12.5", 12000),
        ("1500.7", 12000),
        ("1.0", 12000),
        ("1e3", 12000),
        ("1_000", 12000),
        (" 500 ", 12000),
        ("  2500  ", 12000),
        ("", 12000),
        ("   ", 12000),
        ("++5", 12000),
        ("--5", 12000),
        ("\u00b2", 12000),  # superscript two: isdigit() is True but int() rejects it
        ("\uff11\uff12\uff13", 12000),  # fullwidth digits are not ASCII digits
        ("\u0661\u0662\u0663", 12000),  # Arabic-Indic digits are not ASCII digits
        (None, 12000),
    ],
)
def test_env_parsing_follows_the_shared_integer_ruling(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("DEBUG_AGENT_TOOL_RESULT_MAX_CHARS", raising=False)
    else:
        monkeypatch.setenv("DEBUG_AGENT_TOOL_RESULT_MAX_CHARS", raw)
    assert config_module.tool_result_max_chars_from_env() == expected, raw
    assert AgentConfig.from_env().tool_result_max_chars == expected, raw  # must not raise either


def test_env_unset_and_defaults(monkeypatch):
    monkeypatch.delenv("DEBUG_AGENT_TOOL_RESULT_MAX_CHARS", raising=False)
    assert config_module.tool_result_max_chars_from_env() == 12000
    assert AgentConfig().tool_result_max_chars == 12000
    assert AgentConfig.from_env().tool_result_max_chars == 12000


# ---------- rule 9: every engine path (sync, async, concurrent read-only) ----------


def _register_temp_tool(name: str, func, *, mutating: bool = False):
    prev = registry.get(name)
    registry.register(ToolDefinition(name=name, description="m6 test tool", func=func, mutating=mutating))

    def _cleanup():
        with registry._lock:
            if prev is not None:
                registry._tools[name] = prev
            else:
                registry._tools.pop(name, None)
            registry._invalidate_cache()

    return _cleanup


def _assert_formatted(content: str, budget: int) -> dict:
    assert len(content) <= budget, len(content)
    parsed = json.loads(content)  # the old hard cut left invalid JSON here
    assert parsed["truncated"] is True
    assert 1 <= len(parsed["rows"]) <= 20
    assert parsed["rows_truncated"] == 100 - len(parsed["rows"])
    return parsed


def test_engine_sync_path_writes_a_bounded_valid_json_tool_message(monkeypatch):
    cleanup = _register_temp_tool("m6_huge_tool", _huge_result)
    try:
        engine = DebugEngine(make_config(tool_result_max_chars=3000))
        assert engine.tool_result_max_chars == 3000
        requests: list[list[dict]] = []

        def fake_stream(self, messages, tools, tool_choice, handler):
            requests.append(json.loads(json.dumps(messages)))
            if len(requests) == 1:
                handler.on_complete(
                    [{"id": "c1", "type": "function", "function": {"name": "m6_huge_tool", "arguments": "{}"}}],
                    "tool_calls",
                    None,
                )
            else:
                handler.on_content("done")
                handler.on_complete([], "stop", None)

        monkeypatch.setattr(type(engine.llm), "chat_stream_raw", fake_stream)
        engine.chat("give me everything", "m6-sync")

        tool_msgs = [m for m in engine._sessions["m6-sync"].messages if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        content = tool_msgs[0]["content"]
        _assert_formatted(content, 3000)
        assert requests[1][-1] == {"role": "tool", "tool_call_id": "c1", "content": content}
    finally:
        cleanup()


def test_engine_sync_concurrent_readonly_path_formats_every_result():
    cleanup = _register_temp_tool("m6_huge_ro", _huge_result)
    try:
        engine = DebugEngine(make_config(tool_result_max_chars=3000))
        calls = [
            {"id": f"c{i}", "type": "function", "function": {"name": "m6_huge_ro", "arguments": "{}"}}
            for i in range(3)  # more than one read-only call -> M5 concurrent batch path
        ]
        results = engine.execute_tool_calls(calls)
        assert [tc["id"] for tc, _ in results] == ["c0", "c1", "c2"]
        for _, content in results:
            _assert_formatted(content, 3000)
    finally:
        cleanup()


def test_engine_async_concurrent_readonly_path_formats_every_result():
    cleanup = _register_temp_tool("m6_huge_ro_async", _huge_result)
    try:

        async def _run():
            engine = DebugEngine(make_config(tool_result_max_chars=3000))
            calls = [
                {"id": f"a{i}", "type": "function", "function": {"name": "m6_huge_ro_async", "arguments": "{}"}}
                for i in range(3)
            ]
            results = await engine.execute_tool_calls_async(calls)
            assert [tc["id"] for tc, _ in results] == ["a0", "a1", "a2"]
            for _, content in results:
                _assert_formatted(content, 3000)

        asyncio.run(_run())
    finally:
        cleanup()


def test_engine_default_budget_is_12000_and_small_results_are_untouched():
    engine = DebugEngine(make_config())
    assert engine.tool_result_max_chars == 12000
    small = {"ok": True, "rows": _rows(60, 10)}  # 60 items, well under budget
    assert engine._serialize_tool_result(small) == dumps(small)
    big = _huge_result(100, 120)
    out = engine._serialize_tool_result(big)
    assert len(out) <= 12000
    assert json.loads(out)["truncated"] is True
    assert len(big["rows"]) == 100
