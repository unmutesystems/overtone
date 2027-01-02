"""Tests for opt-in remote operations (allow_remote): push, pull request, release, and deploy."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from overtone.adapters.agy_cli import AgyCliAdapter
from overtone.adapters.claude_code import ClaudeCodeAdapter
from overtone.adapters.codex_cli import CodexCliAdapter
from overtone.config import load_config
from overtone.dispatcher import AgentDispatcher
from overtone.lifecycle import ASSETS_DIR
from overtone.mcp_server import create_mcp_server
from overtone.models import TaskSpec
from tests.conftest import asgi_client, make_spec, make_test_config, mcp_result

ADAPTERS = [ClaudeCodeAdapter, CodexCliAdapter, AgyCliAdapter]
STANDARD_GUARDS = ["Bash(git push*)", "Bash(gh pr create*)", "Bash(gh release*)"]
SET_URL = "Bash(git remote set-url*)"
FORCE_GUARDS = ["Bash(git push*--force*)", "Bash(git push* -f*)", "Bash(git push* +*)", "Bash(git push*--mirror*)"]
DEFAULT_BAN = "git push, gh pr create, "


# --- TaskSpec, dispatcher, HTTP API and MCP tool ---


def test_spec_round_trip_and_legacy_default(tmp_path: Path) -> None:
    spec = make_spec(tmp_path, allow_remote=True)
    assert TaskSpec.from_dict(json.loads(json.dumps(spec.to_dict()))).allow_remote is True
    assert "リモート操作" in spec.to_markdown()

    legacy = make_spec(tmp_path).to_dict()
    assert legacy.pop("allow_remote") is False
    assert TaskSpec.from_dict(legacy).allow_remote is False
    assert "リモート操作" not in make_spec(tmp_path).to_markdown()


@pytest.mark.parametrize("allow_remote", [False, True])
async def test_submit_stores_allow_remote_and_follow_ups_inherit_it(
    dispatcher: AgentDispatcher, sample_git_repo: Path, allow_remote: bool
) -> None:
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False)
    args = {"purpose": "p", "repo_path": str(sample_git_repo), "use_worktree": False, "allow_remote": allow_remote}

    def stored(task_id: str) -> bool:
        spec = dispatcher.get_task_status(task_id)["spec"]
        assert spec["allow_mcp"] is False
        return spec["allow_remote"]

    task_id = mcp_result(await mcp.call_tool("submit_task", args))["task_id"]
    assert stored(task_id) is allow_remote

    async with asgi_client(dispatcher) as client:
        response = await client.post("/api/tasks", json=args)
        assert response.status_code == 201, response.text
        assert stored(response.json()["task_id"]) is allow_remote

        for _ in range(2):  # A follow-up of a follow-up inherits it as well.
            await dispatcher.cancel_task(task_id)
            response = await client.post(f"/api/agents/{task_id}/instruction", json={"instruction": "more"})
            assert response.status_code == 201, response.text
            task_id = response.json()["task_id"]
            assert stored(task_id) is allow_remote


async def test_submit_defaults_to_no_remote(dispatcher: AgentDispatcher, sample_git_repo: Path) -> None:
    res = await dispatcher.submit_task(purpose="p", repo_path=str(sample_git_repo), use_worktree=False)
    assert dispatcher.get_task_status(res["task_id"])["spec"]["allow_remote"] is False


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        ({"allow_remote": True, "read_only": True}, "INVALID_REQUEST: read_only=True and allow_remote=True"),
        ({"allow_remote": "false"}, "INVALID_REQUEST: 'allow_remote' must be a boolean"),
    ],
)
async def test_invalid_combinations_are_rejected(
    dispatcher: AgentDispatcher, sample_git_repo: Path, extra: dict[str, Any], error: str
) -> None:
    args = {"purpose": "p", "repo_path": str(sample_git_repo), **extra}
    with pytest.raises(ValueError, match=error):
        await dispatcher.submit_task(**args)
    async with asgi_client(dispatcher) as client:
        response = await client.post("/api/tasks", json=args)
    assert response.status_code == 400 and error in response.json()["error"]
    if "read_only" in extra:  # The MCP schema already coerces the type.
        mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False)
        with pytest.raises(ToolError, match=error):
            await mcp.call_tool("submit_task", args)
    assert dispatcher.list_tasks() == []


def mock_daemon(monkeypatch: pytest.MonkeyPatch, unknown: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """A daemon that rejects the first `unknown` argument it sees; returns the bodies it accepted."""
    accepted: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        for name in unknown:
            if name in body:
                error = f"AgentDispatcher.submit_task() got an unexpected keyword argument '{name}'"
                return httpx.Response(400, json={"error": error})
        accepted.append(body)
        return httpx.Response(201, json={"task_id": "d-1"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    return accepted


async def test_allow_remote_is_sent_to_the_daemon_only_when_set(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, sample_git_repo: Path
) -> None:
    bodies = mock_daemon(monkeypatch)
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher)
    args = {"purpose": "p", "repo_path": str(sample_git_repo)}
    await mcp.call_tool("submit_task", {**args, "allow_remote": True})
    await mcp.call_tool("submit_task", args)
    assert bodies[0]["allow_remote"] is True and "allow_mcp" not in bodies[0]
    assert "allow_remote" not in bodies[1]


@pytest.mark.parametrize(
    ("unknown", "named"),
    [
        (("allow_remote",), "allow_remote"),
        (("orchestrator_session_id", "allow_remote"), "allow_remote"),
        (("allow_mcp", "allow_remote"), "allow_mcp"),
    ],
)
async def test_daemon_without_allow_remote(
    dispatcher: AgentDispatcher,
    monkeypatch: pytest.MonkeyPatch,
    sample_git_repo: Path,
    unknown: tuple[str, ...],
    named: str,
) -> None:
    accepted = mock_daemon(monkeypatch, unknown)
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher)
    args = {"purpose": "p", "repo_path": str(sample_git_repo)}
    assert mcp_result(await mcp.call_tool("submit_task", args))["task_id"] == "d-1"

    with pytest.raises(ToolError, match=f"predates {named}; restart it .*unexpected keyword argument '{named}'"):
        await mcp.call_tool("submit_task", {**args, "allow_remote": True, "allow_mcp": "allow_mcp" in unknown})
    assert len(accepted) == 1
    assert dispatcher.list_tasks() == []


# --- Adapters ---


def system_prompt(adapter_class: Any, tmp_path: Path, **spec: Any) -> str:
    adapter = adapter_class(make_test_config(tmp_path / "state"))
    return adapter._build_system_prompt(make_spec(tmp_path, **spec), tmp_path)


@pytest.mark.parametrize("adapter_class", ADAPTERS)
@pytest.mark.parametrize("use_worktree", [False, True])
def test_prompt_switches_with_allow_remote(adapter_class: Any, tmp_path: Path, use_worktree: bool) -> None:
    default = system_prompt(adapter_class, tmp_path, use_worktree=use_worktree)
    assert DEFAULT_BAN in default and "may change remotes" not in default
    assert ("Do NOT run git commit" in default) is not use_worktree

    remote = system_prompt(adapter_class, tmp_path, use_worktree=use_worktree, allow_remote=True)
    for text in (
        "ONLY the remote operations", "explicitly states", "NEVER force push", "--force-with-lease",
        "git remote set-url", "branches outside the specification", "files outside the assigned working directory",
    ):  # fmt: skip
        assert text in remote, text
    for text in ("NEVER run git", "never run git push", "never deploy", "Do NOT run git commit"):
        assert text not in remote, text
    assert ("Git worktree" in remote) is use_worktree
    assert ("Do NOT run git reset" in remote) is not use_worktree
    # Only the first two safety rules differ.
    assert remote.split("\n3. ")[1] == default.split("\n3. ")[1]


@pytest.mark.parametrize("adapter_class", ADAPTERS)
def test_read_only_spec_never_lifts_the_prompt_ban(adapter_class: Any, tmp_path: Path) -> None:
    plain = system_prompt(adapter_class, tmp_path, read_only=True)
    assert f"NEVER run {DEFAULT_BAN}" in plain
    assert system_prompt(adapter_class, tmp_path, read_only=True, allow_remote=True) == plain


def claude_disallowed(tmp_path: Path, patterns: tuple[str, ...] | None = None, **spec: Any) -> list[str]:
    cfg = make_test_config(tmp_path / "state")
    if patterns is not None:
        cfg = dataclasses.replace(cfg, claude_code=dataclasses.replace(cfg.claude_code, disallowed_tools=patterns))
    cmd = ClaudeCodeAdapter(cfg)._build_command(
        "claude", make_spec(tmp_path, **spec), cfg.models["claude-sonnet-5-6"], tmp_path
    )
    return cmd[cmd.index("--disallowedTools") + 1].split(",")


def test_claude_disallowed_tools(tmp_path: Path) -> None:
    default = ["Bash(git push*)", SET_URL, "Bash(gh pr create*)", "Bash(gh release*)", "mcp__overtone__*"]
    assert claude_disallowed(tmp_path) == default
    assert claude_disallowed(tmp_path, read_only=True, allow_remote=True) == default
    assert claude_disallowed(tmp_path, use_worktree=False) == [*default, "Bash(git commit*)", "Bash(git reset*)"]

    remote = claude_disallowed(tmp_path, allow_remote=True)
    assert sorted(remote) == sorted([SET_URL, *FORCE_GUARDS, "mcp__overtone__*"])
    # Direct-edit tasks need a commit to push, but still may not reset.
    direct = claude_disallowed(tmp_path, allow_remote=True, use_worktree=False)
    assert sorted(direct) == sorted([*remote, "Bash(git reset*)"])


def test_claude_keeps_user_configured_disallowed_tools(tmp_path: Path) -> None:
    custom = ("Bash(git push origin main*)", "Bash(git commit*)", "Bash(npm publish*)", FORCE_GUARDS[0], "WebFetch")
    remote = claude_disallowed(tmp_path, (*STANDARD_GUARDS, *custom), allow_remote=True, use_worktree=False)
    assert not set(STANDARD_GUARDS) & set(remote)
    assert {*custom, *FORCE_GUARDS, SET_URL} <= set(remote)
    assert len(remote) == len(set(remote))


def test_agy_deny_rules(tmp_path: Path) -> None:
    adapter = AgyCliAdapter(make_test_config(tmp_path / "state"))

    def deny(**spec: Any) -> list[str]:
        return adapter._build_settings(make_spec(tmp_path, **spec))["permissions"]["deny"]

    guards = {"command(git push)", "command(gh pr create)", "command(gh release)"}
    assert guards | {"command(git remote set-url)", "mcp(*)"} == set(deny())
    remote = deny(allow_remote=True)
    assert not guards & set(remote)
    assert {"command(git remote set-url)", "command(git push --force)", "command(git push -f)", "mcp(*)"} <= set(remote)
    assert deny(read_only=True, allow_remote=True) == deny(read_only=True)


def test_codex_command_does_not_depend_on_allow_remote(tmp_path: Path) -> None:
    adapter = CodexCliAdapter(make_test_config(tmp_path / "state"))
    model = load_config(tmp_path / "missing.yaml").models["gpt-6.2-sol"]
    commands = [
        adapter._build_command("codex", make_spec(tmp_path, allow_remote=value), model, tmp_path)
        for value in (False, True)
    ]
    assert commands[0] == commands[1]


# --- Guidance and profiles ---


async def test_guidance_describes_allow_remote_only_where_delegation_exists(dispatcher: AgentDispatcher) -> None:
    def server(profile: str) -> Any:
        return create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False, profile=profile)[0]

    assert "allow_remote=True" in server("full").instructions
    artifacts = server("artifacts")
    exposed = artifacts.instructions + "".join(f"{t.name} {t.description}" for t in await artifacts.list_tools())
    assert "allow_remote" not in exposed and "submit_task" not in exposed
    for path in ("rules/overtone.md", "skills/overtone/SKILL.md", "skills/overtone-full/SKILL.md"):
        assert "allow_remote=true" in (ASSETS_DIR / path).read_text(encoding="utf-8").lower(), path
    assert "allow_remote" not in (ASSETS_DIR / "skills/overtone-artifacts/SKILL.md").read_text(encoding="utf-8")
