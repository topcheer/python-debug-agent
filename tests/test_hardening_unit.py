"""Framework-agnostic hardening helpers: auth compare, CORS, client IP, limiter, body limit."""

from __future__ import annotations

import io
import time

import pytest

from debug_agent import middleware as mw
from tests.conftest import make_config


# ---------- auth ----------

@pytest.mark.parametrize("presented,expected", [
    ("", False),
    ("wrong", False),
    ("secret", True),
    ("secret ", False),
    ("Secret", False),
])
def test_is_authorized_constant_time_compare(presented, expected):
    assert mw.is_authorized(presented, "secret") is expected


def test_is_authorized_with_empty_configured_key_disables_auth():
    assert mw.is_authorized("", "") is True
    assert mw.is_authorized("anything", "") is True


def test_is_authorized_handles_non_ascii_without_raising():
    assert mw.is_authorized("clé", "secret") is False
    assert mw.is_authorized("clé", "clé") is True


def test_extract_api_key_precedence():
    assert mw.extract_api_key({"X-API-Key": "a", "Authorization": "Bearer b"}, {}) == "a"
    assert mw.extract_api_key({"Authorization": "Bearer b"}, {"api_key": "c"}) == "b"
    assert mw.extract_api_key({}, {"api_key": "c"}) == "c"
    assert mw.extract_api_key({"Authorization": "Basic zzz"}, {}) == ""
    assert mw.extract_api_key({}, {}) == ""
    assert mw.extract_api_key({}, {"api_key": None}) == ""  # type: ignore[dict-item]


def test_extract_api_key_is_case_insensitive_on_headers():
    assert mw.extract_api_key({"x-api-key": "lower"}, {}) == "lower"
    assert mw.extract_api_key({"AUTHORIZATION": "Bearer tok"}, {}) == "tok"


# ---------- CORS ----------

def test_cors_wildcard_without_auth_keeps_legacy_behaviour():
    headers = mw.cors_headers(make_config())
    assert headers["Access-Control-Allow-Origin"] == "*"
    assert "Vary" not in headers
    assert "X-API-Key" in headers["Access-Control-Allow-Headers"]


def test_cors_wildcard_is_dropped_once_auth_is_enabled():
    assert mw.cors_headers(make_config(api_key="secret")) == {}


def test_cors_explicit_origin_is_echoed_with_vary():
    headers = mw.cors_headers(make_config(api_key="secret", cors_origin="https://ops.example.com"))
    assert headers["Access-Control-Allow-Origin"] == "https://ops.example.com"
    assert headers["Vary"] == "Origin"
    assert "X-API-Key" in headers["Access-Control-Allow-Headers"]
    assert set(headers["Access-Control-Allow-Headers"].split(", ")) >= {"Content-Type", "Authorization"}


def test_cors_empty_origin_means_wildcard():
    assert mw.cors_headers(make_config(cors_origin=""))["Access-Control-Allow-Origin"] == "*"


# ---------- client IP ----------

def test_client_ip_ignores_port_and_honours_forwarded_for():
    assert mw.client_ip(None, "198.51.100.7:4444") == "198.51.100.7"
    # Public peer is untrusted: forged X-Forwarded-For is ignored.
    assert mw.client_ip("203.0.113.5, 10.0.0.1", "198.51.100.7:4444") == "198.51.100.7"
    # Private/loopback peer is trusted: X-Forwarded-For is walked right-to-left.
    assert mw.client_ip("203.0.113.5, 10.0.0.1", "10.0.0.2:4444") == "203.0.113.5"
    assert mw.client_ip(None, "198.51.100.7") == "198.51.100.7"
    assert mw.client_ip(None, "[::1]:5000") == "::1"
    assert mw.client_ip(None, "::1") == "::1"
    assert mw.client_ip(None, None) == ""


# ---------- rate limiter ----------

def test_rate_limiter_fixed_window_per_ip(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    limiter = mw.RateLimiter(2)
    assert [limiter.allow("a"), limiter.allow("a"), limiter.allow("a")] == [True, True, False]
    assert limiter.allow("b") is True  # other IP has its own budget
    clock["now"] += 59
    assert limiter.allow("a") is False  # same window
    clock["now"] += 1
    assert limiter.allow("a") is True  # window expired


def test_rate_limiter_unlimited_when_zero():
    limiter = mw.RateLimiter(0)
    assert all(limiter.allow("a") for _ in range(1000))
    assert limiter._hits == {}  # nothing tracked when disabled


def test_rate_limiter_resets_table_when_too_many_sources():
    # Same semantics as go-debug-agent: the table is reset once it holds MORE
    # than 10000 entries, i.e. on the call after the cap has been exceeded.
    limiter = mw.RateLimiter(5)
    for i in range(mw.RATE_LIMIT_TABLE_CAP + 1):
        limiter.allow(f"10.{i // 256}.{i % 256}.1")
    assert len(limiter._hits) == mw.RATE_LIMIT_TABLE_CAP + 1
    limiter.allow("192.0.2.1")  # triggers the reset
    assert len(limiter._hits) == 1
    assert limiter.allow("192.0.2.1")  # survives the reset


# ---------- body limit ----------

def test_read_limited_rejects_oversized_stream_without_content_length():
    with pytest.raises(mw.HttpError) as exc:
        mw.read_limited(io.BytesIO(b"x" * 200).read, 64)
    assert (exc.value.status, exc.value.payload) == (413, {"error": "request body too large"})


def test_read_limited_accepts_body_at_the_limit():
    assert mw.read_limited(io.BytesIO(b"x" * 64).read, 64) == b"x" * 64


def test_read_limited_unlimited_when_zero():
    data = b"y" * (mw._READ_CHUNK_BYTES * 2 + 3)
    assert mw.read_limited(io.BytesIO(data).read, 0) == data


def test_content_length_short_circuits_without_reading():
    read_calls = []

    def read(n):
        read_calls.append(n)
        return b""

    with pytest.raises(mw.HttpError) as exc:
        mw.RequestGuard(make_config(max_body_bytes=64)).decode_json_sync(read, "65")
    assert exc.value.status == 413
    assert read_calls == []  # rejected on the header alone


def test_parse_json_object_rejects_malformed_and_non_objects():
    for raw in (b"", b"{not json", b"[1, 2]", b'"string"', b"null"):
        with pytest.raises(mw.HttpError) as exc:
            mw.parse_json_object(raw)
        assert (exc.value.status, exc.value.message) == (400, "invalid JSON body")


def test_parse_json_object_accepts_object():
    assert mw.parse_json_object(b'{"message": "hi"}') == {"message": "hi"}


@pytest.mark.anyio
async def test_read_limited_async_rejects_oversized_stream():
    async def chunks():
        yield b"x" * 40
        yield b"x" * 40

    with pytest.raises(mw.HttpError) as exc:
        await mw.read_limited_async(chunks(), 64)
    assert exc.value.status == 413

    async def small():
        yield b'{"a": 1}'

    assert await mw.read_limited_async(small(), 64) == b'{"a": 1}'


def test_request_guard_check_auth_and_rate_limit():
    guard = mw.RequestGuard(make_config(api_key="k", rate_limit_per_minute=1))
    with pytest.raises(mw.HttpError) as exc:
        guard.check_auth({}, {})
    assert exc.value.status == 401
    guard.check_auth({}, {"api_key": "k"})
    guard.check_rate_limit({}, "1.2.3.4")
    with pytest.raises(mw.HttpError) as exc:
        guard.check_rate_limit({}, "1.2.3.4")
    assert exc.value.status == 429


def test_no_ggcode_banner_on_import(capsys):
    import importlib, sys
    for name in [m for m in sys.modules if m == "debug_agent" or m.startswith("debug_agent.")]:
        del sys.modules[name]
    importlib.import_module("debug_agent")
    assert capsys.readouterr().out == ""
