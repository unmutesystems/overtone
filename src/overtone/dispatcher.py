"""Core asynchronous multi-model Overtone Dispatcher with per-project concurrency,
passive telemetry streaming, and rate-limit wait/resume."""

from __future__ import annotations

import asyncio
import base64
import binascii
import csv
import fcntl
import io
import json
import logging
import os
import time
import uuid
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from overtone.adapters import (
    AdapterRegistry,
    AgyCliAdapter,
    AuthCheckResult,
    ClaudeApiAdapter,
    ClaudeCodeAdapter,
    CodexCliAdapter,
    DeepSeekAdapter,
    ExecutionOutcome,
)
from overtone.config import DispatcherConfig, ModelConfig, upgrade_stored_model_name
from overtone.git_worktree import (
    GitWorktreeError,
    WorktreeInfo,
    collect_working_tree_report,
    collect_worktree_report,
    create_task_worktree,
    get_worktree_diff,
    prepare_reused_worktree,
    resolve_current_branch,
    resolve_repo_root,
)
from overtone.models import (
    ACTIVE_STATUSES,
    LEGACY_DEPENDENCY_FAILED,
    NON_RETRYABLE_ERROR_CODES,
    TERMINAL_STATUSES,
    TaskResult,
    TaskSpec,
    TaskStatus,
    TelemetryEvent,
    UsageInfo,
    utc_now_iso,
)
from overtone.security import redact_secrets
from overtone.storage import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_RESPONSE,
    UNSET,
    DispatcherStore,
    ModelOverride,
    same_quota_reset,
)
from overtone.telemetry import (
    PROVIDER_LABELS,
    AgyUsageCollector,
    CodexQuotaCollector,
    build_provider_quota,
    classify_quota_window,
    collect_claude_quota_history_in_logs,
    enrich_usage_costs,
    find_claude_quota_in_logs,
    parse_utc_iso,
    ProviderAccountCollector,
)
from overtone.terminals import RemoteTerminalManager, TerminalManager

logger = logging.getLogger("overtone")

# Every submission and dashboard poll needs the auth status, and each check runs the vendor CLI for seconds.
AUTH_CACHE_SECONDS = 60.0
# Short, so that a fresh login is noticed soon.
AUTH_FAILURE_CACHE_SECONDS = 10.0
# The role goes into every list_models() answer, so it must stay short.
MAX_MODEL_ROLE_CHARS = 500


class _SlotLimiter:
    """A FIFO semaphore whose limit can change while slots are held.

    Raising the limit wakes queued waiters at once. Lowering it never interrupts holders: no new slot is granted
    until enough of them have left.
    """

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.active = 0
        self._waiters: deque[asyncio.Event] = deque()

    def set_limit(self, limit: int) -> None:
        self.limit = limit
        self._grant()

    def _grant(self) -> None:
        while self._waiters and self.active < self.limit:
            self.active += 1
            self._waiters.popleft().set()

    def _release(self) -> None:
        self.active -= 1
        self._grant()

    async def __aenter__(self) -> None:
        if not self._waiters and self.active < self.limit:
            self.active += 1
            return
        ready = asyncio.Event()
        self._waiters.append(ready)
        try:
            await ready.wait()
        except asyncio.CancelledError:
            # A slot granted just before the cancellation must be handed on.
            if ready.is_set():
                self._release()
            else:
                self._waiters.remove(ready)
            raise

    async def __aexit__(self, *_exc: object) -> None:
        self._release()


# Runtime setting holding the current Codex account and when it was first seen as such.
_CODEX_ACCOUNT_SETTING = "codex_quota_account"


def _apply_override(model: ModelConfig, override: ModelOverride | None) -> ModelConfig:
    if override is None:
        return model
    return replace(
        model,
        enabled=model.enabled if override.enabled is None else override.enabled,
        role=model.role if override.role is None else override.role,
    )


def generate_task_id(prefix: str = "task") -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    short = uuid.uuid4().hex[:6]
    return f"{prefix}-{stamp}-{short}"


def _current_window_points(
    points: list[dict[str, Any]],
    reset_time: str | None,
    window_start: str | None,
    window_seconds: int | None,
    now: datetime,
) -> list[dict[str, Any]]:
    """The stored points that belong to the current window (else to the latest one, unless it has ended)."""
    if reset_time is None:
        latest = points[-1]["reset_time"] if points else None
        if latest and datetime.fromisoformat(latest) <= now:
            return []
        reset_time = latest
        if window_seconds:
            end = datetime.fromisoformat(latest) if latest else now
            window_start = (end - timedelta(seconds=window_seconds)).isoformat()
    return [
        {"observed_at": p["observed_at"], "remaining_fraction": p["remaining_fraction"]}
        for p in points
        if (window_start is None or p["observed_at"] >= window_start)
        and (reset_time is None or p["reset_time"] is None or same_quota_reset(p["reset_time"], reset_time))
    ]


class AgentDispatcher:
    """Asynchronous task scheduler, per-project concurrency manager, worktree isolator, and telemetry hub."""

    def __init__(
        self,
        config: DispatcherConfig,
        *,
        store: DispatcherStore | None = None,
        registry: AdapterRegistry | None = None,
        pty_sidecar: bool | None = None,
    ) -> None:
        """`pty_sidecar` keeps terminals in a separate daemon that survives stop(); False ends them with stop().

        By default, only a config that load_config() read from a file uses the sidecar. A dispatcher embedded with
        a config built in code (unit tests) must not leave a background process behind.
        """
        self.config = config
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        self.config.tasks_dir.mkdir(parents=True, exist_ok=True)
        self.config.worktrees_dir.mkdir(parents=True, exist_ok=True)

        self.store = store or DispatcherStore(self.config.db_path)
        self.registry = registry or self._build_default_registry()
        self._auth_cache: dict[tuple[str, str, bool, str], tuple[float, AuthCheckResult]] = {}
        self._auth_locks: dict[tuple[str, str, bool, str], asyncio.Lock] = {}
        self.agy_collector = AgyUsageCollector(
            cache_seconds=self.config.telemetry.agy_usage_cache_seconds, binary=self.config.agy_cli.binary
        )
        self.codex_collector = CodexQuotaCollector(
            binary=self.config.codex_cli.binary
            if any(m.provider == "codex_cli" for m in self.config.models.values())
            else None,
        )
        self.account_collector = ProviderAccountCollector(
            collect_agy=self.config.telemetry.collect_agy_usage,
            claude_binary=self.config.claude_code.binary if self._enabled_models("claude_code") else None,
            agy_binary=self.config.agy_cli.binary,
        )
        # The live snapshot last seen per provider, with the account that was logged in when it was taken.
        self._snapshot_accounts: dict[str, tuple[dict[str, Any], str | None]] = {}
        self._snapshot_accounts_lock = asyncio.Lock()
        self._claude_quota_seeded = False
        self._quota_history_seeded: set[str] = set()
        self._quota_history_seed_lock = asyncio.Lock()
        self._quota_sampler_task: asyncio.Task[None] | None = None

        self._global_limiter = _SlotLimiter(self.config.max_concurrency)
        self._sync_concurrency_limit()
        self._project_semaphores: dict[str, asyncio.Semaphore] = {}
        self._wakeup = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._scheduler_task: asyncio.Task[None] | None = None
        self._running_tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        if pty_sidecar is None:
            pty_sidecar = bool(config.config_source)
        self.terminals = RemoteTerminalManager(config) if pty_sidecar else TerminalManager(config)
        self._lock_fd: int | None = None
        self._is_scheduler_owner = False
        self._started = False

    def _build_default_registry(self) -> AdapterRegistry:
        reg = AdapterRegistry()
        reg.register(ClaudeCodeAdapter(self.config))
        reg.register(ClaudeApiAdapter(self.config))
        reg.register(CodexCliAdapter(self.config))
        reg.register(AgyCliAdapter(self.config))
        reg.register(DeepSeekAdapter(self.config))
        return reg

    # ---------- model availability ----------

    def effective_models(self) -> list[ModelConfig]:
        """The catalog with the user's ON/OFF and role overrides applied.

        Overrides are read from SQLite each time, so an embedded dispatcher sees what the daemon stored.
        """
        overrides = self.store.get_model_overrides()
        return [_apply_override(m, overrides.get(m.name)) for m in self.config.models.values()]

    def _enabled_models(self, provider: str) -> list[ModelConfig]:
        return [m for m in self.effective_models() if m.provider == provider and m.enabled]

    def _resolve_model(self, name: str) -> ModelConfig | None:
        model = self.config.resolve_model(name)
        if model is None:
            return None
        return _apply_override(model, self.store.get_model_overrides().get(model.name))

    def _is_runnable_by_policy(self, model: ModelConfig) -> bool:
        paid_blocked = model.billing_mode == "api_payg" and not self.config.billing.allow_paid_api
        return model.enabled and not paid_blocked and self.registry.get(model.provider) is not None

    @staticmethod
    def _auth_key(model: ModelConfig) -> tuple[str, str, bool, str]:
        # The model ID is part of the key because a plan may include one model of a provider but not another.
        return (model.provider, model.model_id, model.enabled, model.billing_mode)

    async def _verify_model_auth(self, model: ModelConfig) -> AuthCheckResult:
        """verify_auth() with a short-lived cache. Never raises: a broken CLI is an unavailable model."""
        key = self._auth_key(model)
        async with self._auth_locks.setdefault(key, asyncio.Lock()):
            hit = self._auth_cache.get(key)
            if hit is not None and time.monotonic() < hit[0]:
                return hit[1]
            adapter = self.registry.get(model.provider)
            try:
                if adapter is None:
                    raise ValueError(f"no adapter registered for provider '{model.provider}'")
                check = await adapter.verify_auth(model)
            except Exception as exc:
                check = AuthCheckResult(
                    ok=False,
                    provider=model.provider,
                    auth_method="error",
                    billing_mode=model.billing_mode,
                    reason=redact_secrets(f"Auth check failed: {exc}")[:300],
                    error_code="AUTH_REJECTED",
                )
            ttl = AUTH_CACHE_SECONDS if check.ok else AUTH_FAILURE_CACHE_SECONDS
            self._auth_cache[key] = (time.monotonic() + ttl, check)
            return check

    def _invalidate_live_caches(self) -> None:
        self._auth_cache.clear()
        for adapter in self.registry.all().values():
            invalidate = getattr(adapter, "invalidate_auth_cache", None)
            if invalidate is not None:
                invalidate()
        self.agy_collector.invalidate()
        self.codex_collector.invalidate()
        self.account_collector.invalidate()
        self._snapshot_accounts.clear()

    async def _available_models_hint(self) -> str:
        candidates = [m for m in self.effective_models() if self._is_runnable_by_policy(m)]
        checks = await asyncio.gather(*(self._verify_model_auth(m) for m in candidates))
        names = [m.name for m, check in zip(candidates, checks) if check.ok]
        return f"Available models: {', '.join(names) or 'none'}"

    async def _require_available_model(self, model_name: str) -> ModelConfig:
        """Fail before a task is stored when its model cannot run now, naming the models that can."""
        try:
            model = self._validate_model_policy(model_name)
        except ValueError as exc:
            raise ValueError(f"{exc} {await self._available_models_hint()}") from exc
        check = await self._verify_model_auth(model)
        if not check.ok:
            code = check.error_code or "AUTH_REJECTED"
            reason = (check.reason or "authentication could not be verified").rstrip(". ")
            raise ValueError(
                f"{code}: Model '{model.name}' cannot run now: {reason}. {await self._available_models_hint()}"
            )
        return model

    def update_model(self, model_name: str, *, enabled: bool | None = None, role: str | None = UNSET) -> dict[str, Any]:
        """Persist the user's ON/OFF choice and/or routing role and return the model's entry.

        None keeps `enabled` as it is. A role of None, blank, or equal to config.yaml's removes the role override.
        A value equal to config.yaml's is not stored, so later edits of that file take effect.
        ON/OFF applies to new submissions and to tasks still in the queue.
        """
        model = self.config.resolve_model(model_name)
        if model is None:
            raise ValueError(f"MODEL_UNKNOWN: Unknown model '{model_name}'.")
        if model.billing_mode != "subscription" and not self.config.billing.allow_paid_api:
            raise ValueError(
                f"BILLING_POLICY_VIOLATION: Model '{model.name}' uses billing_mode={model.billing_mode}, "
                "which cannot be changed while billing.allow_paid_api is false."
            )
        changes: dict[str, Any] = {}
        if enabled is not None:
            changes["enabled"] = None if enabled == model.enabled else enabled
        if role is not UNSET:
            text = (role or "").strip()
            if text in ("", model.role.strip()):
                changes["role"] = None
            elif len(text) > MAX_MODEL_ROLE_CHARS:
                raise ValueError(f"INVALID_REQUEST: role must be at most {MAX_MODEL_ROLE_CHARS} characters.")
            else:
                changes["role"] = text
        self.store.set_model_override(model.name, **changes)
        self._apply_model_changes()
        effective = self._resolve_model(model.name)
        assert effective is not None
        self._publish({"kind": "models_updated", "model": model.name, "enabled": effective.enabled})
        return self._cached_model_entry(effective)

    def set_model_enabled(self, model_name: str, enabled: bool) -> dict[str, Any]:
        return self.update_model(model_name, enabled=enabled)

    def reset_models(self, model_name: str | None = None) -> dict[str, Any]:
        """Drop the overrides of one model, or of all, so that config.yaml applies again."""
        model = None
        if model_name is not None:
            model = self.config.resolve_model(model_name)
            if model is None:
                raise ValueError(f"MODEL_UNKNOWN: Unknown model '{model_name}'.")
        self.store.delete_model_override(model.name if model else None)
        self._apply_model_changes()
        payload: dict[str, Any] = {"kind": "models_updated", "model": model.name if model else None, "reset": True}
        self._publish(payload)
        return {"reset": True, "models": [self._cached_model_entry(m) for m in self.effective_models()]}

    def _apply_model_changes(self) -> None:
        uses_claude = bool(self._enabled_models("claude_code"))
        self.account_collector.claude_binary = self.config.claude_code.binary if uses_claude else None

    @staticmethod
    def _auth_info(check: AuthCheckResult) -> dict[str, Any]:
        return {
            "ok": check.ok,
            "auth_method": check.auth_method,
            "billing_mode": check.billing_mode,
            "reason": check.reason,
            "error_code": check.error_code,
            "details": check.details,
            "extra_usage_verifiable_via_cli": check.extra_usage_verifiable_via_cli,
            "manual_verification_note": check.manual_verification_note,
        }

    def _model_entry(self, model: ModelConfig, auth_info: dict[str, Any] | None) -> dict[str, Any]:
        """One model of the API catalog. `model` carries the effective values, self.config the defaults."""
        default = self.config.models[model.name]
        return {
            "name": model.name,
            "provider": model.provider,
            "model_id": model.model_id,
            "canonical_model_id": model.canonical_model_id,
            "role": model.role,
            "config_role": default.role,
            "effort": model.effort,
            "enabled": model.enabled,
            "config_enabled": default.enabled,
            "overridden": (model.enabled, model.role) != (default.enabled, default.role),
            "available": self._is_runnable_by_policy(model) and (auth_info is None or auth_info["ok"]),
            "billing_mode": model.billing_mode,
            "auth_status": auth_info,
        }

    def _cached_model_entry(self, model: ModelConfig) -> dict[str, Any]:
        """The entry with the last known auth status. Writes answer at once instead of running the vendor CLIs."""
        hit = self._auth_cache.get(self._auth_key(model))
        return self._model_entry(model, self._auth_info(hit[1]) if hit else None)

    # ---------- global concurrency ----------

    def _sync_concurrency_limit(self) -> int:
        """Apply the persisted limit, which another process sharing the database may have changed."""
        limit = self.config.max_concurrency
        stored = self.store.get_runtime_setting("max_concurrency")
        if stored is not None:
            try:
                limit = min(max(int(stored), 1), self.config.max_concurrency_limit)
            except ValueError:
                logger.warning("Ignoring invalid stored max_concurrency: %r", stored)
        if limit != self._global_limiter.limit:
            self._global_limiter.set_limit(limit)
        return limit

    @property
    def max_concurrency(self) -> int:
        return self._sync_concurrency_limit()

    def set_max_concurrency(self, value: int) -> dict[str, Any]:
        """Persist and apply the global limit. Tasks already running are never stopped."""
        ceiling = self.config.max_concurrency_limit
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= ceiling:
            raise ValueError(f"INVALID_REQUEST: max_concurrency must be an integer between 1 and {ceiling}.")
        self.store.set_runtime_setting("max_concurrency", str(value))
        self._global_limiter.set_limit(value)
        self._publish({"kind": "orchestrator_updated"})
        counts = self.store.get_usage_summary()["task_counts_by_status"]
        return {
            "max_concurrency": value,
            "max_concurrency_limit": ceiling,
            "running": counts.get("running", 0) + counts.get("preparing", 0),
        }

    def _get_project_semaphore(self, project_key: str) -> asyncio.Semaphore:
        sem = self._project_semaphores.get(project_key)
        if sem is None:
            sem = asyncio.Semaphore(self.config.max_concurrency_per_project)
            self._project_semaphores[project_key] = sem
        return sem

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def _publish(self, payload: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except asyncio.QueueEmpty:
                    pass

    def publish_notification(
        self,
        *,
        event: str,
        title: str | None = None,
        message: str | None = None,
        source: str | None = None,
        terminal_id: str | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Push a transient (not persisted) notification to connected SSE clients."""

        def clean(value: Any, limit: int) -> str:
            return redact_secrets(str(value))[:limit] if value is not None else ""

        payload = {
            "kind": "notification",
            "notification_id": uuid.uuid4().hex,
            "event": clean(event, 80),
            "title": clean(title, 200) or "Overtone",
            "message": clean(message, 2000),
            "source": clean(source, 80),
            "terminal_id": clean(terminal_id, 80),
            "cwd": clean(cwd, 1000),
            "created_at": utc_now_iso(),
        }
        self._publish(payload)
        return payload

    async def _emit_event(self, event: TelemetryEvent) -> int:
        if event.event_type == "quota_snapshot":
            # Account-wide state, not task activity: keep it out of the task's event stream.
            try:
                # The task's own login, which may no longer be the current one.
                account = event.details.get("account")
                if not account:
                    account = (await self.account_collector.collect())["claude"]
                self.store.save_provider_quota("claude", event.details["quota"], account=account)
            except Exception:  # quota display must never fail a running task
                logger.warning("Could not persist Claude quota snapshot", exc_info=True)
                return 0
            # Seed first: a live point would otherwise make the history look already seeded.
            await self._record_quota_history("claude", event.details["quota"], account=account)
            return 0
        event_id = self.store.record_event(event)
        payload = event.to_dict()
        payload["id"] = event_id
        self._publish({"kind": "telemetry_event", "event": payload})
        return event_id

    def _try_acquire_scheduler_lock(self) -> bool:
        lock_path = self.config.state_dir / "scheduler.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            self._lock_fd = fd
            self._is_scheduler_owner = True
            return True
        except BlockingIOError:
            os.close(fd)
            self._is_scheduler_owner = False
            return False

    def _release_scheduler_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None
        self._is_scheduler_owner = False

    async def start(self) -> None:
        if self._started:
            return
        self._stop_event.clear()
        if self._try_acquire_scheduler_lock():
            interrupted = self.store.reconcile_interrupted_tasks()
            if interrupted:
                logger.warning("Reconciled %d interrupted tasks from previous run: %s", len(interrupted), interrupted)
            self._scheduler_task = asyncio.create_task(self._scheduler_loop(), name="overtone-scheduler")
            if self.config.telemetry.quota_sample_interval_seconds > 0:
                self._quota_sampler_task = asyncio.create_task(
                    self._quota_sampler_loop(), name="overtone-quota-sampler"
                )
        else:
            logger.info("Another Overtone scheduler holds scheduler.lock; running in passive/proxy-safe mode.")
        self._started = True
        self._wakeup.set()

    async def stop(self) -> None:
        # Terminals can be opened without start(), so release them unconditionally. With the PTY sidecar this only
        # detaches the clients; the sessions keep running for the next dispatcher.
        await self.terminals.stop()
        if not self._started:
            return
        self._stop_event.set()
        self._wakeup.set()

        for cancel_ev in list(self._cancel_events.values()):
            cancel_ev.set()

        if self._scheduler_task:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
            self._scheduler_task = None

        if self._quota_sampler_task:
            self._quota_sampler_task.cancel()
            try:
                await self._quota_sampler_task
            except asyncio.CancelledError:
                pass
            self._quota_sampler_task = None

        if self._running_tasks:
            await asyncio.gather(*list(self._running_tasks.values()), return_exceptions=True)
            self._running_tasks.clear()

        self._release_scheduler_lock()
        self._started = False
        self.store.close()

    def _validate_model_policy(self, model_name: str) -> ModelConfig:
        model = self._resolve_model(model_name)
        if model is None:
            available = ", ".join(sorted(self.config.models.keys()))
            raise ValueError(f"MODEL_UNKNOWN: Unknown model '{model_name}'. Configured: {available}.")
        if not model.enabled:
            raise ValueError(
                f"MODEL_DISABLED: Model '{model.name}' ({model.billing_mode}) is disabled. "
                "Only the user may enable it, in the Usage tab of the Overtone GUI or in "
                "~/.config/overtone/config.yaml."
            )
        if model.billing_mode == "api_payg" and not self.config.billing.allow_paid_api:
            raise ValueError(
                f"BILLING_POLICY_VIOLATION: Model '{model.name}' uses paid API billing, "
                "which is blocked while billing.allow_paid_api is false."
            )
        adapter = self.registry.get(model.provider)
        if adapter is None:
            raise ValueError(f"MODEL_UNKNOWN: No adapter registered for provider '{model.provider}'.")
        return model

    def _write_spec_artifacts(self, spec: TaskSpec) -> dict[str, str]:
        task_dir = self.config.tasks_dir / spec.task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        spec_json_path = task_dir / "spec.json"
        spec_md_path = task_dir / "spec.md"
        spec_json_path.write_text(
            redact_secrets(json.dumps(spec.to_dict(), ensure_ascii=False, indent=2)),
            encoding="utf-8",
        )
        spec_md_path.write_text(redact_secrets(spec.to_markdown()), encoding="utf-8")
        return {
            "task_dir": str(task_dir),
            "spec_json": str(spec_json_path),
            "spec_md": str(spec_md_path),
        }

    def _write_result_artifacts(self, result: TaskResult) -> dict[str, str]:
        task_dir = self.config.tasks_dir / result.task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        result_json_path = task_dir / "result.json"
        result_md_path = task_dir / "result.md"
        result.artifacts.setdefault("task_dir", str(task_dir))
        result.artifacts.setdefault("spec_json", str(task_dir / "spec.json"))
        result.artifacts.setdefault("spec_md", str(task_dir / "spec.md"))
        result.artifacts["result_json"] = str(result_json_path)
        result.artifacts["result_md"] = str(result_md_path)

        result_json_path.write_text(redact_secrets(result.to_json()), encoding="utf-8")
        result_md_path.write_text(redact_secrets(result.to_markdown()), encoding="utf-8")
        return result.artifacts

    async def submit_task(
        self,
        *,
        purpose: str,
        repo_path: str,
        model: str = "claude-sonnet-5-6",
        title: str = "",
        project_name: str = "",
        background: str = "",
        scope: list[str] | None = None,
        prohibitions: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        test_requirements: list[str] | None = None,
        expected_deliverables: list[str] | None = None,
        base_ref: str = "HEAD",
        read_only: bool = False,
        use_worktree: bool | None = None,
        effort: str | None = None,
        timeout_seconds: int | None = None,
        max_retries: int | None = None,
        parent_agent_id: str = "neon",
        external_project_id: str | None = None,
        external_task_id: str | None = None,
        human_effort_minutes: float | None = None,
        parent_task_id: str | None = None,
        reuse_worktree_from: str | None = None,
        extra_instructions: list[str] | None = None,
        task_id: str | None = None,
        orchestrator_session_id: str | None = None,
        allow_mcp: bool = False,
        allow_remote: bool = False,
    ) -> dict[str, Any]:
        if not purpose or not purpose.strip():
            raise ValueError("INVALID_SPEC: 'purpose' must be non-empty.")
        # Strict, because a truthy string such as "false" must never lift the remote guard.
        if not isinstance(allow_remote, bool):
            raise ValueError("INVALID_REQUEST: 'allow_remote' must be a boolean.")
        if read_only and allow_remote:
            raise ValueError(
                "INVALID_REQUEST: read_only=True and allow_remote=True cannot be combined; "
                "a read-only task never changes a remote."
            )

        resolved_model = await self._require_available_model(model)
        effective_use_worktree = (not read_only) if use_worktree is None else bool(use_worktree)

        if effective_use_worktree:
            repo_root = str(await resolve_repo_root(repo_path))
        else:
            p = Path(repo_path).expanduser().resolve()
            if not p.exists():
                raise ValueError(f"INVALID_SPEC: repo_path does not exist: {p}")
            repo_root = str(p)

        tid = task_id or generate_task_id()
        if self.store.get_task(tid) is not None:
            raise ValueError(f"INVALID_SPEC: task_id '{tid}' already exists.")

        effective_timeout = (
            self.config.default_timeout_seconds if timeout_seconds is None else int(timeout_seconds)
        )
        effective_retries = (
            self.config.default_max_retries if max_retries is None else int(max_retries)
        )
        if effective_timeout < 1:
            raise ValueError("INVALID_SPEC: timeout_seconds must be >= 1.")
        if effective_retries < 0:
            raise ValueError("INVALID_SPEC: max_retries must be >= 0.")

        resolved_project = project_name.strip() or Path(repo_root).name

        agent_id = (parent_agent_id or "").strip()
        orch_branch: str | None = None
        orch_session: str | None = None
        parent_task = self.store.get_task(parent_task_id) if parent_task_id else None
        if parent_task is not None and agent_id == parent_task.get("parent_agent_id"):
            # Follow-ups stay with the parent's orchestrator, including legacy 'neon' parents.
            orch_branch = parent_task["spec"].get("orchestrator_branch")
            orch_session = parent_task["spec"].get("orchestrator_session_id")
        elif agent_id in ("", "neon"):
            orch_branch = await resolve_current_branch(repo_root, base_ref)
            orch_session = (orchestrator_session_id or "").strip() or None
            # One orchestrator per project and session; the branch is only metadata when a session is known.
            agent_id = f"{resolved_project}#{orch_session}" if orch_session else f"{resolved_project}@{orch_branch}"

        spec = TaskSpec(
            task_id=tid,
            title=title or purpose.strip().splitlines()[0][:80],
            project_name=resolved_project,
            purpose=purpose.strip(),
            background=background.strip(),
            scope=list(scope or []),
            prohibitions=list(prohibitions or []),
            acceptance_criteria=list(acceptance_criteria or []),
            test_requirements=list(test_requirements or []),
            expected_deliverables=list(expected_deliverables or []),
            model=resolved_model.name,
            repo_path=repo_root,
            base_ref=base_ref,
            read_only=read_only,
            use_worktree=effective_use_worktree,
            effort=effort or resolved_model.effort,
            timeout_seconds=effective_timeout,
            max_retries=effective_retries,
            parent_agent_id=agent_id,
            orchestrator_branch=orch_branch,
            orchestrator_session_id=orch_session,
            external_project_id=external_project_id,
            external_task_id=external_task_id,
            human_effort_minutes=human_effort_minutes,
            allow_mcp=bool(allow_mcp),
            allow_remote=allow_remote,
            parent_task_id=parent_task_id,
            reuse_worktree_from=reuse_worktree_from,
            extra_instructions=list(extra_instructions or []),
        )

        artifacts = self._write_spec_artifacts(spec)
        self.store.create_task(
            spec,
            status=TaskStatus.QUEUED,
            provider=resolved_model.provider,
            billing_mode=resolved_model.billing_mode,
        )
        self._publish({"kind": "task_updated", "task_id": spec.task_id, "status": TaskStatus.QUEUED.value})
        self._wakeup.set()

        return {
            "task_id": spec.task_id,
            "project_name": resolved_project,
            "external_project_id": spec.external_project_id,
            "external_task_id": spec.external_task_id,
            "parent_task_id": spec.parent_task_id,
            "parent_agent_id": spec.parent_agent_id,
            "status": TaskStatus.QUEUED.value,
            "model": resolved_model.name,
            "provider": resolved_model.provider,
            "billing_mode": resolved_model.billing_mode,
            "repo_path": repo_root,
            "artifacts": artifacts,
            "created_at": spec.created_at,
        }

    async def send_instruction(
        self,
        *,
        task_id: str,
        instruction: str,
        model: str | None = None,
        additional_acceptance_criteria: list[str] | None = None,
        timeout_seconds: int | None = None,
        external_task_id: str | None = None,
    ) -> dict[str, Any]:
        parent = self.store.get_task(task_id)
        if parent is None:
            raise ValueError(f"Task '{task_id}' not found.")
        parent_spec = TaskSpec.from_dict(parent["spec"])
        parent_status = TaskStatus(parent["status"])

        if parent_status in ACTIVE_STATUSES:
            # A follow-up shares the parent's worktree, so the two must never run side by side.
            raise ValueError(
                f"TASK_ACTIVE: Task '{task_id}' is still {parent_status.value}. "
                "Wait for it to finish (overtone wait) or cancel it before send_instruction."
            )
        reuse_from = task_id if (parent_spec.use_worktree and parent.get("worktree_path")) else None

        combined_acceptance = list(parent_spec.acceptance_criteria)
        if additional_acceptance_criteria:
            combined_acceptance.extend(additional_acceptance_criteria)

        extra = list(parent_spec.extra_instructions)
        extra.append(instruction.strip())

        follow_up = await self.submit_task(
            title=f"Follow-up ({task_id}): {instruction.strip()[:60]}",
            project_name=parent_spec.project_name,
            purpose=f"追加指示（親タスク {task_id} からの継続）: {instruction.strip()}",
            background=(
                f"親タスク `{task_id}` (status={parent['status']}, branch={parent.get('branch_name')}) に対する追加・修正指示です。\n"
                f"元の目的: {parent_spec.purpose}\n"
                f"{parent_spec.background}"
            ).strip(),
            scope=parent_spec.scope,
            prohibitions=parent_spec.prohibitions,
            acceptance_criteria=combined_acceptance,
            test_requirements=parent_spec.test_requirements,
            expected_deliverables=parent_spec.expected_deliverables,
            model=model or upgrade_stored_model_name(parent_spec.model),
            repo_path=parent_spec.repo_path,
            base_ref=parent.get("branch_name") or parent_spec.base_ref,
            read_only=parent_spec.read_only,
            use_worktree=parent_spec.use_worktree,
            effort=parent_spec.effort,
            timeout_seconds=timeout_seconds or parent_spec.timeout_seconds,
            max_retries=parent_spec.max_retries,
            parent_agent_id=parent_spec.parent_agent_id,
            external_project_id=parent_spec.external_project_id,
            external_task_id=external_task_id or parent_spec.external_task_id,
            parent_task_id=task_id,
            reuse_worktree_from=reuse_from,
            extra_instructions=extra,
            allow_mcp=parent_spec.allow_mcp,
            allow_remote=parent_spec.allow_remote,
        )
        self.store.add_event(
            task_id,
            "instruction_submitted",
            f"Follow-up task {follow_up['task_id']} created.",
            {"follow_up_task_id": follow_up["task_id"]},
        )
        return follow_up

    # ---------- interactive artifacts ----------

    def _with_artifact_urls(self, artifact: dict[str, Any]) -> dict[str, Any]:
        path = f"/artifacts/{artifact['artifact_id']}"
        artifact["url"] = self.config.server.public_url.rstrip("/") + path
        artifact["local_url"] = self.config.server.local_base_url + path
        for response in artifact.get("responses", []):
            for attachment in response["attachments"]:
                attachment["url"] = f"/api{path}/files/{quote(attachment['filename'])}"
        for upload in artifact.get("files", []):
            upload["url"] = f"/api{path}/files/{quote(upload['filename'])}"
        return artifact

    def publish_artifact(
        self,
        *,
        title: str,
        content: str,
        format: str = "markdown",
        project_name: str = "",
        task_id: str | None = None,
        summary: str = "",
        requires_response: bool = False,
        interactive: bool = False,
        terminal_id: str | None = None,
    ) -> dict[str, Any]:
        """`terminal_id` None means the caller's OVERTONE_TERMINAL_ID; "" means no terminal."""
        if terminal_id is None:
            terminal_id = os.environ.get("OVERTONE_TERMINAL_ID") or None
        artifact = self.store.create_artifact(
            title=title,
            content=content,
            format=format,
            project_name=project_name,
            task_id=task_id,
            summary=summary,
            requires_response=requires_response,
            interactive=interactive,
            terminal_id=terminal_id,
        )
        self._publish({"kind": "artifact_updated", "artifact_id": artifact["artifact_id"]})
        return self._with_artifact_urls(artifact)

    def get_artifact(self, artifact_id: str) -> dict[str, Any]:
        return self._with_artifact_urls(self.store.get_artifact(artifact_id))

    def list_artifacts(
        self,
        *,
        project: str | None = None,
        pending_only: bool = False,
        limit: int = 100,
        terminal_id: str | None = None,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        items = self.store.list_artifacts(
            project=project,
            pending_only=pending_only,
            limit=limit,
            terminal_id=terminal_id,
            include_archived=include_archived,
        )
        return [self._with_artifact_urls(item) for item in items]

    def set_artifact_archived(self, artifact_id: str, archived: bool) -> dict[str, Any]:
        artifact = self.store.set_artifact_archived(artifact_id, archived)
        self._publish({"kind": "artifact_updated", "artifact_id": artifact_id})
        return self._with_artifact_urls(artifact)

    def add_artifact_response(
        self,
        artifact_id: str,
        *,
        decision: str | None = None,
        comment: str = "",
        attachments: list[dict[str, Any]] | None = None,
        payload: Any = None,
    ) -> dict[str, Any]:
        """`attachments`: [{"filename", "content_type", "data_base64"}]. Returns the updated artifact."""
        if attachments is not None and not isinstance(attachments, list):
            raise ValueError("INVALID_RESPONSE: 'attachments' must be a list.")
        if len(attachments or []) > MAX_ATTACHMENTS_PER_RESPONSE:
            raise ValueError(f"ATTACHMENT_TOO_LARGE: at most {MAX_ATTACHMENTS_PER_RESPONSE} attachments.")
        files: list[tuple[str, str, bytes]] = []
        for item in attachments or []:
            files.append(self._decode_upload(item))
        self.store.add_artifact_response(
            artifact_id, decision=decision, comment=comment, attachments=files, payload=payload
        )
        self._publish({"kind": "artifact_updated", "artifact_id": artifact_id})
        return self.get_artifact(artifact_id)

    @staticmethod
    def _decode_upload(item: Any) -> tuple[str, str, bytes]:
        """(original_name, content_type, data) from {"filename", "content_type", "data_base64"}."""
        if not isinstance(item, dict) or not isinstance(item.get("data_base64"), str):
            raise ValueError("INVALID_RESPONSE: each attachment needs a 'data_base64' string.")
        encoded = item["data_base64"]
        # Reject before decoding so an oversized payload is never materialised twice.
        if len(encoded) > (MAX_ATTACHMENT_BYTES + 2) // 3 * 4:
            raise ValueError(f"ATTACHMENT_TOO_LARGE: each file must be at most {MAX_ATTACHMENT_BYTES} bytes.")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("INVALID_RESPONSE: 'data_base64' is not valid base64.") from exc
        return str(item.get("filename") or "attachment"), str(item.get("content_type") or ""), data

    def upload_artifact_file(
        self, artifact_id: str, *, data_base64: str, filename: str = "", content_type: str = ""
    ) -> dict[str, Any]:
        name, ctype, data = self._decode_upload(
            {"filename": filename, "content_type": content_type, "data_base64": data_base64}
        )
        record = self.store.save_artifact_file(artifact_id, name, ctype, data)
        record["url"] = f"/api/artifacts/{artifact_id}/files/{quote(record['filename'])}"
        self._publish({"kind": "artifact_updated", "artifact_id": artifact_id})
        return record

    def resolve_artifact_file(self, artifact_id: str, filename: str) -> Path:
        return self.store.resolve_artifact_file(artifact_id, filename)

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found.")

        status = TaskStatus(task["status"])
        if status in TERMINAL_STATUSES:
            return {
                "task_id": task_id,
                "status": status.value,
                "cancelled": False,
                "message": f"Task is already in terminal status '{status.value}'.",
            }

        if status in (TaskStatus.QUEUED, TaskStatus.RATE_LIMITED):
            now = utc_now_iso()
            result = TaskResult(
                task_id=task_id,
                status=TaskStatus.CANCELLED.value,
                model_requested=task["model_requested"],
                provider=task.get("provider") or "",
                billing_mode=task.get("billing_mode") or "",
                project_name=task.get("project_name") or "",
                external_project_id=task.get("external_project_id"),
                external_task_id=task.get("external_task_id"),
                error_code="CANCELLED",
                error_message="Task cancelled while waiting.",
                finished_at=now,
            )
            self._write_result_artifacts(result)
            self.store.save_result(result)
            self.store.add_event(task_id, "status_change", "Cancelled while queued/waiting/rate_limited.")
            self._publish({"kind": "task_updated", "task_id": task_id, "status": TaskStatus.CANCELLED.value})
            self._wakeup.set()
            return {"task_id": task_id, "status": TaskStatus.CANCELLED.value, "cancelled": True}

        cancel_ev = self._cancel_events.get(task_id)
        worker = self._running_tasks.get(task_id)
        if cancel_ev is not None and worker is not None and not worker.done():
            cancel_ev.set()
            self.store.add_event(task_id, "status_change", "Cancellation signal sent to running worker.")
            return {
                "task_id": task_id,
                "status": status.value,
                "cancelled": True,
                "message": "Cancellation signal delivered to running worker.",
            }

        # Orphaned running/preparing task whose worker already died or is missing: finalize directly.
        now = utc_now_iso()
        result = TaskResult(
            task_id=task_id,
            status=TaskStatus.CANCELLED.value,
            model_requested=task["model_requested"],
            provider=task.get("provider") or "",
            auth_method=task.get("auth_method") or "",
            billing_mode=task.get("billing_mode") or "",
            project_name=task.get("project_name") or "",
            external_project_id=task.get("external_project_id"),
            external_task_id=task.get("external_task_id"),
            error_code="CANCELLED",
            error_message="Task cancelled (no active worker found; finalized directly).",
            started_at=task.get("started_at"),
            finished_at=now,
        )
        self._write_result_artifacts(result)
        self.store.save_result(result)
        self.store.add_event(task_id, "status_change", "Cancelled orphaned task directly.")
        self._publish({"kind": "task_updated", "task_id": task_id, "status": TaskStatus.CANCELLED.value})
        self._wakeup.set()
        return {
            "task_id": task_id,
            "status": TaskStatus.CANCELLED.value,
            "cancelled": True,
            "message": "Orphaned task had no active worker and was finalized as cancelled.",
        }

    async def resume_task(self, task_id: str) -> dict[str, Any]:
        """Resume a rate-limited / waiting task back to the queue without switching billing mode."""
        task = self.store.get_task(task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found.")
        status = TaskStatus(task["status"])
        if status not in (TaskStatus.RATE_LIMITED, TaskStatus.USAGE_LIMIT_STOPPED):
            raise ValueError(f"Task '{task_id}' is in status '{status.value}', not rate_limited.")

        self._validate_model_policy(task["model_requested"])
        self.store.update_task(
            task_id,
            status=TaskStatus.QUEUED,
            error_code=None,
            error_message=None,
            rate_limit_reset_at=None,
            finished_at=None,
        )
        self.store.add_event(task_id, "status_change", "Resumed from rate_limited back to queued.")
        self._publish({"kind": "task_updated", "task_id": task_id, "status": TaskStatus.QUEUED.value})
        self._wakeup.set()
        return {"task_id": task_id, "status": TaskStatus.QUEUED.value, "resumed": True}

    async def retry_task(self, task_id: str, *, force: bool = False) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found.")

        status = TaskStatus(task["status"])
        if status in (TaskStatus.QUEUED, TaskStatus.PREPARING, TaskStatus.RUNNING):
            raise ValueError(f"Task '{task_id}' is currently active ({status.value}) and cannot be retried.")
        if status == TaskStatus.COMPLETED:
            raise ValueError(f"Task '{task_id}' already completed. Use send_instruction for follow-up work.")

        if status in (TaskStatus.USAGE_LIMIT_STOPPED, TaskStatus.RATE_LIMITED) and not force:
            raise ValueError(
                "USAGE_LIMIT_REACHED: Refusing blind retry while rate/usage limited. "
                "Wait for reset_at, call resume_task, or pass force=true with explicit approval."
            )
        if status == TaskStatus.BILLING_REJECTED and not force:
            raise ValueError(
                "BILLING_POLICY_VIOLATION: Task was rejected by billing policy. "
                "Update configuration explicitly before retrying."
            )

        self._validate_model_policy(task["model_requested"])

        self.store.update_task(
            task_id,
            status=TaskStatus.QUEUED,
            error_code=None,
            error_message=None,
            rate_limit_reset_at=None,
            started_at=None,
            finished_at=None,
            retry_count=0,
        )
        self.store.add_event(task_id, "status_change", f"Task re-queued manually (force={force}).")
        self._publish({"kind": "task_updated", "task_id": task_id, "status": TaskStatus.QUEUED.value})
        self._wakeup.set()
        return {
            "task_id": task_id,
            "status": TaskStatus.QUEUED.value,
            "model": task["model_requested"],
            "retried": True,
        }

    def list_tasks(
        self,
        *,
        status: str | None = None,
        model: str | None = None,
        project: str | None = None,
        external_task_id: str | None = None,
        external_project_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        rows = self.store.list_tasks(
            status=status,
            model=model,
            project=project,
            external_task_id=external_task_id,
            external_project_id=external_project_id,
            limit=limit,
        )
        return [
            {
                "task_id": r["task_id"],
                "agent_id": r["task_id"],
                "parent_agent_id": r.get("parent_agent_id") or "neon",
                "parent_task_id": r["parent_task_id"],
                "project_name": r.get("project_name") or "",
                "external_project_id": r.get("external_project_id"),
                "external_task_id": r["external_task_id"],
                "title": r["title"],
                "status": r["status"],
                "model_requested": r["model_requested"],
                "model_used": r["model_used"],
                "provider": r["provider"],
                "auth_method": r["auth_method"],
                "billing_mode": r["billing_mode"],
                "repo_path": r["repo_path"],
                "worktree_path": r["worktree_path"],
                "branch_name": r["branch_name"],
                "latest_activity": r.get("latest_activity"),
                "rate_limit_reset_at": r.get("rate_limit_reset_at"),
                "error_code": r["error_code"],
                "error_message": r["error_message"],
                "tokens": {
                    "input_tokens": r.get("ledger_input_tokens", 0),
                    "output_tokens": r.get("ledger_output_tokens", 0),
                    "thinking_tokens": r.get("ledger_thinking_tokens", 0),
                    "cache_read_tokens": r.get("ledger_cache_read_tokens", 0),
                    "cache_creation_tokens": r.get("ledger_cache_creation_tokens", 0),
                    "total_tokens": r.get("ledger_total_tokens", 0),
                    "estimated_api_equivalent_usd": r.get("ledger_est_cost_usd"),
                },
                "created_at": r["created_at"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def get_task_status(self, task_id: str) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found.")
        events = self.store.get_events(task_id, limit=200)
        return {
            "task_id": task["task_id"],
            "agent_id": task["task_id"],
            "parent_agent_id": task.get("parent_agent_id") or "neon",
            "parent_task_id": task["parent_task_id"],
            "project_name": task.get("project_name") or "",
            "external_project_id": task.get("external_project_id"),
            "external_task_id": task["external_task_id"],
            "title": task["title"],
            "status": task["status"],
            "model_requested": task["model_requested"],
            "model_used": task["model_used"],
            "provider": task["provider"],
            "auth_method": task["auth_method"],
            "billing_mode": task["billing_mode"],
            "repo_path": task["repo_path"],
            "worktree_path": task["worktree_path"],
            "branch_name": task["branch_name"],
            "base_commit": task["base_commit"],
            "head_commit": task["head_commit"],
            "retry_count": task["retry_count"],
            "max_retries": task["max_retries"],
            "timeout_seconds": task["timeout_seconds"],
            "latest_activity": task.get("latest_activity"),
            "rate_limit_reset_at": task.get("rate_limit_reset_at"),
            "error_code": task["error_code"],
            "error_message": task["error_message"],
            "created_at": task["created_at"],
            "started_at": task["started_at"],
            "finished_at": task["finished_at"],
            "updated_at": task["updated_at"],
            "spec": task["spec"],
            "result": task["result"],
            "token_progression": self.store.get_token_progression(task_id),
            "events": events,
            "tool_calls": [e for e in events if e["event_type"] in ("tool_use", "tool_result")],
            "commands": [e for e in events if e.get("command")],
        }

    def get_result(self, task_id: str) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found.")
        if task.get("result"):
            return task["result"]
        return {
            "task_id": task_id,
            "status": task["status"],
            "ready": False,
            "message": f"Task is currently '{task['status']}' and has not produced a final result yet.",
            "worktree_path": task.get("worktree_path"),
            "branch_name": task.get("branch_name"),
            "rate_limit_reset_at": task.get("rate_limit_reset_at"),
            "error_code": task.get("error_code"),
            "error_message": task.get("error_message"),
        }

    async def get_agent_diff(self, task_id: str) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found.")
        wt = task.get("worktree_path")
        base = task.get("base_commit")
        if wt:
            diff = await get_worktree_diff(wt, base)
            return {"task_id": task_id, "worktree_path": wt, "base_commit": base, "diff": diff, "available": True}
        spec_dict = task.get("spec") or {}
        if not spec_dict.get("read_only") and task.get("repo_path"):
            try:
                repo_root = await resolve_repo_root(task["repo_path"])
                diff = await get_worktree_diff(repo_root, None)
                return {
                    "task_id": task_id,
                    "worktree_path": str(repo_root),
                    "base_commit": None,
                    "diff": diff,
                    "available": True,
                }
            except GitWorktreeError:
                pass
        return {"task_id": task_id, "diff": "", "available": False}

    def get_agent_log(self, task_id: str, *, max_bytes: int = 200_000) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        if task is None:
            raise ValueError(f"Task '{task_id}' not found.")
        log_path = self.config.tasks_dir / task_id / "execution.log"
        if not log_path.exists():
            return {"task_id": task_id, "log": "", "available": False}
        text = log_path.read_text(encoding="utf-8", errors="replace")
        if len(text) > max_bytes:
            text = text[-max_bytes:]
        return {"task_id": task_id, "log": redact_secrets(text), "available": True}

    async def list_models(self, *, check_auth: bool = True, refresh: bool = False) -> dict[str, Any]:
        """The catalog with each model's availability.

        With check_auth=False nothing is verified, so `available` only reflects the ON/OFF state and billing policy.
        """
        if refresh:
            self._invalidate_live_caches()
        models = self.effective_models()

        async def _auth_status(model: ModelConfig) -> dict[str, Any] | None:
            if not check_auth or self.registry.get(model.provider) is None:
                return None
            return self._auth_info(await self._verify_model_auth(model))

        statuses = await asyncio.gather(*(_auth_status(m) for m in models))
        items = [self._model_entry(model, auth_info) for model, auth_info in zip(models, statuses)]

        return {
            "models": items,
            "available_models": [item["name"] for item in items if item["available"]],
            "max_concurrency": self.max_concurrency,
            "max_concurrency_per_project": self.config.max_concurrency_per_project,
            "max_concurrency_limit": self.config.max_concurrency_limit,
            "billing_policy": {
                "prefer_subscription": self.config.billing.prefer_subscription,
                "allow_paid_api": self.config.billing.allow_paid_api,
                "allow_auto_fallback_to_paid": self.config.billing.allow_auto_fallback_to_paid,
                "stop_on_usage_limit": self.config.billing.stop_on_usage_limit,
                "wait_and_resume_on_rate_limit": self.config.billing.wait_and_resume_on_rate_limit,
                "extra_usage_check_url": self.config.billing.extra_usage_check_url,
            },
        }

    async def _collect_agy_usage(self) -> dict[str, Any]:
        if not self.config.telemetry.collect_agy_usage:
            return {"available": False, "groups": [], "reason": "agy usage collection is disabled in configuration."}
        return await self.agy_collector.collect()

    async def _claude_quota_snapshot(self, account: str | None = None) -> dict[str, Any] | None:
        """The account's stored snapshot. None until one is observed: another account's is never substituted."""
        snapshot = self.store.get_provider_quota("claude", account=account)
        # Logs do not name their account, so they are only trusted while nothing has been stored for any account.
        if snapshot is None and not self._claude_quota_seeded and not self.store.has_provider_quota("claude"):
            self._claude_quota_seeded = True
            seeded = await asyncio.to_thread(find_claude_quota_in_logs, self.config.tasks_dir)
            if seeded:
                self.store.save_provider_quota("claude", seeded, account=account)
            snapshot = self.store.get_provider_quota("claude", account=account)
        return snapshot

    def _codex_logs_since(self, account: str | None) -> str:
        """Session logs do not name their account. Those older than this time may be another account's.

        Empty (no limit) as long as only one account has ever been seen.
        """
        account = account or ""
        try:
            current = json.loads(self.store.get_runtime_setting(_CODEX_ACCOUNT_SETTING) or "{}")
        except json.JSONDecodeError:
            current = {}
        if current.get("account") != account:
            is_first = not current and self.store.get_quota_accounts("codex") <= {account}
            current = {"account": account, "since": "" if is_first else utc_now_iso()}
            self.store.set_runtime_setting(_CODEX_ACCOUNT_SETTING, json.dumps(current))
        return str(current.get("since") or "")

    def _codex_quota_snapshot(self, observed: dict[str, Any] | None, account: str | None) -> dict[str, Any] | None:
        """The account's latest snapshot, after storing `observed` if it belongs to that account."""
        since = self._codex_logs_since(account)
        if observed:
            from_logs = observed.get("source") == "codex_session_log"
            if not from_logs or (parse_utc_iso(observed.get("collected_at")) or "") >= since:
                self.store.save_provider_quota("codex", observed, account=account)
        return self.store.get_provider_quota("codex", account=account)

    async def _seed_quota_history(self, provider: str, account: str | None) -> None:
        """Once per process, backfill an empty Claude/Codex history from local logs (no CLI is run)."""
        if provider not in ("claude", "codex"):
            return
        async with self._quota_history_seed_lock:
            if provider in self._quota_history_seeded:
                return
            self._quota_history_seeded.add(provider)
            # With another account on record, the logs cannot be attributed to this one.
            if self.store.has_quota_history(provider) or self.store.get_quota_accounts(provider) - {account or ""}:
                return

            def seed() -> None:
                if provider == "claude":
                    snapshots = collect_claude_quota_history_in_logs(self.config.tasks_dir)
                else:
                    since = self._codex_logs_since(account)
                    snapshots = [s for s in self.codex_collector.collect_history() if s["collected_at"] >= since]
                self.store.record_quota_history_batch(provider, snapshots, account=account)

            await asyncio.to_thread(seed)

    async def _record_quota_history(
        self, provider: str, snapshot: dict[str, Any] | None, *, account: str | None = None
    ) -> None:
        try:
            await self._seed_quota_history(provider, account)
            if snapshot:
                self.store.record_quota_history(provider, snapshot, account=account)
        except Exception:  # history is display-only and must never fail a task or a page
            logger.warning("Could not record %s quota history", provider, exc_info=True)

    async def _quota_accounts(
        self, live: dict[str, dict[str, Any] | None], *, claude_email: str | None = None
    ) -> dict[str, str | None]:
        """The account of each provider, where `live` holds the snapshots just read from the provider CLIs.

        Accounts are cached for longer than snapshots, so after a login change a new snapshot could be credited to the
        previous account. Each new snapshot therefore gets a fresh lookup, and keeps that account while it is cached.
        """
        async with self._snapshot_accounts_lock:
            seen = self._snapshot_accounts
            fresh = {
                provider: snapshot
                for provider, snapshot in live.items()
                if snapshot is not None and (provider not in seen or seen[provider][0] is not snapshot)
            }
            if fresh:
                self.account_collector.invalidate()
            accounts = dict(await self.account_collector.collect(claude_email=claude_email))
            for provider, snapshot in live.items():
                if provider in fresh:
                    seen[provider] = (snapshot, accounts[provider])
                elif snapshot is not None and provider in seen:
                    accounts[provider] = seen[provider][1]
            return accounts

    async def _collect_quota_snapshots(
        self, agy_usage: dict[str, Any], *, claude_email: str | None = None
    ) -> tuple[dict[str, dict[str, Any] | None], dict[str, str | None]]:
        """Latest snapshot of each provider's current account, also appended to the quota history, and the accounts."""
        agy_available = bool(agy_usage.get("available"))
        codex = await self.codex_collector.collect()
        accounts = await self._quota_accounts(
            {"antigravity": agy_usage if agy_available else None, "codex": codex}, claude_email=claude_email
        )
        agy_snapshot = None
        if agy_available:
            agy_snapshot = {
                "groups": agy_usage.get("groups") or [],
                "collected_at": agy_usage.get("collected_at"),
                "source": "agy_usage_cli",
            }
        snapshots = {
            "antigravity": agy_snapshot,
            "claude": await self._claude_quota_snapshot(accounts["claude"]),
            "codex": self._codex_quota_snapshot(codex, accounts["codex"]),
        }
        for provider, snapshot in snapshots.items():
            # build_provider_quota() drops the values of windows that have already reset.
            await self._record_quota_history(
                provider, build_provider_quota(provider, snapshot), account=accounts[provider]
            )
        return snapshots, accounts

    async def _collect_provider_quotas(
        self, agy_usage: dict[str, Any], *, claude_email: str | None = None
    ) -> dict[str, Any]:
        snapshots, accounts = await self._collect_quota_snapshots(agy_usage, claude_email=claude_email)
        reasons = {
            "antigravity": agy_usage.get("reason"),
            "claude": "No Claude rate_limit_event observed yet; it is recorded when a Claude task runs.",
            "codex": "No rate_limits found in local Codex session logs.",
        }
        if accounts["claude"]:
            reasons["claude"] = (
                f"No Claude quota observed yet for {accounts['claude']}; "
                "it is recorded when a Claude task runs with this account."
            )
        if accounts["codex"]:
            reasons["codex"] = f"No Codex rate limits observed yet for {accounts['codex']}."
        return {
            provider: build_provider_quota(
                provider, snapshot, reason=reasons[provider], account=accounts[provider]
            )
            for provider, snapshot in snapshots.items()
        }

    async def get_quota_history(self) -> dict[str, Any]:
        """Current quota buckets of the logged-in accounts, each with its observed points in the current window."""
        snapshots, accounts = await self._collect_quota_snapshots(await self._collect_agy_usage())
        history = self.store.get_quota_history(days=14, accounts=accounts)
        now = datetime.now(timezone.utc)
        series: list[dict[str, Any]] = []
        for provider, snapshot in snapshots.items():
            quota = build_provider_quota(provider, snapshot, now=now)
            for group in quota["groups"]:
                for bucket in group.get("buckets") or []:
                    bucket_id = str(bucket.get("id") or bucket.get("name") or "")
                    window = str(bucket.get("window") or "")
                    kind, seconds = classify_quota_window(window, bucket_id)
                    reset_time = parse_utc_iso(bucket.get("reset_time"))
                    window_start = None
                    if reset_time and seconds:
                        window_start = (datetime.fromisoformat(reset_time) - timedelta(seconds=seconds)).isoformat()
                    series.append(
                        {
                            "provider": provider,
                            "label": PROVIDER_LABELS[provider],
                            "group_name": group.get("name") or "",
                            "bucket_id": bucket_id,
                            "bucket_name": bucket.get("name") or bucket_id,
                            "window": window,
                            "window_kind": kind,
                            "window_seconds": seconds,
                            "window_start": window_start,
                            "reset_time": reset_time,
                            "current_remaining": bucket.get("remaining_fraction"),
                            "points": _current_window_points(
                                history.get((provider, bucket_id), []), reset_time, window_start, seconds, now
                            ),
                        }
                    )
        return {
            "generated_at": now.isoformat(),
            "sample_interval_seconds": self.config.telemetry.quota_sample_interval_seconds,
            "series": series,
        }

    async def _quota_sampler_loop(self) -> None:
        interval = self.config.telemetry.quota_sample_interval_seconds
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await self._sample_quota_history()
            except Exception as exc:
                logger.warning("Quota sampling failed: %s", redact_secrets(str(exc)))

    async def _sample_quota_history(self) -> None:
        """Record current quotas. Skips `agy usage` when something else ran it lately."""
        max_age = self.config.telemetry.quota_sample_interval_seconds / 2
        agy_usage = self.agy_collector.cached_within(max_age) or await self._collect_agy_usage()
        await self._collect_quota_snapshots(agy_usage)

    async def _check_cli_auth(self, provider: str, adapter_name: str) -> dict[str, Any]:
        """Run one adapter's local auth status check and shape it as ProviderAuth."""
        result: dict[str, Any] = {
            "provider": provider,
            "label": PROVIDER_LABELS[provider],
            "ok": False,
            "auth_method": "disabled",
            "billing_mode": "subscription",
            "reason": f"No enabled {PROVIDER_LABELS[provider]} CLI model in configuration.",
            "details": {},
        }
        models = self._enabled_models(adapter_name)
        if not models or self.registry.get(adapter_name) is None:
            return result
        for model in models:
            check = await self._verify_model_auth(model)
            # A model missing from the plan says nothing about the login, so ask about the next one.
            if check.auth_method != "plan_unavailable":
                break
        result.update(
            ok=check.ok,
            auth_method=check.auth_method,
            billing_mode=check.billing_mode,
            reason=check.reason,
            details=check.details,
        )
        return result

    async def _antigravity_auth(self, agy_usage: dict[str, Any]) -> dict[str, Any]:
        """Without an enabled agy model no login is needed, so only what `agy usage` revealed is reported."""
        if self._enabled_models("agy_cli") and self.registry.get("agy_cli") is not None:
            return await self._check_cli_auth("antigravity", "agy_cli")
        ok = bool(agy_usage.get("available") and agy_usage.get("groups"))
        if ok:
            auth_method, reason = "agy_cli", "Verified: 'agy usage --json' returned account quota."
        elif not self.config.telemetry.collect_agy_usage:
            auth_method, reason = "disabled", str(agy_usage.get("reason"))
        else:
            auth_method = "unverified"
            reason = str(agy_usage.get("reason") or "'agy usage --json' returned no quota groups.")
        return {
            "provider": "antigravity",
            "label": PROVIDER_LABELS["antigravity"],
            "ok": ok,
            "auth_method": auth_method,
            "billing_mode": "subscription",
            "reason": reason,
            "details": {},
        }

    async def get_usage(self, *, include_live_auth: bool = True, refresh: bool = False) -> dict[str, Any]:
        if refresh:
            self._invalidate_live_caches()
        summary = self.store.get_usage_summary()
        periods = self.store.get_period_tokens()
        provider_auth: dict[str, Any] | None = None
        live_auth: dict[str, Any] | None = None
        agy_usage = await self._collect_agy_usage()
        if include_live_auth:
            agy_auth, claude_auth, codex_auth = await asyncio.gather(
                self._antigravity_auth(agy_usage),
                self._check_cli_auth("claude", "claude_code"),
                self._check_cli_auth("codex", "codex_cli"),
            )
            provider_auth = {
                "antigravity": agy_auth,
                "claude": claude_auth,
                "codex": codex_auth,
            }
            # Legacy field: null when no Claude CLI model is enabled.
            if claude_auth["auth_method"] != "disabled":
                live_auth = {
                    key: claude_auth[key] for key in ("ok", "auth_method", "billing_mode", "reason", "details")
                }

        claude_details = ((provider_auth or {}).get("claude") or {}).get("details") or {}
        provider_quotas = await self._collect_provider_quotas(agy_usage, claude_email=claude_details.get("email"))
        for name, entry in (provider_auth or {}).items():
            entry["account"] = provider_quotas[name]["account"]

        return {
            "usage_summary": summary,
            "periods": periods,
            "active_tasks": self.store.count_active_tasks(),
            "max_concurrency": self.max_concurrency,
            "max_concurrency_per_project": self.config.max_concurrency_per_project,
            "billing_policy": {
                "prefer_subscription": self.config.billing.prefer_subscription,
                "allow_paid_api": self.config.billing.allow_paid_api,
                "allow_auto_fallback_to_paid": self.config.billing.allow_auto_fallback_to_paid,
                "wait_and_resume_on_rate_limit": self.config.billing.wait_and_resume_on_rate_limit,
            },
            "claude_subscription_auth": live_auth,
            "antigravity_orchestrator_usage": agy_usage,
            "provider_auth": provider_auth,
            "provider_quotas": provider_quotas,
        }

    async def get_overview(self, *, include_live_auth: bool = True, refresh: bool = False) -> dict[str, Any]:
        usage = await self.get_usage(include_live_auth=include_live_auth, refresh=refresh)
        counts = usage["usage_summary"]["task_counts_by_status"]
        running = counts.get("running", 0) + counts.get("preparing", 0)
        queued = counts.get("queued", 0)
        rate_limited = counts.get("rate_limited", 0) + counts.get("usage_limit_stopped", 0)
        completed = counts.get("completed", 0)
        failed = counts.get("failed", 0) + counts.get("timeout", 0) + counts.get("auth_rejected", 0) + counts.get("billing_rejected", 0) + counts.get(LEGACY_DEPENDENCY_FAILED, 0)
        cancelled = counts.get("cancelled", 0)

        warnings: list[dict[str, str]] = []
        auth = usage.get("claude_subscription_auth")
        provider_auth = usage.get("provider_auth")
        checked = ["claude", "codex"]
        if self._enabled_models("agy_cli"):
            checked.append("antigravity")
        for name in checked:
            check = (provider_auth or {}).get(name)
            # "disabled" means the provider has no enabled model, which is not a fault.
            if check and not check["ok"] and check["auth_method"] != "disabled":
                message = check["reason"] or f"{check['label']} auth check failed"
                warnings.append({"level": "error", "code": "AUTH_REJECTED", "message": message})
        if rate_limited > 0:
            warnings.append(
                {
                    "level": "warning",
                    "code": "RATE_LIMITED",
                    "message": f"{rate_limited} task(s) are paused due to subscription usage/rate limits (paid API fallback is disabled).",
                }
            )
        if self.config.billing.allow_paid_api:
            warnings.append(
                {
                    "level": "info",
                    "code": "PAID_API_ENABLED",
                    "message": "Paid API execution is explicitly enabled in config.",
                }
            )

        return {
            "agents": {
                "running": running,
                "max_concurrency": self.max_concurrency,
                "max_concurrency_limit": self.config.max_concurrency_limit,
                "max_concurrency_per_project": self.config.max_concurrency_per_project,
                "queued": queued,
                "rate_limited": rate_limited,
                "completed": completed,
                "failed": failed,
                "cancelled": cancelled,
                "counts_by_status": counts,
            },
            "periods": usage["periods"],
            "by_model": self.store.query_usage_analytics(group_by="model"),
            "by_project": self.store.query_usage_analytics(group_by="project"),
            "claude_subscription_auth": auth,
            "antigravity_orchestrator_usage": usage["antigravity_orchestrator_usage"],
            "provider_auth": provider_auth,
            "provider_quotas": usage["provider_quotas"],
            "billing_policy": usage["billing_policy"],
            "warnings": warnings,
            "telemetry_policy": {
                "passive_only": self.config.telemetry.passive_only,
                "ai_summary_enabled": self.config.telemetry.ai_summary_enabled,
            },
        }

    async def get_cost_analytics(self) -> dict[str, Any]:
        """Strictly separate subscription fixed fees, PAYG actuals, estimated API equivalents, and untracked extra billing."""
        periods = self.store.get_period_tokens()
        all_time = periods.get("all_time", {})
        month = periods.get("month", {})
        by_project = self.store.query_usage_analytics(group_by="project")
        by_model = self.store.query_usage_analytics(group_by="model")
        models_info = await self.list_models(check_auth=True)
        agy_usage = await self._collect_agy_usage()
        provider_quotas = await self._collect_provider_quotas(agy_usage)
        claude_observed = provider_quotas["claude"]["available"]

        return {
            "subscription_fixed_monthly_usd": self.config.billing.subscription_fixed_monthly_usd,
            "api_payg_actual_usd": {
                "month": round(float(month.get("actual_api_payg_usd") or 0.0), 6),
                "all_time": round(float(all_time.get("actual_api_payg_usd") or 0.0), 6),
            },
            "estimated_api_equivalent_usd": {
                "today": round(float(periods.get("today", {}).get("estimated_api_equivalent_usd") or 0.0), 6),
                "week": round(float(periods.get("week", {}).get("estimated_api_equivalent_usd") or 0.0), 6),
                "month": round(float(month.get("estimated_api_equivalent_usd") or 0.0), 6),
                "all_time": round(float(all_time.get("estimated_api_equivalent_usd") or 0.0), 6),
                "note": "公開API単価テーブルに基づく参考換算値です。サブスクリプション枠内の実行では実請求額ではありません。",
            },
            "actual_extra_billing_usd": {
                "status": "untracked",
                "value": None,
                "note": "プロバイダの公式非対話CLIから実追加請求額は取得できないため推測せず未取得(untracked)として扱います。",
            },
            "plan_limits_and_resets": {
                "antigravity": agy_usage,
                "providers": provider_quotas,
                "claude_recent_limit_events": self.store.get_recent_provider_limits(limit=10),
                "claude_plan_quota": {
                    "status": "observed" if claude_observed else "untracked_until_limit_event",
                    "note": "Claudeサブスク残量は、タスク実行時の stream-json rate_limit_event を受動的に記録した直近の値です。未観測の間は未取得です。",
                },
            },
            "auth_and_models": models_info["models"],
            "billing_policy": models_info["billing_policy"],
            "by_project": by_project,
            "by_model": by_model,
        }

    def export_usage_csv(self) -> str:
        rows = self.store.export_usage_ledger_rows()
        buf = io.StringIO()
        fieldnames = [
            "task_id",
            "title",
            "project_name",
            "external_project_id",
            "external_task_id",
            "parent_agent_id",
            "provider",
            "model_used",
            "auth_method",
            "billing_mode",
            "input_tokens",
            "output_tokens",
            "thinking_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "total_tokens",
            "estimated_api_equivalent_usd",
            "actual_api_payg_usd",
            "duration_ms",
            "num_turns",
            "human_effort_minutes",
            "branch_name",
            "status",
            "recorded_at",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
        return buf.getvalue()

    async def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._schedule_tick()
            except Exception as exc:  # pragma: no cover
                logger.exception("Scheduler tick error: %s", redact_secrets(str(exc)))
            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=self.config.poll_interval_seconds)
            except asyncio.TimeoutError:
                pass

    async def _schedule_tick(self) -> None:
        # The limit may have been changed by a daemon that does not own the scheduler.
        self._sync_concurrency_limit()
        pending_rows = self.store.list_schedulable_tasks()
        now_utc = datetime.now(timezone.utc)

        for row in pending_rows:
            task_id = row["task_id"]
            status = TaskStatus(row["status"])

            # Check rate_limited tasks with an explicit reset_at timestamp for automatic safe resumption
            if status == TaskStatus.RATE_LIMITED:
                reset_str = row.get("rate_limit_reset_at")
                if reset_str and self.config.billing.wait_and_resume_on_rate_limit:
                    try:
                        reset_dt = datetime.fromisoformat(reset_str.replace("Z", "+00:00"))
                        if now_utc >= reset_dt:
                            self.store.update_task(
                                task_id,
                                status=TaskStatus.QUEUED,
                                rate_limit_reset_at=None,
                                error_code=None,
                                error_message=None,
                            )
                            self.store.add_event(
                                task_id,
                                "status_change",
                                f"Rate limit reset time ({reset_str}) reached; resuming task automatically.",
                            )
                            self._publish({"kind": "task_updated", "task_id": task_id, "status": TaskStatus.QUEUED.value})
                            status = TaskStatus.QUEUED
                    except ValueError:
                        pass
                if status == TaskStatus.RATE_LIMITED:
                    continue

            if status == TaskStatus.QUEUED and task_id not in self._running_tasks:
                cancel_ev = asyncio.Event()
                self._cancel_events[task_id] = cancel_ev
                project_key = row.get("project_name") or Path(row["repo_path"]).name
                worker = asyncio.create_task(
                    self._run_worker(task_id, project_key, cancel_ev),
                    name=f"overtone-worker-{task_id}",
                )
                self._running_tasks[task_id] = worker
                worker.add_done_callback(lambda _fut, tid=task_id: self._cleanup_worker_ref(tid))

    def _cleanup_worker_ref(self, task_id: str) -> None:
        self._running_tasks.pop(task_id, None)
        self._cancel_events.pop(task_id, None)
        self._wakeup.set()

    async def _run_worker(self, task_id: str, project_key: str, cancel_event: asyncio.Event) -> None:
        proj_sem = self._get_project_semaphore(project_key)
        started_monotonic = time.monotonic()
        try:
            async with proj_sem:
                async with self._global_limiter:
                    await self._execute_task(task_id, cancel_event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Unhandled exception in worker for task %s", task_id)
            task_row = self.store.get_task(task_id)
            if task_row is not None and TaskStatus(task_row["status"]) not in TERMINAL_STATUSES:
                spec = TaskSpec.from_dict(task_row["spec"])
                self._finalize_early(
                    spec=spec,
                    status=TaskStatus.FAILED,
                    provider=task_row.get("provider") or "",
                    auth_method=task_row.get("auth_method") or "",
                    billing_mode=task_row.get("billing_mode") or "",
                    error_code="WORKER_EXCEPTION",
                    error_message=f"Unhandled worker error ({type(exc).__name__}): {exc}",
                    started_at=task_row.get("started_at") or utc_now_iso(),
                    duration_seconds=time.monotonic() - started_monotonic,
                )

    async def _execute_task(self, task_id: str, cancel_event: asyncio.Event) -> None:
        task_row = self.store.get_task(task_id)
        if task_row is None:
            return
        if TaskStatus(task_row["status"]) in TERMINAL_STATUSES:
            return

        spec = TaskSpec.from_dict(task_row["spec"])
        task_dir = self.config.tasks_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        started_monotonic = time.monotonic()
        started_at = utc_now_iso()

        if cancel_event.is_set():
            self._finalize_early(
                spec=spec,
                status=TaskStatus.CANCELLED,
                error_code="CANCELLED",
                error_message="Task cancelled before execution started.",
                started_at=started_at,
                duration_seconds=0.0,
            )
            return

        try:
            spec.model = upgrade_stored_model_name(spec.model)
            model = self._validate_model_policy(spec.model)
        except ValueError as exc:
            msg = str(exc)
            code = msg.split(":", 1)[0] if ":" in msg else "BILLING_POLICY_VIOLATION"
            status = (
                TaskStatus.BILLING_REJECTED
                if code in ("BILLING_POLICY_VIOLATION", "MODEL_DISABLED")
                else TaskStatus.FAILED
            )
            self._finalize_early(
                spec=spec,
                status=status,
                error_code=code,
                error_message=msg,
                started_at=started_at,
                duration_seconds=time.monotonic() - started_monotonic,
            )
            return

        adapter = self.registry.get(model.provider)
        assert adapter is not None

        self.store.update_task(task_id, status=TaskStatus.PREPARING, started_at=started_at)
        await self._emit_event(
            TelemetryEvent(
                task_id=task_id,
                event_type="status_change",
                provider=model.provider,
                model=model.name,
                message=f"Preparing workspace (use_worktree={spec.use_worktree}).",
            )
        )

        auth = await adapter.verify_auth(model)
        if not auth.ok:
            status = (
                TaskStatus.BILLING_REJECTED
                if auth.error_code in ("BILLING_POLICY_VIOLATION", "MODEL_DISABLED")
                else TaskStatus.AUTH_REJECTED
            )
            self._finalize_early(
                spec=spec,
                status=status,
                provider=model.provider,
                auth_method=auth.auth_method,
                billing_mode=auth.billing_mode,
                error_code=auth.error_code or "AUTH_REJECTED",
                error_message=auth.reason,
                started_at=started_at,
                duration_seconds=time.monotonic() - started_monotonic,
            )
            return

        worktree_info: WorktreeInfo | None = None
        workdir = Path(spec.repo_path)
        if spec.use_worktree:
            try:
                existing_wt = task_row.get("worktree_path")
                existing_branch = task_row.get("branch_name")
                if existing_wt and existing_branch and Path(existing_wt).exists():
                    worktree_info = await prepare_reused_worktree(
                        repo_path=spec.repo_path,
                        worktree_path=existing_wt,
                        branch_name=existing_branch,
                    )
                elif spec.reuse_worktree_from:
                    parent_row = self.store.get_task(spec.reuse_worktree_from)
                    if parent_row and parent_row.get("worktree_path") and parent_row.get("branch_name"):
                        worktree_info = await prepare_reused_worktree(
                            repo_path=spec.repo_path,
                            worktree_path=parent_row["worktree_path"],
                            branch_name=parent_row["branch_name"],
                        )
                    else:
                        worktree_info = await create_task_worktree(
                            repo_path=spec.repo_path,
                            task_id=task_id,
                            worktrees_root=self.config.worktrees_dir,
                            base_ref=spec.base_ref,
                        )
                else:
                    worktree_info = await create_task_worktree(
                        repo_path=spec.repo_path,
                        task_id=task_id,
                        worktrees_root=self.config.worktrees_dir,
                        base_ref=spec.base_ref,
                    )
                workdir = Path(worktree_info.worktree_path)
                self.store.update_task(
                    task_id,
                    worktree_path=worktree_info.worktree_path,
                    branch_name=worktree_info.branch_name,
                    base_commit=worktree_info.base_commit,
                )
                await self._emit_event(
                    TelemetryEvent(
                        task_id=task_id,
                        event_type="status_change",
                        provider=model.provider,
                        model=model.name,
                        message=f"Worktree ready on branch {worktree_info.branch_name}",
                    )
                )
            except GitWorktreeError as exc:
                self._finalize_early(
                    spec=spec,
                    status=TaskStatus.FAILED,
                    provider=model.provider,
                    auth_method=auth.auth_method,
                    billing_mode=auth.billing_mode,
                    error_code="WORKTREE_ERROR",
                    error_message=str(exc),
                    started_at=started_at,
                    duration_seconds=time.monotonic() - started_monotonic,
                )
                return

        self.store.update_task(
            task_id,
            status=TaskStatus.RUNNING,
            auth_method=auth.auth_method,
            billing_mode=auth.billing_mode,
        )
        self._publish({"kind": "task_updated", "task_id": task_id, "status": TaskStatus.RUNNING.value})
        await self._emit_event(
            TelemetryEvent(
                task_id=task_id,
                event_type="status_change",
                provider=model.provider,
                model=model.name,
                message=f"Running adapter '{model.provider}' with model '{model.name}'.",
            )
        )

        retry_count = 0
        outcome: ExecutionOutcome | None = None
        while True:
            outcome = await adapter.execute(
                spec=spec,
                model=model,
                workdir=workdir,
                task_dir=task_dir,
                cancel_event=cancel_event,
                on_event=self._emit_event,
            )

            if outcome.status == TaskStatus.COMPLETED:
                break

            non_retryable = (
                outcome.status
                in (
                    TaskStatus.RATE_LIMITED,
                    TaskStatus.USAGE_LIMIT_STOPPED,
                    TaskStatus.AUTH_REJECTED,
                    TaskStatus.BILLING_REJECTED,
                    TaskStatus.CANCELLED,
                )
                or (outcome.error_code in NON_RETRYABLE_ERROR_CODES)
                or (not outcome.retryable)
                or cancel_event.is_set()
            )
            if non_retryable or retry_count >= spec.max_retries:
                break

            retry_count += 1
            self.store.update_task(task_id, retry_count=retry_count)
            await self._emit_event(
                TelemetryEvent(
                    task_id=task_id,
                    event_type="status_change",
                    provider=model.provider,
                    model=model.name,
                    message=f"Transient error ({outcome.error_code}); retry {retry_count}/{spec.max_retries} in {self.config.retry_backoff_seconds}s.",
                )
            )
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=self.config.retry_backoff_seconds)
                outcome = ExecutionOutcome(
                    status=TaskStatus.CANCELLED,
                    model_used=outcome.model_used,
                    provider=model.provider,
                    auth_method=auth.auth_method,
                    billing_mode=auth.billing_mode,
                    error_code="CANCELLED",
                    error_message="Task cancelled during retry backoff.",
                    retryable=False,
                )
                break
            except asyncio.TimeoutError:
                continue

        assert outcome is not None
        finished_at = utc_now_iso()
        duration = round(time.monotonic() - started_monotonic, 3)

        # Record provider limit event if rate/usage limited
        if outcome.status in (TaskStatus.RATE_LIMITED, TaskStatus.USAGE_LIMIT_STOPPED):
            self.store.record_provider_limit(
                provider=outcome.provider or model.provider,
                scope=outcome.model_used or model.canonical_model_id,
                message=outcome.error_message or "Rate/usage limit reached",
                reset_at=outcome.rate_limit_reset_at,
            )

        changed_files: list[dict[str, str]] = []
        commits: list[dict[str, str]] = []
        uncommitted_files: list[str] = []
        head_commit: str | None = None
        if worktree_info is not None:
            try:
                report = await collect_worktree_report(worktree_info.worktree_path, worktree_info.base_commit)
                changed_files = report.changed_files
                commits = report.commits
                uncommitted_files = report.uncommitted_files
                head_commit = report.head_commit
            except Exception as exc:
                outcome.concerns.append(f"Failed to inspect worktree git state: {exc}")
        elif not spec.read_only:
            try:
                report = await collect_working_tree_report(workdir)
                changed_files = report.changed_files
                uncommitted_files = report.uncommitted_files
                head_commit = report.head_commit or None
            except Exception as exc:
                outcome.concerns.append(f"Failed to inspect working tree git state: {exc}")

        artifacts: dict[str, str] = {}
        if outcome.raw_output_path:
            artifacts["execution_log"] = outcome.raw_output_path

        usage = enrich_usage_costs(outcome.usage, self.config)
        if not usage.provider:
            usage.provider = outcome.provider or model.provider
        if not usage.model_used:
            usage.model_used = outcome.model_used or model.canonical_model_id
        if not usage.auth_method:
            usage.auth_method = outcome.auth_method or auth.auth_method
        if not usage.billing_mode:
            usage.billing_mode = outcome.billing_mode or auth.billing_mode

        result = TaskResult(
            task_id=task_id,
            status=outcome.status.value,
            model_requested=spec.model,
            model_used=usage.model_used,
            provider=usage.provider,
            auth_method=usage.auth_method,
            billing_mode=usage.billing_mode,
            project_name=spec.project_name,
            external_project_id=spec.external_project_id,
            external_task_id=spec.external_task_id,
            summary=outcome.summary,
            changed_files=changed_files,
            commits=commits,
            test_results=outcome.test_results,
            concerns=outcome.concerns,
            worktree_path=worktree_info.worktree_path if worktree_info else None,
            branch_name=worktree_info.branch_name if worktree_info else None,
            base_commit=worktree_info.base_commit if worktree_info else None,
            head_commit=head_commit,
            uncommitted_files=uncommitted_files,
            usage=usage,
            error_code=outcome.error_code,
            error_message=outcome.error_message,
            rate_limit_reset_at=outcome.rate_limit_reset_at,
            retry_count=retry_count,
            started_at=started_at,
            finished_at=None if outcome.status == TaskStatus.RATE_LIMITED else finished_at,
            duration_seconds=duration,
            artifacts=artifacts,
        )

        self._write_result_artifacts(result)
        self.store.save_result(result)
        self.store.upsert_usage_ledger(spec, usage, outcome.status.value)
        await self._emit_event(
            TelemetryEvent(
                task_id=task_id,
                event_type="agent_finished",
                provider=usage.provider,
                model=usage.model_used,
                message=f"Finished with status={result.status} (duration={duration}s, tokens={usage.total_tokens})",
                details={
                    "status": result.status,
                    "error_code": result.error_code,
                    "commits": len(commits),
                    "changed_files": len(changed_files),
                    "rate_limit_reset_at": result.rate_limit_reset_at,
                },
            )
        )
        self._publish({"kind": "task_updated", "task_id": task_id, "status": result.status})

    def _finalize_early(
        self,
        *,
        spec: TaskSpec,
        status: TaskStatus,
        error_code: str,
        error_message: str,
        started_at: str,
        duration_seconds: float,
        provider: str = "",
        auth_method: str = "",
        billing_mode: str = "",
    ) -> None:
        finished_at = utc_now_iso()
        result = TaskResult(
            task_id=spec.task_id,
            status=status.value,
            model_requested=spec.model,
            provider=provider,
            auth_method=auth_method,
            billing_mode=billing_mode,
            project_name=spec.project_name,
            external_project_id=spec.external_project_id,
            external_task_id=spec.external_task_id,
            usage=UsageInfo(
                provider=provider,
                model_used=spec.model,
                auth_method=auth_method,
                billing_mode=billing_mode,
            ),
            error_code=error_code,
            error_message=redact_secrets(error_message),
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=round(duration_seconds, 3),
        )
        self._write_result_artifacts(result)
        self.store.save_result(result)
        self.store.add_event(spec.task_id, "error", redact_secrets(error_message), {"error_code": error_code})
        self._publish({"kind": "task_updated", "task_id": spec.task_id, "status": status.value})
