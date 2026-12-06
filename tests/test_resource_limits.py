"""Resource limits inspector: cgroup v2/v1 parsing, TCP parsers and aggregation.

Mirrors go-debug-agent's inspector_resources_test.go. Every cgroup file lives in a
tmp_path fake filesystem and the TCP parsers are fed fixture text, so nothing
here depends on the OS the suite runs on.
"""

from __future__ import annotations

import subprocess

import pytest

from debug_agent import inspectors  # noqa: F401 - registers the built-in tools
from debug_agent.inspectors import resource_limits as rl
from debug_agent.tool_registry import registry


# ─── helpers ─────────────────────────────────────────────────────────────────


@pytest.fixture
def fake_cgroup(tmp_path, monkeypatch):
    """Point the inspector at a fake cgroup filesystem for one test."""

    def _install(files: dict[str, str], self_cgroup: str = ""):
        root = tmp_path / "cgroup"
        for rel, content in files.items():
            full = root / rel
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(content)
        self_path = root / "self" / "cgroup"
        if self_cgroup:
            self_path.parent.mkdir(parents=True, exist_ok=True)
            self_path.write_text(self_cgroup)
        monkeypatch.setattr(rl, "CGROUP_ROOT", str(root))
        monkeypatch.setattr(rl, "PROC_SELF_CGROUP", str(self_path))
        return root

    return _install


def sub(result: dict, key: str) -> dict:
    value = result[key]
    assert isinstance(value, dict), f"{key} is not an object: {value!r}"
    return value


def want_warnings(result: dict, *substrings: str):
    joined = "\n".join(result["warnings"]) + "\n"
    for s in substrings:
        assert s in joined, f"warnings missing {s!r} in:\n{joined}"


class FakeCompleted:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


def run_tool(name: str, args: dict | None = None) -> dict:
    result = registry.execute(name, args or {})
    assert "error" not in result, result
    return result


# ─── get_resource_limits ─────────────────────────────────────────────────────


V2_FILES = {
    "app/cpu.max": "150000 100000",
    "app/cpu.stat": "usage_usec 1000\nuser_usec 600\nnr_periods 100\nnr_throttled 10\nthrottled_usec 50000\n",
    "app/cpu.pressure": "some avg10=1.25 avg60=0.50 avg300=0.10 total=1000000\n"
    "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
    "app/memory.max": "200000000",
    "app/memory.current": "190000000",
    "app/memory.peak": "195000000",
    "app/memory.events": "low 0\nhigh 0\nmax 1\noom 1\noom_kill 2\n",
    "app/memory.pressure": "some avg10=0.40 avg60=0.10 avg300=0.02 total=5000\n",
    "app/io.pressure": "some avg10=0.10 avg60=0.02 avg300=0.00 total=200\n",
    "app/pids.current": "50",
    "app/pids.max": "100",
}


def test_resource_limits_cgroup_v2(fake_cgroup):
    fake_cgroup(V2_FILES, "12:cpu,cpuacct:/x\n0::/app\n")
    res = run_tool("get_resource_limits")

    assert res["available"] is True and res["cgroup_version"] == "v2"
    assert res["cgroup_path"].endswith("app") and "reason" not in res
    cpu = sub(res, "cpu")
    assert cpu["quota_cores"] == 1.5 and cpu["quota_us"] == 150000 and cpu["period_us"] == 100000
    assert cpu["nr_periods"] == 100 and cpu["nr_throttled"] == 10
    assert cpu["throttled_ms"] == 50.0 and cpu["throttle_ratio"] == 0.1
    assert cpu["shares"] is None  # v1 only
    mem = sub(res, "memory")
    assert mem["limit_bytes"] == 200000000 and mem["usage_bytes"] == 190000000
    assert mem["max_usage_bytes"] == 195000000
    assert mem["usage_percent"] == 95.0 and mem["oom_kills"] == 2
    pids = sub(res, "pids")
    assert pids["current"] == 50 and pids["limit"] == 100
    press = sub(res, "pressure")
    assert press == {"cpu_some_avg10": 1.25, "memory_some_avg10": 0.40, "io_some_avg10": 0.10}
    want_warnings(res, "CPU throttled in 10% of periods (50 ms stalled so far)",
                  "Memory at 95% of the cgroup limit (190000000 of 200000000 bytes)",
                  "2 OOM kill")
    assert "50 of 100 allowed processes/threads" not in "\n".join(res["warnings"])


def test_resource_limits_rlimits_reported(fake_cgroup):
    fake_cgroup(V2_FILES, "0::/app")
    rlimits = sub(run_tool("get_resource_limits"), "rlimits")
    assert set(rlimits) == {"open_files_soft", "open_files_hard"}
    try:
        import resource
    except ImportError:  # Windows: no API -> null fields
        assert rlimits == {"open_files_soft": None, "open_files_hard": None}
    else:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        assert rlimits == {"open_files_soft": soft, "open_files_hard": hard}


def test_resource_limits_v2_unlimited_cpu_and_memory(fake_cgroup):
    files = dict(V2_FILES)
    files["app/cpu.max"] = "max 100000"
    files["app/cpu.stat"] = "nr_periods 100\nnr_throttled 0\nthrottled_usec 0\n"
    files["app/memory.max"] = "max"
    del files["app/memory.peak"]  # memory.peak does not exist on older kernels
    files["app/pids.max"] = "max"
    fake_cgroup(files, "0::/app")
    res = run_tool("get_resource_limits")

    cpu = sub(res, "cpu")
    assert cpu["quota_us"] is None and cpu["quota_cores"] is None and cpu["period_us"] == 100000
    assert cpu["throttle_ratio"] == 0.0
    mem = sub(res, "memory")
    assert mem["limit_bytes"] is None and mem["usage_percent"] is None
    assert mem["max_usage_bytes"] is None  # falls back to null
    assert sub(res, "pids")["limit"] is None
    want_warnings(res, "2 OOM kill")
    assert len(res["warnings"]) == 1, res["warnings"]


def test_resource_limits_cgroup_v1_unlimited(fake_cgroup):
    fake_cgroup({
        "cpu,cpuacct/app/cpu.cfs_quota_us": "-1",
        "cpu,cpuacct/app/cpu.cfs_period_us": "100000",
        "cpu,cpuacct/app/cpu.shares": "512",
        "cpu,cpuacct/app/cpu.stat": "nr_periods 50\nnr_throttled 0\nthrottled_time 0\n",
        "memory/app/memory.limit_in_bytes": "9223372036854771712",
        "memory/app/memory.usage_in_bytes": "123456",
        "memory/app/memory.oom_control": "oom_kill_disable 0\nunder_oom 0\noom_kill 3\n",
        "pids/app/pids.current": "10",
        "pids/app/pids.max": "max",
    }, "3:cpu,cpuacct:/app\n4:blkio:/app\n5:memory:/app\n6:pids:/app\n")
    res = run_tool("get_resource_limits")

    assert res["cgroup_version"] == "v1" and res["available"] is True
    cpu = sub(res, "cpu")
    assert cpu["quota_us"] is None and cpu["quota_cores"] is None
    assert cpu["period_us"] == 100000 and cpu["shares"] == 512
    assert cpu["throttle_ratio"] == 0.0
    mem = sub(res, "memory")
    assert mem["limit_bytes"] is None and mem["usage_percent"] is None
    assert mem["usage_bytes"] == 123456 and mem["oom_kills"] == 3
    pids = sub(res, "pids")
    assert pids["limit"] is None and pids["current"] == 10
    assert sub(res, "pressure") == {"cpu_some_avg10": None, "memory_some_avg10": None, "io_some_avg10": None}
    want_warnings(res, "3 OOM kill")
    assert len(res["warnings"]) == 1, res["warnings"]


def test_resource_limits_cgroup_v1_throttled_ms_from_ns(fake_cgroup):
    fake_cgroup({
        "cpu,cpuacct/app/cpu.cfs_quota_us": "300000",
        "cpu,cpuacct/app/cpu.cfs_period_us": "100000",
        "cpu,cpuacct/app/cpu.stat": "nr_periods 200\nnr_throttled 4\nthrottled_time 2500000\n",
    }, "3:cpu,cpuacct:/app\n")
    cpu = sub(run_tool("get_resource_limits"), "cpu")
    assert cpu["quota_cores"] == 3.0 and cpu["throttled_ms"] == 2.5 and cpu["throttle_ratio"] == 0.02


def test_resource_limits_cgroup_v1_falls_back_to_cpu_mount_name(fake_cgroup):
    # The combined "cpu,cpuacct" directory is absent: the "cpu" mount name is tried.
    fake_cgroup({"cpu/app/cpu.cfs_quota_us": "50000"}, "3:cpu,cpuacct:/app\n")
    res = run_tool("get_resource_limits")
    assert res["cgroup_version"] == "v1" and sub(res, "cpu")["quota_us"] == 50000


def test_resource_limits_v2_root_without_proc_self_cgroup(fake_cgroup, monkeypatch):
    # Without /proc/self/cgroup only a v2 root with controllers is usable.
    fake_cgroup({"cgroup.controllers/placeholder": ""}, "")
    res = run_tool("get_resource_limits")
    assert res["available"] is True and res["cgroup_version"] == "v2"


def test_resource_limits_unavailable(fake_cgroup):
    fake_cgroup({}, "")
    res = run_tool("get_resource_limits")

    assert res["available"] is False
    assert res["reason"] == ("no cgroup found: container limits are only visible "
                             "inside Linux cgroups (v1 or v2)")
    assert res["cgroup_version"] is None and res["cgroup_path"] is None
    for key in ("cpu", "memory", "pids", "pressure"):
        assert all(v is None for v in sub(res, key).values()), key
    assert res["warnings"] == []


def test_resource_limits_tolerate_partial_cgroup(fake_cgroup):
    # A cgroup directory that exists but with files missing must not throw.
    fake_cgroup({"app/note": "nothing useful"}, "0::/app")
    res = run_tool("get_resource_limits")
    assert res["available"] is True
    assert res["warnings"] == []
    assert sub(res, "cpu")["quota_us"] is None and sub(res, "memory")["usage_bytes"] is None


def test_resource_limits_tolerate_garbage_files(fake_cgroup):
    fake_cgroup({
        "app/cpu.max": "garbage",
        "app/cpu.stat": "a b\nnr_periods x\nnr_throttled 5\nthrottled_usec y\n",
        "app/cpu.pressure": "full avg10=1.0 avg60=0 avg300=0 total=1\n",
        "app/memory.max": "max",
        "app/memory.current": "n/a",
        "app/pids.max": "max",
    }, "0::/app")
    res = run_tool("get_resource_limits")
    cpu = sub(res, "cpu")
    assert cpu["quota_us"] is None and cpu["period_us"] is None
    assert cpu["nr_periods"] is None and cpu["nr_throttled"] == 5 and cpu["throttled_ms"] is None
    assert cpu["throttle_ratio"] is None  # no period count -> no ratio
    assert sub(res, "memory")["usage_bytes"] is None
    assert sub(res, "pressure")["cpu_some_avg10"] is None
    assert res["warnings"] == []


def test_resource_limits_pids_warning_threshold(fake_cgroup):
    files = dict(V2_FILES)
    files["app/pids.current"], files["app/pids.max"] = "95", "100"
    fake_cgroup(files, "0::/app")
    want_warnings(run_tool("get_resource_limits"), "95 of 100 allowed processes/threads in use")


# ─── procfs / netstat parsers ────────────────────────────────────────────────


@pytest.mark.parametrize("text, expected", [
    ("0100007F:0BB8", ("127.0.0.1", "3000")),
    ("00000000:0000", ("0.0.0.0", "0")),
    ("00000000000000000000000001000000:1F90", ("::1", "8080")),
    ("0000000000000000FFFF00000100007F:0035", ("127.0.0.1", "53")),
])
def test_parse_proc_addr(text, expected):
    assert rl.parse_proc_addr(text) == expected


@pytest.mark.parametrize("text", ["zz:1", "0100007G:0BB8", "0100007F:zz", "0100:1", "0100007F0100007F:1", "0100 007F:1"])
def test_parse_proc_addr_rejects_invalid(text):
    assert rl.parse_proc_addr(text) is None


PROC_TCP = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    "   0: 0100007F:0BB8 0A0A0A0A:1538 01 00000000:00000000 00:00000000 00000000 1000        0 12345 1\n"
    "   1: 0100007F:0BB8 0A0A0A0A:1538 08 00000000:00000000 00:00000000 00000000 1000        0 12346 1\n"
    "   2: 0100007F:C350 0A0A0A0A:1538 06 00000000:00000000 00:00000000 00000000 1000        0 12347 1\n"
    "   3: 00000000:0BB8 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000        0 12348 1\n"
    "   4: 00000000000000000000000001000000:1F90 00000000000000000000000001000000:0BB8 01 00:00 00:00 00:00 0 12349 1\n"
    "garbage line\n"
)
PROC_TCP_WANT = [
    {"local": "127.0.0.1:3000", "remote": "10.10.10.10:5432", "state": "ESTABLISHED"},
    {"local": "127.0.0.1:3000", "remote": "10.10.10.10:5432", "state": "CLOSE_WAIT"},
    {"local": "127.0.0.1:50000", "remote": "10.10.10.10:5432", "state": "TIME_WAIT"},
    {"local": "0.0.0.0:3000", "remote": "0.0.0.0:0", "state": "LISTEN"},
    {"local": "[::1]:8080", "remote": "[::1]:3000", "state": "ESTABLISHED"},
]


def test_parse_proc_net_tcp_from_file(tmp_path):
    path = tmp_path / "tcp"
    path.write_text(PROC_TCP)
    with open(path, encoding="utf-8") as fh:
        assert rl.parse_proc_net_tcp(fh.read()) == PROC_TCP_WANT


NETSTAT_MAC = (
    "Active Internet connections\nProto Recv-Q Send-Q  Local Address          Foreign Address        (state)\n"
    "tcp4       0      0  127.0.0.1.5432         10.0.0.5.52341         ESTABLISHED\n"
    "tcp6       0      0  ::1.5432              ::1.52341              CLOSE_WAIT\n"
    "tcp4      0      0  *.3000                *.*                   LISTEN\n"
    "udp4       0      0  *.*                   *.*\n"
)
NETSTAT_WIN = (
    "\nActive Connections\n\n  Proto  Local Address          Foreign Address        State\n"
    "  TCP    127.0.0.1:5432         10.0.0.5:52341          ESTABLISHED\n"
    "  TCP    [::1]:3000             [::1]:52341              established\n"
    "  UDP    0.0.0.0:5353           *:*"
)


def test_parse_netstat_macos_layout():
    assert rl.parse_netstat(NETSTAT_MAC) == [
        {"local": "127.0.0.1:5432", "remote": "10.0.0.5:52341", "state": "ESTABLISHED"},
        {"local": "::1:5432", "remote": "::1:52341", "state": "CLOSE_WAIT"},
        {"local": "", "remote": "", "state": "LISTEN"},
    ]


def test_parse_netstat_windows_layout():
    got = rl.parse_netstat(NETSTAT_WIN)
    assert got == [
        {"local": "127.0.0.1:5432", "remote": "10.0.0.5:52341", "state": "ESTABLISHED"},
        {"local": "[::1]:3000", "remote": "[::1]:52341", "state": "ESTABLISHED"},
    ]


@pytest.mark.parametrize("text, expected", [
    ("127.0.0.1.5432", "127.0.0.1:5432"),
    ("::1.5432", "::1:5432"),
    ("*.*", ""),
    ("*.3000", ""),
    ("[::1]:3000", "[::1]:3000"),
    ("10.0.0.5:52341", "10.0.0.5:52341"),
])
def test_normalize_netstat_addr(text, expected):
    assert rl.normalize_netstat_addr(text) == expected


# ─── aggregation ─────────────────────────────────────────────────────────────


def _many_sockets():
    conns = [{"local": "10.0.0.2:40000", "remote": "10.0.0.9:5432", "state": "CLOSE_WAIT"}] * 60
    conns += [{"local": "10.0.0.2:40001", "remote": "10.0.0.9:6379", "state": "ESTABLISHED"}] * 3
    conns += [{"local": "10.0.0.2:40002", "remote": "10.0.0.9:6380", "state": "ESTABLISHED"}] * 3
    conns.append({"local": "0.0.0.0:3000", "remote": "0.0.0.0:0", "state": "LISTEN"})
    return conns


def test_summarize_tcp():
    res = rl.summarize_tcp(_many_sockets(), 1)
    assert res["total"] == 67
    assert res["by_state"] == {"CLOSE_WAIT": 60, "ESTABLISHED": 6, "LISTEN": 1}
    assert res["top_remote_endpoints"] == [{"remote_address": "10.0.0.9:5432", "count": 60}]
    want_warnings(res, "60 sockets in CLOSE_WAIT: the application is not closing connections (possible leak)")
    assert len(res["warnings"]) == 1

    full = rl.summarize_tcp(_many_sockets(), 10)
    # count desc, then address asc; LISTEN sockets never appear as remote endpoints
    assert [e["remote_address"] for e in full["top_remote_endpoints"]] == [
        "10.0.0.9:5432", "10.0.0.9:6379", "10.0.0.9:6380",
    ]


def test_summarize_tcp_time_wait_and_single_remote_warnings():
    churn = [{"remote": "10.0.0.1:1", "state": "TIME_WAIT"}] * 1000
    res = rl.summarize_tcp(churn, 10)
    # The remote-endpoint warning is derived from the (truncated) top list: only the
    # busiest remote is reported, once.
    assert res["warnings"] == [
        "1000 sockets in TIME_WAIT: high churn of short-lived connections may exhaust ephemeral ports",
        "1000 connections to 10.0.0.1:1",
    ]

    conns = [{"remote": "10.0.0.9:1", "state": "ESTABLISHED"}] * 199
    conns += [{"remote": "10.0.0.9:2", "state": "ESTABLISHED"}] * 200
    conns += [{"remote": "10.0.0.9:3", "state": "ESTABLISHED"}] * 300
    res = rl.summarize_tcp(conns, 10)
    assert res["warnings"] == ["300 connections to 10.0.0.9:3"]
    # Below the 200 threshold -> nothing.
    assert rl.summarize_tcp(conns[:199], 10)["warnings"] == []


def test_summarize_tcp_empty():
    res = rl.summarize_tcp([], 10)
    assert res == {"total": 0, "by_state": {}, "top_remote_endpoints": [], "warnings": []}


# ─── get_tcp_connection_states ───────────────────────────────────────────────


def test_tcp_tool_runs_on_this_platform():
    res = run_tool("get_tcp_connection_states", {"limit": 3})
    assert res["platform"] and isinstance(res["available"], bool)
    assert res["source"] in ("procfs", "netstat", "")
    if res["available"]:
        assert isinstance(res["by_state"], dict) and "reason" in res
        assert len(res["top_remote_endpoints"]) <= 3
    else:
        assert res["reason"]


def test_tcp_linux_procfs_source(monkeypatch, tmp_path):
    path = tmp_path / "tcp"
    path.write_text(PROC_TCP)
    monkeypatch.setattr(rl, "_current_platform", lambda: "linux")
    monkeypatch.setattr(rl, "PROC_NET_TCP_PATHS", [str(path), str(tmp_path / "tcp6")])
    res = run_tool("get_tcp_connection_states", {"limit": 2})
    assert res["available"] is True and res["source"] == "procfs" and res["platform"] == "linux"
    assert res["total"] == 5 and res["by_state"]["LISTEN"] == 1
    assert res["top_remote_endpoints"] == [
        {"remote_address": "10.10.10.10:5432", "count": 3},
        {"remote_address": "[::1]:3000", "count": 1},
    ]


def test_tcp_linux_procfs_empty_is_unknown(monkeypatch, tmp_path):
    path = tmp_path / "tcp"
    path.write_text("  sl  local_address rem_address   st\n")
    monkeypatch.setattr(rl, "_current_platform", lambda: "linux")
    monkeypatch.setattr(rl, "PROC_NET_TCP_PATHS", [str(path), str(tmp_path / "missing")])
    res = run_tool("get_tcp_connection_states")
    assert res["available"] is False and res["source"] == "procfs"
    assert res["reason"] == "no TCP sockets found in procfs"


def _patch_netstat(monkeypatch, stdout: str, returncode: int = 0):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((list(command), kwargs))
        return FakeCompleted(stdout, returncode)

    monkeypatch.setattr(rl, "_current_platform", lambda: "darwin")
    monkeypatch.setattr(rl.subprocess, "run", fake_run)
    return calls


def test_tcp_netstat_fixed_command_and_parse(monkeypatch):
    calls = _patch_netstat(monkeypatch, NETSTAT_MAC)
    res = run_tool("get_tcp_connection_states", {"limit": 1})
    assert calls and calls[0][0] == ["/usr/sbin/netstat", "-an", "-p", "tcp"]
    assert calls[0][1]["timeout"] == rl.NETSTAT_TIMEOUT == 2.0
    assert res["available"] is True and res["source"] == "netstat" and res["reason"] is None
    assert res["total"] == 3 and res["by_state"]["LISTEN"] == 1
    assert len(res["top_remote_endpoints"]) <= 1


def test_tcp_netstat_zero_sockets_reports_unknown(monkeypatch):
    _patch_netstat(monkeypatch, "Active Internet connections\nProto Recv-Q Send-Q\n")
    res = run_tool("get_tcp_connection_states")
    assert res["available"] is False and res["source"] == "netstat"
    assert res["reason"] == ("netstat returned no TCP sockets "
                             "(the TCP table may be hidden by a sandbox or OS policy)")
    assert res["by_state"] == {} and res["top_remote_endpoints"] == []


def test_tcp_netstat_failure_or_timeout_is_reason(monkeypatch):
    _patch_netstat(monkeypatch, "", returncode=1)
    assert run_tool("get_tcp_connection_states")["reason"] == "netstat failed: exit status 1"

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="netstat", timeout=2.0)

    monkeypatch.setattr(rl.subprocess, "run", boom)
    res = run_tool("get_tcp_connection_states")
    assert res["available"] is False and res["reason"].startswith("netstat failed:")


def test_tcp_unsupported_platform(monkeypatch):
    monkeypatch.setattr(rl, "_current_platform", lambda: "freebsd14")
    res = run_tool("get_tcp_connection_states")
    assert res == {
        "platform": "freebsd14", "available": False, "source": "",
        "reason": "TCP connection states are only available on Linux, macOS and Windows",
        "total": 0, "by_state": {}, "top_remote_endpoints": [], "warnings": [],
    }


@pytest.mark.parametrize("limit", [0, -5, None, "10", True])
def test_tcp_limit_defaults_when_not_positive(monkeypatch, limit):
    _patch_netstat(monkeypatch, NETSTAT_WIN)
    assert run_tool("get_tcp_connection_states", {"limit": limit})["total"] == 2


def test_new_tools_are_registered_and_read_only():
    for name in ("get_resource_limits", "get_tcp_connection_states", "get_active_requests"):
        assert registry.get(name) is not None, name
        assert not registry.get(name).mutating, name
    tcp_params = registry.get("get_tcp_connection_states").schema()["function"]["parameters"]
    assert tcp_params["properties"]["limit"]["type"] == "integer" and tcp_params["required"] == []
    assert registry.get("get_resource_limits").schema()["function"]["parameters"]["properties"] == {}
