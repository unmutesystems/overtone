"""Git worktree isolation, change inspection, and diff retrieval using safe argument arrays."""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from overtone.security import redact_secrets


class GitWorktreeError(RuntimeError):
    """Raised when a Git worktree operation fails."""


@dataclass(frozen=True)
class WorktreeInfo:
    repo_root: str
    worktree_path: str
    branch_name: str
    base_commit: str


@dataclass(frozen=True)
class WorktreeReport:
    base_commit: str
    head_commit: str
    changed_files: list[dict[str, str]]
    commits: list[dict[str, str]]
    uncommitted_files: list[str]


async def _run_git(args: list[str], cwd: str | Path | None = None, timeout: float = 30.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise GitWorktreeError(f"git command timed out: git {' '.join(args)}")
    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


def _slugify_repo(repo_root: Path) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", repo_root.name).strip("-") or "repo"
    digest = hashlib.sha256(str(repo_root).encode("utf-8")).hexdigest()[:8]
    return f"{safe_name}-{digest}"


def _sanitize_branch_segment(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-") or "task"


async def resolve_repo_root(repo_path: str | Path) -> Path:
    path = Path(repo_path).expanduser().resolve()
    if not path.exists():
        raise GitWorktreeError(f"Repository path does not exist: {path}")
    rc, stdout, stderr = await _run_git(["-C", str(path), "rev-parse", "--show-toplevel"])
    if rc != 0 or not stdout:
        raise GitWorktreeError(f"Not a valid Git repository ({path}): {stderr}")
    return Path(stdout).resolve()


async def resolve_current_branch(repo_path: str | Path, base_ref: str = "HEAD") -> str:
    """Human-readable branch label for `base_ref` in `repo_path`.

    Returns the branch (or tag) name, a short SHA for a detached HEAD or bare commit,
    and 'local' when the directory is not a usable Git repository. Never raises.
    """
    path = Path(repo_path).expanduser()
    if not path.is_dir():
        return "local"
    ref = (base_ref or "").strip()
    try:
        if ref and ref != "HEAD" and not ref.startswith("-"):
            rc, sha, _ = await _run_git(["-C", str(path), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
            if rc == 0 and sha:
                _, full_name, _ = await _run_git(["-C", str(path), "rev-parse", "--symbolic-full-name", ref])
                for prefix in ("refs/heads/", "refs/remotes/", "refs/tags/"):
                    if full_name.startswith(prefix):
                        return full_name[len(prefix) :]
                if full_name != "HEAD":
                    rc, short_sha, _ = await _run_git(["-C", str(path), "rev-parse", "--short", sha])
                    return short_sha if rc == 0 and short_sha else sha[:7]
        rc, branch, _ = await _run_git(["-C", str(path), "symbolic-ref", "--quiet", "--short", "HEAD"])
        if rc == 0 and branch:
            return branch
        rc, short_sha, _ = await _run_git(["-C", str(path), "rev-parse", "--short", "HEAD"])
        if rc == 0 and short_sha:
            return short_sha
    except (OSError, GitWorktreeError):
        pass
    return "local"


async def create_task_worktree(
    *,
    repo_path: str | Path,
    task_id: str,
    worktrees_root: Path,
    base_ref: str = "HEAD",
) -> WorktreeInfo:
    repo_root = await resolve_repo_root(repo_path)

    rc, base_commit, stderr = await _run_git(
        ["-C", str(repo_root), "rev-parse", "--verify", f"{base_ref}^{{commit}}"]
    )
    if rc != 0 or not base_commit:
        raise GitWorktreeError(
            f"Cannot resolve base_ref '{base_ref}' in {repo_root} (repository may have no commits yet): {stderr}"
        )

    slug = _slugify_repo(repo_root)
    safe_task_id = _sanitize_branch_segment(task_id)
    branch_name = f"agent/{safe_task_id}"
    worktree_path = (worktrees_root / slug / safe_task_id).resolve()
    worktree_path.parent.mkdir(parents=True, exist_ok=True)

    rc_branch, _, _ = await _run_git(["-C", str(repo_root), "show-ref", "--verify", f"refs/heads/{branch_name}"])
    if rc_branch == 0:
        suffix = hashlib.sha256(f"{task_id}:{base_commit}".encode()).hexdigest()[:6]
        branch_name = f"agent/{safe_task_id}-{suffix}"

    rc, _, stderr = await _run_git(
        [
            "-C",
            str(repo_root),
            "worktree",
            "add",
            "-b",
            branch_name,
            str(worktree_path),
            base_commit,
        ]
    )
    if rc != 0:
        raise GitWorktreeError(f"Failed to create git worktree at {worktree_path}: {stderr}")

    return WorktreeInfo(
        repo_root=str(repo_root),
        worktree_path=str(worktree_path),
        branch_name=branch_name,
        base_commit=base_commit,
    )


async def prepare_reused_worktree(
    *,
    repo_path: str | Path,
    worktree_path: str | Path,
    branch_name: str,
) -> WorktreeInfo:
    repo_root = await resolve_repo_root(repo_path)
    wt_path = Path(worktree_path).resolve()
    if not wt_path.exists():
        raise GitWorktreeError(f"Worktree path to reuse does not exist: {wt_path}")

    rc, head_commit, stderr = await _run_git(["-C", str(wt_path), "rev-parse", "--verify", "HEAD^{commit}"])
    if rc != 0 or not head_commit:
        raise GitWorktreeError(f"Cannot inspect HEAD of reused worktree {wt_path}: {stderr}")

    return WorktreeInfo(
        repo_root=str(repo_root),
        worktree_path=str(wt_path),
        branch_name=branch_name,
        base_commit=head_commit,
    )


async def collect_worktree_report(worktree_path: str | Path, base_commit: str) -> WorktreeReport:
    wt = Path(worktree_path)
    rc, head_commit, _ = await _run_git(["-C", str(wt), "rev-parse", "HEAD"])
    if rc != 0:
        head_commit = base_commit

    commits: list[dict[str, str]] = []
    rc, log_out, _ = await _run_git(
        ["-C", str(wt), "log", "--reverse", "--format=%H\x1f%s", f"{base_commit}..HEAD"]
    )
    if rc == 0 and log_out:
        for line in log_out.splitlines():
            parts = line.split("\x1f", 1)
            if len(parts) == 2:
                commits.append({"sha": parts[0], "subject": parts[1]})

    changed_map: dict[str, str] = {}
    rc, diff_out, _ = await _run_git(["-C", str(wt), "diff", "--name-status", base_commit])
    if rc == 0 and diff_out:
        for line in diff_out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                changed_map[parts[-1]] = parts[0]

    rc, untracked_out, _ = await _run_git(
        ["-C", str(wt), "ls-files", "--others", "--exclude-standard"]
    )
    if rc == 0 and untracked_out:
        for line in untracked_out.splitlines():
            if line and line not in changed_map:
                changed_map[line] = "??"

    changed_files = [{"status": status, "path": path} for path, status in sorted(changed_map.items())]

    uncommitted_files: list[str] = []
    rc, status_out, _ = await _run_git(["-C", str(wt), "status", "--porcelain"])
    if rc == 0 and status_out:
        uncommitted_files = [line for line in status_out.splitlines() if line.strip()]

    return WorktreeReport(
        base_commit=base_commit,
        head_commit=head_commit,
        changed_files=changed_files,
        commits=commits,
        uncommitted_files=uncommitted_files,
    )


async def collect_working_tree_report(repo_path: str | Path) -> WorktreeReport:
    """Safely collect uncommitted changed files in a direct-edit working directory.

    Returns an empty report without raising if repo_path is not a Git repository.
    """
    path = Path(repo_path).expanduser().resolve()
    if not path.exists():
        return WorktreeReport(base_commit="", head_commit="", changed_files=[], commits=[], uncommitted_files=[])

    rc, top_out, _ = await _run_git(["-C", str(path), "rev-parse", "--show-toplevel"])
    if rc != 0 or not top_out:
        return WorktreeReport(base_commit="", head_commit="", changed_files=[], commits=[], uncommitted_files=[])

    repo_root = Path(top_out).resolve()
    rc_head, head_commit, _ = await _run_git(["-C", str(repo_root), "rev-parse", "HEAD"])
    if rc_head != 0:
        head_commit = ""

    uncommitted_files: list[str] = []
    changed_files: list[dict[str, str]] = []
    rc_st, status_out, _ = await _run_git(["-C", str(repo_root), "status", "--porcelain"])
    if rc_st == 0 and status_out:
        for line in status_out.splitlines():
            if not line.strip():
                continue
            uncommitted_files.append(line)
            code = line[:2].strip() or "M"
            rel_path = line[3:].strip()
            if " -> " in rel_path:
                rel_path = rel_path.split(" -> ", 1)[1].strip()
            if rel_path:
                changed_files.append({"status": code, "path": rel_path})

    changed_files.sort(key=lambda item: item["path"])
    return WorktreeReport(
        base_commit=head_commit,
        head_commit=head_commit,
        changed_files=changed_files,
        commits=[],
        uncommitted_files=uncommitted_files,
    )


async def get_worktree_diff(
    worktree_path: str | Path,
    base_commit: str | None = None,
    *,
    max_bytes: int = 200_000,
) -> str:
    """Return secret-redacted git diff for Agent Detail GUI inspection."""
    wt = Path(worktree_path)
    if not wt.exists():
        return ""
    args = ["-C", str(wt), "diff", "--no-color"]
    if base_commit:
        args.append(base_commit)
    rc, stdout, stderr = await _run_git(args)
    raw = stdout if rc == 0 else stderr
    if len(raw) > max_bytes:
        raw = raw[:max_bytes] + "\n... [diff truncated for UI display] ..."
    return redact_secrets(raw)
