"""Resource limits inspector: answers "is this process starved?" without shell access.

Reads the cgroup (v2 and v1) CPU / memory / pids limits and counters, pressure
stall information, the open-files rlimit, and the host's TCP socket states.
Everything here is read-only. Mirrors go-debug-agent's inspector_resources.go.
"""

from __future__ import annotations

import ipaddress
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

from debug_agent.tool_registry import ToolParam, debug_tool
from debug_agent.tool_timeout import remaining_tool_timeout


# Filesystem and command locations. Overridable in tests (monkeypatch).
CGROUP_ROOT = "/sys/fs/cgroup"
PROC_SELF_CGROUP = "/proc/self/cgroup"
PROC_NET_TCP_PATHS = ["/proc/net/tcp", "/proc/net/tcp6"]
# Keyed by sys.platform. The command is FIXED: no tool parameter ever reaches the command line.
NETSTAT_COMMANDS: dict[str, list[str]] = {
    "darwin": ["/usr/sbin/netstat", "-an", "-p", "tcp"],
    "win32": ["netstat", "-an", "-p", "TCP"],
}
NETSTAT_TIMEOUT = 2.0

# cgroup v1 reports "no limit" as a huge sentinel.
UNLIMITED_BYTES = 1 << 60

NO_CGROUP_REASON = "no cgroup found: container limits are only visible inside Linux cgroups (v1 or v2)"
NO_PROCFS_REASON = "no TCP sockets found in procfs"
NO_NETSTAT_REASON = "netstat returned no TCP sockets (the TCP table may be hidden by a sandbox or OS policy)"
UNSUPPORTED_PLATFORM_REASON = "TCP connection states are only available on Linux, macOS and Windows"

TCP_STATE_NAMES = {
    "01": "ESTABLISHED", "02": "SYN_SENT", "03": "SYN_RECV", "04": "FIN_WAIT1", "05": "FIN_WAIT2",
    "06": "TIME_WAIT", "07": "CLOSE", "08": "CLOSE_WAIT", "09": "LAST_ACK", "0A": "LISTEN", "0B": "CLOSING",
}


def _current_platform() -> str:
    """sys.platform of this process ("linux", "darwin", "win32"); tests monkeypatch it."""
    return sys.platform


def _positive_int(value: Any, default: int) -> int:
    """A limit is honoured only when it is a positive number; anything else keeps the default."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(value) if value > 0 else default


# ---------- tools ----------


@debug_tool(
    "get_resource_limits",
    "CPU/memory/pids limits of this process's cgroup (container quota), CPU throttling, OOM kills, "
    "pressure stall info and the open-files rlimit, with headroom warnings",
)
def get_resource_limits() -> dict:
    return collect_resource_limits()


@debug_tool(
    "get_tcp_connection_states",
    "TCP sockets of the host by state (ESTABLISHED, CLOSE_WAIT, TIME_WAIT, ...) and the busiest "
    "remote endpoints; CLOSE_WAIT growth signals a connection leak",
    {"limit": ToolParam("Max remote endpoints to return (default 10)", required=False)},
)
def get_tcp_connection_states(limit: int = 10) -> dict:
    return collect_tcp_connection_states(_positive_int(limit, 10))


# ---------- cgroup detection ----------


@dataclass
class _CgroupPaths:
    """Directories holding the controller files of the current process; empty = not available."""

    version: str = ""  # "v2", "v1" or ""
    cpu_dir: str = ""
    mem_dir: str = ""
    pids_dir: str = ""


def _under(root: str, rel: str) -> str:
    # cgroup paths are absolute ("/app"); os.path.join would discard the root.
    return os.path.join(root, rel.lstrip("/"))


def _cgroup_dir(rel: str) -> str:
    """Map a unified-hierarchy path to a directory under CGROUP_ROOT."""
    if not rel:
        return ""
    directory = _under(CGROUP_ROOT, rel)
    return directory if os.path.isdir(directory) else ""


def _cgroup_v1_dir(controllers: list[str], rel: str) -> str:
    """Find the mount directory for a controller: the combined mount name first
    (e.g. "cpu,cpuacct"), then the first controller alone."""
    if not controllers or not rel:
        return ""
    for name in (",".join(controllers), controllers[0]):
        directory = _under(os.path.join(CGROUP_ROOT, name), rel)
        if os.path.isdir(directory):
            return directory
    return ""


def detect_cgroup() -> _CgroupPaths:
    """Locate this process's cgroup directories from /proc/self/cgroup."""
    try:
        with open(PROC_SELF_CGROUP, encoding="utf-8", errors="replace") as fh:
            data = fh.read()
    except OSError:
        # Without procfs only a v2 root with controllers is usable.
        if os.path.isdir(os.path.join(CGROUP_ROOT, "cgroup.controllers")):
            return _CgroupPaths("v2", CGROUP_ROOT, CGROUP_ROOT, CGROUP_ROOT)
        return _CgroupPaths()

    paths = _CgroupPaths()
    cpu_mount = cpu_rel = mem_rel = pids_rel = ""
    for line in data.split("\n"):
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        if parts[0] == "0":  # unified hierarchy
            directory = _cgroup_dir(parts[2])
            if directory:
                return _CgroupPaths("v2", directory, directory, directory)
            continue
        for ctrl in parts[1].split(","):
            if ctrl in ("cpu", "cpuacct"):
                if not cpu_mount:
                    cpu_mount, cpu_rel = parts[1], parts[2]
            elif ctrl == "memory":
                mem_rel = parts[2]
            elif ctrl == "pids":
                pids_rel = parts[2]
    if cpu_mount:
        paths.cpu_dir = _cgroup_v1_dir(cpu_mount.split(","), cpu_rel)
    paths.mem_dir = _cgroup_v1_dir(["memory"], mem_rel)
    paths.pids_dir = _cgroup_v1_dir(["pids"], pids_rel)
    if paths.cpu_dir or paths.mem_dir:
        paths.version = "v1"
    return paths


# ---------- cgroup file helpers ----------


def _read_trim(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _parse_int(text: str) -> int | None:
    try:
        return int(text, 10)
    except ValueError:
        return None


def _read_int_file(path: str) -> tuple[int, bool]:
    """The integer in a cgroup file. "max" and parse failures are reported as not
    ok so callers can render them as unlimited / missing."""
    text = _read_trim(path)
    if text is None:
        return 0, False
    value = _parse_int(text)
    return (value, True) if value is not None else (0, False)


def _read_kv_file(path: str) -> dict[str, int] | None:
    """Parse flat cgroup files such as cpu.stat ("nr_periods 100") into ints;
    lines that do not parse are skipped. None when the file is unreadable."""
    text = _read_trim(path)
    if text is None:
        return None
    out: dict[str, int] = {}
    for line in text.split("\n"):
        fields = line.split()
        if len(fields) != 2:
            continue
        value = _parse_int(fields[1])
        if value is not None:
            out[fields[0]] = value
    return out


def _kv_or_none(kv: dict[str, int] | None, key: str) -> int | None:
    return None if kv is None else kv.get(key)


def _read_psi_avg10(path: str) -> tuple[float, bool]:
    """The avg10 value of the "some" line of a pressure file
    ("some avg10=1.25 avg60=... total=..."), or (0, False) when absent."""
    text = _read_trim(path)
    if text is None:
        return 0.0, False
    for line in text.split("\n"):
        if not line.startswith("some "):
            continue
        for token in line.split()[1:]:
            if token.startswith("avg10="):
                try:
                    return float(token[len("avg10="):]), True
                except ValueError:
                    pass
    return 0.0, False


def round2(value: float) -> float:
    """Half-up rounding to 2 decimals (same arithmetic as the Go port)."""
    return float(int(value * 100 + 0.5)) / 100


def _rlimit_into(out: dict[str, Any]) -> None:
    """Fill open_files_soft / open_files_hard from RLIMIT_NOFILE; left as None
    where the platform has no such API (Windows)."""
    try:
        import resource
    except ImportError:
        return
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return
    out["open_files_soft"] = soft
    out["open_files_hard"] = hard


def _fmt_ms(value: float | None) -> str:
    return "unknown" if value is None else f"{value:g}"


# ---------- get_resource_limits ----------


def collect_resource_limits() -> dict[str, Any]:
    paths = detect_cgroup()
    warnings: list[str] = []
    cpu: dict[str, Any] = {
        "quota_cores": None, "quota_us": None, "period_us": None, "shares": None,
        "nr_periods": None, "nr_throttled": None, "throttled_ms": None, "throttle_ratio": None,
    }
    mem: dict[str, Any] = {
        "limit_bytes": None, "usage_bytes": None, "max_usage_bytes": None,
        "usage_percent": None, "oom_kills": None,
    }
    pids: dict[str, Any] = {"current": None, "limit": None}
    pressure: dict[str, Any] = {"cpu_some_avg10": None, "memory_some_avg10": None, "io_some_avg10": None}
    rlimits: dict[str, Any] = {"open_files_soft": None, "open_files_hard": None}
    _rlimit_into(rlimits)

    result: dict[str, Any] = {
        "platform": _current_platform(),
        "available": bool(paths.version),
        "cgroup_version": None,
        "cgroup_path": None,
        "cpu": cpu,
        "memory": mem,
        "pids": pids,
        "pressure": pressure,
        "rlimits": rlimits,
        "warnings": warnings,
    }
    if not paths.version:
        result["reason"] = NO_CGROUP_REASON
        return result
    result["cgroup_version"] = paths.version
    result["cgroup_path"] = paths.cpu_dir or None

    # ---- CPU ----
    if paths.cpu_dir:
        if paths.version == "v2":
            text = _read_trim(os.path.join(paths.cpu_dir, "cpu.max"))
            if text is not None:
                fields = text.split()
                if len(fields) == 2:
                    if fields[0] != "max":
                        quota = _parse_int(fields[0])
                        if quota is not None:
                            cpu["quota_us"] = quota
                    period = _parse_int(fields[1])
                    if period is not None and period > 0:
                        cpu["period_us"] = period
            kv = _read_kv_file(os.path.join(paths.cpu_dir, "cpu.stat"))
            if kv is not None:
                cpu["nr_periods"] = _kv_or_none(kv, "nr_periods")
                cpu["nr_throttled"] = _kv_or_none(kv, "nr_throttled")
                if "throttled_usec" in kv:
                    cpu["throttled_ms"] = round2(kv["throttled_usec"] / 1000)
        else:
            quota, ok = _read_int_file(os.path.join(paths.cpu_dir, "cpu.cfs_quota_us"))
            if ok and quota > 0:
                cpu["quota_us"] = quota
            period, ok = _read_int_file(os.path.join(paths.cpu_dir, "cpu.cfs_period_us"))
            if ok and period > 0:
                cpu["period_us"] = period
            shares, ok = _read_int_file(os.path.join(paths.cpu_dir, "cpu.shares"))
            if ok:
                cpu["shares"] = shares
            kv = _read_kv_file(os.path.join(paths.cpu_dir, "cpu.stat"))
            if kv is not None:
                cpu["nr_periods"] = _kv_or_none(kv, "nr_periods")
                cpu["nr_throttled"] = _kv_or_none(kv, "nr_throttled")
                if "throttled_time" in kv:
                    cpu["throttled_ms"] = round2(kv["throttled_time"] / 1e6)
        if cpu["quota_us"] is not None and cpu["period_us"] and cpu["period_us"] > 0:
            cpu["quota_cores"] = round2(cpu["quota_us"] / cpu["period_us"])
        if cpu["nr_periods"] is not None and cpu["nr_periods"] > 0 and cpu["nr_throttled"] is not None:
            ratio = round2(cpu["nr_throttled"] / cpu["nr_periods"])
            cpu["throttle_ratio"] = ratio
            if ratio >= 0.01:
                warnings.append(
                    f"CPU throttled in {ratio * 100:.0f}% of periods "
                    f"({_fmt_ms(cpu['throttled_ms'])} ms stalled so far): "
                    "the CPU quota is saturated, expect latency spikes"
                )

    # ---- Memory ----
    if paths.mem_dir:
        limit, usage, peak = 0, 0, 0
        has_limit = has_peak = False
        has_usage = False
        if paths.version == "v2":
            text = _read_trim(os.path.join(paths.mem_dir, "memory.max"))
            if text is not None and text != "max":
                value = _parse_int(text)
                if value is not None and value < UNLIMITED_BYTES:
                    limit, has_limit = value, True
            usage, has_usage = _read_int_file(os.path.join(paths.mem_dir, "memory.current"))
            peak, has_peak = _read_int_file(os.path.join(paths.mem_dir, "memory.peak"))
            kv = _read_kv_file(os.path.join(paths.mem_dir, "memory.events"))
            if kv is not None:
                mem["oom_kills"] = _kv_or_none(kv, "oom_kill")
        else:
            value, ok = _read_int_file(os.path.join(paths.mem_dir, "memory.limit_in_bytes"))
            if ok and value < UNLIMITED_BYTES:
                limit, has_limit = value, True
            usage, has_usage = _read_int_file(os.path.join(paths.mem_dir, "memory.usage_in_bytes"))
            peak, has_peak = _read_int_file(os.path.join(paths.mem_dir, "memory.max_usage_in_bytes"))
            kv = _read_kv_file(os.path.join(paths.mem_dir, "memory.oom_control"))
            if kv is not None:
                mem["oom_kills"] = _kv_or_none(kv, "oom_kill")
        if has_limit:
            mem["limit_bytes"] = limit
            if limit > 0:
                pct = round2(usage / limit * 100)
                mem["usage_percent"] = pct
                if pct >= 90:
                    warnings.append(f"Memory at {pct:.0f}% of the cgroup limit ({usage} of {limit} bytes)")
        if has_usage:
            mem["usage_bytes"] = usage
        if has_peak:
            mem["max_usage_bytes"] = peak
        if mem["oom_kills"] is not None and mem["oom_kills"] > 0:
            warnings.append(f"{mem['oom_kills']} OOM kill(s) recorded for this cgroup")

    # ---- PIDs ----
    if paths.pids_dir:
        current, ok_current = _read_int_file(os.path.join(paths.pids_dir, "pids.current"))
        pids_limit, ok_limit = _read_int_file(os.path.join(paths.pids_dir, "pids.max"))
        if ok_current:
            pids["current"] = current
        if ok_limit:
            pids["limit"] = pids_limit
        if ok_current and ok_limit and pids_limit > 0 and current / pids_limit >= 0.9:
            warnings.append(f"{current} of {pids_limit} allowed processes/threads in use")

    # ---- Pressure stall information (v2 only) ----
    if paths.version == "v2":
        value, ok = _read_psi_avg10(os.path.join(paths.cpu_dir, "cpu.pressure"))
        if ok:
            pressure["cpu_some_avg10"] = value
        value, ok = _read_psi_avg10(os.path.join(paths.mem_dir, "memory.pressure"))
        if ok:
            pressure["memory_some_avg10"] = value
        value, ok = _read_psi_avg10(os.path.join(paths.mem_dir, "io.pressure"))
        if ok:
            pressure["io_some_avg10"] = value

    # Publish the fully built list (mirrors the Go port; no aliasing pitfalls here).
    result["warnings"] = warnings
    return result


# ---------- get_tcp_connection_states ----------


def collect_tcp_connection_states(limit: int = 10) -> dict[str, Any]:
    conns, source, reason = read_tcp_connections()
    result: dict[str, Any] = {
        "platform": _current_platform(),
        "available": reason is None,
        "source": source,
        "reason": reason,
        "total": len(conns),
        "by_state": {},
        "top_remote_endpoints": [],
        "warnings": [],
    }
    if reason is not None:
        return result
    result.update(summarize_tcp(conns, limit))
    return result


def summarize_tcp(conns: list[dict[str, str]], limit: int) -> dict[str, Any]:
    """Aggregate sockets by state and by remote endpoint (listening sockets excluded)
    and derive leak / churn warnings."""
    by_state: dict[str, int] = {}
    remotes: dict[str, int] = {}
    for conn in conns:
        state = conn["state"]
        by_state[state] = by_state.get(state, 0) + 1
        if state != "LISTEN" and conn["remote"]:
            remotes[conn["remote"]] = remotes.get(conn["remote"], 0) + 1
    keys = sorted(remotes, key=lambda k: (-remotes[k], k))
    top = [{"remote_address": k, "count": remotes[k]} for k in keys[: max(limit, 0)]]

    warnings: list[str] = []
    close_wait = by_state.get("CLOSE_WAIT", 0)
    if close_wait >= 50:
        warnings.append(
            f"{close_wait} sockets in CLOSE_WAIT: the application is not closing connections (possible leak)"
        )
    time_wait = by_state.get("TIME_WAIT", 0)
    if time_wait >= 1000:
        warnings.append(
            f"{time_wait} sockets in TIME_WAIT: high churn of short-lived connections may exhaust ephemeral ports"
        )
    for entry in top:
        if entry["count"] >= 200:
            warnings.append(f"{entry['count']} connections to {entry['remote_address']}")
            break
    return {"total": len(conns), "by_state": by_state, "top_remote_endpoints": top, "warnings": warnings}


def read_tcp_connections() -> tuple[list[dict[str, str]], str, str | None]:
    """List the host's TCP sockets: procfs on Linux, netstat on macOS and Windows.
    Returns (connections, source, reason); reason is None when a source was read."""
    platform_name = _current_platform()
    if platform_name == "linux":
        conns: list[dict[str, str]] = []
        for path in PROC_NET_TCP_PATHS:
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    conns.extend(parse_proc_net_tcp(fh.read()))
            except OSError:
                continue
        if conns:
            return conns, "procfs", None
        return [], "procfs", NO_PROCFS_REASON

    command = NETSTAT_COMMANDS.get(platform_name)
    if not command:
        return [], "", UNSUPPORTED_PLATFORM_REASON
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=remaining_tool_timeout(NETSTAT_TIMEOUT),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], "netstat", f"netstat failed: {exc}"
    if proc.returncode != 0:
        return [], "netstat", f"netstat failed: exit status {proc.returncode}"
    conns = parse_netstat(proc.stdout)
    if not conns:
        # Honest "unknown" rather than a misleading "no connections": sandboxes
        # and some macOS setups hide the TCP table from netstat.
        return [], "netstat", NO_NETSTAT_REASON
    return conns, "netstat", None


def parse_proc_net_tcp(text: str) -> list[dict[str, str]]:
    """Parse /proc/net/tcp (and tcp6) text: hex little-endian addresses and
    two-digit hex state codes. Pure: text in, data out."""
    out: list[dict[str, str]] = []
    for line in text.split("\n")[1:]:  # skip header
        fields = line.split()
        if len(fields) < 4:
            continue
        local = parse_proc_addr(fields[1])
        remote = parse_proc_addr(fields[2])
        if local is None or remote is None:
            continue
        out.append({
            "local": _join_host_port(*local),
            "remote": _join_host_port(*remote),
            "state": TCP_STATE_NAMES.get(fields[3], ""),
        })
    return out


def _join_host_port(ip: str, port: str) -> str:
    return f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"


def parse_proc_addr(text: str) -> tuple[str, str] | None:
    """Decode "0100007F:0BB8" (IPv4) or 32 hex chars (IPv6) into (ip, port);
    procfs stores each 32-bit word in little-endian order. None when invalid."""
    sep = text.rfind(":")
    if sep < 0:
        return None
    hex_part = text[:sep]
    try:
        raw = bytes.fromhex(hex_part)
    except ValueError:
        return None
    if len(raw) not in (4, 16) or len(raw) * 2 != len(hex_part):
        return None
    b = bytearray(len(raw))
    for word in range(0, len(raw), 4):
        for k in range(4):
            b[word + k] = raw[word + 3 - k]
    try:
        port = int(text[sep + 1:], 16)
    except ValueError:
        return None
    try:
        ip = ipaddress.ip_address(bytes(b))
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped  # net.IP.String() prints IPv4-mapped addresses dotted
    return str(ip), str(port)


def parse_netstat(text: str) -> list[dict[str, str]]:
    """Parse `netstat -an -p tcp` output. Pure: text in, data out.

    macOS:   "tcp4  0  0  127.0.0.1.5432  127.0.0.1.52341  ESTABLISHED"
    Windows: "TCP  127.0.0.1:5432  127.0.0.1:52341  ESTABLISHED"
    """
    conns: list[dict[str, str]] = []
    for line in text.split("\n"):
        fields = line.split()
        if len(fields) < 4:
            continue
        proto = fields[0]
        is_tcp = proto.upper() == "TCP" or (len(fields) >= 6 and proto.rstrip("46").upper() == "TCP")
        if not is_tcp:
            continue
        if len(fields) >= 6:
            li, ri, si = 3, 4, 5  # macOS layout (tcp4/tcp6, recv-q, send-q)
        else:
            li, ri, si = 1, 2, 3  # Windows layout
        conns.append({
            "local": normalize_netstat_addr(fields[li]),
            "remote": normalize_netstat_addr(fields[ri]),
            "state": fields[si].upper(),
        })
    return conns


def _is_digits(text: str) -> bool:
    return bool(text) and all("0" <= ch <= "9" for ch in text)


def normalize_netstat_addr(text: str) -> str:
    """Turn "127.0.0.1.5432" / "::1.5432" into "ip:port"; wildcard endpoints
    ("*.*", "*.3000") become ""."""
    if not text or text.startswith("*"):
        return ""
    colon = text.rfind(":")
    if colon > 0:
        if text[:colon].endswith("]"):  # Windows "[::1]:port"
            return text
        if ":" not in text[:colon] and _is_digits(text[colon + 1:]):  # Windows "127.0.0.1:port"
            return text
    dot = text.rfind(".")
    if dot > 0:
        return text[:dot] + ":" + text[dot + 1:]
    return text
