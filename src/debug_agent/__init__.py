from __future__ import annotations

"""Debug Agent — AI-powered runtime debugging for Python applications."""

# Read version from package metadata (falls back to pyproject.toml value)
try:
    from importlib.metadata import version as _pkg_version
    __version__ = _pkg_version("debug-agent-py")
except Exception:
    __version__ = "0.0.0"

from debug_agent.client_ip import parse_trusted_proxies, resolve_client_ip
from debug_agent.config import AgentConfig
from debug_agent.tool_registry import debug_tool, ToolParam, registry
from debug_agent.engine import DebugEngine, ChatCallback
from debug_agent.chat_session import ChatSession
from debug_agent.system_prompt_builder import SystemPromptBuilder
from debug_agent.context_compressor import ContextCompressor, CompressionResult
from debug_agent.llm_client import LLMClient, StreamHandler
from debug_agent.runtime_switch import is_enabled, set_enabled

__all__ = [
    "AgentConfig", "debug_tool", "ToolParam", "registry", "DebugEngine", "ChatCallback",
    "ChatSession", "SystemPromptBuilder", "ContextCompressor", "CompressionResult",
    "LLMClient", "StreamHandler", "setup", "set_enabled", "is_enabled",
    "resolve_client_ip", "parse_trusted_proxies", "__version__",
]


def setup(config: AgentConfig | None = None) -> DebugEngine:
    """Initialize the debug agent and return the engine instance."""
    from debug_agent import inspectors  # noqa: F401 — triggers registration
    cfg = config or AgentConfig.from_env()
    return DebugEngine(cfg)
