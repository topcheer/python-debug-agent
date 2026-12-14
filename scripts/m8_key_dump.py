#!/usr/bin/env python3
"""M8 rule K9: key dump of the contracted tools of python-debug-agent.

Not shipped with the package. Runs every contracted tool this port has with the
``sample_args`` of its contract (or ``{}``) through the same path the engine uses: the
registry executes the tool (M3 redaction inside), then ``DebugEngine._serialize_tool_result``
redacts again and applies the M6 budget. What comes out is what the model would receive.
The top-level keys of that result go into one JSON object:

    {"<tool name>": ["top-level key", ...], ...}    a tool that did not answer is null

The tool names are this port's own names (the contract ``get_log_buffer`` is ``get_recent_logs``
here, through the contract's ``aliases``).

Environment:
    M8_CONTRACTS          path to docs/design/probes/m8/contracts.json (required)
    DEBUG_AGENT_KEYS_OUT  path of the file to write (required)

Run it on a throwaway export of a commit, offline, with the repository's interpreter:

    cd <export> && PYTHONPATH=src <repo>/.venv/bin/python -B scripts/m8_key_dump.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO = "python-debug-agent"


def _repo_src() -> str:
    """``src`` next to this script's repository, for a run without PYTHONPATH."""
    return str(Path(__file__).resolve().parent.parent / "src")


def _load_contracts(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        contracts = json.load(fh)
    return {k: v for k, v in contracts.items() if not k.startswith("_")}


def _result_keys(result_str: str) -> list[str] | None:
    """Top-level keys of the result as the engine wrote it; None when it is not JSON."""
    try:
        obj = json.loads(result_str)
    except ValueError:
        return None
    return list(obj.keys()) if isinstance(obj, dict) else []


def dump_keys(contracts: dict) -> dict[str, list[str] | None]:
    from debug_agent import inspectors  # noqa: F401 - registers the built-in tools
    from debug_agent.config import AgentConfig
    from debug_agent.engine import DebugEngine
    from debug_agent.tool_registry import registry

    engine = DebugEngine(AgentConfig.from_env())
    out: dict[str, list[str] | None] = {}
    for name in sorted(contracts):
        contract = contracts[name]
        if REPO not in contract.get("ports", []):
            continue
        tool_name = contract.get("aliases", {}).get(REPO, name)
        if registry.get(tool_name) is None:
            print(f"{tool_name}: not in the registry", file=sys.stderr)
            out[tool_name] = None
            continue
        args = contract.get("sample_args") or {}
        call = {
            "id": f"m8-keys-{tool_name}",
            "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps(args)},
        }
        try:
            _tool_call, result_str = engine.execute_tool_calls([call])[0]
            keys = _result_keys(result_str)
        except Exception as exc:  # noqa: BLE001 - the dump records the failure as null
            print(f"{tool_name}: no result ({type(exc).__name__}: {exc})", file=sys.stderr)
            keys = None
        out[tool_name] = keys
        print(f"{tool_name}: {'null' if keys is None else f'{len(keys)} keys'}")
    return out


def main(argv: list[str]) -> int:
    contracts_path = os.environ.get("M8_CONTRACTS")
    out_path = os.environ.get("DEBUG_AGENT_KEYS_OUT")
    if not contracts_path or not out_path:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        import debug_agent  # noqa: F401
    except ImportError:
        sys.path.insert(0, _repo_src())

    dump = dump_keys(_load_contracts(contracts_path))
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(dump, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(dump)} tools to {out_path}")
    return 0


if __name__ == "__main__":
    code = main(sys.argv)
    sys.stdout.flush()
    sys.stderr.flush()
    # The engine may have started a metric sampler thread and a CPU profile; leave at once.
    os._exit(code)
