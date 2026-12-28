"""Vendor-neutral adapter interfaces with passive streaming telemetry callback."""

from __future__ import annotations

import abc
import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from overtone.config import DispatcherConfig, ModelConfig
from overtone.models import TaskSpec, TaskStatus, TelemetryEvent, UsageInfo

EventCallback = Callable[[TelemetryEvent], Awaitable[None]]


@dataclass
class AuthCheckResult:
    ok: bool
    provider: str
    auth_method: str
    billing_mode: str
    reason: str = ""
    error_code: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    extra_usage_verifiable_via_cli: bool = False
    manual_verification_note: str = ""


@dataclass
class ExecutionOutcome:
    status: TaskStatus
    model_used: str = ""
    provider: str = ""
    auth_method: str = ""
    billing_mode: str = ""
    summary: str = ""
    test_results: list[dict[str, Any]] = field(default_factory=list)
    concerns: list[str] = field(default_factory=list)
    usage: UsageInfo = field(default_factory=UsageInfo)
    error_code: str | None = None
    error_message: str | None = None
    rate_limit_reset_at: str | None = None
    retryable: bool = False
    raw_output_path: str | None = None


class AgentAdapter(abc.ABC):
    provider_name: str

    def __init__(self, config: DispatcherConfig) -> None:
        self.config = config

    @abc.abstractmethod
    async def verify_auth(self, model: ModelConfig) -> AuthCheckResult:
        """Verify authentication and billing policy BEFORE running any task."""

    @abc.abstractmethod
    async def execute(
        self,
        *,
        spec: TaskSpec,
        model: ModelConfig,
        workdir: Path,
        task_dir: Path,
        cancel_event: asyncio.Event,
        on_event: EventCallback | None = None,
    ) -> ExecutionOutcome:
        """Execute a task inside the assigned working directory and emit passive telemetry events."""


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, AgentAdapter] = {}

    def register(self, adapter: AgentAdapter) -> None:
        self._adapters[adapter.provider_name] = adapter

    def get(self, provider_name: str) -> AgentAdapter | None:
        return self._adapters.get(provider_name)

    def all(self) -> dict[str, AgentAdapter]:
        return dict(self._adapters)
