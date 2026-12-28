"""Orchestrator identity (per-session IDs, graph nodes) and lifecycle (archive, restore, auto-reactivation)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from overtone.dispatcher import AgentDispatcher
from overtone.git_worktree import resolve_current_branch
from overtone.mcp_server import _new_session_id, create_mcp_server
from overtone.models import TaskSpec, TaskStatus, UsageInfo
from overtone.storage import DispatcherStore
from tests.conftest import asgi_client, git, make_spec, mcp_result


def _store_task(
    store: DispatcherStore, task_id: str, project: str, status: TaskStatus = TaskStatus.COMPLETED, **spec: Any
) -> None:
    values: dict[str, Any] = {"project_name": project, "use_worktree": False, "parent_agent_id": "neon", **spec}
    store.create_task(
        make_spec(values.pop("repo_path", "/nowhere"), task_id, **values),
        status=status,
        provider="mock",
        billing_mode="subscription",
    )


def _orchestrators(store: DispatcherStore) -> dict[str, dict[str, Any]]:
    return {n["id"]: n for n in store.get_orchestration_graph()["nodes"] if n["kind"] == "orchestrator"}


async def test_resolve_current_branch(tmp_path: Path, sample_git_repo: Path) -> None:
    assert await resolve_current_branch(sample_git_repo) == "main"
    git(sample_git_repo, "branch", "feature/x#1")
    assert await resolve_current_branch(sample_git_repo, "feature/x#1") == "feature/x#1"
    sha = git(sample_git_repo, "rev-parse", "--short", "HEAD")
    assert await resolve_current_branch(sample_git_repo, sha) == sha
    assert await resolve_current_branch(sample_git_repo, "no-such-ref") == "main"
    git(sample_git_repo, "checkout", "--detach")
    assert await resolve_current_branch(sample_git_repo) == sha

    plain = tmp_path / "plain"
    plain.mkdir()
    assert await resolve_current_branch(plain) == "local"
    assert await resolve_current_branch(tmp_path / "missing") == "local"


async def test_parent_agent_id_resolution_and_inheritance(
    dispatcher: AgentDispatcher, tmp_path: Path, sample_git_repo: Path
) -> None:
    async def submit(**kwargs: Any) -> str:
        kwargs.setdefault("repo_path", str(sample_git_repo))
        return (await dispatcher.submit_task(purpose="p", model="claude-sonnet-5-6", **kwargs))["parent_agent_id"]

    assert await submit() == "repo-alpha@main"
    assert await submit(parent_agent_id="") == "repo-alpha@main"
    assert await submit(parent_agent_id="neon", orchestrator_session_id="abc123") == "repo-alpha@main#abc123"
    assert await submit(parent_agent_id="reviewer", orchestrator_session_id="abc123") == "reviewer"

    plain = tmp_path / "plain"
    plain.mkdir()
    assert await submit(repo_path=str(plain), use_worktree=False) == "plain@local"

    await submit(task_id="root", orchestrator_session_id="s1")
    with pytest.raises(ValueError, match="TASK_ACTIVE"):
        await dispatcher.send_instruction(task_id="root", instruction="too early")
    dispatcher.store.update_task("root", status=TaskStatus.COMPLETED)
    follow = await dispatcher.send_instruction(task_id="root", instruction="more")
    assert follow["parent_agent_id"] == "repo-alpha@main#s1"
    spec = dispatcher.store.get_task(follow["task_id"])["spec"]
    assert (spec["orchestrator_branch"], spec["orchestrator_session_id"]) == ("main", "s1")

    _store_task(dispatcher.store, "old", "repo-alpha", repo_path=str(sample_git_repo))
    assert (await dispatcher.send_instruction(task_id="old", instruction="more"))["parent_agent_id"] == "neon"


def test_session_id_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OVERTONE_SESSION_ID", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "07d8-59ea-c0ffee")
    assert _new_session_id() == "07d859ea"
    monkeypatch.setenv("OVERTONE_SESSION_ID", "agy 42")
    assert _new_session_id() == "agy-42"
    monkeypatch.delenv("OVERTONE_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "---")
    assert len(_new_session_id()) == 6


async def test_mcp_session_ids(
    dispatcher: AgentDispatcher, sample_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OVERTONE_SESSION_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)

    def server() -> Any:
        return create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False)[0]

    async def submit(mcp: Any, **extra: str) -> str:
        args = {"purpose": "p", "repo_path": str(sample_git_repo), "use_worktree": False, **extra}
        return mcp_result(await mcp.call_tool("submit_task", args))["parent_agent_id"]

    # Each MCP server gets its own random session ID.
    first, second = server(), server()
    a1, a2, b = await submit(first), await submit(first), await submit(second)
    assert a1 == a2 != b
    prefix, session = a1.split("#")
    assert prefix == "repo-alpha@main"
    assert len(session) == 6 and int(session, 16) >= 0

    # An explicit per-call ID wins and is sanitized; an unusable one falls back to the server's.
    assert await submit(first, orchestrator_session_id="1234abcd") == "repo-alpha@main#1234abcd"
    assert await submit(first, orchestrator_session_id=" a/b#c ") == "repo-alpha@main#a-b-c"
    assert await submit(first, orchestrator_session_id="#/") == a1

    monkeypatch.setenv("OVERTONE_SESSION_ID", "agy-42")
    assert await submit(server()) == "repo-alpha@main#agy-42"


def test_graph_splits_legacy_neon_and_derives_status(tmp_path: Path) -> None:
    store = DispatcherStore(tmp_path / "db.sqlite3")
    _store_task(store, "g1", "SampleProject")
    _store_task(store, "o1", "overtone", TaskStatus.FAILED)
    _store_task(store, "o2", "overtone")
    # A follow-up counts toward its parent's orchestrator, even with another ID.
    _store_task(store, "o3", "overtone", TaskStatus.RUNNING, parent_agent_id="other", parent_task_id="o2")
    _store_task(store, "c1", "SampleProject", TaskStatus.CANCELLED, parent_agent_id="reviewer")
    _store_task(store, "c2", "overtone", TaskStatus.QUEUED, parent_agent_id="reviewer")

    orch = _orchestrators(store)
    assert set(orch) == {"orch:neon:SampleProject", "orch:neon:overtone", "orch:reviewer"}

    sample = orch["orch:neon:SampleProject"]
    assert (sample["project"], sample["status"], sample["model"]) == ("SampleProject", "completed", "gemini-4-neon")
    assert (sample["branch_name"], sample["session_id"], sample["agent_count"]) == (None, None, 1)
    over = orch["orch:neon:overtone"]
    assert (over["status"], over["agent_count"], over["running_count"]) == ("running", 3, 1)
    shared = orch["orch:reviewer"]
    assert (shared["project"], shared["status"], shared["model"]) == ("", "queued", "")

    edge = {"source": "orch:neon:overtone", "target": "o1", "relation": "delegated"}
    assert edge in store.get_orchestration_graph()["edges"]


async def test_graph_separates_sessions(dispatcher: AgentDispatcher, sample_git_repo: Path) -> None:
    for session in ("s1", "s2"):
        await dispatcher.submit_task(
            purpose="p", repo_path=str(sample_git_repo), model="claude-sonnet-5-6", orchestrator_session_id=session
        )
    nodes = _orchestrators(dispatcher.store).values()
    assert [(n["project"], n["branch_name"], n["session_id"], n["status"]) for n in nodes] == [
        ("repo-alpha", "main", "s1", "queued"),
        ("repo-alpha", "main", "s2", "queued"),
    ]


async def test_archive_api_and_auto_reactivation(dispatcher: AgentDispatcher, sample_git_repo: Path) -> None:
    store = dispatcher.store
    branch = "feature/x#1"
    git(sample_git_repo, "branch", branch)

    async def submit(task_id: str) -> None:
        await dispatcher.submit_task(
            task_id=task_id,
            purpose="p",
            repo_path=str(sample_git_repo),
            model="claude-sonnet-5-6",
            base_ref=branch,
            use_worktree=False,
            orchestrator_session_id="s1",
        )

    await submit("t1")
    node_id = "orch:repo-alpha@feature/x#1#s1"

    def node() -> dict[str, Any]:
        return _orchestrators(store)[node_id]

    assert (node()["lifecycle"], node()["archived_at"]) == ("live", None)
    assert node()["last_activity_at"] == store.get_task("t1")["updated_at"]
    await dispatcher.cancel_task("t1")
    assert node()["lifecycle"] == "ended"
    store.upsert_usage_ledger(TaskSpec.from_dict(store.get_task("t1")["spec"]), UsageInfo(input_tokens=5), "cancelled")

    events = dispatcher.subscribe()
    async with asgi_client(dispatcher) as client:

        async def post(action: str, body: Any) -> int:
            return (await client.post(f"/api/orchestrators/{action}", json=body)).status_code

        async def archive() -> None:
            assert await post("archive", {"orchestrator_id": node_id}) == 200
            assert node()["lifecycle"] == "archived" and node()["archived_at"]

        await archive()
        assert events.get_nowait()["kind"] == "orchestrator_updated"
        # Archiving keeps tasks and usage.
        assert store.get_task("t1") is not None
        assert [r["task_id"] for r in store.export_usage_ledger_rows()] == ["t1"]

        assert await post("unarchive", {"orchestrator_id": node_id}) == 200
        assert node()["lifecycle"] == "ended"
        for body in ({}, {"orchestrator_id": 3}, []):
            assert await post("archive", body) == 400
        assert await post("archive", {"orchestrator_id": "orch:nope"}) == 404

        # A resumed session submitting a task, a follow-up, or a retry reactivates the orchestrator.
        await archive()
        await submit("t2")
        assert node()["lifecycle"] == "live"
        await archive()
        await dispatcher.send_instruction(task_id="t1", instruction="more")
        assert node()["archived_at"] is None
        await archive()
        await dispatcher.retry_task("t1")
        assert node()["archived_at"] is None


def test_archive_legacy_neon_is_per_project(dispatcher: AgentDispatcher) -> None:
    store = dispatcher.store
    _store_task(store, "g1", "SampleProject")
    _store_task(store, "o1", "overtone")
    dispatcher.archive_orchestrator("orch:neon:overtone")
    nodes = _orchestrators(store)
    assert nodes["orch:neon:overtone"]["lifecycle"] == "archived"
    assert nodes["orch:neon:SampleProject"]["lifecycle"] == "ended"
    _store_task(store, "o2", "overtone", TaskStatus.QUEUED, parent_task_id="o1")
    assert _orchestrators(store)["orch:neon:overtone"]["lifecycle"] == "live"
