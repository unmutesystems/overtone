"""Terminals hosted by the PTY sidecar must survive a restart of the dispatcher / HTTP daemon."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
import yaml
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from overtone import terminals as terminals_mod
from overtone.dispatcher import AgentDispatcher
from overtone.terminals import RemoteTerminalManager, Subscriber, TerminalManager, start_pty_daemon
from tests.conftest import make_mock_registry, make_test_config
from tests.test_terminals import alive, plain_shell, read_until, wait_until  # noqa: F401 (plain_shell is autouse)


def sidecar_pids(state_dir: Path) -> list[int]:
    """Every live sidecar of this state dir, whatever its PID file says."""
    found = []
    for entry in filter(str.isdigit, os.listdir("/proc")):
        try:
            argv = Path(f"/proc/{entry}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"overtone.pty_daemon" in argv and str(state_dir).encode() in argv and alive(int(entry)):
            found.append(int(entry))
    return found


@pytest.fixture
def state_dir(tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "state"
    path.mkdir()
    try:
        yield path
    finally:
        for sig, timeout in ((signal.SIGTERM, 8.0), (signal.SIGKILL, 2.0)):
            for pid in sidecar_pids(path):
                os.kill(pid, sig)
            deadline = time.monotonic() + timeout
            while sidecar_pids(path) and time.monotonic() < deadline:
                time.sleep(0.05)
        assert sidecar_pids(path) == []


def sidecar_dispatcher(state_dir: Path) -> AgentDispatcher:
    cfg = make_test_config(state_dir)
    return AgentDispatcher(cfg, registry=make_mock_registry(cfg)[0], pty_sidecar=True)


async def output_until(sub: Subscriber, needle: bytes, buf: bytes = b"") -> bytes:
    async with asyncio.timeout(8):
        while needle not in buf:
            item = await sub.get()
            assert isinstance(item, bytes), item
            buf += item
    return buf


def fast_close_grace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sidecar is its own process, so shorten its SIGHUP->SIGKILL grace through sitecustomize."""
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text("import overtone.terminals as t\nt.CLOSE_GRACE_SECONDS = 0.15\n")
    monkeypatch.setenv("PYTHONPATH", str(shim))


async def test_session_survives_dispatcher_restart(
    state_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fast_close_grace(tmp_path, monkeypatch)
    first = sidecar_dispatcher(state_dir)
    await first.start()
    assert first.terminals.list() == []
    assert sidecar_pids(state_dir) == []  # Only create() starts the sidecar.

    session = first.terminals.create("shell", str(tmp_path), cols=100, rows=30, title="work")
    [sidecar] = sidecar_pids(state_dir)
    assert int((state_dir / "pty_daemon.pid").read_text()) == sidecar
    assert os.getsid(sidecar) == sidecar != os.getsid(0)
    mode = (state_dir / "pty.sock").stat().st_mode
    assert stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600

    history, sub = session.attach()
    session.write(b"STATE=kept; echo be''fore $OVERTONE_TERMINAL_ID\n")
    await output_until(sub, f"before {session.terminal_id}".encode(), history)
    # `set -m` puts the job in its own process group; it also ignores SIGHUP.
    pid_file = tmp_path / "job"
    session.write(f"set -m; (trap '' HUP; exec sleep 60) & echo $! > {pid_file}\n".encode())
    await wait_until(lambda: pid_file.exists() and pid_file.read_text().strip() != "")
    job = int(pid_file.read_text())
    await first.stop()
    while isinstance(item := await asyncio.wait_for(sub.get(), 8), bytes):
        pass
    assert item is None  # Told to reconnect, not that the terminal exited.
    assert alive(session.pid) and alive(job)

    second = sidecar_dispatcher(state_dir)
    await second.start()
    try:
        assert sidecar_pids(state_dir) == [sidecar]
        [listed] = second.terminals.list()
        assert (listed["terminal_id"], listed["pid"]) == (session.terminal_id, session.pid)
        assert (listed["title"], listed["status"], listed["cols"]) == ("work", "running", 100)

        again = second.terminals.get(session.terminal_id)
        history, sub = again.attach()
        assert f"before {session.terminal_id}".encode() in history
        again.resize(120, 40)
        again.write(b"echo state=$STATE; stty size\n")
        await output_until(sub, b"40 120", await output_until(sub, b"state=kept"))
        assert second.terminals.rename(session.terminal_id, " new ").to_dict()["title"] == "new"

        closed = await second.terminals.close(session.terminal_id)
        assert closed["status"] == "exited"
        assert not Path(f"/proc/{session.pid}").exists()  # Reaped, not a zombie.
        await wait_until(lambda: not alive(job))
        while isinstance(item := await asyncio.wait_for(sub.get(), 8), bytes):
            pass
        assert item == {"type": "exit", "exit_code": closed["exit_code"]}
        again.detach(sub)
        assert second.terminals.list() == []
        with pytest.raises(ValueError, match="^TERMINAL_NOT_FOUND"):
            second.terminals.get(session.terminal_id)
    finally:
        await second.stop()


async def test_validation_errors_and_client_environment(
    state_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = RemoteTerminalManager(make_test_config(state_dir))
    for kwargs in ({"preset": "bash"}, {"cols": "80"}):
        with pytest.raises(ValueError, match="^INVALID_"):
            mgr.create(**kwargs)
    with pytest.raises(ValueError, match="^CWD_NOT_FOUND"):
        mgr.create(cwd=str(tmp_path / "missing"))
    with pytest.raises(TypeError):
        mgr.create(unknown=1)
    with pytest.raises(ValueError, match="^TERMINAL_NOT_FOUND"):
        await mgr.close("nope")
    assert sidecar_pids(state_dir) == []

    session = mgr.create()
    made = tmp_path / "made" / "nested"
    assert mgr.create(cwd=str(made), create_cwd=True).to_dict()["cwd"] == str(made)
    assert made.is_dir()
    with pytest.raises(ValueError, match="^INVALID_REQUEST"):
        session.resize(0, 40)
    with pytest.raises(ValueError, match="^INVALID_REQUEST"):
        mgr.rename(session.terminal_id, None)

    # Settings and environment come from the current client, not from when the sidecar started.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("ADDED_LATER", "yes")
    tool = tmp_path / "my-claude"
    tool.write_text('#!/bin/sh\necho "key=[$ANTHROPIC_API_KEY] added=$ADDED_LATER path=[$PYTHONPATH]"\nexit 3\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PYTHONPATH", "mine")
    mgr.config.claude_code = replace(mgr.config.claude_code, binary=str(tool))
    history, sub = mgr.create("claude").attach()
    buf = history
    while isinstance(item := await asyncio.wait_for(sub.get(), 8), bytes):
        buf += item
    assert item == {"type": "exit", "exit_code": 3}
    assert b"key=[] added=yes path=[mine]" in buf


async def test_large_output_and_slow_client(state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = RemoteTerminalManager(make_test_config(state_dir)).create()
    history, sub = session.attach()
    session.write(b"head -c 1000000 /dev/zero | tr '\\0' x; echo; echo ta''il\n")
    received = await output_until(sub, b"tail", history)
    assert received.count(b"x") >= 1_000_000
    replay, other = session.attach()
    assert b"tail" in replay and len(replay) <= terminals_mod.HISTORY_LIMIT_BYTES
    session.detach(other)

    monkeypatch.setattr(terminals_mod, "MAX_CLIENT_BACKLOG_BYTES", 1000)
    session.write(b"head -c 100000 /dev/zero | tr '\\0' y\n")
    async with asyncio.timeout(8):
        while await sub.get() is not None:
            pass


async def test_concurrent_starts_and_crash_recovery(state_dir: Path) -> None:
    # A socket file without a listener is what a crashed sidecar leaves behind.
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(str(state_dir / "pty.sock"))
    stale.close()
    await asyncio.gather(*(asyncio.to_thread(start_pty_daemon, state_dir) for _ in range(4)))
    [sidecar] = sidecar_pids(state_dir)

    mgr = RemoteTerminalManager(make_test_config(state_dir))
    session = mgr.create()
    _, sub = session.attach()
    os.kill(sidecar, signal.SIGKILL)
    async with asyncio.timeout(8):
        while await sub.get() is not None:
            pass
    assert mgr.list() == []
    assert session.attach()[1].queue.get_nowait() is None
    assert mgr.create().terminal_id == mgr.list()[0]["terminal_id"]


def test_sidecar_is_the_default_only_for_loaded_configs(state_dir: Path) -> None:
    async def manager_type(source: str, **kwargs: bool) -> type:
        cfg = replace(make_test_config(state_dir), config_source=source)
        disp = AgentDispatcher(cfg, registry=make_mock_registry(cfg)[0], **kwargs)
        disp.store.close()
        return type(disp.terminals)

    assert asyncio.run(manager_type("")) is TerminalManager
    assert asyncio.run(manager_type("config.yaml")) is RemoteTerminalManager
    assert asyncio.run(manager_type("config.yaml", pty_sidecar=False)) is TerminalManager


async def test_terminal_survives_overtone_stop_and_start(
    state_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real CLI and daemon: stopping it signals its whole process group."""
    monkeypatch.setenv("PYTHONPATH", str(Path(terminals_mod.__file__).resolve().parent.parent))
    for name in ("OVERTONE_STATE_DIR", "OVERTONE_HOST", "OVERTONE_PORT"):
        monkeypatch.delenv(name, raising=False)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"state_dir": str(state_dir), "server": {"port": port}}))
    monkeypatch.setenv("OVERTONE_CONFIG", str(config))
    base = f"http://127.0.0.1:{port}"

    async def overtone(command: str) -> dict[str, Any]:
        argv = [sys.executable, "-m", "overtone.cli", command, "--install-dir", str(tmp_path / "install"), "--json"]
        done = await asyncio.to_thread(
            subprocess.run, argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30
        )
        return json.loads(done.stdout)

    try:
        assert (await overtone("start"))["started"]
        async with httpx.AsyncClient(base_url=base) as client:
            created = (await client.post("/api/terminals", json={"cwd": str(tmp_path)})).json()
            url = f"ws://127.0.0.1:{port}/ws/terminals/{created['terminal_id']}"
            async with connect(url) as ws:
                await ws.send(b"STATE=kept; echo rea''dy\n")
                await read_until(ws, b"ready")
                stopped = await overtone("stop")
                assert stopped["stopped"] and "forced" not in stopped
                with pytest.raises(ConnectionClosed):
                    while True:
                        frame = await asyncio.wait_for(ws.recv(), 8)
                        assert isinstance(frame, bytes) or json.loads(frame)["type"] != "exit"
        assert alive(created["pid"])

        assert (await overtone("start"))["started"]
        async with httpx.AsyncClient(base_url=base) as client:
            [listed] = (await client.get("/api/terminals")).json()["terminals"]
            assert (listed["terminal_id"], listed["pid"]) == (created["terminal_id"], created["pid"])
            async with connect(url) as ws:
                await read_until(ws, b"ready")
                await ws.send(json.dumps({"type": "input", "data": "echo state=$STATE\n"}))
                await read_until(ws, b"state=kept")
                assert (await client.delete(f"/api/terminals/{created['terminal_id']}")).status_code == 200
            assert not Path(f"/proc/{created['pid']}").exists()
            assert (await client.get("/api/terminals")).json()["count"] == 0
    finally:
        await overtone("stop")
