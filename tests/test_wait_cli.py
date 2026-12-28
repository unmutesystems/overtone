"""Tests for `overtone wait` against a real HTTP/SSE server."""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import AsyncIterator

import pytest

from overtone import waiter as waiter_mod
from overtone.adapters.mock import MockBehavior
from overtone.cli import main
from overtone.dispatcher import AgentDispatcher
from overtone.models import TaskStatus
from overtone.waiter import WaitError, wait_for_tasks
from tests.conftest import make_dispatcher, serve, wait_for_statuses


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Daemon:
    """Restartable HTTP server in front of one dispatcher."""

    def __init__(self, tmp_path: Path, behaviors: dict[str, MockBehavior]) -> None:
        self.dispatcher = make_dispatcher(tmp_path / "state", behaviors=behaviors)[0]
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._server: AbstractAsyncContextManager[str] | None = None

    async def start_http(self) -> None:
        self._server = serve(self.dispatcher, self.port)
        await self._server.__aenter__()

    async def stop_http(self) -> None:
        if self._server is not None:
            server, self._server = self._server, None
            await server.__aexit__(None, None, None)

    async def submit(self, task_id: str, repo: Path) -> None:
        await self.dispatcher.submit_task(
            task_id=task_id,
            purpose=f"Task {task_id}",
            repo_path=str(repo),
            model="claude-sonnet-5-6",
            read_only=True,
        )

    async def wait_subscribed(self) -> None:
        async with asyncio.timeout(5):
            while not self.dispatcher._subscribers:
                await asyncio.sleep(0.01)


@asynccontextmanager
async def running_daemon(tmp_path: Path, behaviors: dict[str, MockBehavior]) -> AsyncIterator[Daemon]:
    daemon = Daemon(tmp_path, behaviors)
    await daemon.dispatcher.start()
    try:
        await daemon.start_http()
        yield daemon
    finally:
        await daemon.stop_http()
        await daemon.dispatcher.stop()


async def run_cli(daemon_url: str, tmp_path: Path, *args: str) -> int:
    config = tmp_path / "cli-config.yaml"
    port = daemon_url.rsplit(":", 1)[1]
    config.write_text(f"server:\n  host: 127.0.0.1\n  port: {port}\n", encoding="utf-8")
    return await asyncio.to_thread(main, ["--config", str(config), "wait", *args])


@pytest.fixture(autouse=True)
def _fast_reconnect_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    fast = SimpleNamespace(
        timeout=asyncio.timeout,
        get_running_loop=asyncio.get_running_loop,
        sleep=lambda delay: asyncio.sleep(delay / 10),
    )
    monkeypatch.setattr(waiter_mod, "asyncio", fast)


@pytest.fixture(autouse=True)
def _no_server_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OVERTONE_HOST", raising=False)
    monkeypatch.delenv("OVERTONE_PORT", raising=False)


async def test_completed_unknown_and_unreachable(
    tmp_path: Path, sample_git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    async with running_daemon(tmp_path, {}) as daemon:
        await daemon.submit("done-1", sample_git_repo)
        await wait_for_statuses(daemon.dispatcher, ["done-1"])
        daemon.dispatcher.subscribe = lambda: pytest.fail("SSE must not be opened")  # type: ignore[method-assign]

        assert await run_cli(daemon.url, tmp_path, "done-1", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["timed_out"] is False
        [task] = payload["tasks"]
        assert task["status"] == "completed"
        assert task["title"] and task["model"]
        assert task["duration_seconds"] is not None

        assert await run_cli(daemon.url, tmp_path, "done-1") == 0
        out = capsys.readouterr().out
        assert "done-1  completed" in out and "duration=" in out

        for unknown in ("nope", "a/b"):
            assert await run_cli(daemon.url, tmp_path, unknown) == 1
            assert "not found" in capsys.readouterr().err

    assert await run_cli(f"http://127.0.0.1:{_free_port()}", tmp_path, "nope") == 1
    assert "Cannot reach the Overtone daemon" in capsys.readouterr().err


async def test_live_completion_over_sse_wakes_any_then_all(tmp_path: Path, sample_git_repo: Path) -> None:
    behaviors = {"fast": MockBehavior(delay_seconds=0.05), "slow": MockBehavior(delay_seconds=0.3)}
    async with running_daemon(tmp_path, behaviors) as daemon:
        await daemon.submit("fast", sample_git_repo)
        await daemon.submit("slow", sample_git_repo)

        for mode in ("any", "all"):
            outcome = await wait_for_tasks(daemon.url, ["fast", "slow"], mode=mode, timeout=10)
            assert not outcome.timed_out
            fast, slow = outcome.tasks
            assert fast["status"] == "completed"
            assert slow["terminal"] is (mode == "all")


async def test_rate_limited_exits_early(
    tmp_path: Path, sample_git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    behaviors = {
        "limited": MockBehavior(
            delay_seconds=0.1,
            outcome_status=TaskStatus.RATE_LIMITED,
            error_code="USAGE_LIMIT_REACHED",
            error_message="limit",
        )
    }
    async with running_daemon(tmp_path, behaviors) as daemon:
        await daemon.submit("limited", sample_git_repo)

        assert await run_cli(daemon.url, tmp_path, "limited", "--timeout", "10") == 0
        out = capsys.readouterr().out
        assert "limited  rate_limited" in out
        assert "error_code=USAGE_LIMIT_REACHED" in out


async def test_recovers_after_sse_disconnect(tmp_path: Path, sample_git_repo: Path) -> None:
    behaviors = {"dropped": MockBehavior(delay_seconds=0.2)}
    async with running_daemon(tmp_path, behaviors) as daemon:
        await daemon.submit("dropped", sample_git_repo)
        waiting = asyncio.create_task(wait_for_tasks(daemon.url, ["dropped"], timeout=15))
        await daemon.wait_subscribed()

        await daemon.stop_http()
        # Finishes while nothing is listening, so only the state re-check can notice.
        await wait_for_statuses(daemon.dispatcher, ["dropped"])
        assert not waiting.done()
        await daemon.start_http()

        outcome = await waiting
        assert not outcome.timed_out
        assert outcome.tasks[0]["status"] == "completed"


async def test_gives_up_when_daemon_stays_down(tmp_path: Path, sample_git_repo: Path) -> None:
    behaviors = {"orphan": MockBehavior(delay_seconds=30)}
    async with running_daemon(tmp_path, behaviors) as daemon:
        await daemon.submit("orphan", sample_git_repo)
        waiting = asyncio.create_task(wait_for_tasks(daemon.url, ["orphan"], timeout=15, reconnect_grace=0.1))
        await daemon.wait_subscribed()
        await daemon.stop_http()

        with pytest.raises(WaitError, match="Lost connection"):
            await waiting


async def test_timeout_reports_current_status_and_exits_124(
    tmp_path: Path, sample_git_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    async with running_daemon(tmp_path, {"hang": MockBehavior(delay_seconds=30)}) as daemon:
        await daemon.submit("hang", sample_git_repo)
        await wait_for_statuses(daemon.dispatcher, ["hang"], stop_states={TaskStatus.RUNNING})

        assert await run_cli(daemon.url, tmp_path, "hang", "--timeout", "0.2", "--json") == 124
        payload = json.loads(capsys.readouterr().out)
        assert payload["timed_out"] is True
        assert payload["tasks"][0]["status"] == "running"
        assert payload["tasks"][0]["duration_seconds"] is None
