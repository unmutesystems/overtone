"""Tests for Overtone lifecycle CLI (install, enable, disable, status, uninstall) and manifest safety."""

from __future__ import annotations

import json
from pathlib import Path

from overtone.adapters.mock import MockBehavior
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
