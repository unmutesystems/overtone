"""Codex CLI adapter (`codex exec --json`) restricted to ChatGPT subscription auth."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal
import tomllib
from pathlib import Path
from typing import Any

from overtone.adapters.base import AgentAdapter, AuthCheckResult, EventCallback, ExecutionOutcome
from overtone.adapters.claude_code import (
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
from overtone.config import ModelConfig
from overtone.models import TaskSpec, TaskStatus, TelemetryEvent, UsageInfo
from overtone.security import (
    CLAUDE_PAYG_BLOCKED_ENV_VARS,
    CODEX_PAYG_BLOCKED_ENV_VARS,
    build_isolated_env,
    detect_blocked_payg_env,
    redact_secrets,
)
from overtone.telemetry import (
    codex_error_message,
    enrich_usage_costs,
    extract_codex_usage,
    parse_codex_jsonl_line,
    parse_rate_limit_reset_at,
)

_CHATGPT_LOGIN_LINE = "Logged in using ChatGPT"
# Codex-specific phrasings not covered by the shared Claude patterns.
_CODEX_LIMIT_MARKERS = ("usage_limit_reached", "rate_limit_exceeded", "429 too many requests")
_CODEX_AUTH_MARKERS = ("401 unauthorized", "token_expired", "refresh token", "codex login")
_TRY_AGAIN_AT_RE = re.compile(r"(?i)try again at")


def _user_config_has_overtone_mcp() -> bool:
    codex_home = os.environ.get("CODEX_HOME")
    path = (Path(codex_home) if codex_home else Path.home() / ".codex") / "config.toml"
    try:
        servers = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers")
    except (OSError, ValueError):
        return False
    return isinstance(servers, dict) and "overtone" in servers


class CodexCliAdapter(AgentAdapter):
    """Runs Codex Astra / Sol / Luna via Codex CLI using the ChatGPT subscription only."""

    provider_name = "codex_cli"

    def _resolve_binary(self) -> str | None:
        configured = self.config.codex_cli.binary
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
        blocked_present = detect_blocked_payg_env(blocked_vars=CODEX_PAYG_BLOCKED_ENV_VARS)
        env = build_isolated_env(
            strip_vars=CLAUDE_PAYG_BLOCKED_ENV_VARS + CODEX_PAYG_BLOCKED_ENV_VARS + SUBAGENT_STRIPPED_ENV_VARS,
            extra_env=SUBAGENT_ENV,
        )
        local_bin = str(Path.home() / ".local" / "bin")
        path_val = env.get("PATH", "")
        if local_bin not in path_val.split(os.pathsep):
            env["PATH"] = f"{local_bin}{os.pathsep}{path_val}" if path_val else local_bin
        return env, blocked_present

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
            return _result(False, "disabled", f"Model '{model.name}' is disabled in configuration.", "MODEL_DISABLED")
        # This adapter strips every API credential, so it can never serve paid API billing.
        if model.billing_mode != "subscription":
            return _result(
                False,
                "policy_blocked",
                "Codex CLI adapter only supports billing_mode=subscription.",
                "BILLING_POLICY_VIOLATION",
            )

        codex_bin = self._resolve_binary()
        if not codex_bin:
            return _result(
                False,
                "missing_cli",
                f"Codex CLI binary not found: '{self.config.codex_cli.binary}'",
                "AUTH_REJECTED",
            )

        env, stripped_vars = self._build_subscription_env()
        proc = await asyncio.create_subprocess_exec(
            codex_bin,
            "login",
            "status",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=self.config.codex_cli.auth_check_timeout_seconds
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return _result(False, "timeout", "Timed out running 'codex login status'.", "AUTH_REJECTED")

        # codex prints the login status on stderr.
        output = (stdout_b + b"\n" + stderr_b).decode("utf-8", errors="replace")
        lines = [ln.strip() for ln in output.splitlines()]
        api_key_login = "api key" in output.lower()
        details = {"stripped_payg_env_vars": stripped_vars}

        if proc.returncode == 0 and _CHATGPT_LOGIN_LINE in lines and not api_key_login:
            return _result(True, "chatgpt", "Verified ChatGPT subscription login via Codex CLI.", details=details)

        auth_method = "api_key" if api_key_login else "unauthenticated"
        return _result(
            False,
            auth_method,
            f"Refusing execution: 'codex login status' must report '{_CHATGPT_LOGIN_LINE}' "
            f"(rc={proc.returncode}, got: {redact_secrets(output.strip())[:200]}). API key auth is blocked.",
            "AUTH_REJECTED",
            details,
        )

    def _build_system_prompt(self, spec: TaskSpec, workdir: Path) -> str:
        boundary_note = (
            "NEVER run git push, gh pr create, git merge into main, deploy scripts, or modify files "
            "outside the assigned working directory."
        )
        if spec.read_only:
            mode_note = "This is a READ-ONLY analysis/review task. Do NOT modify files or create commits."
        elif remote_allowed(spec):
            mode_note, boundary_note = remote_policy_notes(spec)
            mode_note += (
                " If the sandbox blocks writing git metadata or network access, do not work around it: "
                "leave the changes in place and report which operations were not done."
            )
        elif spec.use_worktree:
            mode_note = (
                "Work strictly inside your assigned Git worktree. "
                "When you complete code changes and tests, create a clean local git commit on the current branch "
                "with a concise commit message. If the sandbox blocks writing git metadata, do not work around it: "
                "leave the changes in the worktree and Overtone will commit them."
            )
        else:
            mode_note = (
                "Work directly inside the assigned working directory (lightweight direct-edit mode). "
                "Do NOT run git commit, git reset, git checkout --, or revert unrelated files; "
                "leave your changes cleanly uncommitted in the working tree for quick verification."
            )
        return (
            "You are a specialized coding subagent orchestrated by Overtone.\n"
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

    def _build_command(self, codex_bin: str, spec: TaskSpec, model: ModelConfig, workdir: Path) -> list[str]:
        mcp_args = ["--ignore-user-config"]
        if spec.allow_mcp:
            # Codex rejects this override as an 'invalid transport' when the server is not configured.
            mcp_args = ["-c", "mcp_servers.overtone.enabled=false"] if _user_config_has_overtone_mcp() else []
        cmd = [
            codex_bin,
            "exec",
            *mcp_args,
            "--ephemeral",
            "--no-subagents",
            "--skip-git-repo-check",
            "--json",
            "-c",
            'approval_policy="never"',
            "-C",
            str(workdir),
            "--sandbox",
            "read-only" if spec.read_only else self.config.codex_cli.sandbox,
            "-m",
            model.model_id,
        ]
        effort = spec.effort or model.effort
        if effort:
            cmd.extend(["--effort", effort])
        cmd.append("-")
        return cmd

    async def _terminate_process_group(self, proc: asyncio.subprocess.Process) -> None:
        """Terminate the whole process group, including children that outlive the CLI itself."""
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=self.config.codex_cli.graceful_shutdown_seconds)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()

    async def _git(self, workdir: Path, *args: str) -> tuple[int, str]:
        env, _ = self._build_subscription_env()
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(workdir),
            # Files written by the agent must never run via hooks during Overtone's own git calls.
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        out, _ = await proc.communicate()
        assert proc.returncode is not None
        return proc.returncode, out.decode("utf-8", errors="replace").strip()

    async def _commit_worktree(self, spec: TaskSpec, workdir: Path) -> str | None:
        """Commit leftover changes on the task branch; return a concern message on failure.

        Fallback for when the agent did not commit, e.g. because the workspace-write sandbox
        keeps linked-worktree git metadata read-only.
        """
        rc, status = await self._git(workdir, "status", "--porcelain")
        if rc != 0:
            return f"Could not inspect worktree for commit: {redact_secrets(status)[:300]}"
        if not status:
            return None
        rc, branch = await self._git(workdir, "rev-parse", "--abbrev-ref", "HEAD")
        if rc != 0 or not branch.startswith("agent/"):
            return f"Changes left uncommitted: '{branch[:100]}' is not an Overtone agent branch."
        title = (spec.title or spec.purpose).strip().splitlines()[0][:72]
        for args in (("add", "-A"), ("commit", "-m", redact_secrets(title))):
            rc, out = await self._git(workdir, *args)
            if rc != 0:
                return f"git {args[0]} failed; changes left uncommitted: {redact_secrets(out)[:300]}"
        return None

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

        codex_bin = self._resolve_binary()
        assert codex_bin is not None
        env, _ = self._build_subscription_env()
        cmd = self._build_command(codex_bin, spec, model, workdir)
        prompt = f"{self._build_system_prompt(spec, workdir)}\n\n{spec.to_markdown()}"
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
        final_answers: list[str] = []
        turns = 0
        last_turn: str | None = None  # "completed" | "failed"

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
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
            proc.stdin.close()

        def _consume(obj: dict[str, Any]) -> None:
            nonlocal turns, last_turn
            ev_type = obj.get("type")
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            if ev_type == "thread.started":
                usage.session_id = obj.get("thread_id")
            elif ev_type == "turn.started":
                last_turn = None
            elif ev_type == "turn.completed":
                last_turn = "completed"
                turns += 1
                raw = obj.get("usage")
                if isinstance(raw, dict):
                    for key, value in extract_codex_usage(raw).items():
                        setattr(usage, key, getattr(usage, key) + value)
                    for key, value in raw.items():
                        if isinstance(value, int):
                            usage.raw_usage[key] = usage.raw_usage.get(key, 0) + value
            elif ev_type in ("turn.failed", "error"):
                if ev_type == "turn.failed":
                    last_turn = "failed"
                error_messages.append(codex_error_message(obj))
            elif ev_type == "item.completed" and item.get("type") == "agent_message":
                text = str(item.get("text") or "")
                messages.append(text)
                if item.get("phase") == "final_answer":
                    final_answers.append(text)

        async def _read_stdout() -> None:
            async for line_b in _iter_stream_lines(proc.stdout):
                line = line_b.decode("utf-8", errors="replace")
                events, obj = parse_codex_jsonl_line(spec.task_id, line, default_model=model_used)
                if obj is not None:
                    _consume(obj)
                if len(line) > _MAX_STORED_STDOUT_LINE_CHARS:
                    omitted = len(line) - _MAX_STORED_STDOUT_LINE_CHARS
                    line = f"{line[:_MAX_STORED_STDOUT_LINE_CHARS]}... [truncated {omitted} chars]\n"
                stdout_lines.append(line)
                if on_event is not None:
                    for ev in events:
                        await on_event(ev)

        async def _read_stderr() -> None:
            data = await proc.stderr.read()
            if data:
                stderr_chunks.append(data.decode("utf-8", errors="replace"))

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
        usage.num_turns = turns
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

        if on_event is not None and turns:
            await on_event(
                TelemetryEvent(
                    task_id=spec.task_id,
                    event_type="token_usage",
                    provider=self.provider_name,
                    model=model_used,
                    is_cumulative=True,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    thinking_tokens=usage.thinking_tokens,
                    cache_read_tokens=usage.cache_read_tokens,
                    cache_creation_tokens=usage.cache_creation_tokens,
                    message=(
                        f"Cumulative task usage: in={usage.input_tokens} out={usage.output_tokens} "
                        f"think={usage.thinking_tokens} cache_r={usage.cache_read_tokens} turns={turns}"
                    ),
                )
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
        if rc != 0 or last_turn != "completed":
            error_text = "\n".join(p for p in (*error_messages, stderr.strip()) if p)
            lowered = error_text.lower()

            limit_reason = detect_usage_limit(error_text)
            if not limit_reason and any(m in lowered for m in _CODEX_LIMIT_MARKERS):
                limit_reason = redact_secrets(error_text.strip())[:300]
            if limit_reason:
                # Codex says "try again at/in ..." where the shared parser expects "resets at".
                reset_at = parse_rate_limit_reset_at(_TRY_AGAIN_AT_RE.sub("resets at", error_text))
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
                        f"ChatGPT subscription usage/rate limit reached ({limit_reason}). "
                        "Never switching to paid API."
                    ),
                    rate_limit_reset_at=reset_at,
                )

            auth_err = detect_auth_error(error_text) or next(
                (m for m in _CODEX_AUTH_MARKERS if m in lowered), None
            )
            if auth_err:
                return _outcome(
                    TaskStatus.AUTH_REJECTED,
                    error_code="AUTH_REJECTED",
                    error_message=f"Authentication error during Codex execution: {auth_err}",
                )

            return _outcome(
                TaskStatus.FAILED,
                error_code="PROCESS_ERROR",
                error_message=redact_secrets(error_text or f"codex exited with code {rc} without completing a turn")[
                    :1000
                ],
                retryable=True,
            )

        result_text = (final_answers or messages or [""])[-1]
        deliverable = parse_deliverable_block(result_text) or parse_deliverable_block("\n".join(messages)) or {}
        test_results = deliverable.get("test_results")
        concerns = deliverable.get("concerns")
        concerns = [redact_secrets(str(c)) for c in concerns] if isinstance(concerns, list) else []

        if spec.use_worktree and not spec.read_only:
            commit_problem = await self._commit_worktree(spec, workdir)
            if commit_problem:
                concerns.append(commit_problem)

        return _outcome(
            TaskStatus.COMPLETED,
            summary=redact_secrets(str(deliverable.get("summary") or result_text).strip()),
            test_results=test_results if isinstance(test_results, list) else [],
            concerns=concerns,
        )
