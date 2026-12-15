"""Mutating-tools gate, endpoint SSRF guard and startup warning - mirrors mutating_tools_test.go.

No test calls a real LLM: the one engine-loop test stubs ``LLMClient.chat_stream_raw``.
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from debug_agent import inspectors  # noqa: F401 — registers the built-in tools
from debug_agent import middleware as mw
from debug_agent import engine as engine_module
# Bound at import time: test_no_ggcode_banner_on_import purges debug_agent.* from
# sys.modules, so a function-level import later in the suite would return a
# re-executed module whose functions are NOT the ones registered in `registry`.
from debug_agent.inspectors import endpoint_test_inspector as etp
from debug_agent.config import AgentConfig
from debug_agent.engine import DebugEngine
from debug_agent.tool_registry import (
    ERR_MUTATING_DISABLED,
    is_safe_http_method,
    mutating_tools_allowed,
    registry,
    set_allow_mutating_tools,
)
from tests.conftest import make_config

MUTATING_TOOLS = ("trigger_gc", "set_log_level", "clear_cache")


@pytest.fixture(autouse=True)
def mutating_off_by_default():
    """The registry is a process-wide singleton: every test starts and ends with the gate off."""
    set_allow_mutating_tools(False)
    yield
    set_allow_mutating_tools(False)


def _tool_names(schemas: list[dict]) -> set[str]:
    return {s["function"]["name"] for s in schemas}


# ---------- registry gate ----------

def test_mutating_tools_are_marked():
    assert set(registry.mutating_names()) >= set(MUTATING_TOOLS)
    for name in MUTATING_TOOLS:
        assert registry.get(name).mutating is True
    assert registry.get("get_gc_stats").mutating is False
    assert registry.get("test_endpoint").mutating is False


def test_mutating_tools_hidden_and_refused_by_default():
    names = _tool_names(registry.all_schemas())
    for name in MUTATING_TOOLS:
        assert name not in names, f"mutating tool {name!r} is exposed to the LLM while mutating tools are off"
        result = registry.execute(name, {"level": "DEBUG", "name": "x"})
        assert "disabled" in result["error"]
        assert result["error"] == f"{name} is {ERR_MUTATING_DISABLED}"
        assert "DEBUG_AGENT_ALLOW_MUTATING_TOOLS=true" in result["error"]
    # Read-only tools remain available - and the CI floor still holds (116 tools offered, floor 115).
    assert {"get_gc_stats", "test_endpoint", "batch_test_endpoints"} <= names
    assert len(registry.all_schemas()) >= 115
    assert len(names) + len(registry.mutating_names()) == len(registry.names())
    assert MUTATING_TOOLS[0] in _tool_names(registry.all_schemas(include_disabled=True))


def test_refusal_does_not_run_the_tool():
    logger = logging.getLogger("debug_agent.test_never_touched")
    logger.setLevel(logging.INFO)
    result = registry.execute("set_log_level", {"level": "DEBUG", "logger_name": logger.name})
    assert "disabled" in result["error"]
    assert logger.level == logging.INFO  # unchanged


def test_mutating_tools_enabled_by_opt_in():
    set_allow_mutating_tools(True)
    assert mutating_tools_allowed() is True
    names = _tool_names(registry.all_schemas())
    assert set(MUTATING_TOOLS) <= names
    result = registry.execute("trigger_gc", {})
    assert "error" not in result
    assert result["objects_collected"] >= 0


def test_gate_round_trips():
    set_allow_mutating_tools(True)
    assert "trigger_gc" in _tool_names(registry.all_schemas())
    set_allow_mutating_tools(False)
    assert "trigger_gc" not in _tool_names(registry.all_schemas())
    assert "disabled" in registry.execute("trigger_gc", {})["error"]


def test_is_safe_http_method():
    for m in ["", "GET", "get", "HEAD", "OPTIONS", None]:
        assert is_safe_http_method(m) is True, m
    for m in ["POST", "post", "PUT", "PATCH", "DELETE", "TRACE", "CONNECT"]:
        assert is_safe_http_method(m) is False, m


# ---------- engine applies the flag + goes through the gate ----------

def test_engine_applies_mutating_flag():
    DebugEngine(make_config(allow_mutating_tools=False))
    assert mutating_tools_allowed() is False
    DebugEngine(make_config(allow_mutating_tools=True))
    assert mutating_tools_allowed() is True


def test_engine_tool_loop_refuses_mutating_tool(monkeypatch):
    """Real _run_tool_loop: the model asks for trigger_gc, the tool result says disabled."""
    engine = DebugEngine(make_config(allow_mutating_tools=False))
    seen_tools: list[set[str]] = []
    rounds = {"n": 0}

    def fake_stream(self, messages, tools, tool_choice, handler):
        seen_tools.append(_tool_names(tools or []))
        rounds["n"] += 1
        if rounds["n"] == 1:
            handler.on_complete(
                [{"id": "call_1", "type": "function", "function": {"name": "trigger_gc", "arguments": "{}"}}],
                "tool_calls",
                None,
            )
        else:
            handler.on_content("done")
            handler.on_complete([], "stop", None)

    monkeypatch.setattr(type(engine.llm), "chat_stream_raw", fake_stream)
    engine.chat("clean up memory please", "gate-session")

    tool_messages = [m for m in engine._sessions["gate-session"].messages if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    payload = json.loads(tool_messages[0]["content"])
    assert "disabled" in payload["error"]
    for offered in seen_tools:
        assert "trigger_gc" not in offered
    assert "trigger_gc" not in engine.system_prompt


def test_api_tools_omits_mutating_tools():
    flask = pytest.importorskip("flask")
    app = flask.Flask(__name__)
    app.register_blueprint(mw.create_flask_blueprint(make_config()))
    body = app.test_client().get("/agent/api/tools").get_json()
    names = {s["function"]["name"] for s in body["tools"]}
    assert len(names) >= 115  # the same list all_schemas() gives: 116 tools, the CI floor
    assert not names & set(MUTATING_TOOLS)


# ---------- endpoint testing: method gate ----------

class _Handler(BaseHTTPRequestHandler):
    hits: list[tuple[str, str]] = []

    def _handle(self):
        # Drain the request body before answering: closing an HTTP/1.0 socket
        # with an unread body makes the client see a disconnect under load.
        length = int(self.headers.get("Content-Length") or 0)
        while length > 0:
            chunk = self.rfile.read(min(length, 65536))
            if not chunk:
                break
            length -= len(chunk)
        _Handler.hits.append((self.command, self.path))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    do_GET = do_POST = do_DELETE = do_HEAD = _handle

    def log_message(self, *args):  # keep pytest output quiet
        pass


@pytest.fixture
def local_server():
    _Handler.hits = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_endpoint_refuses_unsafe_methods_by_default(local_server):
    for tool, args in (
        ("test_endpoint", {"method": "DELETE", "path": "/api/orders/1"}),
        ("batch_test_endpoints", {"tests": [{"method": "POST", "path": "/api/orders"}]}),
    ):
        result = registry.execute(tool, {**args, "base_url": local_server})
        assert "disabled" in json.dumps(result), tool
    assert _Handler.hits == []  # nothing reached the app


def test_endpoint_single_refusal_shape(local_server):
    result = registry.execute("test_endpoint", {"method": "POST", "path": "/x", "base_url": local_server})
    assert result["status"] is None
    assert "disabled" in result["error"]
    assert result["error"].startswith("POST /x is ")


def test_endpoint_batch_refuses_per_entry_and_continues(local_server):
    result = registry.execute("batch_test_endpoints", {
        "base_url": local_server,
        "tests": [
            {"method": "GET", "path": "/first"},
            {"method": "POST", "path": "/second", "body": {"a": 1}},
            {"method": "put", "path": "/third"},
            {"path": "/fourth"},  # method empty = GET
        ],
    })
    assert result["total"] == 4
    assert (result["passed"], result["failed"]) == (2, 2)
    second, third = result["results"][1], result["results"][2]
    for entry in (second, third):
        assert entry["passed"] is False
        assert entry["status"] is None
        assert "disabled" in entry["error"]
    assert (second["method"], second["path"]) == ("POST", "/second")
    for entry in (result["results"][0], result["results"][3]):
        assert entry["passed"] is True and entry["status"] == 200
    assert _Handler.hits == [("GET", "/first"), ("GET", "/fourth")]


def test_endpoint_get_allowed_by_default(local_server):
    result = registry.execute("test_endpoint", {"method": "GET", "path": "/x", "base_url": local_server})
    assert "disabled" not in json.dumps(result)
    assert result["status"] == 200 and result["body"] == {"ok": True}


def test_endpoint_post_allowed_after_opt_in(local_server):
    set_allow_mutating_tools(True)
    result = registry.execute("test_endpoint", {
        "method": "POST", "path": "/x", "base_url": local_server, "body": {"a": 1},
    })
    assert "disabled" not in json.dumps(result)
    assert result["status"] == 200
    batch = registry.execute("batch_test_endpoints", {
        "base_url": local_server, "tests": [{"method": "POST", "path": "/y"}],
    })
    assert (batch["passed"], batch["failed"]) == (1, 0)
    assert _Handler.hits[-2:] == [("POST", "/x"), ("POST", "/y")]


# ---------- endpoint testing: SSRF guard ----------

def _no_network(monkeypatch):
    """Fail loudly if any request is attempted."""
    def boom(*args, **kwargs):
        raise AssertionError("network access attempted for a rejected target")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    monkeypatch.setattr("urllib.request.OpenerDirector.open", boom)
    httpx = pytest.importorskip("httpx")
    monkeypatch.setattr(httpx.Client, "request", boom)
    monkeypatch.setattr(httpx.Client, "send", boom)


@pytest.mark.parametrize("base_url", [
    "http://169.254.169.254/",        # cloud metadata
    "http://169.254.169.254",         # no scheme path
    "http://10.0.0.5:8080",           # private RFC1918
    "http://192.168.1.1/",            # private RFC1918
    "http://0.0.0.0:8000/",           # unspecified, not loopback
    "https://example.com/",           # public
    "file:///etc/passwd",             # wrong scheme
    "ftp://localhost/",               # wrong scheme even on loopback
    "gopher://127.0.0.1:6379/_FLUSH",
    "http://localhost.evil.com/",     # loopback look-alike
    "http://127.0.0.1.evil.com/",
    "http://[::ffff:169.254.169.254]/",
    "http://[::1/",                     # unterminated IPv6 literal
    "http://[not-an-ip]/",
    "http://127.0.0.1:port/",           # non-numeric port
    "not a url",
    "",
])
def test_endpoint_rejects_non_loopback_targets(monkeypatch, base_url):
    _no_network(monkeypatch)
    result = registry.execute("test_endpoint", {"method": "GET", "path": "/latest/meta-data", "base_url": base_url})
    assert result["status"] is None
    assert result["error"] == (
        "endpoint target rejected: only loopback hosts or hosts in DEBUG_AGENT_ENDPOINT_ALLOWED_HOSTS are allowed"
    )
    batch = registry.execute("batch_test_endpoints", {"base_url": base_url, "tests": [{"path": "/x"}]})
    assert batch["failed"] == 1
    assert batch["results"][0]["passed"] is False
    assert "endpoint target rejected" in batch["results"][0]["error"]


@pytest.mark.parametrize("base_url", [
    "http://localhost:8000",
    "http://LOCALHOST:8000/",
    "http://localhost:8000/some/prefix",
    "http://127.0.0.1:8000",
    "http://127.1.2.3:8000",           # inside 127.0.0.0/8
    "http://[::1]:8000",
    "https://localhost:8443",
])
def test_validation_accepts_loopback_targets(base_url):
    assert etp._validate_target(base_url) is None


def test_allowed_hosts_env_accepts_exact_host(monkeypatch, local_server):
    monkeypatch.setenv("DEBUG_AGENT_ENDPOINT_ALLOWED_HOSTS", "Staging.Example.COM, 10.9.8.7 ,")
    assert etp._validate_target("https://staging.example.com/") is None
    assert etp._validate_target("http://10.9.8.7:9000") is None
    # Exact host match only: subdomains and look-alikes stay rejected.
    assert etp._validate_target("https://api.staging.example.com/") is not None
    assert etp._validate_target("https://evil.example.com/") is not None
    assert etp._validate_target("https://notstaging.example.com/") is not None
    assert etp._validate_target("http://10.9.8.8") is not None
    monkeypatch.delenv("DEBUG_AGENT_ENDPOINT_ALLOWED_HOSTS")
    assert etp._validate_target("https://staging.example.com/") is not None


def test_allowed_host_is_actually_requested(monkeypatch, local_server):
    """End to end: with loopback detection stubbed out, only the allowlist lets the request through."""
    monkeypatch.setattr(etp, "_is_loopback_host", lambda host: False)
    port = local_server.rsplit(":", 1)[1]
    base_url = f"http://localhost:{port}"
    result = registry.execute("test_endpoint", {"method": "GET", "path": "/x", "base_url": base_url})
    assert "endpoint target rejected" in result["error"]
    assert _Handler.hits == []

    monkeypatch.setenv("DEBUG_AGENT_ENDPOINT_ALLOWED_HOSTS", "LOCALHOST")
    result = registry.execute("test_endpoint", {"method": "GET", "path": "/x", "base_url": base_url})
    assert "error" not in result
    assert result["status"] == 200
    assert _Handler.hits == [("GET", "/x")]


def test_urllib_fallback_is_guarded_too(monkeypatch, local_server):
    """The SSRF + method checks must hold when httpx is unavailable (urllib fallback)."""
    import builtins

    real_import = builtins.__import__

    def no_httpx(name, *args, **kwargs):
        if name == "httpx":
            raise ImportError("httpx removed for this test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_httpx)
    result = registry.execute("test_endpoint", {
        "method": "GET", "path": "/fallback", "base_url": "http://169.254.169.254/",
    })
    assert "endpoint target rejected" in result["error"]
    result = registry.execute("test_endpoint", {"method": "GET", "path": "/fallback", "base_url": local_server})
    assert result["status"] == 200
    refused = registry.execute("test_endpoint", {"method": "DELETE", "path": "/fallback", "base_url": local_server})
    assert "disabled" in refused["error"]


def test_urllib_fallback_does_not_follow_redirects_off_box(monkeypatch):
    """A loopback endpoint redirecting elsewhere must not turn into an SSRF."""
    import builtins
    import urllib.request

    real_import = builtins.__import__

    def no_httpx(name, *args, **kwargs):
        if name == "httpx":
            raise ImportError("httpx removed for this test")
        return real_import(name, *args, **kwargs)

    opened: list[str] = []

    def fake_open(self, req, timeout=None):
        opened.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": "http://169.254.169.254/"}, None)

    monkeypatch.setattr(builtins, "__import__", no_httpx)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)
    result = etp._make_request("http://127.0.0.1:8000", "GET", "/redirect")
    assert opened == ["http://127.0.0.1:8000/redirect"]  # one hop, never the redirect target
    assert result["status"] == 302


def test_endpoint_relative_userinfo_path_stays_on_loopback(local_server):
    """Paths like 'x@evil.com/' must resolve against the loopback host, never evil.com."""
    for path in ("x@evil.com/", "@evil.com/", "//evil.com/"):
        result = registry.execute("test_endpoint", {"method": "GET", "path": path, "base_url": local_server})
        assert "error" not in result, result
        assert result["status"] == 200
    batch = registry.execute("batch_test_endpoints", {
        "base_url": local_server,
        "tests": [{"path": "x@evil.com/"}, {"path": "@evil.com/"}, {"path": "//evil.com/"}],
    })
    assert (batch["passed"], batch["failed"]) == (3, 0)
    assert _Handler.hits[-3:] == [("GET", "/x@evil.com/"), ("GET", "/@evil.com/"), ("GET", "/evil.com/")]


@pytest.mark.parametrize(
    ("base_url", "path"),
    [
        ("http://127.0.0.1:8000\n", "/ok"),
        ("http://127.0.0.1:8000\t", "/ok"),
        ("http://127.0.0.1:8000", "/ok\r\nHost: evil.com"),
        ("http://127.0.0.1:8000", "/ok\tbad"),
    ],
)
def test_endpoint_rejects_control_chars_in_final_url(monkeypatch, base_url, path):
    """Final joined URL containing ASCII control characters must be rejected before any network I/O."""
    _no_network(monkeypatch)
    result = registry.execute("test_endpoint", {"method": "GET", "path": path, "base_url": base_url})
    assert result["status"] is None
    assert "endpoint target rejected" in result["error"]
    batch = registry.execute("batch_test_endpoints", {"base_url": base_url, "tests": [{"path": path}]})
    assert batch["failed"] == 1
    assert "endpoint target rejected" in batch["results"][0]["error"]


def test_endpoint_does_not_follow_redirects_httpx_and_urllib(monkeypatch):
    """Neither httpx nor urllib follows a 302 redirect from loopback to an unvalidated host."""
    import builtins

    class _RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        # httpx path
        res = registry.execute("test_endpoint", {"method": "GET", "path": "/redir", "base_url": base_url})
        assert res["status"] == 302
        assert res["headers"].get("location", res["headers"].get("Location")) == "http://169.254.169.254/latest/meta-data"

        batch = registry.execute("batch_test_endpoints", {"base_url": base_url, "tests": [{"path": "/redir", "expect_status": 302}]})
        assert (batch["passed"], batch["failed"]) == (1, 0)

        # urllib fallback path
        real_import = builtins.__import__

        def no_httpx(name, *args, **kwargs):
            if name == "httpx":
                raise ImportError("httpx removed for this test")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_httpx)
        res_urllib = registry.execute("test_endpoint", {"method": "GET", "path": "/redir", "base_url": base_url})
        assert res_urllib["status"] == 302
    finally:
        server.shutdown()
        server.server_close()


def test_endpoint_caps_response_body_size(monkeypatch):
    """Large responses must be bounded when reading from both httpx and urllib."""
    import builtins

    payload_size = 2 * 1024 * 1024  # 2 MiB

    class _LargeBodyHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(payload_size))
            self.end_headers()
            chunk = b"A" * 65536
            remaining = payload_size
            try:
                while remaining > 0:
                    self.wfile.write(chunk[: min(len(chunk), remaining)])
                    remaining -= min(len(chunk), remaining)
            except OSError:
                pass  # client closed early after hitting the read cap

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LargeBodyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        # httpx path
        res = registry.execute("test_endpoint", {"method": "GET", "path": "/big", "base_url": base_url})
        assert res["status"] == 200
        assert isinstance(res["body"], str)
        assert len(res["body"]) < payload_size
        assert "truncated" in res["body"]

        # urllib fallback path
        real_import = builtins.__import__

        def no_httpx(name, *args, **kwargs):
            if name == "httpx":
                raise ImportError("httpx removed for this test")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_httpx)
        res_urllib = registry.execute("test_endpoint", {"method": "GET", "path": "/big", "base_url": base_url})
        assert res_urllib["status"] == 200
        assert isinstance(res_urllib["body"], str)
        assert len(res_urllib["body"]) < payload_size
        assert "truncated" in res_urllib["body"]
    finally:
        server.shutdown()
        server.server_close()


def test_endpoint_timeout_normalised_and_clamped(monkeypatch, local_server):
    """Timeout cannot be disabled via None/0/negative or set above the safe upper bound."""
    httpx = pytest.importorskip("httpx")
    seen_timeouts: list = []
    orig_build = httpx.Client.build_request

    def spy_build(self, *args, **kwargs):
        req = orig_build(self, *args, **kwargs)
        seen_timeouts.append(kwargs.get("timeout", self.timeout))
        return req

    monkeypatch.setattr(httpx.Client, "build_request", spy_build)

    # Negative timeout falls back to default (does not crash with ValueError)
    res_neg = registry.execute("test_endpoint", {"method": "GET", "path": "/x", "base_url": local_server, "timeout": -5})
    assert res_neg["status"] == 200

    # Huge timeout is clamped to a bounded maximum
    res_huge = registry.execute("test_endpoint", {"method": "GET", "path": "/x", "base_url": local_server, "timeout": 999999})
    assert res_huge["status"] == 200

    # Batch entry with timeout=None or huge timeout is also normalised and clamped
    batch = registry.execute("batch_test_endpoints", {
        "base_url": local_server,
        "tests": [{"path": "/x", "timeout": None}, {"path": "/x", "timeout": 999999}],
    })
    assert (batch["passed"], batch["failed"]) == (2, 0)

    assert len(seen_timeouts) == 4
    for t in seen_timeouts:
        assert t is not None
        val = t.read if hasattr(t, "read") else t
        assert val is not None and 0 < val <= 30.0


def test_batch_endpoint_handles_connection_error_gracefully():
    """A connection error on one entry must produce a failed entry, not abort the batch."""
    import socket

    # Allocate and immediately close an ephemeral loopback port so connection is refused.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    unused_port = sock.getsockname()[1]
    sock.close()

    batch = registry.execute("batch_test_endpoints", {
        "base_url": f"http://127.0.0.1:{unused_port}",
        "tests": [{"path": "/a"}, {"path": "/b"}],
    })
    assert batch["total"] == 2
    assert (batch["passed"], batch["failed"]) == (0, 2)
    assert len(batch["results"]) == 2
    for entry in batch["results"]:
        assert entry["passed"] is False
        assert entry["status"] is None
        assert entry["error"]


# ---------- startup warning ----------

def _warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "debug_agent" and "DEBUG_AGENT_API_KEY is not set" in r.getMessage()
    ]


def test_startup_warning_logged_once_without_key(monkeypatch, caplog, capsys):
    monkeypatch.setattr(engine_module, "_warned_unauthenticated", False)
    caplog.set_level(logging.WARNING, logger="debug_agent")
    DebugEngine(make_config())
    DebugEngine(make_config(api_key=""))
    DebugEngine(AgentConfig())
    messages = _warnings(caplog)
    assert len(messages) == 1
    assert messages[0] == (
        "[debug-agent] WARNING: DEBUG_AGENT_API_KEY is not set - the agent UI and API are "
        "unauthenticated; anyone who can reach this port can drive the LLM and diagnostic "
        "tools (safe on localhost only)."
    )
    assert caplog.records[-1].levelno == logging.WARNING
    assert capsys.readouterr().out == ""  # never stdout


def test_startup_warning_not_logged_with_key(monkeypatch, caplog, capsys):
    monkeypatch.setattr(engine_module, "_warned_unauthenticated", False)
    caplog.set_level(logging.WARNING, logger="debug_agent")
    DebugEngine(make_config(api_key="secret"))
    DebugEngine(make_config(api_key="rotated"))
    assert _warnings(caplog) == []
    assert capsys.readouterr().out == ""


def test_startup_warning_once_under_threads(monkeypatch, caplog):
    monkeypatch.setattr(engine_module, "_warned_unauthenticated", False)
    caplog.set_level(logging.WARNING, logger="debug_agent")
    threads = [threading.Thread(target=DebugEngine, args=(make_config(),)) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(_warnings(caplog)) == 1


# ---------- env flag ----------

def test_allow_mutating_tools_env_default_false(monkeypatch):
    monkeypatch.delenv("DEBUG_AGENT_ALLOW_MUTATING_TOOLS", raising=False)
    assert AgentConfig().allow_mutating_tools is False
    assert AgentConfig.from_env().allow_mutating_tools is False
    monkeypatch.setenv("DEBUG_AGENT_ALLOW_MUTATING_TOOLS", "")
    assert AgentConfig.from_env().allow_mutating_tools is False
    monkeypatch.setenv("DEBUG_AGENT_ALLOW_MUTATING_TOOLS", "maybe")
    assert AgentConfig.from_env().allow_mutating_tools is False


def test_allow_mutating_tools_env_true(monkeypatch):
    for raw in ("true", "TRUE", "1", "yes", "on"):
        monkeypatch.setenv("DEBUG_AGENT_ALLOW_MUTATING_TOOLS", raw)
        assert AgentConfig.from_env().allow_mutating_tools is True, raw
    monkeypatch.setenv("DEBUG_AGENT_ALLOW_MUTATING_TOOLS", "0")
    assert AgentConfig.from_env().allow_mutating_tools is False


def test_allow_mutating_tools_is_serialised_but_the_key_is_not():
    import dataclasses

    cfg = AgentConfig(allow_mutating_tools=True, api_key="topsecret")
    assert dataclasses.asdict(cfg)["allow_mutating_tools"] is True
    assert "topsecret" not in repr(dataclasses.asdict(cfg))
    assert "api_key" not in dataclasses.asdict(cfg)
