"""Orchestrator identity (per-session IDs, graph nodes), lifecycle, and graph filtering/pagination."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from overtone.dispatcher import AgentDispatcher
from overtone.git_worktree import resolve_current_branch
from overtone.mcp_server import _new_session_id, create_mcp_server
from overtone.models import TaskStatus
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
    assert await submit(parent_agent_id="neon", orchestrator_session_id="abc123") == "repo-alpha#abc123"
    assert await submit(parent_agent_id="reviewer", orchestrator_session_id="abc123") == "reviewer"

    plain = tmp_path / "plain"
    plain.mkdir()
    assert await submit(repo_path=str(plain), use_worktree=False) == "plain@local"

    await submit(task_id="root", orchestrator_session_id="s1")
    with pytest.raises(ValueError, match="TASK_ACTIVE"):
        await dispatcher.send_instruction(task_id="root", instruction="too early")
    dispatcher.store.update_task("root", status=TaskStatus.COMPLETED)
    follow = await dispatcher.send_instruction(task_id="root", instruction="more")
    assert follow["parent_agent_id"] == "repo-alpha#s1"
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
    assert prefix == "repo-alpha"
    assert len(session) == 6 and int(session, 16) >= 0

    # An explicit per-call ID wins and is sanitized; an unusable one falls back to the server's.
    assert await submit(first, orchestrator_session_id="1234abcd") == "repo-alpha#1234abcd"
    assert await submit(first, orchestrator_session_id=" a/b#c ") == "repo-alpha#a-b-c"
    assert await submit(first, orchestrator_session_id="#/") == a1

    monkeypatch.setenv("OVERTONE_SESSION_ID", "agy-42")
    assert await submit(server()) == "repo-alpha#agy-42"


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
    # Latest activity first.
    assert [(n["project"], n["branch_name"], n["session_id"], n["status"]) for n in nodes] == [
        ("repo-alpha", "main", "s2", "queued"),
        ("repo-alpha", "main", "s1", "queued"),
    ]


async def test_session_stays_one_orchestrator_across_branches(
    dispatcher: AgentDispatcher, sample_git_repo: Path
) -> None:
    git(sample_git_repo, "branch", "feature/a")
    git(sample_git_repo, "branch", "feature/x#1")

    async def submit(**kwargs: Any) -> str:
        result = await dispatcher.submit_task(
            purpose="p",
            repo_path=str(sample_git_repo),
            model="claude-sonnet-5-6",
            use_worktree=False,
            orchestrator_session_id="s1",
            **kwargs,
        )
        return result["parent_agent_id"]

    ids = [await submit(base_ref=ref) for ref in ("feature/a", "feature/x#1", "HEAD")]
    git(sample_git_repo, "checkout", "feature/a")
    ids.append(await submit())
    assert ids == ["repo-alpha#s1"] * 4

    (node,) = _orchestrators(dispatcher.store).values()
    assert (node["id"], node["label"], node["agent_count"]) == ("orch:repo-alpha#s1", "repo-alpha#s1", 4)
    assert (node["branch_name"], node["branches"]) == ("feature/a", ["feature/a", "main", "feature/x#1"])
    assert (node["session_id"], node["model"]) == ("s1", "gemini-4-neon")


def _store_legacy(store: DispatcherStore, task_id: str, branch: str, minute: int, **spec: Any) -> None:
    _store_task(
        store,
        task_id,
        "overtone",
        parent_agent_id=f"overtone@{branch}#s1",
        orchestrator_branch=branch,
        orchestrator_session_id="s1",
        created_at=f"2026-01-01T00:{minute:02d}:00+00:00",
        **spec,
    )


def test_legacy_per_branch_rows_merge(dispatcher: AgentDispatcher) -> None:
    store = dispatcher.store
    _store_legacy(store, "l1", "main", 1)
    _store_legacy(store, "l2", "feature/x#1", 2)
    _store_legacy(store, "l3", "user@topic#s1", 3)
    _store_legacy(store, "l4", "main", 4)
    _store_task(
        store,
        "n1",
        "overtone",
        parent_agent_id="overtone#s1",
        orchestrator_branch="feature/new",
        orchestrator_session_id="s1",
        created_at="2026-01-01T00:00:00+00:00",
    )
    # A custom ID stays as is, even if it looks generated, and a follow-up filed under it lends no branch.
    _store_task(store, "c1", "overtone", parent_agent_id="overtone@main#s1x")
    _store_task(store, "c2", "overtone", parent_agent_id="reviewer")
    _store_legacy(store, "c3", "other", 5, parent_task_id="c2")

    orch = _orchestrators(store)
    assert set(orch) == {"orch:overtone#s1", "orch:overtone@main#s1x", "orch:reviewer"}
    merged = orch["orch:overtone#s1"]
    assert (merged["label"], merged["project"], merged["agent_count"]) == ("overtone#s1", "overtone", 5)
    assert merged["branches"] == ["main", "user@topic#s1", "feature/x#1", "feature/new"]
    assert merged["branch_name"] == "main"
    custom = orch["orch:reviewer"]
    assert (custom["branch_name"], custom["branches"], custom["model"]) == (None, [], "")
    sources = {e["target"]: e["source"] for e in store.get_orchestration_graph()["edges"]}
    assert {sources[t] for t in ("l1", "l2", "l3", "l4", "n1")} == {"orch:overtone#s1"}


def _set_times(store: DispatcherStore, task_id: str, updated_at: datetime) -> None:
    with store._lock:
        store._conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (updated_at.isoformat(), task_id))
        store._conn.commit()


def _ids(graph: dict[str, Any], kind: str = "agent") -> list[str]:
    return [n["id"] for n in graph["nodes"] if n["kind"] == kind]


@pytest.fixture
def history(tmp_path: Path) -> DispatcherStore:
    """Three orchestrators: 'live' (old activity), 'recent' (ended 1h ago), 'old' (ended 3 days ago)."""
    store = DispatcherStore(tmp_path / "history.sqlite3")
    now = datetime.now(timezone.utc)
    _store_task(store, "old1", "Gamma", parent_agent_id="old", title="Fix Parser")
    _store_task(store, "r1", "beta", parent_agent_id="recent", purpose="Investigate FLAKY test")
    _store_task(store, "l1", "alpha", parent_agent_id="live")
    _store_task(store, "l2", "alpha", TaskStatus.RUNNING, parent_agent_id="live", parent_task_id="l1")
    _store_task(store, "l3", "alpha", parent_agent_id="live", model="claude-opus-5-6")
    for task_id, age in (("old1", 72), ("r1", 1), ("l1", 100), ("l2", 100), ("l3", 100)):
        _set_times(store, task_id, now - timedelta(hours=age))
    return store


def test_graph_scope_filtering(history: DispatcherStore) -> None:
    graph = history.get_orchestration_graph(scope="all")
    assert _ids(graph, "orchestrator") == ["orch:live", "orch:recent", "orch:old"]
    assert [n["lifecycle"] for n in graph["nodes"][:3]] == ["live", "ended", "ended"]
    assert all("archived_at" not in n for n in graph["nodes"])

    graph = history.get_orchestration_graph(scope="live_recent")
    assert _ids(graph, "orchestrator") == ["orch:live", "orch:recent"]

    # Active tasks bring their follow_up chain, but not unrelated finished siblings.
    graph = history.get_orchestration_graph(scope="active")
    assert _ids(graph, "orchestrator") == ["orch:live"]
    assert sorted(_ids(graph)) == ["l1", "l2"]
    assert {(e["source"], e["target"], e["relation"]) for e in graph["edges"]} == {
        ("orch:live", "l1", "delegated"),
        ("l1", "l2", "follow_up"),
    }
    # Orchestrator stats still cover all of its tasks.
    assert graph["nodes"][0]["agent_count"] == 3

    with pytest.raises(ValueError, match="scope"):
        history.get_orchestration_graph(scope="archived")


def test_graph_project_filter_and_available_projects(history: DispatcherStore) -> None:
    graph = history.get_orchestration_graph(projects=["beta", "Gamma"])
    assert _ids(graph, "orchestrator") == ["orch:recent", "orch:old"]
    assert graph["total_orchestrators"] == 2
    assert graph["available_projects"] == ["Gamma", "alpha", "beta"]
    # Every project stays listed even when filters or pagination hide it.
    graph = history.get_orchestration_graph(scope="active", orchestrator_limit=1)
    assert graph["available_projects"] == ["Gamma", "alpha", "beta"]
    assert history.get_orchestration_graph(projects=["nope"])["nodes"] == []


@pytest.mark.parametrize(
    ("query", "tasks"),
    [
        ("parser", ["old1"]),  # title
        ("flaky", ["r1"]),  # purpose
        ("OPUS", ["l3"]),  # model
        ("R1", ["r1"]),  # task_id
        ("gamma", ["old1"]),  # project
        ("recent", ["r1"]),  # orchestrator label
        ("l2", ["l1", "l2"]),  # a match keeps its follow_up chain
        ("%", []),
    ],
)
def test_graph_search(history: DispatcherStore, query: str, tasks: list[str]) -> None:
    graph = history.get_orchestration_graph(q=query)
    assert sorted(_ids(graph)) == tasks
    assert graph["total_orchestrators"] == graph["shown_orchestrators"] == (1 if tasks else 0)


def test_graph_search_matches_session_and_branch(dispatcher: AgentDispatcher) -> None:
    store = dispatcher.store
    _store_legacy(store, "s1a", "feature/Login", 1)
    _store_legacy(store, "s1b", "main", 2)
    _store_task(store, "other", "overtone")
    for query in ("feature/login", "#s1"):
        assert sorted(_ids(store.get_orchestration_graph(q=query))) == ["s1a", "s1b"]


def test_graph_orchestrator_pagination(history: DispatcherStore) -> None:
    def page(**kwargs: Any) -> tuple[list[str], int, int, bool]:
        g = history.get_orchestration_graph(**kwargs)
        return _ids(g, "orchestrator"), g["total_orchestrators"], g["shown_orchestrators"], g["has_more"]

    assert page(orchestrator_limit=2) == (["orch:live", "orch:recent"], 3, 2, True)
    assert page(orchestrator_limit=2, orchestrator_offset=2) == (["orch:old"], 3, 1, False)
    assert page(orchestrator_limit=2, orchestrator_offset=9) == ([], 3, 0, False)
    assert page(orchestrator_limit=3) == (["orch:live", "orch:recent", "orch:old"], 3, 3, False)
    # A page holds the whole tree, and the legacy task limit is ignored.
    graph = history.get_orchestration_graph(limit=1, orchestrator_limit=1)
    assert sorted(_ids(graph)) == ["l1", "l2", "l3"]
    # Without orchestrator_limit, the legacy limit still means the newest N tasks.
    assert len(_ids(history.get_orchestration_graph(limit=2))) == 2
    for bad in ({"orchestrator_limit": 0}, {"orchestrator_offset": -1}):
        with pytest.raises(ValueError, match="INVALID_REQUEST"):
            history.get_orchestration_graph(**bad)


async def test_orchestration_api_query_params(dispatcher: AgentDispatcher) -> None:
    store = dispatcher.store
    _store_task(store, "a1", "alpha", parent_agent_id="a")
    _store_task(store, "b1", "beta", parent_agent_id="b")
    _store_task(store, "c1", "gamma", TaskStatus.RUNNING, parent_agent_id="c")
    async with asgi_client(dispatcher) as client:

        async def get(query: str) -> dict[str, Any]:
            r = await client.get(f"/api/orchestration{query}")
            assert r.status_code == 200
            return r.json()

        assert (await get(""))["total_orchestrators"] == 3
        assert sorted(_ids(await get("?project=alpha&project=beta"))) == ["a1", "b1"]
        assert _ids(await get("?scope=active")) == ["c1"]
        assert _ids(await get("?q=BETA")) == ["b1"]
        paged = await get("?orchestrator_limit=1&orchestrator_offset=1")
        assert (paged["shown_orchestrators"], paged["total_orchestrators"], paged["has_more"]) == (1, 3, True)
        assert len(_ids(await get("?limit=2"))) == 2
        for query in ("scope=x", "orchestrator_limit=0", "orchestrator_limit=x", "orchestrator_offset=-1", "limit=x"):
            assert (await client.get(f"/api/orchestration?{query}")).status_code == 400, query

        for action in ("archive", "unarchive"):
            r = await client.post(f"/api/orchestrators/{action}", json={"orchestrator_id": "orch:a"})
            assert r.status_code in (404, 405)


def test_leftover_orchestrators_table_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE orchestrators (orchestrator_id TEXT PRIMARY KEY, archived_at TEXT, updated_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO orchestrators VALUES ('orch:a', '2026-01-01', '2026-01-01')")
    store = DispatcherStore(path)
    _store_task(store, "a1", "alpha", parent_agent_id="a")
    assert _orchestrators(store)["orch:a"]["lifecycle"] == "ended"
    rows = store._conn.execute("SELECT archived_at FROM orchestrators").fetchall()
    assert [r["archived_at"] for r in rows] == ["2026-01-01"]
