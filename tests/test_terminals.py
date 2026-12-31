"""Tests for PTY terminals, terminal WebSocket, uploads, and notification hook SSE."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from overtone import terminals as terminals_mod
from overtone.config import AgyCliConfig
from overtone.dispatcher import AgentDispatcher
from tests.conftest import asgi_client, git, make_dispatcher, make_test_config, running, serve


@pytest.fixture(autouse=True)
def plain_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep the developer's shell rc files out of the tests.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/sh")
    # Jobs that ignore SIGHUP are only SIGKILLed once the grace period is over.
    monkeypatch.setattr(terminals_mod, "CLOSE_GRACE_SECONDS", 0.15)


@pytest_asyncio.fixture
async def dispatcher(tmp_path: Path) -> AsyncIterator[AgentDispatcher]:
    async with running(make_dispatcher(tmp_path / "state")[0]) as disp:
        yield disp


@pytest_asyncio.fixture
async def base_url(dispatcher: AgentDispatcher) -> AsyncIterator[str]:
    async with serve(dispatcher) as url:
        yield url


async def wait_until(predicate, timeout: float = 8.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


async def read_until(ws, needle: bytes, timeout: float = 8.0) -> bytes:
    buf = b""
    async with asyncio.timeout(timeout):
        while needle not in buf:
            frame = await ws.recv()
            if isinstance(frame, bytes):
                buf += frame
    return buf


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            return fh.read().rsplit(b")", 1)[1].split()[0] != b"Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


async def test_pty_io_resize_history_and_exit(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    mgr = dispatcher.terminals
    session = mgr.create("shell", str(tmp_path), cols=100, rows=30)
    session.write(b"pwd; stty size; echo id=$OVERTONE_TERMINAL_ID\n")
    await wait_until(lambda: f"id={session.terminal_id}".encode() in session.history)
    assert str(tmp_path).encode() in session.history
    assert b"30 100" in session.history

    session.resize(120, 40)
    session.write(b"stty size\n")
    await wait_until(lambda: b"40 120" in session.history)
    with pytest.raises(ValueError):
        session.resize(0, 40)

    session.write(b"exit 3\n")
    await asyncio.wait_for(session.exited.wait(), 8)
    assert session.exit_code == 3
    history, sub = session.attach()
    assert b"40 120" in history
    assert await sub.get() == {"type": "exit", "exit_code": 3}
    await mgr.close(session.terminal_id)
    assert mgr.list() == []


async def test_history_is_a_bounded_ring(dispatcher: AgentDispatcher) -> None:
    session = dispatcher.terminals.create()
    # Multi-byte output, so that trimming has to respect UTF-8 character boundaries.
    session.write("yes あ | head -c 200000; echo; echo ta''il\n".encode())
    await wait_until(lambda: b"tail" in session.history)
    assert len(session.history) <= terminals_mod.HISTORY_LIMIT_BYTES
    assert session.history[0] & 0xC0 != 0x80


def test_private_modes_are_tracked() -> None:
    modes = terminals_mod.PrivateModes()
    modes.feed(b"\x1b[?1049h\x1b[?25l\x1b[?1002;1006h text \x1b[?2004h\x1b[?1004h\x1b[?1004l\x1b[?2026$p\x1b[4h")
    assert modes.alt_screen
    assert modes.restore_sequence() == b"\x1b[?1049h\x1b[?1002h\x1b[?1006h\x1b[?2004h"
    modes.feed(b"\x1b[?1049l\x1b[?1002l")
    assert not modes.alt_screen
    assert modes.restore_sequence() == b"\x1b[?1006h\x1b[?2004h"
    modes.feed(b"\x1bc")  # RIS
    assert modes.restore_sequence() == b""

    for mode in (47, 1047, 1049, 1000, 1002, 1003, 1004, 1006, 2004):
        modes.feed(b"\x1b[?%dh" % mode)
        assert modes.restore_sequence() == b"\x1b[?%dh" % mode
        assert modes.alt_screen == (mode in (47, 1047, 1049))
        modes.feed(b"\x1b[?%dl" % mode)
        assert modes.restore_sequence() == b""


def test_private_modes_split_across_chunks() -> None:
    enable, disable = b"a\x1b[?1049;2004hb", b"a\x1b[?1049;2004lb"
    for cut in range(len(enable) + 1):
        modes = terminals_mod.PrivateModes()
        modes.feed(enable[:cut])
        modes.feed(enable[cut:])
        assert modes.restore_sequence() == b"\x1b[?1049h\x1b[?2004h", cut
        modes.feed(disable[:cut])
        modes.feed(disable[cut:])
        assert modes.restore_sequence() == b"", cut
    for byte in enable:
        modes.feed(bytes([byte]))
    assert modes.alt_screen


async def start_script(dispatcher: AgentDispatcher, tmp_path: Path, script: str) -> terminals_mod.TerminalSession:
    """Runs `script` without echoing it, so that the history holds nothing but its output."""
    path = tmp_path / "script.sh"
    path.write_text(script, encoding="utf-8")
    session = dispatcher.terminals.create("shell", str(tmp_path))
    session.write(b"exec sh ./script.sh\n")
    return session


async def test_truncated_alt_screen_history_restores_modes_only(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    session = await start_script(
        dispatcher,
        tmp_path,
        r"""
        printf '\033[?1049h\033[?2004h\033[?1003h\033[?1006hframe'; read _
        yes diff | head -c 200000; printf last; touch drawn; read _
        printf 'final words'; exit 0
        """,
    )
    await wait_until(lambda: b"frame" in session.history)
    assert b"\x1b[?1049h" in session.history  # Nothing was cut yet, so the replay is complete.
    session.write(b"\n")
    restore = b"\x1b[?1049h\x1b[?2004h\x1b[?1003h\x1b[?1006h"
    await wait_until(lambda: (tmp_path / "drawn").exists() and session.history == restore)
    history, sub = session.attach()
    assert history == restore
    session.detach(sub)

    # Nobody redraws the screen of an exited session, so its last output is replayed.
    session.write(b"\n")
    await asyncio.wait_for(session.exited.wait(), 8)
    history, _ = session.attach()
    assert history.endswith(b"final words")
    assert b"diff" in history
    assert 100_000 < len(history) <= terminals_mod.HISTORY_LIMIT_BYTES


async def test_truncated_normal_history_restores_modes_within_the_limit(
    dispatcher: AgentDispatcher, tmp_path: Path
) -> None:
    session = await start_script(
        dispatcher,
        tmp_path,
        r"""
        printf '\033[?2004h\033[?1049h\033[?1049l'
        yes あ | tr -d '\n' | head -c 200001; printf tail; read _
        """,
    )
    restore = b"\x1b[?2004h"
    limit = terminals_mod.HISTORY_LIMIT_BYTES
    await wait_until(lambda: session.history.endswith(b"tail"))
    # Each echoed byte shifts the cut by one, across every position within a three-byte character.
    for end in (b"tail", b"tailx", b"tailxx"):
        await wait_until(lambda: session.history.endswith(end))
        history = session.history
        assert history.startswith(restore)
        assert limit - 3 < len(history) <= limit
        assert history[len(restore)] & 0xC0 != 0x80
        history.decode()
        session.write(b"x")


async def test_close_and_stop_kill_background_jobs(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    async def start_job(name: str) -> tuple[terminals_mod.TerminalSession, int]:
        pid_file = tmp_path / name
        session = dispatcher.terminals.create()
        # `set -m` puts the job in its own process group; it also ignores SIGHUP.
        session.write(f"set -m; (trap '' HUP; exec sleep 60) & echo $! > {pid_file}\n".encode())
        await wait_until(lambda: pid_file.exists() and pid_file.read_text().strip() != "")
        return session, int(pid_file.read_text())

    first, first_job = await start_job("first")
    second, second_job = await start_job("second")
    assert os.getpgid(first_job) != first.pid

    await dispatcher.terminals.close(first.terminal_id)
    await wait_until(lambda: not alive(first_job) and not alive(first.pid))
    assert alive(second_job)

    await dispatcher.stop()
    await wait_until(lambda: not alive(second_job) and not alive(second.pid))
    assert dispatcher.terminals.list() == []


async def test_create_validation_presets_and_env(
    dispatcher: AgentDispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = dispatcher.terminals
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    for kwargs in ({"preset": "bash"}, {"cwd": str(tmp_path / "missing")}, {"cols": "80"}):
        with pytest.raises(ValueError):
            mgr.create(**kwargs)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("claude", "codex", "agy"):
        (bin_dir / name).write_text(f'#!/bin/sh\necho "{name}-ran key=[$ANTHROPIC_API_KEY] argc=$# args=[$*]"\n')
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    for name in ("claude", "codex", "agy"):
        session = mgr.create(name)
        await asyncio.wait_for(session.exited.wait(), 8)
        args = ["--settings", '{"altScreenMode": "always"}'] if name == "agy" else []
        assert f"{name}-ran key=[] argc={len(args)} args=[{' '.join(args)}]".encode() in session.history


async def test_websocket_stream_and_reconnect(base_url: str) -> None:
    ws_base = base_url.replace("http://", "ws://")
    async with httpx.AsyncClient(base_url=base_url) as client:
        created = await client.post("/api/terminals", json={"preset": "shell"})
        assert created.status_code == 201
        tid = created.json()["terminal_id"]
        url = f"{ws_base}/ws/terminals/{tid}"

        async with connect(url, origin=base_url) as ws:
            await ws.send(json.dumps({"type": "resize", "cols": 111, "rows": 33}))
            await ws.send(b"stty size\n")
            await read_until(ws, b"33 111")
            await ws.send(json.dumps({"type": "input", "data": "echo mar''ker-1\n"}))
            await read_until(ws, b"marker-1")
            await ws.send("not json")
            async with asyncio.timeout(8):
                while True:
                    frame = await ws.recv()
                    if isinstance(frame, str):
                        assert json.loads(frame)["type"] == "error"
                        break
            # A ping is answered and leaves the session usable.
            await ws.send(json.dumps({"type": "ping"}))
            async with asyncio.timeout(8):
                while isinstance(frame := await ws.recv(), bytes):
                    pass
            assert json.loads(frame) == {"type": "pong"}
            await ws.send(b"echo af''ter-ping\n")
            await read_until(ws, b"after-ping")

        async with connect(url) as ws:
            await read_until(ws, b"marker-1")  # replayed from the ring buffer
            resized = await client.post(f"/api/terminals/{tid}/resize", json={"cols": 90, "rows": 20})
            assert resized.json()["cols"] == 90
            assert (await client.get("/api/terminals")).json()["count"] == 1
            assert (await client.delete(f"/api/terminals/{tid}")).status_code == 200
            frames = []
            with pytest.raises(ConnectionClosed):
                async with asyncio.timeout(8):
                    while True:
                        frames.append(await ws.recv())
            assert any(isinstance(f, str) and json.loads(f)["type"] == "exit" for f in frames)

        assert (await client.delete(f"/api/terminals/{tid}")).status_code == 404
        async with connect(url) as ws:
            with pytest.raises(ConnectionClosed) as closed:
                await ws.recv()
            assert closed.value.rcvd.code == 4404


async def test_cross_site_requests_are_rejected(
    dispatcher: AgentDispatcher, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    monkeypatch.setattr(dispatcher.config, "server", replace(dispatcher.config.server, public_url="https://overtone.example.ts.net"))
    ws_url = base_url.replace("http://", "ws://") + "/ws/terminals/anything"
    with pytest.raises(InvalidStatus):
        async with connect(ws_url, origin="https://evil.example"):
            pass
    async with httpx.AsyncClient(base_url=base_url) as client:
        evil = {"Origin": "https://evil.example"}
        rebound = {"Host": "evil.example", "Origin": "http://evil.example"}
        tauri = [{"Origin": o} for o in ("tauri://localhost", "http://tauri.localhost", "https://tauri.localhost")]
        for headers in (evil, rebound, {"Origin": "null"}, *tauri):
            assert (await client.post("/api/terminals", json={}, headers=headers)).status_code == 403
        assert (await client.post("/api/terminals", content=b"{}")).status_code == 400
        assert (await client.get("/api/terminals")).json()["count"] == 0
        public = {"Host": "overtone.example.ts.net", "Origin": "https://overtone.example.ts.net"}
        assert (await client.get("/api/terminals", headers=public)).status_code == 200


async def test_uploads_keep_bytes_and_names_and_guard_size(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads = dispatcher.config.state_dir / "uploads"
    data = "text \u65e5\u672c\u8a9e\r\n".encode() + bytes(range(256))
    encoded = base64.b64encode(data).decode()
    async with asgi_client(dispatcher) as client:

        async def upload(**payload: object) -> httpx.Response:
            return await client.post("/api/terminals/uploads", json=payload)

        for filename, mime_type, saved_as in (
            ("../../my shot;rm.png", None, "my_shot_rm.png"),
            ("logs.v2.tar.gz", "application/gzip", "logs.v2.tar.gz"),
            ("a" * 100 + ".tar.gz", None, "a" * 80 + ".tar.gz"),
            ("Makefile", "text/plain", "Makefile"),
            (".env", None, "env"),
            ("screenshot", "image/png", "screenshot.png"),
            (None, "text/plain", "upload.txt"),
        ):
            r = await upload(filename=filename, mime_type=mime_type, content_base64=encoded)
            assert r.status_code == 201
            path = Path(r.json()["local_path"])
            assert path.parent == uploads and path.read_bytes() == data
            assert path.name.split("-", 1)[1] == saved_as

        clipboard = await upload(content_base64="data:image/png;base64,aGk=")
        assert clipboard.json()["local_path"].endswith(".png")
        assert (await upload(content_base64="!!!")).status_code == 400
        assert terminals_mod.MAX_UPLOAD_BYTES is None

        # Raw binary streaming upload (used by Web UI for arbitrarily large local files).
        streamed = await client.post(
            "/api/terminals/uploads",
            content=data,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Upload-Filename": "demo%20video.mp4",
                "X-Upload-Mime-Type": "video/mp4",
                "X-Upload-Terminal-Id": "term-orch-1",
                "X-Upload-Project-Name": "overtone",
                "X-Upload-Terminal-Title": "Focus%20Demo",
            },
        )
        assert streamed.status_code == 201
        streamed_body = streamed.json()
        streamed_path = Path(streamed_body["local_path"])
        assert streamed_path.parent == uploads and streamed_path.read_bytes() == data
        assert streamed_path.name.split("-", 1)[1] == "demo_video.mp4"
        assert (
            streamed_body["terminal_id"],
            streamed_body["project_name"],
            streamed_body["terminal_title"],
        ) == ("term-orch-1", "overtone", "Focus Demo")

        # Per-orchestrator filtering vs cross-orchestrator listing.
        scoped = (await client.get("/api/terminals/uploads?terminal_id=term-orch-1")).json()
        assert scoped["count"] == 1 and scoped["uploads"][0]["filename"] == streamed_body["filename"]
        empty_scope = (await client.get("/api/terminals/uploads?terminal_id=term-orch-other")).json()
        assert empty_scope == {"count": 0, "uploads": []}
        all_listed = (await client.get("/api/terminals/uploads")).json()
        assert all_listed["count"] > 1

        assert (
            await client.post("/api/terminals/uploads", content=b"", headers={"Content-Type": "application/octet-stream"})
        ).status_code == 400

        monkeypatch.setattr(terminals_mod, "MAX_UPLOAD_BYTES", 8)
        assert (await upload(content_base64=base64.b64encode(b"12345678").decode())).status_code == 201
        r = await upload(content_base64=base64.b64encode(b"123456789").decode())
        assert r.status_code == 413 and r.json()["error_code"] == "UPLOAD_TOO_LARGE"
        r_stream = await client.post(
            "/api/terminals/uploads",
            content=b"123456789",
            headers={"Content-Type": "application/octet-stream", "X-Upload-Filename": "big.bin"},
        )
        assert r_stream.status_code == 413 and r_stream.json()["error_code"] == "UPLOAD_TOO_LARGE"
        assert len(list(uploads.iterdir())) == 10


async def test_uploads_list_serve_and_delete(dispatcher: AgentDispatcher) -> None:
    uploads = dispatcher.config.state_dir / "uploads"
    url = "/api/terminals/uploads"
    async with asgi_client(dispatcher) as client:
        assert (await client.get(url)).json() == {"count": 0, "uploads": []}

        saved = []
        for index, filename in enumerate(("shot.PNG", "icon.svg", "page.html", "a.tar.gz")):
            r = await client.post(url, json={"filename": filename, "content_base64": "aGk="})
            saved.append(r.json())
            os.utime(saved[-1]["local_path"], (1000 + index, 1000 + index))
        (uploads / "plain name #1.webp").write_bytes(b"x")
        os.utime(uploads / "plain name #1.webp", (2000, 2000))
        (uploads / "subdir").mkdir()

        listed = (await client.get(url)).json()
        assert listed["count"] == 5
        items = listed["uploads"]
        assert [i["display_name"] for i in items] == [
            "plain name #1.webp", "a.tar.gz", "page.html", "icon.svg", "shot.PNG",
        ]
        assert [i["is_image"] for i in items] == [True, False, False, False, True]
        assert [i["mime_type"] for i in items] == [
            "image/webp", "application/gzip", "text/html", "image/svg+xml", "image/png",
        ]
        png = items[-1]
        assert png["created_at"] == "1970-01-01T00:16:40+00:00"
        assert png["size"] == 2 and png["url"] == f"{url}/{png['filename']}"
        assert {k: v for k, v in saved[0].items() if k != "created_at"} == {
            k: v for k, v in png.items() if k != "created_at"
        }
        assert items[0]["url"] == f"{url}/plain%20name%20%231.webp"

        for item in items:
            r = await client.get(item["url"])
            assert r.status_code == 200 and r.content == Path(item["local_path"]).read_bytes()
            assert r.headers["x-content-type-options"] == "nosniff"
            assert "default-src 'none'" in r.headers["content-security-policy"]
            disposition = r.headers["content-disposition"].split(";")[0]
            assert disposition == ("inline" if item["is_image"] else "attachment")
            expected = item["mime_type"] if item["is_image"] else "application/octet-stream"
            assert r.headers["content-type"] == expected

        evil = {"Origin": "https://evil.example"}
        assert (await client.delete(png["url"], headers=evil)).status_code == 403
        assert (await client.get(png["url"], headers=evil)).status_code == 403
        assert Path(png["local_path"]).exists()
        deleted = await client.delete(png["url"])
        assert deleted.json() == {"deleted": True, "filename": png["filename"], "freed_bytes": 2}
        assert not Path(png["local_path"]).exists()
        for method in ("GET", "DELETE"):
            r = await client.request(method, png["url"])
            assert r.status_code == 404 and r.json()["error_code"] == "UPLOAD_NOT_FOUND"
        assert (await client.get(url)).json()["count"] == 4


async def test_uploads_reject_traversal_and_symlinks(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    state_dir = dispatcher.config.state_dir
    uploads = state_dir / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    secret = state_dir / "secret.txt"
    secret.write_text("secret")
    (uploads / "link.txt").symlink_to(secret)
    (uploads / "subdir").mkdir()
    (uploads / "subdir" / "nested.txt").write_text("nested")

    assert terminals_mod.list_uploads(state_dir) == []
    for name in ("", ".", "..", "../secret.txt", str(secret), "subdir/nested.txt", "..\\secret.txt", "a\0b"):
        for func in (terminals_mod.resolve_upload, terminals_mod.delete_upload):
            with pytest.raises(ValueError, match="INVALID_REQUEST"):
                func(state_dir, name)

    async with asgi_client(dispatcher) as client:
        for method in ("GET", "DELETE"):
            for encoded, status in (
                ("..%2Fsecret.txt", 400),
                ("%2E%2E", 400),
                ("%2E%2E%2Fsecret.txt", 400),
                ("subdir%2Fnested.txt", 400),
                ("..%5Csecret.txt", 400),
                ("a%00b", 400),
                ("link.txt", 404),
                ("subdir", 404),
                ("a" * 300, 404),
            ):
                r = await client.request(method, f"/api/terminals/uploads/{encoded}")
                assert r.status_code == status, (method, encoded)
    assert secret.read_text() == "secret"
    assert (uploads / "link.txt").is_symlink()
    assert (uploads / "subdir" / "nested.txt").exists()


async def test_hook_event_is_forwarded_over_sse(base_url: str) -> None:
    async with httpx.AsyncClient(base_url=base_url, timeout=8) as client:
        async with client.stream("GET", "/api/stream/events") as stream:
            lines = stream.aiter_lines()
            assert await anext(lines) == "event: connected"
            r = await client.post(
                "/api/hooks/event", json={"hook_event_name": "Stop", "message": "done", "cwd": "/tmp"}
            )
            assert r.status_code == 202
            async with asyncio.timeout(8):
                async for line in lines:
                    if line == "event: notification":
                        data = json.loads((await anext(lines)).removeprefix("data: "))
                        break
        assert data["event"] == "session-stop"
        assert data["message"] == "done"
        assert (await client.post("/api/hooks/event", json={})).status_code == 400


async def test_session_metadata_and_rename(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    repo = tmp_path / "my-project"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "feature/x")
    plain = tmp_path / "plain"
    plain.mkdir()
    async with asgi_client(dispatcher) as client:
        created = (await client.post("/api/terminals", json={"cwd": f"{repo}/"})).json()
        assert created["title"] == created["project_name"] == "my-project"
        assert created["branch"] == "feature/x"
        tid = created["terminal_id"]
        other = (await client.post("/api/terminals", json={"cwd": str(plain), "title": "  custom  "})).json()
        assert other["title"] == "custom" and other["branch"] is None

        session = dispatcher.terminals.get(tid)
        before = session.last_output_at
        assert before >= session.created_at
        session.write(b"echo out''put\n")
        await wait_until(lambda: b"output" in session.history)
        assert session.last_output_at > before

        url = f"/api/terminals/{tid}"
        renamed = await client.patch(url, json={"title": " review "})
        assert renamed.status_code == 200 and renamed.json()["title"] == "review"
        listed = (await client.get("/api/terminals")).json()
        assert listed["server_time"]
        assert {t["terminal_id"]: t["title"] for t in listed["terminals"]}[tid] == "review"
        assert (await client.patch(url, json={"title": "  "})).json()["title"] == "my-project"
        assert len((await client.patch(url, json={"title": "a" * 300})).json()["title"]) == 200
        for bad in ({}, {"title": 1}, {"title": None}):
            assert (await client.patch(url, json=bad)).status_code == 400
        assert (await client.patch("/api/terminals/nope", json={"title": "x"})).status_code == 404
        evil = {"Origin": "https://evil.example"}
        assert (await client.patch(url, json={"title": "x"}, headers=evil)).status_code == 403


async def test_create_missing_cwd(dispatcher: AgentDispatcher, base_url: str, tmp_path: Path) -> None:
    missing = tmp_path / "new" / "nested"
    async with httpx.AsyncClient(base_url=base_url) as client:
        for body in ({"cwd": str(missing)}, {"cwd": str(missing), "create_cwd": False}):
            reply = await client.post("/api/terminals", json=body)
            assert reply.status_code == 400
            assert reply.json()["error_code"] == "CWD_NOT_FOUND"
            assert reply.json()["cwd"] == str(missing)
        reply = await client.post("/api/terminals", json={"cwd": "~/later"})
        assert reply.json()["cwd"] == str(tmp_path / "home" / "later")
        assert not missing.parent.exists()

        reply = await client.post("/api/terminals", json={"cwd": str(missing), "create_cwd": True})
        assert reply.status_code == 201
        assert reply.json()["cwd"] == str(missing)
        assert missing.is_dir()
        # An existing directory is not an error with the flag set.
        reply = await client.post("/api/terminals", json={"cwd": str(missing), "create_cwd": True})
        assert reply.status_code == 201


@pytest.mark.parametrize("create_cwd", [False, True])
def test_plan_launch_never_offers_to_create_over_a_file(tmp_path: Path, create_cwd: bool) -> None:
    file = tmp_path / "file"
    file.write_text("x")
    (tmp_path / "to-file").symlink_to(file)
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    for path in (file, tmp_path / "to-file", tmp_path / "dangling", file / "sub", tmp_path / "dangling" / "sub"):
        with pytest.raises(ValueError, match="^INVALID_CWD:"):
            terminals_mod.plan_launch(make_test_config(tmp_path / "state"), cwd=str(path), create_cwd=create_cwd)
    assert file.read_text() == "x"
    assert not (tmp_path / "nowhere").exists()


@pytest.mark.parametrize("create_cwd", [False, True])
def test_plan_launch_leaves_no_directory_when_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, create_cwd: bool
) -> None:
    config = make_test_config(tmp_path / "state")
    config.claude_code = replace(config.claude_code, binary=str(tmp_path / "no-such-binary"))
    missing = tmp_path / "missing"
    for preset, code in (("bash", "INVALID_REQUEST"), ("claude", "TERMINAL_COMMAND_NOT_FOUND")):
        with pytest.raises(ValueError, match=f"^{code}:"):
            terminals_mod.plan_launch(config, preset, str(missing), create_cwd=create_cwd)
    for invalid in ("true", 1, None):
        with pytest.raises(ValueError, match="^INVALID_REQUEST: 'create_cwd'"):
            terminals_mod.plan_launch(config, cwd=str(missing), create_cwd=invalid)
    assert not missing.exists()

    # Permissions are faked, because root ignores them.
    monkeypatch.setattr(os, "access", lambda *_args: False)
    with pytest.raises(ValueError, match="^INVALID_CWD: .*permission denied"):
        terminals_mod.plan_launch(config, cwd=str(missing), create_cwd=create_cwd)
    assert not missing.exists()


def test_plan_launch_reports_makedirs_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    config = make_test_config(tmp_path / "state")
    monkeypatch.setattr(os, "makedirs", fail)
    with pytest.raises(ValueError, match="^INVALID_CWD: cannot create .*Permission denied"):
        terminals_mod.plan_launch(config, cwd=str(tmp_path / "missing"), create_cwd=True)


DIRECTORIES_URL = "/api/terminals/directories"
needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")


async def test_directories_list_and_navigate(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    home = tmp_path / "home"
    for name in ("beta", "Alpha", ".hidden", "repo/.git", "worktree", "Alpha/inner"):
        (home / name).mkdir(parents=True, exist_ok=True)
    (home / "worktree" / ".git").write_text("gitdir: elsewhere")
    (home / "file.txt").write_text("x")
    (home / "link").symlink_to(home / "Alpha")
    (home / "broken").symlink_to(home / "nowhere")
    (home / "loop").symlink_to(home / "loop")
    (home / "to-file").symlink_to(home / "file.txt")

    async with asgi_client(dispatcher) as client:
        listing = (await client.get(DIRECTORIES_URL)).json()
        assert {k: v for k, v in listing.items() if k != "entries"} == {
            "path": str(home),
            "display_path": "~",
            "parent": str(tmp_path),
            "home": str(home),
            "can_create": True,
            "requested_missing": False,
            "total_entries": 5,
            "truncated": False,
        }
        entries = {e["name"]: e for e in listing["entries"]}
        assert list(entries) == ["Alpha", "beta", "link", "repo", "worktree"]
        assert entries["Alpha"] == {
            "name": "Alpha",
            "path": str(home / "Alpha"),
            "readable": True,
            "writable": True,
            "is_git_repo": False,
            "is_symlink": False,
        }
        assert entries["link"]["is_symlink"] is True
        assert entries["repo"]["is_git_repo"] is True and entries["worktree"]["is_git_repo"] is True

        shown = (await client.get(DIRECTORIES_URL, params={"show_hidden": "true"})).json()
        assert [e["name"] for e in shown["entries"]][0] == ".hidden" and shown["total_entries"] == 6
        hidden = (await client.get(DIRECTORIES_URL, params={"show_hidden": "false"})).json()
        assert hidden["total_entries"] == 5

        down = (await client.get(DIRECTORIES_URL, params={"path": "~/Alpha"})).json()
        assert down["path"] == str(home / "Alpha") and down["display_path"] == "~/Alpha"
        assert [e["name"] for e in down["entries"]] == ["inner"]
        up = (await client.get(DIRECTORIES_URL, params={"path": down["parent"]})).json()
        assert up["path"] == str(home)
        linked = (await client.get(DIRECTORIES_URL, params={"path": str(home / "link")})).json()
        assert linked["path"] == str(home / "Alpha")

        outside = (await client.get(DIRECTORIES_URL, params={"path": str(tmp_path)})).json()
        assert outside["display_path"] == str(tmp_path)
        root = (await client.get(DIRECTORIES_URL, params={"path": "/"})).json()
        assert root["parent"] is None

        for bad in ("relative/path", "a\0b"):
            reply = await client.get(DIRECTORIES_URL, params={"path": bad})
            assert reply.status_code == 400 and reply.json()["error_code"] == "INVALID_REQUEST"


async def test_directories_fall_back_to_an_existing_ancestor(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "work").mkdir()
    (home / "work" / "file").write_text("x")
    (home / "work" / "dangling").symlink_to(home / "nowhere" / "deeper")

    async with asgi_client(dispatcher) as client:
        for path in (
            home / "work" / "gone" / "deeper",
            home / "work" / "file",
            home / "work" / "file" / "sub",
            home / "work" / ("a" * 300),
        ):
            listing = (await client.get(DIRECTORIES_URL, params={"path": str(path)})).json()
            assert listing["path"] == str(home / "work"), path
            assert listing["requested_missing"] is True
        dangling = (await client.get(DIRECTORIES_URL, params={"path": str(home / "work" / "dangling")})).json()
        assert dangling["path"] == str(home) and dangling["requested_missing"] is True


def test_directories_are_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("c", "a", "b"):
        (tmp_path / "many" / name).mkdir(parents=True)
    monkeypatch.setattr(terminals_mod, "MAX_DIRECTORY_ENTRIES", 2)
    listing = terminals_mod.browse_directories(str(tmp_path / "many"))
    assert [e["name"] for e in listing["entries"]] == ["a", "b"]
    assert listing["total_entries"] == 3 and listing["truncated"] is True


@needs_non_root
async def test_directories_permissions(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    home = tmp_path / "home"
    locked = home / "locked"
    readonly = home / "readonly"
    (locked / "inner").mkdir(parents=True)
    readonly.mkdir()
    locked.chmod(0o000)
    readonly.chmod(0o500)
    try:
        async with asgi_client(dispatcher) as client:
            listing = (await client.get(DIRECTORIES_URL)).json()
            flags = {e["name"]: (e["readable"], e["writable"], e["is_git_repo"]) for e in listing["entries"]}
            assert flags == {"locked": (False, False, False), "readonly": (True, False, False)}

            assert (await client.get(DIRECTORIES_URL, params={"path": str(readonly)})).json()["can_create"] is False
            for path in (locked, locked / "inner", locked / "missing"):
                reply = await client.get(DIRECTORIES_URL, params={"path": str(path)})
                assert reply.status_code == 403 and reply.json()["error_code"] == "ACCESS_DENIED", path

            for parent in (locked, readonly, locked / "inner"):
                reply = await client.post(DIRECTORIES_URL, json={"parent": str(parent), "name": "new"})
                assert reply.status_code == 403 and reply.json()["error_code"] == "ACCESS_DENIED", parent
            assert not (readonly / "new").exists()
    finally:
        locked.chmod(0o700)
        readonly.chmod(0o700)


async def test_create_directory(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "file").write_text("x")
    (home / "dangling").symlink_to(home / "nowhere")

    async with asgi_client(dispatcher) as client:
        created = await client.post(DIRECTORIES_URL, json={"parent": "~", "name": "new project"})
        assert created.status_code == 201
        assert created.json() == {
            "path": str(home / "new project"),
            "display_path": "~/new project",
            "name": "new project",
        }
        assert (home / "new project").is_dir()

        for name in ("new project", "file", "dangling"):
            reply = await client.post(DIRECTORIES_URL, json={"parent": str(home), "name": name})
            assert reply.status_code == 409 and reply.json()["error_code"] == "ALREADY_EXISTS", name
        assert not (home / "nowhere").exists()

        bad_names = ("", ".", "..", "a/b", "../escape", str(tmp_path / "escape"), "a\\b", "a\0b", "a" * 300, None, 1)
        bodies = [{"parent": str(home), "name": name} for name in bad_names]
        bodies += [
            {"parent": parent, "name": "x"}
            for parent in (None, "", "relative", str(home / "missing"), str(home / "file"), "a\0b")
        ]
        for body in bodies:
            reply = await client.post(DIRECTORIES_URL, json=body)
            assert reply.status_code == 400 and reply.json()["error_code"] == "INVALID_REQUEST", body
        # A lone surrogate is valid JSON but no file name.
        reply = await client.post(
            DIRECTORIES_URL,
            content=json.dumps({"parent": str(home), "name": "\ud800"}),
            headers={"Content-Type": "application/json"},
        )
        assert reply.status_code == 400
        assert not (tmp_path / "escape").exists()
        assert sorted(p.name for p in home.iterdir()) == ["dangling", "file", "new project"]


async def test_directories_reject_cross_site_requests(dispatcher: AgentDispatcher, tmp_path: Path) -> None:
    body = {"parent": str(tmp_path), "name": "evil"}
    async with asgi_client(dispatcher) as client:
        evil = {"Origin": "https://evil.example"}
        assert (await client.get(DIRECTORIES_URL, headers=evil)).status_code == 403
        assert (await client.post(DIRECTORIES_URL, json=body, headers=evil)).status_code == 403
        assert (await client.post(DIRECTORIES_URL, content=json.dumps(body))).status_code == 400
    assert not (tmp_path / "evil").exists()


async def test_available_presets_follow_config_and_path(
    dispatcher: AgentDispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for path in (bin_dir / "claude", tmp_path / "custom-agy"):
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
    (bin_dir / "codex").write_text("not executable")
    monkeypatch.setenv("PATH", str(bin_dir))
    dispatcher.config.agy_cli = AgyCliConfig(binary=str(tmp_path / "custom-agy"))

    async with asgi_client(dispatcher) as client:
        listed = (await client.get("/api/terminals")).json()
    assert listed["available_presets"] == {
        "agy": {"installed": True, "binary": str(tmp_path / "custom-agy")},
        "claude": {"installed": True, "binary": str(bin_dir / "claude")},
        "codex": {"installed": False, "binary": "codex"},
        "shell": {"installed": True, "binary": "/bin/sh"},
    }

    # Like a launch, detection also looks in ~/.local/bin.
    local_bin = Path(os.environ["HOME"]) / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "codex").write_text("#!/bin/sh\n")
    (local_bin / "codex").chmod(0o755)
    assert terminals_mod.detect_presets(dispatcher.config)["codex"] == {
        "installed": True, "binary": str(local_bin / "codex"),
    }
