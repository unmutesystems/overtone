"""Tests for the read-only conversation transcripts of agy, claude and codex."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
import pytest_asyncio

from overtone import terminals as terminals_mod
from overtone import transcripts
from overtone.dispatcher import AgentDispatcher
from overtone.transcripts import Homes, normalize_cwd, read_transcript, resolve_terminal_titles
from tests.conftest import asgi_client, make_dispatcher, running


@pytest.fixture(autouse=True)
def isolated_homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/sh")
    for variable in ("OVERTONE_AGY_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(terminals_mod, "CLOSE_GRACE_SECONDS", 0.15)
    transcripts._cache.clear()
    transcripts._title_cache.clear()


@pytest.fixture
def homes() -> Homes:
    return Homes.from_env()


@pytest.fixture
def work(tmp_path: Path) -> str:
    path = tmp_path / "my work"
    path.mkdir()
    return str(path)


def write_jsonl(path: Path, entries: list[Any], mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in entries), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def agy_log(homes: Homes, conversation_id: str, name: str = "transcript.jsonl") -> Path:
    return homes.agy / "brain" / conversation_id / ".system_generated" / "logs" / name


def agy_entry(step: int, kind: str, content: str = "", **extra: Any) -> dict[str, Any]:
    return {"step_index": step, "type": kind, "created_at": f"2026-12-01T00:00:{step:02}Z", "content": content, **extra}


def make_agy_db(homes: Homes, rows: list[tuple[str, str, str, str, int]]) -> None:
    homes.agy.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(homes.agy / "conversation_summaries.db")
    db.execute(
        "CREATE TABLE conversation_summaries (conversation_id text, title text, preview text, workspace_uris text,"
        " last_modified_time datetime, non_top_level numeric)"
    )
    db.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, '', ?, ?, ?)",
        [(cid, title, json.dumps([uri]), when, sub) for cid, title, uri, when, sub in rows],
    )
    db.commit()
    db.close()


def add_agy(homes: Homes, cwd: str) -> None:
    uri = Path(cwd).as_uri() + "/"
    assert "%20" in uri
    make_agy_db(
        homes,
        [
            ("agy-1", "Agy title", uri, "2026-12-01 00:00:00.123456789+00:00", 0),
            ("agy-sub", "Subagent", uri, "2026-12-02 00:00:00+00:00", 1),
            ("agy-other", "Elsewhere", "file:///elsewhere", "2026-12-02 00:00:00+00:00", 0),
        ],
    )
    request = (
        "<USER_REQUEST>\n# Hello\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>\n"
        "<USER_SETTINGS_CHANGE>\nmodel\n</USER_SETTINGS_CHANGE>"
    )
    entries = [
        agy_entry(0, "USER_INPUT", request),
        "{broken",
        "[1, 2]",
        agy_entry(1, "PLANNER_RESPONSE", thinking="hmm", tool_calls=[{"name": "run_command"}], model="gemini"),
        agy_entry(2, "GENERIC", "tool output"),
        agy_entry(3, "PLANNER_RESPONSE", "cut <truncated>", truncated_fields=["content"], model="gemini"),
    ]
    for conversation_id in ("agy-1", "agy-sub", "agy-other"):
        write_jsonl(agy_log(homes, conversation_id), entries, mtime=1000)
    write_jsonl(agy_log(homes, "agy-1", "transcript_full.jsonl"), [agy_entry(3, "PLANNER_RESPONSE", "the **whole** answer")])


def claude_log(homes: Homes, cwd: str, session: str) -> Path:
    return homes.claude / "projects" / re.sub(r"[^A-Za-z0-9]", "-", normalize_cwd(cwd)) / f"{session}.jsonl"


def claude_entry(cwd: str, kind: str, content: Any, uuid: str, **extra: Any) -> dict[str, Any]:
    message = {"role": kind, "content": content}
    if kind == "assistant":
        message["model"] = "claude-x"
    return {"type": kind, "uuid": uuid, "cwd": cwd, "timestamp": "2026-12-01T00:00:00Z", "message": message, **extra}


def add_claude(homes: Homes, cwd: str, session: str = "claude-1", mtime: float = 2_000_000_000) -> Path:
    return write_jsonl(
        claude_log(homes, cwd, session),
        [
            {"type": "mode"},
            claude_entry(cwd, "user", "Question", "u1"),
            "not json",
            claude_entry(cwd, "assistant", [{"type": "thinking", "thinking": "let me see"}], "a1"),
            claude_entry(cwd, "assistant", [{"type": "tool_use", "name": "Bash", "input": {}}], "a2"),
            claude_entry(cwd, "user", [{"type": "tool_result", "content": "out"}], "r1"),
            claude_entry(cwd, "assistant", [{"type": "text", "text": "Answer"}], "a3"),
            claude_entry(cwd, "user", "side", "s1", isSidechain=True),
            claude_entry(cwd, "user", "meta", "m1", isMeta=True),
            claude_entry(cwd, "user", "<task-notification>done</task-notification>", "n1"),
            {"type": "ai-title", "aiTitle": "Claude title"},
        ],
        mtime=mtime,
    )


def add_codex(homes: Homes, cwd: str, session: str = "codex-1", mtime: float = 1500, **meta: Any) -> Path:
    def item(**payload: Any) -> dict[str, Any]:
        return {"type": "response_item", "timestamp": "2026-12-01T00:00:00Z", "payload": payload}

    def message(role: str, text: str) -> dict[str, Any]:
        kind = "output_text" if role == "assistant" else "input_text"
        return item(type="message", role=role, content=[{"type": kind, "text": text}])

    return write_jsonl(
        homes.codex / "sessions" / "2026" / "12" / "01" / f"rollout-{session}.jsonl",
        [
            {"type": "session_meta", "payload": {"id": session, "cwd": cwd + "/", **meta}},
            {"type": "turn_context", "payload": {"model": "gpt-x"}},
            message("developer", "rules"),
            message("system", "system"),
            message("user", "<environment_context>\n</environment_context>"),
            message("user", "Do it"),
            "{",
            item(type="reasoning", summary=[{"type": "summary_text", "text": "planning"}]),
            item(type="custom_tool_call", name="exec"),
            message("assistant", "Done"),
        ],
        mtime=mtime,
    )


def brief(result: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [(m["role"], m["content"], m["model"], m["thinking"], m["tools"]) for m in result["messages"]]


def test_agy(homes: Homes, work: str) -> None:
    add_agy(homes, work)
    result = read_transcript("t", "agy", work + "/")
    assert [c["conversation_id"] for c in result["conversations"]] == ["agy-1"]
    assert (result["provider"], result["conversation_id"], result["title"]) == ("agy", "agy-1", "Agy title")
    assert brief(result) == [
        ("user", "# Hello", None, None, []),
        ("assistant", "the **whole** answer", "gemini", "hmm", ["run_command"]),
    ]


@pytest.mark.parametrize("database", ["missing", "corrupt"])
def test_agy_without_database_falls_back_to_brain(homes: Homes, work: str, database: str) -> None:
    add_agy(homes, work)
    path = homes.agy / "conversation_summaries.db"
    path.unlink() if database == "missing" else path.write_bytes(b"garbage" * 100)
    write_jsonl(homes.agy / "history.jsonl", [{"workspace": work, "conversationId": "agy-1"}])
    result = read_transcript("t", "agy", work)
    assert [(c["conversation_id"], c["title"]) for c in result["conversations"]] == [("agy-1", "# Hello")]


def test_claude(homes: Homes, work: str) -> None:
    add_claude(homes, work)
    result = read_transcript("t", "claude", work)
    assert (result["provider"], result["conversation_id"], result["title"]) == ("claude", "claude-1", "Claude title")
    assert brief(result) == [
        ("user", "Question", None, None, []),
        ("assistant", "Answer", "claude-x", "let me see", ["Bash"]),
    ]


def test_codex(homes: Homes, work: str) -> None:
    add_codex(homes, work)
    add_codex(homes, work, "codex-child", mtime=3000, parent_thread_id="codex-1")
    add_codex(homes, "/elsewhere", "codex-other", mtime=3000)
    result = read_transcript("t", "codex", work)
    assert [c["conversation_id"] for c in result["conversations"]] == ["codex-1"]
    assert result["title"] == "Do it"
    assert brief(result) == [("user", "Do it", None, None, []), ("assistant", "Done", "gpt-x", "planning", ["exec"])]


def test_ordering_and_selection(homes: Homes, work: str) -> None:
    add_agy(homes, work)  # db time 2026-12-01
    add_claude(homes, work)  # year 2033
    add_codex(homes, work)  # 1970

    def ids(preset: str) -> list[str]:
        return [c["conversation_id"] for c in read_transcript("t", preset, work)["conversations"]]

    assert ids("shell") == ["claude-1", "agy-1", "codex-1"]
    assert ids("codex") == ["codex-1", "claude-1", "agy-1"]
    chosen = read_transcript("t", "shell", work, conversation_id="codex-1")
    assert (chosen["provider"], chosen["conversation_id"]) == ("codex", "codex-1")
    with pytest.raises(ValueError, match="CONVERSATION_NOT_FOUND"):
        read_transcript("t", "shell", work, conversation_id="agy-other")


def test_listing_is_capped_but_older_conversations_stay_reachable(homes: Homes, work: str) -> None:
    for index in range(25):
        add_claude(homes, work, f"s{index}", mtime=1000 + index)
    result = read_transcript("t", "claude", work)
    assert len(result["conversations"]) == 20 and result["conversation_id"] == "s24"
    old = read_transcript("t", "claude", work, conversation_id="s0")
    assert old["conversation_id"] == "s0" and len(old["conversations"]) == 20


def test_limit_and_appended_lines(homes: Homes, work: str) -> None:
    path = claude_log(homes, work, "long")
    write_jsonl(path, [claude_entry(work, "user", f"q{i}", f"u{i}") for i in range(600)])

    result = read_transcript("t", "claude", work, limit=3)
    assert [m["content"] for m in result["messages"]] == ["q597", "q598", "q599"]
    assert (result["total_messages"], result["truncated"]) == (600, True)
    assert len(read_transcript("t", "claude", work, limit=10_000)["messages"]) == 500
    assert len(read_transcript("t", "claude", work, limit=0)["messages"]) == 1

    # A half-written line appears once it is complete, and nothing is duplicated.
    line = json.dumps(claude_entry(work, "user", "new", "u-new"))
    with path.open("a") as handle:
        handle.write(line[:20])
    assert read_transcript("t", "claude", work)["total_messages"] == 600
    with path.open("a") as handle:
        handle.write(line[20:] + "\n")
    result = read_transcript("t", "claude", work)
    assert result["total_messages"] == 601 and result["messages"][-1]["content"] == "new"

    write_jsonl(path, [claude_entry(work, "user", "rewritten", "u")])
    result = read_transcript("t", "claude", work)
    assert (result["total_messages"], result["truncated"]) == (1, False)


def test_nothing_on_disk(work: str) -> None:
    result = read_transcript("t", "shell", work)
    assert result == {
        "terminal_id": "t", "provider": None, "conversation_id": None, "title": "", "updated_at": None,
        "conversations": [], "messages": [], "total_messages": 0, "truncated": False,
    }


T0 = 1_800_000_000.0


def terminal(terminal_id: str, preset: str, cwd: str, created: float, active: float | None = None) -> dict[str, Any]:
    return {
        "terminal_id": terminal_id,
        "preset": preset,
        "cwd": cwd,
        "created_at": transcripts._iso(created),
        "last_output_at": transcripts._iso(created if active is None else active),
    }


def add_titled(homes: Homes, cwd: str, session: str, title: str, started: float, updated: float) -> Path:
    stamp = transcripts._iso(started)
    return write_jsonl(
        claude_log(homes, cwd, session),
        [claude_entry(cwd, "user", "q", "u", timestamp=stamp), {"type": "ai-title", "aiTitle": title}],
        mtime=updated,
    )


def test_titles_solo_and_shell(homes: Homes, work: str) -> None:
    add_titled(homes, work, "old", "Before the terminal", T0 - 100, T0 - 50)
    sessions = [terminal("c", "claude", work + "/", T0, T0 + 20), terminal("s", "shell", work, T0, T0 + 20)]
    assert resolve_terminal_titles(sessions, homes) == {"c": None, "s": None}

    transcripts._title_cache.clear()
    add_titled(homes, work, "new", "Solo", T0 + 5, T0 + 20)
    assert resolve_terminal_titles(sessions) == {"c": "Solo", "s": None}


def test_titles_mixed_presets_in_one_directory(homes: Homes, work: str) -> None:
    add_agy(homes, work)  # db time 2026-12-01
    add_claude(homes, work)
    add_codex(homes, work, mtime=2_000_000_000)
    sessions = [terminal(preset, preset, work, T0 - 100_000_000) for preset in ("agy", "claude", "codex")]
    assert resolve_terminal_titles(sessions, homes) == {"agy": "Agy title", "claude": "Claude title", "codex": "Do it"}


def test_titles_one_to_one_within_a_preset(homes: Homes, work: str) -> None:
    add_titled(homes, work, "one", "First", T0 + 10, T0 + 100)
    add_titled(homes, work, "two", "Second", T0 + 210, T0 + 300)
    sessions = [
        terminal("a", "claude", work, T0, T0 + 101),
        terminal("b", "claude", work, T0 + 200, T0 + 301),
    ]
    assert resolve_terminal_titles(sessions, homes) == {"a": "First", "b": "Second"}

    # A new terminal gets no title, even when its startup output is the closest to a busy neighbour's log.
    add_titled(homes, work, "two", "Second", T0 + 210, T0 + 401)
    sessions[1]["last_output_at"] = transcripts._iso(T0 + 390)
    fresh = terminal("new", "claude", work, T0 + 400, T0 + 401)
    assert resolve_terminal_titles([*sessions, fresh], homes) == {"a": "First", "b": "Second", "new": None}


def test_titles_are_cached_for_a_while(homes: Homes, work: str, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(transcripts.time, "monotonic", lambda: clock[0])
    sessions = [terminal("c", "claude", work, T0)]
    add_titled(homes, work, "s", "Old name", T0 + 1, T0 + 2)
    assert resolve_terminal_titles(sessions, homes) == {"c": "Old name"}

    add_titled(homes, work, "s", "New name", T0 + 1, T0 + 3)
    clock[0] = 9.0
    assert resolve_terminal_titles(sessions, homes) == {"c": "Old name"}
    clock[0] = 11.0
    assert resolve_terminal_titles(sessions, homes) == {"c": "New name"}


@pytest_asyncio.fixture
async def dispatcher(tmp_path: Path) -> AsyncIterator[AgentDispatcher]:
    async with running(make_dispatcher(tmp_path / "state")[0]) as disp:
        yield disp


async def test_http_api(dispatcher: AgentDispatcher, homes: Homes, work: str) -> None:
    add_claude(homes, work)
    add_codex(homes, work)
    session = dispatcher.terminals.create("shell", work)
    url = f"/api/terminals/{session.terminal_id}/transcript"
    async with asgi_client(dispatcher) as client:
        response = await client.get(url, params={"limit": 1})
        assert response.status_code == 200
        body = response.json()
        assert body["terminal_id"] == session.terminal_id and body["conversation_id"] == "claude-1"
        assert (len(body["messages"]), body["total_messages"], body["truncated"]) == (1, 2, True)
        assert (await client.get(url, params={"conversation_id": "codex-1"})).json()["provider"] == "codex"
        assert (await client.get(url, params={"conversation_id": "nope"})).status_code == 404
        assert (await client.get(url, params={"limit": "abc"})).status_code == 400
        assert (await client.get(url, headers={"origin": "https://evil.example"})).status_code == 403
        assert (await client.get("/api/terminals/missing/transcript")).status_code == 404
    await dispatcher.terminals.close(session.terminal_id)
