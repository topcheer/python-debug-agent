"""get_http_client_config and get_dns_info - mirrors inspector_httpconfig_test.go."""

from __future__ import annotations

import socket
import time

import pytest

from debug_agent import inspectors  # noqa: F401 - registers the built-in tools
from debug_agent.inspectors import http_client_config as hcc
from debug_agent.tool_registry import registry

HTTP_CONFIG_KEYS = {
    "platform",
    "client",
    "connect_timeout_ms",
    "tls_handshake_timeout_ms",
    "response_header_timeout_ms",
    "read_timeout_ms",
    "write_timeout_ms",
    "overall_request_timeout_ms",
    "keep_alive",
    "keep_alive_timeout_ms",
    "max_idle_connections",
    "max_idle_connections_per_host",
    "max_connections_per_host",
    "proxy",
    "follows_redirects",
    "max_redirects",
    "tls",
    "notes",
    "warnings",
}

DNS_KEYS = {
    "hostname",
    "resolved_ips",
    "resolution_time_ms",
    "resolution_time",
    "nameservers",
    "search_domains",
    "resolver_options",
    "resolver_config_path",
    "error",
    "warnings",
}


def _warnings(result: dict) -> str:
    return "\n".join(result["warnings"])


# ---------- get_http_client_config ----------


def test_http_client_config_defaults_via_registry():
    result = registry.execute("get_http_client_config", {})
    assert set(result) == HTTP_CONFIG_KEYS
    assert result["client"].startswith("urllib.request")
    assert result["platform"]
    # urllib / http.client: no timeout of its own, no overall timeout, no pool.
    for key in (
        "tls_handshake_timeout_ms",
        "response_header_timeout_ms",
        "write_timeout_ms",
        "overall_request_timeout_ms",
        "keep_alive_timeout_ms",
        "max_idle_connections",
        "max_idle_connections_per_host",
        "max_connections_per_host",
    ):
        assert result[key] is None, key
    assert result["keep_alive"] is False  # urllib sends 'Connection: close'
    assert result["follows_redirects"] is True
    assert result["max_redirects"] == 10
    assert result["proxy"]["mode"] in ("env", "none")
    assert set(result["proxy"]) == {"mode", "http", "https", "no_proxy"}
    assert set(result["tls"]) == {"min_version", "insecure_skip_verify"}
    assert result["tls"]["insecure_skip_verify"] is False
    assert result["tls"]["min_version"]  # e.g. 'TLSv1_2'
    assert result["notes"] and all(isinstance(n, str) for n in result["notes"])


def test_http_client_config_warns_about_missing_timeouts(monkeypatch):
    monkeypatch.setattr(hcc.socket, "getdefaulttimeout", lambda: None)
    result = registry.execute("get_http_client_config", {})
    assert result["connect_timeout_ms"] is None and result["read_timeout_ms"] is None
    assert "No overall request timeout: a hung downstream blocks the caller until the OS gives up" in result["warnings"]
    assert "No connect timeout" in result["warnings"]
    assert "No response timeout: a server that accepts the connection and never answers hangs the call" in result["warnings"]
    # The unbounded pool is disclosed as a note, never as a warning.
    assert any("unbounded" in n for n in result["notes"])
    assert not any("unbounded" in w for w in result["warnings"])


def test_http_client_config_reads_the_process_wide_default_timeout(monkeypatch):
    monkeypatch.setattr(hcc.socket, "getdefaulttimeout", lambda: 30)
    result = registry.execute("get_http_client_config", {})
    assert result["connect_timeout_ms"] == 30000 and result["read_timeout_ms"] == 30000
    warnings = _warnings(result)
    assert "No overall request timeout" in warnings
    assert "No connect timeout" not in warnings
    assert "No response timeout" not in warnings
    assert any("socket.getdefaulttimeout()" in n for n in result["notes"])


def test_http_client_config_proxy_from_environment_is_redacted(monkeypatch):
    monkeypatch.setattr(
        hcc.urllib.request,
        "getproxies",
        lambda: {"http": "http://user:secret@proxy:3128", "no": "localhost,127.0.0.1"},
    )
    monkeypatch.setattr(hcc.urllib.request, "getproxies_environment", lambda: {"http": "x"})
    result = registry.execute("get_http_client_config", {})
    assert result["proxy"] == {"mode": "env", "http": "http://[REDACTED]@proxy:3128", "https": None, "no_proxy": "localhost,127.0.0.1"}
    assert "secret" not in str(result)

    monkeypatch.setattr(hcc.urllib.request, "getproxies", lambda: {})
    assert registry.execute("get_http_client_config", {})["proxy"]["mode"] == "none"


def test_http_client_config_tls_warning_when_verification_is_off(monkeypatch):
    class _FakeContext:
        minimum_version = "TLSv1_0"
        verify_mode = hcc.ssl.CERT_NONE

    monkeypatch.setattr(hcc.ssl, "create_default_context", lambda: _FakeContext())
    result = registry.execute("get_http_client_config", {})
    assert result["tls"] == {"min_version": "TLSv1_0", "insecure_skip_verify": True}
    assert "TLS certificate verification is disabled on the default client" in result["warnings"]


def test_http_client_config_never_fails_on_optional_clients(monkeypatch):
    def broken(name, *args, **kwargs):
        if name in ("requests", "httpx"):
            raise ImportError(f"{name} removed for this test")
        return real_import(name, *args, **kwargs)

    import builtins

    real_import = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", broken)
    result = registry.execute("get_http_client_config", {})
    assert "error" not in result
    assert not any("requests is installed" in n or "httpx is installed" in n for n in result["notes"])


# ---------- get_dns_info ----------


def _write_resolv_conf(tmp_path, content: str) -> str:
    path = tmp_path / "resolv.conf"
    path.write_text(content, encoding="utf-8")
    return str(path)


def test_parse_resolv_conf(tmp_path):
    path = _write_resolv_conf(
        tmp_path,
        "# comment\n; another comment\nnameserver 10.96.0.10   # inline\n"
        "search default.svc.cluster.local svc.cluster.local\ndomain example.org\n"
        "options ndots:5 timeout:2 attempts:2 rotate\nbogus\n",
    )
    cfg = hcc.parse_resolv_conf(path)
    assert cfg is not None
    assert cfg["nameservers"] == ["10.96.0.10"]
    # "domain" is appended after the explicit search list
    assert cfg["search_domains"] == ["default.svc.cluster.local", "svc.cluster.local", "example.org"]
    assert cfg["options"] == {"ndots": 5, "timeout": 2, "attempts": 2, "rotate": ""}
    assert cfg["path"] == path
    assert hcc.parse_resolv_conf(str(tmp_path / "missing")) is None


def test_dns_info_reports_resolver_config_and_lookup(monkeypatch, tmp_path):
    monkeypatch.setattr(hcc, "RESOLV_CONF_PATH", _write_resolv_conf(
        tmp_path,
        "nameserver 10.96.0.10\nsearch default.svc.cluster.local svc.cluster.local\noptions ndots:5\n",
    ))
    result = registry.execute("get_dns_info", {})
    assert set(result) >= DNS_KEYS
    assert result["error"] is None, result
    assert result["hostname"] == "localhost"
    assert result["resolved_ips"], "localhost must resolve"
    assert any(ip.startswith("127.") or ip == "::1" for ip in result["resolved_ips"]), result["resolved_ips"]
    assert isinstance(result["resolution_time_ms"], float) and result["resolution_time_ms"] >= 0
    assert result["resolution_time"].endswith("ms")
    assert result["nameservers"] == ["10.96.0.10"]
    assert result["search_domains"] == ["default.svc.cluster.local", "svc.cluster.local"]
    assert result["resolver_options"] == {"ndots": 5}
    assert result["resolver_config_path"].endswith("resolv.conf")
    assert "ndots=5 with 2 search domains: every external name may cost several lookups (typical in Kubernetes)" in _warnings(result)
    # The hostname parameter is honoured and defaults to localhost.
    assert registry.execute("get_dns_info", {"hostname": "127.0.0.1"})["resolved_ips"] == ["127.0.0.1"]


def test_dns_info_unknown_host_is_an_error_not_a_crash(monkeypatch, tmp_path):
    monkeypatch.setattr(hcc, "RESOLV_CONF_PATH", _write_resolv_conf(tmp_path, "nameserver 127.0.0.1\n"))
    result = registry.execute("get_dns_info", {"hostname": "this-host-does-not-exist.invalid"})
    assert result["error"], result
    assert result["resolved_ips"] is None
    assert "Exception" not in result["error"] and "Traceback" not in result["error"]


def test_dns_info_missing_resolv_conf_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(hcc, "RESOLV_CONF_PATH", str(tmp_path / "nope.conf"))
    result = registry.execute("get_dns_info", {})
    assert result["nameservers"] is None and result["resolver_config_path"] is None
    assert any("resolver configuration is not reported" in n for n in result["notes"])


def test_dns_lookup_is_bounded_by_a_timeout(monkeypatch):
    def slow_getaddrinfo(*args, **kwargs):
        time.sleep(3)
        return []

    monkeypatch.setattr(hcc.socket, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.setattr(hcc, "DNS_LOOKUP_TIMEOUT_SECONDS", 0.3)
    started = time.perf_counter()
    result = registry.execute("get_dns_info", {"hostname": "slow.example"})
    elapsed = time.perf_counter() - started
    assert elapsed < 2.5, f"the lookup was not bounded: {elapsed:.1f}s"
    assert result["resolved_ips"] is None
    assert result["error"] == "DNS lookup of 'slow.example' did not finish within 0.3 s"
    assert result["resolution_time_ms"] >= 300


def test_dns_lookup_uses_getaddrinfo_without_connecting(monkeypatch):
    seen: dict = {}

    def fake_getaddrinfo(host, port, *args, **kwargs):
        seen.update(host=host, port=port)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]

    def no_connect(*args, **kwargs):
        raise AssertionError("get_dns_info must not open a connection")

    monkeypatch.setattr(hcc.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(hcc.socket, "create_connection", no_connect)
    result = registry.execute("get_dns_info", {"hostname": "example.test"})
    assert seen["host"] == "example.test" and seen["port"] is None
    assert result["resolved_ips"] == ["127.0.0.1"]  # deduplicated
    assert result["error"] is None
