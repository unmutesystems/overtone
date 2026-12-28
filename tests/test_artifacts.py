"""Tests for interactive artifacts: storage, HTTP API, attachments, MCP tools, and path safety."""

from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from overtone import server, storage
from overtone.dispatcher import AgentDispatcher
from overtone.mcp_server import create_mcp_server
from overtone.server import create_http_app
from tests.conftest import asgi_client, make_dispatcher, mcp_result

PNG = b"\x89PNG\r\n\x1a\n" + b"fake-image-bytes"


def _attachment(name: str, data: bytes = PNG, content_type: str = "image/png") -> dict[str, str]:
    return {"filename": name, "content_type": content_type, "data_base64": base64.b64encode(data).decode()}


def test_status_and_pending_only_filter(dispatcher: AgentDispatcher) -> None:
    form = dispatcher.publish_artifact(title="Check", content="# c", project_name="p1", requires_response=True)
    info = dispatcher.publish_artifact(title="Doc", content="<p>d</p>", format="html", project_name="p2")
    assert (form["status"], info["status"]) == ("pending", "info")

    def pending() -> list[str]:
        return [a["artifact_id"] for a in dispatcher.list_artifacts(pending_only=True)]

    assert pending() == [form["artifact_id"]]
    # A comment is not a verdict.
    dispatcher.add_artifact_response(form["artifact_id"], decision="comment", comment="question")
    assert pending() == [form["artifact_id"]]
    assert dispatcher.add_artifact_response(form["artifact_id"], decision="ng")["status"] == "ng"
    assert dispatcher.add_artifact_response(form["artifact_id"], decision="ok")["status"] == "ok"
    assert pending() == []

    listed = dispatcher.list_artifacts(project="p1")
    assert [a["artifact_id"] for a in listed] == [form["artifact_id"]]
    assert listed[0]["response_count"] == 3
    assert "content" not in listed[0]


async def test_http_publish_respond_and_serve_attachments(dispatcher: AgentDispatcher) -> None:
    events = dispatcher.subscribe()
    async with asgi_client(dispatcher) as client:
        r = await client.post(
            "/api/artifacts",
            json={"title": "UI check", "content": "- [ ] button", "project_name": "p", "requires_response": True},
        )
        assert r.status_code == 201
        artifact_id = r.json()["artifact_id"]
        assert r.json()["url"].endswith(f"/artifacts/{artifact_id}")
        assert events.get_nowait() == {"kind": "artifact_updated", "artifact_id": artifact_id}

        r = await client.post(
            f"/api/artifacts/{artifact_id}/responses",
            json={
                "decision": "ng",
                "comment": "ボタンがずれている",
                "attachments": [
                    _attachment("スクリーン ショット.png"),
                    _attachment("../../evil.html", b"<script>alert(1)</script>", "text/html"),
                ],
            },
        )
        assert r.status_code == 201, r.text
        assert events.get_nowait()["kind"] == "artifact_updated"

        detail = (await client.get(f"/api/artifacts/{artifact_id}")).json()
        assert detail["status"] == "ng"
        response = detail["responses"][0]
        assert response["comment"] == "ボタンがずれている"
        image, page = response["attachments"]

        files_dir = dispatcher.config.state_dir / "artifacts" / artifact_id / "files"
        for attachment in (image, page):
            assert Path(attachment["local_path"]).parent == files_dir
        assert Path(image["local_path"]).read_bytes() == PNG
        assert page["filename"].endswith("-evil.html")

        served = await client.get(image["url"])
        assert served.content == PNG
        assert served.headers["content-type"] == "image/png"
        assert served.headers["content-disposition"].startswith("inline")

        # Uploaded markup must never render on the GUI origin.
        served = await client.get(page["url"])
        assert served.headers["content-type"] == "application/octet-stream"
        assert served.headers["content-disposition"].startswith("attachment")
        assert served.headers["x-content-type-options"] == "nosniff"

        listed = (await client.get("/api/artifacts?pending_only=true")).json()
        assert listed["count"] == 0

        spa = await client.get(f"/artifacts/{artifact_id}")
        assert spa.status_code == 200
        assert not spa.headers["content-type"].startswith("application/json")


async def test_http_rejects_traversal_oversize_and_invalid_input(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact_id = dispatcher.publish_artifact(title="t", content="c")["artifact_id"]
    other_id = dispatcher.publish_artifact(title="o", content="c")["artifact_id"]
    saved = dispatcher.add_artifact_response(other_id, decision="ok", attachments=[_attachment("a.png")])
    other_file = saved["responses"][0]["attachments"][0]["filename"]
    url = f"/api/artifacts/{artifact_id}/responses"

    async with asgi_client(dispatcher) as client:
        for path in (
            f"/api/artifacts/{artifact_id}/files/..%2F..%2F..%2Fdispatcher.db",
            f"/api/artifacts/{artifact_id}/files/%2Fetc%2Fpasswd",
            f"/api/artifacts/{artifact_id}/files/{other_file}",
            f"/api/artifacts/{artifact_id}/files/..%2F..%2F{other_id}%2Ffiles%2F{other_file}",
            "/api/artifacts/..%2F..",
        ):
            r = await client.get(path)
            assert b"SQLite format" not in r.content and b"root:" not in r.content and r.content != PNG
            if path != "/api/artifacts/..%2F..":
                assert r.status_code == 404, path

        assert (await client.get("/api/artifacts/art-missing")).status_code == 404
        assert (await client.post("/api/artifacts/art-missing/responses", json={"decision": "ok"})).status_code == 404
        for body in (
            {"decision": "maybe"},
            {"decision": "comment"},
            {"decision": "ok", "attachments": [{"filename": "x", "data_base64": "!!!"}]},
            {"decision": "ok", "unknown": 1},
        ):
            assert (await client.post(url, json=body)).status_code == 400, body
        assert (await client.post("/api/artifacts", json={"title": "", "content": "c"})).status_code == 400
        assert (await client.post("/api/artifacts", json={"title": "t", "content": "c", "format": "pdf"})).status_code == 400
        # A cross-site form post cannot set the JSON content type.
        r = await client.post(url, content=json.dumps({"decision": "ok"}), headers={"Content-Type": "text/plain"})
        assert r.status_code == 400

        monkeypatch.setattr(storage, "MAX_ATTACHMENT_BYTES", 8)
        r = await client.post(url, json={"decision": "ng", "attachments": [_attachment("big.png")]})
        assert (r.status_code, r.json()["error_code"]) == (413, "ATTACHMENT_TOO_LARGE")

        monkeypatch.setattr(server, "MAX_ARTIFACT_BODY_BYTES", 16)
        r = await client.post(url, json={"decision": "ok", "comment": "x" * 100})
        assert r.status_code == 413

    assert dispatcher.get_artifact(artifact_id)["responses"] == []
    assert not (dispatcher.config.state_dir / "artifacts" / artifact_id).exists()


async def test_mcp_artifact_tools_embedded(dispatcher: AgentDispatcher) -> None:
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False)
    tools = {t.name: t for t in await mcp.list_tools()}
    assert {"publish_artifact", "get_artifact", "list_artifacts"} <= tools.keys()
    assert "summary" not in tools["publish_artifact"].model_dump(by_alias=True)["inputSchema"]["properties"]

    published = mcp_result(
        await mcp.call_tool(
            "publish_artifact",
            {"title": "Diagram", "content": "<svg></svg>", "format": "svg", "requires_response": True},
        )
    )
    artifact_id = published["artifact_id"]
    assert published["url"] == f"{dispatcher.config.server.public_url}/artifacts/{artifact_id}"
    assert published["local_url"] == f"{dispatcher.config.server.local_base_url}/artifacts/{artifact_id}"

    listed = mcp_result(await mcp.call_tool("list_artifacts", {"pending_only": True}))
    assert [a["artifact_id"] for a in listed["artifacts"]] == [artifact_id]

    dispatcher.add_artifact_response(artifact_id, decision="ok", attachments=[_attachment("shot.png")])
    got = mcp_result(await mcp.call_tool("get_artifact", {"artifact_id": artifact_id}))
    assert got["content"] == "<svg></svg>"
    assert got["content_truncated"] is False
    assert Path(got["responses"][0]["attachments"][0]["local_path"]).read_bytes() == PNG


@pytest.mark.parametrize("daemon", ["current", "outdated", "down"])
async def test_mcp_artifact_tools_daemon_proxy(
    dispatcher: AgentDispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, daemon: str
) -> None:
    daemon_disp = make_dispatcher(tmp_path / "daemon-state")[0]
    app, _ = create_http_app(daemon_disp.config, dispatcher=daemon_disp, manage_lifecycle=False)

    def outdated(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(405, text="Method Not Allowed")
        return httpx.Response(200, html="<!doctype html>")

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    transport = {
        "current": httpx.ASGITransport(app=app),
        "outdated": httpx.MockTransport(outdated),
        "down": httpx.MockTransport(down),
    }[daemon]
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))

    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher)
    published = mcp_result(await mcp.call_tool("publish_artifact", {"title": "t", "content": "c"}))
    got = mcp_result(await mcp.call_tool("get_artifact", {"artifact_id": published["artifact_id"]}))
    assert got["title"] == "t"
    assert mcp_result(await mcp.call_tool("list_artifacts", {}))["count"] == 1

    stored_by_daemon = daemon == "current"
    assert len(daemon_disp.list_artifacts()) == int(stored_by_daemon)
    assert len(dispatcher.list_artifacts()) == int(not stored_by_daemon)


def test_migrates_existing_database(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE artifacts (
            artifact_id TEXT PRIMARY KEY, title TEXT NOT NULL, project_name TEXT NOT NULL DEFAULT '',
            task_id TEXT, format TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', content TEXT NOT NULL,
            requires_response INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE artifact_responses (
            response_id TEXT PRIMARY KEY, artifact_id TEXT NOT NULL, decision TEXT NOT NULL,
            comment TEXT NOT NULL DEFAULT '', attachments_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL,
            FOREIGN KEY (artifact_id) REFERENCES artifacts(artifact_id) ON DELETE CASCADE
        );
        INSERT INTO artifacts VALUES ('art-old', 't', '', NULL, 'markdown', '', 'c', 1, '2026-01-01', '2026-01-01');
        INSERT INTO artifact_responses VALUES ('res-old', 'art-old', 'ok', 'fine', '[]', '2026-01-02');
        """
    )
    conn.commit()
    conn.close()

    for _ in range(2):  # Migration is idempotent.
        store = storage.DispatcherStore(db)
        old = store.get_artifact("art-old")
        assert (old["status"], old["interactive"], old["files"]) == ("ok", False, [])
        assert (old["responses"][0]["comment"], old["responses"][0]["payload"]) == ("fine", None)
        assert old["terminal_id"] is None
        assert old["archived_at"] is None
        assert [a["artifact_id"] for a in store.list_artifacts()] == ["art-old"]
        store.close()
    store = storage.DispatcherStore(db)
    new = store.create_artifact(title="n", content="c", terminal_id="term-1")
    assert [a["artifact_id"] for a in store.list_artifacts(terminal_id="term-1")] == [new["artifact_id"]]
    store.add_artifact_response("art-old", payload=[1])
    assert store.get_artifact("art-old")["responses"][-1]["payload"] == [1]
    assert store.set_artifact_archived("art-old", True)["archived_at"]
    assert [a["artifact_id"] for a in store.list_artifacts()] == [new["artifact_id"]]
    store.close()


async def test_http_and_mcp_free_form_payload(dispatcher: AgentDispatcher) -> None:
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=False)
    published = mcp_result(
        await mcp.call_tool(
            "publish_artifact",
            {"title": "Form", "content": "<p>f</p>", "format": "html", "requires_response": True, "interactive": True},
        )
    )
    artifact_id = published["artifact_id"]
    url = f"/api/artifacts/{artifact_id}/responses"
    payload = {"items": [{"id": 1, "ok": True, "note": "右端がずれる"}], "score": 0.5, "none": None}

    async with asgi_client(dispatcher) as client:
        r = await client.post(url, json={"payload": payload})
        assert r.status_code == 201, r.text
        assert (r.json()["status"], r.json()["interactive"]) == ("submitted", True)
        assert (await client.get("/api/artifacts?pending_only=true")).json()["count"] == 0
        # An explicit decision wins, and falsy JSON values are still payloads.
        for value in (0, False, "", [], {}):
            r = await client.post(url, json={"payload": value, "decision": "ng"})
            assert r.status_code == 201, r.text
            stored = r.json()["responses"][-1]["payload"]
            assert (stored, type(stored)) == (value, type(value))
        r = await client.post(url, json={"payload": {"key": "sk-ant-" + "a" * 40}})
        assert "a" * 40 not in json.dumps(r.json()["responses"][-1]["payload"])

        count = len(dispatcher.get_artifact(artifact_id)["responses"])
        headers = {"Content-Type": "application/json"}
        too_deep: Any = 1
        for _ in range(storage.MAX_PAYLOAD_DEPTH + 2):
            too_deep = [too_deep]
        for body, status in (
            (json.dumps({"payload": "x" * storage.MAX_PAYLOAD_BYTES}), 413),
            (json.dumps({"payload": too_deep}), 400),
            ('{"payload": ' + "[" * 200_000 + "]" * 200_000 + "}", 400),
            ('{"payload": NaN}', 400),
            ('{"payload": "\\ud800"}', 400),
            ('{"payload": null}', 400),
            ('{"decision": "submitted"}', 400),
        ):
            r = await client.post(url, content=body, headers=headers)
            assert r.status_code == status, (body[:60], r.text)
        assert len(dispatcher.get_artifact(artifact_id)["responses"]) == count

    got = mcp_result(await mcp.call_tool("get_artifact", {"artifact_id": artifact_id}))
    assert got["responses"][0]["payload"] == payload
    assert got["responses"][0]["decision"] == "submitted"


async def test_http_standalone_file_upload(dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_id = dispatcher.publish_artifact(title="t", content="c", format="html")["artifact_id"]
    other_id = dispatcher.publish_artifact(title="o", content="c")["artifact_id"]
    url = f"/api/artifacts/{artifact_id}/files"

    async with asgi_client(dispatcher) as client:
        r = await client.post(url, json=_attachment("../../shot.png"))
        assert r.status_code == 201, r.text
        saved = r.json()
        assert (saved["original_name"], saved["size_bytes"], saved["content_type"]) == ("../../shot.png", len(PNG), "image/png")
        assert saved["filename"] == f"{saved['file_id']}-shot.png"
        path = Path(saved["local_path"])
        assert path.parent == dispatcher.config.state_dir / "artifacts" / artifact_id / "files"
        assert path.read_bytes() == PNG
        assert (await client.get(saved["url"])).content == PNG
        assert (await client.get(f"/api/artifacts/{other_id}/files/{saved['filename']}")).status_code == 404

        detail = (await client.get(f"/api/artifacts/{artifact_id}")).json()
        assert [f["local_path"] for f in detail["files"]] == [saved["local_path"]]
        assert detail["responses"] == []

        assert (await client.post("/api/artifacts/art-missing/files", json=_attachment("a.png"))).status_code == 404
        for body in ({"filename": "a"}, {"data_base64": "!!!"}, {**_attachment("a"), "path": "/tmp/x"}):
            assert (await client.post(url, json=body)).status_code == 400, body
        r = await client.post(url, content=json.dumps(_attachment("a")), headers={"Content-Type": "text/plain"})
        assert r.status_code == 400

        monkeypatch.setattr(storage, "MAX_FILES_PER_ARTIFACT", 1)
        assert (await client.post(url, json=_attachment("b.png"))).status_code == 413
        monkeypatch.setattr(storage, "MAX_FILES_PER_ARTIFACT", 100)
        monkeypatch.setattr(storage, "MAX_ARTIFACT_FILES_TOTAL_BYTES", len(PNG) + 1)
        assert (await client.post(url, json=_attachment("b.png"))).status_code == 413
        monkeypatch.setattr(storage, "MAX_ATTACHMENT_BYTES", 8)
        r = await client.post(url, json=_attachment("big.png"))
        assert (r.status_code, r.json()["error_code"]) == (413, "ATTACHMENT_TOO_LARGE")

    assert len(list(path.parent.iterdir())) == 1


def test_terminal_id_persistence_and_auto_capture(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OVERTONE_TERMINAL_ID", raising=False)
    unlinked = dispatcher.publish_artifact(title="t", content="c")
    monkeypatch.setenv("OVERTONE_TERMINAL_ID", "term-env")
    captured = dispatcher.publish_artifact(title="t", content="c")
    explicit = dispatcher.publish_artifact(title="t", content="c", terminal_id="term-x")
    assert [a["terminal_id"] for a in (unlinked, captured, explicit)] == [None, "term-env", "term-x"]
    assert dispatcher.get_artifact(explicit["artifact_id"])["terminal_id"] == "term-x"
    listed = dispatcher.list_artifacts(terminal_id="term-env")
    assert [(a["artifact_id"], a["terminal_id"]) for a in listed] == [(captured["artifact_id"], "term-env")]
    with pytest.raises(ValueError, match="INVALID_ARTIFACT"):
        dispatcher.publish_artifact(title="t", content="c", terminal_id=1)  # type: ignore[arg-type]


async def test_http_terminal_id_and_filter(dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OVERTONE_TERMINAL_ID", "term-of-daemon")
    body = {"title": "t", "content": "c"}
    async with asgi_client(dispatcher) as client:
        linked = (await client.post("/api/artifacts", json={**body, "terminal_id": "term-a"})).json()
        for extra in ({}, {"terminal_id": None}):
            r = await client.post("/api/artifacts", json={**body, **extra})
            assert (r.status_code, r.json()["terminal_id"]) == (201, None)
        got = (await client.get("/api/artifacts?terminal_id=term-a")).json()
        assert [a["artifact_id"] for a in got["artifacts"]] == [linked["artifact_id"]]
        assert (await client.get("/api/artifacts?terminal_id=term-none")).json()["count"] == 0
        assert (await client.get("/api/artifacts")).json()["count"] == 3


@pytest.mark.parametrize("proxy", [False, True])
async def test_mcp_terminal_id(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, proxy: bool
) -> None:
    app, _ = create_http_app(dispatcher.config, dispatcher=dispatcher, manage_lifecycle=False)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.ASGITransport(app=app), **kw))
    monkeypatch.setenv("OVERTONE_TERMINAL_ID", "term-env")
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=proxy)

    ids = {}
    for terminal_id, extra in (("term-env", {}), ("term-x", {"terminal_id": "term-x"})):
        published = mcp_result(await mcp.call_tool("publish_artifact", {"title": "t", "content": "c", **extra}))
        ids[terminal_id] = published["artifact_id"]
    for terminal_id, artifact_id in ids.items():
        listed = mcp_result(await mcp.call_tool("list_artifacts", {"terminal_id": terminal_id}))
        assert [(a["artifact_id"], a["terminal_id"]) for a in listed["artifacts"]] == [(artifact_id, terminal_id)]


async def test_mcp_terminal_id_with_daemon_predating_it(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = {"artifact_id": "art-1", "url": "u", "local_url": "l", "status": "info"}

    def old_daemon(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"count": 1, "artifacts": [artifact]})
        if "terminal_id" in json.loads(request.content):
            error = "publish_artifact() got an unexpected keyword argument 'terminal_id'"
            return httpx.Response(400, json={"error": error})
        return httpx.Response(201, json=artifact)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(old_daemon), **kw))
    monkeypatch.setenv("OVERTONE_TERMINAL_ID", "term-env")
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher)

    published = mcp_result(await mcp.call_tool("publish_artifact", {"title": "t", "content": "c"}))
    assert published["artifact_id"] == "art-1"
    assert mcp_result(await mcp.call_tool("list_artifacts", {"terminal_id": "term-env"}))["count"] == 0


async def test_http_archive_and_unarchive(dispatcher: AgentDispatcher) -> None:
    published = dispatcher.publish_artifact(title="t", content="c", requires_response=True, terminal_id="term-a")
    assert published["archived_at"] is None
    artifact_id = published["artifact_id"]
    other_id = dispatcher.publish_artifact(title="o", content="c")["artifact_id"]
    url = f"/api/artifacts/{artifact_id}"
    events = dispatcher.subscribe()

    async with asgi_client(dispatcher) as client:

        async def listed(query: str = "") -> set[str]:
            r = await client.get(f"/api/artifacts{query}")
            return {a["artifact_id"] for a in r.json()["artifacts"]}

        r = await client.patch(url, json={"archived": True})
        assert r.status_code == 200, r.text
        archived_at = r.json()["archived_at"]
        assert datetime.fromisoformat(archived_at)
        assert r.json()["url"].endswith(f"/artifacts/{artifact_id}")
        assert events.get_nowait() == {"kind": "artifact_updated", "artifact_id": artifact_id}
        # Archiving again keeps the original timestamp.
        assert (await client.patch(url, json={"archived": True})).json()["archived_at"] == archived_at

        assert await listed() == {other_id}
        assert await listed("?pending_only=true") == set()
        assert await listed("?terminal_id=term-a") == set()
        for value in ("1", "true", "TRUE", "yes"):
            assert await listed(f"?include_archived={value}") == {artifact_id, other_id}, value
        for value in ("0", "false", ""):
            assert await listed(f"?include_archived={value}") == {other_id}, value
        assert await listed("?include_archived=true&terminal_id=term-a") == {artifact_id}
        full = (await client.get("/api/artifacts?include_archived=1")).json()["artifacts"]
        assert {a["artifact_id"]: a["archived_at"] for a in full} == {artifact_id: archived_at, other_id: None}
        assert (await client.get(url)).json()["archived_at"] == archived_at

        while not events.empty():
            events.get_nowait()
        r = await client.patch(url, json={"archived": False})
        assert (r.status_code, r.json()["archived_at"]) == (200, None)
        assert events.get_nowait() == {"kind": "artifact_updated", "artifact_id": artifact_id}
        assert await listed() == {artifact_id, other_id}


async def test_http_archive_errors(dispatcher: AgentDispatcher) -> None:
    artifact_id = dispatcher.publish_artifact(title="t", content="c")["artifact_id"]
    url = f"/api/artifacts/{artifact_id}"
    events = dispatcher.subscribe()

    async with asgi_client(dispatcher) as client:
        r = await client.patch("/api/artifacts/art-missing", json={"archived": True})
        assert (r.status_code, r.json()["error_code"]) == (404, "ARTIFACT_NOT_FOUND")
        for body in ({}, {"archived": "true"}, {"archived": 1}, {"archived": None}, {"archived": True, "x": 1}, [True]):
            assert (await client.patch(url, json=body)).status_code == 400, body
        for content, content_type in (("{", "application/json"), ('{"archived": true}', "text/plain")):
            r = await client.patch(url, content=content, headers={"Content-Type": content_type})
            assert r.status_code == 400, content
        r = await client.patch(url, json={"archived": True}, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403

    assert events.empty()
    assert dispatcher.get_artifact(artifact_id)["archived_at"] is None


@pytest.mark.parametrize("proxy", [False, True])
async def test_mcp_list_artifacts_archived(
    dispatcher: AgentDispatcher, monkeypatch: pytest.MonkeyPatch, proxy: bool
) -> None:
    app, _ = create_http_app(dispatcher.config, dispatcher=dispatcher, manage_lifecycle=False)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.ASGITransport(app=app), **kw))
    mcp, _ = create_mcp_server(dispatcher.config, dispatcher=dispatcher, enable_daemon_proxy=proxy)
    artifact_id = dispatcher.publish_artifact(title="t", content="c")["artifact_id"]
    dispatcher.set_artifact_archived(artifact_id, True)

    assert mcp_result(await mcp.call_tool("list_artifacts", {}))["count"] == 0
    listed = mcp_result(await mcp.call_tool("list_artifacts", {"include_archived": True}))
    assert [a["artifact_id"] for a in listed["artifacts"]] == [artifact_id]
