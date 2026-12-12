"""Debug engine — the reasoning loop that connects LLM to tools.

Spring-aligned: dynamic system prompt, ChatSession, ContextCompressor, real streaming.
"""

from __future__ import annotations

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

logger = logging.getLogger("debug_agent")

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

    # ==================== Core Tool-Calling Loop ====================

    def _run_tool_loop(self, session: ChatSession, cb: ChatCallback):
        max_rounds = self.config.llm.max_tool_rounds
        system_prompt = self.system_prompt
        tool_schemas = self.tools.all_schemas()

        for round_num in range(max_rounds):
            # Context compression check
            if round_num > 0 and self.context_compressor.needs_compression(session.get_current_context_tokens()):
                result = self.context_compressor.compress(session)
                if result:
                    cb.on_content(
                        f"\n\n> [Context auto-compressed: {result.original_tokens}"
                        f" -> ~{result.compressed_tokens} tokens ({result.strategy})]\n\n"
                    )
                    cb.on_context_compressed(result.original_tokens, result.compressed_tokens, result.removed_rounds)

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
                    session.add_message({"role": "assistant", "content": summarize_handler.content})
                else:
                    session.add_message({"role": "assistant", "content": handler.content})
                cb.on_complete()
                return

            # Execute tool calls
            session.add_message({
                "role": "assistant",
                "content": handler.content,
                "tool_calls": handler.tool_calls,
            })

            for tc in handler.tool_calls:
                tool_name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}

                cb.on_tool_start(tool_name, tc["function"]["arguments"])

                try:
                    result = self.tools.execute(tool_name, args)
                except Exception as exc:
                    result = {"error": redact_string(str(exc))}
                safe_result = redact_value(result)
                result_str = json.dumps(
                    safe_result,
                    default=lambda obj: redact_string(str(obj)),
                    ensure_ascii=False,
                )
                if len(result_str) > 12000:
                    result_str = result_str[:12000]

                cb.on_tool_result(tool_name, result_str)
                session.add_message({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result_str,
                })

        # Max rounds - force final summary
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
        cb.on_complete()
