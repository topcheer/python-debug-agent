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


_ROUTE_FRAMEWORKS = ("fastapi", "flask", "starlette")  # the frameworks this port lists routes of


def _find_apps(framework: str | None = None) -> list[tuple[str, Any]]:
    """Every web application whose routes this port can list: ``(framework, app)`` pairs.

    Applications registered with ``register_fastapi_app`` come first, then the ones
    found as attributes of loaded modules. One application is listed once.
    """
    apps: dict[int, tuple[str, Any]] = {}
    wanted = set(_ROUTE_FRAMEWORKS) if not framework else {framework}

    def add(ftype: str, app: Any) -> None:
        if app is not None and ftype in wanted and id(app) not in apps:
            apps[id(app)] = (ftype, app)

    if wanted & {"fastapi", "starlette"}:
        try:
            from debug_agent.inspectors.fastapi_ext import _registered_apps

            for app in list(_registered_apps.values()):
                add("fastapi" if _is_instance(app, _fastapi_class()) else "starlette", app)
        except Exception:
            pass

    classes: list[tuple[str, type]] = []
    for ftype, cls in (("fastapi", _fastapi_class()), ("starlette", _starlette_class()), ("flask", _flask_class())):
        if cls is not None and ftype in wanted:
            classes.append((ftype, cls))
    for obj in _walk_module_objects():  # FastAPI is a Starlette: it is recognised first
        for ftype, cls in classes:
            if _is_instance(obj, cls):
                add(ftype, obj)
                break
    return list(apps.values())


def _fastapi_class() -> type | None:
    try:
        import fastapi
        return fastapi.FastAPI
    except ImportError:
        return None


def _starlette_class() -> type | None:
    try:
        from starlette.applications import Starlette
        return Starlette
    except ImportError:
        return None


def _flask_class() -> type | None:
    try:
        import flask
        return flask.Flask
    except ImportError:
        return None


def _routes_of(ftype: str, app: Any) -> list[dict[str, Any]]:
    """The routes of one application under the contract of get_routes (M8)."""
    routes: list[dict[str, Any]] = []
    if ftype in ("fastapi", "starlette"):
        for route in getattr(app, "routes", []):
            if not (hasattr(route, "methods") and hasattr(route, "path")):
                continue  # a mount or a web socket endpoint: no methods to report
            endpoint = getattr(route, "endpoint", None)
            endpoint_name = getattr(endpoint, "__name__", "") if endpoint is not None else ""
            routes.append({
                "framework": ftype,
                "path": route.path,
                "methods": sorted({str(m).upper() for m in (route.methods or set())}),
                "name": getattr(route, "name", None) or endpoint_name or None,
                "endpoint": endpoint_name,  # the key the tool had before M8
            })
    elif ftype == "flask":
        for rule in app.url_map.iter_rules():
            routes.append({
                "framework": "flask",
                "path": str(rule),
                "methods": sorted(str(m).upper() for m in rule.methods - {"HEAD", "OPTIONS"}),
                "name": rule.endpoint,
                "endpoint": rule.endpoint,  # the key the tool had before M8
            })
    return routes


@debug_tool(
    "get_routes",
    "Every route the application registered, across frameworks: path, methods and handler name",
    {"framework": ToolParam("Only this framework (fastapi, flask, starlette). Omitted: every one.", required=False)},
)
def get_routes(framework: str | None = None) -> dict:
    wanted = str(framework).lower() if framework else None
    if wanted is not None and wanted not in _ROUTE_FRAMEWORKS:
        routes: list[dict[str, Any]] = []
        message = f"Unknown framework '{framework}'. This port lists the routes of: {', '.join(_ROUTE_FRAMEWORKS)}."
    else:
        routes = [route for ftype, app in _find_apps(wanted) for route in _routes_of(ftype, app)]
        if routes:
            message = None
        elif wanted:
            message = (
                f"No {wanted} application with routes was found. Register a FastAPI app with "
                "register_fastapi_app(name, app), or load the module that holds the application."
            )
        else:
            message = (
                "No web application was found. Register a FastAPI app with register_fastapi_app(name, app), "
                "or load the module that holds the application (a module-level `app`)."
            )

    frameworks = sorted({route["framework"] for route in routes})
    return {
        "framework": frameworks[0] if len(frameworks) == 1 else None,
        "route_count": len(routes),
        "routes": routes,
        "message": message,
    }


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
