"""M7 server tests (C1.4 to C1.7): disconnect detection, SSE heartbeat, engine checkpoints, paired history."""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from debug_agent import middleware as mw
from debug_agent.config import AgentConfig, LLMConfig
from debug_agent.engine import (
    CANCELLED_TOOL_RESULT,
    DebugEngine,
    _reset_request_cancel_event,
    _set_request_cancel_event,
)
from debug_agent.tool_registry import ToolDefinition, registry, set_allow_mutating_tools
from tests.conftest import RecordingCallback


def _register_temp_tool(name: str, func, *, mutating: bool = False):
    prev = registry.get(name)
    registry.register(ToolDefinition(name=name, description="m7 test tool", func=func, mutating=mutating))

    def _cleanup():
        with registry._lock:
            if prev is not None:
                registry._tools[name] = prev
            else:
                registry._tools.pop(name, None)
            registry._invalidate_cache()

    return _cleanup


class _MockModelServer:
    """Local OpenAI-compatible streaming /v1/chat/completions server with scripted plans."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.plan: dict = {"mode": "text", "text": "mock answer"}
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw or b"{}")
                with outer.lock:
                    plan = dict(outer.plan)
                    outer.plan = {"mode": "text", "text": "mock answer"}
                    record = {
                        "t": time.time(),
                        "mode": plan.get("mode", "text"),
                        "messages": body.get("messages") or [],
                    }
                    outer.requests.append(record)

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                def _chunk(delta: dict, finish: str | None = None):
                    payload = {
                        "id": "chatcmpl-m7",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": "mock",
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    self.wfile.write(("data: " + json.dumps(payload) + "\n\n").encode("utf-8"))

                try:
                    mode = plan.get("mode", "text")
                    if mode == "batch":
                        tool = plan["tool"]
                        count = int(plan.get("count", 1))
                        for idx in range(count):
                            delta = {
                                "tool_calls": [
                                    {
                                        "index": idx,
                                        "id": f"call_{idx}",
                                        "type": "function",
                                        "function": {"name": tool, "arguments": "{}"},
                                    }
                                ]
                            }
                            if idx == 0:
                                delta["role"] = "assistant"
                            _chunk(delta)
                        _chunk({}, "tool_calls")
                    elif mode == "hang":
                        time.sleep(float(plan.get("seconds", 0.25)))
                        _chunk({"role": "assistant", "content": plan.get("text", "late answer")})
                        _chunk({}, "stop")
                    else:
                        _chunk({"role": "assistant", "content": plan.get("text", "mock answer")}, "stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    record["client_disconnected"] = True

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def set_plan(self, plan: dict):
        with self.lock:
            self.plan = dict(plan)

    def snapshot_requests(self) -> list[dict]:
        with self.lock:
            return list(self.requests)

    def close(self):
        self._server.shutdown()
        self._server.server_close()


def _sse_post(base_url: str, session_id: str, message: str, *, disconnect_on: str | None = None):
    """POST /api/chat and read raw SSE events; optionally hang up on a target event."""
    parts = urlsplit(base_url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=15)
    body = json.dumps({"message": message, "sessionId": session_id})
    conn.request("POST", parts.path + "/api/chat", body=body, headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    assert resp.status == 200
    events: list[tuple[str, str]] = []
    event_name = ""
    data_lines: list[str] = []
    try:
        while True:
            raw = resp.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith(":"):
                events.append(("comment", line))
                if disconnect_on == "comment":
                    resp.close()
                    conn.close()
                    return events
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
            elif line == "" and (event_name or data_lines):
                payload = "\n".join(data_lines)
                events.append((event_name, payload))
                if disconnect_on == event_name:
                    resp.close()
                    conn.close()
                    return events
                if event_name == "done":
                    break
                event_name = ""
                data_lines = []
    finally:
        try:
            resp.close()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
    return events


def _make_mock_config(mock_url: str) -> AgentConfig:
    return AgentConfig(
        enabled=True,
        base_path="/agent",
        api_key="",
        cors_origin="*",
        max_body_bytes=65536,
        rate_limit_per_minute=0,
        llm=LLMConfig(
            base_url=mock_url,
            api_key="mock-key",
            model="mock",
            max_retries=0,
            timeout_seconds=15.0,
        ),
    )


def _assert_stop_turn_and_paired_history(mock: _MockModelServer, agent_url: str, tool_name: str, count: int, executed_counter: list[int]):
    session = f"m7-stop-{time.time_ns()}"
    mock.set_plan({"mode": "batch", "tool": tool_name, "count": count})
    before_reqs = len(mock.snapshot_requests())

    events = _sse_post(agent_url, session, "run batch", disconnect_on="tool_start")
    assert any(ev == "tool_start" and tool_name in data for ev, data in events)

    # Give the in-flight tool(s) time to reach the post-tool checkpoint.
    deadline = time.monotonic() + 3.0
    time.sleep(0.35)
    while time.monotonic() < deadline:
        # Let any in-flight tool finish settling.
        if len(mock.snapshot_requests()) > before_reqs:
            break
        time.sleep(0.05)

    # Only 1 model request for the cancelled turn: no second model request, no summary.
    turn_reqs = mock.snapshot_requests()[before_reqs:]
    assert len(turn_reqs) == 1, f"expected 1 model request after disconnect, got {len(turn_reqs)}"

    executed_after_cancel = executed_counter[0]
    assert 1 <= executed_after_cancel <= count // 2, (
        f"expected most of {count} tools to be cancelled, but {executed_after_cancel} ran"
    )

    # Wait briefly to confirm tool execution count does not keep climbing.
    time.sleep(0.2)
    assert executed_counter[0] == executed_after_cancel

    # Follow-up request in the same session must succeed and carry paired tool history.
    mock.set_plan({"mode": "text", "text": "ok-after-stop"})
    follow_events = _sse_post(agent_url, session, "still there?")
    content = "".join(data for ev, data in follow_events if ev == "content")
    assert "ok-after-stop" in content
    assert not [data for ev, data in follow_events if ev == "error"]

    follow_req = mock.snapshot_requests()[-1]
    messages = follow_req["messages"]
    batch_idx = next(
        i for i, m in enumerate(messages)
        if m.get("role") == "assistant" and len(m.get("tool_calls") or []) == count
    )
    ids = [tc["id"] for tc in messages[batch_idx]["tool_calls"]]
    results: dict[str, list[str]] = {}
    trailing_roles: list[str] = []
    for msg in messages[batch_idx + 1:]:
        if msg.get("role") == "tool":
            results.setdefault(msg["tool_call_id"], []).append(msg["content"])
        else:
            trailing_roles.append(msg.get("role", ""))

    assert set(results.keys()) == set(ids)
    assert all(len(v) == 1 for v in results.values())
    cancelled = [cid for cid in ids if results[cid][0] == CANCELLED_TOOL_RESULT]
    assert len(cancelled) >= count // 2
    assert "assistant" not in trailing_roles  # no summary message was produced after cancel


# ---------- C1.4, C1.6, C1.7: Real middleware disconnect tests ----------


def test_c1_4_c1_6_c1_7_flask_disconnect_stops_tools_and_pairs_history():
    flask = pytest.importorskip("flask")
    from werkzeug.serving import make_server

    executed = [0]
    lock = threading.Lock()

    def slow_ro_tool() -> dict:
        with lock:
            executed[0] += 1
        time.sleep(0.05)
        return {"ok": True}

    cleanup = _register_temp_tool("m7_flask_slow_ro", slow_ro_tool, mutating=False)
    mock = _MockModelServer()
    app = flask.Flask(__name__)
    app.register_blueprint(mw.create_flask_blueprint(_make_mock_config(mock.base_url)))
    server = make_server("127.0.0.1", 0, app, threaded=True)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        agent_url = f"http://127.0.0.1:{server.server_port}/agent"
        _assert_stop_turn_and_paired_history(mock, agent_url, "m7_flask_slow_ro", 24, executed)
    finally:
        server.shutdown()
        mock.close()
        cleanup()


def test_c1_4_c1_6_c1_7_fastapi_disconnect_stops_tools_and_pairs_history():
    fastapi = pytest.importorskip("fastapi")
    uvicorn = pytest.importorskip("uvicorn")

    executed = [0]
    lock = threading.Lock()

    def slow_ro_tool() -> dict:
        with lock:
            executed[0] += 1
        time.sleep(0.05)
        return {"ok": True}

    cleanup = _register_temp_tool("m7_fastapi_slow_ro", slow_ro_tool, mutating=False)
    mock = _MockModelServer()
    app = fastapi.FastAPI()
    app.include_router(mw.create_fastapi_router(_make_mock_config(mock.base_url)))

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(5)

    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    th = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.02)

    try:
        agent_url = f"http://127.0.0.1:{port}/agent"
        _assert_stop_turn_and_paired_history(mock, agent_url, "m7_fastapi_slow_ro", 24, executed)
    finally:
        server.should_exit = True
        th.join(timeout=3)
        sock.close()
        mock.close()
        cleanup()


# ---------- C1.5: Heartbeat on silent model & failed write sets cancel flag ----------


def test_c1_5_default_heartbeat_interval_is_15_seconds():
    assert mw.HEARTBEAT_INTERVAL_SECONDS == 15.0


def test_c1_5_flask_silent_model_yields_ping_within_interval(monkeypatch):
    flask = pytest.importorskip("flask")
    from werkzeug.serving import make_server

    monkeypatch.setattr(mw, "HEARTBEAT_INTERVAL_SECONDS", 0.08)
    mock = _MockModelServer()
    mock.set_plan({"mode": "hang", "seconds": 0.25, "text": "late-flask-answer"})

    app = flask.Flask(__name__)
    app.register_blueprint(mw.create_flask_blueprint(_make_mock_config(mock.base_url)))
    server = make_server("127.0.0.1", 0, app, threaded=True)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        events = _sse_post(f"http://127.0.0.1:{server.server_port}/agent", "m7-ping-flask", "wait")
        pings = [data for ev, data in events if ev == "comment" and data == ": ping"]
        content = "".join(data for ev, data in events if ev == "content")
        assert len(pings) >= 1
        assert "late-flask-answer" in content
    finally:
        server.shutdown()
        mock.close()


def test_c1_5_fastapi_silent_model_yields_ping_within_interval(monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    uvicorn = pytest.importorskip("uvicorn")

    monkeypatch.setattr(mw, "HEARTBEAT_INTERVAL_SECONDS", 0.08)
    mock = _MockModelServer()
    mock.set_plan({"mode": "hang", "seconds": 0.25, "text": "late-fastapi-answer"})

    app = fastapi.FastAPI()
    app.include_router(mw.create_fastapi_router(_make_mock_config(mock.base_url)))

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(5)

    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    th = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.02)

    try:
        events = _sse_post(f"http://127.0.0.1:{port}/agent", "m7-ping-fastapi", "wait")
        pings = [data for ev, data in events if ev == "comment" and data == ": ping"]
        content = "".join(data for ev, data in events if ev == "content")
        assert len(pings) >= 1
        assert "late-fastapi-answer" in content
    finally:
        server.should_exit = True
        th.join(timeout=3)
        sock.close()
        mock.close()


def test_c1_4_c1_5_failed_write_on_heartbeat_sets_cancel_flag(monkeypatch):
    monkeypatch.setattr(mw, "HEARTBEAT_INTERVAL_SECONDS", 0.05)

    # Sync WSGI generator: closing after receiving ": ping\n\n" simulates a write failure on a dead socket.
    cb_sync = mw.StreamingSseCallback()
    gen = cb_sync.stream()
    first = next(gen)
    assert first == ": ping\n\n"
    assert not cb_sync.cancel_event.is_set()
    gen.close()
    assert cb_sync.cancel_event.is_set()

    # Async ASGI generator: closing after receiving ": ping\n\n" sets the cancel flag in finally.
    async def _run_async():
        cb_async = mw.StreamingSseCallback()
        agen = cb_async.astream()
        chunk = await agen.__anext__()
        assert chunk == ": ping\n\n"
        assert not cb_async.cancel_event.is_set()
        await agen.aclose()
        assert cb_async.cancel_event.is_set()

    asyncio.run(_run_async())


# ---------- C1.6 & C1.7: Engine checkpoints & library caller compatibility ----------


def test_c1_6_c1_7_engine_checkpoints_and_library_caller_unchanged(monkeypatch):
    engine = DebugEngine(
        AgentConfig(
            enabled=True,
            base_path="/agent",
            allow_mutating_tools=True,
            llm=LLMConfig(max_tool_rounds=1),
        )
    )

    # 1. Pre-model-call checkpoint: already cancelled -> 0 model calls, returns normally.
    llm_calls = [0]

    def fail_if_called(*args, **kwargs):
        llm_calls[0] += 1

    monkeypatch.setattr(engine.llm, "chat_stream_raw", fail_if_called)
    ev = threading.Event()
    ev.set()
    cb = RecordingCallback()
    token = _set_request_cancel_event(ev)
    try:
        ret = engine.chat("hello", "pre-model-cancel", cb)
    finally:
        _reset_request_cancel_event(token)
    assert ret is None
    assert llm_calls[0] == 0

    # 2. Mutating serial tool cancel + pre-final-summary checkpoint (max_tool_rounds=1).
    ran: list[int] = []
    ev2 = threading.Event()

    def mut_tool(idx: int = 0) -> dict:
        ran.append(idx)
        ev2.set()  # cancel right as first tool executes; running tool finishes, rest do not run
        return {"idx": idx}

    cleanup = _register_temp_tool("m7_mut_tool", mut_tool, mutating=True)
    try:
        summary_calls = [0]

        def model_once(messages, tools, tool_choice, handler):
            summary_calls[0] += 1
            if summary_calls[0] == 1:
                handler.on_complete(
                    [
                        {"id": "m0", "type": "function", "function": {"name": "m7_mut_tool", "arguments": '{"idx": 0}'}},
                        {"id": "m1", "type": "function", "function": {"name": "m7_mut_tool", "arguments": '{"idx": 1}'}},
                        {"id": "m2", "type": "function", "function": {"name": "m7_mut_tool", "arguments": '{"idx": 2}'}},
                    ],
                    "tool_calls",
                    None,
                )
            else:
                handler.on_content("should not summarize")
                handler.on_complete([], "stop", None)

        monkeypatch.setattr(engine.llm, "chat_stream_raw", model_once)
        token = _set_request_cancel_event(ev2)
        try:
            ret2 = engine.chat("run mutating", "mid-tool-cancel", RecordingCallback())
        finally:
            _reset_request_cancel_event(token)

        assert ret2 is None
        assert ran == [0]
        assert summary_calls[0] == 1  # no final summary call even though max_tool_rounds=1 was reached
        tool_msgs = [m for m in engine._sessions["mid-tool-cancel"].messages if m.get("role") == "tool"]
        assert [(m["tool_call_id"], m["content"]) for m in tool_msgs] == [
            ("m0", '{"idx": 0}'),
            ("m1", CANCELLED_TOOL_RESULT),
            ("m2", CANCELLED_TOOL_RESULT),
        ]

        # 3. Async tool execution respects the same cancel event and pairs results.
        ev3 = threading.Event()
        ran.clear()

        def ro_async(idx: int = 0) -> dict:
            ran.append(idx)
            ev3.set()
            return {"idx": idx}

        c_ro = _register_temp_tool("m7_ro_async_cancel", ro_async, mutating=False)
        try:
            calls = [
                {"id": f"a{i}", "type": "function", "function": {"name": "m7_ro_async_cancel", "arguments": json.dumps({"idx": i})}}
                for i in range(12)
            ]
            token = _set_request_cancel_event(ev3)
            try:
                async_results = asyncio.run(engine.execute_tool_calls_async(calls))
            finally:
                _reset_request_cancel_event(token)
            assert [tc["id"] for tc, _ in async_results] == [f"a{i}" for i in range(12)]
            cancelled_async = [r for _, r in async_results if r == CANCELLED_TOOL_RESULT]
            assert len(cancelled_async) >= 8
        finally:
            c_ro()

        # 4. Library caller passing no cancel flag sees zero change.
        def normal_model(messages, tools, tool_choice, handler):
            handler.on_content("library-ok")
            handler.on_complete([], "stop", None)

        monkeypatch.setattr(engine.llm, "chat_stream_raw", normal_model)
        lib_cb = RecordingCallback()
        engine.chat("hi", "library-caller", lib_cb)
        assert ("content", "library-ok") in lib_cb.events
        assert ("done", "") in lib_cb.events
    finally:
        set_allow_mutating_tools(False)
        cleanup()
