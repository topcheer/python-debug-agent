"""Endpoint testing inspector: HTTP requests against the running app.

Test your own app's endpoints from the debug agent:

    test_endpoint(method="GET", path="/api/health")
    batch_test_endpoints(tests=[...])

Uses ``urllib.request`` by default, or ``httpx`` if it is installed.
Route coverage is computed against Flask/Django URL maps.
"""

from __future__ import annotations

import ipaddress
import json
import math
import time
import warnings
from typing import Any
from urllib.parse import urlsplit

from debug_agent.redaction import redact_string, redact_value
from debug_agent.tool_registry import (
    ERR_MUTATING_DISABLED,
    ToolParam,
    debug_tool,
    is_safe_http_method,
    mutating_tools_allowed,
)
from debug_agent.tool_timeout import current_tool_context, remaining_tool_timeout

# ─── Target validation (SSRF guard) ──────────────────────────────────────────

# Non-loopback hosts that test_endpoint / batch_test_endpoints may target.
# Comma-separated, exact host match, case-insensitive. Read on every call so a
# test (or an operator reload) does not have to restart the process.
ALLOWED_HOSTS_ENV = "DEBUG_AGENT_ENDPOINT_ALLOWED_HOSTS"

ERR_TARGET_REJECTED = (
    "endpoint target rejected: only loopback hosts or hosts in "
    + ALLOWED_HOSTS_ENV
    + " are allowed"
)

# Response body read cap (prevents unbounded buffering of huge or streaming
# responses) and timeout/batch bounds (prevents None / <= 0 / runaway waits).
MAX_RESPONSE_BYTES = 1 * 1024 * 1024  # 1 MiB
DEFAULT_TIMEOUT = 10.0
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 10.0
MAX_TIMEOUT = 30.0
MAX_BATCH_TESTS = 20
BATCH_TOTAL_BUDGET_SECONDS = 25.0


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback  # 127.0.0.0/8, ::1
    except ValueError:
        return False


def _allowed_hosts() -> set[str]:
    import os

    raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _validate_target(base_url: str) -> dict[str, Any] | None:
    """Refuse endpoints that are neither http(s) loopback nor explicitly allowed.

    Both ``base_url`` and the final joined URL are caller-supplied (the LLM
    fills them in), so without this check the tool is a server-side request
    forgery primitive against cloud metadata services and internal hosts.
    Returns an error dict to hand back to the caller, or None when acceptable.
    """
    if not isinstance(base_url, str) or any(ord(c) < 0x20 or ord(c) == 0x7F for c in base_url):
        return {"status": None, "error": ERR_TARGET_REJECTED, "url": str(base_url)}
    try:
        parts = urlsplit(base_url)
        scheme = parts.scheme.lower()
        host = parts.hostname
        parts.port  # noqa: B018 - accessed only to raise on a non-numeric port
    except ValueError:  # malformed URL (bad IPv6 literal, non-numeric port, ...)
        return {"status": None, "error": ERR_TARGET_REJECTED, "url": base_url}

    ok = (
        scheme in ("http", "https")
        and host is not None
        and (_is_loopback_host(host) or host.lower() in _allowed_hosts())
    )
    if ok:
        return None
    return {
        "status": None,
        "error": ERR_TARGET_REJECTED,
        "url": base_url,
    }


def _normalize_timeout(timeout: Any) -> float:
    """Normalise caller-supplied timeout to a bounded positive float."""
    if timeout is None or isinstance(timeout, bool):
        return DEFAULT_TIMEOUT
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_TIMEOUT
    return min(value, MAX_TIMEOUT)


def _decode_response_body(raw: bytes, truncated: bool) -> Any:
    if truncated:
        return raw.decode("utf-8", errors="replace") + f"\n... (truncated at {MAX_RESPONSE_BYTES} bytes)"
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return raw.decode("utf-8", errors="replace")


# ─── HTTP backend ──────────────────────────────────────────────────────────────


def _make_request(
    base_url: str,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: Any = None,
    timeout: float | None = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Send an HTTP request and return a normalised response dict."""
    # Guards both backends (httpx and the urllib fallback) and therefore both
    # tools: nothing is sent until both base_url and the final joined URL pass
    # validation.
    rejected = _validate_target(base_url)
    if rejected is not None:
        return rejected

    url = base_url.rstrip("/") + "/" + str(path).lstrip("/")
    rejected = _validate_target(url)
    if rejected is not None:
        return rejected

    effective_timeout = remaining_tool_timeout(_normalize_timeout(timeout))

    # Prefer httpx if available
    try:
        import httpx  # type: ignore

        httpx_timeout = httpx.Timeout(
            timeout=effective_timeout,
            connect=min(CONNECT_TIMEOUT, effective_timeout),
            read=min(READ_TIMEOUT, effective_timeout),
        )
        kwargs: dict[str, Any] = {"timeout": httpx_timeout}
        if body is not None:
            kwargs["json"] = body
        if headers:
            kwargs["headers"] = headers

        start = time.time()
        try:
            with httpx.Client(follow_redirects=False) as client, client.stream(
                method.upper(), url, **kwargs
            ) as resp:
                chunks: list[bytes] = []
                read_bytes = 0
                truncated = False
                for chunk in resp.iter_bytes():
                    remaining = MAX_RESPONSE_BYTES - read_bytes
                    if len(chunk) > remaining:
                        chunks.append(chunk[:remaining])
                        truncated = True
                        break
                    chunks.append(chunk)
                    read_bytes += len(chunk)
                elapsed_ms = round((time.time() - start) * 1000, 2)
                resp_headers = dict(resp.headers)
                resp_status = resp.status_code
                resp_url = str(resp.url)
        except httpx.HTTPError as exc:
            elapsed_ms = round((time.time() - start) * 1000, 2)
            detail = str(exc) or type(exc).__name__
            return {
                "status": None,
                "error": f"HTTP request failed: {detail}",
                "duration_ms": elapsed_ms,
                "url": url,
            }

        raw = b"".join(chunks)
        resp_body = _decode_response_body(raw, truncated)

        return {
            "status": resp_status,
            "headers": redact_value(resp_headers),
            "body": redact_value(resp_body),
            "duration_ms": elapsed_ms,
            "url": redact_string(resp_url),
        }
    except ImportError:
        pass

    # Fallback: urllib.request
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        """httpx does not follow redirects by default; neither do we. Otherwise a
        loopback endpoint could redirect the tool to a non-validated host."""

        def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
            return None

    opener = urllib.request.build_opener(_NoRedirect)

    data = None
    req_headers = dict(headers) if headers else {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    req = urllib.request.Request(url, data=data, method=method.upper(), headers=req_headers)

    start = time.time()
    try:
        with opener.open(req, timeout=min(READ_TIMEOUT, effective_timeout)) as resp:
            elapsed_ms = round((time.time() - start) * 1000, 2)
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            truncated = len(raw) > MAX_RESPONSE_BYTES
            if truncated:
                raw = raw[:MAX_RESPONSE_BYTES]
            resp_headers = dict(resp.headers)
            resp_body = _decode_response_body(raw, truncated)
            return {
                "status": resp.status,
                "headers": redact_value(resp_headers),
                "body": redact_value(resp_body),
                "duration_ms": elapsed_ms,
                "url": redact_string(url),
            }
    except urllib.error.HTTPError as exc:
        elapsed_ms = round((time.time() - start) * 1000, 2)
        try:
            raw = exc.read(MAX_RESPONSE_BYTES + 1)
        except Exception:
            # An HTTPError built without a body has none to read before Python 3.10
            # (3.10 gives it an empty one); the status and headers are still worth returning.
            raw = b""
        truncated = len(raw) > MAX_RESPONSE_BYTES
        if truncated:
            raw = raw[:MAX_RESPONSE_BYTES]
        resp_headers = dict(exc.headers) if exc.headers else {}
        resp_body = _decode_response_body(raw, truncated)
        return {
            "status": exc.code,
            "headers": redact_value(resp_headers),
            "body": redact_value(resp_body),
            "duration_ms": elapsed_ms,
            "url": redact_string(url),
        }
    except urllib.error.URLError as exc:
        elapsed_ms = round((time.time() - start) * 1000, 2)
        return {
            "status": None,
            "error": f"URLError: {exc.reason}",
            "duration_ms": elapsed_ms,
            "url": url,
        }


def _resolve_base_url() -> str:
    """Guess the base URL for the running app."""
    import os
    port = os.environ.get("PORT", "8000")
    host = os.environ.get("HOST", "localhost")
    return os.environ.get("BASE_URL", f"http://{host}:{port}")


# ─── Route discovery ──────────────────────────────────────────────────────────


def _get_registered_routes() -> list[dict[str, Any]]:
    """Collect registered routes from Flask or Django if present."""
    routes: list[dict[str, Any]] = []

    # Flask
    try:
        import flask
        app = None
        try:
            app = flask.current_app._get_current_object()  # type: ignore[attr-defined]
        except Exception:
            pass
        if app is None:
            import sys
            for mod in list(sys.modules.values()):
                if mod is None or mod.__name__.startswith("debug_agent"):
                    continue
                for attr_name in dir(mod):
                    try:
                        with warnings.catch_warnings():  # introspection must not surface library deprecations
                            warnings.simplefilter("ignore")
                            obj = getattr(mod, attr_name)
                        if isinstance(obj, flask.Flask):
                            app = obj
                            break
                    except Exception:
                        continue
                if app:
                    break
        if app is not None:
            for rule in app.url_map.iter_rules():
                routes.append({
                    "rule": str(rule),
                    "endpoint": rule.endpoint,
                    "methods": sorted(rule.methods - {"HEAD", "OPTIONS"}),
                })
            return routes
    except ImportError:
        pass

    # Django
    try:
        from django.urls import get_resolver  # type: ignore

        resolver = get_resolver()
        for pattern in resolver.url_patterns:  # type: ignore[attr-defined]
            routes.append({
                "rule": str(pattern.pattern),
                "endpoint": getattr(pattern, "name", None),
                "methods": ["GET"],
            })
        return routes
    except Exception:
        pass

    return routes


# ─── Tools ────────────────────────────────────────────────────────────────────


@debug_tool(
    "test_endpoint",
    "Send an HTTP request to the running app and return status, headers, body, and duration",
)
def test_endpoint(
    method: str = ToolParam("HTTP method (GET, POST, PUT, DELETE, PATCH). Default GET", required=False, default="GET"),
    path: str = ToolParam("Request path (e.g. '/api/health')"),
    headers: dict | None = None,
    body: Any = None,
    base_url: str | None = None,
    timeout: float = 0.0,
) -> dict:
    url = base_url if base_url is not None else _resolve_base_url()
    to = _normalize_timeout(timeout)
    path = str(path).strip() or "/"
    full_url = f"{url.rstrip('/')}/{path.lstrip('/')}"

    # Non-safe methods change state in the host app: read-only unless opted in.
    method = str(method or "GET").upper()
    if not is_safe_http_method(method) and not mutating_tools_allowed():
        return {
            "status": None,
            "error": f"{method} {path} is {ERR_MUTATING_DISABLED}",
            "url": full_url,
        }

    try:
        return _make_request(url, method, path, headers, body, timeout=to)
    except Exception as exc:
        return {
            "status": None,
            "error": f"{type(exc).__name__}: {exc}",
            "url": full_url,
        }


@debug_tool(
    "batch_test_endpoints",
    "Test multiple endpoints with optional assertions in one call",
)
def batch_test_endpoints(
    tests: list[dict] = ToolParam("List of test dicts: {method, path, headers, body, expect_status, expect_body_contains}"),
    base_url: str | None = None,
) -> dict:
    if not isinstance(tests, list):
        return {
            "error": "tests must be a list of objects with at least a 'path' "
                     "({method, path, headers, body, expect_status, expect_body_contains})",
            "total": 0,
            "passed": 0,
            "failed": 0,
            "results": [],
        }
    url = base_url if base_url is not None else _resolve_base_url()
    allow_unsafe = mutating_tools_allowed()
    capped_tests = tests[:MAX_BATCH_TESTS]
    budget_seconds = remaining_tool_timeout(BATCH_TOTAL_BUDGET_SECONDS)
    deadline = time.monotonic() + budget_seconds
    ctx = current_tool_context()
    results: list[dict[str, Any]] = []
    passed = 0
    failed = 0

    for test in capped_tests:
        if not isinstance(test, dict):
            results.append({
                "method": None,
                "path": None,
                "status": None,
                "duration_ms": None,
                "passed": False,
                "assertions": None,
                "error": "test entry must be an object with at least a 'path'",
            })
            failed += 1
            continue
        method = str(test.get("method") or "GET")
        path = str(test.get("path") or "/")
        headers = test.get("headers")
        body = test.get("body")
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (ctx is not None and ctx.is_cancelled()):
            results.append({
                "method": method,
                "path": path,
                "status": None,
                "duration_ms": None,
                "passed": False,
                "assertions": None,
                "error": f"batch budget exceeded ({BATCH_TOTAL_BUDGET_SECONDS:g}s)",
            })
            failed += 1
            continue
        timeout = min(_normalize_timeout(test.get("timeout", DEFAULT_TIMEOUT)), remaining)

        # Non-safe methods change state in the host app: read-only unless opted
        # in. Only this entry is refused; the remaining entries continue.
        if not is_safe_http_method(method) and not allow_unsafe:
            results.append({
                "method": method,
                "path": path,
                "status": None,
                "duration_ms": None,
                "passed": False,
                "assertions": None,
                "error": f"{method.upper()} {path} is {ERR_MUTATING_DISABLED}",
            })
            failed += 1
            continue

        resp = _make_request(url, method, path, headers, body, timeout=timeout)

        # Assertions
        assertions: list[dict[str, Any]] = []
        all_passed = resp.get("error") is None  # a request that failed cannot pass

        expected_status = test.get("expect_status")
        if expected_status is not None:
            ok = resp.get("status") == expected_status
            assertions.append({
                "type": "status",
                "expected": expected_status,
                "actual": resp.get("status"),
                "passed": ok,
            })
            all_passed = all_passed and ok

        expected_contains = test.get("expect_body_contains")
        if expected_contains is not None:
            resp_body = resp.get("body")
            body_str = json.dumps(resp_body) if not isinstance(resp_body, str) else resp_body
            ok = expected_contains in body_str
            assertions.append({
                "type": "body_contains",
                "expected": expected_contains,
                "passed": ok,
            })
            all_passed = all_passed and ok

        expected_header = test.get("expect_header")
        if expected_header:
            header_name, header_value = expected_header
            actual = resp.get("headers", {}).get(header_name)
            ok = actual == header_value
            assertions.append({
                "type": "header",
                "header": header_name,
                "expected": header_value,
                "actual": actual,
                "passed": ok,
            })
            all_passed = all_passed and ok

        max_duration = test.get("max_duration_ms")
        if max_duration is not None:
            actual_dur = resp.get("duration_ms")
            ok = actual_dur is not None and actual_dur <= max_duration
            assertions.append({
                "type": "max_duration",
                "expected": f"<= {max_duration}ms",
                "actual": f"{actual_dur}ms",
                "passed": ok,
            })
            all_passed = all_passed and ok

        if all_passed:
            passed += 1
        else:
            failed += 1

        results.append({
            "method": method,
            "path": path,
            "status": resp.get("status"),
            "duration_ms": resp.get("duration_ms"),
            "passed": all_passed,
            "assertions": assertions if assertions else None,
            "error": resp.get("error"),
        })

    return {
        "total": len(capped_tests),
        "passed": passed,
        "failed": failed,
        "results": results,
    }


@debug_tool(
    "get_endpoint_coverage",
    "Compare registered Flask/Django routes against tested endpoints",
)
def get_endpoint_coverage(
    tested_paths: list | None = None,
) -> dict:
    routes = _get_registered_routes()

    if not routes:
        return {
            "total_routes": 0,
            "message": (
                "No Flask/Django app routes detected. "
                "Ensure the app is loaded and Flask/Django is installed."
            ),
        }

    tested = set(tested_paths or [])

    route_details: list[dict[str, Any]] = []
    covered = 0
    uncovered = 0

    for route in routes:
        rule = route["rule"]
        # Normalise: static rules match directly; parameterised rules
        # (e.g. /api/orders/<int:oid>) are marked as covered if a prefix
        # was tested.
        is_tested = False
        for tp in tested:
            if tp == rule:
                is_tested = True
                break
            # Prefix match for parameterised routes
            base_rule = rule.split("<")[0].rstrip("/")
            if tp.startswith(base_rule) and base_rule:
                is_tested = True
                break

        if is_tested:
            covered += 1
        else:
            uncovered += 1

        route_details.append({
            "rule": rule,
            "endpoint": route.get("endpoint"),
            "methods": route.get("methods", []),
            "tested": is_tested,
        })

    coverage_pct = round(covered / len(routes) * 100, 1) if routes else 0.0

    return {
        "total_routes": len(routes),
        "covered_routes": covered,
        "uncovered_routes": uncovered,
        "coverage_pct": coverage_pct,
        "tested_paths_provided": sorted(tested),
        "routes": route_details,
    }
