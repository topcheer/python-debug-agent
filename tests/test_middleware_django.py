"""Django URL patterns: the same guard on the Django mount (skipped when Django is absent)."""

from __future__ import annotations

import pytest

django = pytest.importorskip("django")

from debug_agent import middleware as mw  # noqa: E402
from tests.conftest import make_config  # noqa: E402

BIG = '{"sessionId": "' + "x" * 200 + '"}'  # > 64 bytes


@pytest.fixture(scope="module")
def django_client():
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            ALLOWED_HOSTS=["*"],
            ROOT_URLCONF="tests.django_test_urls",
            MIDDLEWARE=[],
            INSTALLED_APPS=[],
        )
        django.setup()

    import tests.django_test_urls as urlconf
    from django.test import Client
    from django.urls import clear_url_caches

    def build(config):
        urlconf.urlpatterns = mw.create_django_urls(config)
        clear_url_caches()
        return Client()

    return build


def test_disabled_agent_answers_404(django_client):
    assert mw.create_django_urls(make_config(enabled=False)) == []
    c = django_client(make_config(enabled=False))
    assert c.get("/agent/api/health").status_code == 404


def test_auth_required_when_key_configured(django_client):
    c = django_client(make_config(api_key="secret"))
    for method, path, data in [
        ("get", "/agent/", None),
        ("get", "/agent/api/health", None),
        ("post", "/agent/api/clear", '{"sessionId": "x"}'),
        ("post", "/agent/api/chat", '{"message": "hi"}'),
    ]:
        res = getattr(c, method)(path, data=data, content_type="application/json")
        assert res.status_code == 401, (method, path)
        assert b'"error": "unauthorized"' in res.content


def test_auth_accepts_bearer_header_and_query(django_client):
    c = django_client(make_config(api_key="secret"))
    assert c.get("/agent/api/health", HTTP_AUTHORIZATION="Bearer secret").status_code == 200
    assert c.get("/agent/api/health", HTTP_X_API_KEY="secret").status_code == 200
    assert c.get("/agent/api/health?api_key=secret").status_code == 200
    assert b"Python Debug Agent" in c.get("/agent/?api_key=secret").content


def test_no_auth_when_key_empty(django_client):
    c = django_client(make_config())
    assert c.get("/agent/api/health").status_code == 200
    assert c.get("/agent/api/health")["Access-Control-Allow-Origin"] == "*"


def test_cors_explicit_origin_is_echoed_with_vary(django_client):
    c = django_client(make_config(api_key="secret", cors_origin="https://ops.example.com"))
    res = c.get("/agent/api/health", HTTP_X_API_KEY="secret")
    assert res["Access-Control-Allow-Origin"] == "https://ops.example.com"
    assert "Origin" in res["Vary"]


def test_preflight_needs_no_credentials(django_client):
    c = django_client(make_config(api_key="secret"))
    assert c.options("/agent/api/chat").status_code == 204


def test_cors_wildcard_is_dropped_once_auth_is_enabled(django_client):
    c = django_client(make_config(api_key="secret"))
    res = c.get("/agent/api/health", HTTP_X_API_KEY="secret")
    assert res.status_code == 200
    assert "Access-Control-Allow-Origin" not in res  # same-origin only
    assert "Access-Control-Allow-Headers" not in res
    # The 401 for a key-less caller carries the same (absent) policy.
    assert "Access-Control-Allow-Origin" not in c.get("/agent/api/health")


def test_body_limit_and_malformed(django_client):
    c = django_client(make_config())
    res = c.post("/agent/api/clear", data=BIG, content_type="application/json")
    assert res.status_code == 413
    assert b'"error": "request body too large"' in res.content
    res = c.post("/agent/api/clear", data="{not json", content_type="application/json")
    assert res.status_code == 400
    assert c.post("/agent/api/clear", data='{"sessionId": "x"}', content_type="application/json").status_code == 200


def test_chat_rate_limit_per_ip(django_client, chat_calls):
    c = django_client(make_config(rate_limit_per_minute=1))
    body = '{"message": "hi"}'
    assert c.post("/agent/api/chat", data=body, content_type="application/json", REMOTE_ADDR="198.51.100.7").status_code == 200
    limited = c.post("/agent/api/chat", data=body, content_type="application/json", REMOTE_ADDR="198.51.100.7")
    assert limited.status_code == 429
    assert b'"error": "rate limit exceeded, retry later"' in limited.content
    # A different client IP has its own budget.
    other = c.post("/agent/api/chat", data=body, content_type="application/json", REMOTE_ADDR="203.0.113.9")
    assert other.status_code == 200
    assert [m for m, _ in chat_calls] == ["hi", "hi"]  # both accepted requests reached the engine
