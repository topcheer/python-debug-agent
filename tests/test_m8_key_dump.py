"""M8 rule K9: the key dump script runs the contracted tools through the engine path."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "m8_key_dump.py"

CONTRACTS = {
    "get_gc_stats": {
        "ports": ["python-debug-agent", "go-debug-agent"],
        "aliases": {},
        "sample_args": {},
        "common": ["collection_count"],
    },
    "get_log_buffer": {
        "ports": ["python-debug-agent"],
        "aliases": {"python-debug-agent": "get_recent_logs"},
        "sample_args": {},
        "common": ["total"],
    },
    "get_health_detail": {
        "ports": ["python-debug-agent"],
        "aliases": {},
        "sample_args": {"component_name": "m8-no-such-check"},
        "common": ["name"],
    },
    "zz_not_a_tool_of_this_port": {
        "ports": ["python-debug-agent"],
        "aliases": {},
        "sample_args": {},
        "common": ["x"],
    },
    "only_other_port": {"ports": ["go-debug-agent"], "aliases": {}, "sample_args": {}, "common": []},
}


def test_m8_k9_key_dump_runs_contracted_tools_through_the_engine(tmp_path):
    contracts = tmp_path / "contracts.json"
    contracts.write_text(json.dumps(CONTRACTS), encoding="utf-8")
    out = tmp_path / "keys" / "python-debug-agent.json"

    env = dict(os.environ, M8_CONTRACTS=str(contracts), DEBUG_AGENT_KEYS_OUT=str(out), PYTHONPATH=str(REPO / "src"))
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    dump = json.loads(out.read_text(encoding="utf-8"))
    # Only this port's contracts, under this port's own tool names.
    assert sorted(dump) == ["get_gc_stats", "get_health_detail", "get_recent_logs", "zz_not_a_tool_of_this_port"]
    # Every value is a list of top-level keys, or null for a tool that did not answer.
    for value in dump.values():
        assert value is None or (isinstance(value, list) and all(isinstance(k, str) for k in value))
    assert dump["zz_not_a_tool_of_this_port"] is None
    # Keys the tools return today; step 2 only adds keys (rule K4).
    assert "garbage_count" in dump["get_gc_stats"]
    assert "total" in dump["get_recent_logs"]
    assert "available" in dump["get_health_detail"]
    assert "get_log_buffer" not in dump and "only_other_port" not in dump


def test_m8_k9_key_dump_needs_both_environment_variables(tmp_path):
    env = dict(os.environ)
    env.pop("M8_CONTRACTS", None)
    env.pop("DEBUG_AGENT_KEYS_OUT", None)
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 2
    assert "M8_CONTRACTS" in proc.stderr and "DEBUG_AGENT_KEYS_OUT" in proc.stderr
