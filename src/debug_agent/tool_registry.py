"""Tool framework: decorator-based registration and execution."""

from __future__ import annotations

import inspect as pyinspect
import json
import typing
from dataclasses import dataclass, field
from typing import Any, Callable, get_type_hints


@dataclass
class ToolParam:
    """Metadata for a tool parameter."""
    description: str = ""
    required: bool = True
    default: Any = None


@dataclass
class ToolDefinition:
    name: str
    description: str
    func: Callable
    params: dict[str, ToolParam] = field(default_factory=dict)

    # Mutating marks tools that change runtime state, affect business data, or
    # issue non-safe HTTP requests to the host app. They are hidden from the
    # LLM (and /api/tools) and refused by ToolRegistry.execute unless
    # DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true. Same semantics as go-debug-agent.
    mutating: bool = False

    def schema(self) -> dict:
        """Generate OpenAI function-calling schema."""
        hints = get_type_hints(self.func)
        sig = pyinspect.signature(self.func)
        properties = {}
        required = []

        for pname, param in sig.parameters.items():
            if pname == "ctx":
                continue
            ptype = hints.get(pname, str)
            json_type = _python_type_to_json(ptype)
            tp = self.params.get(pname)
            desc = tp.description if tp else ""
            properties[pname] = {"type": json_type, "description": desc}

            if param.default is pyinspect.Parameter.empty and (not tp or tp.required):
                required.append(pname)

        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        }

    def execute(self, **kwargs) -> Any:
        """Call the underlying function."""
        return self.func(**kwargs)


def _python_type_to_json(ptype) -> str:
    mapping = {int: "integer", float: "number", bool: "boolean", str: "string", list: "array", dict: "object"}
    return mapping.get(ptype, "string")


# ErrMutatingDisabled is the message returned when a mutating tool is refused.
ERR_MUTATING_DISABLED = (
    "disabled: this tool changes state and mutating tools are off "
    "(set DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true)"
)

# HTTP methods that only read: endpoint testing stays available for these while
# mutating tools are off.
SAFE_HTTP_METHODS = frozenset({"", "GET", "HEAD", "OPTIONS"})


def is_safe_http_method(method: Any) -> bool:
    """Report whether an HTTP method is read-only (GET/HEAD/OPTIONS; empty = GET)."""
    return ("" if method is None else str(method)).upper() in SAFE_HTTP_METHODS


class ToolRegistry:
    """Global registry for debug tools."""

    def __init__(self):
        self._tools: dict[str, ToolDefinition] = {}
        self._allow_mutating = False

    def register(self, tool: ToolDefinition):
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    # --- mutating-tools gate -------------------------------------------------

    def set_allow_mutating_tools(self, allowed: bool):
        """Toggle mutating tools (mirrors AgentConfig.allow_mutating_tools)."""
        self._allow_mutating = bool(allowed)

    def mutating_tools_allowed(self) -> bool:
        """Report whether mutating tools are currently enabled."""
        return self._allow_mutating

    def mutating_names(self) -> list[str]:
        """Names of every registered mutating tool, regardless of the gate."""
        return [name for name, t in self._tools.items() if t.mutating]

    def all_schemas(self, *, include_disabled: bool = False) -> list[dict]:
        """Schemas for all tools the LLM may call: mutating tools are omitted
        while they are disabled (``include_disabled`` lists everything)."""
        allowed = self._allow_mutating
        return [
            t.schema()
            for t in self._tools.values()
            if include_disabled or allowed or not t.mutating
        ]

    def execute(self, name: str, args: dict) -> Any:
        tool = self._tools.get(name)
        if not tool:
            return {"error": f"Unknown tool: {name}"}
        if tool.mutating and not self._allow_mutating:
            return {"error": f"{name} is {ERR_MUTATING_DISABLED}"}
        try:
            result = tool.execute(**args)
            return result
        except Exception as e:
            return {"error": str(e)}

    def names(self) -> list[str]:
        """All registered tool names (read-only and mutating alike)."""
        return list(self._tools.keys())


# Global singleton
registry = ToolRegistry()


def debug_tool(
    name: str,
    description: str,
    params: dict[str, ToolParam] | None = None,
    *,
    mutating: bool = False,
):
    """Decorate a function to register it as a debug tool.

    Usage:
        @debug_tool("get_memory", "Get memory stats", {"detailed": ToolParam("Include details", required=False)})
        def get_memory(detailed: bool = False) -> dict:
            ...

    Pass ``mutating=True`` for tools with side effects (GC, log level, cache
    clears, non-safe HTTP to the host app): they are hidden from the LLM and
    refused with a ``disabled`` error until DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true.
    """

    def decorator(func: Callable) -> Callable:
        tool = ToolDefinition(
            name=name,
            description=description,
            func=func,
            params=params or {},
            mutating=mutating,
        )
        registry.register(tool)
        return func

    return decorator


# --- Global registry helpers (module-level, mirroring go-debug-agent) ----------


def set_allow_mutating_tools(allowed: bool):
    """Toggle mutating tools for the global registry."""
    registry.set_allow_mutating_tools(allowed)


def mutating_tools_allowed() -> bool:
    """Report whether mutating tools are currently enabled."""
    return registry.mutating_tools_allowed()
