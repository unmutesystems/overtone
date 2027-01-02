"""Claude Code CLI adapter with real-time stream-json passive telemetry and strict subscription auth guards."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterable

from overtone.adapters.base import AgentAdapter, AuthCheckResult, EventCallback, ExecutionOutcome
from overtone.config import ModelConfig
from overtone.models import TaskSpec, TaskStatus, TelemetryEvent, UsageInfo
from overtone.security import (
    CLAUDE_PAYG_BLOCKED_ENV_VARS,
    build_isolated_env,
    detect_blocked_payg_env,
    redact_secrets,
)
from overtone.telemetry import (
    enrich_usage_costs,
    parse_claude_auth_status,
    parse_claude_stream_json_line,
    parse_rate_limit_reset_at,
)

DELIVERABLE_START = "<<<DELIVERABLE_JSON>>>"
DELIVERABLE_END = "<<<END_DELIVERABLE_JSON>>>"
# Marks every subagent process tree so an Overtone MCP server started inside it exposes no tools.
SUBAGENT_ENV = {"OVERTONE_SUBAGENT": "1"}
# The daemon may itself run inside a terminal; subagents must not act on that terminal's behalf.
SUBAGENT_STRIPPED_ENV_VARS = ("OVERTONE_TERMINAL_ID",)
_STDOUT_READ_CHUNK_SIZE = 65536
_MAX_STORED_STDOUT_LINE_CHARS = 16384


async def _iter_stream_lines(stream: asyncio.StreamReader, chunk_size: int = _STDOUT_READ_CHUNK_SIZE) -> AsyncIterator[bytes]:
    """Read newline-delimited lines from an asyncio StreamReader without the 64 KiB readline() limit."""
    buf = bytearray()
    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            if buf:
                yield bytes(buf)
            break
        buf.extend(chunk)
        start = 0
        while True:
            nl = buf.find(b"\n", start)
            if nl == -1:
                if start > 0:
                    del buf[:start]
                break
            yield bytes(buf[start : nl + 1])
            start = nl + 1

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

_USAGE_LIMIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)you['’]ve hit your (?:session |weekly |usage )?limit"),
    re.compile(r"(?i)hit your limit"),
    re.compile(r"(?i)session limit(?: reached| exceeded)?"),
    re.compile(r"(?i)weekly limit(?: reached| exceeded)?"),
    re.compile(r"(?i)usage limit(?: reached| exceeded)?"),
    re.compile(r"(?i)rate_limit_error"),
    re.compile(r"(?i)rate limit reached"),
    re.compile(r"(?i)credit balance is too low"),
    re.compile(r"(?i)quota exceeded"),
    re.compile(r"(?i)extra usage (?:is disabled|limit)"),
    re.compile(r"(?i)status(?: code)?[:\s]+429\b"),
)

_AUTH_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)not logged in"),
    re.compile(r"(?i)authentication_error"),
    re.compile(r"(?i)invalid bearer token"),
    re.compile(r"(?i)oauth token.*expired"),
    re.compile(r"(?i)please run.*claude auth login"),
)


def extract_first_json_object(raw: str) -> dict[str, Any] | None:
    cleaned = _ANSI_RE.sub("", raw).strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    idx = 0
    while True:
        start = cleaned.find("{", idx)
        if start == -1:
            return None
        try:
            obj, _ = decoder.raw_decode(cleaned, start)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = start + 1


def detect_usage_limit(text: str) -> str | None:
    if not text:
        return None
    for pattern in _USAGE_LIMIT_PATTERNS:
        m = pattern.search(text)
        if m:
            start = text.rfind("\n", 0, m.start()) + 1
            end = text.find("\n", m.end())
            if end == -1:
                end = len(text)
            return redact_secrets(text[start:end].strip())[:300]
    return None


def detect_auth_error(text: str) -> str | None:
    if not text:
        return None
    for pattern in _AUTH_ERROR_PATTERNS:
        m = pattern.search(text)
        if m:
            return redact_secrets(m.group(0))
    return None


def parse_deliverable_block(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    start = text.find(DELIVERABLE_START)
    if start != -1:
        end = text.find(DELIVERABLE_END, start + len(DELIVERABLE_START))
        if end != -1:
            body = text[start + len(DELIVERABLE_START) : end].strip()
            obj = extract_first_json_object(body)
            if obj:
                return obj
    matches = re.findall(r"```json\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    for block in reversed(matches):
        obj = extract_first_json_object(block)
        if obj and ("summary" in obj or "test_results" in obj or "concerns" in obj):
            return obj
    return None


def _load_user_mcp_config() -> tuple[dict[str, Any], list[str]]:
    """Return ~/.claude.json's user-level MCP servers and claude.ai connector names, without Overtone."""
    try:
        data = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, []
    if not isinstance(data, dict):
        return {}, []
    servers = data.get("mcpServers")
    connectors = data.get("claudeAiMcpEverConnected")
    return (
        {k: v for k, v in servers.items() if k != "overtone"} if isinstance(servers, dict) else {},
        [c for c in connectors if isinstance(c, str)] if isinstance(connectors, list) else [],
    )


def _mcp_allow_rules(server_names: Iterable[str]) -> list[str]:
    """Claude Code skips a bare 'mcp__*' allow rule, so each server also needs a rule naming it."""
    rules = [f"mcp__{re.sub(r'[^A-Za-z0-9_-]', '_', name)}__*" for name in server_names]
    return list(dict.fromkeys(["mcp__*", *rules]))


# The standard remote guards that allow_remote=True lifts. Anything else in disallowed_tools stays.
_REMOTE_TOOL_GUARDS = frozenset({"Bash(git push*)", "Bash(gh pr create*)", "Bash(gh release*)"})
# Always applied with allow_remote=True: "Bash(git push*)" no longer covers force pushes.
_HARD_REMOTE_GUARDS = (
    "Bash(git push*--force*)",
    "Bash(git push* -f*)",
    "Bash(git push* +*)",
    "Bash(git push*--mirror*)",
    "Bash(git remote set-url*)",
)


def remote_allowed(spec: TaskSpec) -> bool:
    """Whether the remote guards are lifted; never for a read-only task, even if a spec sets both."""
    return spec.allow_remote and not spec.read_only


def remote_policy_notes(spec: TaskSpec) -> tuple[str, str]:
    """(mode, boundary) safety rules shared by every CLI adapter for a task with allow_remote=True."""
    if spec.use_worktree:
        mode_note = (
            "Work strictly inside your assigned Git worktree. "
            "When you complete code changes and tests, create a clean local git commit with a concise commit message "
            "on the current branch, or on the branch the task specification names. "
            "You may create or switch local branches when the requested remote operations need it."
        )
    else:
        mode_note = (
            "Work directly inside the assigned working directory (lightweight direct-edit mode). "
            "Create local commits and branches only as needed for the requested remote operations, and commit only "
            "files that belong to this task. Do NOT run git reset, git checkout --, or revert unrelated files."
        )
    boundary_note = (
        "This task may change remotes: run ONLY the remote operations (git push, gh pr create, gh release, merge, "
        "deploy, and the like) that the task specification explicitly states, and report anything else that seems "
        "necessary instead of doing it. Push only to the branches the specification names; if it names none, use a "
        "dedicated task branch, never the default branch. NEVER force push (--force, --force-with-lease, -f, "
        "--mirror, or a +refspec), run git remote set-url, touch branches outside the specification, or modify files "
        "outside the assigned working directory."
    )
    return mode_note, boundary_note


class ClaudeCodeAdapter(AgentAdapter):
    """Runs Claude Fable / Opus / Sonnet via Claude Code CLI with stream-json passive telemetry."""

    provider_name = "claude_code"

    def _resolve_binary(self) -> str | None:
        configured = self.config.claude_code.binary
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
        blocked_present = detect_blocked_payg_env()
        env = build_isolated_env(
            strip_vars=CLAUDE_PAYG_BLOCKED_ENV_VARS + SUBAGENT_STRIPPED_ENV_VARS, extra_env=SUBAGENT_ENV
        )
        local_bin = str(Path.home() / ".local" / "bin")
        path_val = env.get("PATH", "")
        if local_bin not in path_val.split(os.pathsep):
            env["PATH"] = f"{local_bin}{os.pathsep}{path_val}" if path_val else local_bin
        return env, blocked_present

    async def verify_auth(self, model: ModelConfig) -> AuthCheckResult:
        manual_note = (
            "Claude側の追加従量課金設定はCLIからは直接取得できません。"
            f"必要に応じて {self.config.billing.extra_usage_check_url} で確認してください。"
        )
        if not model.enabled:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method="disabled",
                billing_mode=model.billing_mode,
                error_code="MODEL_DISABLED",
                reason=f"Model '{model.name}' is disabled in configuration.",
                manual_verification_note=manual_note,
            )

        if model.billing_mode != "subscription" and not self.config.billing.allow_paid_api:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method="policy_blocked",
                billing_mode=model.billing_mode,
                error_code="BILLING_POLICY_VIOLATION",
                reason="Paid API billing is disabled by billing policy.",
                manual_verification_note=manual_note,
            )

        claude_bin = self._resolve_binary()
        if not claude_bin:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method="missing_cli",
                billing_mode=model.billing_mode,
                error_code="AUTH_REJECTED",
                reason=f"Claude Code CLI binary not found: '{self.config.claude_code.binary}'",
                manual_verification_note=manual_note,
            )

        env, stripped_vars = self._build_subscription_env()
        proc = await asyncio.create_subprocess_exec(
            claude_bin,
            "auth",
            "status",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.config.claude_code.auth_check_timeout_seconds,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method="timeout",
                billing_mode=model.billing_mode,
                error_code="AUTH_REJECTED",
                reason="Timed out running 'claude auth status'.",
                manual_verification_note=manual_note,
            )

        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        data = extract_first_json_object(stdout)
        if proc.returncode != 0 or not data:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method="unauthenticated",
                billing_mode=model.billing_mode,
                error_code="AUTH_REJECTED",
                reason=f"claude auth status failed (rc={proc.returncode}): {redact_secrets(stderr or stdout)[:300]}",
                manual_verification_note=manual_note,
            )

        logged_in = bool(data.get("loggedIn"))
        auth_method = str(data.get("authMethod") or "unknown")
        api_provider = str(data.get("apiProvider") or "unknown")
        subscription_type = str(data.get("subscriptionType") or "")
        plan_tier = str(data.get("planTier") or "")
        login_expires_at = data.get("loginExpiresAt")

        safe_details = {
            "loggedIn": logged_in,
            "email": parse_claude_auth_status(json.dumps(data)),
            "authMethod": auth_method,
            "apiProvider": api_provider,
            "subscriptionType": subscription_type,
            "planTier": plan_tier,
            "loginExpiresAt": login_expires_at,
            "stripped_payg_env_vars": stripped_vars,
            "extra_usage_verifiable_via_cli": False,
        }

        if not logged_in:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method=auth_method,
                billing_mode=model.billing_mode,
                error_code="AUTH_REJECTED",
                reason="Claude Code CLI is not logged in. Run 'claude auth login' with your claude.ai subscription.",
                details=safe_details,
                manual_verification_note=manual_note,
            )

        required_method = model.requires_auth_method or "claude.ai"
        if auth_method != required_method:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method=auth_method,
                billing_mode=model.billing_mode,
                error_code="AUTH_REJECTED",
                reason=(
                    f"Refusing execution: expected authMethod='{required_method}', "
                    f"got '{auth_method}'. API key / third-party PAYG auth is blocked."
                ),
                details=safe_details,
                manual_verification_note=manual_note,
            )

        if model.allowed_api_providers and api_provider not in model.allowed_api_providers:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method=auth_method,
                billing_mode=model.billing_mode,
                error_code="AUTH_REJECTED",
                reason=(
                    f"Refusing execution: apiProvider='{api_provider}' is not in "
                    f"allowed_api_providers={list(model.allowed_api_providers)}."
                ),
                details=safe_details,
                manual_verification_note=manual_note,
            )

        if not subscription_type:
            return AuthCheckResult(
                ok=False,
                provider=self.provider_name,
                auth_method=auth_method,
                billing_mode=model.billing_mode,
                error_code="AUTH_REJECTED",
                reason="Refusing execution: no active Claude subscriptionType reported by 'claude auth status'.",
                details=safe_details,
                manual_verification_note=manual_note,
            )

        if isinstance(login_expires_at, str) and login_expires_at:
            try:
                expires = datetime.fromisoformat(login_expires_at.replace("Z", "+00:00"))
                if expires <= datetime.now(timezone.utc):
                    return AuthCheckResult(
                        ok=False,
                        provider=self.provider_name,
                        auth_method=auth_method,
                        billing_mode=model.billing_mode,
                        error_code="AUTH_REJECTED",
                        reason=f"Claude OAuth login expired at {login_expires_at}. Re-run 'claude auth login'.",
                        details=safe_details,
                        manual_verification_note=manual_note,
                    )
            except ValueError:
                pass

        return AuthCheckResult(
            ok=True,
            provider=self.provider_name,
            auth_method=auth_method,
            billing_mode="subscription",
            reason=f"Verified claude.ai subscription ({subscription_type}/{plan_tier or 'standard'}).",
            details=safe_details,
            extra_usage_verifiable_via_cli=False,
            manual_verification_note=manual_note,
        )

    def _build_system_prompt(self, spec: TaskSpec, workdir: Path) -> str:
        if spec.read_only:
            mode_note = "This is a READ-ONLY analysis/review task. Do NOT modify files or create commits."
            boundary_note = (
                "NEVER run git push, gh pr create, deploy scripts, or modify files outside the assigned working directory."
            )
        elif remote_allowed(spec):
            mode_note, boundary_note = remote_policy_notes(spec)
        elif spec.use_worktree:
            mode_note = (
                "Work strictly inside your assigned Git worktree. "
                "When you complete code changes and tests, create a clean local git commit on the current branch "
                "with a concise commit message (never run git push, never merge to main, never deploy)."
            )
            boundary_note = (
                "NEVER run git push, gh pr create, deploy scripts, or modify files outside the assigned worktree."
            )
        else:
            mode_note = (
                "Work directly inside the assigned working directory (lightweight direct-edit mode). "
                "Do NOT run git commit, git reset, git checkout --, or revert unrelated files; "
                "leave your changes cleanly uncommitted in the working tree for quick verification."
            )
            boundary_note = (
                "NEVER run git commit, git push, gh pr create, deploy scripts, or modify files outside the assigned working directory."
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
            '{\n'
            '  "summary": "Concise summary of findings or implementation",\n'
            '  "test_results": [{"command": "...", "status": "passed|failed|skipped", "details": "..."}],\n'
            '  "concerns": ["Any remaining risks, edge cases, or follow-up notes"]\n'
            '}\n'
            f"{DELIVERABLE_END}"
        )

    def _build_command(self, claude_bin: str, spec: TaskSpec, model: ModelConfig, workdir: Path) -> list[str]:
        cfg = self.config.claude_code
        permission_mode = cfg.permission_mode_readonly if spec.read_only else cfg.permission_mode_edit
        allowed_tools = list(cfg.allowed_tools_readonly if spec.read_only else cfg.allowed_tools_edit)

        cmd: list[str] = [
            claude_bin,
            "-p",
            "--model",
            model.model_id,
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            permission_mode,
            "--permission-prompts",
            cfg.permission_prompts,
            "--no-session-persistence",
        ]

        effort = spec.effort or model.effort
        if effort:
            cmd.extend(["--effort", effort])

        if cfg.setting_sources:
            cmd.extend(["--setting-sources", cfg.setting_sources])

        if spec.allow_mcp:
            # Not strict: that would hide claude.ai connectors. User-level servers are passed explicitly
            # because --setting-sources leaves out the user scope.
            servers, connectors = _load_user_mcp_config()
            if servers:
                cmd.extend(["--mcp-config", json.dumps({"mcpServers": servers})])
            allowed_tools.extend(_mcp_allow_rules([*servers, *connectors]))
        elif cfg.strict_mcp_config:
            cmd.extend(["--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {}})])

        if allowed_tools:
            cmd.extend(["--allowedTools", ",".join(allowed_tools)])

        allow_remote = remote_allowed(spec)
        disallowed = list(cfg.disallowed_tools)
        if allow_remote:
            disallowed = [pattern for pattern in disallowed if pattern not in _REMOTE_TOOL_GUARDS]
            disallowed.extend(pattern for pattern in _HARD_REMOTE_GUARDS if pattern not in disallowed)
        if "mcp__overtone__*" not in disallowed:
            disallowed.append("mcp__overtone__*")
        if not spec.use_worktree and not spec.read_only:
            # A direct-edit task that opens a pull request has to commit first.
            for pattern in ("Bash(git reset*)",) if allow_remote else ("Bash(git commit*)", "Bash(git reset*)"):
                if pattern not in disallowed:
                    disallowed.append(pattern)

        cmd.extend(["--disallowedTools", ",".join(disallowed)])

        cmd.extend(["--append-system-prompt", self._build_system_prompt(spec, workdir)])
        return cmd

    async def _terminate_process_group(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=self.config.claude_code.graceful_shutdown_seconds)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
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
                model_used="",
                provider=self.provider_name,
                auth_method=auth.auth_method,
                billing_mode=auth.billing_mode,
                error_code=auth.error_code or "AUTH_REJECTED",
                error_message=auth.reason,
                retryable=False,
            )

        claude_bin = self._resolve_binary()
        assert claude_bin is not None
        env, _ = self._build_subscription_env()
        cmd = self._build_command(claude_bin, spec, model, workdir)
        prompt_text = spec.to_markdown()

        raw_log_path = task_dir / "execution.log"
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(workdir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )

        # Feed prompt via stdin and close stdin cleanly
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        proc.stdin.write(prompt_text.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()

        stdout_lines: list[str] = []
        stderr_chunks: list[str] = []
        final_result_obj: dict[str, Any] | None = None
        seen_turn_msg_ids: set[str] = set()

        async def _read_stdout() -> None:
            nonlocal final_result_obj
            assert proc.stdout is not None
            async for line_b in _iter_stream_lines(proc.stdout):
                line = line_b.decode("utf-8", errors="replace")
                events, result_obj = parse_claude_stream_json_line(
                    spec.task_id, line, default_model=model.canonical_model_id
                )
                if result_obj is not None:
                    final_result_obj = result_obj
                    stdout_lines.append(line)
                elif len(line) > _MAX_STORED_STDOUT_LINE_CHARS:
                    omitted = len(line) - _MAX_STORED_STDOUT_LINE_CHARS
                    stdout_lines.append(
                        f"{line[:_MAX_STORED_STDOUT_LINE_CHARS]}... [truncated {omitted} chars]\n"
                    )
                else:
                    stdout_lines.append(line)
                if on_event is not None:
                    for ev in events:
                        if ev.event_type == "model_call":
                            mid = str((ev.details or {}).get("message_id") or "")
                            if mid:
                                if mid in seen_turn_msg_ids:
                                    continue
                                seen_turn_msg_ids.add(mid)
                        elif ev.event_type == "quota_snapshot" and auth.details.get("email"):
                            # The user may log in to another account while this task runs.
                            ev.details["account"] = auth.details["email"]
                        await on_event(ev)

        async def _read_stderr() -> None:
            data = await proc.stderr.read()
            if data:
                stderr_chunks.append(data.decode("utf-8", errors="replace"))

        async def _run_and_collect() -> int:
            await asyncio.gather(_read_stdout(), _read_stderr())
            return await proc.wait()

        runner_task = asyncio.create_task(_run_and_collect())
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                {runner_task, cancel_task},
                timeout=spec.timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                await self._terminate_process_group(proc)
                runner_task.cancel()
                cancel_task.cancel()
                return ExecutionOutcome(
                    status=TaskStatus.TIMEOUT,
                    model_used=model.canonical_model_id,
                    provider=self.provider_name,
                    auth_method=auth.auth_method,
                    billing_mode=auth.billing_mode,
                    error_code="TIMEOUT",
                    error_message=f"Task exceeded timeout of {spec.timeout_seconds}s and was terminated.",
                    retryable=True,
                    raw_output_path=str(raw_log_path),
                )

            if cancel_task in done and not runner_task.done():
                await self._terminate_process_group(proc)
                runner_task.cancel()
                return ExecutionOutcome(
                    status=TaskStatus.CANCELLED,
                    model_used=model.canonical_model_id,
                    provider=self.provider_name,
                    auth_method=auth.auth_method,
                    billing_mode=auth.billing_mode,
                    error_code="CANCELLED",
                    error_message="Task was cancelled by request.",
                    retryable=False,
                    raw_output_path=str(raw_log_path),
                )

            cancel_task.cancel()
            rc = await runner_task
        finally:
            for t in (runner_task, cancel_task):
                if not t.done():
                    t.cancel()
            if proc.returncode is None:
                await self._terminate_process_group(proc)

        stdout = "".join(stdout_lines)
        stderr = "".join(stderr_chunks)
        safe_log = redact_secrets(
            f"=== COMMAND ===\n{' '.join(cmd[:-2])} --append-system-prompt <omitted>\n\n"
            f"=== RETURN CODE ===\n{rc}\n\n"
            f"=== STDOUT ===\n{stdout}\n\n"
            f"=== STDERR ===\n{stderr}\n"
        )
        raw_log_path.write_text(safe_log, encoding="utf-8")

        parsed = final_result_obj or extract_first_json_object(stdout)
        usage = self._extract_usage(parsed, model, auth.auth_method)
        model_used = usage.model_used or model.canonical_model_id

        combined_error_text = self._collect_error_text(parsed, stdout, stderr)
        limit_reason = detect_usage_limit(combined_error_text)
        if limit_reason:
            reset_at = parse_rate_limit_reset_at(combined_error_text)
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
            status = (
                TaskStatus.RATE_LIMITED
                if self.config.billing.wait_and_resume_on_rate_limit
                else TaskStatus.USAGE_LIMIT_STOPPED
            )
            return ExecutionOutcome(
                status=status,
                model_used=model_used,
                provider=self.provider_name,
                auth_method=auth.auth_method,
                billing_mode=auth.billing_mode,
                usage=usage,
                error_code="USAGE_LIMIT_REACHED",
                error_message=(
                    f"Claude subscription usage/rate limit reached ({limit_reason}). "
                    "Never switching to paid API."
                ),
                rate_limit_reset_at=reset_at,
                retryable=False,
                raw_output_path=str(raw_log_path),
            )

        is_error = bool(parsed.get("is_error")) if parsed else False
        if parsed and parsed.get("type") == "error":
            is_error = True

        if rc != 0 or is_error:
            auth_err = detect_auth_error(combined_error_text)
            if auth_err:
                return ExecutionOutcome(
                    status=TaskStatus.AUTH_REJECTED,
                    model_used=model_used,
                    provider=self.provider_name,
                    auth_method=auth.auth_method,
                    billing_mode=auth.billing_mode,
                    usage=usage,
                    error_code="AUTH_REJECTED",
                    error_message=f"Authentication error during Claude execution: {auth_err}",
                    retryable=False,
                    raw_output_path=str(raw_log_path),
                )

            err_msg = redact_secrets(combined_error_text or f"claude exited with code {rc}")[:1000]
            return ExecutionOutcome(
                status=TaskStatus.FAILED,
                model_used=model_used,
                provider=self.provider_name,
                auth_method=auth.auth_method,
                billing_mode=auth.billing_mode,
                usage=usage,
                error_code="PROCESS_ERROR",
                error_message=err_msg,
                retryable=True,
                raw_output_path=str(raw_log_path),
            )

        result_text = ""
        if parsed and isinstance(parsed.get("result"), str):
            result_text = parsed["result"]
        elif stdout:
            result_text = stdout.strip()

        deliverable = parse_deliverable_block(result_text) or {}
        summary = str(deliverable.get("summary") or result_text).strip()
        test_results = deliverable.get("test_results")
        if not isinstance(test_results, list):
            test_results = []
        concerns = deliverable.get("concerns")
        if not isinstance(concerns, list):
            concerns = []
        concerns = [redact_secrets(str(c)) for c in concerns]

        return ExecutionOutcome(
            status=TaskStatus.COMPLETED,
            model_used=model_used,
            provider=self.provider_name,
            auth_method=auth.auth_method,
            billing_mode=auth.billing_mode,
            summary=redact_secrets(summary),
            test_results=test_results,
            concerns=concerns,
            usage=usage,
            raw_output_path=str(raw_log_path),
        )

    def _collect_error_text(self, parsed: dict[str, Any] | None, stdout: str, stderr: str) -> str:
        parts: list[str] = []
        if parsed:
            if isinstance(parsed.get("result"), str) and (parsed.get("is_error") or parsed.get("subtype") == "error"):
                parts.append(parsed["result"])
            if isinstance(parsed.get("errors"), list):
                parts.extend(str(e) for e in parsed["errors"])
            err = parsed.get("error")
            if isinstance(err, dict):
                parts.append(f"{err.get('type', '')}: {err.get('message', '')}")
            elif isinstance(err, str):
                parts.append(err)
        if stderr.strip():
            parts.append(stderr.strip())
        if not parsed and stdout.strip():
            parts.append(stdout.strip())
        return "\n".join(p for p in parts if p)

    def _extract_usage(
        self,
        parsed: dict[str, Any] | None,
        model: ModelConfig,
        auth_method: str,
    ) -> UsageInfo:
        usage = UsageInfo(
            provider=self.provider_name,
            model_used=model.canonical_model_id,
            auth_method=auth_method,
            billing_mode="subscription",
            is_cumulative_final=True,
        )
        if not parsed:
            return enrich_usage_costs(usage, self.config)

        usage.session_id = parsed.get("session_id")
        usage.duration_ms = parsed.get("duration_ms")
        usage.num_turns = parsed.get("num_turns")
        if isinstance(parsed.get("total_cost_usd"), (int, float)):
            usage.reported_cost_usd = float(parsed["total_cost_usd"])

        u = parsed.get("usage")
        if isinstance(u, dict):
            usage.input_tokens = int(u.get("input_tokens") or 0)
            usage.output_tokens = int(u.get("output_tokens") or 0)
            usage.cache_read_tokens = int(u.get("cache_read_input_tokens") or 0)
            usage.cache_creation_tokens = int(u.get("cache_creation_input_tokens") or 0)
            out_details = u.get("output_tokens_details")
            if isinstance(out_details, dict):
                usage.thinking_tokens = int(out_details.get("thinking_tokens") or 0)
            usage.raw_usage = dict(u)

        model_usage = parsed.get("modelUsage")
        if isinstance(model_usage, dict) and model_usage:
            usage.model_used = next(iter(model_usage.keys()))
            first_mu = model_usage[usage.model_used]
            if isinstance(first_mu, dict) and not usage.thinking_tokens:
                usage.thinking_tokens = int(first_mu.get("thinkingTokens") or 0)
            usage.raw_usage["modelUsage"] = model_usage

        return enrich_usage_costs(usage, self.config)
