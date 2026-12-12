"""M4 client IP resolution and trusted-proxy rate-limiting tests."""

from __future__ import annotations

import logging

import pytest

from debug_agent import middleware as mw
from debug_agent.config import AgentConfig
from tests.conftest import make_config

BIG = '{"sessionId": "' + "x" * 200 + '"}'  # > 64 bytes -> 413 after passing rate limit


# ---------- unit tests for resolve_client_ip & parse_trusted_proxies ----------


def test_no_headers_uses_peer_address():
    assert mw.resolve_client_ip("198.51.100.7", {}) == "198.51.100.7"
    assert mw.resolve_client_ip("198.51.100.7:4444", None) == "198.51.100.7"
    assert mw.resolve_client_ip("127.0.0.1", {}) == "127.0.0.1"
    assert mw.resolve_client_ip("[::1]:1234", {}) == "::1"
    assert mw.resolve_client_ip(None, {}) == ""


def test_public_peer_ignores_forged_forwarded_for():
    headers = {
        "X-Forwarded-For": "1.2.3.4",
        "X-Real-IP": "9.9.9.9",
        "CF-Connecting-IP": "8.8.8.8",
    }
    assert mw.resolve_client_ip("198.51.100.7", headers) == "198.51.100.7"
    assert mw.resolve_client_ip("198.51.100.7:54321", headers) == "198.51.100.7"


def test_loopback_peer_picks_rightmost_untrusted_hop():
    # Single proxy on loopback: client forged 1.2.3.4 on the left; proxy appended 5.6.7.8.
    assert mw.resolve_client_ip("127.0.0.1", {"X-Forwarded-For": "1.2.3.4, 5.6.7.8"}) == "5.6.7.8"
    # Non-XFF headers are ignored even behind a trusted proxy.
    assert mw.resolve_client_ip("127.0.0.1", {"X-Real-IP": "9.9.9.9", "CF-Connecting-IP": "8.8.8.8"}) == "127.0.0.1"


def test_private_peer_skips_trusted_hops_right_to_left():
    assert mw.resolve_client_ip("10.0.0.2", {"X-Forwarded-For": "1.2.3.4, 10.0.0.1"}) == "1.2.3.4"
    assert mw.resolve_client_ip("172.16.5.4", {"X-Forwarded-For": "1.2.3.4, 192.168.1.9"}) == "1.2.3.4"
    # Invalid entry stops walking and returns the last valid IP seen.
    assert mw.resolve_client_ip("127.0.0.1", {"X-Forwarded-For": "1.2.3.4, not-an-ip, 10.0.0.1"}) == "10.0.0.1"
    assert mw.resolve_client_ip("127.0.0.1", {"X-Forwarded-For": "not-an-ip"}) == "127.0.0.1"


def test_trusted_proxies_allowlist_and_invalid_entry_warning(monkeypatch, caplog):
    # Empty allowlist: public proxy 203.0.113.10 is untrusted -> XFF ignored.
    assert mw.resolve_client_ip("203.0.113.10", {"X-Forwarded-For": "198.51.100.7"}) == "203.0.113.10"

    # Explicit single IP in allowlist -> XFF honoured.
    trusted_single = mw.parse_trusted_proxies("203.0.113.10")
    assert (
        mw.resolve_client_ip("203.0.113.10", {"X-Forwarded-For": "198.51.100.7"}, trusted_single)
        == "198.51.100.7"
    )

    # CIDR prefix + invalid entry: invalid entry warns and is ignored, CIDR still works.
    caplog.set_level(logging.WARNING, logger="debug_agent")
    trusted_cidr = mw.parse_trusted_proxies("not-a-cidr, 203.0.113.0/24, 999.999.999.999/99")
    assert any("DEBUG_AGENT_TRUSTED_PROXIES" in r.getMessage() for r in caplog.records)
    assert (
        mw.resolve_client_ip("203.0.113.42", {"X-Forwarded-For": "198.51.100.7"}, trusted_cidr)
        == "198.51.100.7"
    )

    # Env var loading through AgentConfig.from_env().
    monkeypatch.setenv("DEBUG_AGENT_TRUSTED_PROXIES", "203.0.113.10, 203.0.113.0/24")
    cfg = AgentConfig.from_env()
    assert cfg.trusted_proxies == "203.0.113.10, 203.0.113.0/24"


def test_ipv6_brackets_port_zone_ipv4_mapped_and_multi_headers():
    # IPv6 with brackets & port / bare ::1
    assert mw.resolve_client_ip("[::1]:1234", {"X-Forwarded-For": "2001:db8::1, 10.0.0.9"}) == "2001:db8::1"
    assert mw.resolve_client_ip("::1", {"X-Forwarded-For": "2001:db8::1, 10.0.0.9"}) == "2001:db8::1"
    # IPv6 link-local with zone id + bracketed client with port
    assert mw.resolve_client_ip("[fe80::1%eth0]:8080", {"X-Forwarded-For": "[2001:db8::2]:5555"}) == "2001:db8::2"
    # IPv6 ULA is default-trusted
    assert mw.resolve_client_ip("fd12:3456::1", {"X-Forwarded-For": "2001:db8::3"}) == "2001:db8::3"
    # IPv4-mapped IPv6 treated as IPv4
    assert (
        mw.resolve_client_ip("::ffff:127.0.0.1", {"X-Forwarded-For": "::ffff:198.51.100.9, ::ffff:10.0.0.1"})
        == "198.51.100.9"
    )
    # Multiple X-Forwarded-For header occurrences (wire order left-to-right)
    multi = [("X-Forwarded-For", "1.2.3.4"), ("X-Forwarded-For", "5.6.7.8")]
    assert mw.resolve_client_ip("127.0.0.1", multi) == "5.6.7.8"


# ---------- real middleware rate-limit path (Flask, FastAPI, Starlette, Django) ----------


def test_flask_rate_limit_trusted_proxy_and_spoof_resistance():
    flask = pytest.importorskip("flask")
    app = flask.Flask(__name__)
    app.register_blueprint(mw.create_flask_blueprint(make_config(rate_limit_per_minute=1)))
    c = app.test_client()

    # Behind trusted proxy 10.0.0.2: two distinct clients get independent budgets.
    proxy_env = {"REMOTE_ADDR": "10.0.0.2"}
    assert c.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "198.51.100.1"}, environ_base=proxy_env).status_code == 413
    assert c.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "198.51.100.2"}, environ_base=proxy_env).status_code == 413

    # Same client spoofing different left-side XFF hops cannot gain extra quota.
    assert c.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "1.1.1.1, 198.51.100.1"}, environ_base=proxy_env).status_code == 429
    assert c.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "2.2.2.2, 198.51.100.1"}, environ_base=proxy_env).status_code == 429

    # Direct public peer spoofing different XFF values cannot bypass its own rate limit.
    public_env = {"REMOTE_ADDR": "198.51.100.50"}
    assert c.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "1.1.1.1"}, environ_base=public_env).status_code == 413
    assert c.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "2.2.2.2"}, environ_base=public_env).status_code == 429


def test_flask_rate_limit_explicit_trusted_proxy_cidr():
    flask = pytest.importorskip("flask")
    # Without trusted_proxies, public proxy 203.0.113.10 shares one bucket across clients.
    app_default = flask.Flask(__name__)
    app_default.register_blueprint(mw.create_flask_blueprint(make_config(rate_limit_per_minute=1)))
    c_def = app_default.test_client()
    pub_proxy = {"REMOTE_ADDR": "203.0.113.10"}
    assert c_def.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "198.51.100.1"}, environ_base=pub_proxy).status_code == 413
    assert c_def.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "198.51.100.2"}, environ_base=pub_proxy).status_code == 429

    # With trusted_proxies CIDR configured, clients behind 203.0.113.10 get separate buckets.
    app_trusted = flask.Flask(__name__)
    app_trusted.register_blueprint(
        mw.create_flask_blueprint(make_config(rate_limit_per_minute=1, trusted_proxies="203.0.113.0/24"))
    )
    c_tr = app_trusted.test_client()
    assert c_tr.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "198.51.100.1"}, environ_base=pub_proxy).status_code == 413
    assert c_tr.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "198.51.100.2"}, environ_base=pub_proxy).status_code == 413
    assert c_tr.post("/agent/api/chat", data=BIG, headers={"X-Forwarded-For": "198.51.100.1"}, environ_base=pub_proxy).status_code == 429


@pytest.mark.parametrize("framework_name", ["fastapi", "starlette"])
def test_asgi_rate_limit_trusted_proxy_and_spoof_resistance(framework_name):
    if framework_name == "fastapi":
        fastapi = pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient

        app = fastapi.FastAPI()
        app.include_router(mw.create_fastapi_router(make_config(rate_limit_per_minute=1)))
    else:
        pytest.importorskip("starlette")
        from starlette.applications import Starlette
        from starlette.routing import Mount
        from starlette.testclient import TestClient

        cfg = make_config(rate_limit_per_minute=1)
        app = Starlette(routes=[Mount(cfg.base_path, app=mw.create_starlette_app(cfg))])

    # Trusted loopback proxy: different clients get separate budgets; spoofed left hop cannot gain quota.
    trusted_client = TestClient(app, client=("127.0.0.1", 50000))
    assert trusted_client.post("/agent/api/chat", content=BIG, headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 413
    assert trusted_client.post("/agent/api/chat", content=BIG, headers={"X-Forwarded-For": "198.51.100.2"}).status_code == 413
    assert trusted_client.post("/agent/api/chat", content=BIG, headers={"X-Forwarded-For": "3.3.3.3, 198.51.100.1"}).status_code == 429
    # Multiple X-Forwarded-For headers: rightmost (proxy-appended) wins over forged left header.
    assert trusted_client.post(
        "/agent/api/chat",
        content=BIG,
        headers=[("X-Forwarded-For", "4.4.4.4"), ("X-Forwarded-For", "198.51.100.1")],
    ).status_code == 429

    # Untrusted public peer: spoofing different XFF headers cannot bypass rate limit.
    public_client = TestClient(app, client=("198.51.100.99", 50000))
    assert public_client.post("/agent/api/chat", content=BIG, headers={"X-Forwarded-For": "1.1.1.1"}).status_code == 413
    assert public_client.post("/agent/api/chat", content=BIG, headers={"X-Forwarded-For": "2.2.2.2"}).status_code == 429
