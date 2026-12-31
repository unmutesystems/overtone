"""Tests for Overtone lifecycle CLI (install, enable, disable, status, uninstall) and manifest safety."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from overtone import cli
from overtone.adapters.mock import MockBehavior
from overtone.config import load_config
from overtone.lifecycle import (
    OvertonePaths,
    disable_overtone,
    enable_overtone,
    get_status,
    install_overtone,
    load_manifest,
    uninstall_overtone,
)
from tests.conftest import git, make_dispatcher, running, wait_for_statuses


def _seed_existing_user_antigravity(gemini_dir: Path) -> None:
    gemini_dir.mkdir(parents=True, exist_ok=True)
    (gemini_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"my-existing-mcp": {"command": "echo", "args": ["ok"]}}}, indent=2),
        encoding="utf-8",
    )
    (gemini_dir / "AGENTS.md").write_text("# User Global AGENTS\nDo not modify me!\n", encoding="utf-8")
    (gemini_dir / "rules").mkdir(parents=True, exist_ok=True)
    (gemini_dir / "rules" / "personal.md").write_text("---\ntrigger: always_on\n---\nPersonal rule.\n", encoding="utf-8")
    (gemini_dir / "skills" / "other-skill").mkdir(parents=True, exist_ok=True)
    (gemini_dir / "skills" / "other-skill" / "SKILL.md").write_text(
        "---\nname: other-skill\ndescription: Existing user skill\n---\n",
        encoding="utf-8",
    )


def _paths(tmp_path: Path) -> OvertonePaths:
    paths = OvertonePaths(
        install_dir=tmp_path / "share" / "overtone",
        config_dir=tmp_path / "config" / "overtone",
        bin_dir=tmp_path / "bin",
        gemini_config_dir=tmp_path / "gemini-config",
        claude_config_file=tmp_path / "home" / ".claude.json",
        claude_dir=tmp_path / "home" / ".claude",
        codex_dir=tmp_path / "home" / ".codex",
    )
    _seed_existing_user_antigravity(paths.gemini_config_dir)
    return paths


def test_install_enable_disable_status_and_safe_uninstall(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    install_dir, config_dir, gemini_dir = paths.install_dir, paths.config_dir, paths.gemini_config_dir

    fake_bin = install_dir / "venv" / "bin" / "overtone"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    res = install_overtone(paths, mcp_command=str(fake_bin))
    assert res["status"] == "installed"
    assert load_manifest(paths)["name"] == "overtone"
    assert (gemini_dir / "AGENTS.md").read_text(encoding="utf-8") == "# User Global AGENTS\nDo not modify me!\n"
    assert "trigger: always_on" in (gemini_dir / "rules" / "overtone.md").read_text(encoding="utf-8")
    assert "name: overtone" in (gemini_dir / "skills" / "overtone" / "SKILL.md").read_text(encoding="utf-8")

    dis = disable_overtone(paths)
    assert dis["enabled"] is False
    assert not (gemini_dir / "rules" / "overtone.md").exists()
    assert (gemini_dir / "rules" / "personal.md").exists()

    en = enable_overtone(paths)
    assert en["enabled"] is True
    assert get_status(paths)["antigravity"]["rule_active"] is True

    un = uninstall_overtone(paths, purge_data=False, purge_config=False, delete_branches=False)
    assert un["status"] == "uninstalled"
    mcp_after = json.loads((gemini_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert "overtone" not in mcp_after["mcpServers"]
    assert "my-existing-mcp" in mcp_after["mcpServers"]
    assert (gemini_dir / "AGENTS.md").read_text(encoding="utf-8") == "# User Global AGENTS\nDo not modify me!\n"
    assert (config_dir / "config.yaml").exists()


async def test_uninstall_preserves_worktrees_and_branches_until_confirmed(
    tmp_path: Path, sample_git_repo: Path
) -> None:
    paths = _paths(tmp_path)
    install_overtone(paths, link_cli=False)

    behavior = MockBehavior(write_file_rel="feature.py", write_file_content="X = 1\n", commit_changes=True)
    async with running(make_dispatcher(paths.state_dir, default_behavior=behavior)[0]) as dispatcher:
        await dispatcher.submit_task(
            task_id="wt-keep", purpose="Create feature", repo_path=str(sample_git_repo), model="claude-sonnet-5-6"
        )
        await wait_for_statuses(dispatcher, ["wt-keep"])
        wt_path = Path(dispatcher.get_result("wt-keep")["worktree_path"])
        assert wt_path.exists()

    res_keep = uninstall_overtone(paths, purge_data=False, purge_config=False, delete_branches=False)
    assert wt_path.exists()
    assert any("agent/wt-keep" in p for p in res_keep["preserved"])

    res_purge = uninstall_overtone(paths, purge_data=True, purge_config=True, delete_branches=True)
    assert not wt_path.exists()
    assert any(br["status"] == "kept_unmerged" for br in res_purge["branch_results"])
    assert git(sample_git_repo, "show-ref", "--verify", "refs/heads/agent/wt-keep")


CODEX_USER_CONFIG = """# my codex settings
model = "gpt-6.3-astra"  # keep this comment
notes = \'\'\'
[mcp_servers.overtone]
\'\'\'
matrix = [
  [1, 2],
]

[mcp_servers.notion]
url = "https://example.invalid/mcp"

# trusted projects
[projects."/home/someone/repo"]
trust_level = "trusted"
"""

CLAUDE_USER_CONFIG = {
    "numStartups": 7,
    "projects": {"/repo": {"history": ["日本語", "\ud83d"]}},
    "mcpServers": {"notion": {"type": "http", "url": "https://example.invalid/mcp"}},
}


@pytest.fixture(autouse=True)
def _no_agent_binaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Detection must depend only on the tmp_path fixtures, not on what this machine has installed."""
    monkeypatch.setattr("overtone.lifecycle.shutil.which", lambda _name: None)


def _seed_agents(paths: OvertonePaths) -> None:
    paths.claude_dir.mkdir(parents=True)
    paths.codex_dir.mkdir(parents=True)
    paths.claude_config_file.write_text(json.dumps(CLAUDE_USER_CONFIG), encoding="utf-8")
    paths.claude_config_file.chmod(0o600)
    paths.codex_config_file.write_text(CODEX_USER_CONFIG, encoding="utf-8")
    (paths.claude_dir / "CLAUDE.md").write_text("mine\n", encoding="utf-8")
    (paths.codex_dir / "AGENTS.md").write_text("mine\n", encoding="utf-8")


def _claude(paths: OvertonePaths) -> dict:
    return json.loads(paths.claude_config_file.read_text(encoding="utf-8"))


def _codex(paths: OvertonePaths) -> dict:
    return tomllib.loads(paths.codex_config_file.read_text(encoding="utf-8"))


def test_claude_and_codex_lifecycle(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _seed_agents(paths)

    res = install_overtone(paths, mcp_command="/opt/overtone", link_cli=False)
    assert res["warnings"] == []
    assert res["claude_code"] and res["codex_cli"]
    expected_args = ["serve", "--profile", "artifacts"]
    claude = _claude(paths)
    assert claude["mcpServers"]["overtone"]["args"] == expected_args
    assert claude["mcpServers"]["overtone"]["command"] == "/opt/overtone"
    assert claude["mcpServers"]["notion"] == CLAUDE_USER_CONFIG["mcpServers"]["notion"]
    assert claude["projects"] == CLAUDE_USER_CONFIG["projects"]
    assert claude["numStartups"] == 7
    assert paths.claude_config_file.stat().st_mode & 0o777 == 0o600
    codex_text = paths.codex_config_file.read_text(encoding="utf-8")
    assert codex_text.startswith(CODEX_USER_CONFIG)
    entry = _codex(paths)["mcp_servers"]["overtone"]
    assert entry == {
        "command": "/opt/overtone",
        "args": expected_args,
        "env_vars": ["OVERTONE_TERMINAL_ID", "OVERTONE_SUBAGENT"],
        "env": {"OVERTONE_CONFIG": str(paths.config_file)},
    }
    for skill_dir in (paths.claude_skill_dir, paths.codex_skill_dir):
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        assert "name: overtone" in text and "publish_artifact" in text
    backups = load_manifest(paths)["backups"]
    assert any(b.endswith(".claude.json") for b in backups)
    assert any(b.endswith("config.toml") for b in backups)

    # Reinstalling is idempotent.
    install_overtone(paths, mcp_command="/opt/overtone", link_cli=False)
    assert paths.codex_config_file.read_text(encoding="utf-8") == codex_text
    assert _claude(paths) == claude

    # The user's own additions to the entries survive disable/enable and reinstall.
    claude["mcpServers"]["overtone"]["env"]["EXTRA"] = "1"
    paths.claude_config_file.write_text(json.dumps(claude), encoding="utf-8")

    assert disable_overtone(paths)["warnings"] == []
    assert "overtone" not in _claude(paths)["mcpServers"]
    assert "notion" in _claude(paths)["mcpServers"]
    assert _codex(paths)["mcp_servers"]["overtone"]["enabled"] is False
    assert not paths.claude_skill_dir.exists() and not paths.codex_skill_dir.exists()
    disable_overtone(paths)  # twice must not lose the parked state
    status = get_status(paths)
    assert status["claude_code"]["mcp_disabled"] and status["codex_cli"]["mcp_disabled"]
    assert not status["claude_code"]["skill_active"] and not status["codex_cli"]["skill_active"]

    assert enable_overtone(paths)["warnings"] == []
    assert _claude(paths) == claude
    assert paths.codex_config_file.read_text(encoding="utf-8") == codex_text
    status = get_status(paths)
    for agent in ("claude_code", "codex_cli"):
        assert status[agent]["managed"] and status[agent]["mcp_registered"] and status[agent]["skill_active"]
        assert not status[agent]["mcp_disabled"]

    assert uninstall_overtone(paths)["warnings"] == []
    assert _claude(paths) == CLAUDE_USER_CONFIG
    assert paths.codex_config_file.read_text(encoding="utf-8") == CODEX_USER_CONFIG
    assert not paths.claude_skill_dir.exists() and not paths.codex_skill_dir.exists()
    assert (paths.claude_dir / "CLAUDE.md").read_text(encoding="utf-8") == "mine\n"
    assert (paths.codex_dir / "AGENTS.md").read_text(encoding="utf-8") == "mine\n"


def test_codex_existing_entry_keeps_user_keys_and_subtables(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.codex_dir.mkdir(parents=True)
    original = (
        "[mcp_servers.overtone]  # mine\r\n"
        'command = "old"\r\n'
        "args = [\r\n"
        '  "serve",\r\n'
        "]\r\n"
        "startup_timeout_sec = 30\r\n"
        'env = { KEEP = "1" }\r\n'
        "\r\n"
        "[mcp_servers.overtone.tools.publish_artifact]\r\n"
        'approval_mode = "approve"\r\n'
        "\r\n"
        "[tui]\r\n"
        "x = 1"
    )
    paths.codex_config_file.write_bytes(original.encode())

    assert install_overtone(paths, mcp_command="/opt/overtone", link_cli=False)["warnings"] == []
    entry = _codex(paths)["mcp_servers"]["overtone"]
    assert entry["command"] == "/opt/overtone"
    assert entry["args"] == ["serve", "--profile", "artifacts"]
    assert entry["startup_timeout_sec"] == 30
    assert entry["env"] == {"KEEP": "1", "OVERTONE_CONFIG": str(paths.config_file)}
    assert entry["tools"]["publish_artifact"] == {"approval_mode": "approve"}
    written = paths.codex_config_file.read_bytes()
    assert b"# mine" in written and written.count(b"\n") == written.count(b"\r\n")

    uninstall_overtone(paths)
    assert _codex(paths) == {"tui": {"x": 1}}


@pytest.mark.parametrize(
    "codex_config",
    ["this is = = not toml\n", '[mcp_servers]\novertone = { command = "mine" }\n'],
)
def test_uneditable_agent_configs_are_left_untouched(tmp_path: Path, codex_config: str) -> None:
    paths = _paths(tmp_path)
    paths.codex_dir.mkdir(parents=True)
    paths.codex_config_file.write_text(codex_config, encoding="utf-8")
    paths.claude_config_file.write_text("{broken", encoding="utf-8")

    res = install_overtone(paths, link_cli=False)
    assert res["claude_code"] is None and res["codex_cli"] is None
    assert len(res["warnings"]) == 2
    assert load_manifest(paths)["agents"] == {}
    assert get_status(paths)["antigravity"]["mcp_registered"]
    uninstall_overtone(paths)
    assert paths.codex_config_file.read_text(encoding="utf-8") == codex_config
    assert paths.claude_config_file.read_text(encoding="utf-8") == "{broken"


def test_undetected_agents_are_not_created(tmp_path: Path) -> None:
    paths = _paths(tmp_path)

    res = install_overtone(paths, link_cli=False)
    assert res["claude_code"] is None and res["codex_cli"] is None and res["warnings"] == []
    disable_overtone(paths)
    enable_overtone(paths)
    status = get_status(paths)
    for agent in ("claude_code", "codex_cli"):
        assert not status[agent]["detected"] and not status[agent]["managed"]
    # A user's own files created later are not Overtone's to remove.
    paths.claude_skill_dir.mkdir(parents=True)
    uninstall_overtone(paths)
    assert paths.claude_skill_dir.exists()
    assert not paths.claude_config_file.exists() and not paths.codex_dir.exists()


def test_include_overrides(tmp_path: Path) -> None:
    paths = _paths(tmp_path)

    res = install_overtone(paths, link_cli=False, include_claude=True, include_codex=False)
    assert res["claude_code"] and res["codex_cli"] is None
    assert "overtone" in _claude(paths)["mcpServers"]
    assert not paths.codex_dir.exists()


def test_cli_passes_agent_paths_and_prints_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = _paths(tmp_path)
    _seed_agents(paths)
    argv = [
        "--install-dir", str(paths.install_dir),
        "--config-dir", str(paths.config_dir),
        "--bin-dir", str(paths.bin_dir),
        "--gemini-config-dir", str(paths.gemini_config_dir),
        "--claude-config-file", str(paths.claude_config_file),
        "--claude-dir", str(paths.claude_dir),
        "--codex-dir", str(paths.codex_dir),
    ]

    assert cli.main(["install", "--no-cli-link", *argv]) == 0
    out = capsys.readouterr().out
    assert str(paths.claude_config_file) in out and str(paths.codex_config_file) in out

    assert cli.main(["status", "--no-auth-check", *argv]) == 0
    out = capsys.readouterr().out
    assert "Claude Code integration:" in out and "Codex CLI integration:" in out


AGENTS = ("claude_code", "codex_cli")


def _cli_path_args(paths: OvertonePaths) -> list[str]:
    return [
        "--install-dir", str(paths.install_dir),
        "--config-dir", str(paths.config_dir),
        "--bin-dir", str(paths.bin_dir),
        "--gemini-config-dir", str(paths.gemini_config_dir),
        "--claude-config-file", str(paths.claude_config_file),
        "--claude-dir", str(paths.claude_dir),
        "--codex-dir", str(paths.codex_dir),
    ]  # fmt: skip


def _set_integrations(paths: OvertonePaths, claude: str | None, codex: str | None) -> None:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    body = "".join(
        f"  {agent}:\n    mcp_profile: {profile}\n"
        for agent, profile in zip(AGENTS, (claude, codex))
        if profile is not None
    )
    paths.config_file.write_text(f"integrations:\n{body}" if body else "max_concurrency: 10\n", encoding="utf-8")


def _assert_profiles(paths: OvertonePaths, claude: str, codex: str) -> None:
    """MCP args, env_vars, skill content, status and manifest all agree; instruction files are untouched."""
    assert _claude(paths)["mcpServers"]["overtone"]["args"] == ["serve", "--profile", claude]
    entry = _codex(paths)["mcp_servers"]["overtone"]
    assert entry["args"] == ["serve", "--profile", codex]
    assert entry["env_vars"] == ["OVERTONE_TERMINAL_ID", "OVERTONE_SUBAGENT"]
    status = get_status(paths)
    records = load_manifest(paths)["agents"]
    for agent, profile, skill_dir in zip(AGENTS, (claude, codex), (paths.claude_skill_dir, paths.codex_skill_dir)):
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        assert "name: overtone" in text and "publish_artifact" in text
        assert ("submit_task" in text) is (profile == "full")
        assert status[agent]["mcp_profile"] == records[agent]["mcp_profile"] == profile
    assert (paths.claude_dir / "CLAUDE.md").read_text(encoding="utf-8") == "mine\n"
    assert (paths.codex_dir / "AGENTS.md").read_text(encoding="utf-8") == "mine\n"


def test_integrations_config(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    for body, expected in (
        ("", ("artifacts", "artifacts")),
        ("integrations:\n", ("artifacts", "artifacts")),
        ("integrations:\n  claude_code:\n  codex_cli: {mcp_profile: full}\n", ("artifacts", "full")),
        ("integrations:\n  claude_code: {mcp_profile: full}\n  codex_cli: {mcp_profile: full}\n", ("full", "full")),
        ("integrations:\n  claude_code: {mcp_profile: artifacts}\n", ("artifacts", "artifacts")),
    ):
        config.write_text(body, encoding="utf-8")
        cfg = load_config(config).integrations
        assert (cfg.claude_code.mcp_profile, cfg.codex_cli.mcp_profile) == expected, body


@pytest.mark.parametrize(
    "body",
    [
        "integrations:\n  claude_code: {mcp_profile: everything}\n",
        "integrations:\n  codex_cli: {mcp_profile: ''}\n",
        "integrations:\n  codex_cli: full\n",
        "integrations: [full]\n",
    ],
)
def test_invalid_integrations_are_rejected_before_registering(tmp_path: Path, body: str) -> None:
    paths = _paths(tmp_path)
    _seed_agents(paths)
    paths.config_dir.mkdir(parents=True)
    paths.config_file.write_text(body, encoding="utf-8")

    with pytest.raises(ValueError, match="integrations"):
        load_config(paths.config_file)
    with pytest.raises(ValueError, match="integrations"):
        install_overtone(paths, link_cli=False)
    assert _claude(paths) == CLAUDE_USER_CONFIG
    assert paths.codex_config_file.read_text(encoding="utf-8") == CODEX_USER_CONFIG
    assert load_manifest(paths) is None


def test_invalid_profile_argument_changes_nothing(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    with pytest.raises(ValueError, match="Claude Code"):
        install_overtone(paths, link_cli=False, claude_profile="nope")
    assert not paths.install_dir.exists() and not paths.config_file.exists()


def test_new_user_config_does_not_pin_a_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _seed_agents(paths)

    res = install_overtone(paths, link_cli=False, claude_profile="full")
    assert "# mcp_profile: artifacts" in paths.config_file.read_text(encoding="utf-8")
    assert (res["claude_code"]["mcp_profile"], res["codex_cli"]["mcp_profile"]) == ("full", "artifacts")
    # An upgrade reinstalls without flags.
    install_overtone(paths, link_cli=False)
    _assert_profiles(paths, "full", "artifacts")


@pytest.mark.parametrize(("claude", "codex"), [("artifacts", "artifacts"), ("full", "full"), ("full", "artifacts")])
def test_profile_lifecycle(tmp_path: Path, claude: str, codex: str) -> None:
    paths = _paths(tmp_path)
    _seed_agents(paths)
    _set_integrations(paths, claude, codex)

    res = install_overtone(paths, mcp_command="/opt/overtone", link_cli=False)
    assert res["warnings"] == []
    assert (res["claude_code"]["mcp_profile"], res["codex_cli"]["mcp_profile"]) == (claude, codex)
    _assert_profiles(paths, claude, codex)
    assert get_status(paths)["antigravity"]["mcp_profile"] == "full"
    codex_text = paths.codex_config_file.read_text(encoding="utf-8")

    disable_overtone(paths)
    assert get_status(paths)["claude_code"]["mcp_profile"] is None
    assert enable_overtone(paths)["warnings"] == []
    _assert_profiles(paths, claude, codex)
    assert paths.codex_config_file.read_text(encoding="utf-8") == codex_text


@pytest.mark.parametrize("disable_first", [False, True])
def test_enable_switches_profiles_from_config(tmp_path: Path, disable_first: bool) -> None:
    paths = _paths(tmp_path)
    _seed_agents(paths)
    install_overtone(paths, mcp_command="/opt/overtone", link_cli=False)
    claude = _claude(paths)
    claude["mcpServers"]["overtone"]["env"]["EXTRA"] = "1"
    paths.claude_config_file.write_text(json.dumps(claude), encoding="utf-8")
    codex_text = paths.codex_config_file.read_text(encoding="utf-8")
    paths.codex_config_file.write_text(
        codex_text.replace('env_vars = ["OVERTONE_TERMINAL_ID", ', 'startup_timeout_sec = 30\nenv_vars = ["MINE", '),
        encoding="utf-8",
    )

    for profile in ("full", "artifacts"):
        if disable_first:
            disable_overtone(paths)
        _set_integrations(paths, profile, profile)
        assert enable_overtone(paths)["warnings"] == []
        entry = _claude(paths)["mcpServers"]["overtone"]
        assert entry["args"] == ["serve", "--profile", profile] and entry["env"]["EXTRA"] == "1"
        codex = _codex(paths)["mcp_servers"]["overtone"]
        assert codex["args"] == ["serve", "--profile", profile] and codex["startup_timeout_sec"] == 30
        assert set(codex["env_vars"]) == {"MINE", "OVERTONE_TERMINAL_ID", "OVERTONE_SUBAGENT"}
        for skill_dir in (paths.claude_skill_dir, paths.codex_skill_dir):
            assert ("submit_task" in (skill_dir / "SKILL.md").read_text(encoding="utf-8")) is (profile == "full")
    assert (paths.claude_dir / "CLAUDE.md").read_text(encoding="utf-8") == "mine\n"
    assert (paths.codex_dir / "AGENTS.md").read_text(encoding="utf-8") == "mine\n"


def test_profile_priority(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _seed_agents(paths)
    _set_integrations(paths, "artifacts", None)

    # Argument over config.yaml; a config.yaml without the client keeps what was recorded.
    install_overtone(paths, link_cli=False, claude_profile="full", codex_profile="full")
    _assert_profiles(paths, "full", "full")
    install_overtone(paths, link_cli=False)
    _assert_profiles(paths, "artifacts", "full")
    enable_overtone(paths, codex_profile="artifacts")
    _assert_profiles(paths, "artifacts", "artifacts")


def test_profile_argument_for_unintegrated_agent_warns(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    assert "Codex CLI" in install_overtone(paths, link_cli=False, codex_profile="full")["warnings"][0]
    assert "Claude Code" in enable_overtone(paths, claude_profile="full")["warnings"][0]


def test_cli_profile_flags_and_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = _paths(tmp_path)
    _seed_agents(paths)
    argv = _cli_path_args(paths)

    assert cli.main(["install", "--no-cli-link", "--claude-profile", "full", *argv]) == 0
    out = capsys.readouterr().out
    assert "(server: overtone, profile: full)" in out and "(server: overtone, profile: artifacts)" in out
    _assert_profiles(paths, "full", "artifacts")

    assert cli.main(["enable", "--claude-profile", "artifacts", "--codex-profile", "full", *argv]) == 0
    _assert_profiles(paths, "artifacts", "full")

    capsys.readouterr()
    assert cli.main(["status", "--no-auth-check", *argv]) == 0
    out = capsys.readouterr().out
    assert f"overtone (enabled, profile: artifacts) -> {paths.claude_config_file}" in out
    assert f"overtone (enabled, profile: full) -> {paths.codex_config_file}" in out

    with pytest.raises(SystemExit):
        cli.main(["install", "--codex-profile", "nope", *argv])


@pytest.mark.parametrize(
    ("args", "expected"),
    [(["serve"], "full"), (["serve", "--profile=artifacts"], "artifacts"), (["serve", "--profile", "x"], None), ([], None)],
)
def test_status_reads_the_profile_from_the_registered_args(tmp_path: Path, args: list, expected: str | None) -> None:
    paths = _paths(tmp_path)
    _seed_agents(paths)
    install_overtone(paths, link_cli=False)
    claude = _claude(paths)
    claude["mcpServers"]["overtone"]["args"] = args
    paths.claude_config_file.write_text(json.dumps(claude), encoding="utf-8")
    assert get_status(paths)["claude_code"]["mcp_profile"] == expected
