"""History trimming - mirrors go-debug-agent chat_session_test.go."""

from __future__ import annotations

from debug_agent.chat_session import ChatSession


def _roles(session: ChatSession) -> str:
    return "".join(m["role"][0] for m in session.messages)


def test_trim_cuts_at_user_boundary():
    s = ChatSession("t", max_history=4)
    # user, assistant(tool_calls), tool, user, assistant, tool
    for m in [
        {"role": "user"},
        {"role": "assistant", "tool_calls": [{"id": "1"}]},
        {"role": "tool"},
        {"role": "user"},
        {"role": "assistant"},
        {"role": "tool"},
    ]:
        s.add_message(m)
    assert _roles(s) == "uat"  # never starting with an assistant tool_call or a tool result
    assert s.messages[0]["role"] == "user"


def test_trim_keeps_everything_when_no_safe_cut():
    s = ChatSession("t", max_history=2)
    for m in [{"role": "assistant"}, {"role": "tool"}, {"role": "assistant"}, {"role": "tool"}]:
        s.add_message(m)
    assert len(s.messages) == 4  # no user boundary to cut at


def test_trim_waits_for_the_next_user_boundary():
    """While a round is still open (no later user message yet) nothing is cut;
    once the next user message arrives the whole old round is dropped."""
    s = ChatSession("t", max_history=3)
    for m in [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "a"}, {"id": "b"}]},
        {"role": "tool", "tool_call_id": "a"},
        {"role": "tool", "tool_call_id": "b"},
        {"role": "assistant", "content": "answer1"},
    ]:
        s.add_message(m)
    assert len(s.messages) == 5  # over the cap, but no safe cut -> keep all
    s.add_message({"role": "user", "content": "q2"})
    assert _roles(s) == "u"
    assert s.messages[0]["content"] == "q2"


def test_trim_unlimited_when_zero():
    s = ChatSession("t", max_history=0)
    for _ in range(250):
        s.add_message({"role": "user"})
    assert len(s.messages) == 250


def test_default_max_history_is_100():
    assert ChatSession("t").max_history == 100
