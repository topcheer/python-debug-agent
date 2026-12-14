"""M8 step 3 contracts for the Python port (tests written first, red on the old code).

- ``get_tracemalloc_stats`` under the contract of ``get_alloc_profile`` (an alias: the name stays)
- ``get_warnings`` under its contract
- ``get_exception_hotspots``, the platform tool of this port (``sys.monitoring``, 3.12+)
"""

from __future__ import annotations

import dis
import inspect
import json
import os
import sys
import threading
import time
import tracemalloc
import types
import warnings
from datetime import datetime

import pytest

from debug_agent import inspectors  # noqa: F401  (registers the tools)
from debug_agent.inspectors import exception_hotspots, memory, warnings_inspector
from debug_agent.tool_registry import registry


def _missing_keys(result: dict, keys) -> list[str]:
    return [k for k in keys if k not in result]


def _schema_params(name: str) -> tuple[set[str], set[str]]:
    parameters = registry.get(name).schema()["function"]["parameters"]
    return set(parameters.get("properties", {})), set(parameters.get("required") or [])


# ---------- get_tracemalloc_stats (the contract's get_alloc_profile) ----------

ALLOC_PROFILE_KEYS = [
    "available", "window_seconds", "since", "total_bytes", "sampled", "sites", "truncated", "message", "error",
]
SITE_KEYS = ["function", "file", "line", "bytes", "count"]


@pytest.fixture
def tracemalloc_off():
    """tracemalloc is off before the test and off after it, whatever the test did."""
    was_tracing = tracemalloc.is_tracing()
    if was_tracing:
        tracemalloc.stop()
    try:
        yield
    finally:
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        if was_tracing:
            tracemalloc.start(1)


def test_m8_tracemalloc_off_answers_how_to_switch_it_on_and_does_not_switch_it_on(tracemalloc_off):
    result = registry.execute("get_tracemalloc_stats", {})
    assert not _missing_keys(result, ALLOC_PROFILE_KEYS)
    assert result["available"] is False and result["sampled"] is False
    assert result["sites"] == [] and result["total_bytes"] is None
    assert result["window_seconds"] is None and result["since"] is None
    assert result["truncated"] is False and result["error"] is None
    assert "tracemalloc.start" in result["message"] and "host" in result["message"].lower()
    # The keys the tool had before stay, empty: nothing is traced.
    assert result["traced_memory_mb"] is None and result["peak_memory_mb"] is None
    assert result["top_allocations"] == [] and result["total_traced_blocks"] is None
    assert tracemalloc.is_tracing() is False  # the tool never switches the host's sampler on


def _allocate_here(amount: int) -> list:
    return [bytes(64) for _ in range(amount)]  # noqa: RET504  (allocated at this line on purpose)


def test_m8_tracemalloc_on_reports_sites_most_bytes_first(tracemalloc_off):
    tracemalloc.start(1)
    keep = _allocate_here(4000)
    result = registry.execute("get_tracemalloc_stats", {})
    del keep

    assert not _missing_keys(result, ALLOC_PROFILE_KEYS)
    assert result["available"] is True and result["sampled"] is False  # tracemalloc counts every allocation
    assert result["error"] is None and result["message"] is None
    assert result["window_seconds"] is None and result["since"] is None  # no window: since the host started it
    assert isinstance(result["total_bytes"], int) and result["total_bytes"] > 0
    assert result["python"]["frames"] == 1
    assert all(not _missing_keys(site, SITE_KEYS) for site in result["sites"])
    assert [site["bytes"] for site in result["sites"]] == sorted((s["bytes"] for s in result["sites"]), reverse=True)
    here = next(site for site in result["sites"] if site["line"] == _allocate_here.__code__.co_firstlineno + 1)
    assert here["file"].endswith("test_m8_step3_contracts.py") and here["bytes"] >= 4000 * 64
    assert here["count"] >= 4000
    assert here["function"] is None  # tracemalloc keeps one frame: it has no caller to name
    # The keys the tool had before stay, on the same figures.
    assert result["traced_memory_mb"] == round(result["total_bytes"] / 1024 / 1024, 2)
    assert result["peak_memory_mb"] >= result["traced_memory_mb"] and result["total_traced_blocks"] > 0
    assert result["top_allocations"][0] == {
        "file": result["sites"][0]["file"], "line": result["sites"][0]["line"],
        "size_kb": round(result["sites"][0]["bytes"] / 1024, 2), "count": result["sites"][0]["count"],
    }


def test_m8_tracemalloc_limit_depth_and_parameters(tracemalloc_off):
    tracemalloc.start(5)  # five frames: tracemalloc can name the function that allocated
    keep = _allocate_here(2000)
    many = registry.execute("get_tracemalloc_stats", {"limit": 5000})
    assert len(many["sites"]) <= 200  # 200 is the most the limit can ask for
    few = registry.execute("get_tracemalloc_stats", {"limit": 3})
    assert len(few["sites"]) == 3 and few["truncated"] is (len(many["sites"]) > 3)
    assert few["python"]["frames"] >= 2  # more than the one frame tracemalloc keeps at depth 1
    assert any(site["function"] == "_allocate_here" for site in few["sites"])  # named, now that frames > 1
    assert registry.execute("get_tracemalloc_stats", {"limit": 0})["sites"]  # an invalid limit is the default
    assert len(registry.execute("get_tracemalloc_stats", {"duration_seconds": 7})["sites"]) >= 1  # accepted; no window
    del keep

    properties, required = _schema_params("get_tracemalloc_stats")
    assert properties == {"duration_seconds", "limit"} and required == set()


# ---------- get_warnings ----------

WARNING_KEYS = ["count", "total_captured", "warnings", "filters"]  # file and timestamp are keys of a warning, not of the answer
WARNING_ENTRY_KEYS = ["message", "category", "file", "line", "timestamp", "filename", "source_line"]
WARNING_FILTER_KEYS = ["action", "category", "module", "message", "lineno"]


@pytest.fixture
def clean_warnings():
    # warnings_inspector is bound at import time: the module the registered tool reads.
    saved = list(warnings_inspector._warning_buffer)
    saved_filters = list(warnings.filters)
    warnings_inspector._warning_buffer.clear()
    try:
        yield warnings_inspector
    finally:
        warnings_inspector._warning_buffer.clear()
        warnings_inspector._warning_buffer.extend(saved)
        warnings.filters[:] = saved_filters


def test_m8_warnings_default_args_nothing_captured(clean_warnings):
    result = registry.execute("get_warnings", {})
    assert not _missing_keys(result, WARNING_KEYS)
    assert result["count"] == 0 and result["total_captured"] == 0 and result["warnings"] == []
    assert "file" not in result and "timestamp" not in result  # the contract keeps them on each warning only
    assert isinstance(result["filters"], list)
    for warning_filter in result["filters"]:
        assert not _missing_keys(warning_filter, WARNING_FILTER_KEYS)
    # The keys the tool had before stay.
    assert result["buffer_capacity"] == 200 and result["returned"] == 0
    assert result["active_filters"] == result["filters"] and result["filter_count"] == len(result["filters"])


def test_m8_warnings_lists_newest_last_and_filters_by_category(clean_warnings, monkeypatch):
    # pytest's warnings plugin swaps warnings.showwarning for the duration of a test; put the
    # agent's hook back so the warnings of this test go where the process's would go.
    monkeypatch.setattr(warnings, "showwarning", clean_warnings._capture_showwarning)
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn("first: the old way is going away", DeprecationWarning, stacklevel=1)
        warnings.warn("second: unsupported use", UserWarning, stacklevel=1)
        warnings.warn("third: deprecated again", DeprecationWarning, stacklevel=1)

    result = registry.execute("get_warnings", {})
    assert not _missing_keys(result, WARNING_KEYS)
    assert result["count"] == 3 and result["total_captured"] == 3
    assert [w["message"] for w in result["warnings"]] == [
        "first: the old way is going away", "second: unsupported use", "third: deprecated again",
    ]  # newest last, as the contract says
    for warning in result["warnings"]:
        assert not _missing_keys(warning, WARNING_ENTRY_KEYS)
        assert warning["file"].endswith("test_m8_step3_contracts.py") and isinstance(warning["line"], int)
        assert warning["filename"] == warning["file"] and warning["timestamp"] is None
    assert result["warnings"][0]["category"] == "DeprecationWarning"
    assert result["returned"] == 3 and result["buffer_capacity"] == 200

    only = registry.execute("get_warnings", {"category": "deprecation"})
    assert [w["message"] for w in only["warnings"]] == ["first: the old way is going away", "third: deprecated again"]
    assert only["count"] == 2 and only["total_captured"] == 3

    last = registry.execute("get_warnings", {"limit": 1})
    assert [w["message"] for w in last["warnings"]] == ["third: deprecated again"]  # the newest one
    assert len(registry.execute("get_warnings", {"limit": 5000})["warnings"]) == 3
    assert len(registry.execute("get_warnings", {"limit": 0})["warnings"]) == 3  # an invalid limit is the default

    with warnings.catch_warnings():
        warnings.simplefilter("error", SyntaxWarning)
        filtered = registry.execute("get_warnings", {})
    syntax = next(f for f in filtered["filters"] if f["category"] == "SyntaxWarning")
    assert syntax == {"action": "error", "message": "", "category": "SyntaxWarning", "module": "", "lineno": 0}

    properties, required = _schema_params("get_warnings")
    assert properties == {"limit", "category"} and required == set()


# ---------- get_exception_hotspots (platform tool, sys.monitoring) ----------

HOTSPOT_KEYS = [
    "available", "status", "duration_seconds", "window_seconds", "started_at", "ended_at", "total_exceptions",
    "control_flow_exceptions", "agent_exceptions", "hotspots", "truncated", "message", "error",
]
AGENT_PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(inspectors.__file__)))  # .../debug_agent
HOTSPOT_ENTRY_KEYS = ["file", "line", "function", "exception", "count", "agent"]

needs_monitoring = pytest.mark.skipif(sys.version_info < (3, 12), reason="sys.monitoring exists from Python 3.12")


def _raise_and_catch(times: int, kind=ValueError) -> None:
    for _ in range(times):
        try:
            raise kind("caught on purpose")
        except kind:
            pass


def _line_of_instruction(instruction):
    """The source line of an instruction, on every interpreter the package runs on.

    ``dis.Instruction.positions`` exists from 3.11. Before it only the first instruction of a
    line carries ``starts_line`` (and from 3.14 it is False on the others), so the last line seen
    is carried forward.
    """
    positions = getattr(instruction, "positions", None)
    if positions is not None and positions.lineno is not None:
        return positions.lineno
    return instruction.starts_line or None


RAISE_LINE = None  # the line of the `raise` statement, read from the bytecode of this interpreter
_seen_line = None
for _instruction in dis.get_instructions(_raise_and_catch):
    _seen_line = _line_of_instruction(_instruction) or _seen_line
    if _instruction.opname == "RAISE_VARARGS":
        RAISE_LINE = _seen_line
        break


class _Raiser(threading.Thread):
    """Raises and catches exceptions in a loop until told to stop."""

    def __init__(self):
        super().__init__(name="m8-raiser", daemon=True)
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            _raise_and_catch(500)


def _control_flow_work() -> int:
    """Raises the language's control-flow exceptions the way every supported version reports them.

    An explicit next() past the end of an iterator raises StopIteration on 3.12 to 3.15. Closing a
    suspended generator throws GeneratorExit into it: 3.12 reports it as a raise, 3.14 and later do
    not, so the test does not depend on it. (A for loop's end is not reported on any version.)
    """
    iterator = iter([1])
    next(iterator)
    try:
        next(iterator)
    except StopIteration:
        pass
    suspended = (x for x in range(10))
    next(suspended)
    suspended.close()
    return 1


@pytest.fixture
def monitoring_free():
    """No window is ours before the test, and no tool id is ours after it."""
    assert exception_hotspots._active is None
    try:
        yield exception_hotspots
    finally:
        assert exception_hotspots._active is None
        if sys.version_info >= (3, 12):
            for tool_id in exception_hotspots.TOOL_ID_CANDIDATES:
                assert sys.monitoring.get_tool(tool_id) != exception_hotspots.TOOL_NAME, f"tool id {tool_id} is still ours"


def test_m8_hotspots_below_312_says_so(monitoring_free):
    if sys.version_info >= (3, 12):
        pytest.skip("this process has sys.monitoring; the unavailable answer is for older runtimes")
    result = registry.execute("get_exception_hotspots", {"duration_seconds": 1})
    assert not _missing_keys(result, HOTSPOT_KEYS)
    assert result["available"] is False and result["status"] == "unavailable" and "3.12" in result["message"]
    assert result["hotspots"] is None and result["total_exceptions"] is None and result["error"] is None


@needs_monitoring
def test_m8_hotspots_count_caught_exceptions_by_raise_site(monitoring_free):
    raiser = _Raiser()
    raiser.start()
    try:
        result = registry.execute("get_exception_hotspots", {"duration_seconds": 1})
    finally:
        raiser.stop.set()
        raiser.join(timeout=5)

    assert not _missing_keys(result, HOTSPOT_KEYS)
    assert result["available"] is True and result["status"] == "completed" and result["error"] is None
    assert result["duration_seconds"] == 1 and 0.9 <= result["window_seconds"] <= 3.0
    assert datetime.fromisoformat(result["started_at"]) <= datetime.fromisoformat(result["ended_at"])
    assert result["total_exceptions"] >= 1000 and isinstance(result["hotspots"], list)
    assert result["message"] is None
    ours = next(h for h in result["hotspots"] if h["function"] == "_raise_and_catch")
    assert set(ours) == set(HOTSPOT_ENTRY_KEYS)
    assert ours["line"] == RAISE_LINE and ours["function"] == "_raise_and_catch" and ours["exception"] == "ValueError"
    assert ours["file"].endswith("test_m8_step3_contracts.py") and ours["count"] >= 1000
    assert ours["count"] == sum(h["count"] for h in result["hotspots"] if h["exception"] == "ValueError")
    assert all(not _missing_keys(h, HOTSPOT_ENTRY_KEYS) for h in result["hotspots"])
    assert [h["count"] for h in result["hotspots"]] == sorted((h["count"] for h in result["hotspots"]), reverse=True)
    assert result["python"]["monitoring_tool_id"] in monitoring_free.TOOL_ID_CANDIDATES
    # Control-flow exceptions are counted apart and never listed as hot spots.
    assert not ({h["exception"] for h in result["hotspots"]} & set(monitoring_free.CONTROL_FLOW_EXCEPTIONS))
    assert set(result["control_flow_exceptions"]) == set(monitoring_free.CONTROL_FLOW_EXCEPTIONS)


@needs_monitoring
def test_m8_hotspots_keep_control_flow_exceptions_apart(monitoring_free):
    stop = threading.Event()

    def work():
        while not stop.is_set():
            _control_flow_work()

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    try:
        result = registry.execute("get_exception_hotspots", {"duration_seconds": 1})
    finally:
        stop.set()
        thread.join(timeout=5)

    assert result["available"] is True and result["status"] == "completed"
    assert result["total_exceptions"] >= 1
    # StopIteration is reported by every version the tool runs on; GeneratorExit only by some.
    assert result["control_flow_exceptions"]["StopIteration"] >= 1
    assert set(result["control_flow_exceptions"]) == set(monitoring_free.CONTROL_FLOW_EXCEPTIONS)
    assert not ({h["exception"] for h in result["hotspots"]} & set(monitoring_free.CONTROL_FLOW_EXCEPTIONS))
    # every exception counted is a control-flow one, the agent's own, or at a listed raise site
    listed = (
        sum(result["control_flow_exceptions"].values()) + sum(h["count"] for h in result["hotspots"])
        + (0 if monitoring_free_includes_agent(result) else result["agent_exceptions"])
    )
    assert listed == result["total_exceptions"] or result["truncated"] is True
    assert "never listed" in result["python"]["control_flow_note"]


def monitoring_free_includes_agent(result):
    return result["python"].get("include_agent") is True


@needs_monitoring
def test_m8_hotspots_do_not_take_a_taken_tool_id_and_give_theirs_back(monitoring_free, monkeypatch):
    monitoring = sys.monitoring
    # A debugger holds every id this tool may use: the tool says so and takes none.
    taken = []
    try:
        for tool_id in monitoring_free.TOOL_ID_CANDIDATES:
            monitoring.use_tool_id(tool_id, f"m8-fake-debugger-{tool_id}")
            taken.append(tool_id)
        result = registry.execute("get_exception_hotspots", {"duration_seconds": 1})
    finally:
        for tool_id in taken:
            monitoring.free_tool_id(tool_id)

    assert not _missing_keys(result, HOTSPOT_KEYS)
    assert result["available"] is False and result["status"] == "unavailable"
    assert "m8-fake-debugger" in result["message"] and result["hotspots"] is None and result["error"] is None
    assert [h["tool"] for h in result["python"]["holders"]] == sorted(f"m8-fake-debugger-{t}" for t in monitoring_free.TOOL_ID_CANDIDATES)
    for tool_id in monitoring_free.TOOL_ID_CANDIDATES:
        assert monitoring.get_tool(tool_id) is None  # untouched

    # A failure after the window still gives the id back.
    def _boom(session, limit, include_agent):
        raise RuntimeError("summarizing blew up")

    monkeypatch.setattr(monitoring_free, "_summarize", _boom)
    try:
        registry.execute("get_exception_hotspots", {"duration_seconds": 1})
    finally:
        monkeypatch.undo()
    assert monitoring_free._active is None
    for tool_id in monitoring_free.TOOL_ID_CANDIDATES:
        assert monitoring.get_tool(tool_id) is None

    # And the next window works again.
    raiser = _Raiser()
    raiser.start()
    try:
        again = registry.execute("get_exception_hotspots", {"duration_seconds": 1, "limit": 5})
    finally:
        raiser.stop.set()
        raiser.join(timeout=5)
    assert again["status"] == "completed" and len(again["hotspots"]) <= 5 and again["available"] is True
    assert monitoring_free._active is None
    for tool_id in monitoring_free.TOOL_ID_CANDIDATES:
        assert monitoring.get_tool(tool_id) is None


@needs_monitoring
def test_m8_hotspots_one_window_at_a_time(monitoring_free):
    answers = {}
    raiser = _Raiser()
    raiser.start()

    def run(name):
        answers[name] = registry.execute("get_exception_hotspots", {"duration_seconds": 1})

    first = threading.Thread(target=run, args=("first",))
    first.start()
    deadline = time.time() + 5
    while monitoring_free._active is None and time.time() < deadline:
        time.sleep(0.01)
    assert monitoring_free._active is not None  # the first window is open
    second = threading.Thread(target=run, args=("second",))
    second.start()
    first.join(timeout=15)
    second.join(timeout=15)
    raiser.stop.set()
    raiser.join(timeout=5)

    assert answers["first"]["status"] == "completed"
    assert answers["second"]["status"] == "already_running" and answers["second"]["available"] is True
    assert "one window" in answers["second"]["message"].lower() or "only one" in answers["second"]["message"].lower()
    assert answers["second"]["started_at"] == answers["first"]["started_at"]
    assert monitoring_free._active is None
    for tool_id in monitoring_free.TOOL_ID_CANDIDATES:
        assert sys.monitoring.get_tool(tool_id) is None

    properties, required = _schema_params("get_exception_hotspots")
    assert properties == {"duration_seconds", "limit", "include_agent"} and required == set()


def _raise_through_frames() -> None:
    def inner():
        raise RuntimeError("raised deep, caught at the top")

    def middle():
        inner()

    try:
        middle()
    except RuntimeError:
        pass


@needs_monitoring
def test_m8_hotspots_count_a_propagating_exception_once(monitoring_free):
    stop = threading.Event()

    def work():
        while not stop.is_set():
            _raise_through_frames()

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    try:
        result = registry.execute("get_exception_hotspots", {"duration_seconds": 1})
    finally:
        stop.set()
        thread.join(timeout=5)

    ours = [h for h in result["hotspots"] if h["exception"] == "RuntimeError"]
    assert len(ours) == 1, ours  # one raise, one site: not one more per frame it passed through
    # the qualified name names the enclosing function too (3.11+)
    assert ours[0]["function"].endswith("inner") and ours[0]["line"] == _raise_through_frames.__code__.co_firstlineno + 2
    assert ours[0]["count"] >= 200


def _agent_noise() -> None:
    # Raises ValueError inside the agent's own code (positive_int coerces the argument and
    # catches it): a tool call with a bad argument, as a model may send one.
    registry.execute("get_recent_logs", {"limit": "not-a-number"})


class _Noise(threading.Thread):
    def __init__(self, work):
        super().__init__(name="m8-noise", daemon=True)
        self.work = work
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            for _ in range(50):
                self.work()


@needs_monitoring
def test_m8_hotspots_hide_the_agent_own_exceptions_by_default(monitoring_free):
    raiser = _Raiser()
    raiser.start()
    noise = _Noise(_agent_noise)
    noise.start()
    try:
        hidden = registry.execute("get_exception_hotspots", {"duration_seconds": 1, "limit": 200})
        shown = registry.execute("get_exception_hotspots", {"duration_seconds": 1, "limit": 200, "include_agent": True})
    finally:
        raiser.stop.set()
        noise.stop.set()
        raiser.join(timeout=5)
        noise.join(timeout=5)

    for result in (hidden, shown):
        assert not _missing_keys(result, HOTSPOT_KEYS)
        assert result["available"] is True and result["agent_exceptions"] >= 50, result["agent_exceptions"]
        assert result["python"]["include_agent"] is (result is shown)
        assert "agent_exceptions" in result["python"]["total_exceptions_note"]
    # By default the agent's own raise sites are not hot spots; the host's are.
    assert not any(h["agent"] for h in hidden["hotspots"]), hidden["hotspots"]
    assert all(h["agent"] is False for h in hidden["hotspots"])
    assert any(h["function"] == "_raise_and_catch" and h["agent"] is False for h in hidden["hotspots"])
    assert not any((h["file"] or "").startswith(AGENT_PACKAGE_DIR) for h in hidden["hotspots"])
    # include_agent brings them back, marked as the agent's; the count is the same either way.
    agent_sites = [h for h in shown["hotspots"] if h["agent"]]
    assert agent_sites and any(h["function"] == "positive_int" for h in agent_sites), agent_sites
    assert all((h["file"] or "").startswith(AGENT_PACKAGE_DIR) for h in shown["hotspots"] if h["function"] == "positive_int")
    # Most of the agent's exceptions are raised in library code the agent led to (the pool's
    # queue, inspect, os): the rule looks at the stack, not only at the raise site.
    assert any(not (h["file"] or "").startswith(AGENT_PACKAGE_DIR) for h in agent_sites), agent_sites
    assert sum(h["count"] for h in agent_sites) == shown["agent_exceptions"]  # each window counts its own
    # total_exceptions counts every raise of the window: the host's, the agent's and the control-flow ones.
    for result in (hidden, shown):
        listed = sum(result["control_flow_exceptions"].values()) + sum(h["count"] for h in result["hotspots"])
        listed += 0 if result["python"]["include_agent"] else result["agent_exceptions"]
        assert listed == result["total_exceptions"], (listed, result["total_exceptions"], result["truncated"])

    properties, required = _schema_params("get_exception_hotspots")
    assert properties == {"duration_seconds", "limit", "include_agent"} and required == set()
