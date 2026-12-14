"""Locks inspector: deadlock detection and lock contention analysis.

Register locks at runtime so the inspector can track them:

    from debug_agent.inspectors.locks_inspector import register_lock
    register_lock("order_lock", my_threading_lock)

Analyses ``threading.Lock`` / ``threading.RLock`` contention and detects
deadlock cycles using thread frame inspection combined with registered lock
ownership metadata.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Any

from debug_agent import frame_inspect
from debug_agent.tool_registry import debug_tool, ToolParam


# ─── Registration ──────────────────────────────────────────────────────────────

_registered_locks: dict[str, Any] = {}

# Metadata tracked per registered lock for wait-count and ownership.
#   key   -> lock object id()  (so identical locks registered under
#           multiple names share metadata)
_lock_meta: dict[int, dict[str, Any]] = {}


def register_lock(name: str, lock: Any) -> None:
    """Register a lock (threading.Lock / RLock / custom) under *name*."""
    _registered_locks[name] = lock
    key = id(lock)
    if key not in _lock_meta:
        _lock_meta[key] = {
            "names": [],
            "wait_count": 0,
            "acquire_count": 0,
            "last_owner": None,
            "last_acquired_at": None,
        }
    if name not in _lock_meta[key]["names"]:
        _lock_meta[key]["names"].append(name)


def record_lock_acquire(lock: Any, owner: str | None = None) -> None:
    """Record that *lock* was acquired (call from instrumented acquire paths)."""
    meta = _lock_meta.get(id(lock))
    if meta is None:
        return
    meta["acquire_count"] += 1
    meta["last_owner"] = owner or threading.current_thread().name
    meta["last_acquired_at"] = time.time()


def record_lock_wait(lock: Any) -> None:
    """Record that a thread started waiting on *lock*."""
    meta = _lock_meta.get(id(lock))
    if meta is None:
        return
    meta["wait_count"] += 1


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _lock_is_locked(lock: Any) -> bool:
    """Best-effort non-blocking check whether *lock* is currently held."""
    try:
        if lock.acquire(blocking=False):
            lock.release()
            return False
        return True
    except Exception:
        # RLock held by the current thread can be acquired again, so a
        # successful acquire may still mean it is locked by us.
        return False


def _get_waiter_threads() -> dict[int, str]:
    """Map thread-ident -> thread name for all live threads."""
    return {t.ident: t.name for t in threading.enumerate()}


def _thread_state(tid: int) -> str | None:
    """Return a short label for what *tid* is currently doing in its top frame."""
    frames = sys._current_frames()
    frame = frames.get(tid)
    if frame is None:
        return None
    code = frame.f_code
    func = code.co_name
    if func in ("_bootstrap", "_bootstrap_inner", "run"):
        return None
    return f"{func} ({code.co_filename}:{frame.f_lineno})"


def _find_lock_name(lock: Any) -> str | None:
    """Resolve a registered lock object back to one of its names."""
    meta = _lock_meta.get(id(lock))
    if meta and meta["names"]:
        return meta["names"][0]
    for name, obj in _registered_locks.items():
        if obj is lock:
            return name
    return None


def _detect_waiting_threads() -> dict[str, list[str]]:
    """Heuristic: which threads are blocked waiting on a lock.

    Walks every live thread's current frame chain looking for
    ``acquire`` / ``lock`` frames, then maps the lock to a registered name
    when possible.
    """
    frames = sys._current_frames()
    thread_names = _get_waiter_threads()
    waiting: dict[str, list[str]] = {}

    for tid, name in thread_names.items():
        frame = frames.get(tid)
        if frame is None:
            continue
        f = frame
        depth = 0
        while f and depth < 20:
            func = f.f_code.co_name
            if func in ("acquire", "_acquire", "wait", "lock"):
                # If a local named 'lock' / 'self' exists, try to resolve it
                lock_name = None
                for var in ("lock", "self", "mutex", "_lock"):
                    obj = f.f_locals.get(var)
                    if obj is not None:
                        lock_name = _find_lock_name(obj)
                        if lock_name:
                            break
                key = lock_name or func
                waiting.setdefault(key, []).append(name)
                break
            f = f.f_back
            depth += 1

    return waiting


# ─── Tools ────────────────────────────────────────────────────────────────────


@debug_tool(
    "get_lock_contention",
    "Analyze threading.Lock/RLock contention: which threads wait on which locks",
)
def get_lock_contention() -> dict:
    if not _registered_locks:
        return {
            "registered_locks": 0,
            "waiting_threads": {},
            "message": (
                "No locks registered. Use register_lock(name, lock) to track them."
            ),
        }

    waiting = _detect_waiting_threads()

    lock_states: list[dict[str, Any]] = []
    for name, lock in _registered_locks.items():
        meta = _lock_meta.get(id(lock), {})
        lock_states.append({
            "name": name,
            "locked": _lock_is_locked(lock),
            "wait_count": meta.get("wait_count", 0),
            "acquire_count": meta.get("acquire_count", 0),
            "last_owner": meta.get("last_owner"),
            "last_acquired_at": meta.get("last_acquired_at"),
        })

    return {
        "registered_locks": len(_registered_locks),
        "locks": lock_states,
        "waiting_threads": waiting,
        "total_threads": threading.active_count(),
    }


_ACQUIRE_FRAME_NAMES = ("acquire", "_acquire", "lock")
_ACQUIRE_METHOD_NAMES = frozenset({"acquire", "_acquire", "lock", "__enter__"})  # what a blocked frame is calling
STACK_TRACE_FRAMES = 20

# The reading of another thread's frames lives in debug_agent.frame_inspect (shared with the
# CPU profiler); these are the names this module used before.
_call_target = frame_inspect.call_target
_call_state = frame_inspect.call_state
_is_threading_module_frame = frame_inspect.is_threading_module_frame
_stack_trace = frame_inspect.stack_trace


def _lock_in_frame(frame: Any, variable: str | None) -> str | None:
    """The registered lock a blocked frame waits on, when it can be found among its locals."""
    if variable:
        obj = frame.f_locals.get(variable, frame.f_globals.get(variable))
        name = _find_lock_name(obj)
        if name:
            return name
    for var in ("lock", "self", "mutex", "_lock"):
        obj = frame.f_locals.get(var)
        if obj is not None:
            name = _find_lock_name(obj)
            if name:
                return name
    return None


def _scan_blocked_threads() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Threads whose Python stack stands in a lock acquisition, and threads it cannot tell about.

    Two shapes are seen: a frame inside a Python-level ``acquire`` (a Condition, a wrapper
    class), and a top frame stopped at a call to ``acquire`` / ``__enter__`` of a lock whose
    acquire is written in C (``threading.Lock``, ``threading.RLock``). The lock is resolved
    to a registered name when the frame's locals hold it.

    The second result holds the threads whose top frame stands in a call whose callee cannot
    be read from the bytecode (an instruction or an offset this agent does not know). They are
    taken neither as blocked nor as running: only counted, so that no lock or owner is ever
    reported for them.
    """
    frames = sys._current_frames()
    own = threading.get_ident()  # the thread taking the scan: it is running this code, not waiting
    blocked: dict[str, dict[str, Any]] = {}
    unreadable: dict[str, dict[str, Any]] = {}
    for thread in threading.enumerate():
        if thread.ident == own:
            continue
        frame = frames.get(thread.ident)
        if frame is None:
            continue
        f: Any = frame
        depth = 0
        waiting_on: str | None = None
        found = False
        while f is not None and depth < STACK_TRACE_FRAMES:
            if f.f_code.co_name in _ACQUIRE_FRAME_NAMES:
                found = True
                waiting_on = _lock_in_frame(f, None)
                break
            if f is frame and not _is_threading_module_frame(f):
                # Only the top frame can be standing in a call that has no Python frame. The
                # frames of threading.py itself (Condition.wait on a queue's condition, the
                # idle wait of a worker) are not a lock acquisition of the application.
                state = _call_state(f)
                if state is not None and state[0] == frame_inspect.UNREADABLE:
                    unreadable[thread.name] = {"thread_id": thread.ident, "stack_trace": _stack_trace(frame)}
                    break
                if state is not None and state[0] == frame_inspect.METHOD and state[1] in _ACQUIRE_METHOD_NAMES:
                    found = True
                    waiting_on = _lock_in_frame(f, state[2])
                    break
            f = f.f_back
            depth += 1
        if found:
            blocked[thread.name] = {
                "thread_id": thread.ident,
                "waiting_on_lock": waiting_on,
                "stack_trace": _stack_trace(frame),
            }
    return blocked, unreadable


@debug_tool(
    "detect_deadlock",
    "Find threads deadlocked on locks: each thread in a circular wait with the lock it waits for and its owner (heuristic)",
)
def detect_deadlock() -> dict:
    blocked, unreadable = _scan_blocked_threads()
    thread_waits_for: dict[str, str | None] = {  # thread name -> registered lock name
        name: info["waiting_on_lock"] for name, info in blocked.items() if info["waiting_on_lock"]
    }

    # Resolve current owners of registered locks.
    lock_owner: dict[str, str | None] = {}
    for lock_name, lock in _registered_locks.items():
        meta = _lock_meta.get(id(lock), {})
        owner = meta.get("last_owner")
        if _lock_is_locked(lock) and owner:
            lock_owner[lock_name] = owner
        elif not _lock_is_locked(lock):
            lock_owner[lock_name] = None

    # Detect a cycle: T1 waits-on L1 owned-by T2 waits-on L2 owned-by T1 ...
    def _trace(start_thread: str) -> tuple[list[str], list[str]] | None:
        chain: list[str] = [start_thread]
        threads_on_chain = [start_thread]
        current = start_thread
        seen: set[str] = {start_thread}
        while True:
            lock_name = thread_waits_for.get(current)
            if lock_name is None:
                return None
            owner = lock_owner.get(lock_name)
            if owner is None:
                return None
            chain.append(f"-> waits on lock '{lock_name}'")
            chain.append(f"-> owned by thread '{owner}'")
            if owner == start_thread:
                chain.append("-> CYCLE DETECTED (back to start)")
                return chain, threads_on_chain
            if owner in seen:
                # Cycle that doesn't involve start_thread
                chain.append(f"-> CYCLE DETECTED (thread '{owner}' revisited)")
                return chain, threads_on_chain[threads_on_chain.index(owner):]
            seen.add(owner)
            threads_on_chain.append(owner)
            current = owner

    cycles: list[list[str]] = []
    deadlocked: dict[str, dict[str, Any]] = {}
    for thread_name in thread_waits_for:
        traced = _trace(thread_name)
        if traced is None:
            continue
        chain, cycle_threads = traced
        cycles.append(chain)
        for name in cycle_threads:
            lock_name = thread_waits_for.get(name)
            deadlocked[name] = {
                "name": name,
                "state": "waiting",
                "waiting_on_lock": lock_name,
                "lock_owner": lock_owner.get(lock_name) if lock_name else None,
                "stack_trace": blocked[name]["stack_trace"],
            }

    # Deduplicate cycles by content
    unique_cycles: list[list[str]] = []
    for c in cycles:
        if c not in unique_cycles:
            unique_cycles.append(c)

    waiting_threads = [
        {
            "thread_id": blocked[name]["thread_id"],
            "thread_name": name,
            "waiting_on_lock": lock_name,
            "lock_owner": lock_owner.get(lock_name),
            "wait_ms": None,  # the runtime records when a thread began to wait nowhere
        }
        for name, lock_name in sorted(thread_waits_for.items())
    ]
    resolved_waits = [entry for entry in waiting_threads if entry["lock_owner"] is not None]
    if unique_cycles:
        risk_level = "high"
        names = ", ".join(sorted(deadlocked) or {name for name in thread_waits_for})
        recommendation = (
            f"Circular wait between threads {names}: make every thread acquire the locks involved in the same "
            "order, or acquire them with a timeout so a stuck thread can recover."
        )
    elif resolved_waits:
        risk_level = "elevated"
        recommendation = (
            f"No deadlock: {len(resolved_waits)} thread(s) wait on a lock another thread holds right now, "
            "and nothing closes a circle. Look at the holder if the wait does not end."
        )
    elif blocked or unreadable:
        risk_level = "low"
        parts = []
        if blocked:
            parts.append(
                f"{len(blocked)} thread(s) stand in a lock acquisition whose lock is not registered; "
                "register it with register_lock(name, lock) to see who holds it"
            )
        if unreadable:
            parts.append(
                f"{len(unreadable)} thread(s) stand in a call whose callee cannot be read from the bytecode "
                "of this Python: they may be waiting on a lock, and nothing is attributed to them"
            )
        recommendation = ". ".join(parts) + "."
    else:
        risk_level = "none"
        recommendation = "No thread is waiting on a lock."

    if not _registered_locks and not unique_cycles:
        detection = "unavailable"
        if not blocked:
            recommendation = "No lock is registered, so no wait graph can be built. Register locks with register_lock(name, lock)."
            if unreadable:
                recommendation += (
                    f" {len(unreadable)} thread(s) stand in a call whose callee cannot be read from the bytecode "
                    "of this Python; nothing is attributed to them."
                )
    else:
        detection = "heuristic"

    return {
        "deadlock_detected": bool(unique_cycles),
        "detection": detection,
        "blocked_thread_count": len(blocked),
        "deadlocked_threads": [deadlocked[name] for name in sorted(deadlocked)],
        "waiting_threads": waiting_threads,
        "cycle_count": len(unique_cycles),
        "risk_level": risk_level,
        "recommendation": recommendation,
        "python": {
            # Threads the heuristic cannot tell about: standing in a call whose callee the bytecode
            # does not show. Counted here, attributed to no lock and no owner.
            "unreadable_top_frames": len(unreadable),
            "unreadable_threads": [
                f"{name}: {info['stack_trace'][0]}" if info["stack_trace"] else name
                for name, info in sorted(unreadable.items())[:20]
            ],
            "detection_note": (
                "heuristic: a thread is taken as blocked when its top frame stands in a call to acquire "
                "or __enter__ of a lock, or inside a Python-level acquire; a call whose callee cannot "
 "be read is counted under unreadable_top_frames and attributed to nothing"
            ),
        },
        # Keys this tool returned before M8 stay as they were.
        "cycles": unique_cycles,
        "threads_waiting": thread_waits_for,
        "lock_ownership": lock_owner,
    }


@debug_tool(
    "get_thread_locks",
    "List all registered locks with state (locked/unlocked, owner, wait count)",
)
def get_thread_locks() -> dict:
    if not _registered_locks:
        return {
            "count": 0,
            "locks": [],
            "message": "No locks registered. Use register_lock(name, lock).",
        }

    locks: list[dict[str, Any]] = []
    for name, lock in _registered_locks.items():
        meta = _lock_meta.get(id(lock), {})
        locked = _lock_is_locked(lock)
        locks.append({
            "name": name,
            "type": type(lock).__name__,
            "locked": locked,
            "owner_thread": meta.get("last_owner") if locked else None,
            "wait_count": meta.get("wait_count", 0),
            "acquire_count": meta.get("acquire_count", 0),
            "last_acquired_at": meta.get("last_acquired_at"),
        })

    return {
        "count": len(locks),
        "locks": locks,
    }
