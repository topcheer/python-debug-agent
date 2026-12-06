"""Chat session management with token tracking."""

from __future__ import annotations

import time
from typing import Any

# Per-session message cap unless configured otherwise.
DEFAULT_MAX_HISTORY = 100


class ChatSession:
    """Manages conversation history and cumulative token usage."""

    def __init__(self, session_id: str, max_history: int = DEFAULT_MAX_HISTORY):
        self.session_id = session_id
        self.created_at = time.time()
        self.messages: list[dict[str, Any]] = []
        self.last_active_at = self.created_at

        self.last_token_usage: dict | None = None
        self.cumulative_prompt_tokens: int = 0
        self.cumulative_completion_tokens: int = 0

        # Caps len(messages); 0 means unlimited.
        self.max_history = max_history

    def add_message(self, message: dict[str, Any]):
        self.messages.append(message)
        self._trim_history()
        self.last_active_at = time.time()

    def replace_messages(self, new_messages: list[dict[str, Any]]):
        self.messages = new_messages
        self.last_active_at = time.time()

    def _trim_history(self):
        """Drop the oldest whole rounds until len(messages) <= max_history.

        Cuts only happen at a ``user`` message boundary so the remaining history
        never starts with an assistant tool_call or an orphaned tool result
        (which the LLM API rejects). If no safe cut point exists the history is
        left untouched.
        """
        if self.max_history <= 0 or len(self.messages) <= self.max_history:
            return
        while len(self.messages) > self.max_history:
            cut = -1
            for i in range(1, len(self.messages)):
                if self.messages[i].get("role") == "user":
                    cut = i
                    break
            if cut < 0:
                return
            self.messages = self.messages[cut:]

    def record_token_usage(self, usage: dict | None):
        if not usage:
            return
        self.last_token_usage = usage
        self.cumulative_prompt_tokens = usage.get("prompt_tokens", 0)
        self.cumulative_completion_tokens += usage.get("completion_tokens", 0)

    def get_current_context_tokens(self) -> int:
        return self.cumulative_prompt_tokens

    def clear(self):
        self.messages = []
        self.last_token_usage = None
        self.cumulative_prompt_tokens = 0
        self.cumulative_completion_tokens = 0
        self.last_active_at = time.time()
