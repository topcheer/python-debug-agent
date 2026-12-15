"""FastAPI router and standalone Starlette app: the guard applies to every ASGI mount variant.

Same scenarios as test_middleware_flask.py, run against both mounts.
"""

from __future__ import annotations

import pytest

from debug_agent import middleware as mw
from tests.conftest import make_config

BIG = '{"sessionId": "' + "x" * 200 + '"}'  # > 64 bytes


def _fastapi_client(config):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    app = fastapi.FastAPI()
    app.include_router(mw.create_fastapi_router(config))
    return TestClient(app, client=("127.0.0.1", 50000))


def _starlette_client(config):
    starlette = pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    # The standalone app is mount-relative; mount it under base_path like a host app would.
    host = Starlette(routes=[Mount(config.base_path, app=mw.create_starlette_app(config))])
    return TestClient(host, client=("127.0.0.1", 50000))


@pytest.fixture(params=["fastapi", "starlette"])
def client(request):
    return {"fastapi": _fastapi_client, "starlette": _starlette_client}[request.param]


# ---------- enabled flag ----------

def test_disabled_agent_answers_404(client):
    c = client(make_config(enabled=False))
    assert c.get("/agent").status_code == 404
    assert c.get("/agent/api/health").status_code == 404
    assert c.post("/agent/api/clear", json={"sessionId": "x"}).status_code == 404


# ---------- auth ----------

def test_auth_required_when_key_configured(client):
    c = client(make_config(api_key="secret"))
    for method, path, body in [
        ("GET", "/agent", None),
        ("GET", "/agent/api/health", None),
        ("GET", "/agent/api/tools", None),
        ("POST", "/agent/api/clear", {"sessionId": "x"}),
        ("POST", "/agent/api/chat", {"message": "hi"}),
        ("GET", "/agent/api/health?api_key=wrong", None),
    ]:
        res = c.request(method, path, json=body)
        assert res.status_code == 401, (method, path)
        assert res.json() == {"error": "unauthorized"}
    assert c.get("/agent/api/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/agent/api/health", headers={"X-API-Key": "wrong"}).status_code == 401


def test_auth_accepts_bearer_header_and_query(client):
    c = client(make_config(api_key="secret"))
    assert c.get("/agent/api/health", headers={"Authorization": "Bearer secret"}).status_code == 200
    assert c.get("/agent/api/health", headers={"X-API-Key": "secret"}).status_code == 200
    assert c.get("/agent/api/health?api_key=secret").status_code == 200
    res = c.get("/agent?api_key=secret")
    assert res.status_code == 200
    assert b"Python Debug Agent" in res.content


def test_no_auth_when_key_empty(client):
    c = client(make_config())
    assert c.get("/agent").status_code == 200
    assert c.get("/agent/api/health").status_code == 200


# ---------- CORS ----------

def test_cors_wildcard_without_auth_keeps_legacy_behaviour(client):
    assert client(make_config()).get("/agent/api/health").headers["Access-Control-Allow-Origin"] == "*"


def test_cors_wildcard_is_dropped_once_auth_is_enabled(client):
    c = client(make_config(api_key="secret"))
    assert "access-control-allow-origin" not in c.get("/agent/api/health", headers={"X-API-Key": "secret"}).headers


def test_cors_explicit_origin_is_echoed_with_vary(client):
    c = client(make_config(api_key="secret", cors_origin="https://ops.example.com"))
    res = c.get("/agent/api/health", headers={"X-API-Key": "secret"})
    assert res.headers["Access-Control-Allow-Origin"] == "https://ops.example.com"
    assert "Origin" in res.headers.get("Vary", "")
    assert "X-API-Key" in res.headers["Access-Control-Allow-Headers"]


def test_preflight_needs_no_credentials(client):
    c = client(make_config(api_key="secret"))
    assert c.options("/agent/api/chat").status_code == 204
    assert c.options("/agent/api/health").status_code == 204


# ---------- body limit / malformed ----------

def test_oversized_body_is_rejected(client):
    c = client(make_config())
    for path in ("/agent/api/clear", "/agent/api/chat"):
        res = c.post(path, content=BIG)
        assert res.status_code == 413, path
        assert res.json() == {"error": "request body too large"}


def test_malformed_body_is_rejected(client):
    res = client(make_config()).post("/agent/api/clear", content="{not json")
    assert res.status_code == 400
    assert res.json() == {"error": "invalid JSON body"}


def test_clear_accepts_valid_body(client):
    assert client(make_config()).post("/agent/api/clear", json={"sessionId": "x"}).json() == {"status": "cleared"}


# ---------- rate limit ----------

def test_chat_rate_limit_per_ip(client):
    c = client(make_config(rate_limit_per_minute=2))
    kwargs = {"headers": {"X-Forwarded-For": "198.51.100.7"}}
    assert c.post("/agent/api/chat", content=BIG, **kwargs).status_code == 413  # counted
    assert c.post("/agent/api/chat", content=BIG, **kwargs).status_code == 413  # counted
    limited = c.post("/agent/api/chat", content=BIG, **kwargs)
    assert limited.status_code == 429
    assert limited.json() == {"error": "rate limit exceeded, retry later"}
    # A different client IP has its own budget.
    other = c.post("/agent/api/chat", content=BIG, headers={"X-Forwarded-For": "203.0.113.9"})
    assert other.status_code == 413


# ---------- happy path ----------

def test_chat_streams_and_clears_session(client, chat_calls):
    c = client(make_config())
    res = c.post("/agent/api/chat", json={"message": "hi", "sessionId": "s1"})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    assert b"event: content\ndata: \"echo:hi\"\n\n" in res.content
    assert b"event: done\ndata: \n\n" in res.content
    assert chat_calls == [("hi", "s1")]
    assert c.post("/agent/api/clear", json={"sessionId": "s1"}).json() == {"status": "cleared"}


def test_health_and_tools(client):
    c = client(make_config())
    assert c.get("/agent/api/health").json()["status"] == "ok"
    # the same list as all_schemas(): 116 tools, the CI floor
    assert len(c.get("/agent/api/tools").json()["tools"]) >= 115


def test_chat_wrong_method_never_reaches_engine(client, chat_calls):
    # Handler order: method -> rate limit -> body -> engine.
    assert client(make_config()).get("/agent/api/chat").status_code == 405
    assert chat_calls == []


def test_starlette_covers_every_response_with_cors():
    c = _starlette_client(make_config())
    assert c.get("/does-not-exist").status_code == 404  # outside the mount: host app's own 404
    assert c.get("/agent/does-not-exist").headers["Access-Control-Allow-Origin"] == "*"
    assert c.get("/agent/api/chat").status_code == 405
    assert c.get("/agent/api/chat").headers["Access-Control-Allow-Origin"] == "*"  # 405 still has CORS


def test_starlette_root_relative_routes_still_work():
    """Pre-existing contract: the app can also run at the root (UI derives the base path)."""
    from starlette.testclient import TestClient

    c = TestClient(mw.create_starlette_app(make_config(api_key="secret")))
    assert c.get("/api/health").status_code == 401
    assert c.get("/api/health", headers={"X-API-Key": "secret"}).status_code == 200
    assert c.get("/", headers={"X-API-Key": "secret"}).status_code == 200


def test_fastapi_router_can_be_mounted_under_a_custom_base_path():
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    app = fastapi.FastAPI()
    app.include_router(mw.create_fastapi_router(make_config(base_path="/dbg")))
    c = TestClient(app)
    assert c.get("/dbg/api/health").status_code == 200
    assert c.get("/agent/api/health").status_code == 404
    assert c.options("/dbg/api/chat").status_code == 204
    assert c.get("/dbg/api/health").json() == {"status": "ok", "agent": "python-debug-agent"}
