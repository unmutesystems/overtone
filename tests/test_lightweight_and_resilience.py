"""Tests for 3-tier lightweight workflow, huge stdout NDJSON resilience, and zombie prevention."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path

from overtone.adapters import AdapterRegistry
from overtone.adapters.base import AgentAdapter, AuthCheckResult, EventCallback, ExecutionOutcome
from overtone.adapters.claude_code import DELIVERABLE_END, DELIVERABLE_START, ClaudeCodeAdapter
from overtone.adapters.mock import MockBehavior
from overtone.config import ModelConfig
from overtone.dispatcher import AgentDispatcher
from overtone.models import TaskSpec, TaskStatus
from tests.conftest import (
    make_dispatcher,
    make_spec,
    make_test_config,
    running,
    wait_for_statuses,
    write_fake_claude,
)


async def test_claude_code_adapter_handles_huge_stream_json_line_without_crashing(tmp_path: Path) -> None:
    # A single NDJSON line well above asyncio's 64 KiB readline limit (a large file or base64 image).
    content = [{"type": "tool_result", "content": "A" * 200_000, "is_error": False}]
    deliverable = '{"summary": "Handled huge read safely", "test_results": [], "concerns": []}'
    fake_claude = write_fake_claude(
        tmp_path / "claude",
        [
            {"type": "system", "subtype": "init", "model": "claude-sonnet-5-6", "session_id": "s1"},
            {"type": "user", "message": {"content": content}},
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": f"{DELIVERABLE_START}\n{deliverable}\n{DELIVERABLE_END}",
                "usage": {"input_tokens": 100, "output_tokens": 25},
            },
        ],
    )
    cfg = make_test_config(tmp_path / "state")
    cfg = dataclasses.replace(cfg, claude_code=dataclasses.replace(cfg.claude_code, binary=str(fake_claude)))
    task_dir = tmp_path / "task_dir"
    task_dir.mkdir()
    events = []

    async def on_event(ev):
        events.append(ev)

    outcome = await ClaudeCodeAdapter(cfg).execute(
        spec=make_spec(tmp_path, use_worktree=False),
        model=cfg.models["claude-sonnet-5-6"],
        workdir=tmp_path,
        task_dir=task_dir,
        cancel_event=asyncio.Event(),
        on_event=on_event,
    )
    assert outcome.status == TaskStatus.COMPLETED
    assert outcome.summary == "Handled huge read safely"
    assert (outcome.usage.input_tokens, outcome.usage.output_tokens) == (100, 25)
    assert any(ev.event_type == "tool_result" for ev in events)
    # Huge intermediate line is truncated in execution.log to prevent log bloat
    assert "[truncated " in (task_dir / "execution.log").read_text(encoding="utf-8")


class _CrashingAdapter(AgentAdapter):
    provider_name = "mock"

    async def verify_auth(self, model: ModelConfig) -> AuthCheckResult:
        return AuthCheckResult(ok=True, provider=self.provider_name, auth_method="claude.ai", billing_mode="subscription")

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
        raise RuntimeError("Simulated unexpected adapter crash")


async def test_unhandled_worker_exception_marks_task_failed_instead_of_zombie(
    tmp_path: Path, sample_git_repo: Path
) -> None:
    cfg = make_test_config(tmp_path / "state")
    registry = AdapterRegistry()
    registry.register(_CrashingAdapter(cfg))
    async with running(AgentDispatcher(cfg, registry=registry)) as dispatcher:
        await dispatcher.submit_task(
            task_id="crash-1", purpose="p", repo_path=str(sample_git_repo), model="claude-sonnet-5-6", use_worktree=False
        )
        status = (await wait_for_statuses(dispatcher, ["crash-1"], timeout=5.0))["crash-1"]
        assert (status["status"], status["error_code"]) == ("failed", "WORKER_EXCEPTION")
        assert "Simulated unexpected adapter crash" in status["error_message"]


async def test_cancel_task_finalizes_orphaned_running_task_directly(
    dispatcher: AgentDispatcher, sample_git_repo: Path
) -> None:
    # A RUNNING row with no active worker.
    spec = make_spec(sample_git_repo, "orphan-1", use_worktree=False)
    dispatcher.store.create_task(spec, status=TaskStatus.RUNNING, provider="claude_code", billing_mode="subscription")

    res = await dispatcher.cancel_task("orphan-1")
    assert res["cancelled"] is True
    assert res["status"] == TaskStatus.CANCELLED.value
    assert dispatcher.get_task_status("orphan-1")["status"] == TaskStatus.CANCELLED.value


async def test_three_tier_use_worktree_defaults_and_direct_edit_tracking(
    tmp_path: Path, sample_git_repo: Path
) -> None:
    non_git_dir = tmp_path / "plain-dir"
    non_git_dir.mkdir()

    behaviors = {
        "edit-default": MockBehavior(write_file_rel="wt_only.py", write_file_content="WT = 1\n", commit_changes=True),
        "light-git": MockBehavior(write_file_rel="light_change.py", write_file_content="LIGHT = True\n"),
        "light-nongit": MockBehavior(write_file_rel="note.txt", write_file_content="hello\n"),
    }
    dispatcher, _ = make_dispatcher(tmp_path / "state", behaviors=behaviors)
    async with running(dispatcher):
        # 1) read_only=True with use_worktree omitted -> automatically False (works even in non-git dir)
        await dispatcher.submit_task(
            task_id="ro-default",
            purpose="Analyze codebase",
            repo_path=str(non_git_dir),
            model="claude-fable-5-2",
            read_only=True,
        )
        # 2) read_only=False with use_worktree omitted -> keeps True (backward compatible)
        # 3) and 4) lightweight direct edits in a git repo and in a non-git dir
        for task_id, repo, extra in (
            ("edit-default", sample_git_repo, {}),
            ("light-git", sample_git_repo, {"use_worktree": False}),
            ("light-nongit", non_git_dir, {"use_worktree": False}),
        ):
            await dispatcher.submit_task(
                task_id=task_id, purpose=task_id, repo_path=str(repo), model="claude-sonnet-5-6", **extra
            )

        statuses = await wait_for_statuses(
            dispatcher, ["ro-default", "edit-default", "light-git", "light-nongit"], timeout=10.0
        )
        assert all(s["status"] == TaskStatus.COMPLETED.value for s in statuses.values())

        assert statuses["ro-default"]["spec"]["use_worktree"] is False
        assert statuses["ro-default"]["worktree_path"] is None

        assert statuses["edit-default"]["spec"]["use_worktree"] is True
        assert statuses["edit-default"]["worktree_path"] is not None

        light_res = dispatcher.get_result("light-git")
        assert light_res["worktree_path"] is None
        assert any(f["path"] == "light_change.py" for f in light_res["changed_files"])
        assert (sample_git_repo / "light_change.py").exists()
        diff_out = await dispatcher.get_agent_diff("light-git")
        assert diff_out["available"] is True

        nongit_res = dispatcher.get_result("light-nongit")
        assert nongit_res["changed_files"] == []
        assert (non_git_dir / "note.txt").exists()


def test_claude_code_direct_edit_prompt_and_disallowed_tools(tmp_path: Path) -> None:
    cfg = make_test_config(tmp_path / "state")
    adapter = ClaudeCodeAdapter(cfg)

    def build(use_worktree: bool) -> tuple[str, str]:
        spec = make_spec(tmp_path, read_only=False, use_worktree=use_worktree)
        cmd = adapter._build_command("claude", spec, cfg.models["claude-sonnet-5-6"], tmp_path)
        return adapter._build_system_prompt(spec, tmp_path), cmd[cmd.index("--disallowedTools") + 1]

    prompt, disallowed = build(use_worktree=False)
    assert "Do NOT run git commit" in prompt and "create a clean local git commit" not in prompt
    assert "Bash(git commit*)" in disallowed and "Bash(git reset*)" in disallowed

    prompt, disallowed = build(use_worktree=True)
    assert "create a clean local git commit" in prompt
    assert "Bash(git commit*)" not in disallowed
