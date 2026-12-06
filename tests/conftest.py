"""Shared fixtures for the hardening tests.

No test calls a real LLM: ``DebugEngine.chat`` is replaced with a stub that
streams a fixed event and records what the handler passed in.
"""

from __future__ import annotations

import pytest

from debug_agent.config import AgentConfig
from debug_agent.engine import ChatCallback, DebugEngine


def make_config(**overrides) -> AgentConfig:
    """Deterministic config (no env) with a tiny body limit so limit paths are cheap to hit."""
    base = dict(
        enabled=True,
        base_path="/agent",
        api_key="",
        cors_origin="*",
        max_body_bytes=64,
        rate_limit_per_minute=0,
    )
    base.update(overrides)
    return AgentConfig(**base)


class RecordingCallback(ChatCallback):
    def __init__(self):
        self.events: list[tuple[str, str]] = []

    def on_content(self, chunk: str):
        self.events.append(("content", chunk))

    def on_tool_start(self, tool_name: str, args: str):
        self.events.append(("tool_start", tool_name))

    def on_tool_result(self, tool_name: str, result: str):
        self.events.append(("tool_result", result))

    def on_complete(self):
        self.events.append(("done", ""))

    def on_error(self, message: str):
        self.events.append(("error", message))

    def on_context_compressed(self, original_tokens: int, compressed_tokens: int, removed_rounds: int):
        self.events.append(("context_compressed", str(removed_rounds)))


@pytest.fixture
def chat_calls(monkeypatch):
    """Replace the LLM tool loop with a stub; yields the list of (message, session_id) it received."""
    calls: list[tuple[str, str]] = []

    def fake_chat(self: DebugEngine, message: str, session_id: str = "default", callback=None):
        calls.append((message, session_id))
        if callback is not None:
            callback.on_content(f"echo:{message}")
            callback.on_complete()

    monkeypatch.setattr(DebugEngine, "chat", fake_chat)
    return calls


@pytest.fixture
def anyio_backend():
    return "asyncio"
