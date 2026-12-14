"""Embedded chat UI static assertions (auth header, markdown escaping, and M7 clauses)."""

from __future__ import annotations

import inspect
import re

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


# ---------- M7 static assertions (clauses B1-B2, U1-U2, C1.1-C1.3, C3.1-C3.4) ----------


def test_b1_base_path_computed_in_browser_only():
    html = render("/agent")
    matches = re.findall(
        r"BASE_PATH\s*=\s*window\.location\.pathname\.replace\(\s*/\\/\+\$/\s*,\s*''\s*\)",
        html,
    )
    assert len(matches) == 1
    assert not re.search(r"BASE_PATH\s*=\s*['\"`]", html)
    assert "__BASE_PATH__" not in html


def test_b2_render_keeps_signature_and_documents_browser_base_path():
    sig = inspect.signature(render)
    assert list(sig.parameters) == ["base_path"]
    assert render("/agent") == render("/custom-prefix")
    doc = (render.__doc__ or "").lower()
    assert "browser" in doc


def test_c1_1_abort_controller_and_signal():
    html = render("/agent")
    assert "new AbortController()" in html
    assert re.search(r"\bsignal:\s", html)


def test_c1_2_stop_aria_label_and_escape_key():
    html = render("/agent")
    assert re.search(
        r"""aria-label="Stop generating"|'aria-label',\s*'Stop generating'|ariaLabel\s*=\s*'Stop generating'""",
        html,
    )
    assert re.search(r"""['"]Escape['"]""", html)


def test_c1_3_stopped_system_notice():
    html = render("/agent")
    assert re.search(r"addSystemNotice\(\s*'Stopped'\s*\)", html)


def test_u1_button_texts_and_ellipsis():
    html = render("/agent")
    assert re.search(r"""['"]Send['"]""", html)
    assert re.search(r"""['"]Stop['"]""", html)
    assert "Stopping\u2026" in html
    assert "Stopping..." not in html


def test_u2_send_state_data_state_and_stop_generation():
    html = render("/agent")
    assert len(re.findall(r"setSendState\(", html)) >= 2
    assert "data-state" in html
    assert len(re.findall(r"stopGeneration\(\)", html)) >= 2


def test_c3_1_viewport_meta_tag():
    html = render("/agent")
    assert "viewport-fit=cover" in html
    assert "interactive-widget=resizes-content" in html


def test_c3_2_mobile_640px_breakpoint():
    html = render("/agent")
    assert "@media (max-width: 640px)" in html
    assert "100dvh" in html
    assert "safe-area-inset-top" in html
    assert "safe-area-inset-bottom" in html
    assert "font-size: 16px" in html
    assert html.count("44px") >= 2
    assert ".message-avatar" in html


def test_c3_3_visual_viewport_resize_scrolls():
    html = render("/agent")
    assert "visualViewport" in html


def test_c3_4_code_block_horizontal_scroll():
    html = render("/agent")
    assert re.search(r"white-space:\s*pre\b", html)
    assert "overflow-x: auto" in html
    assert "-webkit-overflow-scrolling: touch" in html


# ---------- M7 step 2 static assertions (clauses C2.1-C2.6, C3.5) ----------


def test_c2_1_highlight_function_present():
    html = render("/agent")
    assert "function highlight(" in html


def test_c2_2_seven_token_classes_in_script_and_css():
    html = render("/agent")
    for cls in ("tok-k", "tok-s", "tok-n", "tok-c", "tok-t", "tok-l", "tok-f"):
        matches = re.findall(rf"""class="{cls}"|['"]{cls}['"]|{cls}\s*\{{""", html)
        assert len(matches) >= 2, f"{cls} missing from script or CSS"


def test_c2_3_highlight_runs_on_finalize_with_20000_char_cap():
    html = render("/agent")
    assert "20000" in html
    assert "renderMarkdown(currentAgentContent._rawText, true)" in html
    assert "renderMarkdown(currentAgentContent._rawText)" in html
    assert "wrapCodeBlock(block.lang, block.code, doHighlight)" in html


def test_c2_4_copy_code_reads_raw_text_content():
    html = render("/agent")
    assert "navigator.clipboard.writeText(codeEl.textContent)" in html


def test_c2_5_highlight_escapes_html_before_wrapping():
    html = render("/agent")
    assert "s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')" in html
    assert "'<span class=\"' + cls + '\">' + esc(s) + '</span>'" in html


def test_c2_6_css_rules_for_all_seven_token_classes():
    html = render("/agent")
    rules = re.findall(r"\.tok-[a-z]\s*\{", html)
    assert len(rules) == 7


def test_c3_5_tool_badge_ellipsis_and_two_row_collapse():
    html = render("/agent")
    assert "text-overflow: ellipsis" in html
    assert ".tool-badge-hidden" in html
    assert ".tool-badge-more" in html
    assert "function updateToolBadgesCollapse(" in html
    assert "'+' + hiddenCount" in html
