"""Debug engine — the reasoning loop that connects LLM to tools.

Spring-aligned: dynamic system prompt, ChatSession, ContextCompressor, real streaming.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
import logging
import threading
import time
from typing import Any

from debug_agent.chat_session import ChatSession
from debug_agent.config import AgentConfig
from debug_agent.context_compressor import ContextCompressor
from debug_agent.llm_client import LLMClient, StreamHandler
from debug_agent.redaction import redact_string, redact_value
from debug_agent.runtime_switch import configure_runtime_switch
from debug_agent.system_prompt_builder import SystemPromptBuilder
from debug_agent.tool_registry import registry
from debug_agent.tool_result_format import format_tool_result

logger = logging.getLogger("debug_agent")

# Maximum contiguous read-only tool calls executed concurrently in one turn.
MAX_CONCURRENT_READONLY_TOOLS = 4

# Tool result appended for tool calls the model issued but the engine did not
# execute because the client disconnected / stopped generation (C1.7).
CANCELLED_TOOL_RESULT = json.dumps({"error": "cancelled by user"})

# Per-request cancellation flag plumbed via contextvars (same pattern as M5's
# _current_tool_ctx in tool_timeout.py): middleware binds one threading.Event
# per HTTP request; library callers that pass no flag see None (unchanged API).
_current_cancel_event: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "debug_agent_cancel_event",
    default=None,
)


def _set_request_cancel_event(
    cancel_event: threading.Event | None,
) -> contextvars.Token[threading.Event | None]:
    """Bind a per-request cancellation flag for the current execution context."""
    return _current_cancel_event.set(cancel_event)


def _reset_request_cancel_event(
    token: contextvars.Token[threading.Event | None],
) -> None:
    """Restore the previous per-request cancellation flag binding."""
    _current_cancel_event.reset(token)


def _active_cancel_event(cb: ChatCallback | None = None) -> threading.Event | None:
    """Return the active request cancellation flag, or None for unflagged callers."""
    ev = _current_cancel_event.get()
    if ev is not None:
        return ev
    candidate = getattr(cb, "cancel_event", None)
    return candidate if isinstance(candidate, threading.Event) else None


def _is_cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()

# The unauthenticated warning is emitted once per process, however many engines
# are constructed (mirrors warnOnce in go-debug-agent).
_warn_lock = threading.Lock()
_warned_unauthenticated = False


def _warn_if_unauthenticated(config: AgentConfig):
    """Log a one-line warning when the agent is mounted without an API key.

    Anyone who can reach the port can then drive the LLM and every diagnostic
    tool. This does not change behaviour - only the operator can decide whether
    the port is reachable. Goes to the ``debug_agent`` logger, never stdout.
    """
    global _warned_unauthenticated
    if config.api_key:
        return
    with _warn_lock:
        if _warned_unauthenticated:
            return
        _warned_unauthenticated = True
    logger.warning(
        "[debug-agent] WARNING: DEBUG_AGENT_API_KEY is not set - the agent UI and API are "
        "unauthenticated; anyone who can reach this port can drive the LLM and diagnostic "
        "tools (safe on localhost only)."
    )


class ChatCallback:
    """Engine to UI streaming callback."""

    def on_content(self, chunk: str): ...
    def on_tool_start(self, tool_name: str, args: str): ...
    def on_tool_result(self, tool_name: str, result: str): ...
    def on_complete(self): ...
    def on_error(self, message: str): ...
    def on_context_compressed(self, original_tokens: int, compressed_tokens: int, removed_rounds: int): ...


class _EngineStreamHandler(StreamHandler):
    """StreamHandler implementation used internally by the engine."""

    def __init__(self, cb: ChatCallback):
        self._cb = cb
        self.tool_calls: list[dict] = []
        self.usage: dict | None = None
        self.had_error = False
        self.content = ""

    def on_content(self, chunk: str):
        self.content += chunk
        self._cb.on_content(chunk)

    def on_complete(self, tool_calls: list[dict], finish_reason: str | None, usage: dict | None):
        self.tool_calls = tool_calls
        self.usage = usage

    def on_error(self, error: Exception):
        self.had_error = True
        self._cb.on_error(f"LLM API error: {error}")


class DebugEngine:
    """Orchestrates the LLM Tool reasoning loop."""

    def __init__(self, config: AgentConfig):
        self.config = config
        self.llm = LLMClient(config.llm)
        self.tools = registry
        self._sessions: dict[str, ChatSession] = {}
        # Guards the session table (worker threads call the engine concurrently).
        self._sessions_lock = threading.RLock()

        # Applied before the system prompt is built so hidden (mutating) tools
        # are neither advertised to the LLM nor listed in the prompt.
        registry.set_allow_mutating_tools(config.allow_mutating_tools)
        registry.set_default_timeout(config.tool_timeout_seconds)
        self.tool_result_max_chars = config.tool_result_max_chars
        _warn_if_unauthenticated(config)

        # Flight recorder: one metric sampler per process, started when the agent
        # is mounted (every framework factory builds an engine). First start wins;
        # interval 0 disables it. Imported lazily so the core stays decoupled from
        # the inspectors package.
        from debug_agent.inspectors import metric_history

        # The runtime switch is configured with the recorder (every framework
        # factory builds an engine): a switch file that says "false" starts the
        # agent closed, so the recorder's first sample is skipped, and every
        # mount helper's gate reads the same process-wide state.
        configure_runtime_switch(config)
        metric_history.start_metric_sampler(config.metrics_interval_seconds)

        self.prompt_builder = SystemPromptBuilder(registry)
        self.prompt_builder.build()  # warm cached prompt
        self.context_compressor = ContextCompressor(
            self.llm, config.llm.model, config.llm.temperature, config.llm.context_window_tokens,
        )

    @property
    def system_prompt(self) -> str:
        """Cached system prompt (automatically refreshes when the registry changes)."""
        return self.prompt_builder.build()

    def chat(self, message: str, session_id: str = "default", callback: ChatCallback | None = None):
        """Process a user message with streaming via callback."""
        if callback is None:
            callback = ChatCallback()

        session = self._get_or_create_session(session_id)
        session.add_message({"role": "user", "content": message})
        self._run_tool_loop(session, callback)

    def clear_session(self, session_id: str = "default"):
        with self._sessions_lock:
            session = self._sessions.get(session_id)
            if session:
                session.clear()

    def _get_or_create_session(self, session_id: str) -> ChatSession:
        if not session_id:
            session_id = "default"
        with self._sessions_lock:
            session = self._sessions.get(session_id)
            if session is not None:
                if self._session_expired(session):
                    # Idle beyond the TTL: drop the stale history and start over.
                    session = self._new_session(session_id)
                    self._sessions[session_id] = session
                return session

            session = self._new_session(session_id)
            self._sessions[session_id] = session
            self._evict_overflow_sessions()
            return session

    def _new_session(self, session_id: str) -> ChatSession:
        return ChatSession(session_id, max_history=self.config.max_history_messages)

    def _session_expired(self, session: ChatSession) -> bool:
        ttl = self.config.session_ttl_seconds
        return ttl > 0 and time.time() - session.last_active_at > ttl

    def _evict_overflow_sessions(self):
        """Keep the session table within max_sessions by dropping the
        least-recently-active session. 0 disables the cap.
        """
        cap = self.config.max_sessions
        if cap <= 0 or len(self._sessions) <= cap:
            return
        oldest_id = min(self._sessions, key=lambda sid: self._sessions[sid].last_active_at)
        del self._sessions[oldest_id]

    # ==================== Tool Call Batching & Execution ====================

    def _parse_tool_calls(
        self,
        tool_calls: list[dict],
    ) -> list[tuple[dict, str, dict[str, Any], bool]]:
        parsed: list[tuple[dict, str, dict[str, Any], bool]] = []
        for tc in tool_calls:
            tool_name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
                if not isinstance(args, dict):
                    args = {}
            except json.JSONDecodeError:
                args = {}
            mutating = self.tools.is_call_mutating(tool_name, args)
            parsed.append((tc, tool_name, args, mutating))
        return parsed

    @staticmethod
    def _partition_tool_calls(
        parsed: list[tuple[dict, str, dict[str, Any], bool]],
    ) -> list[tuple[bool, list[tuple[dict, str, dict[str, Any], bool]]]]:
        """Group contiguous read-only calls together; isolate each mutating call."""
        batches: list[tuple[bool, list[tuple[dict, str, dict[str, Any], bool]]]] = []
        current_ro: list[tuple[dict, str, dict[str, Any], bool]] = []
        for entry in parsed:
            if entry[3]:  # mutating
                if current_ro:
                    batches.append((False, current_ro))
                    current_ro = []
                batches.append((True, [entry]))
            else:
                current_ro.append(entry)
        if current_ro:
            batches.append((False, current_ro))
        return batches

    def _serialize_tool_result(self, result: Any) -> str:
        """Serialize one tool result for the tool message: redact (M3), then fit the
        configured character budget by trimming the shape of the data (M6).

        Shared by every path that writes a tool result: the serial path and the
        concurrent read-only batches, on both the sync and the async engine.
        """
        safe_result = redact_value(result)
        return format_tool_result(
            safe_result,
            self.tool_result_max_chars,
            default=lambda obj: redact_string(str(obj)),
        )

    def _run_single_tool(self, tool_name: str, args: dict[str, Any]) -> str:
        try:
            result = self.tools.execute(tool_name, args)
        except Exception as exc:
            result = {"error": redact_string(str(exc))}
        return self._serialize_tool_result(result)

    async def _run_single_tool_async(self, tool_name: str, args: dict[str, Any]) -> str:
        try:
            result = await self.tools.execute_async(tool_name, args)
        except Exception as exc:
            result = {"error": redact_string(str(exc))}
        return self._serialize_tool_result(result)

    def execute_tool_calls(
        self,
        tool_calls: list[dict],
        cb: ChatCallback | None = None,
    ) -> list[tuple[dict, str]]:
        """Execute a turn's tool calls (sync): contiguous read-only calls run
        concurrently (up to 4) with results in call order; mutating calls run serially.

        Checks the active request cancel flag after each tool call ends (C1.6):
        running calls finish normally, while calls not yet started receive
        ``CANCELLED_TOOL_RESULT`` so tool calls and results stay paired (C1.7).
        """
        cancel_event = _active_cancel_event(cb)
        parsed = self._parse_tool_calls(tool_calls)
        batches = self._partition_tool_calls(parsed)
        ordered_results: list[tuple[dict, str]] = []

        for is_mutating, batch in batches:
            if _is_cancelled(cancel_event):
                for tc, _tool_name, _args, _mut in batch:
                    ordered_results.append((tc, CANCELLED_TOOL_RESULT))
                continue

            if is_mutating or len(batch) == 1:
                for tc, tool_name, args, _mut in batch:
                    if _is_cancelled(cancel_event):
                        ordered_results.append((tc, CANCELLED_TOOL_RESULT))
                        continue
                    if cb is not None:
                        cb.on_tool_start(tool_name, tc["function"]["arguments"])
                    result_str = self._run_single_tool(tool_name, args)
                    if cb is not None and not _is_cancelled(cancel_event):
                        cb.on_tool_result(tool_name, result_str)
                    ordered_results.append((tc, result_str))
            else:
                workers = min(MAX_CONCURRENT_READONLY_TOOLS, len(batch))
                batch_outputs = [CANCELLED_TOOL_RESULT] * len(batch)
                next_idx = 0
                in_flight: dict[concurrent.futures.Future[str], int] = {}

                def _submit_next(pool: concurrent.futures.ThreadPoolExecutor) -> None:
                    nonlocal next_idx
                    while len(in_flight) < workers and next_idx < len(batch):
                        if _is_cancelled(cancel_event):
                            return
                        idx = next_idx
                        next_idx += 1
                        tc, tool_name, args, _mut = batch[idx]
                        if cb is not None:
                            cb.on_tool_start(tool_name, tc["function"]["arguments"])
                        ctx_copy = contextvars.copy_context()
                        fut = pool.submit(ctx_copy.run, self._run_single_tool, tool_name, args)
                        in_flight[fut] = idx

                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=workers,
                    thread_name_prefix="debug-agent-batch",
                ) as pool:
                    _submit_next(pool)
                    while in_flight:
                        done_futs, _ = concurrent.futures.wait(
                            in_flight.keys(),
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )
                        for fut in done_futs:
                            idx = in_flight.pop(fut)
                            result_str = fut.result()
                            batch_outputs[idx] = result_str
                            if cb is not None and not _is_cancelled(cancel_event):
                                _, tool_name, _, _ = batch[idx]
                                cb.on_tool_result(tool_name, result_str)
                        _submit_next(pool)

                for (tc, _tool_name, _args, _mut), result_str in zip(batch, batch_outputs):
                    ordered_results.append((tc, result_str))

        return ordered_results

    async def execute_tool_calls_async(
        self,
        tool_calls: list[dict],
        cb: ChatCallback | None = None,
    ) -> list[tuple[dict, str]]:
        """Execute a turn's tool calls (async/ASGI): contiguous read-only calls run
        concurrently (up to 4) without blocking the event loop; mutating calls run serially.

        Respects the same C1.6/C1.7 cancellation checkpoints as :meth:`execute_tool_calls`.
        """
        cancel_event = _active_cancel_event(cb)
        parsed = self._parse_tool_calls(tool_calls)
        batches = self._partition_tool_calls(parsed)
        ordered_results: list[tuple[dict, str]] = []

        for is_mutating, batch in batches:
            if _is_cancelled(cancel_event):
                for tc, _tool_name, _args, _mut in batch:
                    ordered_results.append((tc, CANCELLED_TOOL_RESULT))
                continue

            if is_mutating or len(batch) == 1:
                for tc, tool_name, args, _mut in batch:
                    if _is_cancelled(cancel_event):
                        ordered_results.append((tc, CANCELLED_TOOL_RESULT))
                        continue
                    if cb is not None:
                        cb.on_tool_start(tool_name, tc["function"]["arguments"])
                    result_str = await self._run_single_tool_async(tool_name, args)
                    if cb is not None and not _is_cancelled(cancel_event):
                        cb.on_tool_result(tool_name, result_str)
                    ordered_results.append((tc, result_str))
            else:
                workers = min(MAX_CONCURRENT_READONLY_TOOLS, len(batch))
                batch_outputs = [CANCELLED_TOOL_RESULT] * len(batch)
                next_idx = 0
                in_flight: dict[asyncio.Task[str], int] = {}

                def _submit_next_async() -> None:
                    nonlocal next_idx
                    while len(in_flight) < workers and next_idx < len(batch):
                        if _is_cancelled(cancel_event):
                            return
                        idx = next_idx
                        next_idx += 1
                        tc, tool_name, args, _mut = batch[idx]
                        if cb is not None:
                            cb.on_tool_start(tool_name, tc["function"]["arguments"])
                        task = asyncio.create_task(self._run_single_tool_async(tool_name, args))
                        in_flight[task] = idx

                _submit_next_async()
                while in_flight:
                    done_tasks, _ = await asyncio.wait(
                        in_flight.keys(),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in done_tasks:
                        idx = in_flight.pop(task)
                        result_str = task.result()
                        batch_outputs[idx] = result_str
                        if cb is not None and not _is_cancelled(cancel_event):
                            _, tool_name, _, _ = batch[idx]
                            cb.on_tool_result(tool_name, result_str)
                    _submit_next_async()

                for (tc, _tool_name, _args, _mut), result_str in zip(batch, batch_outputs):
                    ordered_results.append((tc, result_str))

        return ordered_results

    # ==================== Core Tool-Calling Loop ====================

    def _run_tool_loop(self, session: ChatSession, cb: ChatCallback):
        cancel_event = _active_cancel_event(cb)
        max_rounds = self.config.llm.max_tool_rounds
        system_prompt = self.system_prompt
        tool_schemas = self.tools.all_schemas()

        for round_num in range(max_rounds):
            # Checkpoint before each model call (C1.6).
            if _is_cancelled(cancel_event):
                return

            # Context compression check
            if round_num > 0 and self.context_compressor.needs_compression(session.get_current_context_tokens()):
                result = self.context_compressor.compress(session)
                if result:
                    cb.on_content(
                        f"\n\n> [Context auto-compressed: {result.original_tokens}"
                        f" -> ~{result.compressed_tokens} tokens ({result.strategy})]\n\n"
                    )
                    cb.on_context_compressed(result.original_tokens, result.compressed_tokens, result.removed_rounds)
                if _is_cancelled(cancel_event):
                    return

            messages = [{"role": "system", "content": system_prompt}] + session.messages

            handler = _EngineStreamHandler(cb)
            self.llm.chat_stream_raw(messages, tool_schemas, "auto", handler)

            if handler.had_error:
                return

            if handler.usage:
                session.record_token_usage(handler.usage)

            if not handler.tool_calls:
                # If empty content after tool calls, prompt LLM to summarize
                if not handler.content.strip() and round_num > 0:
                    # Checkpoint before summary call (C1.6 / C1.7).
                    if _is_cancelled(cancel_event):
                        return
                    session.add_message({
                        "role": "user",
                        "content": (
                            "Based on all the diagnostic data you've gathered from the tools above, "
                            "please provide a comprehensive analysis of the findings and "
                            "actionable recommendations."
                        ),
                    })
                    messages = [{"role": "system", "content": system_prompt}] + session.messages
                    summarize_handler = _EngineStreamHandler(cb)
                    self.llm.chat_stream_raw(messages, [], "none", summarize_handler)
                    if summarize_handler.content or not _is_cancelled(cancel_event):
                        session.add_message({"role": "assistant", "content": summarize_handler.content})
                else:
                    if handler.content or not _is_cancelled(cancel_event):
                        session.add_message({"role": "assistant", "content": handler.content})
                if not _is_cancelled(cancel_event):
                    cb.on_complete()
                return

            # Execute tool calls
            session.add_message({
                "role": "assistant",
                "content": handler.content,
                "tool_calls": handler.tool_calls,
            })

            for tc, result_str in self.execute_tool_calls(handler.tool_calls, cb):
                session.add_message({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result_str,
                })

            # Checkpoint after tool calls end (C1.6 / C1.7): stop before next round or summary.
            if _is_cancelled(cancel_event):
                return

        # Max rounds - force final summary (checkpoint before final summary, C1.6 / C1.7)
        if _is_cancelled(cancel_event):
            return
        final_messages = [{"role": "system", "content": system_prompt}] + session.messages
        final_messages.append({
            "role": "system",
            "content": (
                "You have reached the maximum number of tool-calling rounds. "
                "Based on all the diagnostic data you have gathered so far, "
                "provide a comprehensive analysis and actionable recommendations NOW. "
                "Do not attempt to call more tools."
            ),
        })

        handler = _EngineStreamHandler(cb)
        self.llm.chat_stream_raw(final_messages, [], "none", handler)
        if not _is_cancelled(cancel_event):
            cb.on_complete()
