"""Exception hot spots: where the exceptions of a window are raised, handled or not (M8 step 3).

Built on ``sys.monitoring`` (Python 3.12+). One window at a time: the tool registers its
callbacks for the RAISE and EXCEPTION_HANDLED events, counts for ``duration_seconds``, and gives
everything back (window closed, tool id freed) whatever happens in between. A raise that happens
inside C at a Python call (``next(it)``, ``d[k]``) is counted at that call. An exception is counted
once, where it is raised: the RAISE event fires again for every frame it leaves on its way out.

The agent's own exceptions are noise for whoever looks at the host: a raise whose site is in the
debug_agent package, or that happens in code the agent led to (the queue the agent polls), is
counted under ``agent_exceptions`` and kept out of ``hotspots`` unless ``include_agent`` is true.

The tool ids 0 (debugger), 1 (coverage) and 2 (profiler) are never taken, nor is an id another
tool holds: when none is free the tool answers ``available: false`` and names the holders.

The exceptions the language raises to steer control flow (``StopIteration``,
``StopAsyncIteration``, ``GeneratorExit``) are counted apart: a loop's end is not a hot spot.
"""

from __future__ import annotations

import bisect
import dis
import os
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any

from debug_agent.tool_registry import ToolParam, debug_tool, positive_int
from debug_agent.tool_timeout import current_tool_context

TOOL_NAME = "debug-agent-exception-hotspots"
# 0 is the debugger's id, 1 the coverage tool's, 2 the profiler's: this tool never uses those.
TOOL_ID_CANDIDATES = (3, 4, 5)
CONTROL_FLOW_EXCEPTIONS = ("StopIteration", "StopAsyncIteration", "GeneratorExit")

# The debug_agent package: a raise whose site is in it, or that happens in code the agent led
# to, is the agent's own and is kept out of the hot spots unless include_agent is true.
AGENT_PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT_STACK_FRAMES = 64  # how far up a raise's stack the agent's code is looked for

DURATION_DEFAULT = 3
DURATION_MAX = 30
LIMIT_DEFAULT = 20
LIMIT_MAX = 200

_MONITORING = getattr(sys, "monitoring", None)

_lock = threading.Lock()
_active: dict[str, Any] | None = None  # the window that is open, if any
_line_cache: dict[int, tuple[Any, list[tuple[int, int]]]] = {}  # id(code) -> (code, [(offset, line)])
_agent_code_cache: dict[int, tuple[Any, bool]] = {}  # id(code) -> (code, is the agent's own)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _register(tool_id: int) -> None:
    register = getattr(_MONITORING, "register_tool", None) or _MONITORING.use_tool_id  # 3.13+ / 3.12
    register(tool_id, TOOL_NAME)


def _free(tool_id: int) -> None:
    free = getattr(_MONITORING, "free_tool", None) or _MONITORING.free_tool_id  # 3.13+ / 3.12
    free(tool_id)


def _holders() -> list[dict[str, Any]]:
    return [{"tool_id": tool_id, "tool": _MONITORING.get_tool(tool_id)} for tool_id in range(6) if _MONITORING.get_tool(tool_id)]


def _free_tool_id() -> int | None:
    for tool_id in TOOL_ID_CANDIDATES:
        if _MONITORING.get_tool(tool_id) is None:
            return tool_id
    return None


def _is_agent_code(code: Any) -> bool:
    """Whether *code* was compiled from a file of the debug_agent package (cached per code object)."""
    cached = _agent_code_cache.get(id(code))
    if cached is None or cached[0] is not code:
        try:
            filename = os.path.abspath(code.co_filename)
            owned = filename == AGENT_PACKAGE_DIR or filename.startswith(AGENT_PACKAGE_DIR + os.sep)
        except Exception:
            owned = False
        cached = (code, owned)
        if len(_agent_code_cache) > 4096:
            _agent_code_cache.clear()
        _agent_code_cache[id(code)] = cached
    return cached[1]


def _raised_in_agent(frame: Any) -> bool:
    """Whether the raise at *frame* is the agent's own: its site, or the code that led to it, is
    the agent's. Walked once per raise site and caller per window, not once per exception."""
    f = frame
    remaining = AGENT_STACK_FRAMES
    while f is not None and remaining > 0:
        try:
            if _is_agent_code(f.f_code):
                return True
        except Exception:
            return False
        f = f.f_back
        remaining -= 1
    return False


def _line_of(code: Any, offset: int) -> int | None:
    """The source line of the instruction at *offset* of *code*, or of the nearest one before it.

    An exception raised inside C at a Python call is reported by sys.monitoring at the call,
    sometimes at an instruction of the exception table that carries no line; the nearest line
    before it is where the raising statement is.
    """
    cached = _line_cache.get(id(code))
    if cached is None or cached[0] is not code:
        starts: list[tuple[int, int]] = []
        try:
            for instruction in dis.get_instructions(code):
                if instruction.opname == "CACHE":
                    continue
                # Instruction.positions exists from 3.11; before it only the first instruction of
                # a line carries starts_line, and the nearest one before is the line.
                positions = getattr(instruction, "positions", None)
                line = getattr(positions, "lineno", None) if positions is not None else None
                if line is None:
                    line = instruction.starts_line or None
                if line is not None:
                    starts.append((instruction.offset, line))
        except Exception:
            starts = []
        starts.sort()
        cached = (code, starts)
        if len(_line_cache) > 512:
            _line_cache.clear()
        _line_cache[id(code)] = cached
    starts = cached[1]
    index = bisect.bisect_right(starts, (offset, sys.maxsize)) - 1
    if index >= 0:
        return starts[index][1]
    return getattr(code, "co_firstlineno", None)


def _site(code: Any, offset: int) -> tuple[str | None, int | None, str | None]:
    if code is None:
        return None, None, None
    return getattr(code, "co_filename", None), _line_of(code, offset), getattr(code, "co_qualname", None) or getattr(code, "co_name", None)


class _WindowBusy(Exception):
    """A window is already open."""


class _NoToolId(Exception):
    """Every tool id this tool may use is taken."""

    def __init__(self, holders: list[dict[str, Any]]) -> None:
        super().__init__("every monitoring tool id this tool may use is taken")
        self.holders = holders


def _open_window(duration: float) -> dict[str, Any]:
    """Register the callback and start counting; raises _WindowBusy or _NoToolId."""
    global _active
    with _lock:
        if _active is not None:
            raise _WindowBusy()
        tool_id = _free_tool_id()
        if tool_id is None:
            raise _NoToolId(_holders())
        session: dict[str, Any] = {
            "tool_id": tool_id,
            "duration": duration,
            "started_at": _iso_now(),
            "started": time.monotonic(),
            "counts": {},  # (code, offset, exception type, caller's code) -> raises at that site from that caller
            "agent_flags": {},  # the same key -> whether the raise is the agent's own
            "open_exceptions": {},  # thread -> the exception that is spreading there, until it is handled
        }
        counts: dict[tuple[Any, int, str, int], int] = session["counts"]
        agent_flags: dict[tuple[Any, int, str, int], bool] = session["agent_flags"]
        open_exceptions: dict[int, BaseException | None] = session["open_exceptions"]

        def on_raise(code: Any, instruction_offset: int, exc_value: BaseException) -> None:
            # Per exception: an identity check and a few dictionary operations, nothing else. The
            # RAISE event also fires for every frame the exception leaves on its way out; only
            # the first one is the raise, the rest is the same object spreading (it is kept here
            # until EXCEPTION_HANDLED, so its identity cannot be reused by a younger exception).
            ident = threading.get_ident()
            if open_exceptions.get(ident) is exc_value:
                return
            open_exceptions[ident] = exc_value
            try:
                frame = sys._getframe(1)
            except ValueError:
                frame = None
            caller = frame.f_back if frame is not None else None
            key = (code, instruction_offset, type(exc_value).__name__, id(caller.f_code) if caller is not None else 0)
            counts[key] = counts.get(key, 0) + 1
            if key not in agent_flags:
                agent_flags[key] = _raised_in_agent(frame)

        def on_handled(code: Any, instruction_offset: int, exc_value: BaseException) -> None:
            # The exception found its handler: a later raise of the same object is a new raise.
            ident = threading.get_ident()
            if open_exceptions.get(ident) is exc_value:
                open_exceptions[ident] = None

        _register(tool_id)
        try:
            _MONITORING.register_callback(tool_id, _MONITORING.events.RAISE, on_raise)
            _MONITORING.register_callback(tool_id, _MONITORING.events.EXCEPTION_HANDLED, on_handled)
            _MONITORING.set_events(tool_id, _MONITORING.events.RAISE | _MONITORING.events.EXCEPTION_HANDLED)
        except BaseException:
            try:
                _free(tool_id)
            except Exception:
                pass
            raise
        _active = session
    return session


def _close_window(session: dict[str, Any]) -> None:
    """End the window and give the tool id back; never raises, safe to call more than once."""
    global _active
    with _lock:
        current = _active
    if current is not session:
        return
    try:
        _MONITORING.set_events(session["tool_id"], 0)
    except Exception:
        pass
    try:
        _free(session["tool_id"])
    except Exception:
        pass
    with _lock:
        if _active is session:
            _active = None


def _summarize(session: dict[str, Any], limit: int, include_agent: bool = False) -> dict[str, Any]:
    """Turn the counts into hot spots; control-flow exceptions apart, the agent's own apart too."""
    sites: dict[tuple[Any, ...], int] = {}
    agent_sites: dict[tuple[Any, ...], int] = {}
    site_is_agent: dict[tuple[Any, ...], bool] = {}  # a site listed with include_agent: the agent's own
    control = {name: 0 for name in CONTROL_FLOW_EXCEPTIONS}
    total = 0
    agent_total = 0
    agent_flags = session["agent_flags"]
    for key, count in session["counts"].items():
        code, offset, exception = key[0], key[1], key[2]
        total += count
        if exception in control:
            control[exception] += count
            continue
        file, line, function = _site(code, offset)
        site = (file, line, function, exception)
        own = agent_flags.get(key, False)
        if own:
            agent_total += count
        bucket = agent_sites if own and not include_agent else sites
        bucket[site] = bucket.get(site, 0) + count
        if own:
            site_is_agent[site] = True
    ordered = sorted(sites.items(), key=lambda item: (-item[1], str(item[0][0]), item[0][1] or 0, str(item[0][2]), item[0][3]))
    return {
        "total": total,
        "control": control,
        "agent_total": agent_total,
        "entries": [
            {
                "file": file, "line": line, "function": function, "exception": exception, "count": count,
                "agent": site_is_agent.get((file, line, function, exception), False),
            }
            for (file, line, function, exception), count in ordered
        ],
        "truncated": len(ordered) > limit,
    }


def _answer(status: str, message: str | None, **extra: Any) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "available": status != "unavailable",
        "status": status,
        "duration_seconds": None,
        "window_seconds": None,
        "started_at": None,
        "ended_at": None,
        "total_exceptions": None,
        "control_flow_exceptions": {name: 0 for name in CONTROL_FLOW_EXCEPTIONS},
        "agent_exceptions": None,
        "hotspots": None,
        "truncated": False,
        "message": message,
        "error": None,
    }
    answer.update(extra)
    return answer


@debug_tool(
    "get_exception_hotspots",
    "Count the exceptions raised in a window, handled or not, by raise site (file, line, function, type), the agent's own apart; Python 3.12+",
    {
        "duration_seconds": ToolParam("How long to count, in seconds (default 3, 1 to 30)", required=False),
        "limit": ToolParam("How many raise sites to return at most (default 20, 1 to 200)", required=False),
        "include_agent": ToolParam(
            "Also list the raise sites of the agent's own code in hotspots (default false); agent_exceptions counts them either way",
            required=False,
        ),
    },
)
def get_exception_hotspots(
    duration_seconds: int = ToolParam("How long to count, in seconds (default 3, 1 to 30)", required=False, default=DURATION_DEFAULT),
    limit: int = ToolParam("How many raise sites to return at most (default 20, 1 to 200)", required=False, default=LIMIT_DEFAULT),
    include_agent: bool = ToolParam(
        "Also list the raise sites of the agent's own code in hotspots (default false); agent_exceptions counts them either way",
        required=False, default=False,
    ),
) -> dict:
    n = min(positive_int(limit, LIMIT_DEFAULT), LIMIT_MAX)
    include_agent = bool(include_agent) and str(include_agent).lower() not in ("false", "0", "no", "none")
    if _MONITORING is None:
        return _answer(
            "unavailable",
            f"sys.monitoring needs Python 3.12 or later; this process runs {sys.version.split()[0]}. "
            "The tool does not guess: on this runtime it cannot see where exceptions are raised.",
        )

    duration = min(max(positive_int(duration_seconds, DURATION_DEFAULT), 1), DURATION_MAX)
    try:
        session = _open_window(duration)
    except _WindowBusy:
        active = _active
        return _answer(
            "already_running",
            f"An exception window has been open since {active['started_at'] if active else 'a moment ago'} "
            f"for {duration} second(s); call again once it has ended. Only one window is open at a time.",
            available=True,
            duration_seconds=duration,
            started_at=active["started_at"] if active else None,
        )
    except _NoToolId as taken:
        holders = ", ".join(f"{h['tool_id']}: '{h['tool']}'" for h in taken.holders) or "none"
        return _answer(
            "unavailable",
            f"Every sys.monitoring tool id this tool may use is taken ({holders}). A debugger, a coverage "
            "tool or another profiler holds them; this tool never takes an id over.",
            python={"holders": taken.holders},
        )

    ended = session["started"] + duration
    ctx = current_tool_context()
    cancelled = False
    try:
        while True:
            remaining = ended - time.monotonic()
            if remaining <= 0:
                break
            if ctx is not None and ctx.is_cancelled():
                cancelled = True
                break
            time.sleep(min(0.05, remaining))
    finally:
        _close_window(session)

    result = _summarize(session, n, include_agent)
    window = time.monotonic() - session["started"]
    message = None
    if result["total"] == 0:
        message = "No exception was raised in the window."
    elif cancelled:
        message = "The window was cut short: the call was cancelled."
    return _answer(
        "completed",
        message,
        duration_seconds=duration,
        window_seconds=round(window, 3),
        started_at=session["started_at"],
        ended_at=_iso_now(),
        total_exceptions=result["total"],
        control_flow_exceptions=result["control"],
        agent_exceptions=result["agent_total"],
        hotspots=result["entries"][:n],
        truncated=result["truncated"],
        python={
            "monitoring_tool_id": session["tool_id"],
            "include_agent": include_agent,
            "raise_sites": len(result["entries"]),
            "total_exceptions_note": (
                "total_exceptions counts every raise of the window: the host's, the agent's own "
                "(agent_exceptions, kept out of hotspots unless include_agent) and the control-flow ones"
            ),
            "agent_rule": (
                "a raise is the agent's own when its raise site is in the debug_agent package, or the code "
                "that led to it is; decided once per raise site and caller in the window"
            ),
            "measured": (
                "every RAISE event of sys.monitoring in the window, handled or not, one count per raise; "
                "a raise inside C at a Python call (next(it), d[k]) is counted at that call"
            ),
            "control_flow_note": (
                "StopIteration, StopAsyncIteration and GeneratorExit are raised by the language to steer loops "
                "and generators: they are counted under control_flow_exceptions and never listed as hot spots"
            ),
        },
    )
