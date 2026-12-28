"""Tests for the storage summary, safe cleanup (library, HTTP, CLI), and individual artifact delete."""

from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from overtone.cleanup import get_storage_summary, run_storage_cleanup
from overtone.cli import main
from overtone.dispatcher import AgentDispatcher
from overtone.models import TaskStatus
from tests.conftest import asgi_client, git, make_spec


def _branches(repo: Path) -> set[str]:
    return set(git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


def _task(
    disp: AgentDispatcher,
    repo: Path,
    task_id: str,
    status: TaskStatus,
    *,
    worktree: bool = True,
    commit: bool = False,
    **spec: Any,
) -> Path:
    disp.store.create_task(make_spec(repo, task_id, **spec), status=status, provider="mock", billing_mode="subscription")
    path = disp.config.worktrees_dir / "repo-x" / task_id
    if worktree:
        path.parent.mkdir(parents=True, exist_ok=True)
        git(repo, "worktree", "add", "-b", f"agent/{task_id}", str(path))
        disp.store.update_task(task_id, worktree_path=str(path), branch_name=f"agent/{task_id}")
        if commit:
            (path / f"{task_id}.txt").write_text("work", encoding="utf-8")
            git(path, "add", ".")
            git(path, "commit", "-m", task_id)
    return path


def _upload(disp: AgentDispatcher, name: str, data: bytes = b"data", age_days: float = 0) -> Path:
    path = disp.config.state_dir / "uploads" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))
    return path


def _artifact(disp: AgentDispatcher, *, decision: str | None = None, attachment: bytes = b"") -> str:
    artifact_id = disp.publish_artifact(title="t", content="c", requires_response=True)["artifact_id"]
    if decision:
        files = [{"filename": "a.bin", "data_base64": base64.b64encode(attachment).decode()}] if attachment else []
        disp.add_artifact_response(artifact_id, decision=decision, comment="x", attachments=files)
    return artifact_id


def _clean(disp: AgentDispatcher, *targets: str, **kwargs: Any) -> dict[str, Any]:
    return run_storage_cleanup(disp.config, disp.store, targets=list(targets), **kwargs)


def test_summary_counts_each_category(dispatcher: AgentDispatcher, sample_git_repo: Path) -> None:
    _upload(dispatcher, "a.txt", b"12345")
    _artifact(dispatcher, decision="ok", attachment=b"abc")
    _artifact(dispatcher)
    _task(dispatcher, sample_git_repo, "done", TaskStatus.COMPLETED)
    _task(dispatcher, sample_git_repo, "live", TaskStatus.RUNNING)
    log = dispatcher.config.tasks_dir / "done" / "execution.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"log")

    summary = get_storage_summary(dispatcher.config, dispatcher.store)
    items = summary["items"]
    assert set(items) == {"uploads", "artifacts", "worktrees", "database", "tasks_logs"}
    assert items["uploads"] == {"count": 1, "bytes": 5}
    assert items["artifacts"] == {"count": 2, "responded_count": 1, "bytes": 3}
    assert (items["worktrees"]["count"], items["worktrees"]["removable_count"]) == (2, 1)
    assert items["worktrees"]["bytes"] > 0 and items["database"]["bytes"] > 0
    assert items["tasks_logs"] == {"count": 1, "bytes": 3}
    assert summary["total_bytes"] == sum(i["bytes"] for i in items.values())


def test_dry_run_deletes_nothing_and_matches_the_real_run(
    dispatcher: AgentDispatcher, sample_git_repo: Path
) -> None:
    upload = _upload(dispatcher, "a.txt")
    artifact_id = _artifact(dispatcher, decision="ng", attachment=b"abc")
    worktree = _task(dispatcher, sample_git_repo, "done", TaskStatus.COMPLETED)

    preview = _clean(dispatcher, "uploads", "artifacts", "worktrees", dry_run=True)
    assert upload.exists() and worktree.exists() and "agent/done" in _branches(sample_git_repo)
    assert dispatcher.get_artifact(artifact_id)
    assert preview["removed"] == {"uploads": 1, "artifacts": 1, "worktrees": 1, "branches": 1}

    real = _clean(dispatcher, "uploads", "artifacts", "worktrees")
    assert real["removed"] == preview["removed"]
    assert real["freed_bytes"] == preview["freed_bytes"] > 0
    assert not upload.exists() and not worktree.exists()
    assert _branches(sample_git_repo) == {"main"}
    with pytest.raises(ValueError, match="ARTIFACT_NOT_FOUND"):
        dispatcher.get_artifact(artifact_id)


def test_active_task_worktrees_are_protected(dispatcher: AgentDispatcher, sample_git_repo: Path) -> None:
    active = ("queued", "preparing", "running", "rate_limited")
    paths = [_task(dispatcher, sample_git_repo, name, TaskStatus(name)) for name in active]
    result = _clean(dispatcher, "worktrees")
    assert result["removed"]["worktrees"] == result["removed"]["branches"] == 0
    assert all(path.exists() for path in paths)
    assert {f"agent/{name}" for name in active} <= _branches(sample_git_repo)


def test_worktree_awaiting_reuse_is_protected(dispatcher: AgentDispatcher, sample_git_repo: Path) -> None:
    parent = _task(dispatcher, sample_git_repo, "parent", TaskStatus.COMPLETED)
    _task(dispatcher, sample_git_repo, "follow", TaskStatus.QUEUED, worktree=False, reuse_worktree_from="parent")
    assert _clean(dispatcher, "worktrees")["removed"]["worktrees"] == 0
    assert parent.exists()


def test_unmerged_and_uncommitted_work(dispatcher: AgentDispatcher, sample_git_repo: Path) -> None:
    unmerged = _task(dispatcher, sample_git_repo, "unmerged", TaskStatus.COMPLETED, commit=True)
    dirty = _task(dispatcher, sample_git_repo, "dirty", TaskStatus.COMPLETED)
    (dirty / "new.txt").write_text("precious", encoding="utf-8")
    failed = _task(dispatcher, sample_git_repo, "failed", TaskStatus.FAILED, commit=True)
    (failed / "scrap.txt").write_text("scrap", encoding="utf-8")

    result = _clean(dispatcher, "worktrees")
    assert not unmerged.exists() and not failed.exists()
    assert (dirty / "new.txt").read_text(encoding="utf-8") == "precious"
    assert _branches(sample_git_repo) == {"main", "agent/unmerged", "agent/dirty"}
    assert result["removed"] == {"uploads": 0, "artifacts": 0, "worktrees": 2, "branches": 1}

    # Once merged, a later run collects the branch whose worktree is already gone.
    git(sample_git_repo, "merge", "agent/unmerged")
    assert _clean(dispatcher, "worktrees")["removed"]["branches"] == 1
    assert _branches(sample_git_repo) == {"main", "agent/dirty"}


def test_checked_out_branch_and_locked_worktree_survive(
    dispatcher: AgentDispatcher, sample_git_repo: Path
) -> None:
    _task(dispatcher, sample_git_repo, "gone", TaskStatus.CANCELLED)
    path = dispatcher.config.worktrees_dir / "repo-x" / "gone"
    git(sample_git_repo, "worktree", "remove", str(path))
    git(sample_git_repo, "checkout", "agent/gone")
    locked = _task(dispatcher, sample_git_repo, "locked", TaskStatus.COMPLETED)
    git(sample_git_repo, "worktree", "lock", str(locked))

    result = _clean(dispatcher, "worktrees")
    assert result["removed"]["worktrees"] == result["removed"]["branches"] == 0
    assert locked.exists() and {"agent/gone", "agent/locked"} <= _branches(sample_git_repo)


def test_orphan_worktree_of_a_deleted_task_is_removed(
    dispatcher: AgentDispatcher, sample_git_repo: Path
) -> None:
    orphan = dispatcher.config.worktrees_dir / "repo-x" / "orphan"
    orphan.parent.mkdir(parents=True)
    git(sample_git_repo, "worktree", "add", "-b", "agent/orphan", str(orphan))
    result = _clean(dispatcher, "worktrees")
    assert (result["removed"]["worktrees"], result["removed"]["branches"]) == (1, 1)
    assert not orphan.exists() and _branches(sample_git_repo) == {"main"}


def test_uploads_age_filter(dispatcher: AgentDispatcher) -> None:
    old = _upload(dispatcher, "old.txt", b"old", age_days=10)
    new = _upload(dispatcher, "new.txt")
    result = _clean(dispatcher, "uploads", older_than_days=7)
    assert (result["removed"]["uploads"], result["freed_bytes"]) == (1, 3)
    assert not old.exists() and new.exists()


def test_artifact_responded_only_and_age(dispatcher: AgentDispatcher) -> None:
    done = _artifact(dispatcher, decision="ok")
    commented = _artifact(dispatcher, decision="comment")
    pending = _artifact(dispatcher)
    assert _clean(dispatcher, "artifacts", older_than_days=1)["removed"]["artifacts"] == 0
    assert _clean(dispatcher, "artifacts")["removed"]["artifacts"] == 1
    remaining = {a["artifact_id"] for a in dispatcher.list_artifacts()}
    assert remaining == {commented, pending} and done not in remaining
    assert _clean(dispatcher, "artifacts", responded_only=False)["removed"]["artifacts"] == 2


def test_invalid_arguments_delete_nothing(dispatcher: AgentDispatcher) -> None:
    upload = _upload(dispatcher, "a.txt")
    for kwargs in (
        {"targets": []},
        {"targets": ["database"]},
        {"targets": "uploads"},
        {"targets": ["uploads"], "older_than_days": -1},
        {"targets": ["uploads"], "older_than_days": True},
        {"targets": ["uploads"], "dry_run": "false"},
    ):
        with pytest.raises(ValueError, match="INVALID_REQUEST"):
            run_storage_cleanup(dispatcher.config, dispatcher.store, **kwargs)
        assert upload.exists(), kwargs


async def test_http_delete_artifact(dispatcher: AgentDispatcher) -> None:
    artifact_id = _artifact(dispatcher, decision="ok", attachment=b"abcd")
    directory = dispatcher.store.artifact_dir(artifact_id)
    assert directory.is_dir()
    events = dispatcher.subscribe()
    async with asgi_client(dispatcher) as client:
        url = f"/api/artifacts/{artifact_id}"
        r = await client.delete(url, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403 and directory.exists()

        r = await client.delete(url)
        assert r.status_code == 200
        assert r.json() == {"deleted": True, "artifact_id": artifact_id, "freed_bytes": 4}
        assert events.get_nowait() == {"kind": "artifact_updated", "artifact_id": artifact_id}
        assert not directory.exists()
        for table in ("artifacts", "artifact_responses"):
            query = f"SELECT COUNT(*) FROM {table} WHERE artifact_id = ?"
            assert dispatcher.store._conn.execute(query, (artifact_id,)).fetchone()[0] == 0

        assert (await client.get(url)).status_code == 404
        assert (await client.delete(url)).status_code == 404
        assert (await client.delete("/api/artifacts/not-an-id")).status_code == 404
        assert events.empty()


async def test_http_summary_and_cleanup(dispatcher: AgentDispatcher) -> None:
    upload = _upload(dispatcher, "a.txt")
    artifact_id = _artifact(dispatcher, decision="ok")
    events = dispatcher.subscribe()
    async with asgi_client(dispatcher) as client:
        r = await client.get("/api/storage/summary")
        assert r.status_code == 200 and r.json()["items"]["uploads"]["count"] == 1

        body = {"targets": ["uploads", "artifacts"]}
        r = await client.post("/api/storage/cleanup", json=body, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
        for bad in ({**body, "dryrun": True}, {}, {"targets": "uploads"}):
            assert (await client.post("/api/storage/cleanup", json=bad)).status_code == 400
        r = await client.post("/api/storage/cleanup", json={**body, "dry_run": True, "older_than_days": None})
        assert r.status_code == 200 and r.json()["dry_run"] is True
        assert upload.exists() and events.empty()

        r = await client.post("/api/storage/cleanup", json=body)
        assert r.status_code == 200
        assert set(r.json()) == {"dry_run", "freed_bytes", "removed", "details"}
        assert r.json()["removed"] == {"uploads": 1, "artifacts": 1, "worktrees": 0, "branches": 0}
        assert events.get_nowait() == {"kind": "artifact_updated", "artifact_id": artifact_id}
        assert not upload.exists()


def test_cli_cleanup(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OVERTONE_STATE_DIR", str(dispatcher.config.state_dir))
    upload = _upload(dispatcher, "a.txt", age_days=3)
    done = _artifact(dispatcher, decision="ok")
    pending = _artifact(dispatcher)

    assert main(["cleanup"]) == 0
    assert "Nothing deleted" in capsys.readouterr().out

    assert main(["cleanup", "--all", "--dry-run"]) == 0
    assert "Dry run" in capsys.readouterr().out
    assert upload.exists() and len(dispatcher.list_artifacts()) == 2

    assert main(["cleanup", "--uploads", "--days", "7", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"]["uploads"] == 0

    assert main(["cleanup", "--all", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"]["artifacts"] == 1
    assert not upload.exists()
    assert [a["artifact_id"] for a in dispatcher.list_artifacts()] == [pending] and pending != done

    assert main(["cleanup", "--artifacts", "--include-pending-artifacts"]) == 0
    assert dispatcher.list_artifacts() == []
    assert main(["cleanup", "--uploads", "--days", "-1"]) == 1
