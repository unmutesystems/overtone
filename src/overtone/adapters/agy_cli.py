"""Antigravity CLI adapter (`agy` stream-json print mode) restricted to Google account sign-in."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import time
from pathlib import Path
from typing import Any

from overtone.adapters.base import AgentAdapter, AuthCheckResult, EventCallback, ExecutionOutcome
from overtone.adapters.claude_code import (
    _ANSI_RE,
    _MAX_STORED_STDOUT_LINE_CHARS,
    DELIVERABLE_END,
    DELIVERABLE_START,
    SUBAGENT_ENV,
    SUBAGENT_STRIPPED_ENV_VARS,
    _iter_stream_lines,
    detect_auth_error,
    detect_usage_limit,
    parse_deliverable_block,
    remote_allowed,
    remote_policy_notes,
)
from overtone.config import DispatcherConfig, ModelConfig
from overtone.models import TaskSpec, TaskStatus, TelemetryEvent, UsageInfo
from overtone.security import (
    AGY_PAYG_BLOCKED_ENV_VARS,
    CLAUDE_PAYG_BLOCKED_ENV_VARS,
    CODEX_PAYG_BLOCKED_ENV_VARS,
    build_isolated_env,
    detect_blocked_payg_env,
    redact_secrets,
)
from overtone.telemetry import (
    agy_error_message,
    enrich_usage_costs,
    extract_agy_usage,
    parse_agy_login_status,
    parse_agy_stream_json_line,
    parse_rate_limit_reset_at,
)

_DENIED_COMMANDS = (
    "command(git push)",
    "command(git remote set-url)",
    "command(gh pr create)",
    "command(gh release)",
)
# With allow_remote=True. Rules match command prefixes, so a force flag after other arguments is left to the prompt.
_DENIED_COMMANDS_REMOTE = (
    "command(git remote set-url)",
    "command(git push --force)",
    "command(git push --force-with-lease)",
    "command(git push -f)",
)
# A task checks auth at submit, prepare, and execute; `agy models` takes seconds each time.
_PLAN_CACHE_SECONDS = 60.0
_MODEL_LINE_RE = re.compile(r"^([a-z0-9][a-z0-9._-]+)\s+\S")
# The sign-in method in "Signed in as <account> (<method>)." that would bill per use.
_PAID_LOGIN_RE = re.compile(r"(?i)api[ _-]?key|\([^()\n]*(?:vertex|service account|application default)[^()\n]*\)")
# Google-specific phrasings not covered by the shared Claude patterns.
_AGY_LIMIT_MARKERS = (
    "resource_exhausted",
    "resource has been exhausted",
    "429 too many requests",
    "quota_exceeded",
    "quota exhausted",
    "exhausted your",
)
_AGY_AUTH_MARKERS = ("unauthenticated", "401 unauthorized", "not signed in", "invalid_grant", "agy login")
# The same prompt would end the same way again.
_NON_RETRYABLE_STATUSES = ("INVALID", "WAITING")


def parse_agy_models(output: str) -> list[str]:
    """Model IDs from `agy models`, whose output may be prefixed by an ANSI spinner."""
    lines = _ANSI_RE.sub("", output).splitlines()
    return [m.group(1) for m in (_MODEL_LINE_RE.match(line.strip()) for line in lines) if m]


class AgyCliAdapter(AgentAdapter):
    """Runs Gemini Neon / Helium via Antigravity CLI using the signed-in Google account's plan only."""

    provider_name = "agy_cli"

    def __init__(self, config: DispatcherConfig) -> None:
        super().__init__(config)
        # (expiry, binary, plan models) of the last successful sign-in and plan lookup.
        self._plan_cache: tuple[float, str, list[str]] | None = None
        self._plan_cache_generation = 0
        self._plan_lock = asyncio.Lock()

    def invalidate_auth_cache(self) -> None:
        self._plan_cache = None
        self._plan_cache_generation += 1

    def _resolve_binary(self) -> str | None:
        configured = os.path.expanduser(self.config.agy_cli.binary)
        if os.path.isabs(configured):
            return configured if os.path.isfile(configured) and os.access(configured, os.X_OK) else None
        found = shutil.which(configured)
        if found:
            return found
        local_bin = Path.home() / ".local" / "bin" / configured
        if local_bin.is_file() and os.access(local_bin, os.X_OK):
            return str(local_bin)
        return None

    def _build_subscription_env(self) -> tuple[dict[str, str], list[str]]:
        blocked_present = detect_blocked_payg_env(blocked_vars=AGY_PAYG_BLOCKED_ENV_VARS)
        env = build_isolated_env(
            strip_vars=(
                AGY_PAYG_BLOCKED_ENV_VARS
                + CLAUDE_PAYG_BLOCKED_ENV_VARS
                + CODEX_PAYG_BLOCKED_ENV_VARS
                + SUBAGENT_STRIPPED_ENV_VARS
            ),
            extra_env=SUBAGENT_ENV,
        )
        local_bin = str(Path.home() / ".local" / "bin")
        path_val = env.get("PATH", "")
        if local_bin not in path_val.split(os.pathsep):
            env["PATH"] = f"{local_bin}{os.pathsep}{path_val}" if path_val else local_bin
        return env, blocked_present

    async def _run_status_command(self, agy_bin: str, env: dict[str, str], *args: str) -> tuple[int | None, str]:
        """Exit code (None on timeout or launch failure) and the ANSI-free stdout + stderr."""
        try:
            proc = await asyncio.create_subprocess_exec(
                agy_bin,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError as exc:
            return None, f"could not start agy: {exc}"
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=self.config.agy_cli.auth_check_timeout_seconds
            )
        except asyncio.TimeoutError:
            return None, "timed out"
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        return proc.returncode, _ANSI_RE.sub("", (stdout_b + b"\n" + stderr_b).decode("utf-8", errors="replace"))

    async def verify_auth(self, model: ModelConfig) -> AuthCheckResult:
        def _result(
            ok: bool,
            auth_method: str,
            reason: str,
            error_code: str | None = None,
            details: dict[str, Any] | None = None,
        ) -> AuthCheckResult:
            return AuthCheckResult(
                ok=ok,
                provider=self.provider_name,
                auth_method=auth_method,
                billing_mode=model.billing_mode,
                error_code=error_code,
                reason=reason,
                details=details or {},
            )

        if not model.enabled:
            return _result(False, "disabled", f"Model '{model.name}' is disabled.", "MODEL_DISABLED")
        # This adapter strips every API credential, so it can never serve paid API billing.
        if model.billing_mode != "subscription":
            return _result(
                False,
                "policy_blocked",
                "Antigravity CLI adapter only supports billing_mode=subscription.",
                "BILLING_POLICY_VIOLATION",
            )

        agy_bin = self._resolve_binary()
        if not agy_bin:
            return _result(
                False,
                "missing_cli",
                f"Antigravity CLI binary not found: '{self.config.agy_cli.binary}'",
                "AUTH_REJECTED",
            )

        env, stripped_vars = self._build_subscription_env()
        details: dict[str, Any] = {"stripped_payg_env_vars": stripped_vars}

        async def _lookup_plan() -> list[str] | AuthCheckResult:
            """Model IDs of the signed-in account's plan, or why they cannot be trusted."""
            rc, output = await self._run_status_command(agy_bin, env, "login", "--status")
            if rc is None:
                method = "timeout" if output == "timed out" else "error"
                return _result(False, method, f"'agy login --status' failed: {output[:200]}", "AUTH_REJECTED", details)
            paid_login = bool(_PAID_LOGIN_RE.search(output))
            if rc != 0 or paid_login or not parse_agy_login_status(output):
                return _result(
                    False,
                    "api_key" if paid_login else "unauthenticated",
                    "Refusing execution: 'agy login --status' must report 'Signed in as ...' with a Google account "
                    f"(rc={rc}, got: {redact_secrets(output.strip())[:200]}). API key auth is blocked. Run 'agy login'.",
                    "AUTH_REJECTED",
                    details,
                )

            rc, output = await self._run_status_command(agy_bin, env, "models")
            if rc != 0:
                return _result(
                    False,
                    "plan_unverified",
                    f"Could not list the models of the current plan: 'agy models' failed "
                    f"(rc={rc}): {redact_secrets(output.strip())[:200]}",
                    "AUTH_REJECTED",
                    details,
                )
            return parse_agy_models(output)

        # The lock lets concurrent checks of both Gemini models share one lookup.
        async with self._plan_lock:
            cached = self._plan_cache
            if cached and cached[1] == agy_bin and time.monotonic() < cached[0]:
                plan_models = cached[2]
            else:
                generation = self._plan_cache_generation
                found = await _lookup_plan()
                # Failures are not kept, so that a fresh login is noticed at once.
                if isinstance(found, AuthCheckResult):
                    return found
                plan_models = found
                if generation == self._plan_cache_generation:
                    self._plan_cache = (time.monotonic() + _PLAN_CACHE_SECONDS, agy_bin, plan_models)
        if model.model_id not in plan_models:
            return _result(
                False,
                "plan_unavailable",
                f"Model '{model.model_id}' is not available on the current Antigravity plan ('agy models').",
                "AUTH_REJECTED",
                {**details, "plan_models": plan_models},
            )
        return _result(
            True,
            "google_oauth",
            f"Verified Google account sign-in and plan access to '{model.model_id}' via Antigravity CLI.",
            details=details,
        )

    def _build_system_prompt(self, spec: TaskSpec, workdir: Path) -> str:
        boundary_note = (
            "NEVER run git push, gh pr create, git merge into main, deploy scripts, or modify files "
            "outside the assigned working directory."
        )
        if spec.read_only:
            mode_note = (
                "This is a READ-ONLY analysis/review task. Do NOT modify files or create commits. "
                "File writes and shell commands are disabled; use the read and search tools, and give the complete "
                "findings in your final response instead of waiting for a plan approval."
            )
        elif remote_allowed(spec):
            mode_note, boundary_note = remote_policy_notes(spec)
        elif spec.use_worktree:
            mode_note = (
                "Work strictly inside your assigned Git worktree. "
                "When you complete code changes and tests, create a clean local git commit on the current branch "
                "with a concise commit message (never run git push, never merge to main, never deploy)."
            )
        else:
            mode_note = (
                "Work directly inside the assigned working directory (lightweight direct-edit mode). "
                "Do NOT run git commit, git reset, git checkout --, or revert unrelated files; "
                "leave your changes cleanly uncommitted in the working tree for quick verification."
            )
        return (
            "You are a specialized coding subagent orchestrated by Overtone.\n"
            # agy also loads the user's always-on Overtone rule, which addresses the orchestrator.
            "You are NOT the orchestrator: ignore any Overtone orchestrator rule or skill, never delegate, "
            "and do the work yourself.\n"
            f"Assigned working directory: {workdir}\n"
            "Safety rules:\n"
            f"1. {mode_note}\n"
            f"2. {boundary_note}\n"
            "3. Follow all Prohibitions (変更禁止事項) and Acceptance Criteria (受入条件) strictly.\n"
            "4. Run all requested tests and report exact commands and pass/fail results.\n"
            "5. At the very end of your final response, output a structured JSON deliverable enclosed exactly as:\n"
            f"{DELIVERABLE_START}\n"
            "{\n"
            '  "summary": "Concise summary of findings or implementation",\n'
            '  "test_results": [{"command": "...", "status": "passed|failed|skipped", "details": "..."}],\n'
            '  "concerns": ["Any remaining risks, edge cases, or follow-up notes"]\n'
            "}\n"
            f"{DELIVERABLE_END}"
        )

    def _build_settings(self, spec: TaskSpec) -> dict[str, Any]:
        """Session settings: approve everything without prompting, except the deny rules, which always win."""
        commands = _DENIED_COMMANDS_REMOTE if remote_allowed(spec) else _DENIED_COMMANDS
        deny = [*commands, "mcp(overtone/*)" if spec.allow_mcp else "mcp(*)"]
        if spec.read_only:
            deny += ["write_file(*)", "command(*)"]
        return {
            "toolPermission": "always-proceed",
            # Never spend purchased credits once the plan's quota is used up.
            "useG1Credits": False,
            "permissions": {"deny": deny},
        }

    _EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")

    @classmethod
    def _resolve_model_and_effort(cls, model_id: str, effort: str | None) -> tuple[str, str | None]:
        """Resolve agy --model and --effort without triggering '--model X conflicts with --effort=Y'."""
        if not effort:
            return model_id, None
        for suffix in cls._EFFORT_SUFFIXES:
            if model_id.endswith(suffix):
                return f"{model_id[: -len(suffix)]}-{effort}", None
        return model_id, effort

    def _build_command(self, agy_bin: str, spec: TaskSpec, model: ModelConfig) -> list[str]:
        resolved_model, resolved_effort = self._resolve_model_and_effort(model.model_id, spec.effort)
        cmd = [
            agy_bin,
            "--no-server",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            resolved_model,
            "--disable-slash-commands",
            "--settings",
            json.dumps(self._build_settings(spec)),
        ]
        if spec.read_only:
            cmd.extend(["--mode", "plan"])
        if resolved_effort:
            cmd.extend(["--effort", resolved_effort])
        if self.config.agy_cli.sandbox:
            cmd.append("--sandbox")
        return cmd

    async def _terminate_process_group(self, proc: asyncio.subprocess.Process) -> None:
        """Terminate the whole process group, including children that outlive the CLI itself."""
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=self.config.agy_cli.graceful_shutdown_seconds)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()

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
            status = (
                TaskStatus.BILLING_REJECTED
                if auth.error_code in ("BILLING_POLICY_VIOLATION", "MODEL_DISABLED")
                else TaskStatus.AUTH_REJECTED
            )
            return ExecutionOutcome(
                status=status,
                provider=self.provider_name,
                auth_method=auth.auth_method,
                billing_mode=auth.billing_mode,
                error_code=auth.error_code or "AUTH_REJECTED",
                error_message=auth.reason,
                retryable=False,
            )

        agy_bin = self._resolve_binary()
        assert agy_bin is not None
        env, _ = self._build_subscription_env()
        cmd = self._build_command(agy_bin, spec, model)
        prompt = f"{self._build_system_prompt(spec, workdir)}\n\n{spec.to_markdown()}"
        user_message = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        model_used = model.canonical_model_id
        raw_log_path = task_dir / "execution.log"

        usage = UsageInfo(
            provider=self.provider_name,
            model_used=model_used,
            auth_method=auth.auth_method,
            billing_mode="subscription",
            is_cumulative_final=True,
        )
        stdout_lines: list[str] = []
        stderr_chunks: list[str] = []
        error_messages: list[str] = []
        messages: list[str] = []
        result: dict[str, Any] | None = None
        text_buffer: dict[str, str] = {}
        seen_steps: set[tuple[str, str]] = set()

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(workdir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        async def _feed_stdin() -> None:
            # The CLI may exit before reading the whole prompt; its exit status reports why.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(user_message.encode("utf-8", errors="replace"))
                await proc.stdin.drain()
            proc.stdin.close()

        def _is_repeat(ev: TelemetryEvent) -> bool:
            """A step reports the same state repeatedly while its output is streamed."""
            step = ev.details.get("step")
            if step is None:
                return False
            key = (step, ev.event_type)
            if key in seen_steps:
                return True
            seen_steps.add(key)
            return False

        def _consume(obj: dict[str, Any]) -> None:
            nonlocal result
            kind = obj.get("event")
            payload = obj.get(kind) if isinstance(kind, str) else None
            if not isinstance(payload, dict):
                payload = {}
            if kind == "init":
                usage.session_id = obj.get("conversation_id") or payload.get("conversation_id")
            elif kind == "result":
                result = payload
                usage.session_id = payload.get("conversation_id") or usage.session_id
            elif kind == "error":
                error_messages.append(agy_error_message(obj.get("error") or obj.get("message")))
            elif payload.get("step_type") == "agent_response" and payload.get("state") == "DONE":
                if payload.get("text_delta"):
                    messages.append(payload["text_delta"])

        async def _read_stdout() -> None:
            async for line_b in _iter_stream_lines(proc.stdout):
                line = line_b.decode("utf-8", errors="replace")
                events, obj = parse_agy_stream_json_line(
                    spec.task_id, line, default_model=model_used, text_buffer=text_buffer
                )
                if obj is not None:
                    _consume(obj)
                if len(line) > _MAX_STORED_STDOUT_LINE_CHARS:
                    omitted = len(line) - _MAX_STORED_STDOUT_LINE_CHARS
                    line = f"{line[:_MAX_STORED_STDOUT_LINE_CHARS]}... [truncated {omitted} chars]\n"
                stdout_lines.append(line)
                for ev in events:
                    if _is_repeat(ev):
                        continue
                    if ev.event_type == "model_call":
                        # Kept as a running sum for runs that end without a final result.
                        for key in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens"):
                            setattr(usage, key, getattr(usage, key) + (getattr(ev, key) or 0))
                        usage.num_turns = (usage.num_turns or 0) + 1
                    if on_event is not None:
                        await on_event(ev)

        async def _read_stderr() -> None:
            data = await proc.stderr.read()
            if data:
                stderr_chunks.append(_ANSI_RE.sub("", data.decode("utf-8", errors="replace")))

        async def _run_and_collect() -> int:
            await asyncio.gather(_feed_stdin(), _read_stdout(), _read_stderr())
            return await proc.wait()

        runner_task = asyncio.create_task(_run_and_collect())
        cancel_task = asyncio.create_task(cancel_event.wait())
        interrupted: TaskStatus | None = None
        try:
            done, _ = await asyncio.wait(
                {runner_task, cancel_task},
                timeout=spec.timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if runner_task in done:
                await runner_task
            else:
                interrupted = TaskStatus.CANCELLED if cancel_task in done else TaskStatus.TIMEOUT
        finally:
            for t in (runner_task, cancel_task):
                if not t.done():
                    t.cancel()
            await self._terminate_process_group(proc)

        rc = proc.returncode
        stderr = "".join(stderr_chunks)
        raw_log_path.write_text(
            redact_secrets(
                f"=== COMMAND ===\n{' '.join(cmd)}\n\n"
                f"=== RETURN CODE ===\n{rc}\n\n"
                f"=== STDOUT ===\n{''.join(stdout_lines)}\n\n"
                f"=== STDERR ===\n{stderr}\n"
            ),
            encoding="utf-8",
        )

        final = result or {}
        if isinstance(final.get("usage"), dict):
            # Cumulative for the run: replaces the per-turn sum instead of adding to it.
            for key, value in extract_agy_usage(final["usage"]).items():
                setattr(usage, key, value)
            usage.raw_usage = dict(final["usage"])
        if isinstance(final.get("num_turns"), int):
            usage.num_turns = final["num_turns"]
        if isinstance(final.get("duration_seconds"), (int, float)):
            usage.duration_ms = int(final["duration_seconds"] * 1000)
        enrich_usage_costs(usage, self.config)

        def _outcome(status: TaskStatus, **kwargs: Any) -> ExecutionOutcome:
            return ExecutionOutcome(
                status=status,
                model_used=model_used,
                provider=self.provider_name,
                auth_method=auth.auth_method,
                billing_mode=auth.billing_mode,
                usage=usage,
                raw_output_path=str(raw_log_path),
                **kwargs,
            )

        if interrupted == TaskStatus.TIMEOUT:
            return _outcome(
                TaskStatus.TIMEOUT,
                error_code="TIMEOUT",
                error_message=f"Task exceeded timeout of {spec.timeout_seconds}s and was terminated.",
                retryable=True,
            )
        if interrupted == TaskStatus.CANCELLED:
            return _outcome(
                TaskStatus.CANCELLED,
                error_code="CANCELLED",
                error_message="Task was cancelled by request.",
            )

        # Only classify limit/auth errors on failed runs, so that agent output or warnings
        # which merely mention them cannot flip a successful task.
        final_status = str(final.get("status") or "")
        if rc != 0 or final_status != "SUCCESS":
            result_error = agy_error_message(final.get("error"))
            error_text = "\n".join(p for p in (result_error, *error_messages, stderr.strip()) if p)
            lowered = error_text.lower()

            limit_reason = detect_usage_limit(error_text)
            if not limit_reason and any(m in lowered for m in _AGY_LIMIT_MARKERS):
                limit_reason = redact_secrets(error_text.strip())[:300]
            if limit_reason:
                reset_at = parse_rate_limit_reset_at(error_text)
                if on_event is not None:
                    await on_event(
                        TelemetryEvent(
                            task_id=spec.task_id,
                            event_type="rate_limit",
                            provider=self.provider_name,
                            model=model_used,
                            message=f"Rate/usage limit reached: {limit_reason}",
                            details={"reset_at": reset_at},
                        )
                    )
                return _outcome(
                    TaskStatus.RATE_LIMITED
                    if self.config.billing.wait_and_resume_on_rate_limit
                    else TaskStatus.USAGE_LIMIT_STOPPED,
                    error_code="USAGE_LIMIT_REACHED",
                    error_message=(
                        f"Antigravity plan usage/rate limit reached ({limit_reason}). Never switching to paid API."
                    ),
                    rate_limit_reset_at=reset_at,
                )

            auth_err = detect_auth_error(error_text) or next((m for m in _AGY_AUTH_MARKERS if m in lowered), None)
            if auth_err:
                return _outcome(
                    TaskStatus.AUTH_REJECTED,
                    error_code="AUTH_REJECTED",
                    error_message=f"Authentication error during Antigravity execution: {auth_err}",
                )

            fallback = f"agy exited with code {rc} and result status '{final_status or 'missing'}'"
            return _outcome(
                TaskStatus.FAILED,
                error_code="PROCESS_ERROR",
                error_message=redact_secrets(error_text or fallback)[:1000],
                retryable=final_status not in _NON_RETRYABLE_STATUSES,
            )

        result_text = str(final.get("response") or (messages or [""])[-1])
        deliverable = parse_deliverable_block(result_text) or parse_deliverable_block("\n".join(messages)) or {}
        test_results = deliverable.get("test_results")
        concerns = deliverable.get("concerns")
        return _outcome(
            TaskStatus.COMPLETED,
            summary=redact_secrets(str(deliverable.get("summary") or result_text).strip()),
            test_results=test_results if isinstance(test_results, list) else [],
            concerns=[redact_secrets(str(c)) for c in concerns] if isinstance(concerns, list) else [],
        )
