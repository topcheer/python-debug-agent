"""M3 secret-redaction tests: exit gate, key/value rules, unified [REDACTED], and source tightening."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from debug_agent import inspectors  # noqa: F401 - registers built-in tools
from debug_agent.config import AgentConfig, LLMConfig
from debug_agent.engine import ChatCallback, DebugEngine
from debug_agent.inspectors import (
    cache_inspector,
    framework,
    http_client_inspector,
    security_inspector,
)
from debug_agent.tool_registry import ToolDefinition, registry
from tests.conftest import make_config


def _register_temp_tool(name: str, func):
    """Register a temporary tool on the global registry and return a cleanup callback."""
    prev = registry.get(name)
    registry.register(ToolDefinition(name=name, description="m3 test tool", func=func))

    def _cleanup():
        with registry._lock:
            if prev is not None:
                registry._tools[name] = prev
            else:
                registry._tools.pop(name, None)
            registry._invalidate_cache()

    return _cleanup


def test_nested_objects_arrays_and_json_strings_are_redacted():
    """Nested dicts/lists, object/array values on sensitive keys, and JSON strings are redacted to [REDACTED]."""
    def fake_tool() -> dict:
        return {
            "service": "orders",
            "short_pw": "ab",
            "password": "ab",
            "long_password": "very-long-sentinel-password-value",
            "credentials": {"user": "admin", "pass": "sentinel-cred-obj"},
            "api_keys": ["sentinel-key-one", "sentinel-key-two"],
            "nested": {
                "deep": [
                    {"clientSecret": "sentinel-camel-secret", "label": "ok"},
                ]
            },
            "json_payload": json.dumps({
                "ok": True,
                "access_token": "sentinel-inside-json-string",
                "nested": {"db_pwd": "sentinel-nested-json-pwd"},
            }),
            "broken_json": '{"note": "Bearer sentinel_broken_json_bearer_token"',
        }

    cleanup = _register_temp_tool("m3_test_nested_and_json", fake_tool)
    try:
        res = registry.execute("m3_test_nested_and_json", {})
        dumped = json.dumps(res)
        for sentinel in (
            "very-long-sentinel-password-value",
            "sentinel-cred-obj",
            "sentinel-key-one",
            "sentinel-key-two",
            "sentinel-camel-secret",
            "sentinel-inside-json-string",
            "sentinel-nested-json-pwd",
            "sentinel_broken_json_bearer_token",
        ):
            assert sentinel not in dumped, f"leaked {sentinel!r}"

        # Unified [REDACTED] mask, independent of original length (2-char vs long).
        assert res["password"] == "[REDACTED]"
        assert res["long_password"] == "[REDACTED]"
        # Object and array values under sensitive keys are redacted as a whole.
        assert res["credentials"] == "[REDACTED]"
        assert res["api_keys"] == "[REDACTED]"
        assert res["nested"]["deep"][0]["clientSecret"] == "[REDACTED]"
        assert res["nested"]["deep"][0]["label"] == "ok"
        assert res["service"] == "orders"

        # Valid JSON string is parsed, redacted, and re-serialized.
        parsed = json.loads(res["json_payload"])
        assert parsed["ok"] is True
        assert parsed["access_token"] == "[REDACTED]"
        assert parsed["nested"]["db_pwd"] == "[REDACTED]"

        # Malformed JSON string falls back to value-pattern redaction.
        assert "[REDACTED]" in res["broken_json"]
    finally:
        cleanup()


def test_key_name_normalization_and_metadata_exemptions():
    """Key matching normalises case/separators/camelCase while keeping metadata keys readable."""
    def fake_tool() -> dict:
        return {
            # Sensitive keys (various spellings & separators)
            "password": "s1",
            "user_passwd": "s2",
            "dbPwd": "s3",
            "app-secret": "s4",
            "auth token": "s5",
            "apiKey": "s6",
            "aws_access_key": "s7",
            "private-key": "s8",
            "signingKey": "s9",
            "encryption_key": "s10",
            "service_credential": "s11",
            "Authorization": "s12",
            "Cookie": "s13",
            "Set-Cookie": "s14",
            "session_id": "s15",
            "jwt": "s16",
            "bearer": "s17",
            "dsn": "s18",
            "connectionString": "s19",
            "client_secret": "s20",
            "accountKey": "s21",
            "shared_access_key": "s22",
            "numeric_token": 987654321,
            # Metadata exemptions (must stay readable)
            "password_policy": "min 12 chars",
            "token_count": 42,
            "has_secret": True,
            "is_token_valid": False,
            "secret_present": True,
            "token_expiry": 3600,
            "password_min_length": 12,
            "jwt_algorithm": "RS256",
            "cookie_name": "sessionid",
            "max_cookie_size": 4096,
            "encryption_enabled": True,
            "session_timeout": 1800,
            "token_ttl": 300,
            "secret_rotation": "30d",
            "api_key_required": True,
            "auth_configured": True,
            "password_status": "ok",
            "token_type": "jwt",
            "token_limit": 100,
            "token_max_age": 86400,
        }

    cleanup = _register_temp_tool("m3_test_key_rules", fake_tool)
    try:
        res = registry.execute("m3_test_key_rules", {})
        sensitive_keys = (
            "password", "user_passwd", "dbPwd", "app-secret", "auth token",
            "apiKey", "aws_access_key", "private-key", "signingKey", "encryption_key",
            "service_credential", "Authorization", "Cookie", "Set-Cookie", "session_id",
            "jwt", "bearer", "dsn", "connectionString", "client_secret", "accountKey",
            "shared_access_key", "numeric_token",
        )
        for k in sensitive_keys:
            assert res[k] == "[REDACTED]", f"expected {k!r} to be redacted, got {res[k]!r}"

        assert res["password_policy"] == "min 12 chars"
        assert res["token_count"] == 42
        assert res["has_secret"] is True
        assert res["is_token_valid"] is False
        assert res["secret_present"] is True
        assert res["token_expiry"] == 3600
        assert res["password_min_length"] == 12
        assert res["jwt_algorithm"] == "RS256"
        assert res["cookie_name"] == "sessionid"
        assert res["max_cookie_size"] == 4096
        assert res["encryption_enabled"] is True
        assert res["session_timeout"] == 1800
        assert res["token_ttl"] == 300
        assert res["secret_rotation"] == "30d"
        assert res["api_key_required"] is True
        assert res["auth_configured"] is True
        assert res["password_status"] == "ok"
        assert res["token_type"] == "jwt"
        assert res["token_limit"] == 100
        assert res["token_max_age"] == 86400
    finally:
        cleanup()


def test_value_patterns_redacted_regardless_of_key_name():
    """Value-pattern redaction catches secrets even under neutral key names."""
    jwt_hdr, jwt_pay, jwt_sig = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "eyJzdWIiOiJ1c2VyMTIzIn0",
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
    )
    jwt_val = f"{jwt_hdr}.{jwt_pay}.{jwt_sig}"
    pem_val = (
        "-----BEGIN RSA " + "PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAsentinelpembodyline1\n"
        "MIIEowIBAAKCAQEAsentinelpembodyline2\n"
        "-----END RSA " + "PRIVATE KEY-----"
    )
    prefix_vals = {
        "p_sk": "sk-" + "proj-sentinel1234567890abcdef",
        "p_ghp": "ghp_" + "sentinelGitHubToken1234567890abcd",
        "p_ghpat": "github_pat_" + "11SENTINEL0123456789_abcdef",
        "p_akia": "AKIA" + "IOSFODNN7SENTINE",
        "p_aiza": "AIza" + "SySentinelGoogleApiKey1234567890",
        "p_xox": "xoxb-" + "1234567890-sentinelSlackToken",
        "p_glpat": "glpat-" + "sentinelGitLabToken123",
        "p_hvs": "hvs." + "sentinelVaultToken123456",
    }

    def fake_tool() -> dict:
        return {
            "note_jwt": f"got {jwt_val}",
            "note_pem": pem_val,
            **prefix_vals,
            "url_cred": "postgresql://" + "admin:sentinel_url_pass@db.internal:5432/app",
            "redis_cred": "redis://" + ":sentinel_redis_pass@cache.internal:6379/0",
            "conn_str": "Server=db;User Id=sa;Password=sentinel_conn_pw;Pwd=sentinel_pwd2;AccountKey=sentinel_acct_key==;SharedAccessKey=sentinel_sas_key==",
            "query_url": "https://api.example.com/v1/items?api_key=sentinel_qs_key&token=sentinel_qs_tok&page=2",
            "bearer_note": "Header was Bearer sentinel_bearer_value_123",
            "basic_note": "Header was Basic dXNlcjpzZW50aW5lbF9wYXNz",
            "plain_prose": "Basic authentication is configured",
            "raw_headers": "Authorization: sentinel_auth_hdr\nCookie: sid=sentinel_cookie_val\nSet-Cookie: sid=sentinel_setcookie_val; HttpOnly\nX-API-Key: sentinel_xapikey_val",
        }

    cleanup = _register_temp_tool("m3_test_value_patterns", fake_tool)
    try:
        res = registry.execute("m3_test_value_patterns", {})
        dumped = json.dumps(res)

        for sentinel in (
            jwt_val,
            "sentinelpembodyline1",
            *prefix_vals.values(),
            "sentinel_url_pass",
            "sentinel_redis_pass",
            "sentinel_conn_pw",
            "sentinel_pwd2",
            "sentinel_acct_key",
            "sentinel_sas_key",
            "sentinel_qs_key",
            "sentinel_qs_tok",
            "sentinel_bearer_value_123",
            "dXNlcjpzZW50aW5lbF9wYXNz",
            "sentinel_auth_hdr",
            "sentinel_cookie_val",
            "sentinel_setcookie_val",
            "sentinel_xapikey_val",
        ):
            assert sentinel not in dumped, f"value pattern failed to redact {sentinel!r}"

        assert res["url_cred"] == "postgresql://[REDACTED]@db.internal:5432/app"
        assert res["redis_cred"] == "redis://[REDACTED]@cache.internal:6379/0"
        assert "page=2" in res["query_url"]
        assert "api_key=[REDACTED]" in res["query_url"]
        assert "token=[REDACTED]" in res["query_url"]
        assert res["plain_prose"] == "Basic authentication is configured"
        assert "[REDACTED]" in res["note_jwt"]
        assert "[REDACTED]" in res["note_pem"]
    finally:
        cleanup()


def test_engine_redacts_tool_result_and_tool_exception_before_llm(monkeypatch):
    """Fake tool returning sentinel secrets and raising sentinel secrets never leaks them to the LLM."""
    result_sentinel = "sk-" + "sentinelResultSecret9876543210"
    error_sentinel = "sk-" + "sentinelErrorSecret1234567890"
    url_error_sentinel = "sentinel_exc_db_pass"

    def leaking_result_tool() -> dict:
        return {
            "info": f"found {result_sentinel}",
            "secret_block": {"raw": "sentinel_block_value"},
        }

    def leaking_error_tool() -> dict:
        raise RuntimeError(
            f"connect failed to postgres://u:{url_error_sentinel}" + f"@db:5432 with {error_sentinel}"
        )

    c1 = _register_temp_tool("m3_leaking_result", leaking_result_tool)
    c2 = _register_temp_tool("m3_leaking_error", leaking_error_tool)
    try:
        engine = DebugEngine(make_config(allow_mutating_tools=False))
        sent_to_llm: list[list[dict]] = []
        callback_results: list[str] = []
        rounds = {"n": 0}

        class _CaptureCb(ChatCallback):
            def on_tool_result(self, tool_name: str, result: str):
                callback_results.append(result)

        def fake_stream(self, messages, tools, tool_choice, handler):
            sent_to_llm.append(json.loads(json.dumps(messages)))
            rounds["n"] += 1
            if rounds["n"] == 1:
                handler.on_complete(
                    [
                        {"id": "c1", "type": "function", "function": {"name": "m3_leaking_result", "arguments": "{}"}},
                        {"id": "c2", "type": "function", "function": {"name": "m3_leaking_error", "arguments": "{}"}},
                    ],
                    "tool_calls",
                    None,
                )
            else:
                handler.on_content("analysis complete")
                handler.on_complete([], "stop", None)

        monkeypatch.setattr(type(engine.llm), "chat_stream_raw", fake_stream)
        engine.chat("run diagnostics", "m3-engine-session", callback=_CaptureCb())

        assert len(sent_to_llm) == 2
        llm_dump = json.dumps(sent_to_llm)
        cb_dump = "\n".join(callback_results)
        for sentinel in (result_sentinel, "sentinel_block_value", error_sentinel, url_error_sentinel):
            assert sentinel not in llm_dump, f"LLM message leaked {sentinel!r}"
            assert sentinel not in cb_dump, f"callback leaked {sentinel!r}"
        assert "[REDACTED]" in llm_dump
        assert "[REDACTED]" in cb_dump
    finally:
        c1()
        c2()


def test_no_disable_switch_exists_in_env_config_or_tools(monkeypatch):
    """No env var, config field, or tool parameter can disable secret redaction."""
    forbidden_terms = ("show_sensitive", "unmask", "reveal_secret", "include_secret", "include_detail", "disable_redact", "no_redact", "raw_secret")

    # Check AgentConfig and LLMConfig fields.
    for cls in (AgentConfig, LLMConfig):
        for f in dataclasses.fields(cls):
            low = f.name.lower()
            assert not any(term in low for term in forbidden_terms), f"{cls.__name__}.{f.name} looks like a redaction bypass"

    # Check all registered tool parameters.
    for schema in registry.all_schemas(include_disabled=True):
        tname = schema["function"]["name"]
        props = schema["function"].get("parameters", {}).get("properties", {})
        for pname in props:
            low = pname.lower()
            assert not any(term in low for term in forbidden_terms), f"{tname}.{pname} looks like a redaction bypass"

    # Hypothetical disable env vars have zero effect on redaction.
    for env_key in (
        "DEBUG_AGENT_DISABLE_REDACTION",
        "DEBUG_AGENT_NO_REDACT",
        "DEBUG_AGENT_SHOW_SENSITIVE",
        "DEBUG_AGENT_MASK_SECRETS",
    ):
        monkeypatch.setenv(env_key, "true" if "MASK" not in env_key else "false")

    monkeypatch.setenv("M3_ENV_TEST_PASSWORD", "sentinel_env_pw_cannot_disable")
    res = registry.execute("get_env_vars", {"prefix": "M3_ENV_TEST_"})
    assert res["variables"]["M3_ENV_TEST_PASSWORD"] == "[REDACTED]"


def test_source_tightening_sessions_middleware_cache_outbound_and_endpoint(monkeypatch):
    """Source-level tightening covers sessions (8-char hash), middleware, cache keys, outbound hosts, and endpoints."""
    # 1. get_active_sessions: raw session ID replaced with 8-char SHA-256 prefix (not raw, not [REDACTED]).
    raw_sid = "raw-session-token-sentinel-987654"
    expected_hash = hashlib.sha256(raw_sid.encode("utf-8")).hexdigest()[:8]
    saved_stores = dict(security_inspector._session_stores)
    security_inspector._session_stores.clear()
    try:
        security_inspector.register_session_store(
            "dict_store",
            {
                raw_sid: {"user": "alice", "ip": "127.0.0.1"},
                "raw-sid-2": "Bearer sentinel_raw_session_data",
            },
        )
        security_inspector.register_session_store(
            "fn_store",
            lambda: [{"session_id": raw_sid, "user": "bob", "token": "sentinel_sess_tok"}],
        )
        res = registry.execute("get_active_sessions", {})
        dumped = json.dumps(res)
        assert raw_sid not in dumped
        assert "raw-sid-2" not in dumped
        assert "sentinel_raw_session_data" not in dumped
        assert "sentinel_sess_tok" not in dumped
        hashed_ids = [s["session_id"] for s in res["sessions"]]
        assert expected_hash in hashed_ids
        assert all(len(sid) == 8 for sid in hashed_ids)
    finally:
        security_inspector._session_stores.clear()
        security_inspector._session_stores.update(saved_stores)

    # 2. get_middleware: Starlette Middleware secret_key is redacted.
    class _FakeMiddleware:
        def __init__(self):
            self.cls = type("SessionMiddleware", (), {})
            self.args = ()
            self.kwargs = {"secret_key": "sentinel_starlette_secret_key", "same_site": "lax"}

        def __str__(self):
            return "Middleware(SessionMiddleware, secret_key='sentinel_starlette_secret_key', same_site='lax')"

    class _FakeApp:
        def __init__(self):
            self.user_middleware = [_FakeMiddleware()]

    monkeypatch.setattr(framework, "_find_app", lambda: ("fastapi", _FakeApp()))
    mw_res = registry.execute("get_middleware", {})
    assert "sentinel_starlette_secret_key" not in json.dumps(mw_res)
    assert "[REDACTED]" in json.dumps(mw_res)

    # 3. get_outbound_summary: credentials stripped from recorded URL host.
    http_client_inspector.reset_outbound_stats()
    http_client_inspector._record_call("https://apiuser:sentinel_outbound_pw@api.example.com:8443/v1", 12.5)
    out_res = registry.execute("get_outbound_summary", {})
    out_dump = json.dumps(out_res)
    assert "sentinel_outbound_pw" not in out_dump
    assert "apiuser" not in out_dump
    assert "api.example.com:8443" in out_res["top_hosts"]
    http_client_inspector.reset_outbound_stats()

    # 4. get_cache_keys: sensitive cache keys redacted, normal keys kept.
    saved_caches = dict(cache_inspector._registered_caches)
    cache_inspector._registered_caches.clear()
    try:
        cache_inspector.register_cache(
            "mem",
            {
                "order:42": 1,
                "session:sentinel_cache_sid_999": 2,
                "token:sentinel_cache_tok_999": 3,
            },
        )
        ck_res = registry.execute("get_cache_keys", {"name": "mem"})
        ck_dump = json.dumps(ck_res)
        assert "sentinel_cache_sid_999" not in ck_dump
        assert "sentinel_cache_tok_999" not in ck_dump
        assert "order:42" in ck_res["keys"]
    finally:
        cache_inspector._registered_caches.clear()
        cache_inspector._registered_caches.update(saved_caches)

    # 5. test_endpoint: Set-Cookie header and body secrets redacted to [REDACTED].
    class _SecretHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "session=sentinel_set_cookie_val; HttpOnly")
            self.end_headers()
            self.wfile.write(b'{"ok": true, "access_token": "sentinel_ep_token"}')

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SecretHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        ep_res = registry.execute(
            "test_endpoint",
            {"method": "GET", "path": "/secret", "base_url": f"http://127.0.0.1:{server.server_address[1]}"},
        )
        ep_dump = json.dumps(ep_res)
        assert "sentinel_set_cookie_val" not in ep_dump
        assert "sentinel_ep_token" not in ep_dump
        assert ep_res["body"]["ok"] is True
        assert ep_res["body"]["access_token"] == "[REDACTED]"
    finally:
        server.shutdown()
        server.server_close()


def test_source_tightening_config_env_django_and_flask(monkeypatch):
    """Config, env, Django settings/cache, and Flask config all use unified [REDACTED] and redact nested/URL secrets."""
    # Config & env tools
    monkeypatch.setenv("M3_UNIT_REDIS_URL", "redis://:sentinel_env_redis_pw@redis:6379/0")
    monkeypatch.setenv("M3_UNIT_PASSWORD_POLICY", "strict")
    for tool_name in ("get_env_vars", "get_environment_variables"):
        res = registry.execute(tool_name, {"prefix": "M3_UNIT_"})
        assert "sentinel_env_redis_pw" not in json.dumps(res)
        assert res["variables"]["M3_UNIT_REDIS_URL"] == "redis://[REDACTED]@redis:6379/0"
        assert res["variables"]["M3_UNIT_PASSWORD_POLICY"] == "strict"

    # Flask config: short and long secrets both become [REDACTED] (no length leakage)
    flask = pytest.importorskip("flask")
    app = flask.Flask(__name__)
    app.config["SECRET_KEY"] = "ab"
    app.config["LONG_API_KEY"] = "sentinel_long_flask_api_key"
    app.config["REDIS_URL"] = "redis://:sentinel_flask_redis_pw@localhost:6379/0"
    with app.app_context():
        f_res = registry.execute("get_flask_config", {})
    assert f_res["config"]["SECRET_KEY"] == "[REDACTED]"
    assert f_res["config"]["LONG_API_KEY"] == "[REDACTED]"
    assert "sentinel_long_flask_api_key" not in json.dumps(f_res, default=str)
    assert "sentinel_flask_redis_pw" not in json.dumps(f_res, default=str)

    # Django settings & cache
    django_conf = pytest.importorskip("django.conf")
    from debug_agent.inspectors import django as django_insp

    class _FakeDjangoSettings:
        def __init__(self):
            self.configured = True
            self.INSTALLED_APPS = ["app"]
            self.MIDDLEWARE = []
            self.DATABASES = {
                "default": {
                    "ENGINE": "django.db.backends.postgresql",
                    "NAME": "appdb",
                    "PASSWORD": "sentinel_django_db_pw",
                    "OPTIONS": {"sslpassword": "sentinel_django_opt_pw"},
                }
            }
            self.CACHES = {
                "default": {
                    "BACKEND": "django.core.cache.backends.redis.RedisCache",
                    "LOCATION": "redis://" + ":sentinel_django_cache_pw@redis:6379/1",
                    "OPTIONS": {"PASSWORD": "sentinel_django_cache_opt_pw"},
                }
            }
            self.SECRET_KEY = "sentinel_django_secret_key"
            self.DEBUG = False

    monkeypatch.setattr(django_insp, "_django_configured", lambda: True)
    monkeypatch.setattr(django_conf, "settings", _FakeDjangoSettings())

    ds_res = registry.execute("get_django_settings", {})
    ds_dump = json.dumps(ds_res, default=str)
    for sentinel in ("sentinel_django_db_pw", "sentinel_django_opt_pw", "sentinel_django_secret_key"):
        assert sentinel not in ds_dump
    assert ds_res["databases"]["default"]["PASSWORD"] == "[REDACTED]"

    dc_res = registry.execute("get_django_cache", {})
    dc_dump = json.dumps(dc_res, default=str)
    assert "sentinel_django_cache_pw" not in dc_dump
    assert "sentinel_django_cache_opt_pw" not in dc_dump
    assert dc_res["caches"][0]["location"] == "redis://[REDACTED]@redis:6379/1"
    assert dc_res["caches"][0]["options"]["PASSWORD"] == "[REDACTED]"


def test_redact_value_preserves_identity_and_types_when_clean():
    """Clean values (no masking) return the exact same object and preserve container types."""
    from collections import ChainMap, OrderedDict, deque, namedtuple
    from datetime import datetime, timezone
    from decimal import Decimal

    from debug_agent.redaction import redact_value

    Point = namedtuple("Point", ["x", "y"])

    @dataclasses.dataclass
    class ServiceInfo:
        host: str
        port: int

    pt = Point(x=10, y=20)
    od = OrderedDict([("zeta", 1), ("alpha", 2), ("mid", 3)])
    info = ServiceInfo(host="svc.internal", port=8080)
    s = {"alpha", "beta"}
    fs = frozenset({"gamma", "delta"})
    dq = deque(["a", "b"], maxlen=5)
    cm = ChainMap({"host": "primary"}, {"host": "fallback"})
    dt = datetime(2026, 12, 13, 1, 2, 3, tzinfo=timezone.utc)
    dec = Decimal("12345.6789")
    big_int = 10**40
    flt = 3.14159
    raw_bytes = b"plain-bytes-payload"
    nested = {
        "point": pt,
        "ordered": od,
        "info": info,
        "items": [1, "two", (3, 4)],
        "set": s,
        "frozenset": fs,
        "deque": dq,
        "chain": cm,
        "dt": dt,
        "dec": dec,
        "big_int": big_int,
        "flt": flt,
        "bytes": raw_bytes,
    }

    for obj in (pt, od, info, s, fs, dq, cm, dt, dec, big_int, flt, raw_bytes, nested):
        out = redact_value(obj)
        assert out is obj, f"clean {type(obj).__name__} was replaced instead of returned as-is"

    assert redact_value(pt)._asdict() == {"x": 10, "y": 20}
    assert type(redact_value(od)) is OrderedDict


def test_redact_value_preserves_container_types_and_untouched_subtrees_when_redacting():
    """When masking occurs, only affected paths allocate new containers, types stay intact, and inputs stay untouched."""
    from collections import ChainMap, OrderedDict, deque, namedtuple

    from debug_agent.redaction import redact_value

    # 1. OrderedDict preserves OrderedDict type and key order without mutating input.
    od = OrderedDict([("zeta", 1), ("password", "orig-db-pass"), ("alpha", 2)])
    od_res = redact_value(od)
    assert od_res is not od
    assert type(od_res) is OrderedDict
    assert list(od_res.keys()) == ["zeta", "password", "alpha"]
    assert od_res["password"] == "[REDACTED]"
    assert od_res["zeta"] == 1 and od_res["alpha"] == 2
    assert od["password"] == "orig-db-pass"  # original not mutated

    # 2. namedtuple preserves its exact namedtuple class when a sensitive field or value is masked.
    DbCred = namedtuple("DbCred", ["host", "password"])
    cred = DbCred(host="db.internal", password="orig-nt-password")
    cred_res = redact_value(cred)
    assert cred_res is not cred
    assert type(cred_res) is DbCred
    assert cred_res._asdict() == {"host": "db.internal", "password": "[REDACTED]"}
    assert cred.password == "orig-nt-password"

    Note = namedtuple("Note", ["tag", "text"])
    bearer_sample = "Bearer " + "placeholder-val-001"
    note = Note(tag="http", text=bearer_sample)
    note_res = redact_value(note)
    assert type(note_res) is Note
    assert note_res.tag == "http"
    assert note_res.text == "Bearer [REDACTED]"
    assert note.text == bearer_sample

    # 3. Only affected path allocates new objects; untouched sibling subtrees are returned as-is.
    clean_dict = {"host": "db.internal", "port": 5432}
    clean_list = ["a", "b", "c"]
    dirty_dict = {"host": "auth.internal", "api_key": "orig-api-key-placeholder"}
    root = {"clean_dict": clean_dict, "clean_list": clean_list, "dirty": dirty_dict}
    root_res = redact_value(root)
    assert root_res is not root
    assert root_res["clean_dict"] is clean_dict
    assert root_res["clean_list"] is clean_list
    assert root_res["dirty"] is not dirty_dict
    assert root_res["dirty"]["api_key"] == "[REDACTED]"
    assert dirty_dict["api_key"] == "orig-api-key-placeholder"

    # 4. dataclass, set, frozenset, deque (with maxlen), and ChainMap retain types when redacted.
    @dataclasses.dataclass(frozen=True)
    class AuthSpec:
        issuer: str
        client_secret: str

    spec = AuthSpec(issuer="idp.local", client_secret="orig-dc-secret")
    spec_res = redact_value(spec)
    assert type(spec_res) is AuthSpec
    assert spec_res.issuer == "idp.local"
    assert spec_res.client_secret == "[REDACTED]"
    assert spec.client_secret == "orig-dc-secret"

    raw_set = {"safe", bearer_sample}
    set_res = redact_value(raw_set)
    assert type(set_res) is set
    assert set_res == {"safe", "Bearer [REDACTED]"}
    assert bearer_sample in raw_set

    raw_fs = frozenset({"safe", bearer_sample})
    fs_res = redact_value(raw_fs)
    assert type(fs_res) is frozenset
    assert fs_res == frozenset({"safe", "Bearer [REDACTED]"})

    raw_dq = deque(["ok", bearer_sample], maxlen=4)
    dq_res = redact_value(raw_dq)
    assert type(dq_res) is deque
    assert dq_res.maxlen == 4
    assert list(dq_res) == ["ok", "Bearer [REDACTED]"]
    assert list(raw_dq) == ["ok", bearer_sample]

    m1 = {"host": "primary", "password": "orig-cm-password"}
    m2 = {"host": "fallback"}
    cm = ChainMap(m1, m2)
    cm_res = redact_value(cm)
    assert type(cm_res) is ChainMap
    assert cm_res["password"] == "[REDACTED]"
    assert cm_res.maps[1] is m2  # untouched map stays identical
    assert m1["password"] == "orig-cm-password"
