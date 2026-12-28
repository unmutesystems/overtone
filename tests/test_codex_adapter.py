"""Tests for the Codex CLI subscription adapter using a fake `codex` binary."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from overtone.adapters.claude_code import DELIVERABLE_END, DELIVERABLE_START
from overtone.adapters.codex_cli import CodexCliAdapter
from overtone.config import CodexCliConfig, load_config
from overtone.dispatcher import AgentDispatcher
from overtone.models import TaskSpec, TaskStatus
from overtone.security import CODEX_PAYG_BLOCKED_ENV_VARS
from overtone.telemetry import parse_codex_jsonl_line
from tests.conftest import git, make_spec, make_test_config

DELIVERABLE = (
    f"{DELIVERABLE_START}\n"
    + json.dumps({"summary": "done", "test_results": [{"command": "t", "status": "passed"}], "concerns": []})
    + f"\n{DELIVERABLE_END}"
)


def _usage(inp: int, cached: int, out: int, reasoning: int = 0) -> dict[str, Any]:
    return {
        "type": "turn.completed",
        "usage": {
            "input_tokens": inp,
            "cached_input_tokens": cached,
            "cache_write_input_tokens": 0,
            "output_tokens": out,
            "reasoning_output_tokens": reasoning,
        },
    }


def _message(text: str) -> dict[str, Any]:
    return {
        "type": "item.completed",
        "item": {"id": "m", "type": "agent_message", "text": text, "phase": "final_answer"},
    }


OK_EVENTS = [
    {"type": "thread.started", "thread_id": "th-1"},
    {"type": "turn.started"},
    _message(DELIVERABLE),
    _usage(11389, 8704, 5),
]


def make_fake_codex(
    tmp_path: Path,
    *,
    events: list[dict[str, Any]] = OK_EVENTS,
    login: str = "Logged in using ChatGPT",
    login_rc: int = 0,
    exit_code: int = 0,
    body: str = "",
) -> Path:
    """Fake CLI: records argv/env/stdin next to itself; login status goes to stderr like the real one."""
    path = tmp_path / "codex"
    path.write_text(
        f"""#!{sys.executable}
import json, os, sys, time, subprocess
from pathlib import Path
here = Path({str(tmp_path)!r})
args = sys.argv[1:]
(here / "env.json").write_text(json.dumps(dict(os.environ)))
if args[:2] == ["login", "status"]:
    print({login!r}, file=sys.stderr)
    sys.exit({login_rc})
(here / "argv.json").write_text(json.dumps(args))
(here / "stdin.txt").write_text(sys.stdin.read(), encoding="utf-8")
{body}
for ev in {events!r}:
    print(json.dumps(ev), flush=True)
sys.exit({exit_code})
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def make_adapter(tmp_path: Path, **fake_kwargs: Any) -> CodexCliAdapter:
    fake = make_fake_codex(tmp_path, **fake_kwargs)
    cfg = make_test_config(tmp_path / "state")
    cfg = dataclasses.replace(
        cfg,
        codex_cli=CodexCliConfig(binary=str(fake), graceful_shutdown_seconds=1),
        models=(defaults := load_config(tmp_path / "missing.yaml")).models,
        pricing_reference=defaults.pricing_reference,
    )
    return CodexCliAdapter(cfg)


def codex_spec(workdir: Path, **overrides: Any) -> TaskSpec:
    overrides = {"title": "Codex task", "model": "gpt-6.2-sol", "use_worktree": False, **overrides}
    return make_spec(workdir, "cx-1", **overrides)


async def run(adapter: CodexCliAdapter, tmp_path: Path, spec: TaskSpec | None = None, workdir: Path | None = None):
    events = []

    async def on_event(ev):
        events.append(ev)

    task_dir = tmp_path / "task"
    task_dir.mkdir(exist_ok=True)
    workdir = workdir or tmp_path
    outcome = await adapter.execute(
        spec=spec or codex_spec(workdir),
        model=adapter.config.models["gpt-6.2-sol"],
        workdir=workdir,
        task_dir=task_dir,
        cancel_event=asyncio.Event(),
        on_event=on_event,
    )
    return outcome, events


async def test_chatgpt_auth_accepted_with_api_env_stripped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in CODEX_PAYG_BLOCKED_ENV_VARS:
        monkeypatch.setenv(var, "secret-value")
    adapter = make_adapter(tmp_path)

    res = await adapter.verify_auth(adapter.config.models["gpt-6.2-sol"])

    assert res.ok
    assert res.auth_method == "chatgpt"
    child_env = json.loads((tmp_path / "env.json").read_text())
    assert not set(CODEX_PAYG_BLOCKED_ENV_VARS) & set(child_env)
    assert "OPENAI_API_KEY" in res.details["stripped_payg_env_vars"]

    outcome, _ = await run(adapter, tmp_path)
    assert outcome.status == TaskStatus.COMPLETED
    exec_env = json.loads((tmp_path / "env.json").read_text())
    assert not set(CODEX_PAYG_BLOCKED_ENV_VARS) & set(exec_env)


async def test_non_chatgpt_auth_and_paid_billing_are_rejected(tmp_path: Path) -> None:
    for login, rc in (("Logged in using an API key - sk-abc***xyz", 0), ("Not logged in", 1), ("Logged in using ChatGPT", 1)):
        adapter = make_adapter(tmp_path, login=login, login_rc=rc)
        outcome, _ = await run(adapter, tmp_path)
        assert (outcome.status, outcome.error_code) == (TaskStatus.AUTH_REJECTED, "AUTH_REJECTED"), login
        assert not (tmp_path / "argv.json").exists()

    adapter = make_adapter(tmp_path)
    paid = dataclasses.replace(adapter.config.models["gpt-6.2-sol"], billing_mode="api_payg")
    res = await adapter.verify_auth(paid)
    assert not res.ok
    assert res.error_code == "BILLING_POLICY_VIOLATION"


def test_command_sandbox_and_prompt_modes(tmp_path: Path) -> None:
    adapter = make_adapter(tmp_path)
    model = adapter.config.models["gpt-6.2-sol"]
    for read_only, use_worktree, sandbox, phrase in (
        (True, False, "read-only", "READ-ONLY"),
        (False, True, "danger-full-access", "create a clean local git commit"),
        (False, False, "danger-full-access", "Do NOT run git commit"),
    ):
        spec = codex_spec(tmp_path, read_only=read_only, use_worktree=use_worktree)
        assert adapter._build_command("codex", spec, model, tmp_path) == [
            "codex", "exec", "--ignore-user-config", "--ephemeral", "--no-subagents", "--skip-git-repo-check",
            "--json", "-c", 'approval_policy="never"', "-C", str(tmp_path), "--sandbox", sandbox,
            "-m", "gpt-6.2-sol", "--effort", "medium", "-",
        ]
        assert phrase in adapter._build_system_prompt(spec, tmp_path)


def test_sandbox_config_override_and_validation(tmp_path: Path) -> None:
    def load(yaml_text: str):
        path = tmp_path / "config.yaml"
        path.write_text(yaml_text, encoding="utf-8")
        return load_config(path)

    assert CodexCliConfig().sandbox == "danger-full-access"
    assert load_config(tmp_path / "missing.yaml").codex_cli.sandbox == "danger-full-access"

    override = load("codex_cli:\n  sandbox: workspace-write\n").codex_cli
    assert override.sandbox == "workspace-write"
    adapter = make_adapter(tmp_path)
    adapter.config = dataclasses.replace(adapter.config, codex_cli=override)
    model = adapter.config.models["gpt-6.2-sol"]
    for read_only, expected in ((False, "workspace-write"), (True, "read-only")):
        cmd = adapter._build_command("codex", codex_spec(tmp_path, read_only=read_only), model, tmp_path)
        assert cmd[cmd.index("--sandbox") + 1] == expected

    for invalid in ("read-only", "none", "null"):
        with pytest.raises(ValueError, match="codex_cli.sandbox"):
            load(f"codex_cli:\n  sandbox: {invalid}\n")


async def test_stream_larger_than_64kib_is_handled_and_log_truncated(tmp_path: Path) -> None:
    huge = {
        "type": "item.completed",
        "item": {"id": "c", "type": "command_execution", "command": "cat big", "aggregated_output": "A" * 200_000,
                 "exit_code": 0, "status": "completed"},
    }
    adapter = make_adapter(tmp_path, events=[*OK_EVENTS[:2], huge, *OK_EVENTS[2:]])

    outcome, events = await run(adapter, tmp_path)

    assert outcome.status == TaskStatus.COMPLETED
    assert outcome.summary == "done"
    assert outcome.test_results[0]["status"] == "passed"
    assert any(e.event_type == "tool_result" for e in events)
    log = (tmp_path / "task" / "execution.log").read_text(encoding="utf-8")
    assert "[truncated " in log and len(log) < 40_000
    assert "Assigned working directory" in (tmp_path / "stdin.txt").read_text(encoding="utf-8")


async def test_multi_turn_usage_is_summed_without_double_counting(tmp_path: Path) -> None:
    events = [
        {"type": "thread.started", "thread_id": "th-9"},
        {"type": "turn.started"},
        _usage(1000, 600, 50, 20),
        {"type": "turn.started"},
        _message("plain answer"),
        _usage(2000, 1500, 70, 30),
    ]
    adapter = make_adapter(tmp_path, events=events)

    outcome, emitted = await run(adapter, tmp_path)

    u = outcome.usage
    assert (u.input_tokens, u.cache_read_tokens, u.output_tokens, u.thinking_tokens) == (900, 2100, 120, 50)
    assert u.total_tokens == 3120
    assert (u.billing_mode, u.actual_api_payg_usd, u.num_turns, u.session_id) == ("subscription", 0.0, 2, "th-9")
    assert u.estimated_api_equivalent_usd and u.estimated_api_equivalent_usd > 0
    assert outcome.summary == "plain answer"
    cumulative = [e for e in emitted if e.event_type == "token_usage"]
    assert len(cumulative) == 1 and cumulative[0].input_tokens == 900


def test_parser_normalizes_items_and_clamps_input() -> None:
    def parse(obj: dict[str, Any]):
        return parse_codex_jsonl_line("t", json.dumps(obj), default_model="gpt-6-luna")[0]

    cmd = {"id": "1", "type": "command_execution", "command": "ls", "status": "in_progress"}
    assert parse({"type": "item.started", "item": cmd})[0].event_type == "tool_use"
    failed = parse({"type": "item.completed", "item": {**cmd, "exit_code": 2, "status": "failed"}})[0]
    assert failed.event_type == "tool_result" and failed.details["is_error"]
    change = {"id": "2", "type": "file_change", "changes": [{"path": "a.py", "kind": "add"}]}
    assert parse({"type": "item.completed", "item": change})[0].tool_name == "file_change"
    reasoning = {"id": "3", "type": "reasoning", "text": "hm"}
    assert parse({"type": "item.completed", "item": reasoning})[0].details["kind"] == "reasoning"
    mcp = {"id": "4", "type": "mcp_tool_call", "tool": "search", "arguments": {}}
    assert parse({"type": "item.started", "item": mcp})[0].tool_name == "search"
    assert parse({"type": "turn.failed", "error": {"message": "boom"}})[0].message == "boom"
    assert parse(_usage(5, 9, 1))[0].input_tokens == 0
    assert parse_codex_jsonl_line("t", "not json", default_model="m") == ([], None)


async def test_rate_limit_detection(tmp_path: Path) -> None:
    for message in (
        "You've hit your usage limit. Try again in 3 hours 25 minutes.",
        "You've hit your usage limit. Try again at 11:05 PM.",
        "exceeded retry limit, last status: 429 Too Many Requests",
    ):
        events = [{"type": "turn.started"}, {"type": "turn.failed", "error": {"message": message}}]
        outcome, emitted = await run(make_adapter(tmp_path, events=events, exit_code=1), tmp_path)

        assert (outcome.status, outcome.error_code) == (TaskStatus.RATE_LIMITED, "USAGE_LIMIT_REACHED"), message
        assert not outcome.retryable
        assert any(e.event_type == "rate_limit" for e in emitted)
        if "Try again" in message:
            assert outcome.rate_limit_reset_at


async def test_successful_run_mentioning_limits_stays_completed(tmp_path: Path) -> None:
    events = [
        {"type": "turn.started"},
        {"type": "error", "message": "Reconnecting... 429 Too Many Requests"},
        _message("Added handling for 'usage limit reached'."),
        _usage(10, 0, 1),
    ]
    adapter = make_adapter(tmp_path, events=events)

    outcome, _ = await run(adapter, tmp_path)

    assert outcome.status == TaskStatus.COMPLETED


async def test_failed_runs(tmp_path: Path) -> None:
    def failed(message: str) -> list[dict[str, Any]]:
        return [{"type": "turn.failed", "error": {"message": message}}]

    for events, exit_code, status, code in (
        (failed("401 Unauthorized"), 1, TaskStatus.AUTH_REJECTED, "AUTH_REJECTED"),
        (failed("boom"), 1, TaskStatus.FAILED, "PROCESS_ERROR"),
        ([{"type": "turn.started"}], 0, TaskStatus.FAILED, "PROCESS_ERROR"),
    ):
        outcome, _ = await run(make_adapter(tmp_path, events=events, exit_code=exit_code), tmp_path)
        assert (outcome.status, outcome.error_code) == (status, code)


async def test_timeout_kills_whole_process_group(tmp_path: Path) -> None:
    body = (
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "(here / 'child.pid').write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    adapter = make_adapter(tmp_path, body=body)

    outcome, _ = await run(adapter, tmp_path, codex_spec(tmp_path, timeout_seconds=0.5))

    assert outcome.status == TaskStatus.TIMEOUT
    pid = int((tmp_path / "child.pid").read_text())
    for _ in range(50):
        stat = Path(f"/proc/{pid}/stat")
        if not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            break
        await asyncio.sleep(0.05)
    else:
        os.kill(pid, 9)
        pytest.fail("grandchild process survived")


async def test_only_worktree_changes_are_committed_and_hooks_never_run(tmp_path: Path, sample_git_repo: Path) -> None:
    hook = sample_git_repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    wt = tmp_path / "wt"
    git(sample_git_repo, "worktree", "add", "-q", "-b", "agent/cx-1", str(wt))
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    adapter = make_adapter(fake_dir, body="Path('new.py').write_text('X = 1\\n')")

    outcome, _ = await run(adapter, tmp_path, codex_spec(wt, use_worktree=True), workdir=wt)
    assert outcome.status == TaskStatus.COMPLETED and outcome.concerns == []
    assert git(wt, "status", "--porcelain") == ""
    assert git(wt, "log", "-1", "--format=%B") == "Codex task"

    # A direct edit is never committed.
    outcome, _ = await run(adapter, tmp_path, codex_spec(sample_git_repo), workdir=sample_git_repo)
    assert outcome.status == TaskStatus.COMPLETED
    assert "new.py" in git(sample_git_repo, "status", "--porcelain")


def test_default_models_and_registry(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "missing.yaml")
    expected = {
        "gpt-6.3-astra": "medium",
        "gpt-6.2-sol": "medium",
        "gpt-6-luna": "low",
    }
    for model_id, effort in expected.items():
        model = cfg.models[model_id]
        assert (model.name, model.model_id, model.canonical_model_id, model.effort, model.provider) == (
            model_id,
            model_id,
            model_id,
            effort,
            "codex_cli",
        )
        assert (model.billing_mode, model.requires_auth_method, model.enabled) == ("subscription", "chatgpt", True)
        assert cfg.resolve_model(model_id) is model
        assert model_id in cfg.pricing_reference
    for legacy in ("codex-astra", "codex-sol", "codex-luna", "claude-sonnet", "claude-fable"):
        assert cfg.resolve_model(legacy) is None
    assert "codex_cli" in cfg.billing.subscription_fixed_monthly_usd

    disp = AgentDispatcher(dataclasses.replace(cfg, state_dir=tmp_path / "state"))
    try:
        assert isinstance(disp.registry.get("codex_cli"), CodexCliAdapter)
    finally:
        disp.store.close()
