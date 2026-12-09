"""Unit tests for AgentConfig (env parsing + secret hygiene)."""

from __future__ import annotations

import dataclasses

from debug_agent.config import AgentConfig, LLMConfig


def test_defaults_match_the_contract():
    cfg = AgentConfig()
    assert cfg.enabled is True
    assert cfg.api_key == ""
    assert cfg.cors_origin == "*"
    assert cfg.max_sessions == 200
    assert cfg.session_ttl_seconds == 3600
    assert cfg.max_history_messages == 100
    assert cfg.max_body_bytes == 1048576
    assert cfg.rate_limit_per_minute == 60
    assert cfg.metrics_interval_seconds == 10
    assert (cfg.runtime_toggle, cfg.enabled_file) == (False, "")


def test_runtime_switch_defaults_to_inert_and_reads_both_env_variables(monkeypatch):
    # Without the opt-in nothing changes: the switch is inert and no file is polled.
    monkeypatch.delenv("DEBUG_AGENT_RUNTIME_TOGGLE", raising=False)
    monkeypatch.delenv("DEBUG_AGENT_ENABLED_FILE", raising=False)
    assert AgentConfig.from_env().runtime_toggle is False

    monkeypatch.setenv("DEBUG_AGENT_RUNTIME_TOGGLE", "true")
    monkeypatch.setenv("DEBUG_AGENT_ENABLED_FILE", "/etc/myapp/debug-agent.enabled")
    cfg = AgentConfig.from_env()
    assert cfg.runtime_toggle is True
    assert cfg.enabled_file == "/etc/myapp/debug-agent.enabled"

    # The opt-in alone changes nothing while DEBUG_AGENT_ENABLED=false stays a hard-off.
    monkeypatch.setenv("DEBUG_AGENT_ENABLED", "false")
    assert AgentConfig.from_env().enabled is False

    monkeypatch.setenv("DEBUG_AGENT_RUNTIME_TOGGLE", "maybe")  # unrecognised: the default
    monkeypatch.setenv("DEBUG_AGENT_ENABLED_FILE", "")
    cfg = AgentConfig.from_env()
    assert (cfg.runtime_toggle, cfg.enabled_file) == (False, "")


def test_from_env_reads_every_hardening_variable(monkeypatch):
    env = {
        "DEBUG_AGENT_ENABLED": "false",
        "DEBUG_AGENT_BASE_PATH": "/dbg",
        "DEBUG_AGENT_API_KEY": "s3cret",
        "DEBUG_AGENT_CORS_ORIGIN": "https://ops.example.com",
        "DEBUG_AGENT_MAX_SESSIONS": "5",
        "DEBUG_AGENT_SESSION_TTL_SECONDS": "30",
        "DEBUG_AGENT_MAX_HISTORY": "7",
        "DEBUG_AGENT_MAX_BODY_BYTES": "2048",
        "DEBUG_AGENT_RATE_LIMIT": "3",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    cfg = AgentConfig.from_env()
    assert cfg.enabled is False
    assert cfg.base_path == "/dbg"
    assert cfg.api_key == "s3cret"
    assert cfg.cors_origin == "https://ops.example.com"
    assert (cfg.max_sessions, cfg.session_ttl_seconds) == (5, 30)
    assert (cfg.max_history_messages, cfg.max_body_bytes, cfg.rate_limit_per_minute) == (7, 2048, 3)


def test_from_env_falls_back_on_malformed_or_negative_values(monkeypatch):
    monkeypatch.setenv("DEBUG_AGENT_ENABLED", "maybe")
    monkeypatch.setenv("DEBUG_AGENT_MAX_SESSIONS", "many")
    monkeypatch.setenv("DEBUG_AGENT_RATE_LIMIT", "-5")
    monkeypatch.setenv("DEBUG_AGENT_MAX_HISTORY", "")  # unset-equivalent
    cfg = AgentConfig.from_env()
    assert cfg.enabled is True
    assert cfg.max_sessions == 200
    assert cfg.rate_limit_per_minute == 60
    assert cfg.max_history_messages == 100


def test_enabled_accepts_common_boolean_spellings(monkeypatch):
    for raw, expected in [("TRUE", True), ("1", True), ("yes", True), ("0", False), ("False", False), ("off", False)]:
        monkeypatch.setenv("DEBUG_AGENT_ENABLED", raw)
        assert AgentConfig.from_env().enabled is expected, raw


def test_api_key_is_never_serialised():
    cfg = AgentConfig(api_key="topsecret")
    assert "topsecret" not in repr(cfg)
    assert "topsecret" not in str(cfg)
    assert "api_key" not in dataclasses.asdict(cfg)
    assert "topsecret" not in repr(dataclasses.asdict(cfg))
    assert all(f.name != "api_key" for f in dataclasses.fields(cfg))
    # ... but the key is still readable and settable for the guards.
    assert cfg.api_key == "topsecret"
    cfg.api_key = "rotated"
    assert cfg.api_key == "rotated"
    assert dataclasses.replace(cfg, api_key="other").api_key == "other"


def test_api_key_empty_string_is_normalised():
    assert AgentConfig(api_key=None).api_key == ""  # type: ignore[arg-type]


def test_llm_api_key_is_never_serialised():
    """The LLM secret gets the same treatment as the agent key."""
    llm = LLMConfig(api_key="llm-topsecret")
    assert "llm-topsecret" not in repr(llm)
    assert "api_key" not in dataclasses.asdict(llm)
    assert all(f.name != "api_key" for f in dataclasses.fields(llm))
    assert llm.api_key == "llm-topsecret"
    llm.api_key = "rotated"
    assert llm.api_key == "rotated"
    assert dataclasses.replace(llm, api_key="other").api_key == "other"
    # Positional construction keeps its historical order (base_url, api_key, model, ...).
    assert LLMConfig("https://x", "positional", "m").api_key == "positional"


def test_neither_secret_leaks_through_the_agent_config():
    cfg = AgentConfig(api_key="agent-secret", llm=LLMConfig(api_key="llm-secret"))
    dumped = dataclasses.asdict(cfg)
    assert "agent-secret" not in repr(cfg) and "llm-secret" not in repr(cfg)
    assert "agent-secret" not in repr(dumped) and "llm-secret" not in repr(dumped)
    assert "api_key" not in dumped and "api_key" not in dumped["llm"]
    # ... while both remain readable by the code that needs them.
    assert cfg.api_key == "agent-secret" and cfg.llm.api_key == "llm-secret"


def test_from_env_reads_the_llm_key(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "env-llm-key")
    assert AgentConfig.from_env().llm.api_key == "env-llm-key"
