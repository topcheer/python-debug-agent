"""Tool execution timeout backstop, cooperative cancellation, and bounded worker pools (M5).

Python threads cannot be forcibly killed, so every tool invocation runs inside a
fixed-size daemon thread pool gated by a non-blocking semaphore:
- On timeout, the caller returns immediately with a structured error and sets
  ``ctx.cancel_event`` so cooperative tools can wind down promptly.
- Even if un-cancellable tools hang, total live worker threads never grow
  beyond ``MAX_INFLIGHT_TOOL_WORKERS``; once saturated, further calls are
  rejected cleanly instead of queueing behind stuck workers.
- A separate bounded I/O pool (``MAX_INFLIGHT_IO_WORKERS``) powers in-tool
  callback/network timeouts so a tool running on the registry pool can never
  deadlock waiting for a slot in the same pool.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import math
import os
import threading
import time
from typing import Any, Callable

TOOL_TIMEOUT_ENV = "DEBUG_AGENT_TOOL_TIMEOUT_SECONDS"
DEFAULT_TOOL_TIMEOUT_SECONDS = 30.0
MAX_INFLIGHT_TOOL_WORKERS = 16
MAX_INFLIGHT_IO_WORKERS = 16

_current_tool_ctx: contextvars.ContextVar[ToolContext | None] = contextvars.ContextVar(
    "debug_agent_tool_ctx",
    default=None,
)


class ToolContext:
    """Deadline and cooperative cancellation signal for a single tool invocation."""

    def __init__(self, timeout_seconds: float) -> None:
        self.timeout_seconds = max(0.001, float(timeout_seconds))
        self.deadline = time.monotonic() + self.timeout_seconds
        self.cancel_event = threading.Event()

    def remaining_seconds(self) -> float:
        """Seconds remaining before this tool call's deadline (never negative)."""
        return max(0.0, self.deadline - time.monotonic())

    def is_cancelled(self) -> bool:
        """Return True if the call was cancelled or its deadline has elapsed."""
        return self.cancel_event.is_set() or self.remaining_seconds() <= 0.0

    def sleep(self, seconds: float) -> bool:
        """Sleep up to *seconds* or until cancelled/expired; returns True if interrupted."""
        wait = min(max(0.0, float(seconds)), self.remaining_seconds())
        if wait <= 0.0:
            return self.is_cancelled()
        return self.cancel_event.wait(wait) or self.is_cancelled()

    def cancel(self) -> None:
        """Signal cooperative cancellation to the running tool."""
        self.cancel_event.set()


class ToolTimeoutError(TimeoutError):
    """Raised internally when a bounded tool or I/O operation exceeds its timeout."""


class ToolSaturatedError(RuntimeError):
    """Raised internally when all bounded worker slots are occupied."""


def current_tool_context() -> ToolContext | None:
    """Return the active :class:`ToolContext` for the current worker, or ``None``."""
    return _current_tool_ctx.get()


def remaining_tool_timeout(cap: float) -> float:
    """Clamp *cap* (seconds) to the active tool context's remaining budget, if any."""
    ctx = _current_tool_ctx.get()
    if ctx is None:
        return max(0.001, float(cap))
    return max(0.001, min(float(cap), ctx.remaining_seconds()))


def format_timeout_seconds(seconds: float) -> str:
    """Format a timeout duration cleanly: ``30.0`` -> ``'30'``, ``0.05`` -> ``'0.05'``."""
    val = float(seconds)
    if val.is_integer():
        return str(int(val))
    return f"{val:g}"


def tool_timeout_from_env() -> float:
    """Read ``DEBUG_AGENT_TOOL_TIMEOUT_SECONDS``; unset/invalid/non-positive -> 30.0."""
    raw = os.getenv(TOOL_TIMEOUT_ENV)
    if not raw:
        return DEFAULT_TOOL_TIMEOUT_SECONDS
    try:
        value = float(raw.strip())
    except ValueError:
        return DEFAULT_TOOL_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_TOOL_TIMEOUT_SECONDS
    return value


class _BoundedWorkerPool:
    """Fixed-size daemon ThreadPoolExecutor gated by a non-blocking semaphore."""

    def __init__(self, max_workers: int, prefix: str) -> None:
        self.max_workers = max_workers
        self._sem = threading.Semaphore(max_workers)
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix=prefix,
        )

    def submit_guarded(
        self,
        fn: Callable[[], Any],
        tool_ctx: ToolContext | None,
        on_done: Callable[[Any, BaseException | None], None],
    ) -> bool:
        """Acquire a slot without blocking and run *fn* on the bounded pool.

        Preserves the caller's ``contextvars.Context`` (so e.g. Flask's
        ``current_app`` survives the thread hop) while installing *tool_ctx*
        inside the copied context.
        """
        if not self._sem.acquire(blocking=False):
            return False

        caller_ctx = contextvars.copy_context()

        def _worker() -> None:
            result: Any = None
            error: BaseException | None = None
            try:
                def _run_with_ctx() -> Any:
                    token = _current_tool_ctx.set(tool_ctx) if tool_ctx is not None else None
                    try:
                        return fn()
                    finally:
                        if token is not None:
                            _current_tool_ctx.reset(token)

                result = caller_ctx.run(_run_with_ctx)
            except BaseException as exc:  # noqa: BLE001 - propagate exact error to caller
                error = exc
            finally:
                self._sem.release()
                on_done(result, error)

        try:
            self._executor.submit(_worker)
        except BaseException:
            self._sem.release()
            raise
        return True


_tool_pool = _BoundedWorkerPool(MAX_INFLIGHT_TOOL_WORKERS, "debug-agent-tool")
_io_pool = _BoundedWorkerPool(MAX_INFLIGHT_IO_WORKERS, "debug-agent-io")


def run_in_tool_pool(
    name: str,
    fn: Callable[[ToolContext], Any],
    timeout_seconds: float,
) -> Any:
    """Run *fn(ctx)* synchronously on the bounded tool pool with a hard deadline.

    Raises :class:`ToolSaturatedError` if all worker slots are occupied,
    :class:`ToolTimeoutError` if the deadline expires, or re-raises any
    exception raised by *fn*.
    """
    effective = max(0.001, float(timeout_seconds))
    tool_ctx = ToolContext(effective)
    done = threading.Event()
    outcome: list[Any] = [None, None]  # [value, error]

    def _on_done(val: Any, err: BaseException | None) -> None:
        outcome[0] = val
        outcome[1] = err
        done.set()

    acquired = _tool_pool.submit_guarded(lambda: fn(tool_ctx), tool_ctx, _on_done)
    if not acquired:
        raise ToolSaturatedError(
            f"tool '{name}' rejected: too many timed-out tool calls still running"
        )

    if not done.wait(tool_ctx.remaining_seconds()):
        tool_ctx.cancel()
        raise ToolTimeoutError(
            f"tool '{name}' timed out after {format_timeout_seconds(effective)} seconds"
        )

    if tool_ctx.is_cancelled():
        raise ToolTimeoutError(
            f"tool '{name}' timed out after {format_timeout_seconds(effective)} seconds"
        )
    if outcome[1] is not None:
        raise outcome[1]
    return outcome[0]


async def run_in_tool_pool_async(
    name: str,
    fn: Callable[[ToolContext], Any],
    timeout_seconds: float,
) -> Any:
    """Run *fn(ctx)* on the bounded tool pool without blocking the asyncio event loop."""
    effective = max(0.001, float(timeout_seconds))
    tool_ctx = ToolContext(effective)
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Any] = loop.create_future()

    def _on_done(val: Any, err: BaseException | None) -> None:
        def _resolve() -> None:
            if fut.done():
                return
            if err is not None:
                fut.set_exception(err)
            else:
                fut.set_result(val)

        try:
            loop.call_soon_threadsafe(_resolve)
        except RuntimeError:
            pass  # event loop already closed

    acquired = _tool_pool.submit_guarded(lambda: fn(tool_ctx), tool_ctx, _on_done)
    if not acquired:
        raise ToolSaturatedError(
            f"tool '{name}' rejected: too many timed-out tool calls still running"
        )

    try:
        result = await asyncio.wait_for(fut, timeout=tool_ctx.remaining_seconds())
    except asyncio.TimeoutError:
        tool_ctx.cancel()
        raise ToolTimeoutError(
            f"tool '{name}' timed out after {format_timeout_seconds(effective)} seconds"
        ) from None
    except Exception:
        if tool_ctx.is_cancelled():
            raise ToolTimeoutError(
                f"tool '{name}' timed out after {format_timeout_seconds(effective)} seconds"
            ) from None
        raise
    if tool_ctx.is_cancelled():
        raise ToolTimeoutError(
            f"tool '{name}' timed out after {format_timeout_seconds(effective)} seconds"
        )
    return result


def run_io_with_timeout(
    fn: Callable[[], Any],
    timeout_seconds: float,
    label: str = "operation",
) -> Any:
    """Run a blocking I/O or host callback on the separate bounded I/O pool.

    Bounded by ``min(timeout_seconds, remaining_tool_timeout)``. Uses its own
    worker pool so tools running inside :func:`run_in_tool_pool` never deadlock.
    """
    effective = remaining_tool_timeout(timeout_seconds)
    parent_ctx = current_tool_context()
    if parent_ctx is not None and parent_ctx.is_cancelled():
        raise ToolTimeoutError(f"{label} timed out after {format_timeout_seconds(effective)}s")

    done = threading.Event()
    outcome: list[Any] = [None, None]

    def _on_done(val: Any, err: BaseException | None) -> None:
        outcome[0] = val
        outcome[1] = err
        done.set()

    acquired = _io_pool.submit_guarded(fn, parent_ctx, _on_done)
    if not acquired:
        raise ToolTimeoutError(f"{label} rejected: too many slow I/O calls still running")

    if not done.wait(effective):
        raise ToolTimeoutError(f"{label} timed out after {format_timeout_seconds(effective)}s")

    if outcome[1] is not None:
        raise outcome[1]
    return outcome[0]
