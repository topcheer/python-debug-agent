"""Tool framework: decorator-based registration and execution."""

from __future__ import annotations

import inspect as pyinspect
import json
import threading
import typing
from dataclasses import dataclass, field
from typing import Any, Callable, get_type_hints

from debug_agent.redaction import redact_string, redact_value
from debug_agent.tool_timeout import (
    ToolContext,
    ToolSaturatedError,
    ToolTimeoutError,
    run_in_tool_pool,
    run_in_tool_pool_async,
    tool_timeout_from_env,
)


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
    # Optional per-tool timeout override in seconds (None = use registry default).
    timeout_seconds: float | None = None
    _cached_schema: dict | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._cached_schema = self._build_schema()

    def _build_schema(self) -> dict:
        """Build OpenAI function-calling schema once from function type hints and signature."""
        hints = get_type_hints(self.func)
        sig = pyinspect.signature(self.func)
        properties = {}
        required = []

        for pname, param in sig.parameters.items():
            if pname == "ctx":
                continue
            ptype = hints.get(pname, str)
            json_type = _python_type_to_json(ptype)
            # The descriptor may live in ``params`` or inline in the signature
            # (``limit: int = ToolParam(..., required=False)``); the explicit
            # ``params`` entry wins.
            tp = self.params.get(pname) or _descriptor_of(param)
            desc = tp.description if tp else ""
            properties[pname] = {"type": json_type, "description": desc}

            if param.default is pyinspect.Parameter.empty:
                if not tp or tp.required:
                    required.append(pname)
            elif isinstance(param.default, ToolParam) and param.default.required:
                # An inline descriptor is the signature default, but the model must still send a value.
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

    def schema(self) -> dict:
        """Return cached OpenAI function-calling schema."""
        if self._cached_schema is None:
            self._cached_schema = self._build_schema()
        return self._cached_schema

    def execute(self, **kwargs) -> Any:
        """Call the underlying function."""
        return self.func(**kwargs)

    def bind_arguments(
        self,
        args: dict[str, Any] | None = None,
        *,
        ctx: ToolContext | None = None,
    ) -> dict[str, Any]:
        """Turn the arguments the LLM sent into the function's keyword arguments.

        Tools declare their parameters inline, ``limit: int = ToolParam("...", required=False,
        default=50)``. The ``ToolParam`` object is the *descriptor*, not a value: when
        the caller omits ``limit`` the real default (``ToolParam.default``, or ``None``
        when unset) is passed instead of the descriptor. A required parameter that is
        missing (absent, ``None`` or blank) raises :class:`MissingArgument` so the
        registry can answer with a plain ``"<name> is required"`` error instead of
        a ``TypeError`` from the call.
        """
        kwargs: dict[str, Any] = dict(args or {})
        for pname, param in pyinspect.signature(self.func).parameters.items():
            if param.kind in (pyinspect.Parameter.VAR_POSITIONAL, pyinspect.Parameter.VAR_KEYWORD):
                continue  # *args / **kwargs: forwarded as-is
            if pname == "ctx":
                # Reserved for the internal ToolContext, never an LLM-supplied argument.
                kwargs[pname] = ctx
                continue
            declared = _descriptor_of(param)
            tp = self.params.get(pname) or declared
            if pname not in kwargs:
                if declared is not None:
                    if declared.required:
                        raise MissingArgument(pname)
                    kwargs[pname] = declared.default
                elif param.default is pyinspect.Parameter.empty:
                    raise MissingArgument(pname)
                continue
            required = tp.required if tp is not None else param.default is pyinspect.Parameter.empty
            if required and _is_blank(kwargs[pname]):
                raise MissingArgument(pname)
        return kwargs


def _descriptor_of(param: pyinspect.Parameter) -> ToolParam | None:
    """The ``ToolParam`` used as a parameter's inline default, if any."""
    default = param.default
    return default if isinstance(default, ToolParam) else None


def _is_blank(value: Any) -> bool:
    """What the LLM sends for an omitted argument: ``None`` or an empty string."""
    return value is None or (isinstance(value, str) and not value.strip())


class MissingArgument(Exception):
    """A required tool parameter was not supplied."""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


def positive_int(value: Any, default: int) -> int:
    """Coerce an LLM-supplied argument to a positive ``int``.

    ``None``, booleans, non-numeric strings and non-positive numbers all yield
    *default*; numeric strings (``"20"``) are accepted. Lets tool bodies apply
    a limit without guarding against ``None`` or a stray ``ToolParam``.
    """
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number <= 0 or number != number:
        return default
    return int(number)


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

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        self._allow_mutating = False
        self._default_timeout: float | None = None
        self._lock = threading.RLock()
        self._version = 0
        self._schemas_cache: dict[bool, list[dict]] = {}

    def set_default_timeout(self, seconds: float | None) -> None:
        """Override the default per-tool timeout in seconds (``None`` / ``<= 0`` resets to env/30s)."""
        with self._lock:
            self._default_timeout = float(seconds) if (seconds is not None and float(seconds) > 0) else None

    def get_default_timeout(self) -> float:
        """Return the active default per-tool timeout in seconds."""
        with self._lock:
            if self._default_timeout is not None and self._default_timeout > 0:
                return self._default_timeout
        return tool_timeout_from_env()

    def effective_timeout(self, tool: ToolDefinition, override: float | None = None) -> float:
        """Resolve the timeout backstop for *tool*: call override > tool override > default."""
        if override is not None and float(override) > 0:
            return float(override)
        if tool.timeout_seconds is not None and tool.timeout_seconds > 0:
            return float(tool.timeout_seconds)
        return self.get_default_timeout()

    def is_call_mutating(self, name: str, args: dict[str, Any] | None = None) -> bool:
        """Report whether a specific tool call has side effects and must run serially."""
        tool = self._tools.get(name)
        if tool is not None and tool.mutating:
            return True
        call_args = args or {}
        if name == "test_endpoint":
            return not is_safe_http_method(call_args.get("method", "GET"))
        if name == "batch_test_endpoints":
            tests = call_args.get("tests")
            if isinstance(tests, list):
                return any(
                    isinstance(entry, dict) and not is_safe_http_method(entry.get("method", "GET"))
                    for entry in tests
                )
        return False

    @property
    def version(self) -> int:
        """Monotonic counter incremented whenever registered tools or visibility change."""
        return self._version

    def _invalidate_cache(self) -> None:
        self._version += 1
        self._schemas_cache.clear()

    def register(self, tool: ToolDefinition):
        tool.schema()  # ensure schema is precomputed at registration time
        with self._lock:
            self._tools[tool.name] = tool
            self._invalidate_cache()

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    # --- mutating-tools gate -------------------------------------------------

    def set_allow_mutating_tools(self, allowed: bool):
        """Toggle mutating tools (mirrors AgentConfig.allow_mutating_tools)."""
        new_allowed = bool(allowed)
        with self._lock:
            if new_allowed != self._allow_mutating:
                self._allow_mutating = new_allowed
                self._invalidate_cache()

    def mutating_tools_allowed(self) -> bool:
        """Report whether mutating tools are currently enabled."""
        return self._allow_mutating

    def mutating_names(self) -> list[str]:
        """Names of every registered mutating tool, sorted by name, regardless of the gate."""
        with self._lock:
            return [name for name in sorted(self._tools) if self._tools[name].mutating]

    def all_schemas(self, *, include_disabled: bool = False) -> list[dict]:
        """Schemas for all tools the LLM may call, sorted by tool name.

        Mutating tools are omitted while they are disabled (``include_disabled``
        lists everything). Results are cached until the registry changes.
        """
        with self._lock:
            cached = self._schemas_cache.get(include_disabled)
            if cached is not None:
                return cached
            allowed = self._allow_mutating
            result = [
                self._tools[name].schema()
                for name in sorted(self._tools)
                if include_disabled or allowed or not self._tools[name].mutating
            ]
            self._schemas_cache[include_disabled] = result
            return result

    def _prepare_execution(
        self,
        name: str,
        args: dict,
        timeout: float | None,
    ) -> tuple[ToolDefinition | None, dict[str, Any] | None, float, dict[str, Any] | None]:
        """Validate tool existence, mutating gate, and required arguments before dispatching."""
        tool = self._tools.get(name)
        if not tool:
            return None, None, 0.0, {"error": f"Unknown tool: {name}"}
        if tool.mutating and not self._allow_mutating:
            return None, None, 0.0, {"error": f"{name} is {ERR_MUTATING_DISABLED}"}
        try:
            kwargs = tool.bind_arguments(args)
        except MissingArgument as missing:
            # Validation error, not an exception: the model can retry with the argument.
            return None, None, 0.0, {"error": f"{missing.name} is required"}
        return tool, kwargs, self.effective_timeout(tool, timeout), None

    def execute(self, name: str, args: dict, *, timeout: float | None = None) -> Any:
        """Execute a registered tool with timeout backstop, bounded workers, and redaction."""
        tool, base_kwargs, effective, early_err = self._prepare_execution(name, args, timeout)
        if early_err is not None or tool is None or base_kwargs is None:
            return early_err

        has_ctx = "ctx" in base_kwargs

        def _invoke(tool_ctx: ToolContext) -> Any:
            call_kwargs = dict(base_kwargs)
            if has_ctx:
                call_kwargs["ctx"] = tool_ctx
            return tool.execute(**call_kwargs)

        try:
            result = run_in_tool_pool(name, _invoke, effective)
            return redact_value(result)
        except (ToolTimeoutError, ToolSaturatedError) as exc:
            return {"error": str(exc)}
        except Exception as e:
            return {"error": redact_string(str(e))}

    async def execute_async(self, name: str, args: dict, *, timeout: float | None = None) -> Any:
        """Execute a registered tool asynchronously without blocking the asyncio event loop."""
        tool, base_kwargs, effective, early_err = self._prepare_execution(name, args, timeout)
        if early_err is not None or tool is None or base_kwargs is None:
            return early_err

        has_ctx = "ctx" in base_kwargs

        def _invoke(tool_ctx: ToolContext) -> Any:
            call_kwargs = dict(base_kwargs)
            if has_ctx:
                call_kwargs["ctx"] = tool_ctx
            return tool.execute(**call_kwargs)

        try:
            result = await run_in_tool_pool_async(name, _invoke, effective)
            return redact_value(result)
        except (ToolTimeoutError, ToolSaturatedError) as exc:
            return {"error": str(exc)}
        except Exception as e:
            return {"error": redact_string(str(e))}

    def names(self) -> list[str]:
        """All registered tool names (read-only and mutating alike), sorted by name."""
        with self._lock:
            return sorted(self._tools)


# Global singleton
registry = ToolRegistry()


def debug_tool(
    name: str,
    description: str,
    params: dict[str, ToolParam] | None = None,
    *,
    mutating: bool = False,
    timeout_seconds: float | None = None,
):
    """Decorate a function to register it as a debug tool.

    Usage:
        @debug_tool("get_memory", "Get memory stats", {"detailed": ToolParam("Include details", required=False)})
        def get_memory(detailed: bool = False) -> dict:
            ...

    Parameters may also be declared inline, in which case the ``ToolParam`` is a
    descriptor rather than the value the function receives::

        def get_recent(limit: int = ToolParam("Max rows", required=False, default=50)) -> dict:
            ...

    When the LLM omits ``limit`` the registry passes ``50`` (``None`` without a
    ``default=``); an omitted required parameter yields ``{"error": "limit is required"}``.

    Pass ``mutating=True`` for tools with side effects (GC, log level, cache
    clears, non-safe HTTP to the host app): they are hidden from the LLM and
    refused with a ``disabled`` error until DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true.

    Pass ``timeout_seconds=...`` to override the registry's default timeout
    backstop for heavy tools (e.g. ``120`` for ``take_heap_snapshot``).
    """

    def decorator(func: Callable) -> Callable:
        tool = ToolDefinition(
            name=name,
            description=description,
            func=func,
            params=params or {},
            mutating=mutating,
            timeout_seconds=timeout_seconds,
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
