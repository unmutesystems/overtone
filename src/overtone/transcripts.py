"""Read-only access to the conversation logs that the agy, claude and codex CLIs keep under the home directory.

Nothing here ever writes to those directories. Missing directories and damaged lines are skipped, because the
CLIs own the files and may be appending to them while we read.

The functions block on file I/O: call them through asyncio.to_thread.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import unquote, urlsplit

PROVIDERS = ("agy", "claude", "codex")
MAX_CONVERSATIONS = 20
DEFAULT_LIMIT = 80
MAX_LIMIT = 500

_MAX_TITLE_CHARS = 80
# Enough to find the cwd and the first prompt; real logs carry the cwd within the first 80 KiB.
_HEAD_BYTES = 512 * 1024
_TAIL_BYTES = 256 * 1024
_CACHE_SIZE = 8
_TITLE_TTL_SECONDS = 10.0


@dataclass(frozen=True)
class Homes:
    """The CLIs' data directories, replaceable for tests."""

    agy: Path
    claude: Path
    codex: Path

    @classmethod
    def from_env(cls) -> Homes:
        def pick(variable: str, *default: str) -> Path:
            value = os.environ.get(variable)
            return Path(value).expanduser() if value else Path.home().joinpath(*default)

        return cls(
            agy=pick("OVERTONE_AGY_HOME", ".gemini", "antigravity-cli"),
            claude=pick("CLAUDE_CONFIG_DIR", ".claude"),
            codex=pick("CODEX_HOME", ".codex"),
        )


@dataclass
class _Conversation:
    provider: str
    conversation_id: str
    path: Path
    updated: float
    title: Callable[[], str]


# --- Helpers -----------------------------------------------------------------------------------------


def normalize_cwd(value: str) -> str:
    """Comparable form of a directory given as a path or file:// URI."""
    if value.startswith("file://"):
        value = unquote(urlsplit(value).path)
    if not value:
        return ""
    return os.path.realpath(os.path.normpath(value))


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _newest_first(paths: Iterator[Path], since: float = 0.0) -> list[tuple[float, Path]]:
    found = [(mtime, path) for path in paths if (mtime := _mtime(path)) is not None and mtime >= since]
    return sorted(found, reverse=True)


def _parse_line(line: bytes) -> dict[str, Any] | None:
    try:
        entry = json.loads(line.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return None
    return entry if isinstance(entry, dict) else None


def _head_entries(path: Path, limit: int = _HEAD_BYTES) -> Iterator[dict[str, Any]]:
    try:
        with path.open("rb") as handle:
            read = 0
            while read < limit and (line := handle.readline(limit)):
                read += len(line)
                if (entry := _parse_line(line)) is not None:
                    yield entry
    except OSError:
        return


def _tail_entries(path: Path) -> Iterator[dict[str, Any]]:
    """Entries near the end of the file, newest first."""
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - _TAIL_BYTES))
            lines = handle.read().split(b"\n")
    except OSError:
        return
    for line in reversed(lines):
        if (entry := _parse_line(line)) is not None:
            yield entry


def _text_of(content: Any, *kinds: str) -> str:
    """The text of a message body that is either a string or a list of typed blocks."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n\n".join(
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") in kinds and isinstance(block.get("text"), str)
    )


def _title_from(text: str) -> str:
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return line[:_MAX_TITLE_CHARS]


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


# --- Parsers -----------------------------------------------------------------------------------------


class _Parser:
    """Folds log entries into messages. It is fed incrementally as the log grows."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.model: str | None = None
        # Whether the last message may still absorb further assistant output.
        self._open = False

    def feed(self, entry: dict[str, Any]) -> None:
        raise NotImplementedError

    def user(self, message_id: str, content: str, timestamp: Any) -> None:
        self._open = False
        if content.strip():
            self._append(message_id, "user", content, timestamp, None)

    def assistant(
        self,
        message_id: str,
        timestamp: Any,
        *,
        content: str = "",
        thinking: str = "",
        tools: list[str] | None = None,
        model: str | None = None,
    ) -> None:
        """One turn is logged as many entries (thinking, text, tool calls); they make up a single message."""
        if not (content.strip() or thinking.strip() or tools):
            return
        if not self._open:
            self._append(message_id, "assistant", "", timestamp, model)
            self._open = True
        message = self.messages[-1]
        if content.strip():
            message["content"] = f"{message['content']}\n\n{content}" if message["content"] else content
        if thinking.strip():
            message["thinking"] = f"{message['thinking']}\n\n{thinking}" if message["thinking"] else thinking
        message["tools"] = message["tools"] + (tools or [])
        message["model"] = model or message["model"]

    def _append(self, message_id: str, role: str, content: str, timestamp: Any, model: str | None) -> None:
        self.messages.append(
            {
                "id": message_id or f"m{len(self.messages)}",
                "role": role,
                "content": content,
                "timestamp": _str_or_none(timestamp),
                "model": model,
                "thinking": None,
                "tools": [],
            }
        )


_AGY_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*)\n?</USER_REQUEST>", re.DOTALL)
_AGY_WRAPPERS = re.compile(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</\1>", re.DOTALL)


def _agy_user_text(content: str) -> str:
    match = _AGY_REQUEST.search(content)
    return (match.group(1) if match else _AGY_WRAPPERS.sub("", content)).strip()


class _AgyParser(_Parser):
    def __init__(self, full_log: Path) -> None:
        super().__init__()
        self._full_log = full_log
        self._full_offset = 0
        # step_index -> content, only for the steps that transcript.jsonl cut short.
        self._full: dict[Any, str] = {}
        self._wanted: set[Any] = set()

    def _full_content(self, step: Any) -> str | None:
        self._wanted.add(step)
        if step not in self._full:
            try:
                with self._full_log.open("rb") as handle:
                    handle.seek(self._full_offset)
                    for line in handle:
                        if not line.endswith(b"\n"):
                            break
                        self._full_offset += len(line)
                        entry = _parse_line(line)
                        if entry is None or not isinstance(entry.get("content"), str):
                            continue
                        if entry.get("type") in ("USER_INPUT", "PLANNER_RESPONSE"):
                            self._full[entry.get("step_index")] = entry["content"]
                        if entry.get("step_index") == step:
                            break
            except OSError:
                return None
        return self._full.get(step)

    def feed(self, entry: dict[str, Any]) -> None:
        kind = entry.get("type")
        if kind not in ("USER_INPUT", "PLANNER_RESPONSE"):
            return
        step = entry.get("step_index")
        content = entry.get("content") if isinstance(entry.get("content"), str) else ""
        if "content" in (entry.get("truncated_fields") or ()):
            content = self._full_content(step) or content
        message_id = f"step-{step}"
        if kind == "USER_INPUT":
            self.user(message_id, _agy_user_text(content), entry.get("created_at"))
            return
        calls = entry.get("tool_calls")
        self.assistant(
            message_id,
            entry.get("created_at"),
            content=content,
            thinking=_str_or_none(entry.get("thinking")) or "",
            tools=[c["name"] for c in calls if isinstance(c, dict) and isinstance(c.get("name"), str)]
            if isinstance(calls, list)
            else [],
            model=_str_or_none(entry.get("model")),
        )


# Text that Claude Code itself puts into 'user' entries.
_CLAUDE_INJECTED = (
    "<task-notification>",
    "<system-reminder>",
    "<local-command-",
    "<command-name>",
    "<command-message>",
)


def _claude_user_text(entry: dict[str, Any]) -> str:
    """What the person typed, or "" for entries that the CLI generated."""
    if entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("isSidechain"):
        return ""
    message = entry.get("message")
    text = _text_of(message.get("content") if isinstance(message, dict) else None, "text")
    return "" if text.lstrip().startswith(_CLAUDE_INJECTED) else text


class _ClaudeParser(_Parser):
    def feed(self, entry: dict[str, Any]) -> None:
        kind = entry.get("type")
        message = entry.get("message")
        if kind not in ("user", "assistant") or entry.get("isSidechain") or not isinstance(message, dict):
            return
        message_id = _str_or_none(entry.get("uuid")) or ""
        if kind == "user":
            # A pure tool_result has no text, so it neither shows up nor splits the assistant's turn.
            if text := _claude_user_text(entry):
                self.user(message_id, text, entry.get("timestamp"))
            return
        blocks = message.get("content")
        if isinstance(blocks, str):
            blocks = [{"type": "text", "text": blocks}]
        if not isinstance(blocks, list):
            return
        model = _str_or_none(message.get("model"))
        self.assistant(
            message_id,
            entry.get("timestamp"),
            content=_text_of(blocks, "text"),
            thinking="\n\n".join(
                b["thinking"]
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "thinking" and isinstance(b.get("thinking"), str) and b["thinking"]
            ),
            tools=[
                b["name"]
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("name"), str)
            ],
            model=None if model == "<synthetic>" else model,
        )


# Context that Codex sends as 'user' messages.
_CODEX_INJECTED = (
    "<environment_context>",
    "<user_instructions>",
    "<hook_prompt",
    "<skill>",
    "<turn_aborted>",
    "<send_user_message_question_reply",
    "<subagent_notification>",
    "# AGENTS.md instructions",
)


def _codex_user_text(content: Any) -> str:
    if isinstance(content, str):
        content = [{"type": "input_text", "text": content}]
    if not isinstance(content, list):
        return ""
    blocks = [b for b in content if not (isinstance(b, dict) and str(b.get("text", "")).lstrip().startswith(_CODEX_INJECTED))]
    return _text_of(blocks, "input_text", "text")


class _CodexParser(_Parser):
    def feed(self, entry: dict[str, Any]) -> None:
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            return
        if entry.get("type") == "turn_context":
            self.model = _str_or_none(payload.get("model")) or self.model
            return
        if entry.get("type") != "response_item":
            return
        kind = payload.get("type")
        message_id = _str_or_none(payload.get("id")) or ""
        timestamp = entry.get("timestamp")
        if kind == "message" and payload.get("role") == "user":
            if text := _codex_user_text(payload.get("content")):
                self.user(message_id, text, timestamp)
        elif kind == "message" and payload.get("role") == "assistant":
            text = _text_of(payload.get("content"), "output_text", "text")
            self.assistant(message_id, timestamp, content=text, model=self.model)
        elif kind == "reasoning":
            summary = _text_of(payload.get("summary"), "summary_text")
            self.assistant(message_id, timestamp, thinking=summary, model=self.model)
        elif kind in ("function_call", "custom_tool_call"):
            name = _str_or_none(payload.get("name"))
            self.assistant(message_id, timestamp, tools=[name] if name else [], model=self.model)


# --- Incremental loading ------------------------------------------------------------------------------


@dataclass
class _Cached:
    parser: _Parser
    inode: int
    offset: int = 0


_cache: OrderedDict[Path, _Cached] = OrderedDict()
_cache_lock = threading.Lock()


def _load_messages(conversation: _Conversation) -> list[dict[str, Any]]:
    """Logs reach hundreds of MB and are polled, so only the lines appended since the last call are parsed."""
    path = conversation.path
    with _cache_lock:
        try:
            with path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                cached = _cache.get(path)
                if cached is None or cached.inode != stat.st_ino or stat.st_size < cached.offset:
                    cached = _Cached(_new_parser(conversation), stat.st_ino)
                    _cache[path] = cached
                _cache.move_to_end(path)
                while len(_cache) > _CACHE_SIZE:
                    _cache.popitem(last=False)
                handle.seek(cached.offset)
                for line in handle:
                    # An unterminated last line may still be being written: leave it for the next call.
                    if not line.endswith(b"\n"):
                        break
                    cached.offset += len(line)
                    if (entry := _parse_line(line)) is not None:
                        cached.parser.feed(entry)
        except OSError:
            return []
        # Copies, because a later call may extend the last message while this one is being serialized.
        return [dict(message) for message in cached.parser.messages]


def _new_parser(conversation: _Conversation) -> _Parser:
    if conversation.provider == "agy":
        return _AgyParser(conversation.path.with_name("transcript_full.jsonl"))
    return _ClaudeParser() if conversation.provider == "claude" else _CodexParser()


# --- agy discovery ------------------------------------------------------------------------------------


def _agy_log(home: Path, conversation_id: str) -> Path:
    return home / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value) is not None


def _db_time(value: Any) -> float:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return 0.0
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _agy_first_prompt(path: Path) -> str:
    for entry in _head_entries(path):
        if entry.get("type") == "USER_INPUT" and isinstance(entry.get("content"), str):
            return _title_from(_agy_user_text(entry["content"]))
    return ""


def _agy_db_rows(home: Path) -> list[dict[str, Any]] | None:
    """All summaries, or None when the database cannot be read."""
    database = home / "conversation_summaries.db"
    if not database.is_file():
        return None
    wanted = (
        "conversation_id", "title", "preview", "workspace_uris", "last_modified_time",
        "parent_conversation_id", "nesting_depth", "non_top_level",
    )
    try:
        connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=0.2)
        try:
            present = {row[1] for row in connection.execute("PRAGMA table_info(conversation_summaries)")}
            columns = [name for name in wanted if name in present]
            if "workspace_uris" not in columns or "conversation_id" not in columns:
                return None
            cursor = connection.execute(f"SELECT {', '.join(columns)} FROM conversation_summaries")
            return [dict(zip(columns, row)) for row in cursor]
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        return None


def _agy_history(home: Path) -> set[tuple[str, str]]:
    """(workspace, conversation_id) pairs from the prompt history, for when the database is unavailable."""
    pairs: set[tuple[str, str]] = set()
    try:
        with (home / "history.jsonl").open("rb") as handle:
            for line in handle:
                entry = _parse_line(line)
                if entry and isinstance(entry.get("workspace"), str) and _is_id(entry.get("conversationId")):
                    pairs.add((entry["workspace"], entry["conversationId"]))
    except OSError:
        pass
    return pairs


def _agy_scan(home: Path, cwd: str, since: float = 0.0) -> Iterator[_Conversation]:
    """brain/ fallback. The transcripts do not name their workspace, so history.jsonl supplies it."""
    ids = {conversation_id for workspace, conversation_id in _agy_history(home) if normalize_cwd(workspace) == cwd}
    logs = _newest_first((_agy_log(home, conversation_id) for conversation_id in ids), since)
    for mtime, path in logs:
        yield _Conversation("agy", path.parents[2].name, path, mtime, lambda p=path: _agy_first_prompt(p))


def _agy_conversations(homes: Homes, cwd: str, since: float = 0.0) -> Iterator[_Conversation]:
    rows = _agy_db_rows(homes.agy)
    if rows is None:
        yield from _agy_scan(homes.agy, cwd, since)
        return
    found: list[_Conversation] = []
    for row in rows:
        conversation_id = row["conversation_id"]
        if row.get("non_top_level") or row.get("parent_conversation_id") or row.get("nesting_depth"):
            continue
        try:
            uris = json.loads(row["workspace_uris"] or "[]")
        except (ValueError, TypeError):
            continue
        if not _is_id(conversation_id) or not isinstance(uris, list):
            continue
        if not any(isinstance(uri, str) and normalize_cwd(uri) == cwd for uri in uris):
            continue
        path = _agy_log(homes.agy, conversation_id)
        mtime = _mtime(path)
        if mtime is None:
            continue
        title = _title_from(str(row.get("title") or row.get("preview") or ""))
        updated = max(mtime, _db_time(row.get("last_modified_time")))
        found.append(
            _Conversation("agy", conversation_id, path, updated, lambda t=title, p=path: t or _agy_first_prompt(p))
        )
    yield from sorted((c for c in found if c.updated >= since), key=lambda c: c.updated, reverse=True)


# --- claude discovery ---------------------------------------------------------------------------------


def _claude_project_dirs(home: Path, cwd: str) -> list[Path]:
    projects = home / "projects"
    try:
        directories = [entry for entry in projects.iterdir() if entry.is_dir()]
    except OSError:
        return []
    # Claude Code names the directory after the cwd (long names are cut and suffixed with a hash).
    encoded = re.sub(r"[^A-Za-z0-9]", "-", cwd)
    if len(encoded) > 200:
        return [d for d in directories if d.name.startswith(encoded[:200])]
    return [d for d in directories if d.name == encoded]


def _claude_cwd(path: Path) -> str | None:
    """The directory the session started in; None for sidechain-only logs."""
    for entry in _head_entries(path):
        if isinstance(entry.get("cwd"), str) and not entry.get("isSidechain"):
            return entry["cwd"]
    return None


def _claude_title(path: Path) -> str:
    generated = ""
    for entry in _tail_entries(path):
        # A title the user chose wins over a generated one.
        if entry.get("type") == "custom-title" and isinstance(entry.get("customTitle"), str):
            return _title_from(entry["customTitle"])
        if not generated and entry.get("type") == "ai-title" and isinstance(entry.get("aiTitle"), str):
            generated = _title_from(entry["aiTitle"])
    if generated:
        return generated
    for entry in _head_entries(path):
        if entry.get("type") == "user" and (text := _claude_user_text(entry)):
            return _title_from(text)
    return ""


def _claude_conversations(homes: Homes, cwd: str, since: float = 0.0) -> Iterator[_Conversation]:
    directories = _claude_project_dirs(homes.claude, cwd)
    logs = _newest_first((path for d in directories for path in d.glob("*.jsonl")), since)
    for mtime, path in logs:
        recorded = _claude_cwd(path)
        # Different directories can share an encoded name ('a-b' and 'a/b').
        if recorded is not None and normalize_cwd(recorded) == cwd:
            yield _Conversation("claude", path.stem, path, mtime, lambda p=path: _claude_title(p))


# --- codex discovery ----------------------------------------------------------------------------------


def _codex_meta(path: Path) -> dict[str, Any]:
    # session_meta is the first line, and carries the whole system prompt.
    first = next(_head_entries(path, 4 * 1024 * 1024), None)
    if first is None or first.get("type") != "session_meta" or not isinstance(first.get("payload"), dict):
        return {}
    return first["payload"]


def _codex_thread_names(home: Path) -> dict[str, str]:
    names: dict[str, str] = {}
    try:
        with (home / "session_index.jsonl").open("rb") as handle:
            for line in handle:
                entry = _parse_line(line)
                if entry and isinstance(entry.get("id"), str) and isinstance(entry.get("thread_name"), str):
                    names[entry["id"]] = entry["thread_name"]
    except OSError:
        pass
    return names


def _codex_first_prompt(path: Path) -> str:
    parser = _CodexParser()
    for entry in _head_entries(path):
        parser.feed(entry)
        if parser.messages and parser.messages[0]["role"] == "user":
            return _title_from(parser.messages[0]["content"])
    return ""


def _codex_conversations(homes: Homes, cwd: str, since: float = 0.0) -> Iterator[_Conversation]:
    names: dict[str, str] | None = None
    for mtime, path in _newest_first((homes.codex / "sessions").rglob("*.jsonl"), since):
        meta = _codex_meta(path)
        recorded, conversation_id = meta.get("cwd"), meta.get("id")
        if not isinstance(recorded, str) or not isinstance(conversation_id, str):
            continue
        source = meta.get("source")
        # Spawned agents have logs of their own; they are not conversations the user had.
        if meta.get("parent_thread_id") or (isinstance(source, dict) and "subagent" in source):
            continue
        if normalize_cwd(recorded) != cwd:
            continue
        if names is None:
            names = _codex_thread_names(homes.codex)
        title = _title_from(names.get(conversation_id, ""))
        yield _Conversation(
            "codex", conversation_id, path, mtime, lambda t=title, p=path: t or _codex_first_prompt(p)
        )


# Each yields the conversations of a directory updated at or after 'since', newest first.
_DISCOVERY: dict[str, Callable[..., Iterator[_Conversation]]] = {
    "agy": _agy_conversations,
    "claude": _claude_conversations,
    "codex": _codex_conversations,
}


# --- Terminal titles ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class _TitleMatch:
    expires: float
    terminal_ids: frozenset[str]
    titles: dict[str, str | None]


_title_cache: dict[tuple[Homes, str, str], _TitleMatch] = {}
_title_cache_lock = threading.Lock()


def _started(path: Path) -> float | None:
    """When the conversation began, read from the first few lines of its log."""
    for entry in islice(_head_entries(path), 20):
        if value := _str_or_none(entry.get("timestamp")) or _str_or_none(entry.get("created_at")):
            return _db_time(value) or None
    return None


def _match_titles(homes: Homes, preset: str, cwd: str, terminals: list[dict[str, Any]]) -> dict[str, str | None]:
    """Pairs the terminals of one (preset, cwd) with distinct conversations, closest activity first."""
    created = {t["terminal_id"]: _db_time(t.get("created_at")) for t in terminals}
    active = {t["terminal_id"]: _db_time(t.get("last_output_at")) or created[t["terminal_id"]] for t in terminals}
    # A conversation untouched since the oldest terminal started belongs to none of them.
    found = _DISCOVERY[preset](homes, cwd, since=min(created.values()))
    conversations = list(islice(found, MAX_CONVERSATIONS))
    pairs = sorted(
        (abs(c.updated - active[terminal_id]), -created[terminal_id], terminal_id, index)
        for index, c in enumerate(conversations)
        for terminal_id in created
        if c.updated >= created[terminal_id]
    )

    titles: dict[str, str | None] = dict.fromkeys(created)
    matched: set[str] = set()
    taken: set[int] = set()
    started: dict[int, float | None] = {}
    for _, _, terminal_id, index in pairs:
        if terminal_id in matched or index in taken:
            continue
        if index not in started:
            started[index] = _started(conversations[index].path)
        begun = started[index]
        # A conversation begun before this terminal, while another one was already open, is that one's: a
        # new terminal must not take the title of a busy neighbour.
        if begun is not None and begun < created[terminal_id] and any(at <= begun for at in created.values()):
            continue
        matched.add(terminal_id)
        taken.add(index)
        titles[terminal_id] = conversations[index].title() or None
    return titles


# --- Public API ---------------------------------------------------------------------------------------


def resolve_terminal_titles(sessions: list[dict[str, Any]], homes: Homes | None = None) -> dict[str, str | None]:
    """The conversation title of each terminal (as listed by GET /api/terminals), by terminal_id.

    None for shells and for terminals that have no conversation yet. The CLIs do not record which terminal a
    conversation belongs to, so this is a guess from the directory and the activity times.
    """
    homes = homes or Homes.from_env()
    titles: dict[str, str | None] = {}
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for session in sessions:
        titles[session["terminal_id"]] = None
        if session["preset"] in PROVIDERS:
            groups.setdefault((session["preset"], normalize_cwd(session["cwd"])), []).append(session)

    now = time.monotonic()
    for (preset, cwd), terminals in groups.items():
        key = (homes, preset, cwd)
        terminal_ids = frozenset(t["terminal_id"] for t in terminals)
        with _title_cache_lock:
            cached = _title_cache.get(key)
        # Opening or closing a terminal changes the pairing, so it does not wait for the TTL.
        if cached is None or cached.expires <= now or cached.terminal_ids != terminal_ids:
            cached = _TitleMatch(now + _TITLE_TTL_SECONDS, terminal_ids, _match_titles(homes, preset, cwd, terminals))
            with _title_cache_lock:
                for stale in [k for k, v in _title_cache.items() if v.expires <= now]:
                    del _title_cache[stale]
                _title_cache[key] = cached
        titles.update(cached.titles)
    return titles


def _find_conversations(homes: Homes, preset: str, cwd: str, wanted: str | None) -> tuple[list[_Conversation], _Conversation | None]:
    """The newest conversations (those of the terminal's own provider first), and the one to show."""
    listed: list[_Conversation] = []
    selected: _Conversation | None = None
    for providers in ([preset], [p for p in PROVIDERS if p != preset]) if preset in PROVIDERS else (PROVIDERS,):
        group: list[_Conversation] = []
        for provider in providers:
            found = _DISCOVERY[provider](homes, cwd)
            newest = list(islice(found, MAX_CONVERSATIONS))
            group.extend(newest)
            if wanted and selected is None:
                selected = next((c for c in newest if c.conversation_id == wanted), None) or next(
                    (c for c in found if c.conversation_id == wanted), None
                )
        listed.extend(sorted(group, key=lambda c: c.updated, reverse=True))
    listed = listed[:MAX_CONVERSATIONS]
    if not wanted:
        selected = listed[0] if listed else None
    elif selected is not None and selected not in listed:
        listed = [*listed[: MAX_CONVERSATIONS - 1], selected]
    return listed, selected


def read_transcript(
    terminal_id: str,
    preset: str,
    cwd: str,
    *,
    conversation_id: str | None = None,
    limit: int = DEFAULT_LIMIT,
    homes: Homes | None = None,
) -> dict[str, Any]:
    """The response of GET /api/terminals/{terminal_id}/transcript.

    Raises ValueError("CONVERSATION_NOT_FOUND: ...") for an id that is not a conversation of this directory.
    """
    limit = max(1, min(limit, MAX_LIMIT))
    listed, selected = _find_conversations(homes or Homes.from_env(), preset, normalize_cwd(cwd), conversation_id)
    if conversation_id and selected is None:
        raise ValueError(f"CONVERSATION_NOT_FOUND: no conversation '{conversation_id}' for this terminal.")

    summaries = [
        {
            "conversation_id": c.conversation_id,
            "provider": c.provider,
            "title": c.title() or c.conversation_id,
            "updated_at": _iso(c.updated),
        }
        for c in listed
    ]
    current = summaries[listed.index(selected)] if selected else None
    messages = _load_messages(selected) if selected else []
    return {
        "terminal_id": terminal_id,
        "provider": current["provider"] if current else None,
        "conversation_id": current["conversation_id"] if current else None,
        "title": current["title"] if current else "",
        "updated_at": current["updated_at"] if current else None,
        "conversations": summaries,
        "messages": messages[-limit:],
        "total_messages": len(messages),
        "truncated": len(messages) > limit,
    }
