"""Storage usage summary and safe cleanup of uploads, artifacts, and leftover task worktrees.

Worktree safety rules:
- Nothing an active task (see `ACTIVE_STATUSES`) uses, or is about to reuse, is touched.
- Uncommitted work is discarded only for cancelled, failed, or deleted tasks.
- Only `agent/*` branches that are merged, or whose tasks are cancelled, failed, or deleted, are deleted.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from overtone.config import DispatcherConfig
from overtone.git_worktree import _sanitize_branch_segment
from overtone.models import ACTIVE_STATUSES, TaskStatus
from overtone.storage import DispatcherStore

CLEANUP_TARGETS = ("uploads", "artifacts", "worktrees")
MAX_OLDER_THAN_DAYS = 36_500
_DISCARDABLE_STATUSES = frozenset({TaskStatus.CANCELLED.value, TaskStatus.FAILED.value})
_ACTIVE = frozenset(s.value for s in ACTIVE_STATUSES)
_GIT_TIMEOUT_SECONDS = 120.0


@dataclass
class _Report:
    dry_run: bool
    freed_bytes: int = 0
    removed: dict[str, int] = field(
        default_factory=lambda: {"uploads": 0, "artifacts": 0, "worktrees": 0, "branches": 0}
    )
    details: list[str] = field(default_factory=list)

    @property
    def verb(self) -> str:
        return "would remove" if self.dry_run else "removed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "freed_bytes": self.freed_bytes,
            "removed": self.removed,
            "details": self.details,
        }


# ---------- filesystem ----------


def _files_under(root: Path) -> Iterator[os.stat_result]:
    """Every non-directory entry below `root`, never following symlinks."""
    stack = [str(root)]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            yield entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
        except OSError:
            continue


def _tree_size(root: Path) -> int:
    return sum(st.st_size for st in _files_under(root))


def _subdirs(root: Path) -> list[Path]:
    """Real (non-symlink) child directories."""
    try:
        return sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return []


def _upload_files(config: DispatcherConfig) -> list[tuple[Path, os.stat_result]]:
    root = config.state_dir / "uploads"
    if root.is_symlink():
        return []
    files: list[tuple[Path, os.stat_result]] = []
    try:
        for path in sorted(root.iterdir()):
            st = path.lstat()
            if stat.S_ISREG(st.st_mode):
                files.append((path, st))
    except OSError:
        pass
    return files


def _worktree_dirs(config: DispatcherConfig) -> list[Path]:
    """Layout is <worktrees_dir>/<repo slug>/<task id>."""
    return [wt for slug in _subdirs(config.worktrees_dir) for wt in _subdirs(slug)]


def _parse_time(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# ---------- git ----------


def _git(cwd: Path | str, *args: str) -> tuple[int, str]:
    """(returncode, stdout or stderr). Failures to run git at all are reported as a non-zero code."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")}
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_GIT_TIMEOUT_SECONDS,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return proc.returncode, (proc.stdout if proc.returncode == 0 else proc.stderr).strip()


def _common_dir(path: Path | str) -> Path | None:
    """The repository's shared .git directory, which identifies it across all of its worktrees."""
    rc, out = _git(path, "rev-parse", "--git-common-dir")
    if rc != 0 or not out:
        return None
    return (Path(path) / out).resolve()


@dataclass
class _Checkout:
    common_dir: Path | None = None  # None: not a usable Git worktree.
    branch: str | None = None
    unsaved: bool = True  # Uncommitted files, or commits no branch holds; assumed when unknown.


def _inspect_checkout(path: Path) -> _Checkout:
    # Without its own .git, Git would silently answer for an enclosing repository.
    if not (path / ".git").exists():
        return _Checkout()
    common = _common_dir(path)
    if common is None:
        return _Checkout()
    rc, branch = _git(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    branch_name = branch if rc == 0 else None
    rc, status = _git(path, "status", "--porcelain", "--untracked-files=normal")
    unsaved = rc != 0 or bool(status)
    if not unsaved and branch_name is None:
        rc, holders = _git(path, "for-each-ref", "--contains", "HEAD", "refs/heads")
        unsaved = rc != 0 or not holders
    return _Checkout(common_dir=common, branch=branch_name, unsaved=unsaved)


def _checked_out_branches(common_dir: Path, ignore_paths: set[Path]) -> set[str] | None:
    rc, out = _git(common_dir, "worktree", "list", "--porcelain")
    if rc != 0:
        return None
    branches: set[str] = set()
    current: Path | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree ") :]).resolve()
        elif line.startswith("branch refs/heads/") and current not in ignore_paths:
            branches.add(line[len("branch refs/heads/") :])
    return branches


def _is_merged(common_dir: Path, sha: str) -> bool:
    return any(
        _git(common_dir, "merge-base", "--is-ancestor", sha, ref)[0] == 0
        for ref in ("refs/heads/main", "refs/heads/master", "HEAD")
    )


# ---------- tasks ----------


class _TaskIndex:
    """Snapshot of which worktrees and branches tasks own, and which are in use."""

    def __init__(self, store: DispatcherStore) -> None:
        self.rows = store.list_task_workspaces()
        by_id = {row["task_id"]: row for row in self.rows}
        self.protected_names: set[str] = set()
        self.protected_paths: set[Path] = set()
        self.protected_branches: set[str] = set()
        for row in self.rows:
            if row["status"] not in _ACTIVE:
                continue
            if row["repo_path"]:
                self.protected_paths.add(Path(row["repo_path"]).expanduser().resolve())
            if row["base_ref"]:
                self.protected_branches.add(row["base_ref"].removeprefix("refs/heads/"))
            # A queued follow-up has no worktree yet, only a pointer to the one it will reuse.
            seen: set[str] = set()
            current: dict[str, Any] | None = row
            while current is not None and current["task_id"] not in seen:
                seen.add(current["task_id"])
                self.protected_names.add(_sanitize_branch_segment(current["task_id"]))
                if current["worktree_path"]:
                    self.protected_paths.add(Path(current["worktree_path"]).resolve())
                if current["branch_name"]:
                    self.protected_branches.add(current["branch_name"])
                reuse = current["reuse_worktree_from"]
                if reuse:
                    self.protected_names.add(_sanitize_branch_segment(reuse))
                current = by_id.get(reuse) if reuse else None

    def worktree_owners(self, path: Path) -> list[dict[str, Any]]:
        return [
            row
            for row in self.rows
            if _sanitize_branch_segment(row["task_id"]) == path.name
            or (row["worktree_path"] and Path(row["worktree_path"]).resolve() == path)
        ]

    def is_worktree_in_use(self, path: Path, branch: str | None) -> bool:
        return (
            path.name in self.protected_names
            or branch in self.protected_branches
            or any(used == path or used.is_relative_to(path) for used in self.protected_paths)
        )


# ---------- cleanup of each target ----------


def _clean_uploads(config: DispatcherConfig, cutoff: datetime | None, report: _Report) -> None:
    for path, st in _upload_files(config):
        if cutoff is not None and st.st_mtime > cutoff.timestamp():
            continue
        if not report.dry_run:
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                report.details.append(f"failed to remove upload {path.name}: {exc}")
                continue
        report.removed["uploads"] += 1
        report.freed_bytes += st.st_size
        report.details.append(f"{report.verb} upload {path.name}")


def _clean_artifacts(
    store: DispatcherStore,
    cutoff: datetime | None,
    responded_only: bool,
    report: _Report,
    on_artifact_deleted: Callable[[str], None] | None,
) -> None:
    for row in store.list_artifact_cleanup_rows():
        artifact_id = row["artifact_id"]
        if responded_only and not row["responded"]:
            continue
        updated = _parse_time(row["updated_at"])
        if cutoff is not None and (updated is None or updated > cutoff):
            continue
        size = _tree_size(store.artifact_dir(artifact_id))
        if not report.dry_run:
            try:
                size = store.delete_artifact(artifact_id)
            except (ValueError, OSError) as exc:
                report.details.append(f"failed to remove artifact {artifact_id}: {exc}")
                continue
            if on_artifact_deleted is not None:
                on_artifact_deleted(artifact_id)
        report.removed["artifacts"] += 1
        report.freed_bytes += size
        report.details.append(f"{report.verb} artifact {artifact_id}")


def _remove_worktree(path: Path, checkout: _Checkout) -> str | None:
    """Returns an error message, or None on success."""
    if checkout.common_dir is None:
        try:
            shutil.rmtree(path)
        except OSError as exc:
            return str(exc)
        return None
    # A single --force discards local files but still refuses a locked worktree.
    rc, message = _git(checkout.common_dir, "worktree", "remove", "--force", str(path))
    return None if rc == 0 else message


def _clean_worktrees(
    config: DispatcherConfig, store: DispatcherStore, cutoff: datetime | None, report: _Report
) -> None:
    root = config.worktrees_dir.resolve()
    removed_paths: set[Path] = set()
    # (common git dir, branch) -> whether an orphaned worktree (no task record) was on it
    branches: dict[tuple[Path, str], bool] = {}

    for path in _worktree_dirs(config):
        path = path.resolve()
        if not path.is_relative_to(root):
            continue
        label = f"{path.parent.name}/{path.name}"
        checkout = _inspect_checkout(path)
        # Re-read just before deciding, so a task submitted during a long cleanup is still seen.
        index = _TaskIndex(store)
        if index.is_worktree_in_use(path, checkout.branch):
            report.details.append(f"kept worktree {label}: used by an active task")
            continue
        owners = index.worktree_owners(path)
        if cutoff is not None:
            times = [t for row in owners if (t := _parse_time(row["finished_at"] or row["updated_at"]))]
            try:
                last_used = max(times) if times else datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            except OSError:
                continue
            if last_used > cutoff:
                continue
        discardable = all(row["status"] in _DISCARDABLE_STATUSES for row in owners)
        if checkout.unsaved and not discardable:
            reason = "has uncommitted changes" if checkout.common_dir else "cannot be inspected by Git"
            report.details.append(f"kept worktree {label}: {reason}")
            continue
        size = _tree_size(path)
        if not report.dry_run:
            error = _remove_worktree(path, checkout)
            if error:
                report.details.append(f"failed to remove worktree {label}: {error}")
                continue
        removed_paths.add(path)
        report.removed["worktrees"] += 1
        report.freed_bytes += size
        note = " (uncommitted changes discarded)" if checkout.common_dir and checkout.unsaved else ""
        report.details.append(f"{report.verb} worktree {label}{note}")
        if checkout.common_dir and checkout.branch:
            branches[(checkout.common_dir, checkout.branch)] = not owners

    _clean_branches(store, cutoff, report, branches, removed_paths)

    if not report.dry_run:
        for slug in _subdirs(config.worktrees_dir):
            try:
                slug.rmdir()
            except OSError:
                pass  # Not empty.


def _clean_branches(
    store: DispatcherStore,
    cutoff: datetime | None,
    report: _Report,
    from_worktrees: dict[tuple[Path, str], bool],
    removed_paths: set[Path],
) -> None:
    """Branches of the removed worktrees, plus recorded ones whose worktree disappeared earlier."""
    index = _TaskIndex(store)
    repos: dict[str, Path | None] = {}

    def repo_of(repo_path: str) -> Path | None:
        if repo_path not in repos:
            repos[repo_path] = _common_dir(repo_path) if Path(repo_path).is_dir() else None
        return repos[repo_path]

    owners: dict[tuple[Path, str], list[dict[str, Any]]] = {}
    for row in index.rows:
        if row["branch_name"] and row["repo_path"] and (common := repo_of(row["repo_path"])):
            owners.setdefault((common, row["branch_name"]), []).append(row)

    candidates = set(from_worktrees)
    for key, rows in owners.items():
        if any(row["worktree_path"] and Path(row["worktree_path"]).exists() for row in rows):
            continue
        if cutoff is not None:
            times = [_parse_time(row["finished_at"] or row["updated_at"]) for row in rows]
            if any(t is None or t > cutoff for t in times):
                continue
        candidates.add(key)

    for common, branch in sorted(candidates):
        if not branch.startswith("agent/") or branch in index.protected_branches:
            continue
        rc, sha = _git(common, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        if rc != 0:
            continue
        checked_out = _checked_out_branches(common, removed_paths)
        if checked_out is None or branch in checked_out:
            continue
        rows = owners.get((common, branch), [])
        # No rows means the task was deleted only if an orphaned worktree proves Overtone made the branch.
        abandoned = (
            all(row["status"] in _DISCARDABLE_STATUSES for row in rows)
            if rows
            else from_worktrees.get((common, branch), False)
        )
        if not abandoned and not _is_merged(common, sha):
            report.details.append(f"kept unmerged branch {branch}")
            continue
        if not report.dry_run:
            rc, message = _git(common, "branch", "-D", branch)
            if rc != 0:
                report.details.append(f"failed to delete branch {branch}: {message}")
                continue
        report.removed["branches"] += 1
        # The SHA lets a deleted branch be restored until Git garbage-collects it.
        report.details.append(f"{report.verb} branch {branch} (was {sha[:12]})")


# ---------- public API ----------


def run_storage_cleanup(
    config: DispatcherConfig,
    store: DispatcherStore,
    *,
    targets: Iterable[str],
    older_than_days: int | None = None,
    responded_only: bool = True,
    dry_run: bool = False,
    on_artifact_deleted: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Delete (or, with `dry_run`, only report) the selected targets. Blocking; call off the event loop."""
    if not isinstance(targets, (list, tuple)) or not targets or any(t not in CLEANUP_TARGETS for t in targets):
        raise ValueError(f"INVALID_REQUEST: 'targets' must be a non-empty list of {', '.join(CLEANUP_TARGETS)}.")
    if older_than_days is not None and (
        type(older_than_days) is not int or not 0 <= older_than_days <= MAX_OLDER_THAN_DAYS
    ):
        raise ValueError(f"INVALID_REQUEST: 'older_than_days' must be an integer from 0 to {MAX_OLDER_THAN_DAYS}.")
    for name, value in (("responded_only", responded_only), ("dry_run", dry_run)):
        if not isinstance(value, bool):
            raise ValueError(f"INVALID_REQUEST: '{name}' must be a boolean.")

    cutoff = None if older_than_days is None else datetime.now(timezone.utc) - timedelta(days=older_than_days)
    report = _Report(dry_run=dry_run)
    if "uploads" in targets:
        _clean_uploads(config, cutoff, report)
    if "artifacts" in targets:
        _clean_artifacts(store, cutoff, responded_only, report, on_artifact_deleted)
    if "worktrees" in targets:
        _clean_worktrees(config, store, cutoff, report)
    return report.to_dict()


def get_storage_summary(config: DispatcherConfig, store: DispatcherStore) -> dict[str, Any]:
    """Disk usage by category. Blocking; call off the event loop."""
    uploads = _upload_files(config)
    artifacts = store.list_artifact_cleanup_rows()
    worktrees = _worktree_dirs(config)
    database = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            database += Path(f"{config.db_path}{suffix}").stat().st_size
        except OSError:
            pass
    removable = run_storage_cleanup(config, store, targets=["worktrees"], dry_run=True)["removed"]["worktrees"]
    items: dict[str, dict[str, int]] = {
        "uploads": {"count": len(uploads), "bytes": sum(st.st_size for _, st in uploads)},
        "artifacts": {
            "count": len(artifacts),
            "responded_count": sum(bool(a["responded"]) for a in artifacts),
            "bytes": _tree_size(config.state_dir / "artifacts"),
        },
        "worktrees": {
            "count": len(worktrees),
            "removable_count": removable,
            "bytes": _tree_size(config.worktrees_dir),
        },
        "database": {"bytes": database},
        "tasks_logs": {"count": len(_subdirs(config.tasks_dir)), "bytes": _tree_size(config.tasks_dir)},
    }
    return {"total_bytes": sum(item["bytes"] for item in items.values()), "items": items}
