"""Locks inspector: deadlock detection and lock contention analysis.

Register locks at runtime so the inspector can track them:

    from debug_agent.inspectors.locks_inspector import register_lock
    register_lock("order_lock", my_threading_lock)

Analyses ``threading.Lock`` / ``threading.RLock`` contention and detects
deadlock cycles using thread frame inspection combined with registered lock
ownership metadata.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any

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
# The call instructions of Python 3.9 to 3.15, and the two that begin a ``with`` block (its
# ``__enter__`` has no CALL of its own before 3.14).
_CALL_OPCODES = frozenset({
    "CALL", "CALL_KW", "CALL_FUNCTION_EX", "CALL_METHOD", "CALL_FUNCTION", "PRECALL",
    "BEFORE_WITH", "SETUP_WITH",
})
_NAME_OPCODES = frozenset({"LOAD_FAST", "LOAD_DEREF", "LOAD_NAME", "LOAD_GLOBAL", "LOAD_CLOSURE"})
_call_target_cache: dict[int, tuple[Any, dict[int, tuple[str, str | None]]]] = {}


def _call_target(frame: Any) -> tuple[str, str | None] | None:
    """``(method, variable)`` the frame is calling right now; None when it is not in a call.

    A thread blocked in the C implementation of ``Lock.acquire`` or ``RLock.acquire`` (or at
    the ``__enter__`` of ``with lock:``) has no Python frame for the call: its top frame is the
    function that made the call, standing at the call instruction. The bytecode at
    ``f_lasti`` names the method, and the instruction before it the variable the method is
    called on, which is where the lock object can be read from.
    """
    import dis

    code = frame.f_code
    cached = _call_target_cache.get(id(code))
    if cached is None or cached[0] is not code:
        targets: dict[int, tuple[str, str | None]] = {}
        try:
            instructions = list(dis.get_instructions(code))
        except Exception:
            instructions = []
        for index, ins in enumerate(instructions):
            if ins.opname not in _CALL_OPCODES:
                continue
            method = "__enter__" if ins.opname in ("BEFORE_WITH", "SETUP_WITH") else None
            variable = None
            for previous in reversed(instructions[:index]):
                if previous.opname.startswith("CALL"):  # an inner call, not the one being made
                    break
                if previous.opname in ("LOAD_ATTR", "LOAD_METHOD"):
                    if method is None:
                        method = str(previous.argval)
                elif previous.opname == "LOAD_SPECIAL" and method is None:
                    # 3.14+: with lock; loads __exit__ (1) first and __enter__ (0) second.
                    if previous.arg == 0 or "__enter__" in str(previous.argrepr):
                        method = "__enter__"
                elif previous.opname in _NAME_OPCODES and variable is None:
                    variable = str(previous.argval)
                if method is not None and variable is not None:
                    break
            if method is not None:
                targets[ins.offset] = (method, variable)
        cached = (code, targets)
        if len(_call_target_cache) > 256:
            _call_target_cache.clear()
        _call_target_cache[id(code)] = cached
    return cached[1].get(frame.f_lasti)


_THREADING_MODULE_FILE = os.path.abspath(threading.__file__)


def _is_threading_module_frame(frame: Any) -> bool:
    try:
        return os.path.abspath(frame.f_code.co_filename) == _THREADING_MODULE_FILE
    except Exception:
        return False


def _stack_trace(frame: Any) -> list[str]:
    """Up to STACK_TRACE_FRAMES frames of a thread's Python stack, innermost first."""
    out: list[str] = []
    f = frame
    while f is not None and len(out) < STACK_TRACE_FRAMES:
        out.append(f"{f.f_code.co_name} ({f.f_code.co_filename}:{f.f_lineno})")
        f = f.f_back
    return out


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


def _scan_blocked_threads() -> dict[str, dict[str, Any]]:
    """Threads whose Python stack stands in a lock acquisition (the heuristic's wait graph).

    Two shapes are seen: a frame inside a Python-level ``acquire`` (a Condition, a wrapper
    class), and a top frame stopped at a call to ``acquire`` / ``__enter__`` of a lock whose
    acquire is written in C (``threading.Lock``, ``threading.RLock``). The lock is resolved
    to a registered name when the frame's locals hold it.
    """
    frames = sys._current_frames()
    blocked: dict[str, dict[str, Any]] = {}
    for thread in threading.enumerate():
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
                target = _call_target(f)
                if target is not None and target[0] in _ACQUIRE_METHOD_NAMES:
                    found = True
                    waiting_on = _lock_in_frame(f, target[1])
                    break
            f = f.f_back
            depth += 1
        if found:
            blocked[thread.name] = {
                "thread_id": thread.ident,
                "waiting_on_lock": waiting_on,
                "stack_trace": _stack_trace(frame),
            }
    return blocked


@debug_tool(
    "detect_deadlock",
    "Find threads deadlocked on locks: each thread in a circular wait with the lock it waits for and its owner (heuristic)",
)
def detect_deadlock() -> dict:
    blocked = _scan_blocked_threads()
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
    elif blocked:
        risk_level = "low"
        recommendation = (
            f"{len(blocked)} thread(s) stand in a lock acquisition whose lock is not registered. "
            "Register it with register_lock(name, lock) to see who holds it."
        )
    else:
        risk_level = "none"
        recommendation = "No thread is waiting on a lock."

    if not _registered_locks and not unique_cycles:
        detection = "unavailable"
        if not blocked:
            recommendation = "No lock is registered, so no wait graph can be built. Register locks with register_lock(name, lock)."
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
