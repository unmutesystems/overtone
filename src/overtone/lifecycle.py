"""Manifest-driven lifecycle management (install, enable, disable, status, uninstall) for Overtone."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from overtone import APP_NAME, __version__
from overtone.config import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_CONFIG_PATH,
    DEFAULT_INSTALL_DIR,
    PACKAGE_DIR,
)

ASSETS_DIR = PACKAGE_DIR / "assets"
RULE_TEMPLATE_PATH = ASSETS_DIR / "rules" / "overtone.md"
SKILL_TEMPLATE_DIR = ASSETS_DIR / "skills" / "overtone"
MANIFEST_SCHEMA_VERSION = 1


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@dataclass(frozen=True)
class OvertonePaths:
    install_dir: Path = DEFAULT_INSTALL_DIR
    config_dir: Path = DEFAULT_CONFIG_DIR
    bin_dir: Path = Path.home() / ".local" / "bin"
    gemini_config_dir: Path = Path.home() / ".gemini" / "config"

    @property
    def state_dir(self) -> Path:
        return self.install_dir / "state"

    @property
    def manifest_path(self) -> Path:
        return self.install_dir / "manifest.json"

    @property
    def backups_dir(self) -> Path:
        return self.install_dir / "backups"

    @property
    def disabled_dir(self) -> Path:
        return self.install_dir / "disabled"

    @property
    def app_dir(self) -> Path:
        return self.install_dir / "app"

    @property
    def venv_dir(self) -> Path:
        return self.install_dir / "venv"

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.yaml"

    @property
    def mcp_config_file(self) -> Path:
        return self.gemini_config_dir / "mcp_config.json"

    @property
    def rule_file(self) -> Path:
        return self.gemini_config_dir / "rules" / "overtone.md"

    @property
    def skill_dir(self) -> Path:
        return self.gemini_config_dir / "skills" / "overtone"

    @property
    def cli_link(self) -> Path:
        return self.bin_dir / "overtone"


def _backup_file(src: Path, backup_dir: Path) -> str | None:
    if not src.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / src.name
    shutil.copy2(src, dest)
    return str(dest)


def _read_mcp_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return parsed


def _write_mcp_config(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _resolve_mcp_command(paths: OvertonePaths, explicit: str | None = None) -> str:
    if explicit:
        return str(Path(explicit).expanduser().resolve())
    venv_bin = paths.venv_dir / "bin" / "overtone"
    if venv_bin.exists():
        return str(venv_bin.resolve())
    sibling = Path(sys.executable).resolve().parent / "overtone"
    if sibling.exists():
        return str(sibling)
    if paths.cli_link.exists():
        return str(paths.cli_link)
    return "overtone"


def _build_mcp_server_entry(paths: OvertonePaths, command: str, *, disabled: bool = False) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "command": command,
        "args": ["serve"],
        "env": {
            "OVERTONE_CONFIG": str(paths.config_file),
        },
    }
    if disabled:
        entry["disabled"] = True
    return entry


def load_manifest(paths: OvertonePaths) -> dict[str, Any] | None:
    if not paths.manifest_path.exists():
        return None
    return json.loads(paths.manifest_path.read_text(encoding="utf-8"))


def save_manifest(paths: OvertonePaths, manifest: dict[str, Any]) -> None:
    paths.install_dir.mkdir(parents=True, exist_ok=True)
    paths.manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _copy_skill_template(dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for item in SKILL_TEMPLATE_DIR.rglob("*"):
        rel = item.relative_to(SKILL_TEMPLATE_DIR)
        target = dest_dir / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def _install_cli_symlink(paths: OvertonePaths, target_bin: Path) -> bool:
    if not target_bin.exists():
        return False
    paths.bin_dir.mkdir(parents=True, exist_ok=True)
    link = paths.cli_link
    if link.exists() or link.is_symlink():
        if link.resolve() == target_bin.resolve():
            return True
        if link.is_symlink():
            link.unlink()
        else:
            return False
    link.symlink_to(target_bin)
    return True


def install_overtone(
    paths: OvertonePaths,
    *,
    mcp_command: str | None = None,
    reset_config: bool = False,
    link_cli: bool = True,
) -> dict[str, Any]:
    """Install Overtone config, Always-on Rule, Skill, MCP entry, and record manifest."""
    existing_manifest = load_manifest(paths) or {}
    now = _utc_now_iso()
    backup_dir = paths.backups_dir / f"install-{_utc_stamp()}"
    backups: list[str] = list(existing_manifest.get("backups", []))

    paths.install_dir.mkdir(parents=True, exist_ok=True)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    paths.config_dir.mkdir(parents=True, exist_ok=True)

    config_created = False
    if not paths.config_file.exists() or reset_config:
        if paths.config_file.exists():
            b = _backup_file(paths.config_file, backup_dir)
            if b:
                backups.append(b)
        default_text = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")
        default_text = default_text.replace(
            "state_dir: ~/.local/share/overtone/state",
            f"state_dir: {paths.state_dir}",
        )
        paths.config_file.write_text(default_text, encoding="utf-8")
        config_created = True

    resolved_cmd = _resolve_mcp_command(paths, explicit=mcp_command)
    cli_linked = False
    if link_cli and os.path.isabs(resolved_cmd):
        cli_linked = _install_cli_symlink(paths, Path(resolved_cmd))

    b = _backup_file(paths.mcp_config_file, backup_dir)
    if b:
        backups.append(b)
    mcp_data = _read_mcp_config(paths.mcp_config_file)
    servers = mcp_data.get("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise ValueError(f"Expected 'mcpServers' object in {paths.mcp_config_file}")
    servers[APP_NAME] = _build_mcp_server_entry(paths, resolved_cmd, disabled=False)
    mcp_data["mcpServers"] = servers
    _write_mcp_config(paths.mcp_config_file, mcp_data)

    # Standalone Always-on Rule (~/.gemini/config/rules/overtone.md) — never touches AGENTS.md
    paths.rule_file.parent.mkdir(parents=True, exist_ok=True)
    if paths.rule_file.exists():
        b = _backup_file(paths.rule_file, backup_dir)
        if b:
            backups.append(b)
    shutil.copy2(RULE_TEMPLATE_PATH, paths.rule_file)

    _copy_skill_template(paths.skill_dir)

    if paths.disabled_dir.exists():
        shutil.rmtree(paths.disabled_dir, ignore_errors=True)

    managed_files = [str(paths.rule_file)]
    if cli_linked:
        managed_files.append(str(paths.cli_link))

    manifest: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "name": APP_NAME,
        "version": __version__,
        "installed_at": existing_manifest.get("installed_at", now),
        "updated_at": now,
        "enabled": True,
        "install_dir": str(paths.install_dir),
        "config_dir": str(paths.config_dir),
        "state_dir": str(paths.state_dir),
        "gemini_config_dir": str(paths.gemini_config_dir),
        "mcp_command": resolved_cmd,
        "cli_link": str(paths.cli_link) if cli_linked else None,
        "managed_files": managed_files,
        "managed_dirs": [str(paths.skill_dir)],
        "managed_mcp_entries": [
            {
                "file": str(paths.mcp_config_file),
                "server_name": APP_NAME,
            }
        ],
        "user_config_files": [str(paths.config_file)],
        "disabled_dir": str(paths.disabled_dir),
        "backups": backups[-20:],
    }
    save_manifest(paths, manifest)

    return {
        "status": "installed",
        "enabled": True,
        "version": __version__,
        "config_created": config_created,
        "cli_linked": cli_linked,
        "manifest": str(paths.manifest_path),
        "mcp_config": str(paths.mcp_config_file),
        "rule": str(paths.rule_file),
        "skill": str(paths.skill_dir / "SKILL.md"),
        "config_file": str(paths.config_file),
    }


def disable_overtone(paths: OvertonePaths) -> dict[str, Any]:
    manifest = load_manifest(paths)
    if manifest is None:
        raise RuntimeError(f"Overtone is not installed (manifest not found at {paths.manifest_path}).")

    backup_dir = paths.backups_dir / f"disable-{_utc_stamp()}"
    paths.disabled_dir.mkdir(parents=True, exist_ok=True)

    mcp_disabled = False
    if paths.mcp_config_file.exists():
        _backup_file(paths.mcp_config_file, backup_dir)
        mcp_data = _read_mcp_config(paths.mcp_config_file)
        servers = mcp_data.get("mcpServers")
        if isinstance(servers, dict) and APP_NAME in servers and isinstance(servers[APP_NAME], dict):
            servers[APP_NAME]["disabled"] = True
            _write_mcp_config(paths.mcp_config_file, mcp_data)
            mcp_disabled = True

    rule_parked = False
    if paths.rule_file.exists():
        shutil.move(str(paths.rule_file), str(paths.disabled_dir / "overtone.md"))
        rule_parked = True

    skill_parked = False
    if paths.skill_dir.exists():
        dest_skill = paths.disabled_dir / "skill-overtone"
        if dest_skill.exists():
            shutil.rmtree(dest_skill)
        shutil.move(str(paths.skill_dir), str(dest_skill))
        skill_parked = True

    manifest["enabled"] = False
    manifest["updated_at"] = _utc_now_iso()
    save_manifest(paths, manifest)

    return {
        "status": "disabled",
        "enabled": False,
        "mcp_disabled": mcp_disabled,
        "rule_parked": rule_parked,
        "skill_parked": skill_parked,
    }


def enable_overtone(paths: OvertonePaths, *, mcp_command: str | None = None) -> dict[str, Any]:
    manifest = load_manifest(paths)
    if manifest is None:
        raise RuntimeError(f"Overtone is not installed (manifest not found at {paths.manifest_path}). Run 'overtone install' first.")

    backup_dir = paths.backups_dir / f"enable-{_utc_stamp()}"
    resolved_cmd = mcp_command or manifest.get("mcp_command") or _resolve_mcp_command(paths)

    if paths.mcp_config_file.exists():
        _backup_file(paths.mcp_config_file, backup_dir)
    mcp_data = _read_mcp_config(paths.mcp_config_file)
    servers = mcp_data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    if APP_NAME in servers and isinstance(servers[APP_NAME], dict):
        servers[APP_NAME].pop("disabled", None)
    else:
        servers[APP_NAME] = _build_mcp_server_entry(paths, resolved_cmd, disabled=False)
    mcp_data["mcpServers"] = servers
    _write_mcp_config(paths.mcp_config_file, mcp_data)

    paths.rule_file.parent.mkdir(parents=True, exist_ok=True)
    parked_rule = paths.disabled_dir / "overtone.md"
    if parked_rule.exists():
        shutil.move(str(parked_rule), str(paths.rule_file))
    elif not paths.rule_file.exists():
        shutil.copy2(RULE_TEMPLATE_PATH, paths.rule_file)

    parked_skill = paths.disabled_dir / "skill-overtone"
    if parked_skill.exists():
        if paths.skill_dir.exists():
            shutil.rmtree(paths.skill_dir)
        paths.skill_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(parked_skill), str(paths.skill_dir))
    elif not paths.skill_dir.exists():
        _copy_skill_template(paths.skill_dir)

    manifest["enabled"] = True
    manifest["updated_at"] = _utc_now_iso()
    save_manifest(paths, manifest)

    return {
        "status": "enabled",
        "enabled": True,
        "mcp_config": str(paths.mcp_config_file),
        "rule": str(paths.rule_file),
        "skill": str(paths.skill_dir / "SKILL.md"),
    }


def _git_branch_exists(repo_path: str, branch_name: str) -> bool:
    if not repo_path or not branch_name or not Path(repo_path).exists():
        return False
    res = subprocess.run(
        ["git", "-C", repo_path, "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
        capture_output=True,
    )
    return res.returncode == 0


def inspect_user_data(paths: OvertonePaths) -> dict[str, Any]:
    db_path = paths.state_dir / "dispatcher.db"
    task_count = 0
    active_task_count = 0
    recorded_entries: list[dict[str, str]] = []

    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            task_count = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
            active_task_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE status IN ('queued','preparing','running','rate_limited')"
                ).fetchone()[0]
            )
            rows = conn.execute(
                """
                SELECT DISTINCT repo_path, worktree_path, branch_name
                FROM tasks
                WHERE worktree_path IS NOT NULL OR branch_name IS NOT NULL
                """
            ).fetchall()
            for r in rows:
                recorded_entries.append(
                    {
                        "repo_path": str(r["repo_path"] or ""),
                        "worktree_path": str(r["worktree_path"] or ""),
                        "branch_name": str(r["branch_name"] or ""),
                    }
                )
            conn.close()
        except sqlite3.Error:
            pass

    tasks_dir = paths.state_dir / "tasks"
    artifact_dirs = sorted(str(p) for p in tasks_dir.iterdir() if p.is_dir()) if tasks_dir.exists() else []

    existing_worktrees: list[dict[str, str]] = []
    existing_branches: list[dict[str, str]] = []
    seen_wt: set[str] = set()
    seen_br: set[tuple[str, str]] = set()

    for entry in recorded_entries:
        wt = entry["worktree_path"]
        br = entry["branch_name"]
        rp = entry["repo_path"]
        if wt and Path(wt).exists() and wt not in seen_wt:
            seen_wt.add(wt)
            existing_worktrees.append({"repo_path": rp, "worktree_path": wt, "branch_name": br})
        if br and rp and (rp, br) not in seen_br and _git_branch_exists(rp, br):
            seen_br.add((rp, br))
            existing_branches.append({"repo_path": rp, "branch_name": br})

    wt_root = paths.state_dir / "worktrees"
    if wt_root.exists():
        for repo_slug in wt_root.iterdir():
            if not repo_slug.is_dir():
                continue
            for wt_dir in repo_slug.iterdir():
                if wt_dir.is_dir() and str(wt_dir) not in seen_wt:
                    seen_wt.add(str(wt_dir))
                    existing_worktrees.append({"repo_path": "", "worktree_path": str(wt_dir), "branch_name": ""})

    return {
        "has_state_dir": paths.state_dir.exists(),
        "state_dir": str(paths.state_dir),
        "db_exists": db_path.exists(),
        "task_count": task_count,
        "active_task_count": active_task_count,
        "artifact_dir_count": len(artifact_dirs),
        "existing_worktrees": existing_worktrees,
        "existing_branches": existing_branches,
        "has_user_config": paths.config_dir.exists(),
        "config_dir": str(paths.config_dir),
    }


def get_status(paths: OvertonePaths) -> dict[str, Any]:
    manifest = load_manifest(paths)
    mcp_registered = False
    mcp_disabled = False
    mcp_command: str | None = None

    if paths.mcp_config_file.exists():
        try:
            mcp_data = _read_mcp_config(paths.mcp_config_file)
            servers = mcp_data.get("mcpServers")
            if isinstance(servers, dict) and isinstance(servers.get(APP_NAME), dict):
                entry = servers[APP_NAME]
                mcp_registered = True
                mcp_disabled = bool(entry.get("disabled", False))
                mcp_command = entry.get("command")
        except Exception:
            pass

    rule_active = paths.rule_file.exists()
    skill_active = (paths.skill_dir / "SKILL.md").exists()
    installed = manifest is not None
    enabled = bool(manifest.get("enabled", False)) if manifest else (mcp_registered and not mcp_disabled and rule_active)

    return {
        "name": APP_NAME,
        "version": manifest.get("version", __version__) if manifest else __version__,
        "installed": installed,
        "enabled": enabled,
        "manifest_path": str(paths.manifest_path),
        "paths": {
            "install_dir": str(paths.install_dir),
            "config_file": str(paths.config_file),
            "state_dir": str(paths.state_dir),
            "cli_link": str(paths.cli_link),
            "cli_link_exists": paths.cli_link.exists() or paths.cli_link.is_symlink(),
        },
        "antigravity": {
            "mcp_config": str(paths.mcp_config_file),
            "mcp_registered": mcp_registered,
            "mcp_disabled": mcp_disabled,
            "mcp_command": mcp_command,
            "rule_path": str(paths.rule_file),
            "rule_active": rule_active,
            "skill_path": str(paths.skill_dir / "SKILL.md"),
            "skill_active": skill_active,
        },
        "data": inspect_user_data(paths),
    }


def uninstall_overtone(
    paths: OvertonePaths,
    *,
    purge_data: bool = False,
    purge_config: bool = False,
    delete_branches: bool = False,
    remove_runtime: bool = True,
) -> dict[str, Any]:
    """Safely remove ONLY Overtone-managed items using manifest; data/branches require explicit opt-in."""
    from overtone.daemon import stop_daemon

    stop_daemon(install_dir=paths.install_dir)

    manifest = load_manifest(paths)
    inventory = inspect_user_data(paths)

    removed: list[str] = []
    preserved: list[str] = []
    warnings: list[str] = []
    branch_results: list[dict[str, str]] = []

    mcp_entries = (
        manifest.get("managed_mcp_entries", [])
        if manifest
        else [{"file": str(paths.mcp_config_file), "server_name": APP_NAME}]
    )
    for item in mcp_entries:
        mcp_file = Path(item["file"])
        server_name = str(item["server_name"])
        if not mcp_file.exists():
            continue
        try:
            data = _read_mcp_config(mcp_file)
            servers = data.get("mcpServers")
            if isinstance(servers, dict) and server_name in servers:
                del servers[server_name]
                data["mcpServers"] = servers
                _write_mcp_config(mcp_file, data)
                removed.append(f"mcp:{server_name} in {mcp_file}")
        except Exception as exc:
            warnings.append(f"Failed updating {mcp_file}: {exc}")

    rule_targets = {paths.rule_file}
    if manifest:
        for f in manifest.get("managed_files", []):
            p = Path(f)
            if p.name == "overtone.md":
                rule_targets.add(p)
    for rp in rule_targets:
        if rp.exists() or rp.is_symlink():
            rp.unlink()
            removed.append(str(rp))

    skill_targets = {paths.skill_dir}
    if manifest:
        for d in manifest.get("managed_dirs", []):
            p = Path(d)
            if p.name == APP_NAME:
                skill_targets.add(p)
    for sd in skill_targets:
        if sd.exists():
            shutil.rmtree(sd)
            removed.append(str(sd))

    cli_link_str = manifest.get("cli_link") if manifest else str(paths.cli_link)
    if cli_link_str:
        cli_link = Path(cli_link_str)
        if cli_link.is_symlink():
            try:
                target = cli_link.resolve()
                if str(paths.install_dir.resolve()) in str(target) or target.name == APP_NAME:
                    cli_link.unlink()
                    removed.append(str(cli_link))
            except OSError:
                cli_link.unlink()
                removed.append(str(cli_link))

    if paths.disabled_dir.exists():
        shutil.rmtree(paths.disabled_dir)
        removed.append(str(paths.disabled_dir))

    for extra_file in (paths.install_dir / "overtone.pid", paths.install_dir / "daemon.log"):
        if extra_file.exists():
            extra_file.unlink()
            removed.append(str(extra_file))

    if remove_runtime:
        for rt_dir in (paths.app_dir, paths.venv_dir, paths.backups_dir):
            if rt_dir.exists():
                shutil.rmtree(rt_dir)
                removed.append(str(rt_dir))

    if paths.manifest_path.exists():
        paths.manifest_path.unlink()
        removed.append(str(paths.manifest_path))

    if purge_data:
        for wt in inventory["existing_worktrees"]:
            wt_path = wt["worktree_path"]
            repo_path = wt["repo_path"]
            if repo_path and Path(repo_path).exists():
                subprocess.run(
                    ["git", "-C", repo_path, "worktree", "remove", "--force", wt_path],
                    capture_output=True,
                )
            if Path(wt_path).exists():
                shutil.rmtree(wt_path, ignore_errors=True)
            removed.append(f"worktree:{wt_path}")

        if paths.state_dir.exists():
            shutil.rmtree(paths.state_dir)
            removed.append(str(paths.state_dir))
    else:
        if inventory["has_state_dir"]:
            preserved.append(f"state/history/deliverables/worktrees: {paths.state_dir}")

    if delete_branches:
        for br in inventory["existing_branches"]:
            repo_path = br["repo_path"]
            branch_name = br["branch_name"]
            res = subprocess.run(
                ["git", "-C", repo_path, "branch", "-d", branch_name],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0:
                branch_results.append({"repo_path": repo_path, "branch": branch_name, "status": "deleted"})
                removed.append(f"branch:{branch_name} ({repo_path})")
            else:
                branch_results.append(
                    {
                        "repo_path": repo_path,
                        "branch": branch_name,
                        "status": "kept_unmerged",
                        "detail": (res.stderr or res.stdout).strip(),
                    }
                )
                preserved.append(f"unmerged branch:{branch_name} in {repo_path}")
    else:
        for br in inventory["existing_branches"]:
            preserved.append(f"branch:{br['branch_name']} in {br['repo_path']}")

    if purge_config:
        if paths.config_dir.exists():
            shutil.rmtree(paths.config_dir)
            removed.append(str(paths.config_dir))
    else:
        if inventory["has_user_config"]:
            preserved.append(f"config: {paths.config_dir}")

    if paths.install_dir.exists():
        try:
            next(paths.install_dir.iterdir())
        except StopIteration:
            paths.install_dir.rmdir()
            removed.append(str(paths.install_dir))

    return {
        "status": "uninstalled",
        "removed": removed,
        "preserved": preserved,
        "branch_results": branch_results,
        "warnings": warnings,
    }
