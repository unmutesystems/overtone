"""Tests for MCP server profiles, the subagent recursion guard, and opt-in external MCP access (allow_mcp)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from overtone import cli, mcp_server
from overtone.adapters.claude_code import ClaudeCodeAdapter
from overtone.adapters.codex_cli import CodexCliAdapter
from overtone.config import ClaudeCodeConfig, CodexCliConfig, load_config
from overtone.dispatcher import AgentDispatcher
from overtone.lifecycle import ASSETS_DIR
from overtone.mcp_server import create_mcp_server
from overtone.models import TaskSpec, TaskStatus
from tests.conftest import asgi_client, make_spec, make_test_config, mcp_result

ARTIFACT_TOOLS = {"publish_artifact", "get_artifact", "list_artifacts"}
ALL_TOOLS = ARTIFACT_TOOLS | {
    "submit_task", "list_tasks", "get_task_status", "get_result", "send_instruction",
    "cancel_task", "retry_task", "resume_task", "get_usage", "list_models",
}
OVERTONE_OFF = "mcp_servers.overtone.enabled=false"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return path


# --- Profiles and the recursion guard ---


async def tool_names(dispatcher: AgentDispatcher, **kwargs: Any) -> set[str]:
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False, **kwargs)
    return {t.name for t in await mcp.list_tools()}


async def test_profiles_select_tools(dispatcher: AgentDispatcher) -> None:
    assert len(ALL_TOOLS) == 13
    assert await tool_names(dispatcher) == ALL_TOOLS
    assert await tool_names(dispatcher, profile="full") == ALL_TOOLS
    assert await tool_names(dispatcher, profile="artifacts") == ARTIFACT_TOOLS


async def test_artifacts_profile_tools_work(dispatcher: AgentDispatcher) -> None:
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False, profile="artifacts")
    published = mcp_result(await mcp.call_tool("publish_artifact", {"title": "t", "content": "body"}))
    got = mcp_result(await mcp.call_tool("get_artifact", {"artifact_id": published["artifact_id"]}))
    assert got["content"] == "body"
    assert mcp_result(await mcp.call_tool("list_artifacts", {}))["count"] == 1


@pytest.mark.parametrize("subagent", ["", "1"])
def test_unknown_profile_is_rejected(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, subagent: str
) -> None:
    monkeypatch.setenv("OVERTONE_SUBAGENT", subagent)
    with pytest.raises(ValueError, match="Unknown MCP profile 'nope'"):
        create_mcp_server(dispatcher.config, dispatcher=dispatcher, profile="nope")


@pytest.mark.parametrize("profile", ["full", "artifacts"])
async def test_subagent_env_removes_every_tool(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    for value in ("1", "true", "yes", "TRUE", " Yes "):
        monkeypatch.setenv("OVERTONE_SUBAGENT", value)
        assert await tool_names(dispatcher, profile=profile) == set(), value
    for value in ("", "0", "false", "no"):
        monkeypatch.setenv("OVERTONE_SUBAGENT", value)
        assert await tool_names(dispatcher, profile=profile), value


def test_instructions_describe_each_profile(dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch) -> None:
    def instructions(profile: str) -> str:
        return create_mcp_server(dispatcher.config, dispatcher=dispatcher, profile=profile)[0].instructions or ""

    full, artifacts = instructions("full"), instructions("artifacts")
    for text in ("list_models", "available_models", "role", "allow_mcp=True", *ARTIFACT_TOOLS):
        assert text in full
    for text in ("requires_response=True", "Artifact response received for", *ARTIFACT_TOOLS):
        assert text in artifacts
    assert "submit_task" not in artifacts and "allow_mcp" not in artifacts

    monkeypatch.setenv("OVERTONE_SUBAGENT", "1")
    assert "not available" in instructions("full")


def test_full_skill_is_self_contained() -> None:
    skill = (ASSETS_DIR / "skills" / "overtone-full" / "SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith("---\nname: overtone\n")
    for text in (
        "orchestrated by Overtone", "use_worktree=false", "use_worktree=true", "list_models()", "available_models",
        "submit_task", "overtone wait", "get_result", "send_instruction", "allow_paid_api", "git push", "rate_limited",
        "window.overtone.submit", "window.overtone.uploadFile", "window.overtone.getResponses",
        "Artifact response received", *ARTIFACT_TOOLS,
    ):  # fmt: skip
        assert text in skill, text
    for text in ("overtone.md", "CLAUDE.md", "AGENTS.md"):
        assert text not in skill
    catalog = load_config(ASSETS_DIR / "missing.yaml").models
    assert [name for name in catalog if name in skill] == []


def test_serve_full_profile_inside_a_subagent_exposes_no_tools(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`serve --profile full`, as registered for a full-profile client, stays empty inside a subagent."""
    monkeypatch.setenv("OVERTONE_SUBAGENT", "1")
    monkeypatch.setattr(mcp_server, "load_config", lambda: dispatcher.config)
    served: list[Any] = []
    monkeypatch.setattr(mcp_server.MCPServer, "run", lambda self, **_kwargs: served.append(self))
    assert cli.main(["serve", "--profile", "full"]) == 0
    assert asyncio.run(served[0].list_tools()) == []


def test_routing_guidance_names_no_models(dispatcher: AgentDispatcher) -> None:
    """config.yaml plus the GUI overrides are the only place that says which model does what."""
    full = create_mcp_server(dispatcher.config, dispatcher=dispatcher)[0].instructions or ""
    rule = (ASSETS_DIR / "rules" / "overtone.md").read_text(encoding="utf-8")
    skill = (ASSETS_DIR / "skills" / "overtone" / "SKILL.md").read_text(encoding="utf-8")
    catalog = load_config(dispatcher.config.state_dir / "missing.yaml").models
    assert catalog and all(model.role.strip() for model in catalog.values())
    for text in (full, rule, skill):
        assert "list_models" in text
        assert [name for name in catalog if name in text] == []
    assert "orchestrated by Overtone" in rule.split("## ")[0]


@pytest.mark.parametrize(
    ("profile", "subagent", "starts"), [("full", "", True), ("artifacts", "", False), ("full", "1", False)]
)
async def test_only_a_delegating_server_starts_the_scheduler(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, profile: str, subagent: str, starts: bool
) -> None:
    monkeypatch.setenv("OVERTONE_SUBAGENT", subagent)
    calls: list[str] = []

    async def start() -> None:
        calls.append("start")

    async def stop() -> None:
        calls.append("stop")

    lifespans: list[Any] = []
    real_server = mcp_server.MCPServer

    def capture(**kwargs: Any) -> Any:
        lifespans.append(kwargs["lifespan"])
        return real_server(**kwargs)

    monkeypatch.setattr(dispatcher, "start", start)
    monkeypatch.setattr(dispatcher, "stop", stop)
    monkeypatch.setattr(mcp_server, "MCPServer", capture)
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, profile=profile)
    async with lifespans[0](mcp):
        assert calls == (["start"] if starts else [])
    assert calls[-1] == "stop"


@pytest.mark.parametrize(("extra", "expected"), [([], "full"), *((["--profile", p], p) for p in ("full", "artifacts"))])
def test_cli_and_module_entry_points_pass_the_profile(
    monkeypatch: pytest.MonkeyPatch, extra: list[str], expected: str
) -> None:
    seen: list[str] = []

    class FakeServer:
        def run(self, transport: str) -> None:
            assert transport == "stdio"

    def fake_create(*, profile: str) -> tuple[FakeServer, None]:
        seen.append(profile)
        return FakeServer(), None

    monkeypatch.setattr(mcp_server, "create_mcp_server", fake_create)
    assert cli.main(["serve", *extra]) == 0
    mcp_server.main(extra)
    monkeypatch.setattr(sys, "argv", ["overtone-mcp", *extra])
    mcp_server.main()
    assert seen == [expected] * 3


def test_entry_points_reject_unknown_profiles(capsys: pytest.CaptureFixture[str]) -> None:
    for entry in (lambda: cli.main(["serve", "--profile", "nope"]), lambda: mcp_server.main(["--profile", "nope"])):
        with pytest.raises(SystemExit) as exc:
            entry()
        assert exc.value.code == 2
        assert "invalid choice: 'nope'" in capsys.readouterr().err


# --- allow_mcp through the dispatcher, HTTP API and MCP tool ---


def test_spec_round_trip_and_legacy_default(tmp_path: Path) -> None:
    spec = make_spec(tmp_path, allow_mcp=True)
    assert TaskSpec.from_dict(spec.to_dict()).allow_mcp is True
    assert "外部MCPサーバー" in spec.to_markdown()

    legacy = make_spec(tmp_path).to_dict()
    assert legacy.pop("allow_mcp") is False
    assert TaskSpec.from_dict(legacy).allow_mcp is False
    assert "外部MCPサーバー" not in make_spec(tmp_path).to_markdown()


@pytest.mark.parametrize("allow_mcp", [False, True])
async def test_submit_stores_allow_mcp_and_follow_ups_inherit_it(
    dispatcher: AgentDispatcher, sample_git_repo: Path, allow_mcp: bool
) -> None:
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False)
    args = {"purpose": "p", "repo_path": str(sample_git_repo), "use_worktree": False, "allow_mcp": allow_mcp}

    def stored(task_id: str) -> bool:
        return dispatcher.get_task_status(task_id)["spec"]["allow_mcp"]

    task_id = mcp_result(await mcp.call_tool("submit_task", args))["task_id"]
    assert stored(task_id) is allow_mcp

    async with asgi_client(dispatcher) as client:
        response = await client.post("/api/tasks", json=args)
        assert response.status_code == 201, response.text
        assert stored(response.json()["task_id"]) is allow_mcp

        for _ in range(2):  # A follow-up of a follow-up inherits it as well.
            await dispatcher.cancel_task(task_id)
            response = await client.post(f"/api/agents/{task_id}/instruction", json={"instruction": "more"})
            assert response.status_code == 201, response.text
            task_id = response.json()["task_id"]
            assert stored(task_id) is allow_mcp


async def test_submit_defaults_to_no_mcp(dispatcher: AgentDispatcher, sample_git_repo: Path) -> None:
    res = await dispatcher.submit_task(purpose="p", repo_path=str(sample_git_repo), use_worktree=False)
    assert dispatcher.get_task_status(res["task_id"])["spec"]["allow_mcp"] is False


@pytest.mark.parametrize("unknown", [("allow_mcp",), ("orchestrator_session_id", "allow_mcp")])
async def test_daemon_without_allow_mcp(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, sample_git_repo: Path, unknown: tuple[str, ...]
) -> None:
    accepted: list[dict[str, Any]] = []

    def old_daemon(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        for name in unknown:
            if name in body:
                error = f"AgentDispatcher.submit_task() got an unexpected keyword argument '{name}'"
                return httpx.Response(400, json={"error": error})
        accepted.append(body)
        return httpx.Response(201, json={"task_id": "old-1"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(old_daemon), **kw))
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher)
    args = {"purpose": "p", "repo_path": str(sample_git_repo)}

    assert mcp_result(await mcp.call_tool("submit_task", {**args, "allow_mcp": False}))["task_id"] == "old-1"
    assert len(accepted) == 1 and "allow_mcp" not in accepted[0]

    # Neither resubmitted without the option nor run by the embedded dispatcher.
    with pytest.raises(ToolError, match="restart it .*unexpected keyword argument 'allow_mcp'"):
        await mcp.call_tool("submit_task", {**args, "allow_mcp": True})
    assert len(accepted) == 1
    assert dispatcher.list_tasks() == []


async def test_allow_mcp_is_sent_to_the_daemon(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, sample_git_repo: Path
) -> None:
    bodies: list[dict[str, Any]] = []

    def daemon(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"task_id": "new-1"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(daemon), **kw))
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher)
    await mcp.call_tool("submit_task", {"purpose": "p", "repo_path": str(sample_git_repo), "allow_mcp": True})
    assert bodies[0]["allow_mcp"] is True


# --- Claude Code adapter ---


def claude_command(tmp_path: Path, *, config: ClaudeCodeConfig | None = None, **spec: Any) -> list[str]:
    cfg = make_test_config(tmp_path / "state")
    if config is not None:
        cfg = dataclasses.replace(cfg, claude_code=config)
    return ClaudeCodeAdapter(cfg)._build_command(
        "claude", make_spec(tmp_path, **spec), cfg.models["claude-sonnet-5-6"], tmp_path
    )


def option(cmd: list[str], name: str) -> str:
    assert cmd.count(name) == 1
    return cmd[cmd.index(name) + 1]


def test_claude_without_allow_mcp_stays_strict_and_empty(tmp_path: Path, home: Path) -> None:
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"notion": {"command": "n"}}}), encoding="utf-8")
    cmd = claude_command(tmp_path)
    i = cmd.index("--strict-mcp-config")
    assert cmd[i : i + 3] == ["--strict-mcp-config", "--mcp-config", '{"mcpServers": {}}']
    assert option(cmd, "--allowedTools") == "Read,Edit,Write,Glob,Grep,Bash"
    assert "mcp__overtone__*" in option(cmd, "--disallowedTools").split(",")

    lax = claude_command(tmp_path, config=ClaudeCodeConfig(strict_mcp_config=False, disallowed_tools=()))
    assert "--strict-mcp-config" not in lax and "--mcp-config" not in lax
    assert option(lax, "--disallowedTools") == "mcp__overtone__*"


@pytest.mark.parametrize("read_only", [False, True])
def test_claude_allow_mcp_loads_user_servers_except_overtone(tmp_path: Path, home: Path, read_only: bool) -> None:
    notion = {"type": "http", "url": "https://example.invalid/mcp"}
    local = {"command": "srv", "args": ["--x"], "env": {"A": "b"}}
    config = {
        "mcpServers": {"notion": notion, "my server": local, "overtone": {"command": "overtone", "args": ["serve"]}},
        "claudeAiMcpEverConnected": ["claude.ai Notion", "claude.ai Google Drive"],
    }
    (home / ".claude.json").write_text(json.dumps(config), encoding="utf-8")

    cmd = claude_command(tmp_path, allow_mcp=True, read_only=read_only)

    assert "--strict-mcp-config" not in cmd
    assert json.loads(option(cmd, "--mcp-config")) == {"mcpServers": {"notion": notion, "my server": local}}
    allowed = option(cmd, "--allowedTools").split(",")
    # Claude Code ignores the bare wildcard in allow rules, so every known server is named as well.
    assert allowed[-5:] == [
        "mcp__*", "mcp__notion__*", "mcp__my_server__*", "mcp__claude_ai_Notion__*", "mcp__claude_ai_Google_Drive__*",
    ]
    assert ("Edit" in allowed) is not read_only
    disallowed = option(cmd, "--disallowedTools").split(",")
    assert disallowed.count("mcp__overtone__*") == 1 and "Bash(git push*)" in disallowed


@pytest.mark.parametrize(
    "content",
    [None, "{not json", "[]", "{}", '{"mcpServers": []}', '{"mcpServers": {"overtone": {"command": "o"}}}',
     '{"claudeAiMcpEverConnected": {"a": 1}}'],
)
def test_claude_allow_mcp_without_usable_user_servers(tmp_path: Path, home: Path, content: str | None) -> None:
    if content is not None:
        (home / ".claude.json").write_text(content, encoding="utf-8")
    cmd = claude_command(tmp_path, allow_mcp=True)
    assert "--strict-mcp-config" not in cmd and "--mcp-config" not in cmd
    assert option(cmd, "--allowedTools").endswith(",mcp__*")
    assert "mcp__overtone__*" in option(cmd, "--disallowedTools").split(",")


# --- Codex CLI adapter ---


def codex_adapter(tmp_path: Path, binary: str = "codex") -> CodexCliAdapter:
    defaults = load_config(tmp_path / "missing.yaml")
    cfg = dataclasses.replace(
        make_test_config(tmp_path / "state"), codex_cli=CodexCliConfig(binary=binary), models=defaults.models
    )
    return CodexCliAdapter(cfg)


def codex_command(tmp_path: Path, **spec: Any) -> list[str]:
    adapter = codex_adapter(tmp_path)
    return adapter._build_command("codex", make_spec(tmp_path, **spec), adapter.config.models["gpt-6.2-sol"], tmp_path)


WITH_OVERTONE = '[mcp_servers.notion]\nurl = "https://example.invalid"\n[mcp_servers.overtone]\ncommand = "overtone"\n'


def test_codex_disables_overtone_only_when_configured(tmp_path: Path, home: Path) -> None:
    config = home / ".codex" / "config.toml"
    config.parent.mkdir()

    for content, disabled in (
        (None, False),
        ("", False),
        ('[mcp_servers.notion]\nurl = "https://example.invalid"\n', False),
        ('# [mcp_servers.overtone]\nmcp_servers = "overtone"\n', False),
        ("[mcp_servers.overtone\n", False),
        (WITH_OVERTONE, True),
        ('mcp_servers = { "overtone" = { command = "overtone" } }\n', True),
    ):
        if content is not None:
            config.write_text(content, encoding="utf-8")
        cmd = codex_command(tmp_path, allow_mcp=True)
        assert "--ignore-user-config" not in cmd
        assert (OVERTONE_OFF in cmd) is disabled, content
        if disabled:
            assert cmd[cmd.index(OVERTONE_OFF) - 1] == "-c"
        # The rest of the command, including the approval policy, does not depend on allow_mcp.
        strict = codex_command(tmp_path)
        assert "--ignore-user-config" in strict and OVERTONE_OFF not in strict
        rest = [a for a in strict if a != "--ignore-user-config"]
        assert cmd[-len(rest) + 2 :] == rest[2:]


def test_codex_home_overrides_the_default_location(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text(WITH_OVERTONE, encoding="utf-8")
    assert OVERTONE_OFF not in codex_command(tmp_path, allow_mcp=True)
    (codex_home / "config.toml").write_text(WITH_OVERTONE, encoding="utf-8")
    assert OVERTONE_OFF in codex_command(tmp_path, allow_mcp=True)


# --- Subprocess environment ---


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("allow_mcp", [False, True])
async def test_child_process_is_marked_as_subagent(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, provider: str, allow_mcp: bool
) -> None:
    monkeypatch.setenv("OVERTONE_TERMINAL_ID", "term-parent")
    monkeypatch.setenv("OVERTONE_SUBAGENT", "0")
    auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}
    fake = tmp_path / provider
    fake.write_text(
        f"""#!{sys.executable}
import json, os, sys
if "status" in sys.argv[1:3]:
    print({json.dumps(auth)!r})
    print("Logged in using ChatGPT", file=sys.stderr)
    sys.exit(0)
sys.stdin.read()
open({str(tmp_path / "env.json")!r}, "w").write(json.dumps(dict(os.environ)))
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    adapter: ClaudeCodeAdapter | CodexCliAdapter
    if provider == "claude":
        cfg = make_test_config(tmp_path / "state", claude_binary=str(fake), use_mock_models=False)
        adapter, model = ClaudeCodeAdapter(cfg), cfg.models["claude-sonnet-5-6"]
    else:
        adapter = codex_adapter(tmp_path, str(fake))
        model = adapter.config.models["gpt-6.2-sol"]

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    outcome = await adapter.execute(
        spec=make_spec(tmp_path, use_worktree=False, allow_mcp=allow_mcp),
        model=model,
        workdir=tmp_path,
        task_dir=task_dir,
        cancel_event=asyncio.Event(),
    )

    assert outcome.status != TaskStatus.AUTH_REJECTED, outcome.error_message
    env = json.loads((tmp_path / "env.json").read_text(encoding="utf-8"))
    assert env["OVERTONE_SUBAGENT"] == "1"
    assert "OVERTONE_TERMINAL_ID" not in env


# --- Dynamic model routing through the MCP tools ---


def mock_daemon(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))


async def test_list_models_asks_the_daemon_and_falls_back(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def daemon(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url.raw_path, "ascii") if isinstance(request.url.raw_path, bytes) else request.url.path)
        if len(seen) > 1:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"models": [], "available_models": ["from-daemon"]})

    mock_daemon(monkeypatch, daemon)
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher)
    proxied = mcp_result(await mcp.call_tool("list_models", {"refresh": True}))
    assert proxied["available_models"] == ["from-daemon"]
    assert seen == ["/api/models?check_auth=true&refresh=true"]
    embedded = mcp_result(await mcp.call_tool("list_models", {}))
    assert "claude-opus-5-6" in embedded["available_models"]


async def test_routing_errors_reach_the_client(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, sample_git_repo: Path
) -> None:
    args = {"purpose": "p", "repo_path": str(sample_git_repo), "model": "claude-opus-5-6"}
    dispatcher.set_model_enabled("claude-opus-5-6", False)
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False)
    with pytest.raises(ToolError, match="MODEL_DISABLED: .*Available models: claude-fable-5-2, claude-sonnet-5-6"):
        await mcp.call_tool("submit_task", args)

    error = "AUTH_REJECTED: no. Available models: x"
    mock_daemon(monkeypatch, lambda request: httpx.Response(400, json={"error": error}))
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher)
    for tool, tool_args in (("submit_task", args), ("send_instruction", {"task_id": "t", "instruction": "i"})):
        with pytest.raises(ToolError, match=error):
            await mcp.call_tool(tool, tool_args)


async def test_a_timed_out_submission_is_not_run_twice(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, sample_git_repo: Path
) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    mock_daemon(monkeypatch, slow)
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher)
    with pytest.raises(ToolError, match="check list_tasks"):
        await mcp.call_tool("submit_task", {"purpose": "p", "repo_path": str(sample_git_repo)})
    assert dispatcher.list_tasks() == []
