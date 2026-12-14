"""Reading what another thread's Python frames are doing, without stopping the thread.

Shared by the lock and the CPU-profile inspectors (M8). A thread blocked inside the C
implementation of ``Lock.acquire``, ``RLock.acquire``, ``time.sleep`` or a socket read has
no Python frame for that call: its top frame is the function that made the call, standing at
the call instruction. The bytecode at ``f_lasti`` names the function or method being called
and, before it, the variable it is called on.
"""

from __future__ import annotations

import dis
import os
import threading
from typing import Any

# The call instructions of Python 3.9 to 3.15, and the two that begin a ``with`` block (its
# ``__enter__`` has no CALL of its own before 3.14).
CALL_OPCODES = frozenset({
    "CALL", "CALL_KW", "CALL_FUNCTION_EX", "CALL_METHOD", "CALL_FUNCTION", "PRECALL",
    "BEFORE_WITH", "SETUP_WITH",
})
_NAME_OPCODES = frozenset({"LOAD_FAST", "LOAD_DEREF", "LOAD_NAME", "LOAD_GLOBAL", "LOAD_CLOSURE"})

# What a top frame standing in one of these calls is doing: waiting, not computing.
BLOCKING_CALLS = frozenset({
    "acquire", "_acquire", "lock", "wait", "wait_for", "join", "sleep", "hibernate",
    "get", "recv", "recv_into", "recvfrom", "recvfrom_into", "read", "readinto", "readline", "readlines",
    "select", "poll", "accept", "connect", "connect_ex", "send", "sendall", "sendto",
})

_THREADING_MODULE_FILE = os.path.abspath(threading.__file__)
_call_target_cache: dict[int, tuple[Any, dict[int, tuple[str, str | None]]]] = {}


def call_target(frame: Any) -> tuple[str, str | None] | None:
    """``(function, variable)`` the frame is calling right now; None when it is not in a call.

    ``function`` is the name of the method or function at the call instruction (``acquire``,
    ``get``, ``sleep``, ``__enter__`` for a ``with`` block); ``variable`` is the name it is
    called on when the bytecode shows one (``lock``, ``self``, a global), else None.
    """
    code = frame.f_code
    cached = _call_target_cache.get(id(code))
    if cached is None or cached[0] is not code:
        targets: dict[int, tuple[str, str | None]] = {}
        try:
            instructions = list(dis.get_instructions(code))
        except Exception:
            instructions = []
        for index, ins in enumerate(instructions):
            if ins.opname not in CALL_OPCODES:
                continue
            function = "__enter__" if ins.opname in ("BEFORE_WITH", "SETUP_WITH") else None
            variable = None
            for previous in reversed(instructions[:index]):
                if previous.opname.startswith("CALL"):  # an inner call, not the one being made
                    break
                if previous.opname in ("LOAD_ATTR", "LOAD_METHOD"):
                    if function is None:
                        function = str(previous.argval)
                elif previous.opname == "LOAD_SPECIAL" and function is None:
                    # 3.14+: with lock; loads __exit__ (1) first and __enter__ (0) second.
                    if previous.arg == 0 or "__enter__" in str(previous.argrepr):
                        function = "__enter__"
                elif previous.opname in _NAME_OPCODES and variable is None:
                    variable = str(previous.argval)
                if function is not None and variable is not None:
                    break
            if function is not None:
                targets[ins.offset] = (function, variable)
        cached = (code, targets)
        if len(_call_target_cache) > 256:
            _call_target_cache.clear()
        _call_target_cache[id(code)] = cached
    return cached[1].get(frame.f_lasti)


def is_threading_module_frame(frame: Any) -> bool:
    """True for a frame of threading.py itself: the bootstrap of a thread, or a Condition's wait."""
    try:
        return os.path.abspath(frame.f_code.co_filename) == _THREADING_MODULE_FILE
    except Exception:
        return False


def is_blocked_in_call(frame: Any) -> bool:
    """True when the frame stands in a call that waits (sleep, acquire, a queue get, a read)."""
    target = call_target(frame)
    return target is not None and target[0] in BLOCKING_CALLS


def is_idle_frame(frame: Any) -> bool:
    """True when a thread whose top frame this is waits rather than computes."""
    try:
        filename = frame.f_code.co_filename
    except Exception:
        return False
    if filename == _THREADING_MODULE_FILE or filename.startswith("<frozen importlib"):
        return True
    return is_blocked_in_call(frame)


def stack_trace(frame: Any, limit: int = 20) -> list[str]:
    """Up to *limit* frames of a thread's Python stack, innermost first."""
    out: list[str] = []
    f = frame
    while f is not None and len(out) < limit:
        out.append(f"{f.f_code.co_name} ({f.f_code.co_filename}:{f.f_lineno})")
        f = f.f_back
    return out
