"""The call shapes the frame reader must get right, on every interpreter the package supports.

The reader (``debug_agent.frame_inspect``) is what lets ``detect_deadlock`` see a thread blocked
in a lock and the CPU sampler tell a waiting thread from a busy one. Its first version was written
against 3.11's bytecode and read nothing on 3.9 and 3.10 (CI run 49408976079). This file needs
only the standard library next to the module, so it runs on 3.9 to 3.15 and names each shape.
"""

from __future__ import annotations

import dis
import sys
import threading
import time

import pytest

from debug_agent import frame_inspect as F

METHOD, PLAIN, UNREADABLE = F.METHOD, F.PLAIN, F.UNREADABLE


class _Frame:
    """What the reader reads of a frame: its code, f_lasti, locals and globals."""

    f_back = None
    f_lineno = 1

    def __init__(self, code, lasti, locals_=None):
        self.f_code = code
        self.f_lasti = lasti
        self.f_locals = dict(locals_ or {})
        self.f_globals = {}


def _function(source, name):
    module = compile(source, "<frame reader shapes>", "exec")
    return next(c for c in module.co_consts if hasattr(c, "co_code") and c.co_name == name)


def _last_call(code):
    calls = [
        i for i in dis.get_instructions(code)
        if i.opname in F.CALL_OPCODES and i.opname != "PRECALL" and i.opname not in ("SETUP_WITH", "BEFORE_WITH")
    ]
    return calls[-1]


# (label, source, function, answer at the last call of the function)
CASES = [
    ("lock.acquire()", "def f(lock):\n    lock.acquire()\n", "f", (METHOD, "acquire", "lock")),
    ("lock.acquire(timeout=2)", "def f(lock):\n    lock.acquire(timeout=2)\n", "f", (METHOD, "acquire", "lock")),
    ("lock.acquire(1, 2)", "def f(lock):\n    lock.acquire(1, 2)\n", "f", (METHOD, "acquire", "lock")),
    ("work_queue.get(block=True)", "def q(work_queue):\n    work_queue.get(block=True)\n", "q", (METHOD, "get", "work_queue")),
    ("time.sleep(1)", "def s(time):\n    time.sleep(1)\n", "s", (METHOD, "sleep", "time")),
    ("self.lock.acquire()", "def j(self):\n    self.lock.acquire()\n", "j", (METHOD, "acquire", None)),
    ("a.b.c(1)", "def k(a):\n    a.b.c(1)\n", "k", (METHOD, "c", None)),
    ("a[0].m(1)", "def n(a):\n    a[0].m(1)\n", "n", (METHOD, "m", None)),
    ("lock.acquire(helper(1)) outer", "def l(lock, helper):\n    lock.acquire(helper(1))\n", "l", (METHOD, "acquire", "lock")),
    # A comprehension among the arguments: up to 3.11 it is an inner call, and the outer call is
    # read; from 3.12 it is inlined and its loop is a jump among the arguments: cannot tell.
    ("lock.acquire([x for x in y])", "def r(lock, y):\n    lock.acquire([x for x in y])\n", "r", (METHOD, "acquire", "lock")),
    ("sock.recv(1, socket.MSG_PEEK)", "def t(sock, socket):\n    sock.recv(1, socket.MSG_PEEK)\n", "t", (METHOD, "recv", "sock")),
    ("select.select([sock], [], [sock], 0)", "def u(select, sock):\n    select.select([sock], [], [sock], 0)\n", "u", (METHOD, "select", "select")),
    ("print(obj.lock)", "def g(obj):\n    print(obj.lock)\n", "g", (PLAIN, None, None)),
    ("helper(1)", "def h(helper):\n    helper(1)\n", "h", (PLAIN, None, None)),
    ("helper()", "def h0(helper):\n    helper()\n", "h0", (PLAIN, None, None)),
    ("f(x.y)", "def i(f, x):\n    f(x.y)\n", "i", (PLAIN, None, None)),
    ("f(g(x)) outer", "def o(f, g, x):\n    f(g(x))\n", "o", (PLAIN, None, None)),
    ("helper([x for x in y]) outer", "def m(helper, y):\n    helper([x for x in y])\n", "m", (PLAIN, None, None)),
    ("d[k](1)", "def v(d, k):\n    d[k](1)\n", "v", (UNREADABLE, None, None)),
    ("f(1 if c else 2)", "def w(f, c):\n    f(1 if c else 2)\n", "w", (UNREADABLE, None, None)),
]




@pytest.mark.parametrize("label, source, name, expected", CASES, ids=[case[0] for case in CASES])
def test_frame_reader_reads_the_call_shape(label, source, name, expected):
    if "for x in y" in label and sys.version_info >= (3, 12):
        expected = (UNREADABLE, None, None)
    code = _function(source, name)
    call = _last_call(code)
    assert F.call_state(_Frame(code, call.offset, {})) == expected


def test_frame_reader_reads_the_with_block():
    code = _function("def w(lock):\n    with lock:\n        pass\n", "w")
    if sys.version_info >= (3, 14):
        opener = [i for i in dis.get_instructions(code) if i.opname == "CALL"][0]  # the __enter__ call
    else:
        opener = next(i for i in dis.get_instructions(code) if i.opname in ("SETUP_WITH", "BEFORE_WITH"))
    assert F.call_state(_Frame(code, opener.offset, {"lock": object()})) == (METHOD, "__enter__", "lock")


@pytest.mark.parametrize("shape", ["method", "with"])
def test_frame_reader_sees_a_real_thread_blocked_in_a_lock(shape):
    lock = threading.Lock()
    lock.acquire()

    def waits_with_a_method():
        if lock.acquire(timeout=5):
            lock.release()

    def waits_in_a_with():
        with lock:
            pass

    thread = threading.Thread(target=waits_with_a_method if shape == "method" else waits_in_a_with, daemon=True)
    thread.start()
    time.sleep(0.2)
    frame = sys._current_frames()[thread.ident]
    state = F.call_state(frame)
    blocked = F.is_blocked_in_call(frame)  # read before the lock is released and the frame moves on
    if lock.locked():
        lock.release()
    thread.join(timeout=6)

    assert state is not None and state[0] == METHOD, state
    assert blocked is True
