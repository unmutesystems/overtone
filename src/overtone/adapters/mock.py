"""Deterministic Mock adapter emitting passive telemetry events for testing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from overtone.adapters.base import AgentAdapter, AuthCheckResult, EventCallback, ExecutionOutcome
from overtone.config import DispatcherConfig, ModelConfig
from overtone.models import TaskSpec, TaskStatus, TelemetryEvent, UsageInfo
from overtone.telemetry import enrich_usage_costs


@dataclass
class MockBehavior:
    delay_seconds: float = 0.05
    auth_ok: bool = True
    auth_error_code: str = "AUTH_REJECTED"
    auth_reason: str = "Mock auth rejected"
    outcome_status: TaskStatus = TaskStatus.COMPLETED
    error_code: str | None = None
    error_message: str | None = None
    rate_limit_reset_at: str | None = None
    retryable: bool = False
    fail_first_n_attempts: int = 0
    write_file_rel: str | None = None
    write_file_content: str = ""
    commit_changes: bool = False
    summary: str = "Mock task completed."
    input_tokens: int = 120
    output_tokens: int = 45
    thinking_tokens: int = 10
    cache_read_tokens: int = 200
    cache_creation_tokens: int = 50
    num_turns: int = 2


class MockAdapter(AgentAdapter):
    provider_name = "mock"

    def __init__(
        self,
        config: DispatcherConfig,
        default_behavior: MockBehavior | None = None,
        behaviors_by_task: dict[str, MockBehavior] | None = None,
        custom_handler: Callable[[TaskSpec, Path], Awaitable[ExecutionOutcome]] | None = None,
    ) -> None:
        super().__init__(config)
        self.default_behavior = default_behavior or MockBehavior()
        self.behaviors_by_task = behaviors_by_task or {}
        self.custom_handler = custom_handler
        self.attempts: dict[str, int] = {}
        self.active_count: int = 0
        self.peak_concurrency: int = 0
        self.active_by_project: dict[str, int] = {}
        self.peak_by_project: dict[str, int] = {}
        self.execution_order: list[str] = []
        self._lock = asyncio.Lock()

    def _behavior_for(self, task_id: str) -> MockBehavior:
        return self.behaviors_by_task.get(task_id, self.default_behavior)

    async def verify_auth(self, model: ModelConfig) -> AuthCheckResult:
        b = self.default_behavior
        if not b.auth_ok:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method="api_key",
                billing_mode="subscription",
                error_code=b.auth_error_code,
                reason=b.auth_reason,
            )
        return AuthCheckResult(
            ok=True,
            provider=self.provider_name,
            auth_method="claude.ai",
            billing_mode="subscription",
            reason="Mock subscription auth verified.",
        )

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
        b = self._behavior_for(spec.task_id)
        if not b.auth_ok:
            return ExecutionOutcome(
                status=TaskStatus.AUTH_REJECTED,
                provider=self.provider_name,
                auth_method="api_key",
                billing_mode="subscription",
                error_code=b.auth_error_code,
                error_message=b.auth_reason,
                retryable=False,
            )

        proj = spec.project_name or Path(spec.repo_path).name
        async with self._lock:
            self.attempts[spec.task_id] = self.attempts.get(spec.task_id, 0) + 1
            attempt = self.attempts[spec.task_id]
            self.active_count += 1
            self.peak_concurrency = max(self.peak_concurrency, self.active_count)
            self.active_by_project[proj] = self.active_by_project.get(proj, 0) + 1
            self.peak_by_project[proj] = max(self.peak_by_project.get(proj, 0), self.active_by_project[proj])
            self.execution_order.append(spec.task_id)

        try:
            if on_event is not None:
                await on_event(
                    TelemetryEvent(
                        task_id=spec.task_id,
                        event_type="agent_started",
                        provider=self.provider_name,
                        model=model.canonical_model_id,
                        message=f"Mock started attempt {attempt}",
                    )
                )

            if self.custom_handler is not None:
                return await self.custom_handler(spec, workdir)

            sleep_task = asyncio.create_task(asyncio.sleep(b.delay_seconds))
            cancel_task = asyncio.create_task(cancel_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {sleep_task, cancel_task},
                    timeout=spec.timeout_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if not done:
                    return ExecutionOutcome(
                        status=TaskStatus.TIMEOUT,
                        model_used=model.canonical_model_id,
                        provider=self.provider_name,
                        auth_method="claude.ai",
                        billing_mode="subscription",
                        error_code="TIMEOUT",
                        error_message=f"Mock task exceeded timeout {spec.timeout_seconds}s",
                        retryable=True,
                    )
                if cancel_task in done and not sleep_task.done():
                    return ExecutionOutcome(
                        status=TaskStatus.CANCELLED,
                        model_used=model.canonical_model_id,
                        provider=self.provider_name,
                        auth_method="claude.ai",
                        billing_mode="subscription",
                        error_code="CANCELLED",
                        error_message="Mock task cancelled",
                        retryable=False,
                    )
            finally:
                for t in (sleep_task, cancel_task):
                    if not t.done():
                        t.cancel()

            if attempt <= b.fail_first_n_attempts:
                return ExecutionOutcome(
                    status=TaskStatus.FAILED,
                    model_used=model.canonical_model_id,
                    provider=self.provider_name,
                    auth_method="claude.ai",
                    billing_mode="subscription",
                    error_code="TRANSIENT_ERROR",
                    error_message=f"Transient failure on attempt {attempt}",
                    retryable=True,
                )

            if b.outcome_status != TaskStatus.COMPLETED:
                return ExecutionOutcome(
                    status=b.outcome_status,
                    model_used=model.canonical_model_id,
                    provider=self.provider_name,
                    auth_method="claude.ai",
                    billing_mode="subscription",
                    error_code=b.error_code or b.outcome_status.value.upper(),
                    error_message=b.error_message or f"Mock outcome: {b.outcome_status.value}",
                    rate_limit_reset_at=b.rate_limit_reset_at,
                    retryable=b.retryable,
                )

            if b.write_file_rel:
                target = workdir / b.write_file_rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(b.write_file_content, encoding="utf-8")
                if on_event is not None:
                    await on_event(
                        TelemetryEvent(
                            task_id=spec.task_id,
                            event_type="tool_use",
                            provider=self.provider_name,
                            model=model.canonical_model_id,
                            tool_name="Edit",
                            message=f"Edited {b.write_file_rel}",
                        )
                    )
                if b.commit_changes:
                    for git_args in (
                        ["git", "-C", str(workdir), "add", b.write_file_rel],
                        [
                            "git",
                            "-C",
                            str(workdir),
                            "-c",
                            "user.name=Mock Agent",
                            "-c",
                            "user.email=mock@example.com",
                            "commit",
                            "-m",
                            f"mock: update {b.write_file_rel}",
                        ],
                    ):
                        proc = await asyncio.create_subprocess_exec(
                            *git_args,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        await proc.communicate()

            # Emit per-turn non-cumulative model_call events (to verify zero double-counting!)
            if on_event is not None and b.num_turns > 0:
                per_in = b.input_tokens // b.num_turns
                per_out = b.output_tokens // b.num_turns
                per_think = b.thinking_tokens // b.num_turns
                per_cr = b.cache_read_tokens // b.num_turns
                per_cw = b.cache_creation_tokens // b.num_turns
                for turn_idx in range(b.num_turns):
                    await on_event(
                        TelemetryEvent(
                            task_id=spec.task_id,
                            event_type="model_call",
                            provider=self.provider_name,
                            model=model.canonical_model_id,
                            is_cumulative=False,
                            input_tokens=per_in,
                            output_tokens=per_out,
                            thinking_tokens=per_think,
                            cache_read_tokens=per_cr,
                            cache_creation_tokens=per_cw,
                            message=f"Mock turn {turn_idx + 1}",
                        )
                    )

            usage = enrich_usage_costs(
                UsageInfo(
                    provider=self.provider_name,
                    model_used=model.canonical_model_id,
                    auth_method="claude.ai",
                    billing_mode="subscription",
                    input_tokens=b.input_tokens,
                    output_tokens=b.output_tokens,
                    thinking_tokens=b.thinking_tokens,
                    cache_read_tokens=b.cache_read_tokens,
                    cache_creation_tokens=b.cache_creation_tokens,
                    duration_ms=int(b.delay_seconds * 1000),
                    num_turns=b.num_turns,
                    is_cumulative_final=True,
                ),
                self.config,
            )

            log_path = task_dir / "execution.log"
            log_path.write_text(f"Mock execution completed for {spec.task_id}\n", encoding="utf-8")

            return ExecutionOutcome(
                status=TaskStatus.COMPLETED,
                model_used=model.canonical_model_id,
                provider=self.provider_name,
                auth_method="claude.ai",
                billing_mode="subscription",
                summary=b.summary,
                test_results=[{"command": "pytest", "status": "passed", "details": "mock passed"}],
                concerns=[],
                usage=usage,
                raw_output_path=str(log_path),
            )
        finally:
            async with self._lock:
                self.active_count -= 1
                self.active_by_project[proj] = max(0, self.active_by_project.get(proj, 1) - 1)
