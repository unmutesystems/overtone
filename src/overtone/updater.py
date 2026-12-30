"""Update checks against a static manifest on the GitHub Releases CDN, and verified self-upgrade.

`scripts/release.sh` attaches `latest.json` and `overtone-vX.Y.Z.tar.gz` to each GitHub release. Only the CDN is ever
contacted: api.github.com allows 60 unauthenticated requests per hour and IP address, which users behind a shared
address would exhaust.

Files in STATE_DIR/updates: check.json (last manifest), state.json (last upgrade), upgrade.lock, and upgrade.log.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import logging
import os
import random
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

import httpx

from overtone import __version__
from overtone.config import DEFAULT_INSTALL_DIR, PACKAGE_DIR, DispatcherConfig
from overtone.daemon import probe_daemon_health, read_daemon_pid, stop_daemon
from overtone.lifecycle import OvertonePaths, load_manifest
from overtone.models import ACTIVE_STATUSES, utc_now_iso

logger = logging.getLogger("overtone.updater")

CHANGELOG_PATH = PACKAGE_DIR / "assets" / "CHANGELOG.md"
# "LOCK_FD:STATE_DIR", handed over from the daemon to the `overtone upgrade --from-daemon` process it starts.
HANDOVER_ENV = "OVERTONE_UPGRADE_HANDOVER"

MAX_RELEASES = 50
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 20_000
MIN_CHECK_INTERVAL_SECONDS = 60
CHECK_JITTER = 0.1
FAILED_CHECK_RETRY_SECONDS = 1800
PIP_TIMEOUT_SECONDS = 900
RESTART_TIMEOUT_SECONDS = 30.0

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SEMVER_RE = re.compile(
    r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?"
)
_CHANGELOG_HEADING_RE = re.compile(r"^## \[?v?(\d+\.\d+\.\d+[^\s\]]*)\]?(?:\s+-\s+(\d{4}-\d{2}-\d{2}))?\s*$", re.MULTILINE)


class UpdateError(RuntimeError):
    """The message starts with an error code, like every other API error ("CODE: text")."""

    @property
    def code(self) -> str:
        return str(self).split(":", 1)[0]


# ---------- versions and release notes ----------


def parse_version(version: str) -> tuple[Any, ...]:
    """Sort key implementing SemVer precedence; build metadata is ignored."""
    match = _SEMVER_RE.fullmatch(version.strip())
    if match is None:
        raise ValueError(f"Not a semantic version: {version!r}")
    major, minor, patch, pre = match.groups()
    # A release sorts after its pre-releases; numeric identifiers sort before alphanumeric ones.
    identifiers = tuple((0, int(i), "") if i.isdigit() else (1, 0, i) for i in pre.split(".")) if pre else ()
    return int(major), int(minor), int(patch), pre is None, identifiers


def compare_versions(a: str, b: str) -> int:
    left, right = parse_version(a), parse_version(b)
    return (left > right) - (left < right)


def is_newer(candidate: str | None, current: str) -> bool:
    try:
        return candidate is not None and compare_versions(candidate, current) > 0
    except ValueError:
        return False


def parse_changelog(text: str) -> list[dict[str, Any]]:
    """Releases from `## [X.Y.Z] - YYYY-MM-DD` sections, in file order."""
    headings = list(_CHANGELOG_HEADING_RE.finditer(text))
    releases = []
    for heading, following in zip(headings, [*headings[1:], None]):
        version, date = heading.groups()
        releases.append(
            {
                "version": version,
                "tag": f"v{version}",
                "published_at": f"{date}T00:00:00Z" if date else None,
                "notes": text[heading.end() : following.start() if following else len(text)].strip(),
                "release_url": None,
            }
        )
    return releases


def bundled_releases() -> list[dict[str, Any]]:
    try:
        return parse_changelog(CHANGELOG_PATH.read_text(encoding="utf-8"))
    except OSError:
        return []


# ---------- HTTP ----------


def _check_url(url: str) -> None:
    """HTTPS only (plain HTTP just on loopback, for local testing), and never the GitHub REST API."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise UpdateError(f"INVALID_UPDATE_URL: {url!r}: {exc}") from exc
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" and not (parts.scheme == "http" and host in _LOOPBACK_HOSTS):
        raise UpdateError(f"INVALID_UPDATE_URL: {url!r} is not an https URL.")
    if host.rstrip(".") == "api.github.com":
        raise UpdateError("INVALID_UPDATE_URL: api.github.com is rate limited and must not be used for updates.")


@contextmanager
def _open_url(url: str, headers: dict[str, str] | None = None) -> Iterator[httpx.Response]:
    _check_url(url)
    # The hook also runs for each redirect; GitHub redirects release assets to another host.
    with httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(20.0, connect=10.0),
        headers={"User-Agent": f"overtone/{__version__}"},
        event_hooks={"request": [lambda request: _check_url(str(request.url))]},
    ) as client:
        with client.stream("GET", url, headers=headers) as response:
            yield response


def _web_url(value: Any) -> str | None:
    """The GUI renders this as a link, so anything but http(s) (such as javascript:) is dropped."""
    return value if isinstance(value, str) and urlsplit(value).scheme in ("http", "https") else None


def _normalize_release(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or not isinstance(raw.get("version"), str):
        raise ValueError("a release has no version")
    parse_version(raw["version"])
    version = raw["version"].strip().removeprefix("v")
    published_at, notes = raw.get("published_at"), raw.get("notes")
    return {
        "version": version,
        "tag": raw["tag"] if isinstance(raw.get("tag"), str) else f"v{version}",
        "published_at": published_at if isinstance(published_at, str) else None,
        "notes": notes if isinstance(notes, str) else "",
        "release_url": _web_url(raw.get("release_url")),
    }


def parse_manifest(data: Any) -> dict[str, Any]:
    """Validate latest.json into {latest, releases, asset_url, sha256}."""
    try:
        latest = _normalize_release(data)
        asset_url, sha256 = data.get("asset_url"), data.get("sha256")
        if not isinstance(asset_url, str):
            raise ValueError("asset_url is missing")
        _check_url(asset_url)
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            raise ValueError("sha256 is missing or malformed")
        releases = [latest]
        history = data.get("releases")
        for raw in history if isinstance(history, list) else []:
            release = _normalize_release(raw)
            if all(release["version"] != known["version"] for known in releases):
                releases.append(release)
    except (ValueError, UpdateError) as exc:
        raise UpdateError(f"INVALID_MANIFEST: {exc}") from exc
    releases.sort(key=lambda release: parse_version(release["version"]), reverse=True)
    return {"latest": latest, "releases": releases[:MAX_RELEASES], "asset_url": asset_url, "sha256": sha256.lower()}


def _download_manifest(url: str, etag: str | None) -> tuple[dict[str, Any], str | None] | None:
    """The parsed manifest and its ETag, or None if it has not changed since `etag`."""
    try:
        with _open_url(url, {"If-None-Match": etag} if etag else None) as response:
            if response.status_code == 304 and etag:
                return None
            if response.status_code == 404:
                raise UpdateError("NO_PUBLISHED_RELEASE: no release manifest is published yet (HTTP 404).")
            if response.status_code != 200:
                raise UpdateError(f"UPDATE_CHECK_FAILED: the update server answered HTTP {response.status_code}.")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_MANIFEST_BYTES:
                    raise UpdateError("INVALID_MANIFEST: the manifest is too large.")
            new_etag = response.headers.get("etag")
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise UpdateError(f"UPDATE_CHECK_FAILED: {exc or type(exc).__name__}") from exc
    try:
        data = json.loads(bytes(body))
    except (ValueError, RecursionError) as exc:
        raise UpdateError("INVALID_MANIFEST: the manifest is not valid JSON.") from exc
    return parse_manifest(data), new_etag


# ---------- update checks ----------


def _updates_dir(cfg: DispatcherConfig) -> Path:
    return cfg.state_dir / "updates"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class UpdateChecker:
    """The update manifest, cached on disk so that restarts and the CLI share one check per interval."""

    def __init__(self, cfg: DispatcherConfig) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._background: threading.Thread | None = None

    @property
    def _cache_path(self) -> Path:
        return _updates_dir(self.cfg) / "check.json"

    def _cache(self) -> dict[str, Any]:
        cache = _read_json(self._cache_path)
        return cache if cache.get("manifest_url") == self.cfg.updates.manifest_url else {}

    def is_stale(self) -> bool:
        cache = self._cache()
        attempted_at, jitter = cache.get("attempted_at"), cache.get("jitter")
        if not isinstance(attempted_at, (int, float)) or not isinstance(jitter, (int, float)):
            return True
        cached_latest = ((cache.get("manifest") or {}).get("latest") or {}).get("version")
        # After a local upgrade (e.g. install.sh or overtone upgrade), an older cached manifest is stale.
        if is_newer(__version__, cached_latest):
            return True
        # The jitter keeps installations from checking in lockstep.
        interval = max(self.cfg.updates.check_interval_seconds, MIN_CHECK_INTERVAL_SECONDS) * (1 + jitter)
        if cache.get("error"):
            interval = min(interval, FAILED_CHECK_RETRY_SECONDS)
        # A negative age means that the clock was set back.
        return not 0 <= time.time() - attempted_at < interval

    def refresh(self, *, force: bool = False) -> None:
        """Fetch the manifest if the cache is stale (or `force`). Failures are recorded and keep the last manifest."""
        requested_at = time.time()
        with self._lock:
            cache = self._cache()
            # Another thread may have finished a check while this one waited for the lock.
            if cache.get("attempted_at", 0) > requested_at or not (force or self.is_stale()):
                return
            cache.update(
                manifest_url=self.cfg.updates.manifest_url,
                attempted_at=time.time(),
                jitter=random.uniform(0, CHECK_JITTER),
                error=None,
            )
            try:
                result = _download_manifest(cache["manifest_url"], cache.get("etag") if cache.get("manifest") else None)
                if result is not None:
                    cache["manifest"], cache["etag"] = result
                cache["checked_at"] = utc_now_iso()
            except UpdateError as exc:
                logger.info("Update check failed: %s", exc)
                cache["error"] = str(exc)
            _write_json(self._cache_path, cache)

    def refresh_in_background(self) -> None:
        """Start a check without waiting for it, if checks are enabled and the cache is stale."""
        if not self.cfg.updates.enabled or (self._background and self._background.is_alive()) or not self.is_stale():
            return
        self._background = threading.Thread(target=self._refresh_quietly, name="overtone-update-check", daemon=True)
        self._background.start()

    def _refresh_quietly(self) -> None:
        try:
            self.refresh()
        except Exception as exc:  # e.g. a full disk
            logger.warning("Update check failed: %s", exc)

    def manifest(self) -> dict[str, Any] | None:
        return self._cache().get("manifest")

    def error(self) -> str | None:
        """Why the last check failed, or None if it succeeded."""
        return self._cache().get("error")

    def summary(self) -> dict[str, Any]:
        """The `updates` part of /api/overview. Reads local files only."""
        cache = self._cache()
        latest = (cache.get("manifest") or {}).get("latest") or {}
        return {
            "current_version": __version__,
            "latest_version": latest.get("version"),
            "update_available": self.cfg.updates.enabled and is_newer(latest.get("version"), __version__),
            "checked_at": cache.get("checked_at"),
            "release_url": latest.get("release_url"),
            "upgrading": read_upgrade_state(self.cfg)["status"] == "running",
        }

    def details(self) -> dict[str, Any]:
        """The /api/system/updates response. Prepends newer bundled changelog entries if cached manifest lags behind."""
        cache = self._cache()
        manifest = cache.get("manifest") or {}
        state = read_upgrade_state(self.cfg)
        latest = manifest.get("latest")
        manifest_releases = manifest.get("releases") or []
        if manifest_releases:
            releases = list(manifest_releases)
            cached_latest = latest.get("version") if isinstance(latest, dict) else None
            if is_newer(__version__, cached_latest):
                existing = {r["version"] for r in releases}
                extra = [
                    r for r in bundled_releases()
                    if r["version"] not in existing and is_newer(r["version"], cached_latest)
                ]
                releases = sorted(extra + releases, key=lambda r: parse_version(r["version"]), reverse=True)
                latest = next((r for r in releases if r["version"] == __version__), None) or latest
        else:
            releases = bundled_releases()
        return {
            **self.summary(),
            "latest": latest,
            "releases": releases,
            "upgrading": state["status"] == "running",
            "upgrade_state": state,
            "enabled": self.cfg.updates.enabled,
            "error": cache.get("error"),
        }


# ---------- upgrade state and lock ----------


def _state_path(cfg: DispatcherConfig) -> Path:
    return _updates_dir(cfg) / "state.json"


def _upgrade_log_path(cfg: DispatcherConfig) -> Path:
    return _updates_dir(cfg) / "upgrade.log"


def _write_state(cfg: DispatcherConfig, **changes: Any) -> dict[str, Any]:
    state = {**_stored_state(cfg), **changes}
    _write_json(_state_path(cfg), state)
    return state


def _stored_state(cfg: DispatcherConfig) -> dict[str, Any]:
    empty = {"status": "idle", "target_version": None, "message": None, "started_at": None, "finished_at": None}
    stored = _read_json(_state_path(cfg))
    return {key: stored.get(key, default) for key, default in empty.items()}


def read_upgrade_state(cfg: DispatcherConfig) -> dict[str, Any]:
    """The last upgrade: status is idle, running, completed, or failed."""
    state = _stored_state(cfg)
    if state["status"] == "running" and (fd := _try_lock(cfg)) is not None:
        # Nobody holds the lock, so the process either just finished or died without recording a result.
        state = _stored_state(cfg)
        os.close(fd)
        if state["status"] == "running":
            state["status"] = "failed"
            state["message"] = f"The upgrade was interrupted; see {_upgrade_log_path(cfg)}."
    return state


def _try_lock(cfg: DispatcherConfig) -> int | None:
    path = _updates_dir(cfg) / "upgrade.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never deleted: a lock on an unlinked file would not keep a second upgrade out.
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def _acquire_lock(cfg: DispatcherConfig) -> int:
    # read_upgrade_state() can hold the lock for an instant, so one failure is not conclusive.
    for _ in range(5):
        if (fd := _try_lock(cfg)) is not None:
            return fd
        time.sleep(0.05)
    raise UpdateError("UPGRADE_IN_PROGRESS: another upgrade is already running.")


def count_active_tasks(cfg: DispatcherConfig) -> int:
    if not cfg.db_path.exists():
        return 0
    statuses = [status.value for status in ACTIVE_STATUSES]
    conn = sqlite3.connect(f"{cfg.db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        query = f"SELECT COUNT(*) FROM tasks WHERE status IN ({','.join('?' * len(statuses))})"
        return int(conn.execute(query, statuses).fetchone()[0])
    finally:
        conn.close()


def require_no_active_tasks(cfg: DispatcherConfig) -> None:
    if active := count_active_tasks(cfg):
        raise UpdateError(
            f"ACTIVE_TASKS_RUNNING: {active} task(s) are active, and restarting Overtone would interrupt them. "
            "Wait for them to finish or cancel them."
        )


# ---------- installation paths ----------


def running_install_dir() -> Path | None:
    """The install directory this process runs from; None for a source checkout or another environment."""
    venv = Path(sys.prefix).resolve()
    if venv.name == "venv" and PACKAGE_DIR.is_relative_to(venv) and (venv.parent / "manifest.json").exists():
        return venv.parent
    return None


def resolve_install_paths(install_dir: Path | None = None, **overrides: Path | None) -> OvertonePaths:
    """Paths as recorded at install time, so that an upgrade updates the same files. `overrides` win unless None."""
    paths = OvertonePaths(install_dir=(install_dir or running_install_dir() or DEFAULT_INSTALL_DIR).resolve())
    manifest = load_manifest(paths) or {}
    agents = manifest.get("agents") or {}
    recorded: dict[str, Path] = {}
    for name in ("config_dir", "gemini_config_dir"):
        if manifest.get(name):
            recorded[name] = Path(manifest[name])
    if manifest.get("cli_link"):
        recorded["bin_dir"] = Path(manifest["cli_link"]).parent
    if claude := agents.get("claude_code"):
        recorded["claude_config_file"] = Path(claude["config_file"])
        recorded["claude_dir"] = Path(claude["skill_dir"]).parent.parent
    if codex := agents.get("codex_cli"):
        recorded["codex_dir"] = Path(codex["config_file"]).parent
    recorded.update({name: value for name, value in overrides.items() if value is not None})
    return replace(paths, **recorded)


def _venv_bin(paths: OvertonePaths, name: str) -> Path:
    return paths.venv_dir / "bin" / name


# ---------- download and extraction ----------


def download_archive(url: str, sha256: str, dest: Path) -> None:
    """Download to `dest`; the file is removed again unless its SHA-256 matches."""
    digest = hashlib.sha256()
    size = 0
    try:
        with _open_url(url, {"Accept-Encoding": "identity"}) as response, dest.open("wb") as out:
            if response.status_code != 200:
                raise UpdateError(f"DOWNLOAD_FAILED: the server answered HTTP {response.status_code}.")
            for chunk in response.iter_raw():
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise UpdateError("DOWNLOAD_FAILED: the release archive is too large.")
                digest.update(chunk)
                out.write(chunk)
        if not hmac.compare_digest(digest.hexdigest(), sha256.lower()):
            raise UpdateError(f"CHECKSUM_MISMATCH: expected SHA-256 {sha256}, got {digest.hexdigest()}.")
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        dest.unlink(missing_ok=True)
        raise UpdateError(f"DOWNLOAD_FAILED: {exc or type(exc).__name__}") from exc
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def extract_archive(archive: Path, dest: Path) -> Path:
    """Extract a release into the new directory `dest`, and return the release's root directory.

    Only plain files and directories below `dest` are accepted. Links are rejected, as a later member could be written
    through them. Everything is validated before the first file is written.
    """
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members: list[tuple[tarfile.TarInfo, PurePosixPath]] = []
            total = 0
            for member in tar:
                path = PurePosixPath(member.name)
                if path.is_absolute() or ".." in path.parts or "\\" in member.name or "\0" in member.name:
                    raise UpdateError(f"UNSAFE_ARCHIVE: {member.name!r} is outside the archive root.")
                if not (member.isreg() or member.isdir()):
                    raise UpdateError(f"UNSAFE_ARCHIVE: {member.name!r} is neither a file nor a directory.")
                total += member.size
                members.append((member, path))
                if total > MAX_EXTRACTED_BYTES or len(members) > MAX_ARCHIVE_MEMBERS:
                    raise UpdateError("UNSAFE_ARCHIVE: the archive is too large.")

            dest.mkdir(parents=True)
            for member, path in members:
                target = dest / path
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                assert source is not None  # A regular file.
                with source, target.open("wb") as out:
                    shutil.copyfileobj(source, out)
                target.chmod(0o755 if member.mode & 0o100 else 0o644)
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise UpdateError(f"INVALID_ARCHIVE: {exc}") from exc

    roots = [path.parent for path in (dest / "pyproject.toml", *dest.glob("*/pyproject.toml")) if path.is_file()]
    if len(roots) != 1 or not (roots[0] / "src" / "overtone" / "__init__.py").is_file():
        raise UpdateError("INVALID_ARCHIVE: the archive does not contain Overtone.")
    return roots[0]


def _read_project(root: Path) -> dict[str, Any]:
    return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]


# ---------- installation ----------


def _run(cmd: list[str], *, timeout: float = 120.0, env: dict[str, str] | None = None) -> str:
    """Run a command and return its stdout."""
    try:
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"COMMAND_FAILED: {exc}") from exc
    if res.returncode != 0:
        tail = "\n".join((res.stderr.strip() or res.stdout.strip()).splitlines()[-15:])
        raise UpdateError(f"COMMAND_FAILED: {shlex.join(cmd[:4])} ... exited with {res.returncode}: {tail}")
    return res.stdout


def _pip_command(paths: OvertonePaths) -> list[str]:
    # As in install.sh: without ensurepip the venv has no pip of its own, and the system's pip manages it.
    pip = _venv_bin(paths, "pip")
    if pip.exists():
        return [str(pip)]
    if system_pip := shutil.which("pip3"):
        return [system_pip, "--python", str(_venv_bin(paths, "python"))]
    raise UpdateError("PIP_NOT_FOUND: pip3 is required to install the upgrade.")


def _installed_version(paths: OvertonePaths) -> str:
    # -I: a PYTHONPATH pointing at a checkout must not answer for the installed package.
    script = "import overtone; print(overtone.__version__)"
    return _run([str(_venv_bin(paths, "python")), "-I", "-c", script]).strip()


def _has_version(paths: OvertonePaths, version: str) -> bool:
    try:
        return _installed_version(paths) == version
    except UpdateError:  # The package cannot be imported.
        return False


def _install_package(paths: OvertonePaths, source: Path) -> None:
    pip = [*_pip_command(paths), "install", "--quiet", "--disable-pip-version-check"]
    dependencies = _read_project(source).get("dependencies", [])
    _run([*pip, "setuptools>=77.0", *dependencies], timeout=PIP_TIMEOUT_SECONDS)
    _run(
        [*pip, "--no-build-isolation", "--no-deps", "--force-reinstall", str(source)],
        timeout=PIP_TIMEOUT_SECONDS,
    )


def _sync_integrations(paths: OvertonePaths, previous_manifest: dict[str, Any]) -> None:
    """Run install_overtone() of the version now in the venv: this process still has the old code and templates."""
    overtone = str(_venv_bin(paths, "overtone"))
    path_args = [
        "--install-dir", str(paths.install_dir),
        "--config-dir", str(paths.config_dir),
        "--bin-dir", str(paths.bin_dir),
        "--gemini-config-dir", str(paths.gemini_config_dir),
        "--claude-config-file", str(paths.claude_config_file),
        "--claude-dir", str(paths.claude_dir),
        "--codex-dir", str(paths.codex_dir),
    ]  # fmt: skip
    # install_overtone() creates the link by default, but the user may have opted out of it.
    opted_out = previous_manifest and not previous_manifest.get("cli_link")
    _run([overtone, "install", *path_args, *(["--no-cli-link"] if opted_out else []), "--json"])
    if previous_manifest.get("enabled") is False:  # Installing enables Overtone; an upgrade must not.
        _run([overtone, "disable", *path_args, "--json"])


def _daemon_address(cfg: DispatcherConfig, pid: int) -> tuple[str, int]:
    """Host and port of the running daemon, which `overtone start --host/--port` may have set."""
    host, port = cfg.server.host, cfg.server.port
    try:
        args = shlex.split(_run(["ps", "-ww", "-o", "args=", "-p", str(pid)], timeout=10))
        if "--host" in args:
            host = args[args.index("--host") + 1]
        if "--port" in args:
            port = int(args[args.index("--port") + 1])
    except (UpdateError, ValueError, IndexError):
        pass
    return host, port


def _start_daemon(cfg: DispatcherConfig, paths: OvertonePaths, address: tuple[str, int], config_path: str | None) -> None:
    """Start the installed version's daemon, and check that it answers with that version."""
    host, port = address
    # The user may run the upgrade in an Overtone terminal, whose identity is not the daemon's.
    env = {k: v for k, v in os.environ.items() if k not in ("OVERTONE_TERMINAL_ID", "OVERTONE_SUBAGENT")}
    if config_path:
        env["OVERTONE_CONFIG"] = str(Path(config_path).expanduser().resolve())
    start = [str(_venv_bin(paths, "overtone")), "start", "--install-dir", str(paths.install_dir)]
    _run([*start, "--host", host, "--port", str(port), "--json"], env=env)

    expected = _installed_version(paths)
    target = replace(cfg, server=replace(cfg.server, host=host, port=port))
    deadline = time.monotonic() + RESTART_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        health = probe_daemon_health(target)
        if health is not None and health.get("version") == expected:
            return
        if read_daemon_pid(paths.install_dir) is None:  # It exited, for example because of an import error.
            break
        time.sleep(0.25)
    raise UpdateError(f"RESTART_FAILED: the daemon did not come up; see {paths.install_dir / 'daemon.log'}.")


def _swap_app_dir(paths: OvertonePaths, new_root: Path, previous: Path) -> None:
    if paths.app_dir.exists():
        paths.app_dir.rename(previous)
    new_root.rename(paths.app_dir)


def perform_upgrade(
    cfg: DispatcherConfig,
    paths: OvertonePaths,
    *,
    force: bool = False,
    restart: bool = True,
    from_daemon: bool = False,
    config_path: str | None = None,
    log: Callable[[str], None] = lambda message: None,
) -> dict[str, Any]:
    """Download, verify, and install the latest release, then restart the HTTP daemon if it was running.

    The PTY sidecar is left alone, so open terminals survive. If a step after the installation started fails, the
    previous version is restored. `force` reinstalls an up-to-date version, and interrupts active tasks.
    """
    handover = os.environ.pop(HANDOVER_ENV, None) if from_daemon else None
    if handover:  # The daemon already took the lock and recorded the start.
        fd, _, state_dir = handover.partition(":")
        lock_fd = int(fd)
        os.set_inheritable(lock_fd, False)
        cfg = replace(cfg, state_dir=Path(state_dir))
    else:
        lock_fd = _acquire_lock(cfg)
        _write_state(cfg, target_version=None, started_at=utc_now_iso())
    try:
        return _perform_locked(cfg, paths, force, restart, from_daemon, config_path, log)
    finally:
        os.close(lock_fd)


def _perform_locked(
    cfg: DispatcherConfig,
    paths: OvertonePaths,
    force: bool,
    restart: bool,
    from_daemon: bool,
    config_path: str | None,
    log: Callable[[str], None],
) -> dict[str, Any]:
    def step(message: str) -> None:
        log(message)
        _write_state(cfg, message=message)

    _write_state(cfg, status="running", finished_at=None)
    daemon_address: tuple[str, int] | None = None
    installing = False
    work_dir: Path | None = None
    try:
        if not _venv_bin(paths, "python").exists():
            raise UpdateError(f"UPGRADE_UNSUPPORTED: {paths.install_dir} was not installed with install.sh.")
        previous_version = _installed_version(paths)
        previous_manifest = load_manifest(paths) or {}

        step("Checking for updates")
        checker = UpdateChecker(cfg)
        checker.refresh(force=True)
        manifest = checker.manifest()
        # A cached manifest is not enough here: the asset it names may have been withdrawn.
        if (error := checker.error()) or manifest is None:
            raise UpdateError(error or "UPDATE_CHECK_FAILED: no release manifest is available.")
        version = manifest["latest"]["version"]
        _write_state(cfg, target_version=version)
        if not force and not is_newer(version, previous_version):
            message = f"Overtone v{previous_version} is already up to date."
            state = _write_state(cfg, status="succeeded", message=message, finished_at=utc_now_iso())
            return {"upgraded": False, "previous_version": previous_version, "version": previous_version, **state}
        if restart and not force:
            require_no_active_tasks(cfg)

        for leftover in paths.install_dir.glob("upgrade-*"):  # From an upgrade that was killed.
            shutil.rmtree(leftover, ignore_errors=True)
        # Below the install directory, so that the new version can be renamed into place.
        work_dir = Path(tempfile.mkdtemp(prefix="upgrade-", dir=paths.install_dir))
        step(f"Downloading v{version}")
        archive = work_dir / "release.tar.gz"
        download_archive(manifest["asset_url"], manifest["sha256"], archive)
        root = extract_archive(archive, work_dir / "release")
        if (found := _read_project(root)["version"]) != version:
            raise UpdateError(f"INVALID_ARCHIVE: expected version {version}, found {found}.")
        if restart and not force:  # The download can take a while.
            require_no_active_tasks(cfg)

        step(f"Installing v{version}")
        installing = True
        _install_package(paths, root)
        if (found := _installed_version(paths)) != version:
            raise UpdateError(f"INSTALL_FAILED: expected version {version}, found {found}.")
        _swap_app_dir(paths, root, work_dir / "previous")
        _sync_integrations(paths, previous_manifest)

        message = f"Upgraded from v{previous_version} to v{version}."
        restarted = False
        pid = read_daemon_pid(paths.install_dir)
        if pid is None:
            if from_daemon:  # Running in the foreground or under a process manager.
                message += " Restart Overtone to use it."
        elif not restart:
            message += " Run 'overtone stop' and 'overtone start' to use it."
        elif not force and count_active_tasks(cfg):  # Submitted during the installation.
            message += " New tasks are running, so Overtone was not restarted; restart it when they are done."
        else:
            step("Restarting Overtone")
            daemon_address = _daemon_address(cfg, pid)
            stop_daemon(install_dir=paths.install_dir)
            _start_daemon(cfg, paths, daemon_address, config_path)
            restarted = True
        log(message)
        state = _write_state(cfg, status="succeeded", message=message, finished_at=utc_now_iso())
        return {
            "upgraded": True,
            "previous_version": previous_version,
            "version": version,
            "restarted": restarted,
            **state,
        }
    except (Exception, KeyboardInterrupt) as exc:
        message = str(exc) or type(exc).__name__
        if installing and work_dir is not None:
            log(f"Upgrade failed, restoring v{previous_version}: {message}")
            message += " " + _roll_back(
                cfg, paths, work_dir / "previous", previous_version, previous_manifest, daemon_address, config_path
            )
        _write_state(cfg, status="failed", message=message, finished_at=utc_now_iso())
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise UpdateError(message if isinstance(exc, UpdateError) else f"UPGRADE_FAILED: {message}") from exc
    finally:
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)


def _roll_back(
    cfg: DispatcherConfig,
    paths: OvertonePaths,
    previous_app: Path,
    previous_version: str,
    previous_manifest: dict[str, Any],
    daemon_address: tuple[str, int] | None,
    config_path: str | None,
) -> str:
    """Restore the previous version, and its daemon if that was stopped. Returns a sentence for the error message."""
    try:
        if daemon_address:
            stop_daemon(install_dir=paths.install_dir)
        if previous_app.exists():
            shutil.rmtree(paths.app_dir, ignore_errors=True)
            previous_app.rename(paths.app_dir)
            _install_package(paths, paths.app_dir)
            _sync_integrations(paths, previous_manifest)
        elif not _has_version(paths, previous_version):
            _install_package(paths, paths.app_dir)
        if not _has_version(paths, previous_version):
            raise UpdateError("ROLLBACK_FAILED: the previous version is not available.")
        if daemon_address:
            _start_daemon(cfg, paths, daemon_address, config_path)
        return f"(v{previous_version} was restored.)"
    except Exception as exc:
        logger.exception("Rollback failed")
        return f"(Restoring v{previous_version} also failed: {exc}. Run install.sh again.)"


def start_background_upgrade(cfg: DispatcherConfig, target_version: str | None = None) -> dict[str, Any]:
    """Start `overtone upgrade` in its own session, where it survives the restart of this daemon."""
    install_dir = running_install_dir()
    if install_dir is None:
        raise UpdateError(
            "UPGRADE_UNSUPPORTED: this server does not run from an installation made by install.sh; update it manually."
        )
    lock_fd = _acquire_lock(cfg)
    try:
        state = _write_state(
            cfg,
            status="running",
            target_version=target_version,
            message="Starting the upgrade",
            started_at=utc_now_iso(),
            finished_at=None,
        )
        cmd = [
            str(install_dir / "venv" / "bin" / "overtone"), "upgrade", "--from-daemon",
            "--install-dir", str(install_dir), "--manifest-url", cfg.updates.manifest_url,
        ]  # fmt: skip
        try:
            with _upgrade_log_path(cfg).open("w", encoding="utf-8") as log_file:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=log_file,
                    env={**os.environ, HANDOVER_ENV: f"{lock_fd}:{cfg.state_dir}"},
                    pass_fds=(lock_fd,),
                    start_new_session=True,
                )
        except OSError as exc:
            _write_state(cfg, status="failed", message=str(exc), finished_at=utc_now_iso())
            raise UpdateError(f"UPGRADE_FAILED: {exc}") from exc
        threading.Thread(target=proc.wait, name="overtone-upgrade-reaper", daemon=True).start()
        return state
    finally:
        os.close(lock_fd)  # The child keeps the lock through its copy.
