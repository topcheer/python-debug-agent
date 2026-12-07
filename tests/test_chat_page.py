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


def test_identifiers_with_underscores_are_not_emphasis():
    # Tool, metric and env-var names are full of underscores. The renderer used to
    # turn get_build_info into get<em>build</em>info and __init__ into bold "init".
    html = render("/agent")
    for rule in (
        r"t = t.replace(/(?<![\w>])(__[A-Za-z0-9]+__)(?![\w<])/g, '<code>$1</code>');",
        r"t = t.replace(/(?<![\w>])__([^_]+)__(?!\w)/g, '<strong>$1</strong>');",
        r"t = t.replace(/(?<![\w>])_([^_]+)_(?!\w)/g, '<em>$1</em>');",
    ):
        assert rule in html
    assert "t = t.replace(/__([^_]+)__/g, '<strong>$1</strong>');" not in html
    assert "(?<!_)_([^_]+)_(?!_)/g" not in html
