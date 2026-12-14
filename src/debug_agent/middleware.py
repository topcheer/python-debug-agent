"""Framework integration: FastAPI, Starlette, Flask, Django middleware.

SSE events (Spring-aligned):
    content, tool_start, tool_result, done, error, context_compressed

Endpoints:
    GET  /agent           — Chat UI
    POST /agent/api/chat  — SSE streaming chat
    POST /agent/api/clear — Clear conversation
    GET  /agent/api/health — Health check
    GET  /agent/api/tools — List available tools

Production hardening (all driven by AgentConfig, same semantics as go-debug-agent):
    - runtime_toggle       -> set_enabled() / a switch file can close the gate while the
                             process runs; closed = every request answers 404, before
                             CORS, auth, rate limiting and body limits.
    - enabled=false       -> nothing is mounted; every agent route answers 404.
    - api_key set         -> the UI and /api/* require the key (Bearer /
                             X-API-Key / ?api_key=), otherwise 401. With a key
                             set, CORS is same-origin only unless cors_origin
                             names an explicit origin.
    - max_body_bytes      -> oversized POST bodies answer 413; malformed JSON 400.
    - rate_limit_per_minute -> POST /api/chat is limited per client IP (429).

Every mount variant shares the helpers below (RequestGuard), so the guard is
applied identically regardless of the framework.

Note: this module deliberately has no ``from __future__ import annotations``.
FastAPI resolves parameter annotations to recognise ``Request``; with PEP 563
the string annotation cannot see the locally imported class and the parameter
degrades to a query parameter (422). ``Optional[...]`` keeps Python 3.9 support.
"""

import asyncio
import hmac
import json
import logging
import queue
import select
import socket
import ssl
import threading
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Generator, Mapping, Optional, Sequence

from debug_agent.client_ip import (
    IPNetwork,
    parse_trusted_proxies,
    resolve_client_ip,
)
from debug_agent.config import AgentConfig
from debug_agent.engine import (
    ChatCallback,
    DebugEngine,
    _reset_request_cancel_event,
    _set_request_cancel_event,
)
from debug_agent.runtime_switch import is_enabled, set_enabled  # noqa: F401 - set_enabled re-exported
from debug_agent.web.chat_page import render as render_chat_page

_logger = logging.getLogger(__name__)

# ==================== Hardening helpers (framework-agnostic) ====================

RATE_LIMIT_WINDOW_SECONDS = 60
# Bound memory: the per-IP table is reset once an attacker sprays this many sources.
RATE_LIMIT_TABLE_CAP = 10000
_READ_CHUNK_BYTES = 65536
# SSE comment heartbeat interval while generating (C1.5).
HEARTBEAT_INTERVAL_SECONDS = 15.0
# Cadence for polling client disconnect while waiting on a silent model or tool (C1.4).
_DISCONNECT_POLL_INTERVAL_SECONDS = 0.05


class HttpError(Exception):
    """Error response raised by the hardening guards.

    Each framework adapter converts it into its own response type, so the guard
    logic itself never depends on a web framework.
    """

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message

    @property
    def payload(self) -> dict[str, str]:
        return {"error": self.message}


def _header(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive header lookup that also works with plain dicts."""
    value = headers.get(name)
    if value is None:
        lowered = name.lower()
        for key, candidate in headers.items():
            if key.lower() == lowered:
                return candidate or ""
    return value or ""


def extract_api_key(headers: Mapping[str, str], query: Mapping[str, str]) -> str:
    """Return the key the request presents, if any.

    Order: ``X-API-Key``, then ``Authorization: Bearer <key>``, then the
    ``api_key`` query parameter (the UI is opened as /agent?api_key=...).
    """
    presented = _header(headers, "X-API-Key")
    if not presented:
        auth = _header(headers, "Authorization")
        if auth.startswith("Bearer "):
            presented = auth[len("Bearer "):].strip()
    if not presented:
        presented = query.get("api_key") or ""
    return presented if isinstance(presented, str) else ""


def is_authorized(presented: str, api_key: str) -> bool:
    """Constant-time comparison of the presented key with the configured one.

    An empty configured key disables auth entirely (development mode).
    """
    if not api_key:
        return True
    if not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), api_key.encode("utf-8"))


def cors_headers(config: AgentConfig) -> dict[str, str]:
    """CORS headers for the configured policy.

    With auth enabled and the default wildcard origin no CORS headers are
    emitted (same-origin only), because a wildcard origin must never be
    combined with a bearer-protected endpoint. An explicit non-"*" origin is
    echoed together with ``Vary: Origin``.
    """
    origin = config.cors_origin or "*"
    if config.api_key and origin == "*":
        return {}
    headers = {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Authorization, X-API-Key",
    }
    if origin != "*":
        headers["Vary"] = "Origin"
    return headers


def client_ip(
    forwarded_for: Optional[str],
    remote_addr: Optional[str],
    trusted_proxies: Sequence[IPNetwork] = (),
) -> str:
    """Resolve client IP from *forwarded_for* and *remote_addr* via :func:`resolve_client_ip`."""
    headers = {"X-Forwarded-For": forwarded_for} if forwarded_for else None
    return resolve_client_ip(remote_addr, headers, trusted_proxies)


def _content_length(value: Any) -> Optional[int]:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _check_content_length(value: Any, max_bytes: int) -> None:
    """Reject a body up front when Content-Length already exceeds the limit."""
    length = _content_length(value)
    if max_bytes > 0 and length is not None and length > max_bytes:
        raise HttpError(413, "request body too large")


def read_limited(read: Callable[[int], bytes], max_bytes: int) -> bytes:
    """Read a synchronous body stream (``read(n)``) up to the limit; 413 beyond it."""
    chunks: list[bytes] = []
    total = 0
    while True:
        wanted = _READ_CHUNK_BYTES if max_bytes <= 0 else min(_READ_CHUNK_BYTES, max_bytes + 1 - total)
        chunk = read(wanted)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if max_bytes > 0 and total > max_bytes:
            raise HttpError(413, "request body too large")
    return b"".join(chunks)


async def read_limited_async(chunks: AsyncIterator[bytes], max_bytes: int) -> bytes:
    """Read an async body stream up to the limit; 413 beyond it."""
    parts: list[bytes] = []
    total = 0
    async for chunk in chunks:
        total += len(chunk)
        if max_bytes > 0 and total > max_bytes:
            raise HttpError(413, "request body too large")
        parts.append(chunk)
    return b"".join(parts)


def parse_json_object(raw: bytes) -> dict:
    """Decode a JSON object; anything else (incl. an empty body) is a 400."""
    try:
        body = json.loads(raw)
    except ValueError:
        raise HttpError(400, "invalid JSON body") from None
    if not isinstance(body, dict):
        raise HttpError(400, "invalid JSON body")
    return body


class RateLimiter:
    """Fixed-window per-IP limiter (requests per minute)."""

    def __init__(self, per_minute: int):
        self.limit = per_minute
        self._lock = threading.Lock()
        self._hits: dict[str, list[Any]] = {}  # ip -> [window_start, count]

    def allow(self, ip: str) -> bool:
        if self.limit <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > RATE_LIMIT_TABLE_CAP:
                self._hits = {}
            window = self._hits.get(ip)
            if window is None or now - window[0] >= RATE_LIMIT_WINDOW_SECONDS:
                self._hits[ip] = [now, 1]
                return True
            window[1] += 1
            return window[1] <= self.limit


class RequestGuard:
    """Framework-agnostic request hardening shared by every mount variant.

    The runtime gate comes first in every mount helper (before this guard's
    checks): a switched-off agent answers the framework's not-found response.

    Check order mirrors go-debug-agent: OPTIONS preflight (204, never needs
    auth) -> auth -> route; for the chat route: rate limit -> body limit and
    parse -> engine.
    """

    def __init__(self, config: AgentConfig):
        self.config = config
        self.cors = cors_headers(config)
        self.limiter = RateLimiter(config.rate_limit_per_minute)
        self.trusted_proxies = parse_trusted_proxies(config.trusted_proxies)

    def is_preflight(self, method: str) -> bool:
        return method.upper() == "OPTIONS"

    def check_auth(self, headers: Mapping[str, str], query: Mapping[str, str]) -> None:
        """Raise 401 unless the request carries the configured key (no-op when none is set)."""
        if not is_authorized(extract_api_key(headers, query), self.config.api_key):
            raise HttpError(401, "unauthorized")

    def client_ip(self, headers: Mapping[str, str], remote_addr: Optional[str]) -> str:
        """Resolve the client IP using this guard's pre-parsed trusted proxy list."""
        return resolve_client_ip(remote_addr, headers, self.trusted_proxies)

    def check_rate_limit(self, headers: Mapping[str, str], remote_addr: Optional[str]) -> None:
        """Raise 429 when the client IP exhausted its per-minute chat budget."""
        ip = self.client_ip(headers, remote_addr)
        if not self.limiter.allow(ip):
            raise HttpError(429, "rate limit exceeded, retry later")

    def decode_json_sync(self, read: Callable[[int], bytes], content_length: Any) -> dict:
        """Read + parse a synchronous JSON body with the configured size limit."""
        max_bytes = self.config.max_body_bytes
        _check_content_length(content_length, max_bytes)
        return parse_json_object(read_limited(read, max_bytes))

    async def decode_json_async(self, chunks: AsyncIterator[bytes], content_length: Any) -> dict:
        """Read + parse an async JSON body with the configured size limit."""
        max_bytes = self.config.max_body_bytes
        _check_content_length(content_length, max_bytes)
        return parse_json_object(await read_limited_async(chunks, max_bytes))


def _extract_wsgi_socket(environ: Mapping[str, Any]) -> Optional[socket.socket]:
    """Return the underlying client socket from a WSGI environ, if exposed."""
    for key in ("werkzeug.socket", "gunicorn.socket"):
        sock = environ.get(key)
        if isinstance(sock, socket.socket):
            return sock
    raw_input = environ.get("wsgi.input")
    for attr in ("_sock", "raw"):
        obj = getattr(raw_input, attr, None)
        if isinstance(obj, socket.socket):
            return obj
        if obj is not None:
            inner = getattr(obj, "_sock", None)
            if isinstance(inner, socket.socket):
                return inner
    return None


def _is_socket_disconnected(sock: socket.socket) -> bool:
    """Non-blocking check for whether the peer has closed a plain TCP socket (C1.4)."""
    if isinstance(sock, ssl.SSLSocket):
        return False
    try:
        if sock.fileno() < 0:
            return True
        readable, _, exceptional = select.select([sock], [], [sock], 0)
        if exceptional:
            return True
        if readable:
            # Peek 1 byte without consuming; b"" signals EOF (peer closed).
            return sock.recv(1, socket.MSG_PEEK) == b""
    except (BlockingIOError, InterruptedError, ValueError):
        return False
    except OSError:
        return True
    return False


def _wsgi_disconnect_checker(environ: Mapping[str, Any]) -> Optional[Callable[[], bool]]:
    """Build a synchronous disconnect poller for WSGI servers (Flask/Werkzeug, Gunicorn, Django)."""
    sock = _extract_wsgi_socket(environ)
    if sock is None:
        return None
    return lambda: _is_socket_disconnected(sock)


def _asgi_disconnect_checker(request: Any) -> Optional[Callable[[], Awaitable[bool]]]:
    """Build an async disconnect poller for Starlette/FastAPI requests (C1.4).

    For ASGI < 2.4, Starlette's StreamingResponse runs its own concurrent
    ``listen_for_disconnect(receive)`` task that cancels ``astream()`` on
    ``http.disconnect`` (hitting ``astream()``'s ``finally`` immediately); polling
    ``request.is_disconnected()`` there would race on ``receive()``. For ASGI >= 2.4
    Starlette omits that listener, so polling ``request.is_disconnected()`` catches
    silent disconnects directly.
    """
    scope = getattr(request, "scope", None) or {}
    raw_ver = str((scope.get("asgi") or {}).get("spec_version", "2.0"))
    try:
        version = tuple(int(part) for part in raw_ver.split("."))
    except ValueError:
        version = (2, 0)
    if version >= (2, 4):
        return request.is_disconnected
    return None


def start_engine_thread(engine: DebugEngine, message: str, session_id: str, cb: "StreamingSseCallback"):
    """Run the engine on a worker thread, streaming into ``cb``'s queue."""

    def run_engine():
        token = _set_request_cancel_event(cb.cancel_event)
        try:
            engine.chat(message, session_id, cb)
        except Exception as e:  # noqa: BLE001 - surfaced to the client as an SSE error event
            if not cb.cancel_event.is_set():
                _logger.error("Engine error: %s", e)
                cb.on_error(str(e))
        finally:
            _reset_request_cancel_event(token)
            cb.finish()

    threading.Thread(target=run_engine, daemon=True).start()


# ==================== CORS Helper (legacy alias) ====================

# Default CORS headers for an agent without auth configured. Prefer
# ``cors_headers(config)`` — with an API key set the policy changes.
CORS_HEADERS = cors_headers(AgentConfig())


# ==================== Real-time SSE Callback ====================

class StreamingSseCallback(ChatCallback):
    """Bridges engine callbacks to a thread-safe queue for real-time SSE streaming.

    Owns one per-request ``cancel_event`` (C1.4), emits ``: ping`` SSE comment
    heartbeats every ``HEARTBEAT_INTERVAL_SECONDS`` while generating (C1.5), and
    sets ``cancel_event`` on generator close/abort, failed writes, or disconnect
    polling.
    """

    _SENTINEL = object()

    def __init__(
        self,
        cancel_event: Optional[threading.Event] = None,
        heartbeat_interval: Optional[float] = None,
    ):
        self._queue: queue.Queue = queue.Queue()
        self.cancel_event: threading.Event = cancel_event if cancel_event is not None else threading.Event()
        self._heartbeat_interval = heartbeat_interval
        self._finish_lock = threading.Lock()
        self._finished = False

    def cancel(self) -> None:
        """Mark the request cancelled and wake any blocked SSE stream reader."""
        self.cancel_event.set()
        self.finish()

    def finish(self) -> None:
        """Idempotently enqueue the end-of-stream sentinel."""
        with self._finish_lock:
            if self._finished:
                return
            self._finished = True
        self._queue.put(self._SENTINEL)

    def on_content(self, chunk: str):
        if self.cancel_event.is_set():
            return
        self._queue.put(("content", json.dumps(chunk)))

    def on_tool_start(self, tool_name: str, args: str):
        if self.cancel_event.is_set():
            return
        self._queue.put(("tool_start", tool_name))

    def on_tool_result(self, tool_name: str, result: str):
        if self.cancel_event.is_set():
            return
        self._queue.put(("tool_result", f"{tool_name}: {result}"))

    def on_complete(self):
        if not self.cancel_event.is_set():
            self._queue.put(("done", ""))
        self.finish()

    def on_error(self, message: str):
        if not self.cancel_event.is_set():
            self._queue.put(("error", message))
        self.finish()

    def on_context_compressed(self, original_tokens: int, compressed_tokens: int, removed_rounds: int):
        if self.cancel_event.is_set():
            return
        info = json.dumps({"originalTokens": original_tokens, "compressedTokens": compressed_tokens, "removedRounds": removed_rounds})
        self._queue.put(("context_compressed", info))

    def _effective_heartbeat(self) -> float:
        interval = self._heartbeat_interval if self._heartbeat_interval is not None else HEARTBEAT_INTERVAL_SECONDS
        return float(interval)

    def stream(
        self,
        is_disconnected: Optional[Callable[[], bool]] = None,
    ) -> Generator[str, None, None]:
        """Generator that yields SSE lines in real-time, with 15s heartbeats and disconnect detection."""
        heartbeat = self._effective_heartbeat()
        now = time.monotonic()
        deadline = now + 300.0
        next_heartbeat = now + heartbeat if heartbeat > 0 else float("inf")
        completed = False
        try:
            while True:
                if self.cancel_event.is_set():
                    break
                if is_disconnected is not None and is_disconnected():
                    self.cancel()
                    break
                now = time.monotonic()
                if now >= deadline:
                    raise queue.Empty()
                if now >= next_heartbeat:
                    next_heartbeat = now + heartbeat
                    yield ": ping\n\n"
                    continue
                wait = min(deadline - now, next_heartbeat - now)
                if is_disconnected is not None:
                    wait = min(wait, _DISCONNECT_POLL_INTERVAL_SECONDS)
                try:
                    item = self._queue.get(timeout=max(0.001, wait))
                except queue.Empty:
                    continue
                if item is self._SENTINEL:
                    completed = not self.cancel_event.is_set()
                    break
                if is_disconnected is not None and is_disconnected():
                    self.cancel()
                    break
                deadline = time.monotonic() + 300.0
                event_type, data = item
                yield f"event: {event_type}\ndata: {data}\n\n"
        finally:
            if not completed:
                self.cancel()

    async def astream(
        self,
        is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
    ) -> AsyncIterator[str]:
        """Async generator for ASGI mounts (FastAPI/Starlette) with 15s heartbeats and disconnect detection."""
        loop = asyncio.get_running_loop()
        heartbeat = self._effective_heartbeat()
        now = time.monotonic()
        deadline = now + 300.0
        next_heartbeat = now + heartbeat if heartbeat > 0 else float("inf")
        completed = False
        try:
            while True:
                if self.cancel_event.is_set():
                    break
                if is_disconnected is not None and await is_disconnected():
                    self.cancel()
                    break
                now = time.monotonic()
                if now >= deadline:
                    raise queue.Empty()
                if now >= next_heartbeat:
                    next_heartbeat = now + heartbeat
                    yield ": ping\n\n"
                    continue
                wait = min(deadline - now, next_heartbeat - now, 0.25)
                if is_disconnected is not None:
                    wait = min(wait, _DISCONNECT_POLL_INTERVAL_SECONDS)
                try:
                    item = await loop.run_in_executor(None, self._queue.get, True, max(0.001, wait))
                except queue.Empty:
                    continue
                if item is self._SENTINEL:
                    completed = not self.cancel_event.is_set()
                    break
                if is_disconnected is not None and await is_disconnected():
                    self.cancel()
                    break
                deadline = time.monotonic() + 300.0
                event_type, data = item
                yield f"event: {event_type}\ndata: {data}\n\n"
        finally:
            if not completed:
                self.cancel()


# ==================== FastAPI ====================

def create_fastapi_router(config: Optional[AgentConfig] = None):
    """Create a FastAPI APIRouter with all debug agent endpoints.

    When ``config.enabled`` is false an empty router is returned, so no agent
    route is mounted and the host application answers 404 for all of them.
    """
    from fastapi import APIRouter, Request
    from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

    cfg = config or AgentConfig.from_env()
    if not cfg.enabled:
        return APIRouter()

    from debug_agent import inspectors  # noqa: F401
    engine = DebugEngine(cfg)
    guard = RequestGuard(cfg)
    cors = guard.cors

    def denied(request: Request):
        """Closed-gate 404 / preflight (204) / auth (401) response, or None to proceed.

        Called first by every view: FastAPI does not short-circuit on a Response
        returned from a router-level dependency (it only merges its headers), so
        the guard must be applied explicitly.
        """
        # The runtime gate comes first: a switched-off agent answers the plain
        # framework 404 - no CORS headers, no auth challenge.
        if not is_enabled():
            return Response(status_code=404)
        # Preflight never requires auth: browsers send no custom headers here.
        if guard.is_preflight(request.method):
            return Response(status_code=204, headers=cors)
        if not is_authorized(extract_api_key(request.headers, request.query_params), cfg.api_key):
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers=cors)
        return None

    router = APIRouter(prefix=cfg.base_path, tags=["Debug Agent"])

    # OPTIONS routes so preflights reach the guard (Starlette answers 405 on
    # an unrouted method before any view runs).
    @router.options("")
    @router.options("/")
    @router.options("/{path:path}")
    async def cors_preflight(request: Request):
        return denied(request) or Response(status_code=204, headers=cors)

    @router.get("", response_class=HTMLResponse)
    async def chat_page(request: Request):
        return denied(request) or HTMLResponse(render_chat_page(cfg.base_path), headers=cors)

    @router.get("/")
    async def chat_page_slash(request: Request):
        return denied(request) or HTMLResponse(render_chat_page(cfg.base_path), headers=cors)

    # HttpError is handled inline (not via a decorator): FastAPI inspects the view
    # signature and a wrapped function would lose the ``Request`` annotation.
    @router.post("/api/chat")
    async def chat(request: Request):
        early = denied(request)
        if early is not None:
            return early
        try:
            guard.check_rate_limit(request.headers, request.client.host if request.client else None)
            body = await guard.decode_json_async(request.stream(), request.headers.get("content-length"))
        except HttpError as err:
            return JSONResponse(err.payload, status_code=err.status, headers=cors)

        message = body.get("message", "")
        session_id = body.get("sessionId") or f"session-{time.time_ns()}"

        cb = StreamingSseCallback()
        disconnect = _asgi_disconnect_checker(request)
        start_engine_thread(engine, message, session_id, cb)
        return StreamingResponse(cb.astream(is_disconnected=disconnect), media_type="text/event-stream", headers=cors)

    @router.post("/api/clear")
    async def clear_conversation(request: Request):
        early = denied(request)
        if early is not None:
            return early
        try:
            body = await guard.decode_json_async(request.stream(), request.headers.get("content-length"))
        except HttpError as err:
            return JSONResponse(err.payload, status_code=err.status, headers=cors)
        session_id = body.get("sessionId", "")
        if session_id:
            engine.clear_session(session_id)
        return JSONResponse({"status": "cleared"}, headers=cors)

    @router.get("/api/health")
    async def health(request: Request):
        return denied(request) or JSONResponse({"status": "ok", "agent": "python-debug-agent"}, headers=cors)

    @router.get("/api/tools")
    async def list_tools(request: Request):
        return denied(request) or JSONResponse({"tools": engine.tools.all_schemas()}, headers=cors)

    return router


# ==================== Starlette ====================

def create_starlette_app(config: Optional[AgentConfig] = None):
    """Create a standalone Starlette app with all debug agent endpoints.

    Routes are mount-relative (``/``, ``/api/chat`` ...): mount the app under
    ``config.base_path`` (``Mount("/agent", app=create_starlette_app())``) or
    run it at the root. When ``config.enabled`` is false an app with no routes
    is returned (404 everywhere).
    """
    from starlette.applications import Starlette
    from starlette.datastructures import Headers, MutableHeaders, QueryParams
    from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
    from starlette.routing import Route
    from starlette.middleware import Middleware

    cfg = config or AgentConfig.from_env()
    if not cfg.enabled:
        return Starlette(routes=[])

    from debug_agent import inspectors  # noqa: F401
    engine = DebugEngine(cfg)
    guard = RequestGuard(cfg)
    cors = guard.cors

    class AgentGuardMiddleware:
        """Applies CORS to every response and enforces preflight/auth before routing."""

        def __init__(self, app, guard: RequestGuard):
            self.app = app
            self.guard = guard

        async def __call__(self, scope, receive, send):
            # The runtime gate comes first: a switched-off agent answers a plain 404
            # before CORS and auth, like a mount that is not there.
            if scope["type"] == "http" and not is_enabled():
                await Response(status_code=404)(scope, receive, send)
                return
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return

            headers = Headers(scope=scope)
            query = QueryParams(scope.get("query_string", b"").decode("latin-1"))
            method = scope.get("method", "GET")

            if self.guard.is_preflight(method):
                await Response(status_code=204, headers=self.guard.cors)(scope, receive, send)
                return
            if not is_authorized(extract_api_key(headers, query), self.guard.config.api_key):
                await JSONResponse({"error": "unauthorized"}, status_code=401, headers=self.guard.cors)(
                    scope, receive, send
                )
                return

            async def send_with_cors(message):
                if message["type"] == "http.response.start":
                    outgoing = MutableHeaders(scope=message)
                    for name, value in self.guard.cors.items():
                        if name == "Vary":
                            outgoing.append(name, value)
                        else:
                            outgoing[name] = value
                await send(message)

            await self.app(scope, receive, send_with_cors)

    async def chat_page(request):
        return HTMLResponse(render_chat_page(cfg.base_path), headers=cors)

    async def chat(request):
        try:
            guard.check_rate_limit(request.headers, request.client.host if request.client else None)
            body = await guard.decode_json_async(request.stream(), request.headers.get("content-length"))
        except HttpError as err:
            return JSONResponse(err.payload, status_code=err.status, headers=cors)

        message = body.get("message", "")
        session_id = body.get("sessionId") or f"session-{time.time_ns()}"

        cb = StreamingSseCallback()
        disconnect = _asgi_disconnect_checker(request)
        start_engine_thread(engine, message, session_id, cb)
        return StreamingResponse(cb.astream(is_disconnected=disconnect), media_type="text/event-stream", headers=cors)

    async def clear(request):
        try:
            body = await guard.decode_json_async(request.stream(), request.headers.get("content-length"))
        except HttpError as err:
            return JSONResponse(err.payload, status_code=err.status, headers=cors)
        session_id = body.get("sessionId", "")
        if session_id:
            engine.clear_session(session_id)
        return JSONResponse({"status": "cleared"}, headers=cors)

    async def health(request):
        return JSONResponse({"status": "ok", "agent": "python-debug-agent"}, headers=cors)

    async def tools(request):
        return JSONResponse({"tools": engine.tools.all_schemas()}, headers=cors)

    routes = [
        Route("/", chat_page),
        Route("/api/chat", chat, methods=["POST"]),
        Route("/api/clear", clear, methods=["POST"]),
        Route("/api/health", health),
        Route("/api/tools", tools),
    ]
    return Starlette(routes=routes, middleware=[Middleware(AgentGuardMiddleware, guard=guard)])


# ==================== Flask ====================

def create_flask_blueprint(config: Optional[AgentConfig] = None):
    """Create a Flask Blueprint with all debug agent endpoints.

    When ``config.enabled`` is false a blueprint without any route is returned,
    so registering it mounts nothing and the host application answers 404.
    """
    from flask import Blueprint, Response, abort, jsonify, request

    cfg = config or AgentConfig.from_env()
    if not cfg.enabled:
        return Blueprint("debug_agent", __name__, url_prefix=cfg.base_path)

    from debug_agent import inspectors  # noqa: F401
    engine = DebugEngine(cfg)
    guard = RequestGuard(cfg)

    bp = Blueprint("debug_agent", __name__, url_prefix=cfg.base_path)

    def _error(err: HttpError):
        return jsonify(err.payload), err.status

    @bp.before_request
    def enforce_auth():
        # The runtime gate comes first: abort(404) so the host application's own
        # not-found handler answers, exactly as if nothing were mounted.
        if not is_enabled():
            abort(404)
        # Preflight never requires auth: browsers send no custom headers here.
        if guard.is_preflight(request.method):
            return "", 204
        try:
            guard.check_auth(request.headers, request.args)
        except HttpError as err:
            return _error(err)
        return None

    @bp.after_request
    def add_cors_headers(response):
        # Flask still runs after_request for the gate's 404: nothing of the agent
        # (not even CORS headers) may show while the agent is switched off.
        if not is_enabled():
            return response
        for name, value in guard.cors.items():
            if name == "Vary" and "Vary" in response.headers:
                response.headers["Vary"] = f"{response.headers['Vary']}, Origin"
            else:
                response.headers[name] = value
        return response

    def _json_body() -> dict:
        return guard.decode_json_sync(request.stream.read, request.content_length)

    @bp.route("", methods=["GET", "OPTIONS"])
    @bp.route("/", methods=["GET", "OPTIONS"])
    def chat_page():
        return render_chat_page(cfg.base_path)

    @bp.route("/api/chat", methods=["POST", "OPTIONS"])
    def chat():
        try:
            guard.check_rate_limit(request.headers, request.remote_addr)
            body = _json_body()
        except HttpError as err:
            return _error(err)

        message = body.get("message", "")
        session_id = body.get("sessionId") or f"session-{time.time_ns()}"

        cb = StreamingSseCallback()
        disconnect = _wsgi_disconnect_checker(request.environ)
        start_engine_thread(engine, message, session_id, cb)

        return Response(cb.stream(is_disconnected=disconnect), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})

    @bp.route("/api/clear", methods=["POST", "OPTIONS"])
    def clear():
        try:
            body = _json_body()
        except HttpError as err:
            return _error(err)
        session_id = body.get("sessionId", "")
        if session_id:
            engine.clear_session(session_id)
        return jsonify({"status": "cleared"})

    @bp.route("/api/health", methods=["GET", "OPTIONS"])
    def health():
        return jsonify({"status": "ok", "agent": "python-debug-agent"})

    @bp.route("/api/tools", methods=["GET", "OPTIONS"])
    def tools():
        return jsonify({"tools": engine.tools.all_schemas()})

    return bp


# ==================== Django ====================

def create_django_urls(config: Optional[AgentConfig] = None):
    """Return a list of URL patterns for Django integration.

    Usage in urls.py:
        from debug_agent.middleware import create_django_urls
        urlpatterns += create_django_urls()

    When ``config.enabled`` is false an empty list is returned (nothing mounted).
    """
    from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
    from django.urls import path
    from django.views.decorators.csrf import csrf_exempt
    from debug_agent import inspectors  # noqa: F401

    cfg = config or AgentConfig.from_env()
    if not cfg.enabled:
        return []

    engine = DebugEngine(cfg)
    guard = RequestGuard(cfg)
    base = cfg.base_path.strip("/")

    def _cors(response):
        for name, value in guard.cors.items():
            response[name] = value
        return response

    def _error(err: HttpError):
        return _cors(JsonResponse(err.payload, status=err.status))

    def _preflight_or_auth(request):
        """Shared guard: returns the response to send, or None to continue."""
        # The runtime gate comes first: a switched-off agent answers a plain 404.
        if not is_enabled():
            return HttpResponse(status=404)
        # Preflight never requires auth: browsers send no custom headers here.
        if guard.is_preflight(request.method):
            return _cors(HttpResponse(status=204))
        try:
            guard.check_auth(request.headers, request.GET)
        except HttpError as err:
            return _error(err)
        return None

    def _json_body(request) -> dict:
        return guard.decode_json_sync(
            lambda n: request.read(n), request.META.get("CONTENT_LENGTH")
        )

    @csrf_exempt
    def chat_page(request):
        early = _preflight_or_auth(request)
        if early is not None:
            return early
        return _cors(HttpResponse(render_chat_page(cfg.base_path)))

    @csrf_exempt
    def chat(request):
        early = _preflight_or_auth(request)
        if early is not None:
            return early
        try:
            guard.check_rate_limit(
                request.headers, request.META.get("REMOTE_ADDR")
            )
            body = _json_body(request)
        except HttpError as err:
            return _error(err)

        message = body.get("message", "")
        session_id = body.get("sessionId") or f"session-{time.time_ns()}"

        cb = StreamingSseCallback()
        disconnect = _wsgi_disconnect_checker(request.META)
        start_engine_thread(engine, message, session_id, cb)

        return _cors(StreamingHttpResponse(cb.stream(is_disconnected=disconnect), content_type="text/event-stream"))

    @csrf_exempt
    def clear(request):
        early = _preflight_or_auth(request)
        if early is not None:
            return early
        try:
            body = _json_body(request)
        except HttpError as err:
            return _error(err)
        session_id = body.get("sessionId", "")
        if session_id:
            engine.clear_session(session_id)
        return _cors(JsonResponse({"status": "cleared"}))

    @csrf_exempt
    def health(request):
        early = _preflight_or_auth(request)
        if early is not None:
            return early
        return _cors(JsonResponse({"status": "ok", "agent": "python-debug-agent"}))

    @csrf_exempt
    def tools(request):
        early = _preflight_or_auth(request)
        if early is not None:
            return early
        return _cors(JsonResponse({"tools": engine.tools.all_schemas()}, json_dumps_params={"default": str}))

    return [
        path(f"{base}/", chat_page),
        path(f"{base}/api/chat", chat),
        path(f"{base}/api/clear", clear),
        path(f"{base}/api/health", health),
        path(f"{base}/api/tools", tools),
    ]
