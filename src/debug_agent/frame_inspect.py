"""Reading what another thread's Python frames are doing, without stopping the thread.

Shared by the lock and the CPU-profile inspectors (M8). A thread blocked inside the C
implementation of ``Lock.acquire``, ``RLock.acquire``, ``time.sleep`` or a socket read has
no Python frame for that call: its top frame is the function that made the call, standing at
the call instruction. The bytecode at ``f_lasti`` names the function or method being called
and, before it, the variable it is called on.

The reading is strict. A call is reported only when the bytecode shows exactly this shape:
the call instruction, then the arguments being loaded, then the method load (``LOAD_METHOD``,
or ``LOAD_ATTR`` with the method flag on 3.12 and later) and the name of the object it is
called on. Anything else at ``f_lasti`` is reported as *unreadable*: an instruction outside
the known set, an inner call standing among the arguments, an offset that holds no
instruction. A caller must take "unreadable" as "cannot tell what this thread is doing",
never guess a lock or an owner from it.
"""

from __future__ import annotations

import dis
import os
import sys
import threading
from typing import Any

# The call instructions of Python 3.9 to 3.15, and the two that begin a ``with`` block (its
# ``__enter__`` has no CALL of its own before 3.14).
CALL_OPCODES = frozenset({
    "CALL", "CALL_KW", "CALL_FUNCTION_EX", "CALL_FUNCTION_KW", "CALL_METHOD", "CALL_FUNCTION", "PRECALL",
    "BEFORE_WITH", "SETUP_WITH",
})
_WITH_OPCODES = frozenset({"BEFORE_WITH", "SETUP_WITH"})
_NAME_OPCODES = frozenset({
    "LOAD_FAST", "LOAD_FAST_BORROW", "LOAD_FAST_CHECK", "LOAD_DEREF", "LOAD_NAME", "LOAD_GLOBAL", "LOAD_CLOSURE",
})
# What may stand between the callee of a call and its call instruction: the arguments being
# loaded or built (lists, tuples, dicts, f-strings), the inline cache entries that follow
# some instructions (CACHE), the stack handling of 3.11 (PRECALL) and of ``with`` on 3.14+
# (COPY, SWAP). A plain attribute read among them is an argument too (socket.MSG_PEEK).
# Anything else there makes the call unreadable. PUSH_NULL is not here: it ends the walk.
_ARGUMENT_OPCODES = _NAME_OPCODES | frozenset({
    "LOAD_CONST", "LOAD_SMALL_INT", "LOAD_COMMON_CONSTANT", "KW_NAMES", "PRECALL",
    "SWAP", "COPY", "CACHE", "EXTENDED_ARG",
    "BUILD_LIST", "BUILD_TUPLE", "BUILD_MAP", "BUILD_CONST_KEY_MAP", "BUILD_STRING", "BUILD_SLICE", "LIST_TO_TUPLE",
    "LIST_APPEND", "LIST_EXTEND", "SET_UPDATE", "MAP_ADD", "DICT_UPDATE", "DICT_MERGE", "FORMAT_VALUE", "CONVERT_VALUEOF",
})

# What a top frame standing in one of these calls is doing: waiting, not computing. ``__enter__``
# is the wait of ``with lock:`` (and of any other context manager being opened).
BLOCKING_CALLS = frozenset({
    "acquire", "_acquire", "lock", "__enter__", "wait", "wait_for", "join", "sleep", "hibernate",
    "get", "recv", "recv_into", "recvfrom", "recvfrom_into", "read", "readinto", "readline", "readlines",
    "select", "poll", "accept", "connect", "connect_ex", "send", "sendall", "sendto",
})

_THREADING_MODULE_FILE = os.path.abspath(threading.__file__)
_call_state_cache: dict[int, tuple[Any, dict[int, tuple[str, str | None, str | None]]]] = {}

METHOD = "method"  # a method call: obj.acquire(...), with lock:
PLAIN = "plain"  # a call whose callee is not a method load: print(obj.lock), helper(x)
UNREADABLE = "unreadable"  # standing in a call whose shape is not one of the two above


def _is_method_load(instruction: Any) -> bool:
    """Whether a LOAD_ATTR instruction loads a method for a call (the low bit of its argument)."""
    return instruction.opname == "LOAD_ATTR" and sys.version_info >= (3, 12) and (instruction.arg or 0) & 1 == 1


def _is_plain_callee(instruction: Any) -> bool:
    """Whether a LOAD_GLOBAL instruction loads the callee of a call to a plain function.

    Since 3.11 the low bit of the argument says that the instruction also pushes the NULL
    that marks the callable (``NULL + print``).
    """
    return instruction.opname == "LOAD_GLOBAL" and sys.version_info >= (3, 11) and (instruction.arg or 0) & 1 == 1


def _object_name(instructions: list[Any], position: int, skip: frozenset[str] = frozenset()) -> str | None:
    """The name the instruction at *position* is called on: the name load right before it."""
    for previous in reversed(instructions[:position]):
        if previous.opname in ("EXTENDED_ARG", "CACHE") or previous.opname in skip:
            continue
        return str(previous.argval) if previous.opname in _NAME_OPCODES else None
    return None


# The stack handling that stands between the __enter__ load of `with lock;` and its object on 3.14+.
_WITH_STACK_OPCODES = frozenset({"SWAP", "COPY", "LOAD_SPECIAL"})


# What breaks a straight-line walk back through a call's arguments: a jump, a loop, a return,
# an exception handler. A call whose arguments hold one of these is left UNREADABLE.
_UNSTEADY = frozenset({
    "FOR_ITER", "END_ASYNC_FOR", "CLEANUP_THROW", "WITH_EXCEPT_START", "RERAISE", "RAISE_VARARGS", "RETURN_VALUE",
    "RETURN_CONST", "RETURN_GENERATOR", "YIELD_VALUE", "YIELD_FROM", "PUSH_EXC_INFO", "CHECK_EXC_MATCH",
    "BEGIN_FINALLY", "END_FINALLY", "CALL_FINALLY", "POP_FINALLY", "POP_BLOCK", "SETUP_FINALLY", "SETUP_ASYNC_WITH",
})


def _unsteady(opname: str) -> bool:
    return opname in _UNSTEADY or "JUMP" in opname or opname.startswith("SEND")


def _consumed(call: Any) -> int | None:
    """How many stack slots a call instruction takes when it executes, on its own version."""
    argc = call.arg or 0
    if call.opname in ("CALL", "CALL_METHOD"):
        return argc + 2  # the callable and its self-or-NULL (or the method and its object), and the arguments
    if call.opname == "CALL_KW":
        return argc + 3  # 3.14+: and the tuple of keyword names, pushed right before the call
    if call.opname == "CALL_FUNCTION":
        return argc + 1  # up to 3.10: the callable and the arguments
    if call.opname == "CALL_FUNCTION_KW":
        return argc + 2  # up to 3.9: and the tuple of keyword names
    try:  # CALL_FUNCTION_EX: the arguments come as one or two iterables
        return 1 - int(dis.stack_effect(call.opcode, call.arg, jump=False))
    except Exception:
        return None


def _effect(instruction: Any) -> int | None:
    """The net number of stack items an instruction pushes (negative: it pops more than it pushes).

    The calls are counted here rather than asked from ``dis.stack_effect``, whose answer for
    3.11's CALL and PRECALL is not the real stack change. Everything else is ``dis``: PUSH_NULL
    and the NULL that LOAD_GLOBAL pushes (3.11+), the method flag of LOAD_ATTR (3.12+).
    """
    opname = instruction.opname
    if opname == "PUSH_NULL":  # 3.11+: pushes the NULL that marks a plain callable
        return 1
    if opname in _NO_STACK:
        return 0
    if opname in CALL_OPCODES and opname not in _WITH_OPCODES:
        consumed = _consumed(instruction)
        return None if consumed is None else 1 - consumed
    try:
        return int(dis.stack_effect(instruction.opcode, instruction.arg, jump=False))
    except Exception:
        return None


# How many stack slots the callee of each call instruction occupies when the call executes.
_CALLEE_SLOTS = {"CALL": 2, "CALL_KW": 2, "CALL_METHOD": 2, "CALL_FUNCTION": 1, "CALL_FUNCTION_KW": 1}
# Instructions of a call sequence that neither push nor pop anything.
_NO_STACK = ("PRECALL", "KW_NAMES", "PUSH_NULL", "NOP", "RESUME", "COPY_FREE_VARS", "MAKE_CELL", "RETURN_GENERATOR")


def _arguments_start(instructions: list[Any], index: int, slots: int) -> int | None:
    """The first instruction of the arguments of the call at *index*.

    ``dis.stack_effect`` knows every version's calling convention, so the arguments are counted
    the same way on 3.9 (``CALL_FUNCTION_KW`` with its names tuple) and on 3.14 (``CALL_KW``).
    None when a jump, a loop or a handler stands among the arguments.
    """
    remaining = slots
    position = index - 1
    while remaining > 0:
        if position < 0:
            return None
        previous = instructions[position]
        if previous.is_jump_target or _unsteady(previous.opname):
            return None
        effect = _effect(previous)
        if effect is None:
            return None
        remaining -= effect
        if remaining < 0:
            return None
        position -= 1
    return position + 1


def _callee(instructions: list[Any], arguments_start: int) -> tuple[str, str | None, str | None]:
    """The instruction that loads what is called, and what it says."""
    position = arguments_start - 1
    while position >= 0 and instructions[position].opname in _NO_STACK:
        position -= 1
    if position < 0:
        return UNREADABLE, None, None
    loader = instructions[position]
    if loader.opname == "LOAD_METHOD" or loader.opname == "LOAD_ATTR":
        # LOAD_METHOD (3.7 to 3.12), LOAD_ATTR with the method flag (3.12+), and before 3.12 the
        # plain LOAD_ATTR of ``obj.method(key=value)``: the last load of the callee expression
        # names the method; the object is the name load right before it, when it is one.
        return METHOD, str(loader.argval), _object_name(instructions, position)
    if loader.opname in _NAME_OPCODES:
        return PLAIN, None, None  # a plain function called by name
    return UNREADABLE, None, None  # the callee is an expression this reader does not take apart


def _call_states(code: Any) -> dict[int, tuple[str, str | None, str | None]]:
    """Per call instruction of *code*: ``(kind, function, variable)``."""
    try:
        instructions = [ins for ins in dis.get_instructions(code) if ins.opname not in ("CACHE", "EXTENDED_ARG")]
    except Exception:
        return {}
    states: dict[int, tuple[str, str | None, str | None]] = {}
    precalls: list[Any] = []
    for index, ins in enumerate(instructions):
        if ins.opname not in CALL_OPCODES:
            continue
        if ins.opname == "PRECALL":  # 3.11: the thread may be standing here, just before its CALL
            precalls.append(ins)
            continue
        if ins.opname in _WITH_OPCODES:
            states[ins.offset] = (METHOD, "__enter__", _object_name(instructions, index))
            continue
        special = next(
            (p for p in instructions[max(0, index - 8):index] if p.opname == "LOAD_SPECIAL" and (p.arg == 0 or "__enter__" in str(p.argrepr))),
            None,
        )
        if special is not None:  # 3.14+: `with lock:` calls __enter__ through LOAD_SPECIAL
            states[ins.offset] = (METHOD, "__enter__", _object_name(instructions, instructions.index(special), _WITH_STACK_OPCODES))
            continue
        consumed = _consumed(ins)
        slots = consumed - _CALLEE_SLOTS.get(ins.opname, 2) if consumed is not None else None
        arguments_start = _arguments_start(instructions, index, slots) if slots is not None else None
        if arguments_start is None:
            states[ins.offset] = (UNREADABLE, None, None)
            continue
        states[ins.offset] = _callee(instructions, arguments_start)
    for ins in precalls:  # the state of the CALL that follows
        following = next((p for p in instructions if p.offset > ins.offset and p.opname in CALL_OPCODES and p.opname != "PRECALL"), None)
        if following is not None and following.offset in states:
            states[ins.offset] = states[following.offset]
    return states


def call_state(frame: Any) -> tuple[str, str | None, str | None] | None:
    """What the frame's thread is doing at ``f_lasti``.

    None when the frame is not standing in a call. Otherwise ``(kind, function, variable)``:
    ``(METHOD, "acquire", "lock")`` for ``lock.acquire()``, ``(METHOD, "__enter__", "lock")``
    for ``with lock:``, ``(PLAIN, None, None)`` for a call that is not a method call, and
    ``(UNREADABLE, None, None)`` when the call instruction is there but its shape is not known.
    """
    code = frame.f_code
    cached = _call_state_cache.get(id(code))
    if cached is None or cached[0] is not code:
        cached = (code, _call_states(code))
        if len(_call_state_cache) > 256:
            _call_state_cache.clear()
        _call_state_cache[id(code)] = cached
    state = cached[1].get(frame.f_lasti)
    if state is None and _inside_call_entries(frame.f_code, frame.f_lasti):
        # f_lasti lies in the entries that follow a call instruction: the thread is in that call.
        return (UNREADABLE, None, None)
    return state


def _inside_call_entries(code: Any, lasti: int) -> bool:
    """Whether *lasti* is past a call instruction but before the next instruction."""
    try:
        instructions = [ins for ins in dis.get_instructions(code) if ins.offset <= lasti]
    except Exception:
        return False
    if not instructions:
        return False
    last = instructions[-1]
    return last.offset != lasti and last.opname in CALL_OPCODES


def call_target(frame: Any) -> tuple[str, str | None] | None:
    """``(function, variable)`` of the method call the frame stands in; None otherwise."""
    state = call_state(frame)
    if state is None or state[0] != METHOD:
        return None
    return state[1], state[2]


def unreadable_call(frame: Any) -> bool:
    """True when the frame stands in a call whose callee cannot be read: 'cannot tell'."""
    state = call_state(frame)
    return state is not None and state[0] == UNREADABLE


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
