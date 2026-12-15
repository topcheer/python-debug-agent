"""``type_hints``: the ``X | None`` spelling of annotations is read on Python 3.9 as on 3.10+.

The package uses ``from __future__ import annotations``, so nothing evaluates an annotation until a
tool is registered; on 3.9 ``str | None`` is not a valid expression, and registering the tools used
to fail there (the 0.16.0 and 0.16.1 release notes say the agent cannot be mounted on 3.9).
"""

from __future__ import annotations

import ast
import sys
import typing
from collections.abc import Callable

import pytest

from debug_agent.tool_registry import (
    ToolDefinition,
    ToolParam,
    ToolRegistry,
    _UNION_NAME,
    rewrite_unions,
    type_hints,
)


# The shapes named in the M10 task, written the way the tools write them.
def _x_or_none(x: str | None = None) -> str | None:
    return x


def _three(x: int | str | None = None) -> None:
    return None


def _list(x: list[str] | None = None) -> None:
    return None


def _dict(x: dict[str, int] | None = None) -> None:
    return None


def _callable(x: Callable[[int], str] | None = None) -> None:
    return None


def _nested(x: dict[str, list[int | None]] | None = None) -> None:
    return None


def _quoted(x: typing.Optional["str | None"] = None) -> None:
    return None


def _no_union(x: int, y: list[str]) -> bool:
    return bool(x) and bool(y)


def _literal(x: typing.Literal["a|b", "c"] = "a|b") -> None:  # a "|" inside a string is not a union
    return None


SHAPES = [
    (_x_or_none, "x", typing.Optional[str]),
    (_x_or_none, "return", typing.Optional[str]),
    (_three, "x", typing.Optional[typing.Union[int, str]]),
    (_list, "x", typing.Optional[list[str]]),
    (_dict, "x", typing.Optional[dict[str, int]]),
    (_callable, "x", typing.Optional[Callable[[int], str]]),
    (_nested, "x", typing.Optional[dict[str, list[typing.Optional[int]]]]),
    (_quoted, "x", typing.Optional[str]),
    (_literal, "x", typing.Literal["a|b", "c"]),
    (_no_union, "x", int),
    (_no_union, "return", bool),
]


@pytest.mark.parametrize("func, name, expected", SHAPES, ids=[f.__name__ for f, _, _ in SHAPES])
def test_type_hints_read_the_union_spelling(func, name, expected):
    assert type_hints(func)[name] == expected


def test_type_hints_are_what_get_type_hints_gives_on_this_interpreter():
    """On 3.10+ the helper is ``get_type_hints`` itself; on 3.9 the rewritten result must match
    what the 3.10+ interpreters give (the SHAPES expectations are written with typing's objects)."""
    if sys.version_info >= (3, 10):
        for func, name, expected in SHAPES:
            assert type_hints(func) == typing.get_type_hints(func)
    else:
        assert type_hints(_no_union) == typing.get_type_hints(_no_union)  # nothing to rewrite: direct


def _same_expression(left: str, right: str) -> bool:
    """Whether two annotation texts are the same expression (quote style aside)."""
    return ast.dump(ast.parse(left, mode="eval")) == ast.dump(ast.parse(right, mode="eval"))


def test_the_rewriter_merges_the_pairs_and_leaves_the_rest_alone():
    union = _UNION_NAME
    assert _same_expression(rewrite_unions("str | None"), f"{union}[str, None]")
    assert _same_expression(rewrite_unions("int | str | None"), f"{union}[int, str, None]")
    assert _same_expression(rewrite_unions("list[str] | None"), f"{union}[list[str], None]")
    assert _same_expression(rewrite_unions("Callable[[int], str] | None"), f"{union}[Callable[[int], str], None]")
    assert _same_expression(
        rewrite_unions("dict[str, list[int | None]] | None"),
        f"{union}[dict[str, list[{union}[int, None]]], None]",
    )
    # the inner annotation stays a string, now one that 3.9 can evaluate as a forward reference
    assert _same_expression(rewrite_unions('Optional["str | None"]'), f"Optional['{union}[str, None]']")
    assert _same_expression(rewrite_unions("dict[str, int]"), "dict[str, int]")
    assert _same_expression(rewrite_unions('Literal["a|b"]'), "Literal['a|b']")
    assert _same_expression(rewrite_unions('Optional["not an annotation |"]'), 'Optional["not an annotation |"]')


@pytest.mark.parametrize(
    "annotation, expected",
    [
        ("str | None", typing.Optional[str]),
        ("int | str | None", typing.Optional[typing.Union[int, str]]),
        ("list[str] | None", typing.Optional[list[str]]),
        ("dict[str, int] | None", typing.Optional[dict[str, int]]),
        ("Callable[[int], str] | None", typing.Optional[Callable[[int], str]]),
    ],
)
def test_the_rewritten_text_evaluates_to_the_same_type_on_every_interpreter(annotation, expected):
    """What 3.9 evaluates after the rewrite is what 3.10+ evaluates natively."""
    namespace = {_UNION_NAME: typing.Union, "Callable": Callable}
    assert eval(rewrite_unions(annotation), namespace) == expected


def test_a_tool_with_union_annotations_registers_and_builds_its_schema():
    registry = ToolRegistry()
    registry.register(ToolDefinition(name="t_union", description="d", func=_x_or_none, params={"x": ToolParam("the x", required=False)}))
    registry.register(ToolDefinition(name="t_callable", description="d", func=_callable, params={"x": ToolParam("the x", required=False)}))
    assert registry.all_schemas() == [
        {
            "type": "function",
            "function": {
                "name": "t_callable",
                "description": "d",
                "parameters": {
                    "type": "object",
                    "properties": {"x": {"type": "string", "description": "the x"}},
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "t_union",
                "description": "d",
                "parameters": {
                    "type": "object",
                    "properties": {"x": {"type": "string", "description": "the x"}},
                    "required": [],
                },
            },
        },
    ]
    assert registry.execute("t_union", {"x": "kept"}) == "kept"
    assert registry.execute("t_union", {}) is None


def test_the_package_registers_its_tools_on_this_interpreter():
    import debug_agent.inspectors  # noqa: F401
    from debug_agent.tool_registry import registry as global_registry

    assert len(global_registry.names()) == len(global_registry.all_schemas()) + len(global_registry.mutating_names())
    assert len(global_registry.all_schemas()) >= 115
