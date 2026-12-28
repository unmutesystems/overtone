"""Sidecar process that hosts the PTY terminals, so that they survive a restart of the Overtone HTTP/MCP daemon.

RemoteTerminalManager (overtone.terminals, which also documents the wire protocol) starts it on demand with
`python -m overtone.pty_daemon --state-dir DIR`. It listens on DIR/pty.sock, which only the owner can open, and holds a
lock on DIR/pty_daemon.pid while it runs. SIGTERM hangs up all terminals and stops it.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import os
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

from overtone.config import DispatcherConfig
from overtone.terminals import (
    FRAME_HEADER,
    PTY_PID_NAME,
    PTY_SOCKET_NAME,
    TerminalManager,
    connect_pty_daemon,
    data_frame,
    json_frame,
)

logger = logging.getLogger("overtone.pty_daemon")

# How long to wait for a sidecar that is starting or shutting down. Shorter than PTY_START_TIMEOUT_SECONDS.
LOCK_TIMEOUT_SECONDS = 12.0


async def _read_frame(reader: asyncio.StreamReader) -> bytes:
    _, size = FRAME_HEADER.unpack(await reader.readexactly(FRAME_HEADER.size))
    return await reader.readexactly(size)


class PtyServer:
    def __init__(self, manager: TerminalManager) -> None:
        self.manager = manager

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = json.loads(await _read_frame(reader))
            op = request.pop("op")
            if op == "attach":
                await self._stream(request["terminal_id"], reader, writer)
                return
            data = await _read_frame(reader) if op == "write" else b""
            writer.write(json_frame({"ok": True, "result": await self._run(op, request, data)}))
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # The client is gone, or only probed whether the sidecar is running.
        except Exception as exc:
            if not isinstance(exc, ValueError):
                logger.exception("Request failed")
                exc = RuntimeError(f"PTY_DAEMON_ERROR: {exc!r}")
            writer.write(json_frame({"ok": False, "error": str(exc)}))
        finally:
            writer.close()

    async def _run(self, op: str, params: dict[str, Any], data: bytes) -> Any:
        manager = self.manager
        if op == "list":
            return manager.list()
        if op == "spawn":
            return manager.spawn(**params).to_dict()
        if op == "refresh_branches":
            await manager.refresh_branches()
            return None
        if op == "close":
            return await manager.close(params["terminal_id"])
        if op == "rename":
            return manager.rename(params["terminal_id"], params["title"]).to_dict()

        session = manager.get(params["terminal_id"])
        if op == "write":
            session.write(data)
            return None
        if op == "resize":
            session.resize(params["cols"], params["rows"])
        elif op == "refresh_branch":
            await session.refresh_branch()
        elif op != "get":
            raise ValueError(f"INVALID_REQUEST: the running PTY sidecar does not support '{op}'.")
        return session.to_dict()

    async def _stream(self, terminal_id: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session = self.manager.get(terminal_id)
        history, sub = session.attach()

        async def send_output() -> None:
            writer.write(json_frame({"ok": True, "result": None}) + data_frame(history))
            while True:
                await writer.drain()
                item = await sub.get()
                if item is None:  # The client is too slow; it treats the closed connection as such.
                    return
                writer.write(data_frame(item) if isinstance(item, bytes) else json_frame(item))
                if isinstance(item, dict) and item.get("type") == "exit":
                    await writer.drain()
                    return

        # The client sends nothing more, so read() returns only when it disconnects.
        tasks = [asyncio.create_task(send_output()), asyncio.create_task(reader.read())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            session.detach(sub)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _serve(state_dir: Path, listener: socket.socket) -> None:
    # spawn() receives resolved commands and environments, so no other setting is used here.
    manager = TerminalManager(DispatcherConfig(state_dir=state_dir))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    server = await asyncio.start_unix_server(PtyServer(manager).handle, sock=listener)
    logger.info("PTY sidecar listening (pid=%d)", os.getpid())
    await stop.wait()
    # From here on, a client that needs a terminal starts a new sidecar, which waits for our lock.
    (state_dir / PTY_SOCKET_NAME).unlink(missing_ok=True)
    server.close()
    await manager.close_all()
    logger.info("PTY sidecar stopped (pid=%d)", os.getpid())


def _acquire_lock(state_dir: Path) -> int | None:
    """Lock the PID file. None if another sidecar is already accepting connections."""
    # The file is never deleted: a lock on an unlinked file would not keep a second sidecar out.
    fd = os.open(state_dir / PTY_PID_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            pass
        if (probe := connect_pty_daemon(state_dir)) is not None:
            probe.close()
            os.close(fd)
            return None
        if time.monotonic() > deadline:
            raise TimeoutError("Another PTY sidecar holds the lock but does not accept connections.")
        time.sleep(0.05)


def _listen(path: Path) -> socket.socket:
    path.unlink(missing_ok=True)  # We hold the lock, so this is left over from a crash.
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o177)  # Never expose the socket, not even until a chmod.
    try:
        listener.bind(str(path))
    finally:
        os.umask(old_umask)
    listener.listen(128)
    return listener


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m overtone.pty_daemon", description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    state_dir = parser.parse_args().state_dir.resolve()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    lock_fd = _acquire_lock(state_dir)
    if lock_fd is None:
        return 0
    listener = _listen(state_dir / PTY_SOCKET_NAME)

    # The launcher exits once clients can connect; the child inherits the lock and the listening socket.
    pid = os.fork()
    if pid:
        os.ftruncate(lock_fd, 0)
        os.write(lock_fd, f"{pid}\n".encode("ascii"))
        os._exit(0)
    os.setsid()
    try:
        asyncio.run(_serve(state_dir, listener))
    finally:
        os.ftruncate(lock_fd, 0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
