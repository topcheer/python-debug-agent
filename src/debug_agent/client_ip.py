"""Client IP resolution behind trusted reverse proxies (M4 contract).

Shared across all framework mounts (Flask, FastAPI, Starlette, Django) and
exported for reuse by rate limiters and request logging.

Resolution rules:
1. Default trusted proxies: loopback and private ranges (``127.0.0.0/8``,
   ``10.0.0.0/8``, ``172.16.0.0/12``, ``192.168.0.0/16``, ``::1/128``,
   ``fc00::/7``, ``fe80::/10``) plus any IPs/CIDRs parsed from
   ``DEBUG_AGENT_TRUSTED_PROXIES``.
2. When the direct peer address is NOT trusted, all forwarding headers are
   ignored and the peer address is returned.
3. When the direct peer address IS trusted, only ``X-Forwarded-For`` is
   inspected (``X-Real-IP``, ``CF-Connecting-IP``, etc. are ignored). Hops are
   walked right-to-left, skipping trusted proxy addresses; the first untrusted
   address is returned as the client IP. An invalid hop stops the walk and
   returns the last valid address seen.
4. IPv6 brackets, ports, and zone IDs are stripped (``[::1]:1234`` -> ``::1``),
   and IPv4-mapped IPv6 addresses (``::ffff:a.b.c.d``) are normalised to IPv4.
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Union

logger = logging.getLogger("debug_agent")

TRUSTED_PROXIES_ENV = "DEBUG_AGENT_TRUSTED_PROXIES"

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

# Explicit default trusted ranges (avoiding ipaddress.is_private, which in
# Python also classifies RFC 5737 TEST-NET / RFC 3849 doc ranges as private).
_DEFAULT_TRUSTED_NETWORKS: tuple[IPNetwork, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _strip_port_fallback(addr: str) -> str:
    """Fallback host extraction when *addr* is not a parseable IP address."""
    s = addr.strip()
    if s.startswith("["):
        end = s.find("]")
        return s[1:end] if end > 0 else s
    if s.count(":") == 1:
        return s.rsplit(":", 1)[0]
    return s


def _parse_ip(raw: str) -> IPAddress | None:
    """Parse an IPv4/IPv6 address, stripping brackets, port, and zone ID.

    IPv4-mapped IPv6 addresses (``::ffff:a.b.c.d``) are normalised to IPv4.
    Returns ``None`` on any malformed input.
    """
    s = raw.strip()
    if not s:
        return None
    if s.startswith("["):
        end = s.find("]")
        if end <= 1:
            return None
        rest = s[end + 1 :]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return None
        host = s[1:end]
    elif s.count(":") == 1:
        host, port = s.rsplit(":", 1)
        if not port.isdigit():
            return None
    else:
        host = s

    if "%" in host:
        host = host.split("%", 1)[0]

    try:
        addr: IPAddress = ipaddress.ip_address(host)
    except ValueError:
        return None

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _parse_network(raw_entry: str) -> IPNetwork | None:
    """Parse one IP address or CIDR entry from ``DEBUG_AGENT_TRUSTED_PROXIES``."""
    entry = raw_entry.strip()
    if not entry:
        return None

    candidate = entry
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if "%" in candidate and "/" not in candidate:
        candidate = candidate.split("%", 1)[0]

    try:
        net: IPNetwork = ipaddress.ip_network(candidate, strict=False)
    except ValueError:
        logger.warning(
            "[debug-agent] WARNING: ignoring invalid %s entry %r",
            TRUSTED_PROXIES_ENV,
            entry,
        )
        return None

    if (
        isinstance(net, ipaddress.IPv6Network)
        and net.prefixlen >= 96
        and net.network_address.ipv4_mapped is not None
    ):
        v4_prefix = net.prefixlen - 96
        return ipaddress.ip_network(
            f"{net.network_address.ipv4_mapped}/{v4_prefix}", strict=False
        )
    return net


def parse_trusted_proxies(
    raw: str | Iterable[str] | None,
) -> tuple[IPNetwork, ...]:
    """Parse a comma-separated string or iterable of proxy IPs/CIDRs once at startup.

    Invalid entries emit a warning on the ``debug_agent`` logger and are ignored
    so misconfiguration never prevents the host application from starting.
    """
    if raw is None:
        return ()
    if isinstance(raw, str):
        parts: Iterable[str] = raw.split(",")
    else:
        parts = raw

    networks: list[IPNetwork] = []
    for part in parts:
        if not isinstance(part, str):
            logger.warning(
                "[debug-agent] WARNING: ignoring invalid %s entry %r",
                TRUSTED_PROXIES_ENV,
                part,
            )
            continue
        net = _parse_network(part)
        if net is not None:
            networks.append(net)
    return tuple(networks)


def is_trusted_proxy(
    addr: IPAddress,
    trusted_proxies: Sequence[IPNetwork] = (),
) -> bool:
    """Return True if *addr* belongs to default loopback/private ranges or *trusted_proxies*."""
    for net in _DEFAULT_TRUSTED_NETWORKS:
        if addr.version == net.version and addr in net:
            return True
    for net in trusted_proxies:
        if addr.version == net.version and addr in net:
            return True
    return False


def _extract_forwarded_for_hops(headers: Any) -> list[str]:
    """Collect all ``X-Forwarded-For`` header values in wire order and split on commas."""
    if headers is None:
        return []

    raw_values: list[str] = []
    if isinstance(headers, str):
        raw_values.append(headers)
    elif hasattr(headers, "getlist") and callable(headers.getlist):
        # Starlette Headers and Werkzeug EnvironHeaders/Headers expose getlist(),
        # preserving every occurrence of a repeated header in wire order.
        for item in headers.getlist("X-Forwarded-For"):
            if item:
                raw_values.append(str(item))
    elif isinstance(headers, Mapping):
        for key, value in headers.items():
            if str(key).lower() == "x-forwarded-for" and value:
                if isinstance(value, str):
                    raw_values.append(value)
                elif isinstance(value, Iterable):
                    raw_values.extend(str(v) for v in value if v)
    elif isinstance(headers, Iterable):
        for pair in headers:
            if isinstance(pair, tuple) and len(pair) == 2:
                key, value = pair
                if str(key).lower() == "x-forwarded-for" and value:
                    raw_values.append(str(value))

    hops: list[str] = []
    for raw in raw_values:
        hops.extend(raw.split(","))
    return hops


def resolve_client_ip(
    remote_addr: str | None,
    headers: Any = None,
    trusted_proxies: Sequence[IPNetwork] = (),
) -> str:
    """Resolve the real client IP from the direct peer address and request headers.

    Args:
        remote_addr: Direct peer address from the framework (e.g. ``request.remote_addr``
            or ``request.client.host``), optionally with brackets, port, or zone ID.
        headers: Request headers mapping, multi-dict (Werkzeug/Starlette), or iterable
            of ``(name, value)`` pairs. Only ``X-Forwarded-For`` is consulted.
        trusted_proxies: Pre-parsed extra trusted proxy networks from
            :func:`parse_trusted_proxies` (parsed once at startup).

    Returns:
        Normalised client IP string (or ``""`` when *remote_addr* is empty).
    """
    peer_raw = remote_addr or ""
    peer_ip = _parse_ip(peer_raw)
    if peer_ip is None:
        return _strip_port_fallback(peer_raw)

    if not is_trusted_proxy(peer_ip, trusted_proxies):
        return str(peer_ip)

    hops = _extract_forwarded_for_hops(headers)
    if not hops:
        return str(peer_ip)

    last_valid = str(peer_ip)
    for hop in reversed(hops):
        hop_ip = _parse_ip(hop)
        if hop_ip is None:
            return last_valid
        last_valid = str(hop_ip)
        if not is_trusted_proxy(hop_ip, trusted_proxies):
            return last_valid

    return last_valid
