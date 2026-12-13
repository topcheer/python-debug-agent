"""Budgeted, shape-aware formatting of tool results (M6).

Replaces the engine's character-count hard cut, which could leave half a JSON
document for the model, with a formatter that trims by shape and always emits
valid JSON. The rules are shared verbatim with the other language agents:

1. Within budget the serialized result is returned unchanged (no extra keys).
2. Over budget, rounds with array keep K = 20, 10, 5, 2 are tried in order;
   every round starts from the ORIGINAL result. The first round that fits wins.
   One round applies, recursively at every level:
   - a list with more than 50 items keeps its first K items and the dict that
     contains it gets a sibling ``<field>_truncated`` key with the omitted count;
   - a string value longer than 2000 characters keeps its first 2000 characters
     followed by ``\\u2026 [truncated, total N chars]`` (keys are never trimmed);
   - a dict or list at level 7 or deeper (the top-level container is level 1)
     becomes the string ``[object, depth limit]``.
3. Top level: a trimmed dict carries ``"truncated": true``; a top-level list with
   omitted items becomes ``{"items": [...], "items_truncated": N, "truncated": true}"`
   and with nothing omitted but something trimmed inside ``{"items": [...],
   "truncated": true}`` (no ``items_truncated``); a long top-level string becomes
   ``{"result": "...", "truncated": true}``. A list nested directly in a list
   (no field name) becomes ``{"items": [...], "items_truncated": N}``.
4. If no round fits, the fallback is ``{"error": "result too large", "chars": N,
   "preview": "..."}`` and never half a JSON document. When escaping makes the
   fallback exceed the budget, the preview is halved and rebuilt until it fits
   (the loop every language agent shares).
5. The tool's own ``truncated`` / ``<field>_truncated`` keys lose against the
   formatter's values (whatever the key order), but only when something was
   actually trimmed.

The budget is measured in characters (``len`` of the final string), never
bytes, and the tool's result object is never mutated.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from debug_agent.config import (
    DEFAULT_TOOL_RESULT_MAX_CHARS,
    MAX_TOOL_RESULT_MAX_CHARS,
    MIN_TOOL_RESULT_MAX_CHARS,
)

# Shape rules (applied only when the serialized result exceeds the budget).
LIST_TRIM_THRESHOLD = 50  # lists with more items than this are trimmed
STRING_TRIM_THRESHOLD = 2000  # string values longer than this are trimmed
DEPTH_LIMIT = 7  # a dict or list at this level or deeper becomes a placeholder
KEEP_ROUNDS = (20, 10, 5, 2)  # array keep counts, tried in order from the original
DEPTH_PLACEHOLDER = "[object, depth limit]"

TRUNCATION_MARKER = "\u2026"  # U+2026: the exact truncation marker of the contract
TRUNCATED_SUFFIX = TRUNCATION_MARKER + " [truncated, total {n} chars]"

FALLBACK_PREVIEW_CHARS = 2000
FALLBACK_PREVIEW_RESERVE = 400  # below a 2400 budget the preview uses (budget - 400) characters

DefaultHook = Callable[[Any], Any]

__all__ = ["format_tool_result"]


def _clamp_budget(max_chars: Any) -> int:
    """Clamp a budget to ``MIN..MAX``; anything unparsable becomes the default."""
    try:
        value = int(max_chars)
    except (TypeError, ValueError):
        return DEFAULT_TOOL_RESULT_MAX_CHARS
    if value < MIN_TOOL_RESULT_MAX_CHARS:
        return MIN_TOOL_RESULT_MAX_CHARS
    if value > MAX_TOOL_RESULT_MAX_CHARS:
        return MAX_TOOL_RESULT_MAX_CHARS
    return value


def _dumps(value: Any, default: DefaultHook | None) -> str:
    return json.dumps(value, default=default, ensure_ascii=False)


def _apply_shape(value: Any, keep: int, level: int) -> tuple[Any, bool, int | None]:
    """Apply one trimming round to *value* at nesting *level*.

    Returns ``(new_value, trimmed, omitted)`` where ``omitted`` is the number of
    dropped items when *value* is a list that was trimmed, else ``None``.
    Containers are rebuilt; the input is never modified.
    """
    if isinstance(value, dict):
        if level >= DEPTH_LIMIT:
            return DEPTH_PLACEHOLDER, True, None
        out: dict[Any, Any] = {}
        generated: set[Any] = set()
        trimmed_any = False
        for key, child in value.items():
            if key in generated:
                continue  # the formatter's own <field>_truncated value wins
            new_child, trimmed_child, omitted = _apply_shape(child, keep, level + 1)
            out[key] = new_child
            trimmed_any = trimmed_any or trimmed_child
            if omitted is not None:
                sibling = f"{key}_truncated"
                out[sibling] = omitted
                generated.add(sibling)
        return out, trimmed_any, None

    if isinstance(value, (list, tuple)):  # tuples serialize as JSON arrays
        if level >= DEPTH_LIMIT:
            return DEPTH_PLACEHOLDER, True, None
        if len(value) > LIST_TRIM_THRESHOLD:
            kept, trimmed_any = _shape_elements(value[:keep], keep, level)
            return kept, True, len(value) - keep
        kept, trimmed_any = _shape_elements(value, keep, level)
        return kept, trimmed_any, None

    if isinstance(value, str) and len(value) > STRING_TRIM_THRESHOLD:
        return value[:STRING_TRIM_THRESHOLD] + TRUNCATED_SUFFIX.format(n=len(value)), True, None

    return value, False, None


def _shape_elements(items: Any, keep: int, level: int) -> tuple[list[Any], bool]:
    """Shape the elements of a list located at *level* (elements are one level deeper)."""
    out: list[Any] = []
    trimmed_any = False
    for item in items:
        shaped, trimmed_item, omitted = _apply_shape(item, keep, level + 1)
        if omitted is not None:
            # A list nested directly in a list has no field name for _truncated.
            out.append({"items": shaped, "items_truncated": omitted})
        else:
            out.append(shaped)
        trimmed_any = trimmed_any or trimmed_item
    return out, trimmed_any


def _shape_top_level(result: Any, keep: int) -> tuple[Any, bool]:
    """Shape the top level and add the ``truncated`` marker the contract requires."""
    if isinstance(result, dict):
        shaped, trimmed, _ = _apply_shape(result, keep, 1)
        if trimmed:
            shaped["truncated"] = True
        return shaped, trimmed

    if isinstance(result, (list, tuple)):
        shaped, trimmed, omitted = _apply_shape(result, keep, 1)
        if omitted is not None:
            return {"items": shaped, "items_truncated": omitted, "truncated": True}, True
        if trimmed:
            # Nothing omitted at this level, but something below was: wrap the list so
            # the top level can carry "truncated": true. No items_truncated key, since
            # no item was omitted here.
            return {"items": shaped, "truncated": True}, True
        return shaped, False

    if isinstance(result, str) and len(result) > STRING_TRIM_THRESHOLD:
        shaped = result[:STRING_TRIM_THRESHOLD] + TRUNCATED_SUFFIX.format(n=len(result))
        return {"result": shaped, "truncated": True}, True

    return result, False


def _fallback(original: str, budget: int) -> str:
    """``{"error": "result too large", ...}`` that never exceeds the budget.

    The preview starts at 2000 characters (``budget - 400`` below a 2400 budget).
    Escape-heavy content (quotes, backslashes, control characters) grows when the
    preview is serialized again; then the preview length is halved and the object
    rebuilt until it fits. Every language agent runs this same loop, so all six
    produce the same preview for the same input.
    """
    preview_chars = FALLBACK_PREVIEW_CHARS
    if budget < FALLBACK_PREVIEW_CHARS + FALLBACK_PREVIEW_RESERVE:
        preview_chars = budget - FALLBACK_PREVIEW_RESERVE
    while True:
        preview_chars = max(preview_chars, 0)
        text = json.dumps(
            {"error": "result too large", "chars": len(original), "preview": original[:preview_chars] + TRUNCATION_MARKER},
            ensure_ascii=False,
        )
        if len(text) <= budget or preview_chars == 0:
            return text
        preview_chars //= 2


def format_tool_result(result: Any, max_chars: int, *, default: DefaultHook | None = None) -> str:
    """Serialize *result* into a JSON string of at most *max_chars* characters.

    Args:
        result: The tool result, already redacted (M3). Never mutated.
        max_chars: Character budget for the returned string, clamped to 1000..100000.
        default: ``json.dumps`` hook for non-serializable objects (the engine passes
            the redacting ``str`` conversion used before this formatter existed).

    Returns:
        A string that always parses as JSON: the plain serialization when it fits,
        otherwise a shape-trimmed document marked ``"truncated": true``, otherwise
        the ``result too large`` fallback object.
    """
    budget = _clamp_budget(max_chars)
    original = _dumps(result, default)
    if len(original) <= budget:
        return original

    for keep in KEEP_ROUNDS:
        shaped, trimmed = _shape_top_level(result, keep)
        if not trimmed:
            # Only list trimming depends on K, and every list over the threshold is
            # already trimmed at K = 20: the remaining rounds would be identical.
            break
        text = _dumps(shaped, default)
        if len(text) <= budget:
            return text

    return _fallback(original, budget)
