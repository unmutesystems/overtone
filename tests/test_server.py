"""HTTP route tests for the terminal File Peek endpoints."""

from __future__ import annotations

import os
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import quote

import httpx
import pytest
import pytest_asyncio

from overtone import terminals as terminals_mod
from overtone.dispatcher import AgentDispatcher
from tests.conftest import asgi_client, make_dispatcher, running


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(terminals_mod, "CLOSE_GRACE_SECONDS", 0.15)
    return path


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """The terminal's cwd, deliberately outside HOME."""
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest_asyncio.fixture
async def dispatcher(tmp_path: Path) -> AsyncIterator[AgentDispatcher]:
    async with running(make_dispatcher(tmp_path / "state")[0]) as disp:
        yield disp


@pytest_asyncio.fixture
async def client(dispatcher: AgentDispatcher) -> AsyncIterator[httpx.AsyncClient]:
    async with asgi_client(dispatcher) as http:
        yield http


@pytest_asyncio.fixture
async def base(client: httpx.AsyncClient, work: Path) -> str:
    created = await client.post("/api/terminals", json={"cwd": str(work)})
    return f"/api/terminals/{created.json()['terminal_id']}/file"


async def test_terminal_list_has_conversation_titles(
    client: httpx.AsyncClient, dispatcher: AgentDispatcher, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import overtone.server as server_mod

    shell = (await client.post("/api/terminals", json={"cwd": str(work)})).json()["terminal_id"]
    listed = (await client.get("/api/terminals")).json()["terminals"]
    assert [(t["terminal_id"], t["conversation_title"]) for t in listed] == [(shell, None)]

    monkeypatch.setattr(server_mod, "resolve_terminal_titles", lambda items: {shell: "Fix the bug"})
    listed = (await client.get("/api/terminals")).json()["terminals"]
    assert listed[0]["conversation_title"] == "Fix the bug"
    await dispatcher.terminals.close(shell)


def write(path: Path, data: str | bytes = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


async def test_relative_home_and_file_url_paths(
    client: httpx.AsyncClient, base: str, work: Path, home: Path
) -> None:
    name = "docs/output/2026-12-17 予約管理アプリ ユーザマニュアル.pdf"
    pdf = write(work / name, b"%PDF-1.7\n")
    note = write(home / "RIK" / "メモ 1.md", "# 見出し\n")

    for reference in (name, str(pdf), pdf.as_uri(), f"file://localhost{quote(str(pdf))}"):
        r = await client.get(f"{base}/meta", params={"path": reference})
        assert r.status_code == 200, (reference, r.text)
        meta = r.json()
        assert (meta["path"], meta["kind"], meta["size"]) == (str(pdf), "pdf", 9)
        assert meta["line_start"] is None and meta["line_end"] is None
        assert meta["display_path"] == name
        served = await client.get(meta["raw_url"])
        assert served.status_code == 200 and served.content == b"%PDF-1.7\n"

    r = await client.get(f"{base}/meta", params={"path": "~/RIK/メモ 1.md"})
    assert r.json()["path"] == str(note)
    assert r.json()["display_path"] == "~/RIK/メモ 1.md"
    assert r.json()["text"] == "# 見出し\n" and r.json()["truncated"] is False
    listing = await client.get(f"{base}/meta", params={"path": "~/RIK/"})
    assert [e["name"] for e in listing.json()["entries"]] == ["メモ 1.md"]


async def test_line_suffixes(client: httpx.AsyncClient, base: str, work: Path) -> None:
    write(work / "docs" / "setup.md", "a\n")
    write(work / "literal:33", "literal")

    for suffix, start, end in ((":33", 33, 33), (":33-42", 33, 42), ("#L33", 33, 33), ("#L33-L42", 33, 42)):
        meta = (await client.get(f"{base}/meta", params={"path": f"docs/setup.md{suffix}"})).json()
        assert (meta["name"], meta["line_start"], meta["line_end"]) == ("setup.md", start, end), suffix
        served = await client.get(base, params={"path": f"docs/setup.md{suffix}"})
        assert served.text == "a\n"

    # A file whose real name ends like a line suffix wins.
    meta = (await client.get(f"{base}/meta", params={"path": "literal:33"})).json()
    assert meta["text"] == "literal" and meta["line_start"] is None


async def test_directory_listing(
    client: httpx.AsyncClient, base: str, work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(work / "d" / "b.txt", "12")
    write(work / "d" / "A.png")
    (work / "d" / "zsub").mkdir()
    outside = write(tmp_path / "outside" / "secret.txt", "secret")
    (work / "d" / "escape").symlink_to(outside.parent)

    meta = (await client.get(f"{base}/meta", params={"path": "d"})).json()
    assert meta["kind"] == "directory" and meta["total_entries"] == 4 and meta["truncated"] is False
    entries = meta["entries"]
    assert [e["name"] for e in entries] == ["zsub", "A.png", "b.txt", "escape"]
    assert [e["kind"] for e in entries] == ["directory", "image", None, None]
    assert entries[2]["size"] == 2
    assert entries[3]["accessible"] is False and entries[3]["size"] is None and entries[3]["is_dir"] is False

    monkeypatch.setattr(terminals_mod, "MAX_PEEK_ENTRIES", 2)
    meta = (await client.get(f"{base}/meta", params={"path": "d"})).json()
    assert len(meta["entries"]) == 2 and meta["total_entries"] == 4 and meta["truncated"] is True

    r = await client.get(base, params={"path": "d"})
    assert r.status_code == 400 and r.json()["error_code"] == "INVALID_REQUEST"


async def test_outside_paths_and_symlinks_are_denied(
    client: httpx.AsyncClient, base: str, work: Path, tmp_path: Path
) -> None:
    secret = write(tmp_path / "outside" / "secret.txt", "secret")
    write(tmp_path / "work-sibling" / "s.txt")
    (work / "link.txt").symlink_to(secret)
    (work / "linkdir").symlink_to(secret.parent)

    references = (
        str(secret), secret.as_uri(), "../outside/secret.txt", "~/../outside/secret.txt", "link.txt",
        "linkdir/secret.txt", "link.txt:3", "../work-sibling/s.txt", "/etc/passwd", "../outside/missing",
    )
    for reference in references:
        for url in (f"{base}/meta", base):
            r = await client.get(url, params={"path": reference})
            assert r.status_code == 403 and r.json()["error_code"] == "ACCESS_DENIED", (reference, url)


async def test_missing_and_invalid_requests(client: httpx.AsyncClient, base: str, work: Path) -> None:
    os.mkfifo(work / "pipe")
    (work / "loop").symlink_to("loop")
    for reference in ("nope.txt", "nope.txt:3", "pipe", "loop", "a" * 300):
        for url in (f"{base}/meta", base):
            r = await client.get(url, params={"path": reference})
            assert r.status_code == 404 and r.json()["error_code"] == "NOT_FOUND", (reference, url, r.text)
    for params in ({}, {"path": ""}, {"path": "a\0b"}, {"path": "file://elsewhere/etc/passwd"}):
        assert (await client.get(f"{base}/meta", params=params)).status_code == 400, params
    r = await client.get("/api/terminals/nope/file/meta", params={"path": "x"})
    assert r.status_code == 404 and r.json()["error_code"] == "TERMINAL_NOT_FOUND"
    for url in (f"{base}/meta", base):
        r = await client.get(url, params={"path": "."}, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403 and r.json()["error_code"] == "FORBIDDEN_ORIGIN"


@pytest.mark.parametrize(
    ("name", "data", "kind", "content_type", "disposition", "csp"),
    [
        ("a.png", b"png", "image", "image/png", "inline", None),
        ("a.mp4", b"mp4", "video", "video/mp4", "inline", None),
        ("a.mp3", b"mp3", "audio", "audio/mpeg", "inline", None),
        ("a.pdf", b"%PDF", "pdf", "application/pdf", "inline", None),
        ("a.svg", b"<svg/>", "image", "image/svg+xml", "inline", "default-src 'none'"),
        ("a.html", b"<script></script>", "html", "application/octet-stream", "attachment", "sandbox"),
        ("a.md", b"# a", "markdown", "text/plain; charset=utf-8", "inline", "sandbox"),
        ("a.ts", b"let a = 1", "text", "text/plain; charset=utf-8", "inline", "sandbox"),
        ("Makefile", b"all:\n", "text", "text/plain; charset=utf-8", "inline", "sandbox"),
        ("a.bin", b"\0\1", "binary", "application/octet-stream", "attachment", "sandbox"),
        ("sjis", "日本".encode("cp932"), "binary", "application/octet-stream", "attachment", "sandbox"),
    ],
)
async def test_inline_and_download_headers(
    client: httpx.AsyncClient,
    base: str,
    work: Path,
    name: str,
    data: bytes,
    kind: str,
    content_type: str,
    disposition: str,
    csp: str | None,
) -> None:
    write(work / name, data)
    meta = (await client.get(f"{base}/meta", params={"path": name})).json()
    assert meta["kind"] == kind
    assert (meta["text"] is not None) == (kind in ("html", "markdown", "text"))

    r = await client.get(meta["raw_url"])
    assert r.status_code == 200 and r.content == data
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-type"] == content_type
    assert r.headers["content-disposition"].startswith(f"{disposition};")
    if csp is None:
        assert "content-security-policy" not in r.headers
    else:
        assert csp in r.headers["content-security-policy"]

    r = await client.get(meta["download_url"])
    assert r.content == data and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment;")
    assert "sandbox" in r.headers["content-security-policy"]


async def test_range_requests(client: httpx.AsyncClient, base: str, work: Path) -> None:
    write(work / "a.mp4", b"0123456789")
    r = await client.get(base, params={"path": "a.mp4"}, headers={"Range": "bytes=2-5"})
    assert r.status_code == 206 and r.content == b"2345"
    assert r.headers["content-range"] == "bytes 2-5/10"


async def test_text_truncation(
    client: httpx.AsyncClient, base: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(terminals_mod, "MAX_PEEK_TEXT_BYTES", 8)
    # The limit falls inside the third character.
    for name in ("long.txt", "long.md", "long"):
        write(work / name, "あいうえお")
        meta = (await client.get(f"{base}/meta", params={"path": name})).json()
        assert (meta["text"], meta["truncated"], meta["size"]) == ("あい", True, 15), name
    write(work / "exact.txt", "12345678")
    meta = (await client.get(f"{base}/meta", params={"path": "exact.txt"})).json()
    assert (meta["text"], meta["truncated"]) == ("12345678", False)
    # Downloads are never truncated.
    assert (await client.get(base, params={"path": "long.txt"})).text == "あいうえお"


async def test_ui_build_fingerprint_and_index_cache_headers(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import overtone.server as server_mod

    dist = tmp_path / "web_dist"
    index = write(dist / "index.html", "<html>v1</html>")
    monkeypatch.setattr(server_mod, "WEB_DIST_DIR", dist)
    monkeypatch.setattr(server_mod, "_UI_BUILD_CACHE", None)

    r_html = await client.get("/")
    assert r_html.status_code == 200
    assert r_html.headers["cache-control"] == "no-cache"
    assert r_html.headers["content-security-policy"] == "frame-src 'self'"

    b1 = (await client.get("/api/overview?check_auth=false")).json()["ui_build"]
    assert isinstance(b1, str) and len(b1) == 12

    index.write_text("<html>version-2</html>", encoding="utf-8")
    b2 = (await client.get("/api/overview?check_auth=false")).json()["ui_build"]
    assert isinstance(b2, str) and len(b2) == 12 and b2 != b1


async def test_artifact_response_notifies_linked_agent_terminal(
    client: httpx.AsyncClient,
    dispatcher: Any,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import overtone.server as server_mod

    disp = dispatcher
    monkeypatch.setattr(server_mod, "_ARTIFACT_NOTIFY_ENTER_DELAY", 0.0)

    written: dict[str, list[bytes]] = {"agent": [], "shell": [], "exited": []}

    class FakeSession:
        def __init__(self, tid: str, preset: str, status: str) -> None:
            self._info = {"terminal_id": tid, "preset": preset, "status": status, "cwd": str(work)}

        def to_dict(self) -> dict[str, Any]:
            return dict(self._info)

        def write(self, data: bytes) -> None:
            written[self._info["terminal_id"]].append(data)

    sessions = {
        "agent": FakeSession("agent", "agy", "running"),
        "shell": FakeSession("shell", "shell", "running"),
        "exited": FakeSession("exited", "claude", "exited"),
    }

    def fake_get(tid: str) -> FakeSession:
        if tid not in sessions:
            raise ValueError(f"TERMINAL_NOT_FOUND: {tid}")
        return sessions[tid]

    monkeypatch.setattr(disp.terminals, "get", fake_get)

    # Running agent terminal receives sanitized bracketed-paste + Enter
    art_agent = disp.publish_artifact(title="Logo\x1b[31m Proposals", content="hi", terminal_id="agent")
    r = await client.post(
        f"/api/artifacts/{art_agent['artifact_id']}/responses",
        json={"decision": "ok", "comment": "Pick D\n\x1b[2Jnow", "payload": {"selected": "D"}},
    )
    assert r.status_code == 201
    assert len(written["agent"]) == 2
    paste, enter = written["agent"]
    assert paste.startswith(b"\x1b[200~") and paste.endswith(b"\x1b[201~")
    body_text = paste[6:-6].decode("utf-8")
    assert "\x1b" not in body_text and "\n" not in body_text
    assert art_agent["artifact_id"] in body_text
    assert "decision=ok" in body_text and "Pick D" in body_text and "payload=yes" in body_text
    assert f'get_artifact("{art_agent["artifact_id"]}")' in body_text
    assert enter == b"\r"

    # Shell, exited, and missing terminals are never written to, yet still return 201
    monkeypatch.setattr(disp.terminals, "list", lambda: [s.to_dict() for s in sessions.values()])
    for tid in ("shell", "exited", "gone"):
        art = disp.publish_artifact(title=f"Art {tid}", content="x", terminal_id=tid)
        r = await client.post(f"/api/artifacts/{art['artifact_id']}/responses", json={"decision": "ok"})
        assert r.status_code == 201
    assert written["shell"] == [] and written["exited"] == []

    # When terminal_id is missing, fall back to a unique running agent terminal matching project_name
    sessions["agent"]._info["project_name"] = "overtone"
    written["agent"].clear()
    art_proj = disp.publish_artifact(title="Proj Fallback", content="x", project_name="overtone", terminal_id="")
    r = await client.post(f"/api/artifacts/{art_proj['artifact_id']}/responses", json={"decision": "ok"})
    assert r.status_code == 201 and len(written["agent"]) == 2
