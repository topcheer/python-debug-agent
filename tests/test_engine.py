"""Engine session table: cap (LRU), TTL and inherited max_history - mirrors engine_test.go.

DebugEngine.__init__ builds only in-memory objects (prompt, compressor, LLM
client); the LLM is never contacted because _run_tool_loop is stubbed.
"""

from __future__ import annotations

import time

from debug_agent.chat_session import ChatSession
from debug_agent.config import AgentConfig
from debug_agent.engine import DebugEngine


def _engine(**overrides) -> DebugEngine:
    return DebugEngine(AgentConfig(enabled=True, base_path="/agent", **overrides))


def test_session_cap_evicts_least_recently_active():
    e = _engine(max_sessions=2)
    s1 = e._get_or_create_session("s1")
    s1.last_active_at = time.time() - 3600  # make s1 the oldest
    e._get_or_create_session("s2")
    e._get_or_create_session("s3")
    assert sorted(e._sessions) == ["s2", "s3"]


def test_session_cap_unlimited_when_zero():
    e = _engine(max_sessions=0)
    for name in "abcde":
        e._get_or_create_session(name)
    assert len(e._sessions) == 5


def test_session_ttl_starts_fresh_history():
    e = _engine(session_ttl_seconds=1)
    s = e._get_or_create_session("t")
    s.add_message({"role": "user", "content": "old"})
    s.last_active_at = time.time() - 5
    fresh = e._get_or_create_session("t")
    assert fresh is not s
    assert fresh.messages == []
    # Within the TTL the same session is returned.
    assert e._get_or_create_session("t") is fresh


def test_session_ttl_disabled_when_zero():
    e = _engine(session_ttl_seconds=0)
    s = e._get_or_create_session("t")
    s.last_active_at = time.time() - 48 * 3600
    assert e._get_or_create_session("t") is s


def test_session_inherits_max_history_from_config():
    e = _engine(max_history_messages=7)
    assert e._get_or_create_session("h").max_history == 7


def test_empty_session_id_maps_to_default():
    e = _engine()
    assert e._get_or_create_session("").session_id == "default"


def test_clear_session_clears_history():
    e = _engine()
    s = e._get_or_create_session("c")
    s.add_message({"role": "user", "content": "x"})
    e.clear_session("c")
    assert s.messages == []
    e.clear_session("missing")  # no-op, must not raise


def test_engine_chat_records_user_message_in_capped_session(monkeypatch):
    """Real engine.chat (LLM loop stubbed): the user message lands in a session with the configured cap."""
    e = _engine(max_history_messages=2)
    seen = {}
    monkeypatch.setattr(e, "_run_tool_loop", lambda session, cb: seen.setdefault("max_history", session.max_history))
    e.chat("hello", "chat-session")
    assert seen["max_history"] == 2
    assert e._sessions["chat-session"].messages == [{"role": "user", "content": "hello"}]
    assert isinstance(e._sessions["chat-session"], ChatSession)
