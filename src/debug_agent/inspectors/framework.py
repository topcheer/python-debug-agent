"""Framework inspector: routes, middleware, dependency injection."""

from __future__ import annotations

import sys
import warnings
from typing import Any

from debug_agent.redaction import REDACTED, is_sensitive_key, redact_string, redact_value
from debug_agent.tool_registry import debug_tool, ToolParam


def _find_app():
    """Find the main web framework app instance."""
    # Try FastAPI / Starlette
    try:
        import fastapi
        for obj in _walk_module_objects():
            if _is_instance(obj, fastapi.FastAPI):
                return ("fastapi", obj)
    except ImportError:
        pass

    # Try Flask
    try:
        import flask
        for obj in _walk_module_objects():
            if _is_instance(obj, flask.Flask):
                return ("flask", obj)
    except ImportError:
        pass

    return (None, None)


def _is_instance(obj: Any, cls: type) -> bool:
    """``isinstance`` that tolerates exotic module attributes.

    A lazy proxy can raise on any attribute access, including the ``__class__``
    lookup ``isinstance`` performs: Django's unconfigured ``LazySettings`` raises
    ``ImproperlyConfigured`` there. Such an object is not an app, so skip it
    instead of letting the raw exception text become the tool's result.
    """
    try:
        return isinstance(obj, cls)
    except Exception:
        return False


def _walk_module_objects():
    """Walk loaded modules looking for app instances."""
    seen = set()
    for mod in list(sys.modules.values()):
        if mod is None or mod.__name__.startswith("debug_agent"):
            continue
        for attr_name in dir(mod):
            if attr_name.startswith("_"):
                continue
            try:
                with warnings.catch_warnings():  # introspection must not surface library deprecations
                    warnings.simplefilter("ignore")
                    obj = getattr(mod, attr_name)
                if id(obj) not in seen:
                    seen.add(id(obj))
                    yield obj
            except Exception:
                continue


@debug_tool("get_routes", "List all registered web routes/endpoints with methods and paths")
def get_routes() -> dict:
    ftype, app = _find_app()
    if not app:
        return {"error": "No supported web framework app found"}

    routes = []
    if ftype == "fastapi":
        for route in app.routes:
            if hasattr(route, "methods") and hasattr(route, "path"):
                routes.append({
                    "path": route.path,
                    "methods": list(route.methods or set()),
                    "name": getattr(route, "name", ""),
                    "endpoint": getattr(route, "endpoint", "").__name__ if hasattr(getattr(route, "endpoint", ""), "__name__") else "",
                })
    elif ftype == "flask":
        for rule in app.url_map.iter_rules():
            routes.append({
                "path": str(rule),
                "methods": sorted(rule.methods - {"HEAD", "OPTIONS"}),
                "endpoint": rule.endpoint,
            })

    return {"framework": ftype, "route_count": len(routes), "routes": routes}


def _format_middleware_entry(entry: Any) -> str:
    """Format a Starlette/FastAPI Middleware entry without exposing secret kwargs."""
    cls = getattr(entry, "cls", None)
    kwargs = getattr(entry, "kwargs", None)
    if kwargs is None:
        kwargs = getattr(entry, "options", None)
    args = getattr(entry, "args", ())
    if cls is not None and isinstance(kwargs, dict):
        cls_name = getattr(cls, "__name__", str(cls))
        parts: list[str] = [cls_name]
        for arg in args or ():
            parts.append(repr(redact_value(arg)))
        for k, v in redact_value(kwargs).items():
            parts.append(f"{k}={v!r}")
        return redact_string(f"Middleware({', '.join(parts)})")
    return redact_string(str(entry))


@debug_tool("get_middleware", "List registered middleware (FastAPI/Starlette/FastAPI)")
def get_middleware() -> dict:
    ftype, app = _find_app()
    if not app:
        return {"error": "No supported web framework app found"}

    middlewares = []
    if ftype == "fastapi":
        try:
            mw_stack = app.user_middleware
            middlewares = [_format_middleware_entry(m) for m in mw_stack]
        except Exception:
            pass
    elif ftype == "flask":
        middlewares = []  # Flask doesn't have middleware in the same way

    return {"framework": ftype, "middlewares": middlewares}


@debug_tool("get_installed_packages", "List installed Python packages")
def get_installed_packages(prefix: str = ToolParam("Filter by prefix (empty = all)", required=False, default="")) -> dict:
    prefix = str(prefix or "").lower()
    try:
        import pkg_resources
        pkgs = sorted(
            [(p.project_name, p.version) for p in pkg_resources.working_set],
            key=lambda x: x[0].lower(),
        )
        if prefix:
            pkgs = [(n, v) for n, v in pkgs if n.lower().startswith(prefix)]
        return {"total": len(pkgs), "packages": [{"name": n, "version": v} for n, v in pkgs]}
    except ImportError:
        from importlib.metadata import distributions
        pkgs = sorted(
            [(d.metadata["Name"], d.version) for d in distributions()],
            key=lambda x: x[0].lower(),
        )
        if prefix:
            pkgs = [(n, v) for n, v in pkgs if n.lower().startswith(prefix.lower())]
        return {"total": len(pkgs), "packages": [{"name": n, "version": v} for n, v in pkgs]}


@debug_tool("get_environment_variables", "List environment variables (filtered)")
def get_environment_variables(prefix: str = ToolParam("Filter by prefix (e.g. 'PATH')", required=False, default="")) -> dict:
    import os
    env = dict(os.environ)
    prefix = str(prefix or "").upper()
    if prefix:
        env = {k: v for k, v in env.items() if k.upper().startswith(prefix)}
    # Mask potential secrets using the unified M3 contract
    masked = {}
    for k, v in env.items():
        if is_sensitive_key(k):
            masked[k] = REDACTED
        else:
            masked[k] = redact_string(v)
    return {"variables": masked, "count": len(masked)}
