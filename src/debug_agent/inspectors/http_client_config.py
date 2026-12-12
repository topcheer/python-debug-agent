"""Default outbound HTTP client configuration and DNS resolver diagnostics.

Answers "what are the effective defaults of the default HTTP client, and can a
hung downstream hang this process forever?" from the standard library's own
defaults (``socket``, ``urllib.request``, ``http.client``, ``ssl``), and reports
how the system resolver is configured. Nothing here opens a connection:
``get_http_client_config`` only reads defaults, ``get_dns_info`` performs a
single address lookup.
"""

from __future__ import annotations

import concurrent.futures
import re
import socket
import ssl
import sys
import time
import urllib.request
from typing import Any

from debug_agent.redaction import redact_string
from debug_agent.tool_registry import ToolParam, debug_tool

# /etc/resolv.conf on Linux and macOS. Module-level so tests can point it at a fixture.
RESOLV_CONF_PATH = "/etc/resolv.conf"
# Upper bound on the address lookup: a stuck resolver must not hang the agent.
DNS_LOOKUP_TIMEOUT_SECONDS = 5.0

CLIENT = "urllib.request default opener (http.client) + ssl.create_default_context()"
UNBOUNDED_POOL_NOTE = "The per-host connection pool is unbounded"

WARN_NO_OVERALL_TIMEOUT = (
    "No overall request timeout: a hung downstream blocks the caller until the OS gives up"
)
WARN_NO_CONNECT_TIMEOUT = "No connect timeout"
WARN_NO_RESPONSE_TIMEOUT = (
    "No response timeout: a server that accepts the connection and never answers hangs the call"
)
WARN_INSECURE_TLS = "TLS certificate verification is disabled on the default client"


def _redact_proxy(url: Any) -> Any:
    """Strip credentials from a proxy URL before it reaches the model."""
    if not isinstance(url, str) or not url:
        return url
    return redact_string(url)


def _tls_version_name(version: Any) -> str | None:
    """``TLSVersion.TLSv1_2`` -> ``TLSv1_2``; anything unexpected -> its str()."""
    if version is None:
        return None
    return getattr(version, "name", None) or str(version)


def _requests_notes(notes: list[str]) -> None:
    """Document the defaults of popular optional clients; never import-fail."""
    try:
        import requests  # type: ignore
        from requests.adapters import DEFAULT_POOLSIZE

        notes.append(
            "requests is installed (not the default client): a Session pools "
            f"{DEFAULT_POOLSIZE} connections per host (pool_maxsize), requests.get() has no "
            "timeout unless one is passed and follows at most 30 redirects"
        )
    except Exception:
        pass
    try:
        import httpx  # type: ignore  # noqa: F401

        notes.append(
            "httpx is installed (not the default client): httpx.Client() defaults to a 5 s "
            "timeout, max_connections=100, max_keepalive_connections=20, follow_redirects=False "
            "and honours *_proxy environment variables (trust_env=True)"
        )
    except Exception:
        pass


def default_http_client_config() -> dict[str, Any]:
    """Collect the stdlib defaults. Pure inspection: no network I/O."""
    notes: list[str] = []
    warnings: list[str] = []

    result: dict[str, Any] = {
        "platform": sys.platform,
        "client": CLIENT,
        "connect_timeout_ms": None,
        "tls_handshake_timeout_ms": None,
        "response_header_timeout_ms": None,
        "read_timeout_ms": None,
        "write_timeout_ms": None,
        "overall_request_timeout_ms": None,
        "keep_alive": False,
        "keep_alive_timeout_ms": None,
        "max_idle_connections": None,
        "max_idle_connections_per_host": None,
        "max_connections_per_host": None,
        "proxy": {"mode": "unknown", "http": None, "https": None, "no_proxy": None},
        "follows_redirects": True,
        "max_redirects": None,
        "tls": {"min_version": None, "insecure_skip_verify": None},
        "notes": notes,
        "warnings": warnings,
    }

    # --- timeouts -----------------------------------------------------------
    # http.client sets none of its own; socket.getdefaulttimeout() is a process-wide
    # value applied to both the connect and the read phase of every socket.
    default_timeout = socket.getdefaulttimeout()
    if default_timeout is not None:
        timeout_ms = int(round(default_timeout * 1000))
        result["connect_timeout_ms"] = timeout_ms
        result["read_timeout_ms"] = timeout_ms
        notes.append(
            "connect/read timeouts come from socket.getdefaulttimeout() "
            f"({default_timeout:g} s), a process-wide setting the application may have changed"
        )
    else:
        notes.append(
            "socket.getdefaulttimeout() is None and http.client sets no timeout of its own: "
            "connecting and reading wait forever unless the caller passes a timeout"
        )
    notes.append(
        "http.client has no separate TLS handshake, response-header or write timeout; "
        "urllib.request has no overall request timeout"
    )
    if result["overall_request_timeout_ms"] is None:
        warnings.append(WARN_NO_OVERALL_TIMEOUT)
    if result["connect_timeout_ms"] is None:
        warnings.append(WARN_NO_CONNECT_TIMEOUT)
    if result["response_header_timeout_ms"] is None and result["read_timeout_ms"] is None:
        warnings.append(WARN_NO_RESPONSE_TIMEOUT)

    # --- keep-alive / pool ---------------------------------------------------
    # urllib.request.AbstractHTTPHandler sends "Connection: close" on every request,
    # so the default client has no pool at all.
    notes.append(
        "urllib.request sends 'Connection: close' on every request: there is no keep-alive "
        "pool and nothing bounds the number of concurrent connections"
    )
    notes.append(UNBOUNDED_POOL_NOTE)

    # --- proxy ----------------------------------------------------------------
    proxies = _safe_proxies()
    proxy = result["proxy"]
    if proxies:
        proxy["mode"] = "env"
        proxy["http"] = _redact_proxy(proxies.get("http"))
        proxy["https"] = _redact_proxy(proxies.get("https"))
        proxy["no_proxy"] = _redact_proxy(proxies.get("no"))
        if sys.platform == "darwin" and not urllib.request.getproxies_environment():
            notes.append(
                "no *_proxy environment variables are set; the proxies above come from the "
                "macOS system configuration, which urllib.request also honours"
            )
    else:
        proxy["mode"] = "none"
    notes.append(
        "proxy settings read from urllib.request.getproxies(): *_proxy environment variables, or "
        "the OS proxy configuration (macOS, Windows) when none is set; a custom opener or a "
        "third-party client may differ"
    )

    # --- redirects ------------------------------------------------------------
    max_redirects = getattr(urllib.request.HTTPRedirectHandler, "max_redirections", None)
    if isinstance(max_redirects, int):
        result["max_redirects"] = max_redirects
    else:
        result["follows_redirects"] = None
        notes.append(
            "urllib.request.HTTPRedirectHandler.max_redirections is not an int; the redirect limit is unknown"
        )
    notes.append("redirect limit read from urllib.request.HTTPRedirectHandler.max_redirections")

    # --- TLS ------------------------------------------------------------------
    try:
        context = ssl.create_default_context()
        tls = result["tls"]
        tls["min_version"] = _tls_version_name(context.minimum_version)
        tls["insecure_skip_verify"] = context.verify_mode == ssl.CERT_NONE
        notes.append(
            "TLS defaults read from a fresh ssl.create_default_context() (certificate "
            "verification on, certificate and hostname checks enabled unless the application "
            "passes its own context)"
        )
        if tls["insecure_skip_verify"]:
            warnings.append(WARN_INSECURE_TLS)
    except Exception as exc:  # ssl may be unavailable or misbuilt
        notes.append(f"ssl default context could not be created ({type(exc).__name__}); TLS defaults are unknown")

    _requests_notes(notes)
    return result


def _safe_proxies() -> dict[str, str]:
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return {}
    return {str(k): str(v) for k, v in proxies.items()} if isinstance(proxies, dict) else {}


@debug_tool(
    "get_http_client_config",
    "Effective defaults of the runtime's default outbound HTTP client (urllib.request / http.client): "
    "connect/read/overall timeouts, keep-alive, pool limits, proxy, redirects and TLS, with warnings "
    "for missing timeouts; no network I/O",
)
def get_http_client_config() -> dict:
    return default_http_client_config()


# ─── DNS ──────────────────────────────────────────────────────────────────────


class LookupTimeout(Exception):
    """The address lookup did not finish within the allotted time."""


def _int_or_str(value: str) -> int | str:
    try:
        return int(value)
    except ValueError:
        return value


def parse_resolv_conf(path: str) -> dict[str, Any] | None:
    """Parse nameserver / search / domain / options lines of a resolv.conf.

    Comments start with ``#`` or ``;``. Returns ``None`` when the file cannot be
    read (missing, no permission, ...).
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            data = handle.read()
    except OSError:
        return None

    config: dict[str, Any] = {"nameservers": [], "search_domains": [], "options": {}, "path": path}
    for raw_line in data.splitlines():
        line = raw_line.strip()
        if not line or line[0] in "#;":
            continue
        line = re.split(r"[#;]", line, maxsplit=1)[0].strip()
        fields = line.split()
        if len(fields) < 2:
            continue
        keyword, values = fields[0], fields[1:]
        if keyword == "nameserver":
            config["nameservers"].append(values[0])
        elif keyword == "search":
            config["search_domains"].extend(values)
        elif keyword == "domain":
            config["search_domains"].append(values[0])
        elif keyword == "options":
            for option in values:
                key, sep, value = option.partition(":")
                config["options"][key] = _int_or_str(value) if sep else ""
    return config


def _lookup(hostname: str, timeout: float) -> list[str]:
    """``socket.getaddrinfo`` in a worker thread, bounded by *timeout* (seconds)."""
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="debug-agent-dns-lookup"
    )
    try:
        future = executor.submit(socket.getaddrinfo, hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        try:
            infos = future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            raise LookupTimeout(
                f"DNS lookup of '{hostname}' did not finish within {timeout:g} s"
            ) from None
    finally:
        # wait=False: a resolver still stuck must not block the caller on shutdown.
        executor.shutdown(wait=False)

    addresses: list[str] = []
    for info in infos:
        sockaddr = info[4] if len(info) > 4 else None
        address = sockaddr[0] if sockaddr else None
        if address and address not in addresses:
            addresses.append(address)
    return addresses


def _format_duration(ms: float) -> str:
    if ms < 1000:
        return f"{ms:.2f} ms"
    return f"{ms / 1000:.2f} s"


def dns_info(hostname: str = "localhost", *, timeout: float | None = None) -> dict[str, Any]:
    """Perform one address lookup (no connection) and report the resolver configuration."""
    hostname = str(hostname or "").strip() or "localhost"
    timeout = DNS_LOOKUP_TIMEOUT_SECONDS if timeout is None else timeout
    warnings: list[str] = []
    notes: list[str] = []

    result: dict[str, Any] = {
        "hostname": hostname,
        "resolved_ips": None,
        "resolution_time_ms": 0.0,
        "resolution_time": "0.00 ms",
        "nameservers": None,
        "search_domains": None,
        "resolver_options": None,
        "resolver_config_path": None,
        "error": None,
        "warnings": warnings,
        "notes": notes,
    }

    config = parse_resolv_conf(RESOLV_CONF_PATH)
    if config is not None:
        result["nameservers"] = config["nameservers"]
        result["search_domains"] = config["search_domains"]
        result["resolver_options"] = config["options"]
        result["resolver_config_path"] = config["path"]
        ndots = config["options"].get("ndots")
        if isinstance(ndots, int) and ndots >= 3 and len(config["search_domains"]) >= 2:
            warnings.append(
                f"ndots={ndots} with {len(config['search_domains'])} search domains: every external "
                "name may cost several lookups (typical in Kubernetes); consider FQDNs or a smaller ndots"
            )
    elif sys.platform == "win32":
        notes.append("resolv.conf does not exist on Windows; the system resolver configuration is not reported")
    else:
        notes.append(f"{RESOLV_CONF_PATH} was not found; the resolver configuration is not reported")

    notes.append(
        "addresses come from socket.getaddrinfo, i.e. the OS resolver (hosts file, then mDNS/LLMNR "
        "and DNS): /etc/hosts entries are returned without the nameservers being asked"
    )

    start = time.perf_counter()
    addresses: list[str] | None = None
    error: str | None = None
    try:
        addresses = _lookup(hostname, timeout)
    except LookupTimeout as exc:
        error = str(exc)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
    result["resolution_time_ms"] = elapsed_ms
    result["resolution_time"] = _format_duration(elapsed_ms)
    result["resolved_ips"] = addresses
    result["error"] = error

    if elapsed_ms > 500:
        warnings.append(
            f"DNS resolution took {result['resolution_time_ms']:.0f} ms - slow name resolution "
            "adds latency to every new connection"
        )
    return result


@debug_tool(
    "get_dns_info",
    "Resolve a hostname through the system resolver (lookup only, no connection) with timing, and "
    "report the resolver configuration: nameservers, search domains and options from /etc/resolv.conf",
    {"hostname": ToolParam("Hostname to resolve (default 'localhost')", required=False)},
)
def get_dns_info(
    hostname: str = ToolParam("Hostname to resolve (default 'localhost')", required=False, default="localhost"),
) -> dict:
    return dns_info(hostname)
