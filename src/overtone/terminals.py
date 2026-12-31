"""Linux PTY terminal sessions for remote (Chrome PWA) clients, plus the terminal file-upload helper.

TerminalManager hosts the PTYs in the current process. RemoteTerminalManager has the same interface but keeps
them in the overtone.pty_daemon sidecar, so they outlive the process that serves the clients.

All manager methods must be called from the asyncio event loop that serves the sessions.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import codecs
import errno
import fcntl
import json
import logging
import mimetypes
import os
import pty
import pwd
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import termios
import threading
import uuid
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote, unquote

from overtone.config import DispatcherConfig
from overtone.git_worktree import resolve_current_branch
from overtone.models import utc_now_iso
from overtone.security import CLAUDE_PAYG_BLOCKED_ENV_VARS, CODEX_PAYG_BLOCKED_ENV_VARS

logger = logging.getLogger("overtone")

PRESETS = ("shell", "agy", "claude", "codex")
HISTORY_LIMIT_BYTES = 128 * 1024
MAX_SESSIONS = 32
MAX_UPLOAD_BYTES: int | None = None
# agy draws inline by default, so scrolling back never loads older turns; this selects its full-screen TUI
# for Overtone sessions only, leaving the user's own settings.json untouched.
AGY_SETTINGS_OVERRIDE = '{"altScreenMode": "always"}'
# Unsent bytes per attached client / unwritten input per session before giving up.
MAX_CLIENT_BACKLOG_BYTES = 4 * 1024 * 1024
MAX_INPUT_BACKLOG_BYTES = 4 * 1024 * 1024
CLOSE_GRACE_SECONDS = 1.0
MAX_TITLE_CHARS = 200
# The session list is polled, so git is not asked again for this long.
BRANCH_TTL_SECONDS = 10.0

PTY_SOCKET_NAME = "pty.sock"
PTY_PID_NAME = "pty_daemon.pid"
PTY_LOG_NAME = "pty_daemon.log"
# The sidecar answers these at once; the calls block the event loop, so do not wait long for a stuck one.
PTY_CALL_TIMEOUT_SECONDS = 5.0
# Covers closing a session and asking git for the branches.
PTY_SLOW_CALL_TIMEOUT_SECONDS = 60.0
PTY_START_TIMEOUT_SECONDS = 15.0

# Markers that would make an agent CLI believe it is nested inside the session that started the daemon.
_NESTED_SESSION_ENV_VARS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION")
_MIME_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
}
# Raster types that may render inline. SVG is left out because it can run scripts.
_IMAGE_MIME_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
_UPLOAD_META_LOCK = threading.Lock()
_UPLOAD_META_FILENAME = "uploads_meta.json"
_CTRL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_upload_meta_value(value: str | None, limit: int = 160) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = _CTRL_WS_RE.sub(" ", value).strip()
    if not cleaned:
        return None
    return cleaned[:limit]


def _read_upload_meta(state_dir: Path) -> dict[str, dict[str, str | None]]:
    meta_path = Path(state_dir) / _UPLOAD_META_FILENAME
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str | None]] = {}
    for key, val in raw.items():
        if isinstance(key, str) and isinstance(val, dict):
            out[key] = {
                "terminal_id": _clean_upload_meta_value(val.get("terminal_id"), 80),
                "project_name": _clean_upload_meta_value(val.get("project_name"), 120),
                "terminal_title": _clean_upload_meta_value(val.get("terminal_title"), 160),
            }
    return out


def _write_upload_meta(state_dir: Path, data: dict[str, dict[str, str | None]]) -> None:
    root = Path(state_dir)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    meta_path = root / _UPLOAD_META_FILENAME
    tmp_path = root / f".{_UPLOAD_META_FILENAME}.{uuid.uuid4().hex[:8]}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, meta_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _record_upload_meta(
    state_dir: Path,
    filename: str,
    *,
    terminal_id: str | None = None,
    project_name: str | None = None,
    terminal_title: str | None = None,
) -> dict[str, str | None]:
    entry = {
        "terminal_id": _clean_upload_meta_value(terminal_id, 80),
        "project_name": _clean_upload_meta_value(project_name, 120),
        "terminal_title": _clean_upload_meta_value(terminal_title, 160),
    }
    if any(entry.values()):
        with _UPLOAD_META_LOCK:
            data = _read_upload_meta(state_dir)
            data[filename] = entry
            _write_upload_meta(state_dir, data)
    return entry


def _remove_upload_meta(state_dir: Path, filename: str) -> None:
    with _UPLOAD_META_LOCK:
        data = _read_upload_meta(state_dir)
        if filename in data:
            del data[filename]
            _write_upload_meta(state_dir, data)


def _open_upload_file(
    state_dir: Path,
    filename: str | None,
    mime_type: str | None = None,
) -> tuple[Path, int]:
    # The path gets pasted into a CLI prompt, so keep it free of spaces and shell metacharacters.
    base = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem, ext = os.path.splitext(base)
    ext = re.sub(r"[^A-Za-z0-9]+", "", ext)[:10]
    ext = f".{ext}" if ext else ""
    if stem.lower().endswith(".tar"):  # Keep compound extensions such as .tar.gz through truncation.
        stem, ext = stem[:-4], stem[-4:] + ext
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:80] or "upload"
    # Name pasted data by its type, but leave an extensionless file such as 'Makefile' as it is.
    mime = str(mime_type or "").lower()
    if not ext and (not base or mime.startswith("image/")):
        ext = _MIME_EXTENSIONS.get(mime, "")

    upload_dir = Path(state_dir) / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = upload_dir / f"{uuid.uuid4().hex[:12]}-{stem}{ext}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    return path, fd


def upload_file(
    state_dir: Path,
    filename: str | None,
    content_base64: str,
    mime_type: str | None = None,
    *,
    terminal_id: str | None = None,
    project_name: str | None = None,
    terminal_title: str | None = None,
) -> dict[str, Any]:
    """Save a base64 payload (optionally a data: URL) under state_dir/uploads/ and return its metadata."""
    if not isinstance(content_base64, str) or not content_base64:
        raise ValueError("INVALID_REQUEST: 'content_base64' must be a non-empty string.")
    if content_base64.startswith("data:"):
        header, _, content_base64 = content_base64.partition(",")
        mime_type = mime_type or header[5:].split(";")[0]
    if MAX_UPLOAD_BYTES is not None and len(content_base64) > MAX_UPLOAD_BYTES * 3 // 2:
        raise ValueError(f"UPLOAD_TOO_LARGE: file exceeds the {MAX_UPLOAD_BYTES} byte limit.")
    try:
        data = base64.b64decode("".join(content_base64.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("INVALID_REQUEST: 'content_base64' is not valid base64.") from exc
    if MAX_UPLOAD_BYTES is not None and len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"UPLOAD_TOO_LARGE: file exceeds the {MAX_UPLOAD_BYTES} byte limit.")

    path, fd = _open_upload_file(state_dir, filename, mime_type)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    meta = _record_upload_meta(
        state_dir,
        path.name,
        terminal_id=terminal_id,
        project_name=project_name,
        terminal_title=terminal_title,
    )
    return _upload_info(path, path.stat(), meta)


async def upload_file_stream(
    state_dir: Path,
    chunks: AsyncIterator[bytes],
    filename: str | None = None,
    mime_type: str | None = None,
    *,
    terminal_id: str | None = None,
    project_name: str | None = None,
    terminal_title: str | None = None,
) -> dict[str, Any]:
    """Stream raw bytes directly into state_dir/uploads/ without buffering the whole file in memory."""
    path, fd = _open_upload_file(state_dir, filename, mime_type)
    total = 0
    try:
        with os.fdopen(fd, "wb") as fh:
            async for chunk in chunks:
                if not chunk:
                    continue
                total += len(chunk)
                if MAX_UPLOAD_BYTES is not None and total > MAX_UPLOAD_BYTES:
                    raise ValueError(f"UPLOAD_TOO_LARGE: file exceeds the {MAX_UPLOAD_BYTES} byte limit.")
                await asyncio.to_thread(fh.write, chunk)
        if total == 0:
            raise ValueError("INVALID_REQUEST: upload body must not be empty.")
        meta = _record_upload_meta(
            state_dir,
            path.name,
            terminal_id=terminal_id,
            project_name=project_name,
            terminal_title=terminal_title,
        )
        return _upload_info(path, path.stat(), meta)
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _upload_info(
    path: Path,
    info: os.stat_result,
    meta: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    # The type follows the extension only, so that the upload, list and download responses always agree.
    suffix = path.suffix.lower()
    mime, encoding = mimetypes.guess_type(f"file{suffix}")
    if suffix == ".webp":  # Missing from some system MIME tables.
        mime = "image/webp"
    if encoding:
        mime = "application/gzip" if encoding == "gzip" else None
    mime = mime or "application/octet-stream"
    prefixed = re.fullmatch(r"[0-9a-f]{12}-(.+)", path.name)
    scope = meta or {}
    return {
        "filename": path.name,
        "display_name": prefixed.group(1) if prefixed else path.name,
        "local_path": str(path),
        "size": info.st_size,
        "mime_type": mime,
        "is_image": mime in _IMAGE_MIME_TYPES,
        "created_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
        "url": f"/api/terminals/uploads/{quote(path.name, safe='')}",
        "terminal_id": scope.get("terminal_id"),
        "project_name": scope.get("project_name"),
        "terminal_title": scope.get("terminal_title"),
    }


def _is_upload_name(filename: str) -> bool:
    """A plain basename: no separators, dot entries, NUL or bytes that are not valid UTF-8."""
    if filename in ("", ".", "..") or any(c in filename for c in "/\\\0"):
        return False
    try:
        filename.encode()
    except UnicodeEncodeError:
        return False
    return True


def _stat_upload(path: Path) -> os.stat_result | None:
    """lstat of a regular file; None for anything else, including symlinks."""
    try:
        info = path.lstat()
    except OSError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def list_uploads(state_dir: Path, *, terminal_id: str | None = None) -> list[dict[str, Any]]:
    """Metadata of uploaded files, newest first, optionally scoped to a single terminal/orchestrator."""
    try:
        paths = list((Path(state_dir) / "uploads").iterdir())
    except FileNotFoundError:
        return []
    found = [(path, info) for path in paths if _is_upload_name(path.name) and (info := _stat_upload(path))]
    found.sort(key=lambda item: (item[1].st_mtime_ns, item[0].name), reverse=True)
    existing_names = {path.name for path, _ in found}
    with _UPLOAD_META_LOCK:
        meta_map = _read_upload_meta(state_dir)
        stale = [k for k in meta_map if k not in existing_names]
        if stale:
            for k in stale:
                del meta_map[k]
            try:
                _write_upload_meta(state_dir, meta_map)
            except OSError:
                pass
    items = [_upload_info(path, info, meta_map.get(path.name)) for path, info in found]
    if terminal_id:
        items = [item for item in items if item.get("terminal_id") == terminal_id]
    return items


def resolve_upload(state_dir: Path, filename: str) -> Path:
    """Path of an uploaded file, refusing anything that is not a regular file directly under uploads/."""
    if not _is_upload_name(filename):
        raise ValueError("INVALID_REQUEST: 'filename' must be a plain file name.")
    path = Path(state_dir) / "uploads" / filename
    if _stat_upload(path) is None:
        raise ValueError(f"UPLOAD_NOT_FOUND: no uploaded file named {filename!r}.")
    return path


resolve_upload_path = resolve_upload


def upload_metadata(path: Path) -> dict[str, Any]:
    """Metadata of a path returned by resolve_upload()."""
    return _upload_info(path, path.lstat())


def delete_upload(state_dir: Path, filename: str) -> dict[str, Any]:
    path = resolve_upload(state_dir, filename)
    try:
        size = path.lstat().st_size
        path.unlink()
    except FileNotFoundError:
        raise ValueError(f"UPLOAD_NOT_FOUND: no uploaded file named {filename!r}.") from None
    _remove_upload_meta(state_dir, filename)
    return {"deleted": True, "filename": filename, "freed_bytes": size}


# --- File peek: files and directories referenced from a terminal session ---------------------------------

MAX_PEEK_TEXT_BYTES = 2 * 1024 * 1024
MAX_PEEK_ENTRIES = 500
# ':33', ':33-42', '#L33', '#L33-L42' (also '#L33-42').
_LINE_SUFFIX = re.compile(r"(?::(\d{1,9})(?:-(\d{1,9}))?|#L(\d{1,9})(?:-L?(\d{1,9}))?)$")
# Explicit tables rather than mimetypes: system tables call TypeScript '.ts' a video, for one.
_PEEK_MEDIA_TYPES = {
    "image": {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
        ".webp": "image/webp", ".avif": "image/avif", ".bmp": "image/bmp", ".ico": "image/x-icon",
        ".svg": "image/svg+xml",
    },
    "video": {
        ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
        ".ogv": "video/ogg",
    },
    "audio": {
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".oga": "audio/ogg",
        ".opus": "audio/ogg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac",
    },
    "pdf": {".pdf": "application/pdf"},
    "html": {".html": "text/html", ".htm": "text/html", ".xhtml": "application/xhtml+xml"},
    "markdown": {".md": "text/markdown", ".markdown": "text/markdown", ".mdx": "text/markdown"},
}
_PEEK_EXTENSIONS = {
    ext: (kind, mime) for kind, types in _PEEK_MEDIA_TYPES.items() for ext, mime in types.items()
}
_TEXT_KINDS = ("markdown", "html", "text")


def _expand_peek_path(raw: str, cwd: Path) -> Path:
    """Unresolved absolute path of a file:// URL, '~/...', absolute or cwd-relative reference."""
    if raw[:7].lower() == "file://":
        host, slash, rest = raw[7:].partition("/")
        if host.lower() not in ("", "localhost") or not slash:
            raise ValueError("INVALID_REQUEST: only local file:///absolute/path URLs are supported.")
        return Path(unquote("/" + rest))
    if raw == "~" or raw.startswith("~/"):
        return Path.home() / raw[2:].lstrip("/")
    return cwd / raw


def _resolve_symlinks(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError) as exc:  # Python < 3.13 raises RuntimeError on a symlink loop.
        raise ValueError("NOT_FOUND: the path cannot be resolved.") from exc


def _peek_roots(cwd: str) -> tuple[Path, Path]:
    return Path(cwd).resolve(), Path.home().resolve()


def _is_within(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def _stat_or_none(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except PermissionError:
        raise ValueError("ACCESS_DENIED: permission denied.") from None
    except OSError:
        return None


def resolve_peek_path(cwd: str, reference: str | None) -> tuple[Path, int | None, int | None]:
    """(resolved path, line_start, line_end) of a readable file or directory under the cwd or the home directory.

    A line suffix is stripped only if nothing exists under the full name. The containment check comes before the
    existence check, so that nothing is revealed about paths outside the two roots.
    """
    if not reference or "\0" in reference:
        raise ValueError("INVALID_REQUEST: 'path' must be a non-empty string without NUL characters.")
    base = Path(cwd)
    target = _resolve_symlinks(_expand_peek_path(reference, base))
    roots = _peek_roots(cwd)
    line_start = line_end = None
    match = _LINE_SUFFIX.search(reference)
    if match and not os.path.exists(target):  # os.path.exists() never raises, unlike Path.exists() before 3.12.
        start, end = (match[1], match[2]) if match[1] else (match[3], match[4])
        line_start = int(start)
        line_end = int(end or start)
        target = _resolve_symlinks(_expand_peek_path(reference[: match.start()] or ".", base))
    if not _is_within(target, roots):
        raise ValueError("ACCESS_DENIED: the path is outside the terminal's directory and the home directory.")
    info = _stat_or_none(target)
    # FIFOs, sockets and devices would block or never end.
    if info is None or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError("NOT_FOUND: no such file or directory.")
    if not os.access(target, os.R_OK):
        raise ValueError("ACCESS_DENIED: permission denied.")
    return target, line_start, line_end


def _read_peek_text(path: Path, *, strict: bool) -> tuple[str | None, bool]:
    """(UTF-8 text of at most MAX_PEEK_TEXT_BYTES, truncated). With strict, None for content that is not text."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_PEEK_TEXT_BYTES + 1)
    except PermissionError:
        raise ValueError("ACCESS_DENIED: permission denied.") from None
    except OSError as exc:
        raise ValueError("NOT_FOUND: the file cannot be read.") from exc
    truncated = len(data) > MAX_PEEK_TEXT_BYTES
    data = data[:MAX_PEEK_TEXT_BYTES]
    if strict and b"\0" in data:
        return None, truncated
    decoder = codecs.getincrementaldecoder("utf-8-sig")("strict" if strict else "replace")
    try:
        # Not final when truncated: a character cut in half at the limit is dropped, not an error.
        return decoder.decode(data, final=not truncated), truncated
    except UnicodeDecodeError:
        return None, truncated


def classify_peek_file(path: Path) -> tuple[str, str, str | None, bool]:
    """(kind, mime_type, text, truncated) of a regular file; text only for markdown, html and text."""
    kind, mime = _PEEK_EXTENSIONS.get(path.suffix.lower(), (None, None))
    if kind and kind not in _TEXT_KINDS:
        return kind, mime, None, False
    text, truncated = _read_peek_text(path, strict=kind is None)
    if kind is None:
        if text is None:
            return "binary", "application/octet-stream", None, False
        kind, mime = "text", "text/plain"
    return kind, mime, text, truncated


def _modified_at(info: os.stat_result) -> str:
    return datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat()


def _list_peek_directory(path: Path, roots: tuple[Path, ...]) -> tuple[list[dict[str, Any]], int]:
    """(entries, total): directories first, then by name. Symlinks leading outside the roots reveal nothing."""
    found: list[tuple[bool, str, bool, bool]] = []
    try:
        with os.scandir(path) as scan:
            for entry in scan:
                try:
                    entry.name.encode()
                except UnicodeEncodeError:  # Cannot be sent as JSON or requested back.
                    continue
                try:
                    is_link = entry.is_symlink()
                    accessible = not is_link or _is_within(Path(entry.path).resolve(), roots)
                    is_dir = accessible and entry.is_dir()
                except (OSError, RuntimeError):
                    is_link, accessible, is_dir = True, False, False
                found.append((not is_dir, entry.name, is_link, accessible))
    except PermissionError:
        raise ValueError("ACCESS_DENIED: permission denied.") from None
    except OSError as exc:
        raise ValueError("NOT_FOUND: the directory cannot be read.") from exc
    found.sort(key=lambda item: (item[0], item[1].casefold(), item[1]))

    entries = []
    for not_dir, name, is_link, accessible in found[:MAX_PEEK_ENTRIES]:
        child = path / name
        info = None
        if accessible:
            try:
                info = child.stat()
            except OSError:  # Dangling symlink, or removed meanwhile.
                pass
        if not not_dir:
            kind = "directory"
        else:  # By extension only: sniffing hundreds of files would be slow.
            kind = _PEEK_EXTENSIONS.get(child.suffix.lower(), (None, None))[0]
        entries.append(
            {
                "name": name,
                "path": str(child),
                "is_dir": not not_dir,
                "kind": kind,  # None: unknown until the file itself is inspected.
                "size": info.st_size if info and not_dir else None,
                "modified_at": _modified_at(info) if info else None,
                "is_symlink": is_link,
                "accessible": accessible,
            }
        )
    return entries, len(found)


def _display_peek_path(path: Path, cwd: str) -> str:
    try:
        rel = path.relative_to(Path(cwd).resolve())
        return "." if str(rel) == "." else rel.as_posix()
    except ValueError:
        pass
    try:
        rel = path.relative_to(Path.home().resolve())
        return "~" if str(rel) == "." else f"~/{rel.as_posix()}"
    except ValueError:
        return str(path)


def peek_metadata(terminal_id: str, cwd: str, reference: str | None) -> dict[str, Any]:
    """Metadata of a referenced path, with the content of a text file or the entries of a directory."""
    path, line_start, line_end = resolve_peek_path(cwd, reference)
    info = _stat_or_none(path)
    if info is None:
        raise ValueError("NOT_FOUND: no such file or directory.")
    result: dict[str, Any] = {
        "terminal_id": terminal_id,
        "requested_path": reference,
        "path": str(path),
        "display_path": _display_peek_path(path, cwd),
        "name": path.name or str(path),
        "size": info.st_size,
        "modified_at": _modified_at(info),
        "line_start": line_start,
        "line_end": line_end,
    }
    if stat.S_ISDIR(info.st_mode):
        entries, total = _list_peek_directory(path, _peek_roots(cwd))
        result.update(
            kind="directory", mime_type="inode/directory", text=None, raw_url="", download_url="",
            entries=entries, total_entries=total, truncated=total > len(entries),
        )
        return result
    kind, mime, text, truncated = classify_peek_file(path)
    url = f"/api/terminals/{quote(terminal_id, safe='')}/file?path={quote(str(path), safe='')}"
    result.update(
        kind=kind, mime_type=mime, text=text, truncated=truncated,
        raw_url=url, download_url=f"{url}&download=1",
    )
    return result


# --- Directory browser: the folder picker for a new terminal's working directory -------------------------

MAX_DIRECTORY_ENTRIES = 500


def _is_utf8(text: str) -> bool:
    """False for names with undecodable bytes or lone surrogates, which cannot be sent as JSON."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def _absolute_directory_path(raw: Any, field: str) -> str:
    """`raw` with '~' expanded and symlinks resolved."""
    if not isinstance(raw, str) or not raw or "\0" in raw or not _is_utf8(raw):
        raise ValueError(f"INVALID_REQUEST: '{field}' must be a non-empty string without NUL characters.")
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        raise ValueError(f"INVALID_REQUEST: '{field}' must be an absolute path or start with '~'.")
    # Unlike Path.resolve() before Python 3.13, realpath() does not raise on a symlink loop.
    resolved = os.path.realpath(expanded)
    if not _is_utf8(resolved):
        raise ValueError(f"INVALID_REQUEST: '{field}' leads to a path that is not valid UTF-8.")
    return resolved


def _display_directory_path(path: Path, home: Path) -> str:
    if not path.is_relative_to(home):
        return str(path)
    rel = path.relative_to(home)
    return "~" if str(rel) == "." else f"~/{rel.as_posix()}"


def _can_read_directory(path: str | Path) -> bool:
    return os.access(path, os.R_OK | os.X_OK)


def _can_write_directory(path: str | Path) -> bool:
    return os.access(path, os.W_OK | os.X_OK)


def browse_directories(path: str | None = None, *, show_hidden: bool = False) -> dict[str, Any]:
    """The subdirectories of `path` (default: the home directory).

    If `path` is not a directory, its nearest readable ancestor is listed and requested_missing is set.
    An existing directory that cannot be read raises ACCESS_DENIED.
    """
    home = Path(os.path.realpath(Path.home()))
    target = Path(_absolute_directory_path(path, "path")) if path else home
    info = _stat_or_none(target)
    requested_missing = info is None or not stat.S_ISDIR(info.st_mode)
    if requested_missing:
        # os.path.isdir() never raises, so unreachable ancestors are simply skipped.
        ancestor = next((p for p in target.parents if os.path.isdir(p) and _can_read_directory(p)), None)
        if ancestor is None:
            raise ValueError("ACCESS_DENIED: no readable directory leads to the path.")
        target = ancestor
    elif not _can_read_directory(target):
        raise ValueError("ACCESS_DENIED: permission denied.")

    found: list[tuple[str, bool]] = []  # (name, is_symlink)
    try:
        with os.scandir(target) as scan:
            for entry in scan:
                if not _is_utf8(entry.name) or (not show_hidden and entry.name.startswith(".")):
                    continue
                try:
                    if entry.is_dir():  # False for a dangling symlink.
                        found.append((entry.name, entry.is_symlink()))
                except OSError:  # A symlink loop, or a target that may not be examined.
                    continue
    except PermissionError:
        raise ValueError("ACCESS_DENIED: permission denied.") from None
    except OSError as exc:
        raise ValueError("NOT_FOUND: the directory cannot be read.") from exc
    found.sort(key=lambda item: (item[0].casefold(), item[0]))

    entries = []
    for name, is_link in found[:MAX_DIRECTORY_ENTRIES]:
        child = os.path.join(target, name)
        entries.append(
            {
                "name": name,
                "path": child,
                "readable": _can_read_directory(child),
                "writable": _can_write_directory(child),
                "is_git_repo": os.path.exists(os.path.join(child, ".git")),
                "is_symlink": is_link,
            }
        )
    return {
        "path": str(target),
        "display_path": _display_directory_path(target, home),
        "parent": None if target == target.parent else str(target.parent),
        "home": str(home),
        "can_create": _can_write_directory(target),
        "requested_missing": requested_missing,
        "entries": entries,
        "total_entries": len(found),
        "truncated": len(found) > len(entries),
    }


def create_directory(parent: str, name: str) -> dict[str, Any]:
    """Create the single directory `name` in the existing directory `parent`."""
    if (
        not isinstance(name, str)
        or name in ("", ".", "..")
        or any(c in name for c in "/\\\0")
        or not _is_utf8(name)
    ):
        raise ValueError("INVALID_REQUEST: 'name' must be a plain directory name.")
    base = Path(_absolute_directory_path(parent, "parent"))
    info = _stat_or_none(base)
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise ValueError("INVALID_REQUEST: 'parent' is not an existing directory.")
    if not _can_write_directory(base):
        raise ValueError("ACCESS_DENIED: permission denied.")
    path = base / name
    try:
        path.mkdir()
    except FileExistsError:
        raise ValueError(f"ALREADY_EXISTS: '{name}' already exists.") from None
    except OSError as exc:
        code = "ACCESS_DENIED" if isinstance(exc, PermissionError) or exc.errno == errno.EROFS else "INVALID_REQUEST"
        raise ValueError(f"{code}: cannot create '{name}': {exc.strerror or exc}.") from exc
    home = Path(os.path.realpath(Path.home()))
    return {"path": str(path), "display_path": _display_directory_path(path, home), "name": name}


def _winsize(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1000:
        raise ValueError(f"INVALID_REQUEST: '{name}' must be an integer between 1 and 1000.")
    return value


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _session_members(sid: int) -> list[int]:
    """PIDs in the PTY's session. Job-control shells use one process group per job, so killpg is not enough."""
    members: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as fh:
                fields = fh.read().rsplit(b")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if int(fields[3]) == sid and fields[0] != b"Z":
            members.append(int(entry))
    return members


def _signal_all(pids: list[int], sig: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


class Subscriber:
    """Output queue of one attached client: bytes chunks, control dicts, or None when it fell too far behind."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes | dict[str, Any] | None] = asyncio.Queue()
        self.backlog = 0

    async def get(self) -> bytes | dict[str, Any] | None:
        item = await self.queue.get()
        if isinstance(item, bytes):
            self.backlog -= len(item)
        return item

    def put_output(self, chunk: bytes) -> bool:
        """Queue PTY output. False: the client fell too far behind and must be dropped."""
        self.backlog += len(chunk)
        if self.backlog > MAX_CLIENT_BACKLOG_BYTES:
            self.queue.put_nowait(None)
            return False
        self.queue.put_nowait(chunk)
        return True


def _history_start(data: bytes | bytearray, limit: int) -> int:
    """Where to cut `data` to keep at most its last `limit` bytes without starting inside a UTF-8 character."""
    start = max(0, len(data) - limit)
    while 0 < start < len(data) and data[start] & 0xC0 == 0x80:
        start += 1
    return start


class PrivateModes:
    """The DEC private modes that a client needs restored when the output that set them is no longer replayed."""

    ALT_SCREEN = frozenset({47, 1047, 1049})
    TRACKED = ALT_SCREEN | {1000, 1002, 1003, 1004, 1006, 2004}  # Mouse, focus events and bracketed paste.
    # DECSET/DECRST, or RIS, which resets every mode.
    _SEQUENCE = re.compile(rb"\x1b(?:\[\?([0-9;]{1,64})([hl])|c)")
    _INCOMPLETE = re.compile(rb"\x1b(?:\[(?:\?[0-9;]{0,64})?)?\Z")

    def __init__(self) -> None:
        self._enabled: dict[int, None] = {}  # In the order they were set: the last mouse mode wins.
        self._pending = b""

    @property
    def alt_screen(self) -> bool:
        return not self.ALT_SCREEN.isdisjoint(self._enabled)

    def feed(self, chunk: bytes) -> None:
        data = self._pending + chunk
        for match in self._SEQUENCE.finditer(data):
            if match[1] is None:
                self._enabled.clear()
                continue
            for mode in (int(param) for param in match[1].split(b";") if param):
                if mode not in self.TRACKED:
                    continue
                # Any of the alt-screen modes leaves the alt screen, whichever one entered it.
                for old in self.ALT_SCREEN if mode in self.ALT_SCREEN else (mode,):
                    self._enabled.pop(old, None)
                if match[2] == b"h":
                    self._enabled[mode] = None
        incomplete = self._INCOMPLETE.search(data)
        self._pending = incomplete[0] if incomplete else b""

    def restore_sequence(self) -> bytes:
        return b"".join(b"\x1b[?%dh" % mode for mode in self._enabled)


class TerminalSession:
    def __init__(self, terminal_id: str, preset: str, cwd: str, title: str, pid: int, fd: int, cols: int, rows: int):
        self.terminal_id = terminal_id
        self.preset = preset
        self.cwd = cwd
        self.project_name = Path(cwd).name or cwd
        self.title = ""
        self.rename(title)
        self.branch: str | None = None
        self.branch_checked_at: float | None = None
        self.pid = pid
        self.cols = cols
        self.rows = rows
        self.created_at = utc_now_iso()
        self.last_output_at = self.created_at
        self.exit_code: int | None = None
        self.exited = asyncio.Event()
        self._fd: int | None = fd
        self._history = bytearray()
        self._history_truncated = False
        self._modes = PrivateModes()
        self._input = bytearray()
        self._subscribers: set[Subscriber] = set()
        self._loop = asyncio.get_running_loop()
        os.set_blocking(fd, False)
        self._pidfd = os.pidfd_open(pid)
        self._loop.add_reader(fd, self._on_output)
        self._loop.add_reader(self._pidfd, self._on_exit)

    def to_dict(self) -> dict[str, Any]:
        return {
            "terminal_id": self.terminal_id,
            "preset": self.preset,
            "cwd": self.cwd,
            "title": self.title,
            "project_name": self.project_name,
            "branch": self.branch,
            "last_output_at": self.last_output_at,
            "pid": self.pid,
            "cols": self.cols,
            "rows": self.rows,
            "created_at": self.created_at,
            "status": "exited" if self.exited.is_set() else "running",
            "exit_code": self.exit_code,
        }

    def rename(self, title: str) -> None:
        """A blank title falls back to the directory name."""
        self.title = title.strip()[:MAX_TITLE_CHARS] or self.project_name

    async def refresh_branch(self) -> None:
        now = self._loop.time()
        if self.branch_checked_at is not None and now - self.branch_checked_at < BRANCH_TTL_SECONDS:
            return
        self.branch_checked_at = now
        branch = await resolve_current_branch(self.cwd)
        self.branch = None if branch == "local" else branch  # 'local' means not a usable repository.

    @property
    def history(self) -> bytes:
        """What a client replays to catch up: at most HISTORY_LIMIT_BYTES."""
        if not self._history_truncated or self.exited.is_set():
            return bytes(self._history)
        restore = self._modes.restore_sequence()
        if self._modes.alt_screen:
            # The rest are updates to a frame that is gone. The client makes the TUI redraw instead.
            return restore
        return restore + self._history[_history_start(self._history, HISTORY_LIMIT_BYTES - len(restore)) :]

    def attach(self) -> tuple[bytes, Subscriber]:
        """Atomically (w.r.t. the event loop) snapshot history and subscribe to subsequent output."""
        sub = Subscriber()
        if self.exited.is_set():
            sub.queue.put_nowait({"type": "exit", "exit_code": self.exit_code})
        else:
            self._subscribers.add(sub)
        return self.history, sub

    def detach(self, sub: Subscriber) -> None:
        self._subscribers.discard(sub)

    def _read_chunk(self) -> bool:
        if self._fd is None:
            return False
        try:
            chunk = os.read(self._fd, 65536)
        except BlockingIOError:
            return False
        except OSError:  # EIO: every slave descriptor is closed.
            chunk = b""
        if not chunk:
            self._loop.remove_reader(self._fd)
            return False

        self.last_output_at = utc_now_iso()
        self._history.extend(chunk)
        self._modes.feed(chunk)
        if start := _history_start(self._history, HISTORY_LIMIT_BYTES):
            del self._history[:start]
            self._history_truncated = True

        for sub in list(self._subscribers):
            if not sub.put_output(chunk):
                self._subscribers.discard(sub)
        return True

    def _on_output(self) -> None:
        self._read_chunk()

    def write(self, data: bytes) -> None:
        if self._fd is None:
            return
        if len(self._input) + len(data) > MAX_INPUT_BACKLOG_BYTES:
            raise ValueError("INPUT_TOO_LARGE: the terminal is not consuming input.")
        self._input.extend(data)
        self._flush_input()

    def _flush_input(self) -> None:
        if self._fd is None:
            return
        try:
            while self._input:
                del self._input[: os.write(self._fd, self._input)]
        except BlockingIOError:
            self._loop.add_writer(self._fd, self._flush_input)
            return
        except OSError:
            self._input.clear()
        self._loop.remove_writer(self._fd)

    def resize(self, cols: int, rows: int) -> None:
        cols, rows = _winsize(cols, "cols"), _winsize(rows, "rows")
        if self._fd is not None:
            _set_winsize(self._fd, cols, rows)
            self.cols, self.rows = cols, rows

    def _on_exit(self) -> None:
        self._loop.remove_reader(self._pidfd)
        # Bounded drain: a surviving background job could keep writing forever.
        for _ in range(256):
            if not self._read_chunk():
                break
        if self._fd is not None:
            self._loop.remove_reader(self._fd)
            self._loop.remove_writer(self._fd)
            os.close(self._fd)
            self._fd = None
        # Signal leftovers while the unreaped leader still reserves the session id.
        _signal_all(_session_members(self.pid), signal.SIGHUP)
        try:
            _, status = os.waitpid(self.pid, 0)
            self.exit_code = os.waitstatus_to_exitcode(status)
        except ChildProcessError:
            self.exit_code = None
        os.close(self._pidfd)
        self.exited.set()
        for sub in self._subscribers:
            sub.queue.put_nowait({"type": "exit", "exit_code": self.exit_code})
        self._subscribers.clear()

    async def close(self) -> None:
        """Hang up the whole PTY session, then SIGKILL whatever ignored it."""
        if self.exited.is_set():
            return
        members = _session_members(self.pid)
        _signal_all(members, signal.SIGHUP)
        _signal_all(members, signal.SIGCONT)
        deadline = self._loop.time() + CLOSE_GRACE_SECONDS
        while self._loop.time() < deadline and (not self.exited.is_set() or _session_members(self.pid)):
            await asyncio.sleep(0.05)
        _signal_all(_session_members(self.pid), signal.SIGKILL)
        try:
            await asyncio.wait_for(self.exited.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.error("Terminal %s (pid %d) did not exit after SIGKILL", self.terminal_id, self.pid)


def _build_env(config: DispatcherConfig, terminal_id: str) -> dict[str, str]:
    env = dict(os.environ)
    blocked: tuple[str, ...] = _NESTED_SESSION_ENV_VARS
    if not config.billing.allow_paid_api:
        blocked += CLAUDE_PAYG_BLOCKED_ENV_VARS + CODEX_PAYG_BLOCKED_ENV_VARS
    for name in blocked:
        env.pop(name, None)
    home = env.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir
    paths = (env.get("PATH") or os.defpath).split(os.pathsep)
    local_bin = os.path.join(home, ".local", "bin")
    if local_bin not in paths:
        paths.append(local_bin)
    env.update(HOME=home, PATH=os.pathsep.join(paths), TERM="xterm-256color", COLORTERM="truecolor")
    env.setdefault("LANG", "C.UTF-8")
    env["OVERTONE_TERMINAL_ID"] = terminal_id
    return env


def _preset_binary(config: DispatcherConfig, preset: str, env: dict[str, str]) -> str:
    if preset == "shell":
        return env.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell or "/bin/bash"
    binary = {
        "claude": config.claude_code.binary,
        "codex": config.codex_cli.binary,
        "agy": config.agy_cli.binary,
    }[preset]
    return os.path.expanduser(binary)


def detect_presets(config: DispatcherConfig) -> dict[str, dict[str, Any]]:
    """Which presets can be launched on this host, resolved exactly as a launch would.

    `binary` is the absolute path when installed, otherwise the command that was looked for.
    """
    env = _build_env(config, "")
    presets: dict[str, dict[str, Any]] = {}
    for preset in sorted(PRESETS):
        binary = _preset_binary(config, preset, env)
        resolved = shutil.which(binary, path=env["PATH"])
        presets[preset] = {
            "installed": resolved is not None,
            "binary": os.path.abspath(resolved) if resolved else binary,
        }
    return presets


def _build_argv(config: DispatcherConfig, preset: str, env: dict[str, str]) -> list[str]:
    argv = [_preset_binary(config, preset, env)]
    if preset == "shell":
        argv.append("-l")
    elif preset == "agy":
        argv += ["--settings", AGY_SETTINGS_OVERRIDE]
    resolved = shutil.which(argv[0], path=env["PATH"])
    if resolved is None:
        raise ValueError(f"TERMINAL_COMMAND_NOT_FOUND: '{argv[0]}' is not installed on the host.")
    # The child chdirs before exec, so a relative path would resolve against the wrong directory.
    return [os.path.abspath(resolved), *argv[1:]]


class CwdNotFoundError(ValueError):
    """The working directory does not exist yet; retrying with create_cwd=True creates it."""

    def __init__(self, cwd: str) -> None:
        super().__init__(f"CWD_NOT_FOUND: '{cwd}' does not exist.")
        self.cwd = cwd


def _check_creatable(workdir: str) -> None:
    """Refuse a missing `workdir` that creating directories cannot produce, so that nobody is offered to."""
    ancestor = workdir
    while not os.path.lexists(ancestor) and ancestor != os.path.dirname(ancestor):
        ancestor = os.path.dirname(ancestor)
    if "\0" in workdir or not os.path.isdir(ancestor):
        raise ValueError(f"INVALID_CWD: '{workdir}' is not a directory.")
    if ancestor != workdir and not os.access(ancestor, os.W_OK | os.X_OK):
        raise ValueError(f"INVALID_CWD: cannot create '{workdir}': permission denied in '{ancestor}'.")


def plan_launch(
    config: DispatcherConfig,
    preset: str = "shell",
    cwd: str | None = None,
    *,
    cols: int = 80,
    rows: int = 24,
    title: str | None = None,
    create_cwd: bool = False,
) -> dict[str, Any]:
    """Validate a create() request and resolve it to the JSON-compatible arguments of TerminalManager.spawn().

    This runs in the client, so a long-lived sidecar never applies an outdated config or environment.
    A missing cwd raises CwdNotFoundError, unless create_cwd is set and it is created here.
    """
    if preset not in PRESETS:
        raise ValueError(f"INVALID_REQUEST: preset must be one of {', '.join(PRESETS)}.")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("INVALID_REQUEST: 'cwd' must be a string.")
    if not isinstance(create_cwd, bool):
        raise ValueError("INVALID_REQUEST: 'create_cwd' must be a boolean.")
    cols, rows = _winsize(cols, "cols"), _winsize(rows, "rows")

    terminal_id = f"term-{uuid.uuid4().hex}"
    env = _build_env(config, terminal_id)
    workdir = os.path.abspath(os.path.expanduser(cwd or env["HOME"]))
    _check_creatable(workdir)
    # Resolved first, so that a launch which cannot succeed neither offers nor creates a directory.
    argv = _build_argv(config, preset, env)
    if not os.path.isdir(workdir):
        if not create_cwd:
            raise CwdNotFoundError(workdir)
        try:
            os.makedirs(workdir, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"INVALID_CWD: cannot create '{workdir}': {exc.strerror or exc}.") from exc
    env["PWD"] = workdir
    return {
        "terminal_id": terminal_id,
        "preset": preset,
        "cwd": workdir,
        "title": str(title or ""),
        "argv": argv,
        "env": env,
        "cols": cols,
        "rows": rows,
    }


class TerminalManager:
    def __init__(self, config: DispatcherConfig) -> None:
        self.config = config
        self._sessions: dict[str, TerminalSession] = {}

    def create(self, *args: Any, **kwargs: Any) -> TerminalSession:
        """Takes the arguments of plan_launch(), except the config."""
        return self.spawn(**plan_launch(self.config, *args, **kwargs))

    def spawn(
        self,
        *,
        terminal_id: str,
        preset: str,
        cwd: str,
        title: str,
        argv: list[str],
        env: dict[str, str],
        cols: int,
        rows: int,
    ) -> TerminalSession:
        if len(self._sessions) >= MAX_SESSIONS:
            finished = next((tid for tid, s in self._sessions.items() if s.exited.is_set()), None)
            if finished is None:
                raise ValueError(f"TERMINAL_LIMIT_REACHED: at most {MAX_SESSIONS} terminals can be open.")
            del self._sessions[finished]

        with warnings.catch_warnings():
            # The child only performs async-signal-safe-ish setup before exec.
            warnings.simplefilter("ignore", DeprecationWarning)
            pid, fd = pty.fork()
        if pid == 0:
            try:
                for sig in (signal.SIGPIPE, signal.SIGXFSZ, signal.SIGINT, signal.SIGQUIT, signal.SIGHUP):
                    signal.signal(sig, signal.SIG_DFL)
                signal.pthread_sigmask(signal.SIG_SETMASK, set())
                _set_winsize(0, cols, rows)
                os.chdir(cwd)
                os.execve(argv[0], argv, env)
            except BaseException as exc:
                os.write(2, f"overtone: failed to start terminal: {exc}\r\n".encode("utf-8", "replace"))
            finally:
                os._exit(127)

        session = TerminalSession(terminal_id, preset, cwd, title, pid, fd, cols, rows)
        self._sessions[terminal_id] = session
        return session

    def get(self, terminal_id: str) -> TerminalSession:
        session = self._sessions.get(terminal_id)
        if session is None:
            raise ValueError(f"TERMINAL_NOT_FOUND: no terminal '{terminal_id}'.")
        return session

    def list(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self._sessions.values()]

    async def refresh_branches(self) -> None:
        await asyncio.gather(*(s.refresh_branch() for s in list(self._sessions.values())))

    def rename(self, terminal_id: str, title: Any) -> TerminalSession:
        session = self.get(terminal_id)
        if not isinstance(title, str):
            raise ValueError("INVALID_REQUEST: 'title' must be a string.")
        session.rename(title)
        return session

    async def close(self, terminal_id: str) -> dict[str, Any]:
        session = self.get(terminal_id)
        await session.close()
        self._sessions.pop(terminal_id, None)
        return session.to_dict()

    async def stop(self) -> None:
        """The PTYs live in this process, so they end with it."""
        await self.close_all()

    async def close_all(self) -> None:
        sessions = list(self._sessions.values())
        self._sessions.clear()
        await asyncio.gather(*(s.close() for s in sessions), return_exceptions=True)


# --- PTY sidecar client ---------------------------------------------------------------------------------
#
# Wire protocol on {state_dir}/pty.sock: every message is a frame of a kind byte, a big-endian uint32 length and
# the payload. A connection carries one request (JSON {"op": ...}, followed by a data frame for "write") and one
# reply (JSON {"ok": true, "result": ...} or {"ok": false, "error": "CODE: ..."}). After the reply to "attach" the
# sidecar keeps sending: the history as one data frame, then output as data frames and control messages as JSON.
#
# A running sidecar survives Overtone updates, so a newer client must keep working with an older sidecar.

FRAME_HEADER = struct.Struct(">cI")
FRAME_JSON = b"J"
FRAME_DATA = b"D"


def json_frame(message: Any) -> bytes:
    return data_frame(json.dumps(message).encode("ascii"), FRAME_JSON)


def data_frame(payload: bytes, kind: bytes = FRAME_DATA) -> bytes:
    return FRAME_HEADER.pack(kind, len(payload)) + payload


class PtyDaemonError(ValueError):
    """The sidecar cannot be started or does not answer. A ValueError, so that clients receive the message."""

    def __init__(self, detail: Any) -> None:
        super().__init__(f"PTY_DAEMON_UNAVAILABLE: {detail}")


def connect_pty_daemon(state_dir: Path) -> socket.socket | None:
    """A blocking connection to the sidecar, or None if it is not running."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(PTY_CALL_TIMEOUT_SECONDS)
        sock.connect(str(Path(state_dir) / PTY_SOCKET_NAME))
    except (FileNotFoundError, ConnectionRefusedError):
        sock.close()
        return None
    except OSError as exc:
        sock.close()
        raise PtyDaemonError(exc) from exc
    return sock


def start_pty_daemon(state_dir: Path) -> None:
    """Start the sidecar unless it is running. Returns once it accepts connections."""
    package_root = str(Path(__file__).resolve().parent.parent)
    python_path = [package_root, *filter(None, [os.environ.get("PYTHONPATH")])]
    log_path = Path(state_dir) / PTY_LOG_NAME
    try:
        log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(log_fd, "wb") as log_fh:
            # This process only launches the sidecar and exits, so the sidecar never becomes our zombie.
            subprocess.run(
                [sys.executable, "-m", "overtone.pty_daemon", "--state-dir", str(state_dir)],
                cwd="/",
                env={**os.environ, "PYTHONPATH": os.pathsep.join(python_path)},
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                start_new_session=True,
                timeout=PTY_START_TIMEOUT_SECONDS,
                check=True,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("Could not start the PTY sidecar: %s", exc)
        raise PtyDaemonError(f"the PTY sidecar did not start; see {log_path}") from exc


def _recv_exactly(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(min(size - len(data), 1 << 20))
        if not chunk:
            raise ConnectionResetError("the PTY sidecar closed the connection")
        data += chunk
    return bytes(data)


def _recv_frame(sock: socket.socket) -> bytes:
    _, size = FRAME_HEADER.unpack(_recv_exactly(sock, FRAME_HEADER.size))
    return _recv_exactly(sock, size)


def _reply_result(payload: bytes) -> Any:
    reply = json.loads(payload)
    if not reply["ok"]:
        raise ValueError(reply["error"])
    return reply["result"]


class RemoteSubscriber(Subscriber):
    """Feeds the output that the sidecar streams over `sock` into the queue."""

    def __init__(self, sock: socket.socket | None) -> None:
        super().__init__()
        self._sock = sock
        self._buffer = bytearray()
        self._loop = asyncio.get_running_loop()
        if sock is None:
            self.queue.put_nowait(None)
        else:
            sock.setblocking(False)
            self._loop.add_reader(sock, self._on_readable)

    def disconnect(self) -> None:
        if self._sock is not None:
            self._loop.remove_reader(self._sock)
            self._sock.close()
            self._sock = None

    def drop(self) -> None:
        """Disconnect and tell the client to reconnect."""
        if self._sock is not None:
            self.disconnect()
            self.queue.put_nowait(None)

    def _on_readable(self) -> None:
        assert self._sock is not None
        try:
            chunk = self._sock.recv(1 << 18)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            self.drop()
            return
        self._buffer += chunk
        while len(self._buffer) >= FRAME_HEADER.size:
            kind, size = FRAME_HEADER.unpack_from(self._buffer)
            end = FRAME_HEADER.size + size
            if len(self._buffer) < end:
                return
            payload = bytes(self._buffer[FRAME_HEADER.size : end])
            del self._buffer[:end]
            if kind == FRAME_DATA:
                if not self.put_output(payload):
                    self.disconnect()
                    return
                continue
            message = json.loads(payload)
            self.queue.put_nowait(message)
            if message.get("type") == "exit":  # Nothing follows, and the client must not be told to reconnect.
                self.disconnect()
                return


class RemoteTerminalSession:
    """Handle to a session in the sidecar. to_dict() is the state as of the last call made through the handle."""

    def __init__(self, manager: RemoteTerminalManager, info: dict[str, Any]) -> None:
        self._manager = manager
        self._info = info
        self.terminal_id: str = info["terminal_id"]
        self.pid: int = info["pid"]

    def to_dict(self) -> dict[str, Any]:
        return dict(self._info)

    def rename(self, title: str) -> None:
        self._info = self._manager.call("rename", terminal_id=self.terminal_id, title=title)

    def resize(self, cols: int, rows: int) -> None:
        self._info = self._manager.call("resize", terminal_id=self.terminal_id, cols=cols, rows=rows)

    def write(self, data: bytes) -> None:
        self._manager.call("write", data, terminal_id=self.terminal_id)

    async def refresh_branch(self) -> None:
        self._info = await self._manager.call_async("refresh_branch", terminal_id=self.terminal_id)

    def attach(self) -> tuple[bytes, Subscriber]:
        return self._manager.attach(self.terminal_id)

    def detach(self, sub: Subscriber) -> None:
        self._manager.detach(sub)


class RemoteTerminalManager:
    """TerminalManager interface for PTYs hosted by the sidecar, which create() starts on demand.

    Without a running sidecar there are no terminals, so the other methods do not start one. Quick calls are
    synchronous because TerminalManager's are; each is one round trip on a local socket.
    """

    def __init__(self, config: DispatcherConfig) -> None:
        self.config = config
        self._subscribers: set[RemoteSubscriber] = set()

    def _connect(self, params: dict[str, Any]) -> socket.socket:
        sock = connect_pty_daemon(self.config.state_dir)
        if sock is None:
            raise ValueError(f"TERMINAL_NOT_FOUND: no terminal '{params.get('terminal_id')}'.")
        return sock

    def call(self, op: str, data: bytes | None = None, **params: Any) -> Any:
        with self._connect(params) as sock:
            return self._exchange(sock, op, data, params)

    @staticmethod
    def _exchange(sock: socket.socket, op: str, data: bytes | None, params: dict[str, Any]) -> Any:
        try:
            sock.sendall(json_frame({**params, "op": op}) + (b"" if data is None else data_frame(data)))
            payload = _recv_frame(sock)
        except OSError as exc:
            raise PtyDaemonError(exc) from exc
        return _reply_result(payload)

    async def call_async(self, op: str, **params: Any) -> Any:
        """For operations that take the sidecar a while."""
        reader, writer = await asyncio.open_unix_connection(sock=self._connect(params))
        try:
            async with asyncio.timeout(PTY_SLOW_CALL_TIMEOUT_SECONDS):
                writer.write(json_frame({**params, "op": op}))
                _, size = FRAME_HEADER.unpack(await reader.readexactly(FRAME_HEADER.size))
                payload = await reader.readexactly(size)
        except (OSError, EOFError) as exc:  # OSError includes TimeoutError.
            raise PtyDaemonError(str(exc) or "timed out") from exc
        finally:
            writer.close()
        return _reply_result(payload)

    def _is_running(self) -> bool:
        sock = connect_pty_daemon(self.config.state_dir)
        if sock is None:
            return False
        sock.close()
        return True

    def create(self, *args: Any, **kwargs: Any) -> RemoteTerminalSession:
        """Takes the arguments of plan_launch(), except the config."""
        plan = plan_launch(self.config, *args, **kwargs)
        if not self._is_running():
            start_pty_daemon(self.config.state_dir)
        return RemoteTerminalSession(self, self.call("spawn", **plan))

    def get(self, terminal_id: str) -> RemoteTerminalSession:
        return RemoteTerminalSession(self, self.call("get", terminal_id=terminal_id))

    def list(self) -> list[dict[str, Any]]:
        return self.call("list") if self._is_running() else []

    async def refresh_branches(self) -> None:
        if self._is_running():
            await self.call_async("refresh_branches")

    def rename(self, terminal_id: str, title: Any) -> RemoteTerminalSession:
        return RemoteTerminalSession(self, self.call("rename", terminal_id=terminal_id, title=title))

    async def close(self, terminal_id: str) -> dict[str, Any]:
        return await self.call_async("close", terminal_id=terminal_id)

    def attach(self, terminal_id: str) -> tuple[bytes, Subscriber]:
        """Never raises: if the session is gone, the client is told to reconnect and then learns why."""
        sock = None
        try:
            sock = self._connect({"terminal_id": terminal_id})
            self._exchange(sock, "attach", None, {"terminal_id": terminal_id})
            history = _recv_frame(sock)
        except (ValueError, OSError) as exc:
            logger.warning("Could not attach to terminal %s: %s", terminal_id, exc)
            if sock is not None:
                sock.close()
            return b"", RemoteSubscriber(None)
        sub = RemoteSubscriber(sock)
        self._subscribers.add(sub)
        return history, sub

    def detach(self, sub: Subscriber) -> None:
        if isinstance(sub, RemoteSubscriber):
            self._subscribers.discard(sub)
            sub.disconnect()

    async def stop(self) -> None:
        """Detach every client. The terminals keep running in the sidecar."""
        for sub in self._subscribers:
            sub.drop()
        self._subscribers.clear()
