"""Model adapter implementations for Overtone."""

from overtone.adapters.agy_cli import AgyCliAdapter
from overtone.adapters.base import (
    AdapterRegistry,
    AgentAdapter,
    AuthCheckResult,
    EventCallback,
    ExecutionOutcome,
)
from overtone.adapters.claude_api import ClaudeApiAdapter
from overtone.adapters.claude_code import ClaudeCodeAdapter
from overtone.adapters.codex_cli import CodexCliAdapter
from overtone.adapters.deepseek import DeepSeekAdapter
from overtone.adapters.mock import MockAdapter

__all__ = [
    "AdapterRegistry",
    "AgentAdapter",
    "AgyCliAdapter",
    "AuthCheckResult",
    "ClaudeApiAdapter",
    "ClaudeCodeAdapter",
    "CodexCliAdapter",
    "DeepSeekAdapter",
    "EventCallback",
    "ExecutionOutcome",
    "MockAdapter",
]
