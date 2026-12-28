"""Tests for Git worktree isolation, send_instruction reuse, and MCP tools under namespace 'overtone'."""

from __future__ import annotations

from pathlib import Path

from overtone.adapters.mock import MockBehavior
from overtone.mcp_server import create_mcp_server
from overtone.models import TaskStatus
from tests.conftest import make_dispatcher, mcp_result, running, wait_for_statuses


async def test_parallel_git_worktree_isolation_preserves_dirty_main_tree(
    tmp_path: Path, sample_git_repo: Path
) -> None:
    (sample_git_repo / "app.py").write_text("def greet():\n    return 'dirty-local-wip'\n", encoding="utf-8")
    (sample_git_repo / "untracked_notes.txt").write_text("do not touch me\n", encoding="utf-8")

    behaviors = {
        f"wt-{i}": MockBehavior(write_file_rel=f"module_{i}.py", write_file_content=f"VALUE = {i}\n", commit_changes=True)
        for i in range(4)
    }
    dispatcher, _ = make_dispatcher(tmp_path / "state", behaviors=behaviors)
    async with running(dispatcher):
        for i in range(4):
            await dispatcher.submit_task(
                task_id=f"wt-{i}",
                purpose=f"Implement module {i}",
                repo_path=str(sample_git_repo),
                model="claude-sonnet-5-6",
                use_worktree=True,
            )

        statuses = await wait_for_statuses(dispatcher, [f"wt-{i}" for i in range(4)])
        assert all(s["status"] == TaskStatus.COMPLETED.value for s in statuses.values())

        assert "dirty-local-wip" in (sample_git_repo / "app.py").read_text(encoding="utf-8")
        assert (sample_git_repo / "untracked_notes.txt").read_text(encoding="utf-8") == "do not touch me\n"
        for i in range(4):
            assert not (sample_git_repo / f"module_{i}.py").exists()
            res = dispatcher.get_result(f"wt-{i}")
            assert res["branch_name"] == f"agent/wt-{i}"
            assert Path(res["worktree_path"]).exists()
            assert len(res["commits"]) == 1


async def test_mcp_server_named_overtone_exposes_all_tools(tmp_path: Path, sample_git_repo: Path) -> None:
    dispatcher, _ = make_dispatcher(tmp_path / "state")
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False)
    assert mcp.name == "overtone"

    async with running(dispatcher):
        expected = {
            "submit_task", "list_tasks", "get_task_status", "get_result", "send_instruction",
            "cancel_task", "retry_task", "resume_task", "get_usage", "list_models",
        }
        assert expected <= {t.name for t in await mcp.list_tools()}

        args = {"purpose": "MCP smoke", "repo_path": str(sample_git_repo), "model": "claude-sonnet-5-6", "use_worktree": False}
        task_id = mcp_result(await mcp.call_tool("submit_task", args))["task_id"]
        await wait_for_statuses(dispatcher, [task_id])
        await mcp.call_tool("list_tasks", {})
        await mcp.call_tool("get_task_status", {"task_id": task_id})
        await mcp.call_tool("get_result", {"task_id": task_id})
        await mcp.call_tool("get_usage", {"include_live_auth": False})
