"""Embedded chat UI must forward the API key on every /api/* fetch."""

from __future__ import annotations

from debug_agent.web.chat_page import render


def test_ui_reads_api_key_from_query_string():
    html = render("/agent")
    assert "new URLSearchParams(location.search).get('api_key')" in html


def test_ui_sends_bearer_on_every_api_fetch():
    html = render("/agent")
    assert "h['Authorization'] = 'Bearer ' + AGENT_KEY" in html
    # One definition + both fetches (chat and clear) use agentHeaders().
    assert html.count("agentHeaders()") == 3
    assert "/api/chat" in html and "/api/clear" in html
