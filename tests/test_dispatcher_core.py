"""Core tests: 20-agent concurrency, per-project concurrency limits, rate-limit wait/resume, SQLite recovery."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from overtone.adapters.mock import MockBehavior
from overtone.dispatcher import AgentDispatcher, _SlotLimiter
from overtone.models import TaskStatus
from overtone.waiter import WAIT_TERMINAL_STATUSES
from tests.conftest import asgi_client, make_dispatcher, make_spec, running, wait_for_statuses


async def _submit(disp: AgentDispatcher, repo: Path, task_id: str, model: str = "claude-sonnet-5-6", **kwargs) -> None:
    kwargs.setdefault("use_worktree", False)
    await disp.submit_task(task_id=task_id, purpose=task_id, repo_path=str(repo), model=model, **kwargs)


def _running_count(disp: AgentDispatcher) -> int:
    return sum(t["status"] in ("preparing", "running") for t in disp.list_tasks())


async def _wait_for_running(disp: AgentDispatcher, count: int) -> None:
    async with asyncio.timeout(5):
        while _running_count(disp) != count:
            await asyncio.sleep(0.01)


async def test_20_agents_multi_project_parallel_execution(
    tmp_path: Path, sample_git_repo: Path, second_git_repo: Path
) -> None:
    dispatcher, mock = make_dispatcher(
        tmp_path / "state", default_behavior=MockBehavior(delay_seconds=0.25), max_concurrency=20
    )
    async with running(dispatcher):
        ids = [f"p{i}" for i in range(20)]
        for i, task_id in enumerate(ids):
            await _submit(dispatcher, sample_git_repo if i < 10 else second_git_repo, task_id)
        statuses = await wait_for_statuses(dispatcher, ids, timeout=10.0)
        assert all(s["status"] == TaskStatus.COMPLETED.value for s in statuses.values())
        assert 12 <= mock.peak_concurrency <= 20
        assert mock.peak_by_project["repo-alpha"] <= 10
        assert mock.peak_by_project["repo-beta"] <= 10


async def test_per_project_concurrency_limit_enforced(
    tmp_path: Path, sample_git_repo: Path, second_git_repo: Path
) -> None:
    dispatcher, mock = make_dispatcher(
        tmp_path / "state",
        default_behavior=MockBehavior(delay_seconds=0.08),
        max_concurrency=8,
        max_concurrency_per_project=2,
    )
    async with running(dispatcher):
        ids = [f"p{i}" for i in range(12)]
        for i, task_id in enumerate(ids):
            await _submit(dispatcher, sample_git_repo if i < 6 else second_git_repo, task_id)
        statuses = await wait_for_statuses(dispatcher, ids, timeout=10.0)
        assert all(s["status"] == TaskStatus.COMPLETED.value for s in statuses.values())
        assert mock.peak_by_project["repo-alpha"] <= 2
        assert mock.peak_by_project["repo-beta"] <= 2
        # Both projects run simultaneously -> total peak > per-project cap
        assert mock.peak_concurrency >= 3


async def test_rate_limited_wait_and_auto_or_manual_resume(tmp_path: Path, sample_git_repo: Path) -> None:
    # Task 1: rate-limited with explicit reset_at shortly -> should auto-resume!
    soon = (datetime.now(timezone.utc) + timedelta(milliseconds=250)).isoformat()
    # Task 2: rate-limited without reset_at -> waits until explicit manual resume_task()!
    behaviors = {
        "rl-auto": MockBehavior(
            delay_seconds=0.02,
            outcome_status=TaskStatus.RATE_LIMITED,
            error_code="USAGE_LIMIT_REACHED",
            error_message="Hit limit",
            rate_limit_reset_at=soon,
        ),
        "rl-manual": MockBehavior(
            delay_seconds=0.02,
            outcome_status=TaskStatus.RATE_LIMITED,
            error_code="USAGE_LIMIT_REACHED",
            error_message="Hit limit (no reset time)",
            rate_limit_reset_at=None,
        ),
    }
    dispatcher, mock = make_dispatcher(tmp_path / "state", behaviors=behaviors, max_concurrency=4)
    async with running(dispatcher):
        await _submit(dispatcher, sample_git_repo, "rl-auto", max_retries=3)
        await _submit(dispatcher, sample_git_repo, "rl-manual", max_retries=3)

        # Wait until both hit rate_limited (0 blind retries!)
        st = await wait_for_statuses(
            dispatcher,
            ["rl-auto", "rl-manual"],
            stop_states={TaskStatus.RATE_LIMITED},
        )
        assert st["rl-auto"]["retry_count"] == 0
        assert st["rl-manual"]["retry_count"] == 0

        # Switch behaviors to succeed once resumed
        mock.behaviors_by_task["rl-auto"] = MockBehavior(delay_seconds=0.02, summary="Auto resumed ok")
        mock.behaviors_by_task["rl-manual"] = MockBehavior(delay_seconds=0.02, summary="Manual resumed ok")

        # rl-auto should auto-resume and complete once `soon` passes
        auto_done = await wait_for_statuses(dispatcher, ["rl-auto"], timeout=5.0)
        assert auto_done["rl-auto"]["status"] == TaskStatus.COMPLETED.value

        # rl-manual is STILL waiting cleanly until resumed explicitly
        assert dispatcher.get_task_status("rl-manual")["status"] == TaskStatus.RATE_LIMITED.value
        resumed = await dispatcher.resume_task("rl-manual")
        assert resumed["resumed"] is True
        manual_done = await wait_for_statuses(dispatcher, ["rl-manual"], timeout=5.0)
        assert manual_done["rl-manual"]["status"] == TaskStatus.COMPLETED.value


async def test_timeout_and_restart_recovery(tmp_path: Path, sample_git_repo: Path) -> None:
    d1, _ = make_dispatcher(tmp_path / "state", behaviors={"slow": MockBehavior(outcome_status=TaskStatus.TIMEOUT, retryable=True)})
    await d1.start()
    await _submit(d1, sample_git_repo, "a", "claude-fable-5-2")
    await _submit(d1, sample_git_repo, "b", "claude-opus-5-6")
    await _submit(d1, sample_git_repo, "slow", max_retries=0)

    st = await wait_for_statuses(d1, ["a", "b", "slow"])
    assert st["a"]["status"] == TaskStatus.COMPLETED.value
    assert st["b"]["status"] == TaskStatus.COMPLETED.value
    assert st["slow"]["status"] == TaskStatus.TIMEOUT.value

    # Simulate interrupted running task before restart
    d1.store.update_task("b", status=TaskStatus.RUNNING, finished_at=None)
    await d1.stop()

    async with running(make_dispatcher(tmp_path / "state")[0]) as d2:
        assert d2.get_task_status("a")["status"] == TaskStatus.COMPLETED.value
        assert d2.get_task_status("b")["error_code"] == "DISPATCHER_RESTARTED"


async def test_secondary_dispatcher_does_not_corrupt_running_tasks_under_lock(
    tmp_path: Path, sample_git_repo: Path
) -> None:
    d1, _ = make_dispatcher(tmp_path / "state", default_behavior=MockBehavior(delay_seconds=0.2))
    async with running(d1):
        await _submit(d1, sample_git_repo, "live-1")
        await wait_for_statuses(d1, ["live-1"], stop_states={TaskStatus.RUNNING}, timeout=2.0)

        # A secondary dispatcher (e.g., MCP server) starting while the primary holds scheduler.lock
        async with running(make_dispatcher(tmp_path / "state")[0]) as d2:
            assert d2._is_scheduler_owner is False
            # Primary's running task MUST remain running (NOT marked DISPATCHER_RESTARTED!)
            assert d1.get_task_status("live-1")["status"] == TaskStatus.RUNNING.value

        done = await wait_for_statuses(d1, ["live-1"], timeout=5.0)
        assert done["live-1"]["status"] == TaskStatus.COMPLETED.value


async def test_database_from_a_version_with_dependencies_stays_readable(tmp_path: Path, sample_git_repo: Path) -> None:
    old, _ = make_dispatcher(tmp_path / "state")
    for task_id in ("done", "dep-failed", "waiting"):
        old.store.create_task(
            make_spec(sample_git_repo, task_id, use_worktree=False),
            status=TaskStatus.COMPLETED,
            provider="mock",
            billing_mode="subscription",
        )
    db = old.store._conn
    db.execute("CREATE TABLE task_dependencies (task_id TEXT, depends_on_task_id TEXT)")
    db.execute("INSERT INTO task_dependencies VALUES ('waiting', 'done')")
    db.execute("ALTER TABLE tasks ADD COLUMN depends_on_json TEXT")
    db.execute("UPDATE tasks SET spec_json = json_set(spec_json, '$.depends_on', json('[]')), depends_on_json = '[]'")
    db.execute("UPDATE tasks SET status = 'dependency_failed' WHERE task_id = 'dep-failed'")
    db.execute("UPDATE tasks SET status = 'waiting_dependencies' WHERE task_id = 'waiting'")
    db.commit()
    old.store.close()

    async with running(make_dispatcher(tmp_path / "state")[0]) as disp:
        statuses = {t["task_id"]: t["status"] for t in disp.list_tasks()}
        assert statuses == {"done": "completed", "dep-failed": "dependency_failed", "waiting": "failed"}
        assert disp.get_task_status("waiting")["error_code"] == "DEPENDENCIES_REMOVED"
        assert "dependency_failed" in WAIT_TERMINAL_STATUSES
        assert (await disp.get_overview(include_live_auth=False))["agents"]["failed"] == 2
        assert disp.store.get_orchestration_graph()["nodes"]
        assert (await disp.cancel_task("dep-failed"))["cancelled"] is False

        await disp.retry_task("dep-failed")
        done = await wait_for_statuses(disp, ["dep-failed"])
        assert done["dep-failed"]["status"] == TaskStatus.COMPLETED.value


async def test_submit_api_ignores_only_an_empty_depends_on(tmp_path: Path, sample_git_repo: Path) -> None:
    disp, _ = make_dispatcher(tmp_path / "state")
    body = {"purpose": "p", "repo_path": str(sample_git_repo), "use_worktree": False}
    async with asgi_client(disp) as client:
        assert (await client.post("/api/tasks", json={**body, "depends_on": None})).status_code == 201
        assert (await client.post("/api/tasks", json={**body, "depends_on": ["x"]})).status_code == 400


async def test_raising_the_concurrency_limit_wakes_queued_tasks(tmp_path: Path, sample_git_repo: Path) -> None:
    disp, mock = make_dispatcher(
        tmp_path / "state", default_behavior=MockBehavior(delay_seconds=30), max_concurrency=1
    )
    # The poll must not be what wakes the queued workers.
    disp.config.poll_interval_seconds = 60
    async with running(disp):
        ids = ["a", "b", "c"]
        for task_id in ids:
            await _submit(disp, sample_git_repo, task_id)
        await _wait_for_running(disp, 1)
        await asyncio.sleep(0.1)
        assert _running_count(disp) == 1

        disp.set_max_concurrency(3)
        await _wait_for_running(disp, 3)
        assert mock.peak_concurrency == 3


async def test_lowering_the_limit_lets_running_tasks_finish(tmp_path: Path, sample_git_repo: Path) -> None:
    disp, _ = make_dispatcher(
        tmp_path / "state", default_behavior=MockBehavior(delay_seconds=0.3), max_concurrency=3
    )
    async with running(disp):
        first, later = ["a", "b", "c"], ["d", "e"]
        for task_id in first:
            await _submit(disp, sample_git_repo, task_id)
        await _wait_for_running(disp, 3)
        assert disp.set_max_concurrency(1)["running"] == 3
        for task_id in later:
            await _submit(disp, sample_git_repo, task_id)

        peak_of_later = 0
        async with asyncio.timeout(10):
            while any(disp.get_task_status(t)["status"] != TaskStatus.COMPLETED.value for t in first + later):
                active = [disp.get_task_status(t)["status"] in ("preparing", "running") for t in later]
                peak_of_later = max(peak_of_later, sum(active))
                await asyncio.sleep(0.01)
        assert peak_of_later == 1


async def test_slot_limiter_is_fifo_and_survives_cancellation() -> None:
    limiter = _SlotLimiter(1)
    order: list[str] = []
    release = asyncio.Event()

    async def hold(name: str) -> None:
        async with limiter:
            order.append(name)
            await release.wait()

    tasks = {name: asyncio.create_task(hold(name)) for name in "abcde"}
    await asyncio.sleep(0)
    tasks["b"].cancel()  # cancelled while waiting
    await asyncio.sleep(0)
    limiter.set_limit(2)  # grants "c" a slot ...
    tasks["c"].cancel()  # ... which it must hand on to "d" without ever running
    await asyncio.sleep(0.01)
    assert order == ["a", "d"]
    assert limiter.active == 2

    release.set()
    await asyncio.gather(*tasks.values(), return_exceptions=True)
    assert order == ["a", "d", "e"]
    assert limiter.active == 0


def test_concurrency_limit_persists_across_restart_and_is_clamped(tmp_path: Path) -> None:
    state = tmp_path / "state"
    first = make_dispatcher(state, max_concurrency=5)[0]
    assert first.max_concurrency == 5
    first.set_max_concurrency(12)
    second = make_dispatcher(state, max_concurrency=5)[0]
    assert second.max_concurrency == 12
    assert second._global_limiter.limit == 12

    for stored, expected in (("999", 20), ("0", 1), ("junk", 5)):
        first.store.set_runtime_setting("max_concurrency", stored)
        assert make_dispatcher(state, max_concurrency=5)[0].max_concurrency == expected


async def test_scheduler_owner_picks_up_a_limit_set_by_another_process(
    tmp_path: Path, sample_git_repo: Path
) -> None:
    owner, _ = make_dispatcher(
        tmp_path / "state", default_behavior=MockBehavior(delay_seconds=30), max_concurrency=1
    )
    async with running(owner):
        for task_id in ("a", "b"):
            await _submit(owner, sample_git_repo, task_id)
        await _wait_for_running(owner, 1)
        make_dispatcher(tmp_path / "state")[0].set_max_concurrency(2)
        await _wait_for_running(owner, 2)
