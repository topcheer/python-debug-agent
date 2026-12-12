"""Secret-masking tests for config and environment inspectors (M1 audit).

All tool calls go through ``registry.execute`` so schemas and registry dispatch
are exercised the same way the LLM engine uses them.
"""

from __future__ import annotations

import json

import pytest

from debug_agent import inspectors  # noqa: F401 — registers the built-in tools
from debug_agent.inspectors import config_inspector as ci
from debug_agent.tool_registry import registry


def test_no_tool_exposes_show_sensitive_parameter():
    """No registered tool may expose a model-controlled switch to reveal secrets."""
    forbidden = ("show_sensitive", "unmask", "reveal_secrets", "include_secrets", "raw_secrets")
    for schema in registry.all_schemas(include_disabled=True):
        name = schema["function"]["name"]
        props = schema["function"].get("parameters", {}).get("properties", {})
        for param in props:
            assert param.lower() not in forbidden, f"tool {name!r} exposes secret-reveal param {param!r}"


def test_env_tools_mask_all_common_secret_keys(monkeypatch):
    """Both get_env_vars and get_environment_variables mask common secret key patterns."""
    secrets = {
        "M1_TEST_DB_PASSWORD": "plain-db-password-val",
        "M1_TEST_APP_SECRET": "plain-app-secret-val",
        "M1_TEST_AUTH_TOKEN": "plain-auth-token-val",
        "M1_TEST_API_KEY": "plain-api-key-val",
        "M1_TEST_APIKEY": "plain-apikey-val",
        "M1_TEST_PRIVATE_KEY": "plain-private-key-val",
        "M1_TEST_CREDENTIAL": "plain-credential-val",
    }
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("M1_TEST_PUBLIC_HOST", "localhost")

    for tool_name in ("get_env_vars", "get_environment_variables"):
        result = registry.execute(tool_name, {"prefix": "M1_TEST_"})
        assert "error" not in result, result
        dumped = json.dumps(result)
        for key, secret_val in secrets.items():
            assert secret_val not in dumped, f"{tool_name} leaked {key}"
            assert result["variables"][key] != secret_val
        assert result["variables"]["M1_TEST_PUBLIC_HOST"] == "localhost"


def test_get_config_snapshot_masks_nested_secrets():
    """get_config_snapshot must recursively mask secrets inside nested dicts and lists."""
    saved_configs = dict(ci._registered_configs)
    saved_sources = dict(ci._config_sources)
    ci._registered_configs.clear()
    ci._config_sources.clear()
    try:
        ci.register_config(
            "app",
            {
                "host": "localhost",
                "top_secret": "top-secret-val",
                "database": {
                    "host": "db.internal",
                    "password": "nested-db-password",
                    "tls": {"private_key": "nested-private-key"},
                },
                "integrations": [
                    {"name": "billing", "api_key": "nested-api-key", "token": "nested-token"},
                    {"name": "auth", "credential": "nested-credential"},
                ],
            },
        )
        result = registry.execute("get_config_snapshot", {})
        assert "error" not in result, result
        dumped = json.dumps(result)
        for leaked in (
            "top-secret-val",
            "nested-db-password",
            "nested-private-key",
            "nested-api-key",
            "nested-token",
            "nested-credential",
        ):
            assert leaked not in dumped, f"get_config_snapshot leaked {leaked!r}"

        cfg = result["configs"]["app"]
        assert cfg["host"] == "localhost"
        assert cfg["top_secret"] == "[REDACTED]"
        assert cfg["database"]["host"] == "db.internal"
        assert cfg["database"]["password"] == "[REDACTED]"
        assert cfg["database"]["tls"]["private_key"] == "[REDACTED]"
        assert cfg["integrations"][0]["name"] == "billing"
        assert cfg["integrations"][0]["api_key"] == "[REDACTED]"
        assert cfg["integrations"][0]["token"] == "[REDACTED]"
        assert cfg["integrations"][1]["credential"] == "[REDACTED]"
        assert result["masked_values"] == 6
    finally:
        ci._registered_configs.clear()
        ci._registered_configs.update(saved_configs)
        ci._config_sources.clear()
        ci._config_sources.update(saved_sources)


def test_get_flask_config_masks_bytes_and_nested_secrets():
    """Flask allows bytes SECRET_KEY and nested config dicts; neither may leak in plaintext."""
    flask = pytest.importorskip("flask")
    app = flask.Flask(__name__)
    app.config["SECRET_KEY"] = b"raw-bytes-secret-value"
    app.config["NESTED_SERVICE"] = {
        "host": "svc.internal",
        "password": "flask-nested-password",
        "api_key": "flask-nested-api-key",
    }

    with app.app_context():
        result = registry.execute("get_flask_config", {})

    assert "error" not in result, result
    dumped = json.dumps(result, default=str)
    assert "raw-bytes-secret-value" not in dumped
    assert "flask-nested-password" not in dumped
    assert "flask-nested-api-key" not in dumped
    assert result["config"]["NESTED_SERVICE"]["host"] == "svc.internal"
