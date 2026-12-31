"""Tests for update checks (updater.UpdateChecker), the self-upgrade, its API endpoints, and the CLI command."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import threading
import time
import tomllib
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from overtone import __version__, cli, updater
from overtone.config import DEFAULT_UPDATE_MANIFEST_URL, DispatcherConfig, UpdatesConfig, load_config
from overtone.lifecycle import OvertonePaths, install_overtone
from overtone.updater import (
    UpdateChecker,
    UpdateError,
    compare_versions,
    download_archive,
    extract_archive,
    is_newer,
    parse_changelog,
    parse_manifest,
    perform_upgrade,
    read_upgrade_state,
)
from tests.conftest import asgi_client, make_dispatcher

REPO_ROOT = Path(__file__).resolve().parent.parent
NEW = "99.0.0"


class ReleaseServer:
    """A loopback stand-in for the GitHub Releases CDN."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str | None]] = []
        self.files: dict[str, bytes] = {}
        self.redirects: dict[str, str] = {}
        self.status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                etag = self.headers.get("If-None-Match")
                outer.requests.append((self.path, etag))
                body = outer.files.get(self.path, b"")
                current = f'"{hashlib.md5(body).hexdigest()}"'
                status = outer.status if self.path in outer.files else 404
                if self.path in outer.redirects:
                    self.send_response(302)
                    self.send_header("Location", outer.redirects[self.path])
                    body = b""
                elif status == 200 and etag == current:
                    self.send_response(304)
                    body = b""
                else:
                    self.send_response(status)
                    self.send_header("ETag", current)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.manifest_url = f"{self.url}/latest.json"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def publish(self, version: str = NEW, archive: bytes = b"archive", **overrides: Any) -> dict[str, Any]:
        manifest = {
            "version": version,
            "tag": f"v{version}",
            "published_at": "2027-01-02T03:04:05Z",
            "notes": f"Notes for {version}",
            "release_url": f"https://github.com/unmutesystems/overtone/releases/tag/v{version}",
            "asset_url": f"{self.url}/overtone.tar.gz",
            "sha256": hashlib.sha256(archive).hexdigest(),
            "releases": [],
            **overrides,
        }
        self.files["/latest.json"] = json.dumps(manifest).encode()
        self.files["/overtone.tar.gz"] = archive
        return manifest


@pytest.fixture
def cdn() -> Iterator[ReleaseServer]:
    server = ReleaseServer()
    yield server
    server.httpd.shutdown()
    server.httpd.server_close()


@pytest.fixture
def cfg(tmp_path: Path, cdn: ReleaseServer) -> DispatcherConfig:
    return DispatcherConfig(state_dir=tmp_path / "state", updates=UpdatesConfig(manifest_url=cdn.manifest_url))


def age_cache(cfg: DispatcherConfig, seconds: float) -> None:
    path = cfg.state_dir / "updates" / "check.json"
    cache = json.loads(path.read_text())
    cache["attempted_at"] -= seconds
    path.write_text(json.dumps(cache))


def make_archive(entries: dict[str, bytes | tarfile.TarInfo]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in entries.items():
            info = content if isinstance(content, tarfile.TarInfo) else tarfile.TarInfo(name)
            data = b"" if isinstance(content, tarfile.TarInfo) else content
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def release_archive(version: str = NEW) -> bytes:
    pyproject = f'[project]\nname = "overtone"\nversion = "{version}"\ndependencies = ["httpx>=0.28"]\n'
    return make_archive(
        {
            f"overtone-v{version}/pyproject.toml": pyproject.encode(),
            f"overtone-v{version}/src/overtone/__init__.py": f'__version__ = "{version}"\n'.encode(),
        }
    )


# ---------- versions, config, and release notes ----------


def test_semver_comparison() -> None:
    ordered = [
        "0.2.0", "0.2.1", "0.10.0", "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta.2",
        "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "2.0.0",
    ]  # fmt: skip
    for i, a in enumerate(ordered):
        for j, b in enumerate(ordered):
            assert compare_versions(a, b) == (i > j) - (i < j), (a, b)
    assert compare_versions("v1.2.3", "1.2.3+build.5") == 0
    assert is_newer("0.10.0", "0.9.9") and not is_newer("0.2.0", "0.2.0") and not is_newer("0.1.9", "0.2.0")
    assert not is_newer(None, "0.2.0") and not is_newer("latest", "0.2.0")
    for invalid in ("1.2", "1.2.3.4", "01.2.3", "", "1.2.3-", "x1.2.3"):
        with pytest.raises(ValueError):
            compare_versions(invalid, "1.0.0")


def test_updates_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OVERTONE_CONFIG", raising=False)
    default = load_config(tmp_path / "missing.yaml").updates
    assert default == UpdatesConfig(enabled=True, manifest_url=DEFAULT_UPDATE_MANIFEST_URL, check_interval_seconds=21600)
    assert default.manifest_url == "https://github.com/unmutesystems/overtone/releases/latest/download/latest.json"

    override = tmp_path / "config.yaml"
    override.write_text("updates:\n  enabled: false\n  check_interval_seconds: 60\n")
    assert load_config(override).updates == replace(default, enabled=False, check_interval_seconds=60)


def test_bundled_changelog_matches_repository_and_version() -> None:
    assert updater.CHANGELOG_PATH.read_bytes() == (REPO_ROOT / "CHANGELOG.md").read_bytes()
    releases = updater.bundled_releases()
    assert releases[0]["version"] == __version__ and releases[0]["notes"]
    assert set(releases[0]) == {"version", "tag", "published_at", "notes", "release_url"}


def test_parse_changelog() -> None:
    text = "# Changelog\n\nintro\n\n## [1.1.0] - 2027-01-02\n\n### Added\n\n- a\n\n## 1.0.0\n- b\n"
    assert [(r["version"], r["tag"], r["published_at"], r["notes"]) for r in parse_changelog(text)] == [
        ("1.1.0", "v1.1.0", "2027-01-02T00:00:00Z", "### Added\n\n- a"),
        ("1.0.0", "v1.0.0", None, "- b"),
    ]


def test_manifest_validation(cdn: ReleaseServer) -> None:
    older = {"version": "98.0.0", "notes": "old", "release_url": "javascript:alert(1)"}
    manifest = parse_manifest(cdn.publish(releases=[older, {"version": NEW, "notes": "duplicate"}]))
    assert [(r["version"], r["notes"]) for r in manifest["releases"]] == [(NEW, f"Notes for {NEW}"), ("98.0.0", "old")]
    assert manifest["releases"][1]["release_url"] is None  # Rendered as a link, so only http(s) is kept.
    invalid: list[dict[str, Any]] = [
        {"version": "latest"},
        {"sha256": "abc"},
        {"sha256": None},
        {"asset_url": None},
        {"asset_url": "http://example.com/overtone.tar.gz"},
        {"asset_url": "https://api.github.com/repos/unmutesystems/overtone/tarball"},
        {"releases": ["1.0.0"]},
    ]
    for overrides in invalid:
        with pytest.raises(UpdateError, match="^INVALID_MANIFEST"):
            parse_manifest(cdn.publish(**overrides))
    with pytest.raises(UpdateError, match="^INVALID_MANIFEST"):
        parse_manifest([])


# ---------- update checks ----------


def test_check_uses_cache_and_etag(cfg: DispatcherConfig, cdn: ReleaseServer) -> None:
    cdn.publish()
    checker = UpdateChecker(cfg)
    assert checker.is_stale()
    checker.refresh()
    first = checker.details()
    assert (first["latest_version"], first["update_available"], first["error"]) == (NEW, True, None)
    assert first["current_version"] == __version__ and first["checked_at"]
    assert first["latest"] == first["releases"][0]
    assert set(first["latest"]) == {"version", "tag", "published_at", "notes", "release_url"}

    # Neither another check nor another process (a restart, the CLI) contacts the server within the interval.
    checker.refresh()
    assert not UpdateChecker(cfg).is_stale()
    UpdateChecker(cfg).refresh()
    assert len(cdn.requests) == 1

    age_cache(cfg, 21600 * 1.1 + 1)
    assert checker.is_stale()
    checker.refresh()
    assert len(cdn.requests) == 2 and cdn.requests[1][1] is not None  # Answered with 304.
    assert checker.details()["latest"] == first["latest"] and not checker.is_stale()

    cdn.publish("99.1.0")
    checker.refresh(force=True)
    assert checker.summary()["latest_version"] == "99.1.0"


def test_check_interval_has_jitter(
    cfg: DispatcherConfig, cdn: ReleaseServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    cdn.publish()
    monkeypatch.setattr(updater.random, "uniform", lambda low, high: high)
    checker = UpdateChecker(cfg)
    checker.refresh()
    age_cache(cfg, 21600 + 10)
    assert not checker.is_stale()
    age_cache(cfg, 21600 * updater.CHECK_JITTER)
    assert checker.is_stale()
    age_cache(cfg, -10 * 21600)  # The clock was set back.
    assert checker.is_stale()


def test_network_failure_keeps_last_manifest(cfg: DispatcherConfig, cdn: ReleaseServer) -> None:
    cdn.publish()
    checker = UpdateChecker(cfg)
    checker.refresh()
    checked_at = checker.summary()["checked_at"]

    cdn.status = 503
    checker.refresh(force=True)
    details = checker.details()
    assert details["error"].startswith("UPDATE_CHECK_FAILED") and "503" in details["error"]
    assert (details["latest_version"], details["checked_at"]) == (NEW, checked_at)
    assert not checker.is_stale()  # Failures are not retried on every request either...
    age_cache(cfg, updater.FAILED_CHECK_RETRY_SECONDS + 1)
    assert checker.is_stale()  # ...but sooner than after the full interval.

    cdn.status = 200
    checker.refresh()
    assert checker.error() is None

    cdn.files["/latest.json"] = b"<html>"
    checker.refresh(force=True)
    assert checker.error().startswith("INVALID_MANIFEST") and checker.summary()["latest_version"] == NEW


def test_offline_or_unreleased_falls_back_to_bundled_changelog(cfg: DispatcherConfig, cdn: ReleaseServer) -> None:
    offline = replace(cfg, updates=replace(cfg.updates, manifest_url="http://127.0.0.1:9/latest.json"))
    for config, code in ((cfg, "NO_PUBLISHED_RELEASE"), (offline, "UPDATE_CHECK_FAILED")):
        checker = UpdateChecker(config)
        checker.refresh()
        details = checker.details()
        assert details["error"].startswith(code)
        assert (details["latest"], details["latest_version"], details["update_available"]) == (None, None, False)
        assert details["releases"] == updater.bundled_releases() != []


def test_stale_cached_manifest_behind_current_version_merges_bundled_notes(
    cfg: DispatcherConfig, cdn: ReleaseServer
) -> None:
    cdn.publish(version="0.2.0", releases=[{"version": "0.2.0", "notes": "Old"}])
    checker = UpdateChecker(cfg)
    checker.refresh()
    # Installed version is newer than the cached manifest -> immediately stale & bundled notes appear.
    assert checker.is_stale()
    details = checker.details()
    assert details["releases"][0]["version"] == __version__
    assert details["latest"]["version"] == __version__


def test_corrupt_cache_is_ignored(cfg: DispatcherConfig, cdn: ReleaseServer) -> None:
    cdn.publish()
    path = cfg.state_dir / "updates" / "check.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken")
    checker = UpdateChecker(cfg)
    assert checker.summary()["latest_version"] is None
    checker.refresh()
    assert checker.summary()["latest_version"] == NEW


def test_github_api_and_plain_http_are_refused(cfg: DispatcherConfig, cdn: ReleaseServer) -> None:
    api = "https://api.github.com/repos/unmutesystems/overtone/releases/latest"
    for url in (api, "http://example.com/latest.json", "file:///etc/passwd"):
        with pytest.raises(UpdateError, match="^INVALID_UPDATE_URL"):
            updater._download_manifest(url, None)
        cdn.redirects["/latest.json"] = url
        with pytest.raises(UpdateError, match="^(INVALID_UPDATE_URL|UPDATE_CHECK_FAILED)"):
            updater._download_manifest(cdn.manifest_url, None)
    # The sources only mention the API host to refuse it.
    urls = re.findall(r"https?://[^\s\"'`)]+", Path(updater.__file__).read_text(encoding="utf-8"))
    assert not [url for url in urls if "api.github.com" in url]
    assert "api.github.com" not in DEFAULT_UPDATE_MANIFEST_URL


# ---------- download and extraction ----------


def test_download_rejects_wrong_checksum(tmp_path: Path, cdn: ReleaseServer) -> None:
    dest = tmp_path / "release.tar.gz"
    manifest = cdn.publish(archive=b"genuine")
    download_archive(manifest["asset_url"], manifest["sha256"], dest)
    assert dest.read_bytes() == b"genuine"

    cdn.files["/overtone.tar.gz"] = b"tampered"
    with pytest.raises(UpdateError, match="^CHECKSUM_MISMATCH"):
        download_archive(manifest["asset_url"], manifest["sha256"], dest)
    assert not dest.exists()

    del cdn.files["/overtone.tar.gz"]
    with pytest.raises(UpdateError, match="^DOWNLOAD_FAILED"):
        download_archive(manifest["asset_url"], manifest["sha256"], dest)


def _link(name: str, target: str, kind: bytes) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, target
    return info


@pytest.mark.parametrize(
    "entry",
    [
        {"../evil": b"x"},
        {"overtone/../../evil": b"x"},
        {"/tmp/evil": b"x"},
        {"overtone/link": _link("overtone/link", "/etc/passwd", tarfile.SYMTYPE)},
        {"overtone/hard": _link("overtone/hard", "../../evil", tarfile.LNKTYPE)},
        {"overtone/fifo": _link("overtone/fifo", "", tarfile.FIFOTYPE)},
    ],
)
def test_extract_rejects_unsafe_members(tmp_path: Path, entry: dict[str, Any]) -> None:
    archive = tmp_path / "in" / "release.tar.gz"
    archive.parent.mkdir()
    archive.write_bytes(make_archive({"overtone/pyproject.toml": b"", **entry}))
    with pytest.raises(UpdateError, match="^UNSAFE_ARCHIVE"):
        extract_archive(archive, tmp_path / "in" / "out")
    # Validation comes first, so not even the harmless members were written.
    assert [p.name for p in tmp_path.rglob("*") if p != archive] == ["in"]


def test_extract(tmp_path: Path) -> None:
    archive = tmp_path / "release.tar.gz"
    archive.write_bytes(release_archive())
    root = extract_archive(archive, tmp_path / "out")
    assert root == tmp_path / "out" / f"overtone-v{NEW}"
    assert (root / "src" / "overtone" / "__init__.py").read_text() == f'__version__ = "{NEW}"\n'

    for content in (b"not a tarball", make_archive({"other/readme": b"x"}), release_archive()[:-40]):
        archive.write_bytes(content)
        with pytest.raises(UpdateError, match="^INVALID_ARCHIVE"):
            extract_archive(archive, tmp_path / f"out-{len(content)}")


# ---------- upgrade ----------


class FakeInstallation:
    """An installation in tmp_path whose commands (pip, overtone, ps) are recorded instead of run."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.paths = OvertonePaths(
            install_dir=tmp_path / "overtone",
            config_dir=tmp_path / "config",
            bin_dir=tmp_path / "bin",
            gemini_config_dir=tmp_path / "gemini",
            claude_config_file=tmp_path / "home" / ".claude.json",
            claude_dir=tmp_path / "home" / ".claude",
            codex_dir=tmp_path / "home" / ".codex",
        )
        self.version = __version__
        self.pid: int | None = 4242
        self.commands: list[list[str]] = []
        self.fail: str | None = None  # Fail commands containing this argument, for the new version only.
        self.healthy = True
        for name in ("python", "pip", "overtone"):
            path = self.paths.venv_dir / "bin" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/sh\nexit 1\n")
        install_overtone(self.paths, mcp_command=str(self.paths.venv_dir / "bin" / "overtone"))
        self.write_app(self.version)

        monkeypatch.setattr(updater, "_run", self.run)
        monkeypatch.setattr(updater, "RESTART_TIMEOUT_SECONDS", 0.1)
        monkeypatch.setattr(updater, "read_daemon_pid", lambda install_dir: self.pid)
        monkeypatch.setattr(updater, "stop_daemon", self.stop_daemon)
        monkeypatch.setattr(updater, "probe_daemon_health", self.health)

    def write_app(self, version: str) -> None:
        self.paths.app_dir.mkdir()
        (self.paths.app_dir / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')

    @property
    def app_version(self) -> str:
        return updater._read_project(self.paths.app_dir)["version"]

    def run(self, cmd: list[str], **kwargs: Any) -> str:
        name = Path(cmd[0]).name
        self.commands.append([name, *cmd[1:]])
        if name == "python":
            return f"{self.version}\n"
        if name == "ps":
            return "python -m overtone.cli start --foreground --host 0.0.0.0 --port 9999\n"
        if name == "pip" and "--no-deps" in cmd:
            self.version = updater._read_project(Path(cmd[-1]))["version"]
        if self.fail in cmd and self.version != __version__:
            raise UpdateError("COMMAND_FAILED: simulated")
        if name == "overtone" and cmd[1] == "start":
            self.pid = 4343
        return "{}"

    def stop_daemon(self, *, install_dir: Path) -> None:
        assert install_dir == self.paths.install_dir
        self.commands.append(["stop_daemon"])
        self.pid = None

    def health(self, config: DispatcherConfig) -> dict[str, Any] | None:
        assert (config.server.host, config.server.port) == ("0.0.0.0", 9999)
        return {"version": self.version} if self.healthy or self.version == __version__ else None

    def ran(self, *prefix: str) -> list[list[str]]:
        return [cmd for cmd in self.commands if tuple(cmd[: len(prefix)]) == prefix]


@pytest.fixture
def installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeInstallation:
    return FakeInstallation(tmp_path, monkeypatch)


def add_task(cfg: DispatcherConfig, status: str) -> None:
    disp, _ = make_dispatcher(cfg.state_dir)
    now = "2027-01-01T00:00:00Z"
    columns = {
        row["name"]: ("" if row["type"] == "TEXT" else 0)
        for row in disp.store._conn.execute("PRAGMA table_info(tasks)")
        if row["notnull"] and row["dflt_value"] is None
    }
    columns.update(task_id=f"t-{status}", status=status, created_at=now, updated_at=now, spec_json="{}")
    names = ",".join(columns)
    disp.store._conn.execute(f"INSERT INTO tasks ({names}) VALUES ({','.join('?' * len(columns))})", [*columns.values()])
    disp.store._conn.commit()


def test_perform_upgrade(cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation) -> None:
    cdn.publish(archive=release_archive())
    add_task(cfg, "completed")
    result = perform_upgrade(cfg, installation.paths)

    assert (result["upgraded"], result["previous_version"], result["version"]) == (True, __version__, NEW)
    assert result["restarted"] is True and installation.app_version == NEW
    state = read_upgrade_state(cfg)
    assert (state["status"], state["target_version"]) == ("succeeded", NEW)
    assert state["started_at"] and state["finished_at"]
    assert set(state) == {"status", "target_version", "message", "started_at", "finished_at"}

    # Dependencies come from the new version's pyproject.toml.
    assert any("httpx>=0.28" in cmd for cmd in installation.ran("pip", "install"))
    [install] = installation.ran("overtone", "install")
    for flag, path in (("--install-dir", installation.paths.install_dir), ("--codex-dir", installation.paths.codex_dir)):
        assert install[install.index(flag) + 1] == str(path)
    [start] = installation.ran("overtone", "start")
    assert start[start.index("--host") + 1 : start.index("--host") + 4] == ["0.0.0.0", "--port", "9999"]
    order = [cmd[:2] for cmd in installation.commands]
    assert order.index(["overtone", "install"]) < order.index(["stop_daemon"]) < order.index(["overtone", "start"])
    assert not installation.ran("overtone", "disable")
    assert not list(installation.paths.install_dir.glob("upgrade-*"))


def test_upgrade_when_up_to_date(cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation) -> None:
    cdn.publish(__version__, archive=release_archive(__version__))
    assert perform_upgrade(cfg, installation.paths)["upgraded"] is False
    assert not installation.ran("pip") and not installation.ran("stop_daemon")
    assert perform_upgrade(cfg, installation.paths, force=True)["upgraded"] is True


def test_upgrade_restart_options(cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation) -> None:
    cdn.publish(archive=release_archive())
    add_task(cfg, "running")
    with pytest.raises(UpdateError, match="^ACTIVE_TASKS_RUNNING"):
        perform_upgrade(cfg, installation.paths)
    assert installation.version == __version__ and not installation.ran("pip")

    result = perform_upgrade(cfg, installation.paths, restart=False)  # Interrupts nothing, so it is allowed.
    assert (result["upgraded"], result["restarted"]) == (True, False)
    assert "overtone start" in result["message"]
    assert not installation.ran("stop_daemon") and not installation.ran("overtone", "start")

    assert perform_upgrade(cfg, installation.paths, force=True)["restarted"] is True


def test_upgrade_does_not_start_a_stopped_daemon(
    cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation
) -> None:
    cdn.publish(archive=release_archive())
    installation.pid = None
    assert perform_upgrade(cfg, installation.paths)["restarted"] is False
    assert not installation.ran("overtone", "start")


def test_upgrade_keeps_overtone_disabled(
    cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation
) -> None:
    cdn.publish(archive=release_archive())
    manifest = json.loads(installation.paths.manifest_path.read_text())
    installation.paths.manifest_path.write_text(json.dumps({**manifest, "enabled": False, "cli_link": None}))
    perform_upgrade(cfg, installation.paths)
    assert "--no-cli-link" in installation.ran("overtone", "install")[0]
    assert len(installation.ran("overtone", "disable")) == 1


@pytest.mark.parametrize("source", ["config", "manifest"])
def test_upgrade_keeps_the_full_mcp_profile(
    cfg: DispatcherConfig,
    cdn: ReleaseServer,
    installation: FakeInstallation,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    monkeypatch.setattr("overtone.lifecycle.shutil.which", lambda _name: None)
    paths = installation.paths
    if source == "config":
        paths.config_file.write_text(
            "integrations:\n  claude_code: {mcp_profile: full}\n  codex_cli: {mcp_profile: full}\n"
        )
        install_overtone(paths, include_claude=True, include_codex=True, link_cli=False)
    else:
        install_overtone(
            paths, include_claude=True, include_codex=True, link_cli=False, claude_profile="full", codex_profile="full"
        )
    fake_run = installation.run

    def run(cmd: list[str], **kwargs: Any) -> str:
        output = fake_run(cmd, **kwargs)
        if Path(cmd[0]).name == "overtone" and cmd[1] == "install":
            assert cli.main(cmd[1:]) == 0  # Really sync the integrations, as the new version would.
        return output

    monkeypatch.setattr(updater, "_run", run)
    cdn.publish(archive=release_archive())
    assert perform_upgrade(cfg, paths)["upgraded"] is True

    args = ["serve", "--profile", "full"]
    assert json.loads(paths.claude_config_file.read_text())["mcpServers"]["overtone"]["args"] == args
    assert tomllib.loads(paths.codex_config_file.read_text())["mcp_servers"]["overtone"]["args"] == args
    for skill_dir in (paths.claude_skill_dir, paths.codex_skill_dir):
        assert "submit_task" in (skill_dir / "SKILL.md").read_text()


def test_bad_download_changes_nothing(
    cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation
) -> None:
    for archive, sha256, code in (
        (release_archive(), "0" * 64, "CHECKSUM_MISMATCH"),
        (release_archive("98.0.0"), None, "INVALID_ARCHIVE"),  # Not the version that the manifest announces.
    ):
        cdn.publish(archive=archive, **({"sha256": sha256} if sha256 else {}))
        with pytest.raises(UpdateError, match=f"^{code}"):
            perform_upgrade(cfg, installation.paths)
        assert read_upgrade_state(cfg)["status"] == "failed" and code in read_upgrade_state(cfg)["message"]
    assert not installation.ran("pip") and not installation.ran("stop_daemon")
    assert installation.app_version == installation.version == __version__
    assert not list(installation.paths.install_dir.glob("upgrade-*"))


def test_upgrade_requires_a_current_manifest(
    cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation
) -> None:
    cdn.publish(archive=release_archive())
    UpdateChecker(cfg).refresh()
    cdn.status = 500
    with pytest.raises(UpdateError, match="^UPDATE_CHECK_FAILED"):
        perform_upgrade(cfg, installation.paths)
    assert not installation.ran("pip")


@pytest.mark.parametrize("fail", ["--no-deps", "--gemini-config-dir", "unhealthy"])
def test_failed_upgrade_is_rolled_back(
    cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation, fail: str
) -> None:
    cdn.publish(archive=release_archive())
    installation.fail = fail
    installation.healthy = fail != "unhealthy"
    with pytest.raises(UpdateError, match=re.escape(f"(v{__version__} was restored.)")):
        perform_upgrade(cfg, installation.paths)
    assert installation.app_version == installation.version == __version__
    assert read_upgrade_state(cfg)["status"] == "failed"
    # The daemon runs either way: never stopped, or started again with the old version.
    assert installation.pid == (4343 if fail == "unhealthy" else 4242)


def test_only_one_upgrade_at_a_time(cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation) -> None:
    fd = updater._acquire_lock(cfg)
    updater._write_state(cfg, status="running")
    try:
        assert read_upgrade_state(cfg)["status"] == "running" and UpdateChecker(cfg).summary()["upgrading"] is True
        with pytest.raises(UpdateError, match="^UPGRADE_IN_PROGRESS"):
            perform_upgrade(cfg, installation.paths)
    finally:
        os.close(fd)
    # The lock is gone but no result was recorded: the upgrade was killed.
    state = read_upgrade_state(cfg)
    assert state["status"] == "failed" and "interrupted" in state["message"]


def test_install_paths_come_from_the_manifest(installation: FakeInstallation, tmp_path: Path) -> None:
    paths = installation.paths
    paths.claude_dir.mkdir(parents=True, exist_ok=True)  # Makes both agents count as installed.
    paths.codex_dir.mkdir(parents=True, exist_ok=True)
    install_overtone(paths, mcp_command=str(paths.venv_dir / "bin" / "overtone"))
    assert updater.resolve_install_paths(paths.install_dir) == paths
    other = tmp_path / "other"
    assert updater.resolve_install_paths(paths.install_dir, bin_dir=other, codex_dir=None) == replace(paths, bin_dir=other)


def test_background_upgrade_hands_over_the_lock(
    cfg: DispatcherConfig, cdn: ReleaseServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child process holds the lock from the start, runs in its own session, and knows where to report."""
    install_dir = tmp_path / "overtone"
    script = install_dir / "venv" / "bin" / "overtone"
    script.parent.mkdir(parents=True)
    script.write_text('#!/bin/sh\necho "$@"\necho "$OVERTONE_UPGRADE_HANDOVER"\nps -o sid= -p $$\nread x < "$0.fifo"\n')
    script.chmod(0o755)
    os.mkfifo(f"{script}.fifo")
    with pytest.raises(UpdateError, match="^UPGRADE_UNSUPPORTED"):  # The tests run from a checkout.
        updater.start_background_upgrade(cfg, NEW)
    monkeypatch.setattr(updater, "running_install_dir", lambda: install_dir)

    state = updater.start_background_upgrade(cfg, NEW)
    assert (state["status"], state["target_version"], state["finished_at"]) == ("running", NEW, None)
    with pytest.raises(UpdateError, match="^UPGRADE_IN_PROGRESS"):
        updater.start_background_upgrade(cfg, NEW)
    assert read_upgrade_state(cfg)["status"] == "running"

    with open(f"{script}.fifo", "w") as fifo:  # Opening blocks until the script reads, that is, has printed all.
        args, handover, sid = (cfg.state_dir / "updates" / "upgrade.log").read_text().splitlines()
        fifo.write("\n")
    assert args == f"upgrade --from-daemon --install-dir {install_dir} --manifest-url {cdn.manifest_url}"
    assert re.fullmatch(rf"\d+:{re.escape(str(cfg.state_dir))}", handover)
    assert int(sid) != os.getsid(0)
    deadline = time.monotonic() + 5
    while read_upgrade_state(cfg)["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert read_upgrade_state(cfg)["status"] == "failed"  # The fake never recorded a result.


def test_handed_over_upgrade(
    cfg: DispatcherConfig, cdn: ReleaseServer, installation: FakeInstallation, monkeypatch: pytest.MonkeyPatch
) -> None:
    cdn.publish(archive=release_archive())
    started = updater._write_state(cfg, status="running", target_version=NEW, started_at="2027-01-01T00:00:00Z")
    fd = updater._acquire_lock(cfg)
    monkeypatch.setenv(updater.HANDOVER_ENV, f"{fd}:{cfg.state_dir}")
    # The child's own configuration may name another state directory; the daemon's counts.
    elsewhere = replace(cfg, state_dir=cfg.state_dir.parent / "elsewhere")
    perform_upgrade(elsewhere, installation.paths, from_daemon=True)
    assert updater.HANDOVER_ENV not in os.environ and not elsewhere.state_dir.exists()
    state = read_upgrade_state(cfg)
    assert (state["status"], state["started_at"]) == ("succeeded", started["started_at"])
    os.close(updater._acquire_lock(cfg))


# ---------- API ----------


@pytest.fixture
def api(cfg: DispatcherConfig, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    disp, _ = make_dispatcher(cfg.state_dir)
    disp.config.updates = cfg.updates
    started: list[str | None] = []

    def start(config: DispatcherConfig, target_version: str | None = None) -> dict[str, Any]:
        started.append(target_version)
        return updater._write_state(config, status="running", target_version=target_version)

    monkeypatch.setattr("overtone.server.start_background_upgrade", start)
    return SimpleNamespace(disp=disp, started=started)


async def test_api_updates_and_overview(cfg: DispatcherConfig, cdn: ReleaseServer, api: SimpleNamespace) -> None:
    cdn.publish(releases=[{"version": "98.0.0", "notes": "old"}])
    async with asgi_client(api.disp) as client:
        body = (await client.get("/api/system/updates", params={"refresh": "true"})).json()
        assert set(body) == {
            "current_version", "latest_version", "update_available", "checked_at", "release_url", "latest", "releases",
            "upgrading", "upgrade_state", "enabled", "error",
        }  # fmt: skip
        assert (body["current_version"], body["latest_version"]) == (__version__, NEW)
        assert body["update_available"] is True and body["enabled"] is True and body["error"] is None
        assert [r["version"] for r in body["releases"]] == [NEW, "98.0.0"]
        assert body["upgrade_state"] == {
            "status": "idle", "target_version": None, "message": None, "started_at": None, "finished_at": None,
        }  # fmt: skip

        overview = (await client.get("/api/overview?check_auth=false")).json()
        assert overview["version"] == __version__
        assert overview["updates"] == {
            key: body[key]
            for key in ("current_version", "latest_version", "update_available", "checked_at", "release_url", "upgrading")
        }
        assert len(cdn.requests) == 1

        evil = {"Origin": "https://evil.example"}
        assert (await client.get("/api/system/updates?refresh=true", headers=evil)).status_code == 403
        assert len(cdn.requests) == 1


async def test_overview_never_waits_for_the_check(
    cfg: DispatcherConfig, cdn: ReleaseServer, api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    cdn.publish()
    release, download, calls = threading.Event(), updater._download_manifest, []

    def slow(*args: Any) -> Any:
        calls.append(args)
        assert release.wait(5)
        return download(*args)

    monkeypatch.setattr(updater, "_download_manifest", slow)
    async with asgi_client(api.disp) as client:
        for _ in range(3):  # Only one check runs at a time.
            updates = (await client.get("/api/overview?check_auth=false")).json()["updates"]
            assert updates["latest_version"] is None and updates["update_available"] is False
        release.set()
        [thread] = [t for t in threading.enumerate() if t.name == "overtone-update-check"]
        thread.join(5)
        assert (await client.get("/api/overview?check_auth=false")).json()["updates"]["latest_version"] == NEW
    assert len(calls) == 1


async def test_api_disabled_updates(cfg: DispatcherConfig, cdn: ReleaseServer, api: SimpleNamespace) -> None:
    cdn.publish()
    api.disp.config.updates = replace(cfg.updates, enabled=False)
    async with asgi_client(api.disp) as client:
        body = (await client.get("/api/system/updates?refresh=true")).json()
        assert body["enabled"] is False and body["update_available"] is False and body["releases"]
        await client.get("/api/overview?check_auth=false")
        response = await client.post("/api/system/upgrade")
        assert (response.status_code, response.json()["error_code"]) == (400, "UPDATES_DISABLED")
    assert not cdn.requests and not api.started


async def test_api_upgrade(cfg: DispatcherConfig, cdn: ReleaseServer, api: SimpleNamespace) -> None:
    async with asgi_client(api.disp) as client:

        async def post(**kwargs: Any) -> tuple[int, str | None]:
            response = await client.post("/api/system/upgrade", **kwargs)
            return response.status_code, response.json().get("error_code")

        assert await post(headers={"Origin": "https://evil.example"}) == (403, "FORBIDDEN_ORIGIN")
        assert await post() == (400, "NO_PUBLISHED_RELEASE")
        cdn.publish(__version__)
        assert await post() == (400, "ALREADY_UP_TO_DATE")

        cdn.publish()  # Found although the cached check said that there was no update.
        for status in ("queued", "running"):
            add_task(cfg, status)
        assert await post() == (409, "ACTIVE_TASKS_RUNNING")
        assert not api.started
        api.disp.store._conn.execute("UPDATE tasks SET status = 'completed'")
        api.disp.store._conn.commit()

        fd = updater._acquire_lock(cfg)
        try:
            response = await client.post("/api/system/upgrade")
            assert response.status_code == 202
            assert (response.json()["status"], response.json()["target_version"]) == ("running", NEW)
            assert await post() == (409, "UPGRADE_IN_PROGRESS")
            assert (await client.get("/api/system/updates")).json()["upgrading"] is True
        finally:
            os.close(fd)
    assert api.started == [NEW]


# ---------- CLI ----------


@pytest.fixture
def run_cli(
    tmp_path: Path, cdn: ReleaseServer, installation: FakeInstallation, capsys: pytest.CaptureFixture[str]
) -> Any:
    config = tmp_path / "cli.yaml"
    config.write_text(f"state_dir: {tmp_path / 'state'}\nupdates:\n  enabled: false\n")

    def run(*args: str) -> tuple[int, str, str]:
        install_dir = ["--install-dir", str(installation.paths.install_dir)]
        manifest_url = ["--manifest-url", cdn.manifest_url]
        code = cli.main(["--config", str(config), "upgrade", *install_dir, *manifest_url, *args])
        out, err = capsys.readouterr()
        return code, out, err

    return run


def test_cli_check(cdn: ReleaseServer, installation: FakeInstallation, run_cli: Any) -> None:
    code, _, err = run_cli("--check")
    assert code == 1 and "NO_PUBLISHED_RELEASE" in err
    cdn.publish()
    code, out, _ = run_cli("--check")
    assert code == 0 and f"v{NEW} is available" in out and f"Notes for {NEW}" in out
    code, out, _ = run_cli("--check", "--json")
    assert code == 0 and json.loads(out)["latest_version"] == NEW
    assert not installation.commands


def test_cli_upgrade(cdn: ReleaseServer, installation: FakeInstallation, run_cli: Any) -> None:
    cdn.publish(archive=release_archive(), sha256="0" * 64)
    code, _, err = run_cli()
    assert code == 1 and "CHECKSUM_MISMATCH" in err
    code, out, _ = run_cli("--json")
    assert code == 1 and json.loads(out)["error_code"] == "CHECKSUM_MISMATCH"

    cdn.publish(archive=release_archive())
    code, out, _ = run_cli("--no-restart")
    assert code == 0 and f"to v{NEW}" in out and not installation.ran("stop_daemon")
    code, out, _ = run_cli()
    assert code == 0 and "already up to date" in out
    code, out, _ = run_cli("--force", "--json")
    assert code == 0 and json.loads(out)["restarted"] is True


# ---------- scripts ----------


def test_scripts_are_valid_and_never_use_the_github_api() -> None:
    release, install = REPO_ROOT / "scripts" / "release.sh", REPO_ROOT / "install.sh"
    if not release.exists():
        pytest.skip("not a source checkout")
    assert os.access(release, os.X_OK)
    subprocess.run(["bash", "-n", str(release)], check=True)
    subprocess.run(["sh", "-n", str(install)], check=True)
    for script in (release, install):
        assert "api.github.com" not in script.read_text(encoding="utf-8")
