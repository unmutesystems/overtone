"""Extensible DeepSeek adapter — DISABLED by default for billing safety."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from overtone.adapters.base import AgentAdapter, AuthCheckResult, EventCallback, ExecutionOutcome
from overtone.config import ModelConfig
from overtone.models import TaskSpec, TaskStatus


class DeepSeekAdapter(AgentAdapter):
    provider_name = "deepseek"

    async def verify_auth(self, model: ModelConfig) -> AuthCheckResult:
        if not model.enabled:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method="disabled",
                billing_mode="api_payg",
                error_code="MODEL_DISABLED",
                reason="DeepSeek model is disabled by default.",
            )
        if not self.config.billing.allow_paid_api:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method="policy_blocked",
                billing_mode="api_payg",
                error_code="BILLING_POLICY_VIOLATION",
                reason="billing.allow_paid_api is false. Explicit user opt-in is required for DeepSeek API.",
            )
        env_name = model.api_key_env or "DEEPSEEK_API_KEY"
        if not os.environ.get(env_name):
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method="missing_api_key",
                billing_mode="api_payg",
                error_code="AUTH_REJECTED",
                reason=f"Environment variable '{env_name}' is not set.",
            )
        return AuthCheckResult(
            ok=True,
            provider=self.provider_name,
            auth_method="api_key",
            billing_mode="api_payg",
            reason=f"API key present in '{env_name}' and paid API execution explicitly allowed.",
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
        auth = await self.verify_auth(model)
        if not auth.ok:
            return ExecutionOutcome(
                status=TaskStatus.BILLING_REJECTED if auth.error_code != "AUTH_REJECTED" else TaskStatus.AUTH_REJECTED,
                provider=self.provider_name,
                auth_method=auth.auth_method,
                billing_mode="api_payg",
                error_code=auth.error_code or "BILLING_POLICY_VIOLATION",
                error_message=auth.reason,
                retryable=False,
            )
        return ExecutionOutcome(
            status=TaskStatus.FAILED,
            provider=self.provider_name,
            auth_method=auth.auth_method,
            billing_mode="api_payg",
            error_code="NOT_IMPLEMENTED",
            error_message="DeepSeek adapter hook is ready; wire runner when activating DeepSeek.",
            retryable=False,
        )
