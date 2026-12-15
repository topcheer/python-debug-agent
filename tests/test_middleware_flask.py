"""Flask blueprint: end-to-end hardening behaviour - mirrors go-debug-agent middleware_test.go."""

from __future__ import annotations

import pytest

flask = pytest.importorskip("flask")

from debug_agent import middleware as mw  # noqa: E402
from tests.conftest import make_config  # noqa: E402

BIG = '{"sessionId": "' + "x" * 200 + '"}'  # > 64 bytes


def client(config):
    app = flask.Flask(__name__)
    app.register_blueprint(mw.create_flask_blueprint(config))
    return app.test_client()


# ---------- enabled flag ----------

def test_disabled_agent_answers_404():
    c = client(make_config(enabled=False))
    for path in ("/agent", "/agent/", "/agent/api/health", "/agent/api/tools"):
        assert c.get(path).status_code == 404, path
    assert c.post("/agent/api/clear", json={"sessionId": "x"}).status_code == 404
    assert c.post("/agent/api/chat", json={"message": "hi"}).status_code == 404


def test_disabled_flag_from_env_is_honoured(monkeypatch):
    monkeypatch.setenv("DEBUG_AGENT_ENABLED", "false")
    c = client(None)  # falls back to AgentConfig.from_env()
    assert c.get("/agent/api/health").status_code == 404


# ---------- auth ----------

def test_auth_required_when_key_configured():
    c = client(make_config(api_key="secret"))
    checks = [
        ("GET", "/agent", None, {}),
        ("GET", "/agent/", None, {}),
        ("GET", "/agent/api/health", None, {}),
        ("GET", "/agent/api/tools", None, {}),
        ("POST", "/agent/api/clear", {"sessionId": "x"}, {}),
        ("POST", "/agent/api/chat", {"message": "hi"}, {}),
        ("GET", "/agent/api/health", None, {"Authorization": "Bearer wrong"}),
        ("GET", "/agent/api/health", None, {"X-API-Key": "wrong"}),
        ("GET", "/agent/api/health?api_key=wrong", None, {}),
    ]
    for method, path, json_body, headers in checks:
        res = c.open(path, method=method, json=json_body, headers=headers)
        assert res.status_code == 401, (method, path, headers)
        assert res.get_json() == {"error": "unauthorized"}


def test_auth_accepts_bearer_header_and_query():
    c = client(make_config(api_key="secret"))
    for path, headers in [
        ("/agent/api/health", {"Authorization": "Bearer secret"}),
        ("/agent/api/health", {"X-API-Key": "secret"}),
        ("/agent/api/health?api_key=secret", {}),
        ("/agent?api_key=secret", {}),
        ("/agent", {"Authorization": "Bearer secret"}),
    ]:
        res = c.get(path, headers=headers)
        assert res.status_code == 200, (path, headers)
    # The UI page is HTML, not JSON.
    assert b"Python Debug Agent" in c.get("/agent", headers={"X-API-Key": "secret"}).data


def test_no_auth_when_key_empty():
    c = client(make_config())
    assert c.get("/agent").status_code == 200
    assert c.get("/agent/api/health").status_code == 200


def test_api_key_not_leaked_in_responses():
    c = client(make_config(api_key="topsecret"))
    for path in ("/agent", "/agent/api/health", "/agent/api/tools"):
        assert b"topsecret" not in c.get(path, headers={"X-API-Key": "topsecret"}).data


# ---------- CORS ----------

def test_cors_wildcard_without_auth_keeps_legacy_behaviour():
    res = client(make_config()).get("/agent/api/health")
    assert res.headers["Access-Control-Allow-Origin"] == "*"
    assert "Origin" not in res.headers.get("Vary", "")


def test_cors_wildcard_is_dropped_once_auth_is_enabled():
    res = client(make_config(api_key="secret")).get("/agent/api/health", headers={"X-API-Key": "secret"})
    assert "Access-Control-Allow-Origin" not in res.headers
    assert "Access-Control-Allow-Headers" not in res.headers


def test_cors_explicit_origin_is_echoed_with_vary():
    c = client(make_config(api_key="secret", cors_origin="https://ops.example.com"))
    res = c.get("/agent/api/health", headers={"X-API-Key": "secret"})
    assert res.headers["Access-Control-Allow-Origin"] == "https://ops.example.com"
    assert "Origin" in res.headers["Vary"]
    assert "X-API-Key" in res.headers["Access-Control-Allow-Headers"]
    # 401 responses carry the same CORS policy so the browser can read them.
    denied = c.get("/agent/api/health")
    assert denied.status_code == 401
    assert denied.headers["Access-Control-Allow-Origin"] == "https://ops.example.com"


def test_preflight_needs_no_credentials():
    c = client(make_config(api_key="secret"))
    for path in ("/agent/api/chat", "/agent/api/clear", "/agent/api/health"):
        res = c.options(path)
        assert res.status_code == 204, path


# ---------- body limit / malformed ----------

def test_oversized_body_is_rejected():
    c = client(make_config())  # max_body_bytes = 64
    for path in ("/agent/api/clear", "/agent/api/chat"):
        assert c.post(path, data=BIG).status_code == 413, path
        assert c.post(path, data=BIG).get_json() == {"error": "request body too large"}


def test_oversized_body_without_content_length_is_rejected(chat_calls):
    """A body with no Content-Length (chunked transfer) is limited while reading."""
    import io

    class _NonSeekable(io.RawIOBase):
        """Delivers the body, then EOF; no length can be inferred from it."""

        def __init__(self, data: bytes):
            super().__init__()
            self._data = data
            self._pos = 0

        def readable(self):
            return True

        def readinto(self, buffer):
            # readinto contract: fill at most len(buffer) bytes, return the count.
            end = min(len(buffer), len(self._data) - self._pos)
            buffer[:end] = self._data[self._pos:self._pos + end]
            self._pos += end
            return end

    app = flask.Flask(__name__)
    app.register_blueprint(mw.create_flask_blueprint(make_config()))
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/agent/api/clear",
        "QUERY_STRING": "",
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "CONTENT_TYPE": "application/json",
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.input": _NonSeekable(BIG.encode()),
        "wsgi.input_terminated": True,  # the server delimits the body (chunked)
        "wsgi.errors": io.StringIO(),
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
    }
    assert "CONTENT_LENGTH" not in environ

    captured = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = status

    body = b"".join(app.wsgi_app(environ, start_response))
    assert captured["status"].startswith("413"), (captured, environ["wsgi.errors"].getvalue())
    assert b"request body too large" in body
    assert chat_calls == []


def test_body_at_the_limit_is_accepted():
    c = client(make_config(max_body_bytes=64))
    body = '{"sessionId": "' + "x" * 40 + '"}'
    assert len(body) <= 64
    assert c.post("/agent/api/clear", data=body).status_code == 200


def test_malformed_body_is_rejected():
    c = client(make_config())
    res = c.post("/agent/api/clear", data="{not json")
    assert res.status_code == 400
    assert res.get_json() == {"error": "invalid JSON body"}
    assert c.post("/agent/api/clear", data="").status_code == 400


def test_body_limit_unlimited_when_zero():
    c = client(make_config(max_body_bytes=0))
    assert c.post("/agent/api/clear", data=BIG).status_code == 200


# ---------- rate limit ----------

def test_chat_rate_limit_per_ip():
    c = client(make_config(rate_limit_per_minute=2))
    want = [413, 413, 429]  # BIG is over the body limit, but still counted
    for i, expected in enumerate(want):
        res = c.post("/agent/api/chat", data=BIG, environ_base={"REMOTE_ADDR": "198.51.100.7"})
        assert res.status_code == expected, i + 1
    assert c.post("/agent/api/chat", data=BIG, environ_base={"REMOTE_ADDR": "198.51.100.7"}).get_json() == {
        "error": "rate limit exceeded, retry later"
    }
    # A different client IP has its own budget.
    other = c.post("/agent/api/chat", data=BIG, environ_base={"REMOTE_ADDR": "203.0.113.9"})
    assert other.status_code == 413  # not 429


def test_chat_rate_limit_uses_forwarded_for():
    c = client(make_config(rate_limit_per_minute=1))
    kwargs = {"environ_base": {"REMOTE_ADDR": "10.0.0.1"}}
    assert c.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "203.0.113.5, 10.0.0.9"}, **kwargs).status_code == 413
    assert c.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "203.0.113.5, 10.0.0.9"}, **kwargs).status_code == 429
    assert c.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "198.51.100.1"}, **kwargs).status_code == 413


def test_rate_limit_only_applies_to_chat():
    c = client(make_config(rate_limit_per_minute=1))
    assert c.post("/agent/api/chat", data=BIG).status_code == 413
    assert c.post("/agent/api/chat", data=BIG).status_code == 429
    assert c.post("/agent/api/clear", data=BIG).status_code == 413
    assert c.get("/agent/api/health").status_code == 200


def test_rate_limit_unlimited_when_zero():
    c = client(make_config(rate_limit_per_minute=0))
    assert all(c.post("/agent/api/chat", data=BIG).status_code == 413 for _ in range(5))


# ---------- handler order: method -> rate limit -> body -> engine ----------

def test_chat_order_rate_limit_before_body_parse(chat_calls):
    c = client(make_config(rate_limit_per_minute=1))
    assert c.post("/agent/api/chat", data="{not json").status_code == 400  # first hit: parsed
    assert c.post("/agent/api/chat", data="{not json").status_code == 429  # second hit: limited before parsing
    assert chat_calls == []


def test_chat_wrong_method_never_reaches_engine(chat_calls):
    c = client(make_config())
    assert c.get("/agent/api/chat").status_code == 405
    assert chat_calls == []


def test_chat_streams_and_clears_session(chat_calls):
    c = client(make_config())
    res = c.post("/agent/api/chat", json={"message": "hi", "sessionId": "s1"}, buffered=True)
    assert res.status_code == 200
    assert res.mimetype == "text/event-stream"
    assert b"event: content\ndata: \"echo:hi\"\n\n" in res.data
    assert b"event: done\ndata: \n\n" in res.data
    assert chat_calls == [("hi", "s1")]

    assert c.post("/agent/api/clear", json={"sessionId": "s1"}).get_json() == {"status": "cleared"}


def test_chat_generates_session_id_when_missing(chat_calls):
    c = client(make_config())
    assert c.post("/agent/api/chat", json={"message": "hi"}, buffered=True).status_code == 200
    message, session_id = chat_calls[0]
    assert message == "hi"
    assert session_id  # non-empty generated id


def test_health_and_tools():
    c = client(make_config())
    assert c.get("/agent/api/health").get_json()["status"] == "ok"
    # the same list as all_schemas(): 116 tools, the CI floor
    assert len(c.get("/agent/api/tools").get_json()["tools"]) >= 115
