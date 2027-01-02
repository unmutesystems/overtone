"""SQLite persistence layer shared by Dispatcher, MCP server, and Overtone GUI.

Strictly separates per-turn `telemetry_events` from deduplicated canonical `usage_ledger`
so token usage is NEVER double-counted.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, NamedTuple

from overtone.models import (
    ACTIVE_STATUSES,
    LEGACY_DEPENDENCY_FAILED,
    LEGACY_WAITING_DEPENDENCIES,
    TaskResult,
    TaskSpec,
    TaskStatus,
    TelemetryEvent,
    UsageInfo,
    utc_now_iso,
)
from overtone.security import redact_secrets
from overtone.telemetry import merge_quota_snapshots, parse_utc_iso


def _orchestrator_node_id(task: dict[str, Any]) -> str:
    """Graph node ID of a task's orchestrator. `task` needs `spec` or `spec_json`.

    Legacy shared 'neon' rows are split by project, and legacy '{project}@{branch}#{session}' rows
    are merged into '{project}#{session}'.
    """
    agent_id = task.get("parent_agent_id") or "neon"
    if agent_id == "neon" and task.get("project_name"):
        return f"orch:neon:{task['project_name']}"
    spec = task["spec"] if "spec" in task else json.loads(task["spec_json"])
    branch = spec.get("orchestrator_branch")
    session = spec.get("orchestrator_session_id")
    # Match the exact generated suffix instead of splitting: branch names may contain '#' or '@',
    # and caller-supplied IDs have no orchestrator_branch.
    if branch and session and agent_id.endswith(suffix := f"@{branch}#{session}"):
        return f"orch:{agent_id.removesuffix(suffix)}#{session}"
    return f"orch:{agent_id}"


def _aggregate_status(statuses: list[str]) -> str:
    """Orchestrator status from its agents: live work first, then failures, then outcomes."""
    present = set(statuses)
    for result, matching in (
        ("running", ("running", "preparing")),
        ("rate_limited", ("rate_limited",)),
        ("queued", ("queued",)),
        ("usage_limit_stopped", ("usage_limit_stopped",)),
        ("failed", ("failed", "timeout", "auth_rejected", "billing_rejected", LEGACY_DEPENDENCY_FAILED)),
        ("completed", ("completed",)),
    ):
        if present.intersection(matching):
            return result
    return "cancelled"


def _contains(needle: str, *values: str | None) -> bool:
    """Case-insensitive substring match; `needle` is already casefolded."""
    return any(needle in value.casefold() for value in values if value)


ORCHESTRATION_SCOPES = ("active", "live_recent", "all")

ARTIFACT_FORMATS = ("markdown", "html", "svg")
ARTIFACT_DECISIONS = ("ok", "ng", "comment", "submitted")
MAX_ARTIFACT_CONTENT_CHARS = 1_000_000
MAX_ARTIFACT_COMMENT_CHARS = 20_000
MAX_ATTACHMENTS_PER_RESPONSE = 10
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_TOTAL_BYTES = 25 * 1024 * 1024
MAX_PAYLOAD_BYTES = 512 * 1024
MAX_PAYLOAD_DEPTH = 64
# Standalone uploads (artifact HTML can upload in a loop, so each artifact has a quota).
MAX_FILES_PER_ARTIFACT = 100
MAX_ARTIFACT_FILES_TOTAL_BYTES = 200 * 1024 * 1024
_ARTIFACT_ID_RE = re.compile(r"art-[A-Za-z0-9-]{1,64}")


def _safe_filename(name: str) -> str:
    """Basename only, without control/shell characters or leading dots, at most 150 UTF-8 bytes."""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[^\w.\-]+", "_", base).lstrip(".") or "attachment"
    suffix = Path(base).suffix
    if len(suffix.encode("utf-8")) > 20:
        suffix = ""
    stem = base[: len(base) - len(suffix)]
    while len((stem + suffix).encode("utf-8")) > 150:
        stem = stem[:-1]
    return stem + suffix


# Status is the newest ok/ng/submitted verdict; without one the artifact is pending (if a response is required).
_ARTIFACT_SELECT = """
    SELECT a.*,
        (SELECT COUNT(*) FROM artifact_responses r WHERE r.artifact_id = a.artifact_id) AS response_count,
        (SELECT r.decision FROM artifact_responses r
          WHERE r.artifact_id = a.artifact_id AND r.decision IN ('ok', 'ng', 'submitted')
          ORDER BY r.rowid DESC LIMIT 1) AS verdict
    FROM artifacts a
"""


def _encode_payload(payload: Any) -> str:
    """Compact JSON with secrets redacted inside strings, so the result stays valid JSON."""

    def clean(value: Any, depth: int) -> Any:
        if depth > MAX_PAYLOAD_DEPTH:
            raise ValueError(f"INVALID_RESPONSE: 'payload' is nested deeper than {MAX_PAYLOAD_DEPTH} levels.")
        if isinstance(value, str):
            return redact_secrets(value)
        if isinstance(value, dict):
            return {redact_secrets(str(k)): clean(v, depth + 1) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(v, depth + 1) for v in value]
        return value

    try:
        encoded = json.dumps(clean(payload, 0), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        size = len(encoded.encode("utf-8"))
    except (TypeError, UnicodeError) as exc:
        raise ValueError("INVALID_RESPONSE: 'payload' is not valid JSON.") from exc
    except ValueError as exc:
        if str(exc).startswith("INVALID_RESPONSE"):
            raise
        raise ValueError("INVALID_RESPONSE: 'payload' is not valid JSON.") from exc
    if size > MAX_PAYLOAD_BYTES:
        raise ValueError(f"PAYLOAD_TOO_LARGE: 'payload' exceeds {MAX_PAYLOAD_BYTES} bytes.")
    return encoded


# Providers report the same window's reset time with a little jitter (Codex: about 1s).
QUOTA_RESET_TOLERANCE_SECONDS = 300
_QUOTA_PRUNE_INTERVAL_SECONDS = 3600


def same_quota_reset(a: str | None, b: str | None) -> bool:
    """Whether two normalized reset times belong to the same quota window."""
    if a is None or b is None:
        return a is b
    delta = datetime.fromisoformat(a) - datetime.fromisoformat(b)
    return abs(delta.total_seconds()) <= QUOTA_RESET_TOLERANCE_SECONDS


# Marks an override field that set_model_override() leaves as it is (None clears it).
UNSET: Any = object()

_MODEL_OVERRIDES_DDL = """
CREATE TABLE IF NOT EXISTS model_overrides (
    model_name TEXT PRIMARY KEY,
    enabled INTEGER,
    role TEXT,
    updated_at TEXT NOT NULL
);
"""


# `account` is the login label of the provider, '' when it is unknown (and for rows of older versions).
_PROVIDER_QUOTAS_DDL = """
CREATE TABLE IF NOT EXISTS provider_quotas (
    provider TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT '',
    snapshot_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, account)
);
"""


class ModelOverride(NamedTuple):
    """The user's GUI choices for one model. None means config.yaml decides."""

    enabled: bool | None = None
    role: str | None = None


class DispatcherStore:
    """Thread-safe SQLite (WAL) store for tasks, passive telemetry, and deduplicated usage."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._quota_history_pruned_at: float | None = None
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    external_project_id TEXT,
                    external_task_id TEXT,
                    parent_task_id TEXT,
                    parent_agent_id TEXT NOT NULL DEFAULT 'neon',
                    project_name TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    model_requested TEXT NOT NULL,
                    model_used TEXT,
                    provider TEXT,
                    auth_method TEXT,
                    billing_mode TEXT,
                    repo_path TEXT NOT NULL,
                    base_ref TEXT NOT NULL,
                    worktree_path TEXT,
                    branch_name TEXT,
                    base_commit TEXT,
                    head_commit TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 1,
                    timeout_seconds INTEGER NOT NULL DEFAULT 1800,
                    human_effort_minutes REAL,
                    rate_limit_reset_at TEXT,
                    latest_activity TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    spec_json TEXT NOT NULL,
                    result_json TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
                CREATE INDEX IF NOT EXISTS idx_tasks_external_id ON tasks(external_task_id);
                CREATE INDEX IF NOT EXISTS idx_tasks_parent_id ON tasks(parent_task_id);

                -- Passive normalized telemetry event stream (includes per-turn non-cumulative model calls)
                CREATE TABLE IF NOT EXISTS telemetry_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    tool_name TEXT,
                    command TEXT,
                    is_cumulative INTEGER NOT NULL DEFAULT 0,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    thinking_tokens INTEGER,
                    cache_read_tokens INTEGER,
                    cache_creation_tokens INTEGER,
                    message TEXT NOT NULL,
                    details_json TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_tel_task_id ON telemetry_events(task_id);
                CREATE INDEX IF NOT EXISTS idx_tel_type ON telemetry_events(event_type);

                -- Canonical deduplicated usage ledger (1 authoritative cumulative row per task_id!)
                -- Guarantees zero double-counting when summing across tasks/models/projects/periods.
                CREATE TABLE IF NOT EXISTS usage_ledger (
                    task_id TEXT PRIMARY KEY,
                    project_name TEXT NOT NULL DEFAULT '',
                    external_project_id TEXT,
                    external_task_id TEXT,
                    provider TEXT NOT NULL,
                    model_used TEXT NOT NULL,
                    auth_method TEXT NOT NULL,
                    billing_mode TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thinking_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_api_equivalent_usd REAL,
                    actual_api_payg_usd REAL NOT NULL DEFAULT 0.0,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    num_turns INTEGER NOT NULL DEFAULT 0,
                    human_effort_minutes REAL,
                    status TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_ledger_model ON usage_ledger(model_used);
                CREATE INDEX IF NOT EXISTS idx_ledger_project ON usage_ledger(project_name);
                CREATE INDEX IF NOT EXISTS idx_ledger_recorded ON usage_ledger(recorded_at);

                -- Agent-authored explanations / verification forms and the user's feedback on them
                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    project_name TEXT NOT NULL DEFAULT '',
                    task_id TEXT,
                    format TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    requires_response INTEGER NOT NULL DEFAULT 0,
                    interactive INTEGER NOT NULL DEFAULT 0,
                    terminal_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    archived_at TEXT
                );

                CREATE TABLE IF NOT EXISTS artifact_responses (
                    response_id TEXT PRIMARY KEY,
                    artifact_id TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    comment TEXT NOT NULL DEFAULT '',
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    payload_json TEXT,
                    FOREIGN KEY (artifact_id) REFERENCES artifacts(artifact_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_artifact_responses ON artifact_responses(artifact_id);

                -- Files uploaded on their own (window.overtone.uploadFile), outside any response
                CREATE TABLE IF NOT EXISTS artifact_files (
                    file_id TEXT PRIMARY KEY,
                    artifact_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    original_name TEXT NOT NULL,
                    content_type TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (artifact_id) REFERENCES artifacts(artifact_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_artifact_files ON artifact_files(artifact_id);

                CREATE TABLE IF NOT EXISTS provider_limits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    remaining_fraction REAL,
                    reset_at TEXT,
                    message TEXT NOT NULL,
                    observed_at TEXT NOT NULL
                );

                -- Thinned time series of observed quota values (burndown chart)
                CREATE TABLE IF NOT EXISTS provider_quota_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    account TEXT NOT NULL DEFAULT '',
                    group_name TEXT NOT NULL,
                    bucket_id TEXT NOT NULL,
                    bucket_name TEXT NOT NULL,
                    window TEXT NOT NULL,
                    remaining_fraction REAL NOT NULL,
                    reset_time TEXT,
                    observed_at TEXT NOT NULL
                );

                -- Settings changed from the GUI that must survive a restart
                CREATE TABLE IF NOT EXISTS runtime_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                -- User ON/OFF choices per catalog model; they win over `enabled` in the config file
                """
                + _MODEL_OVERRIDES_DDL
                + "-- Latest passively observed quota snapshot per provider and account"
                + _PROVIDER_QUOTAS_DDL
            )
            self._migrate_existing_columns()
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_name);")
            self._conn.commit()

    def _migrate_existing_columns(self) -> None:
        """Safely migrate databases created by earlier Overtone v0.1 installations."""
        cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(tasks)").fetchall()}
        additions = {
            "external_project_id": "TEXT",
            "parent_agent_id": "TEXT NOT NULL DEFAULT 'neon'",
            "project_name": "TEXT NOT NULL DEFAULT ''",
            "human_effort_minutes": "REAL",
            "rate_limit_reset_at": "TEXT",
            "latest_activity": "TEXT",
        }
        for col, col_type in additions.items():
            if col not in cols:
                self._conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_type}")
        for table, col, col_type in (
            ("artifacts", "interactive", "INTEGER NOT NULL DEFAULT 0"),
            ("artifacts", "terminal_id", "TEXT"),
            ("artifacts", "archived_at", "TEXT"),
            ("artifact_responses", "payload_json", "TEXT"),
        ):
            if col in {str(r["name"]) for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}:
                continue
            try:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
            except sqlite3.OperationalError as exc:
                # The daemon and an embedded MCP server may migrate at the same moment.
                if "duplicate column" not in str(exc):
                    raise
        self._migrate_model_overrides()
        self._migrate_quota_accounts()

    def _migrate_model_overrides(self) -> None:
        """Add `role` and make `enabled` nullable, so that a row can override the role alone.

        SQLite cannot drop NOT NULL from a column, so the table is rebuilt.
        """

        def columns() -> dict[str, sqlite3.Row]:
            return {str(r["name"]): r for r in self._conn.execute("PRAGMA table_info(model_overrides)").fetchall()}

        def is_current(cols: dict[str, sqlite3.Row]) -> bool:
            return "role" in cols and not cols["enabled"]["notnull"]

        if is_current(columns()):
            return
        self._conn.commit()
        # The write lock makes a second process wait and then find the migration already done.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cols = columns()
            if not is_current(cols):
                role = "role" if "role" in cols else "NULL"
                self._conn.execute("ALTER TABLE model_overrides RENAME TO model_overrides_old")
                self._conn.execute(_MODEL_OVERRIDES_DDL)
                self._conn.execute(
                    "INSERT INTO model_overrides (model_name, enabled, role, updated_at) "
                    f"SELECT model_name, enabled, {role}, updated_at FROM model_overrides_old"
                )
                self._conn.execute("DROP TABLE model_overrides_old")
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    def _migrate_quota_accounts(self) -> None:
        """Key quota snapshots and history by (provider, account); existing rows get the unknown account ''.

        SQLite cannot change a primary key, so provider_quotas is rebuilt.
        """

        def has_account(table: str) -> bool:
            return "account" in {str(r["name"]) for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}

        def is_current() -> bool:
            indexes = {str(r["name"]) for r in self._conn.execute("PRAGMA index_list(provider_quota_history)")}
            return (
                has_account("provider_quotas")
                and has_account("provider_quota_history")
                and "idx_quota_history_account" in indexes
                # The old unique index would reject two accounts observed at the same time.
                and "idx_quota_history" not in indexes
            )

        if is_current():
            return
        self._conn.commit()
        # The write lock makes a second process wait and then find the migration already done.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if not has_account("provider_quotas"):
                self._conn.execute("ALTER TABLE provider_quotas RENAME TO provider_quotas_old")
                self._conn.execute(_PROVIDER_QUOTAS_DDL)
                self._conn.execute(
                    "INSERT INTO provider_quotas (provider, account, snapshot_json, updated_at) "
                    "SELECT provider, '', snapshot_json, updated_at FROM provider_quotas_old"
                )
                self._conn.execute("DROP TABLE provider_quotas_old")
            if not has_account("provider_quota_history"):
                self._conn.execute("ALTER TABLE provider_quota_history ADD COLUMN account TEXT NOT NULL DEFAULT ''")
            self._conn.execute("DROP INDEX IF EXISTS idx_quota_history")
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_quota_history_account "
                "ON provider_quota_history(provider, account, bucket_id, observed_at)"
            )
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_runtime_setting(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM runtime_settings WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_runtime_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO runtime_settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), utc_now_iso()),
            )
            self._conn.commit()

    def create_task(
        self,
        spec: TaskSpec,
        *,
        status: TaskStatus,
        provider: str,
        billing_mode: str,
    ) -> None:
        now = utc_now_iso()
        project_name = spec.project_name or Path(spec.repo_path).name
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tasks (
                    task_id, external_project_id, external_task_id, parent_task_id, parent_agent_id,
                    project_name, title, status, model_requested, provider, billing_mode,
                    repo_path, base_ref, retry_count, max_retries, timeout_seconds,
                    human_effort_minutes, latest_activity, spec_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec.task_id,
                    spec.external_project_id,
                    spec.external_task_id,
                    spec.parent_task_id,
                    spec.parent_agent_id or "neon",
                    project_name,
                    redact_secrets(spec.title or spec.purpose[:80]),
                    status.value,
                    spec.model,
                    provider,
                    billing_mode,
                    spec.repo_path,
                    spec.base_ref,
                    spec.max_retries,
                    spec.timeout_seconds,
                    spec.human_effort_minutes,
                    f"Queued ({status.value})",
                    redact_secrets(json.dumps(spec.to_dict(), ensure_ascii=False)),
                    spec.created_at,
                    now,
                ),
            )
            self._conn.commit()
        self.record_event(
            TelemetryEvent(
                task_id=spec.task_id,
                event_type="status_change",
                provider=provider,
                model=spec.model,
                message=f"Task created with status={status.value}, model={spec.model}",
            )
        )

    def record_event(self, event: TelemetryEvent) -> int:
        details_json = redact_secrets(json.dumps(event.details, ensure_ascii=False)) if event.details else None
        msg = redact_secrets(event.message)
        cmd = redact_secrets(event.command) if event.command else None
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO telemetry_events (
                    task_id, event_type, provider, model, tool_name, command, is_cumulative,
                    input_tokens, output_tokens, thinking_tokens, cache_read_tokens, cache_creation_tokens,
                    message, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.task_id,
                    event.event_type,
                    event.provider,
                    event.model,
                    event.tool_name,
                    cmd,
                    1 if event.is_cumulative else 0,
                    event.input_tokens,
                    event.output_tokens,
                    event.thinking_tokens,
                    event.cache_read_tokens,
                    event.cache_creation_tokens,
                    msg,
                    details_json,
                    event.created_at,
                ),
            )
            self._conn.execute(
                "UPDATE tasks SET latest_activity = ?, updated_at = ? WHERE task_id = ?",
                (msg[:200], utc_now_iso(), event.task_id),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def add_event(
        self,
        task_id: str,
        event_type: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> int:
        return self.record_event(
            TelemetryEvent(
                task_id=task_id,
                event_type=event_type,
                message=message,
                details=details or {},
            )
        )

    def update_task(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        sanitized: dict[str, Any] = {}
        for key, value in fields.items():
            if isinstance(value, TaskStatus):
                value = value.value
            elif key in ("error_message", "result_json", "spec_json", "latest_activity") and isinstance(value, str):
                value = redact_secrets(value)
            sanitized[key] = value
        sanitized["updated_at"] = utc_now_iso()

        columns = ", ".join(f"{col} = ?" for col in sanitized)
        values = list(sanitized.values()) + [task_id]
        with self._lock:
            self._conn.execute(f"UPDATE tasks SET {columns} WHERE task_id = ?", values)
            self._conn.commit()

    def save_result(self, result: TaskResult) -> None:
        result_json = redact_secrets(result.to_json())
        self.update_task(
            result.task_id,
            status=result.status,
            model_used=result.model_used,
            provider=result.provider,
            auth_method=result.auth_method,
            billing_mode=result.billing_mode,
            worktree_path=result.worktree_path,
            branch_name=result.branch_name,
            base_commit=result.base_commit,
            head_commit=result.head_commit,
            retry_count=result.retry_count,
            rate_limit_reset_at=result.rate_limit_reset_at,
            error_code=result.error_code,
            error_message=result.error_message,
            started_at=result.started_at,
            finished_at=result.finished_at,
            result_json=result_json,
        )

    def upsert_usage_ledger(self, spec: TaskSpec, usage: UsageInfo, status: str) -> None:
        """Upsert the single authoritative cumulative usage row for a task (prevents double-counting)."""
        usage.recompute_total()
        project_name = spec.project_name or Path(spec.repo_path).name
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO usage_ledger (
                    task_id, project_name, external_project_id, external_task_id,
                    provider, model_used, auth_method, billing_mode,
                    input_tokens, output_tokens, thinking_tokens, cache_read_tokens,
                    cache_creation_tokens, total_tokens,
                    estimated_api_equivalent_usd, actual_api_payg_usd,
                    duration_ms, num_turns, human_effort_minutes, status, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    provider = excluded.provider,
                    model_used = excluded.model_used,
                    auth_method = excluded.auth_method,
                    billing_mode = excluded.billing_mode,
                    input_tokens = excluded.input_tokens,
                    output_tokens = excluded.output_tokens,
                    thinking_tokens = excluded.thinking_tokens,
                    cache_read_tokens = excluded.cache_read_tokens,
                    cache_creation_tokens = excluded.cache_creation_tokens,
                    total_tokens = excluded.total_tokens,
                    estimated_api_equivalent_usd = excluded.estimated_api_equivalent_usd,
                    actual_api_payg_usd = excluded.actual_api_payg_usd,
                    duration_ms = excluded.duration_ms,
                    num_turns = excluded.num_turns,
                    status = excluded.status,
                    recorded_at = excluded.recorded_at
                """,
                (
                    spec.task_id,
                    project_name,
                    spec.external_project_id,
                    spec.external_task_id,
                    usage.provider or "unknown",
                    usage.model_used or spec.model,
                    usage.auth_method or "unknown",
                    usage.billing_mode or "unknown",
                    int(usage.input_tokens or 0),
                    int(usage.output_tokens or 0),
                    int(usage.thinking_tokens or 0),
                    int(usage.cache_read_tokens or 0),
                    int(usage.cache_creation_tokens or 0),
                    int(usage.total_tokens or 0),
                    usage.estimated_api_equivalent_usd,
                    float(usage.actual_api_payg_usd or 0.0),
                    int(usage.duration_ms or 0),
                    int(usage.num_turns or 0),
                    spec.human_effort_minutes,
                    status,
                    utc_now_iso(),
                ),
            )
            self._conn.commit()

    def record_provider_limit(
        self,
        *,
        provider: str,
        scope: str,
        message: str,
        reset_at: str | None = None,
        remaining_fraction: float | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO provider_limits (provider, scope, remaining_fraction, reset_at, message, observed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (provider, scope, remaining_fraction, reset_at, redact_secrets(message), utc_now_iso()),
            )
            self._conn.commit()

    def get_recent_provider_limits(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM provider_limits ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_provider_quota(self, provider: str, snapshot: dict[str, Any], *, account: str | None = "") -> None:
        """Merge a snapshot into the account's stored one; an older observation never overrides a newer one."""
        account = account or ""
        with self._lock:
            stored = self.get_provider_quota(provider, account=account)
            if provider == "codex":
                # Codex reports every window (possibly in several groups) at once, so there is nothing to merge.
                observed, known = (parse_utc_iso(s.get("collected_at")) or "" for s in (snapshot, stored or {}))
                merged = stored if stored and observed < known else snapshot
            else:
                merged = merge_quota_snapshots(stored, snapshot)
            self._conn.execute(
                """
                INSERT INTO provider_quotas (provider, account, snapshot_json, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(provider, account) DO UPDATE SET
                    snapshot_json = excluded.snapshot_json, updated_at = excluded.updated_at
                """,
                (provider, account, redact_secrets(json.dumps(merged, ensure_ascii=False)), utc_now_iso()),
            )
            self._conn.commit()

    def get_provider_quota(self, provider: str, *, account: str | None = "") -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT snapshot_json FROM provider_quotas WHERE provider = ? AND account = ?",
                (provider, account or ""),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["snapshot_json"])
        except json.JSONDecodeError:
            return None

    def has_provider_quota(self, provider: str) -> bool:
        """Whether a snapshot of any account is stored."""
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM provider_quotas WHERE provider = ? LIMIT 1", (provider,)).fetchone()
        return row is not None

    def get_quota_accounts(self, provider: str) -> set[str]:
        """Every account with a stored snapshot or history ('' = unknown account)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT account FROM provider_quotas WHERE provider = ? "
                "UNION SELECT account FROM provider_quota_history WHERE provider = ?",
                (provider, provider),
            ).fetchall()
        return {str(r["account"]) for r in rows}

    def record_quota_history(
        self,
        provider: str,
        snapshot: dict[str, Any],
        *,
        account: str | None = "",
        min_heartbeat_seconds: int = 1800,
        retention_days: int = 14,
    ) -> int:
        """Append the buckets of a quota snapshot that add information; returns the number of rows inserted."""
        return self.record_quota_history_batch(
            provider,
            [snapshot],
            account=account,
            min_heartbeat_seconds=min_heartbeat_seconds,
            retention_days=retention_days,
        )

    def record_quota_history_batch(
        self,
        provider: str,
        snapshots: list[dict[str, Any]],
        *,
        account: str | None = "",
        min_heartbeat_seconds: int = 1800,
        retention_days: int = 14,
    ) -> int:
        """`record_quota_history` for many snapshots (oldest first) in one transaction.

        A point is compared with the account's stored point just before it, so older seed points can arrive late.
        """
        account = account or ""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
        inserted = 0
        with self._lock:
            now = time.monotonic()
            pruned_at = self._quota_history_pruned_at
            if pruned_at is None or now - pruned_at >= _QUOTA_PRUNE_INTERVAL_SECONDS:
                self._conn.execute("DELETE FROM provider_quota_history WHERE observed_at < ?", (cutoff,))
                self._quota_history_pruned_at = now
            for snapshot in snapshots:
                observed_at = parse_utc_iso(snapshot.get("collected_at")) or datetime.now(timezone.utc).isoformat()
                if observed_at < cutoff:
                    continue
                for group in snapshot.get("groups") or []:
                    for bucket in group.get("buckets") or []:
                        remaining = bucket.get("remaining_fraction")
                        bucket_id = str(bucket.get("id") or bucket.get("name") or "")
                        if not bucket_id or isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
                            continue
                        reset_time = parse_utc_iso(bucket.get("reset_time"))
                        last = self._conn.execute(
                            "SELECT remaining_fraction, reset_time, observed_at FROM provider_quota_history "
                            "WHERE provider = ? AND account = ? AND bucket_id = ? AND observed_at <= ? "
                            "ORDER BY observed_at DESC LIMIT 1",
                            (provider, account, bucket_id, observed_at),
                        ).fetchone()
                        if last is not None:
                            age = datetime.fromisoformat(observed_at) - datetime.fromisoformat(last["observed_at"])
                            if last["observed_at"] == observed_at or (
                                same_quota_reset(reset_time, last["reset_time"])
                                and round(abs(remaining - last["remaining_fraction"]), 6) < 0.001
                                and age.total_seconds() < min_heartbeat_seconds
                            ):
                                continue
                        inserted += self._conn.execute(
                            "INSERT OR IGNORE INTO provider_quota_history (provider, account, group_name, bucket_id, "
                            "bucket_name, window, remaining_fraction, reset_time, observed_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                provider,
                                account,
                                redact_secrets(str(group.get("name") or "")),
                                bucket_id,
                                redact_secrets(str(bucket.get("name") or bucket_id)),
                                str(bucket.get("window") or ""),
                                float(remaining),
                                reset_time,
                                observed_at,
                            ),
                        ).rowcount
            self._conn.commit()
        return inserted

    def has_quota_history(self, provider: str) -> bool:
        """Whether history of any account is stored."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM provider_quota_history WHERE provider = ? LIMIT 1", (provider,)
            ).fetchone()
        return row is not None

    def get_quota_history(
        self, days: int = 14, accounts: Mapping[str, str | None] | None = None
    ) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """Points of the last `days` days by (provider, bucket_id), oldest first.

        `accounts` maps each wanted provider to its account (None = unknown). Without it, every row is returned.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._lock:
            rows = self._conn.execute(
                "SELECT provider, account, bucket_id, remaining_fraction, reset_time, observed_at "
                "FROM provider_quota_history WHERE observed_at >= ? ORDER BY observed_at",
                (cutoff,),
            ).fetchall()
        history: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in rows:
            provider = row["provider"]
            if accounts is not None and (provider not in accounts or row["account"] != (accounts[provider] or "")):
                continue
            history.setdefault((provider, row["bucket_id"]), []).append(
                {
                    "observed_at": row["observed_at"],
                    "remaining_fraction": row["remaining_fraction"],
                    "reset_time": row["reset_time"],
                }
            )
        return history

    def set_model_override(self, model_name: str, *, enabled: bool | None = UNSET, role: str | None = UNSET) -> None:
        """Store the given fields, keeping the others. A row that no longer overrides anything is deleted."""
        values: dict[str, Any] = {}
        if enabled is not UNSET:
            values["enabled"] = None if enabled is None else int(enabled)
        if role is not UNSET:
            values["role"] = role
        if not values:
            return
        columns = ["model_name", *values, "updated_at"]
        updates = ", ".join(f"{c} = excluded.{c}" for c in columns[1:])
        with self._lock:
            self._conn.execute(
                f"INSERT INTO model_overrides ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) "
                f"ON CONFLICT(model_name) DO UPDATE SET {updates}",
                (model_name, *values.values(), utc_now_iso()),
            )
            self._conn.execute(
                "DELETE FROM model_overrides WHERE model_name = ? AND enabled IS NULL AND role IS NULL",
                (model_name,),
            )
            self._conn.commit()

    def delete_model_override(self, model_name: str | None = None) -> None:
        """Delete one model's override, or every override when no name is given."""
        with self._lock:
            if model_name is None:
                self._conn.execute("DELETE FROM model_overrides")
            else:
                self._conn.execute("DELETE FROM model_overrides WHERE model_name = ?", (model_name,))
            self._conn.commit()

    def get_model_overrides(self) -> dict[str, ModelOverride]:
        with self._lock:
            rows = self._conn.execute("SELECT model_name, enabled, role FROM model_overrides").fetchall()
        return {
            str(r["model_name"]): ModelOverride(
                None if r["enabled"] is None else bool(r["enabled"]),
                None if r["role"] is None else str(r["role"]),
            )
            for r in rows
        }

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            return self._row_to_task_dict(row)

    def get_events(self, task_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM telemetry_events
                WHERE task_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (task_id, limit),
            ).fetchall()
            return [self._row_to_event_dict(r) for r in reversed(rows)]

    def get_events_since(self, after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM telemetry_events WHERE id > ? ORDER BY id ASC LIMIT ?",
                (after_id, limit),
            ).fetchall()
            return [self._row_to_event_dict(r) for r in rows]

    def get_latest_event_id(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS mx FROM telemetry_events").fetchone()
            return int(row["mx"]) if row else 0

    def get_token_progression(self, task_id: str) -> list[dict[str, Any]]:
        """Return ordered non-cumulative per-turn model calls for token progression visualization."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, model, input_tokens, output_tokens, thinking_tokens,
                       cache_read_tokens, cache_creation_tokens, created_at
                FROM telemetry_events
                WHERE task_id = ? AND event_type = 'model_call' AND is_cumulative = 0
                ORDER BY id ASC
                """,
                (task_id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            running_total = 0
            for idx, r in enumerate(rows, 1):
                turn_total = (
                    int(r["input_tokens"] or 0)
                    + int(r["output_tokens"] or 0)
                    + int(r["cache_read_tokens"] or 0)
                    + int(r["cache_creation_tokens"] or 0)
                )
                running_total += turn_total
                out.append(
                    {
                        "turn": idx,
                        "model": r["model"],
                        "input_tokens": int(r["input_tokens"] or 0),
                        "output_tokens": int(r["output_tokens"] or 0),
                        "thinking_tokens": int(r["thinking_tokens"] or 0),
                        "cache_read_tokens": int(r["cache_read_tokens"] or 0),
                        "cache_creation_tokens": int(r["cache_creation_tokens"] or 0),
                        "turn_total_tokens": turn_total,
                        "cumulative_tokens": running_total,
                        "created_at": r["created_at"],
                    }
                )
            return out

    def list_tasks(
        self,
        *,
        status: str | None = None,
        model: str | None = None,
        project: str | None = None,
        external_task_id: str | None = None,
        external_project_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("t.status = ?")
            params.append(status)
        if model:
            clauses.append("(t.model_requested = ? OR t.model_used = ?)")
            params.extend([model, model])
        if project:
            clauses.append("(t.project_name = ? OR t.external_project_id = ?)")
            params.extend([project, project])
        if external_task_id:
            clauses.append("t.external_task_id = ?")
            params.append(external_task_id)
        if external_project_id:
            clauses.append("t.external_project_id = ?")
            params.append(external_project_id)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT t.*,
                   COALESCE(u.input_tokens, 0) AS ledger_input_tokens,
                   COALESCE(u.output_tokens, 0) AS ledger_output_tokens,
                   COALESCE(u.thinking_tokens, 0) AS ledger_thinking_tokens,
                   COALESCE(u.cache_read_tokens, 0) AS ledger_cache_read_tokens,
                   COALESCE(u.cache_creation_tokens, 0) AS ledger_cache_creation_tokens,
                   COALESCE(u.total_tokens, 0) AS ledger_total_tokens,
                   u.estimated_api_equivalent_usd AS ledger_est_cost_usd
            FROM tasks t
            LEFT JOIN usage_ledger u ON t.task_id = u.task_id
            {where}
            ORDER BY t.created_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_task_dict(r) for r in rows]

    def list_schedulable_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM tasks
                WHERE status IN (?, ?)
                ORDER BY created_at ASC
                """,
                (
                    TaskStatus.QUEUED.value,
                    TaskStatus.RATE_LIMITED.value,
                ),
            ).fetchall()
            return [self._row_to_task_dict(r) for r in rows]

    def reconcile_interrupted_tasks(self) -> list[str]:
        """Fail tasks that can no longer progress: interrupted by a restart, or left waiting on a dependency."""
        interrupted_ids: list[str] = []
        now = utc_now_iso()
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, status FROM tasks WHERE status IN (?, ?, ?)",
                (TaskStatus.PREPARING.value, TaskStatus.RUNNING.value, LEGACY_WAITING_DEPENDENCIES),
            ).fetchall()
            for r in rows:
                tid = str(r["task_id"])
                interrupted_ids.append(tid)
                if r["status"] == LEGACY_WAITING_DEPENDENCIES:
                    code = "DEPENDENCIES_REMOVED"
                    message = "Task dependencies are no longer supported; retry once its prerequisites are done."
                    activity = "Stopped waiting on dependencies"
                    event = "Marked failed: task dependencies are no longer supported."
                else:
                    code = "DISPATCHER_RESTARTED"
                    message = "Overtone restarted while task was in progress; inspect worktree and retry if needed."
                    activity = "Interrupted by restart"
                    event = "Marked failed after Overtone restart recovery."
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, error_code = ?, error_message = ?, latest_activity = ?, finished_at = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (TaskStatus.FAILED.value, code, message, activity, now, now, tid),
                )
                self._conn.execute(
                    """
                    INSERT INTO telemetry_events (task_id, event_type, message, created_at)
                    VALUES (?, 'error', ?, ?)
                    """,
                    (tid, event, now),
                )
            self._conn.commit()
        return interrupted_ids

    def get_usage_summary(self) -> dict[str, Any]:
        with self._lock:
            by_model_rows = self._conn.execute(
                """
                SELECT
                    provider,
                    model_used,
                    auth_method,
                    billing_mode,
                    COUNT(*) AS runs,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(thinking_tokens), 0) AS thinking_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(estimated_api_equivalent_usd), 0.0) AS estimated_api_equivalent_usd,
                    COALESCE(SUM(actual_api_payg_usd), 0.0) AS actual_api_payg_usd,
                    COALESCE(SUM(duration_ms), 0) AS duration_ms,
                    COALESCE(SUM(num_turns), 0) AS num_turns
                FROM usage_ledger
                GROUP BY provider, model_used, auth_method, billing_mode
                ORDER BY total_tokens DESC
                """
            ).fetchall()

            status_rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status"
            ).fetchall()

            limit_rows = self._conn.execute(
                """
                SELECT task_id, model_requested, provider, status, rate_limit_reset_at, error_message, updated_at
                FROM tasks
                WHERE status IN (?, ?)
                ORDER BY updated_at DESC
                LIMIT 10
                """,
                (TaskStatus.RATE_LIMITED.value, TaskStatus.USAGE_LIMIT_STOPPED.value),
            ).fetchall()

        return {
            "by_model": [dict(r) for r in by_model_rows],
            "task_counts_by_status": {str(r["status"]): int(r["cnt"]) for r in status_rows},
            "recent_usage_limit_events": [dict(r) for r in limit_rows],
        }

    def get_period_tokens(self) -> dict[str, dict[str, Any]]:
        """Compute today / this week / this month canonical token totals & estimated API cost."""
        now = datetime.now(timezone.utc)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()

        result: dict[str, dict[str, Any]] = {}
        with self._lock:
            for label, since in (("today", today_start), ("week", week_start), ("month", month_start), ("all_time", "1970-01-01T00:00:00+00:00")):
                row = self._conn.execute(
                    """
                    SELECT
                        COUNT(*) AS runs,
                        COALESCE(SUM(input_tokens), 0) AS input_tokens,
                        COALESCE(SUM(output_tokens), 0) AS output_tokens,
                        COALESCE(SUM(thinking_tokens), 0) AS thinking_tokens,
                        COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                        COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens,
                        COALESCE(SUM(total_tokens), 0) AS total_tokens,
                        COALESCE(SUM(estimated_api_equivalent_usd), 0.0) AS estimated_api_equivalent_usd,
                        COALESCE(SUM(actual_api_payg_usd), 0.0) AS actual_api_payg_usd
                    FROM usage_ledger
                    WHERE recorded_at >= ?
                    """,
                    (since,),
                ).fetchone()
                result[label] = dict(row) if row else {}
        return result

    def query_usage_analytics(
        self,
        *,
        group_by: str = "model",
        since: str | None = None,
        project: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        auth_method: str | None = None,
    ) -> list[dict[str, Any]]:
        """Flexible multi-axis analytics over canonical deduplicated `usage_ledger`."""
        group_exprs = {
            "model": "model_used",
            "provider": "provider",
            "project": "project_name",
            "task": "COALESCE(external_task_id, task_id)",
            "agent": "task_id",
            "auth_method": "auth_method",
            "day": "substr(recorded_at, 1, 10)",
            "week": "strftime('%Y-W%W', recorded_at)",
            "month": "substr(recorded_at, 1, 7)",
        }
        expr = group_exprs.get(group_by, "model_used")

        clauses: list[str] = []
        params: list[Any] = []
        if since:
            clauses.append("recorded_at >= ?")
            params.append(since)
        if project:
            clauses.append("(project_name = ? OR external_project_id = ?)")
            params.extend([project, project])
        if model:
            clauses.append("model_used = ?")
            params.append(model)
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        if auth_method:
            clauses.append("auth_method = ?")
            params.append(auth_method)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT
                {expr} AS dimension,
                COUNT(*) AS runs,
                COALESCE(SUM(input_tokens), 0) AS input_tokens,
                COALESCE(SUM(output_tokens), 0) AS output_tokens,
                COALESCE(SUM(thinking_tokens), 0) AS thinking_tokens,
                COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens,
                COALESCE(SUM(estimated_api_equivalent_usd), 0.0) AS estimated_api_equivalent_usd,
                COALESCE(SUM(actual_api_payg_usd), 0.0) AS actual_api_payg_usd,
                COALESCE(SUM(duration_ms), 0) AS duration_ms,
                COALESCE(SUM(human_effort_minutes), 0.0) AS human_effort_minutes
            FROM usage_ledger
            {where}
            GROUP BY {expr}
            ORDER BY total_tokens DESC, dimension ASC
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def export_usage_ledger_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT u.*, t.title, t.parent_agent_id, t.branch_name
                FROM usage_ledger u
                LEFT JOIN tasks t ON u.task_id = t.task_id
                ORDER BY u.recorded_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_orchestration_graph(
        self,
        limit: int = 100,
        *,
        scope: str = "all",
        projects: list[str] | None = None,
        q: str | None = None,
        orchestrator_limit: int | None = None,
        orchestrator_offset: int = 0,
    ) -> dict[str, Any]:
        """Build the parent-child tree for Orchestration View.

        Filters select tasks and their follow_up chains; pagination slices whole orchestrators
        (live first, then latest activity). `limit` (newest N tasks) is the legacy window and only
        applies when `orchestrator_limit` is omitted.
        """
        if scope not in ORCHESTRATION_SCOPES:
            raise ValueError(f"INVALID_REQUEST: scope must be one of {', '.join(ORCHESTRATION_SCOPES)}.")
        if orchestrator_limit is not None and orchestrator_limit < 1:
            raise ValueError("INVALID_REQUEST: orchestrator_limit must be a positive integer.")
        if orchestrator_offset < 0:
            raise ValueError("INVALID_REQUEST: orchestrator_offset must not be negative.")
        needle = (q or "").strip().casefold()
        wanted = {p for p in projects or () if p}
        # Every task is grouped on each request, so read only the spec fields that are needed.
        purpose = "json_extract(t.spec_json, '$.purpose')" if needle else "NULL"
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT t.task_id, t.parent_task_id, t.parent_agent_id, t.project_name, t.title, t.status,
                       t.model_requested, t.model_used, t.branch_name, t.latest_activity, t.error_code,
                       t.rate_limit_reset_at, t.created_at, t.updated_at,
                       json_extract(t.spec_json, '$.orchestrator_branch') AS orchestrator_branch,
                       json_extract(t.spec_json, '$.orchestrator_session_id') AS orchestrator_session_id,
                       {purpose} AS purpose,
                       COALESCE(u.total_tokens, 0) AS total_tokens
                FROM tasks t
                LEFT JOIN usage_ledger u ON t.task_id = u.task_id
                ORDER BY t.created_at DESC
                LIMIT ?
                """,
                (limit if orchestrator_limit is None else -1,),
            ).fetchall()
            available_projects = [
                r["project_name"]
                for r in self._conn.execute(
                    "SELECT DISTINCT project_name FROM tasks WHERE project_name != '' ORDER BY project_name"
                ).fetchall()
            ]

        tasks = [dict(r) for r in rows]
        for t in tasks:
            t["spec"] = {key: t[key] for key in ("orchestrator_branch", "orchestrator_session_id")}
        by_id = {t["task_id"]: t for t in tasks}

        # A follow-up belongs to the orchestrator of the oldest ancestor in view.
        groups: dict[str, list[dict[str, Any]]] = {}
        roots: dict[str, dict[str, Any]] = {}
        owner: dict[str, str] = {}
        linked: dict[str, list[str]] = {}
        for t in tasks:
            root = t
            seen = {t["task_id"]}
            while (up := root.get("parent_task_id")) in by_id and up not in seen:
                seen.add(up)
                root = by_id[up]
            key = _orchestrator_node_id(root)
            roots[key] = root
            owner[t["task_id"]] = key
            groups.setdefault(key, []).append(t)
            if (parent := t["parent_task_id"]) in by_id:
                linked.setdefault(parent, []).append(t["task_id"])
                linked.setdefault(t["task_id"], []).append(parent)

        active = {s.value for s in ACTIVE_STATUSES}
        recent_since = datetime.now(timezone.utc) - timedelta(hours=24)
        matched: list[tuple[dict[str, Any], set[str]]] = []

        for key in sorted(groups):
            members = groups[key]
            root = roots[key]
            agent_id = root.get("parent_agent_id") or "neon"
            # Newest first. A follow-up filed under another orchestrator does not lend it a branch.
            branches = list(
                dict.fromkeys(
                    branch
                    for t in sorted(members, key=lambda t: t["created_at"], reverse=True)
                    if (branch := t["spec"]["orchestrator_branch"]) and _orchestrator_node_id(t) == key
                )
            )
            member_projects = {t["project_name"] for t in members}
            statuses = [t["status"] for t in members]
            node = {
                "id": key,
                "kind": "orchestrator",
                "label": agent_id if agent_id == "neon" else key.removeprefix("orch:"),
                "status": _aggregate_status(statuses),
                # The model behind a caller-supplied custom ID is unknown.
                "model": "gemini-4-neon" if root["spec"]["orchestrator_branch"] or agent_id == "neon" else "",
                "project": member_projects.pop() if len(member_projects) == 1 else "",
                "branch_name": branches[0] if branches else None,
                "branches": branches,
                "session_id": root["spec"]["orchestrator_session_id"],
                "agent_count": len(members),
                "running_count": sum(s in ("running", "preparing") for s in statuses),
                "last_activity_at": max(t["updated_at"] for t in members),
                "lifecycle": "live" if active.intersection(statuses) else "ended",
            }
            if (
                scope == "live_recent"
                and node["lifecycle"] != "live"
                and datetime.fromisoformat(node["last_activity_at"]) < recent_since
            ):
                continue

            orchestrator_matches = not needle or _contains(
                needle, node["label"], node["project"], node["session_id"], *branches
            )
            visible = {
                t["task_id"]
                for t in members
                if (not wanted or t["project_name"] in wanted)
                and (scope != "active" or t["status"] in active)
                and (
                    orchestrator_matches
                    or _contains(
                        needle,
                        t["project_name"],
                        t["title"],
                        t["purpose"],
                        t["model_requested"],
                        t["model_used"],
                        t["task_id"],
                    )
                )
            }
            # Keep whole follow_up chains; a chain never spans two orchestrators.
            queue = list(visible)
            while queue:
                for other in linked.get(queue.pop(), ()):
                    if other not in visible:
                        visible.add(other)
                        queue.append(other)
            if visible:
                matched.append((node, visible))

        matched.sort(key=lambda m: m[0]["last_activity_at"], reverse=True)
        matched.sort(key=lambda m: m[0]["lifecycle"] != "live")
        end = None if orchestrator_limit is None else orchestrator_offset + orchestrator_limit
        page = matched[orchestrator_offset:end]

        nodes: list[dict[str, Any]] = [node for node, _ in page]
        edges: list[dict[str, str]] = []
        shown = set().union(*(visible for _, visible in page))
        for t in tasks:
            tid = t["task_id"]
            if tid not in shown:
                continue
            nodes.append(
                {
                    "id": tid,
                    "kind": "agent",
                    "label": t["title"] or tid,
                    "task_id": tid,
                    "status": t["status"],
                    "model": t["model_used"] or t["model_requested"],
                    "project": t["project_name"],
                    "branch_name": t["branch_name"],
                    "total_tokens": t["total_tokens"],
                    "latest_activity": t["latest_activity"],
                    "error_code": t["error_code"],
                    "rate_limit_reset_at": t["rate_limit_reset_at"],
                }
            )
            parent_tid = t["parent_task_id"]
            if parent_tid in by_id:
                edges.append({"source": parent_tid, "target": tid, "relation": "follow_up"})
            else:
                edges.append({"source": owner[tid], "target": tid, "relation": "delegated"})

        return {
            "nodes": nodes,
            "edges": edges,
            "total_orchestrators": len(matched),
            "shown_orchestrators": len(page),
            "has_more": orchestrator_offset + len(page) < len(matched),
            "available_projects": available_projects,
        }

    def count_active_tasks(self) -> int:
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        with self._lock:
            row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM tasks WHERE status IN ({placeholders})",
                tuple(s.value for s in ACTIVE_STATUSES),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def list_task_workspaces(self) -> list[dict[str, Any]]:
        """Every task's status and workspace fields, for storage cleanup (deliberately unlimited)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT task_id, status, repo_path, base_ref, worktree_path, branch_name,
                       finished_at, updated_at, spec_json
                FROM tasks
                """
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["reuse_worktree_from"] = json.loads(item.pop("spec_json")).get("reuse_worktree_from")
            items.append(item)
        return items

    # ---------- interactive artifacts ----------

    def _artifact_files_dir(self, artifact_id: str) -> Path:
        if not _ARTIFACT_ID_RE.fullmatch(artifact_id):
            raise ValueError(f"ARTIFACT_NOT_FOUND: invalid artifact_id {artifact_id!r}")
        return self.db_path.parent / "artifacts" / artifact_id / "files"

    def artifact_dir(self, artifact_id: str) -> Path:
        """Directory holding everything saved on disk for one artifact."""
        return self._artifact_files_dir(artifact_id).parent

    def list_artifact_cleanup_rows(self) -> list[dict[str, Any]]:
        """All artifacts (unlimited) as {artifact_id, updated_at, responded}."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT artifact_id, updated_at, verdict IS NOT NULL AS responded FROM ({_ARTIFACT_SELECT})"
                " ORDER BY created_at, artifact_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_artifact(self, artifact_id: str) -> int:
        """Remove an artifact, its responses, and its files. Returns the bytes freed on disk."""
        directory = self.artifact_dir(artifact_id)
        with self._lock:
            if not self._conn.execute("SELECT 1 FROM artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone():
                raise ValueError(f"ARTIFACT_NOT_FOUND: {artifact_id}")
            for table in ("artifact_responses", "artifact_files", "artifacts"):
                self._conn.execute(f"DELETE FROM {table} WHERE artifact_id = ?", (artifact_id,))
            self._conn.commit()
            if directory.is_symlink():
                directory.unlink()  # Never delete through a link.
                return 0
            freed = sum(p.lstat().st_size for p in directory.rglob("*") if p.is_symlink() or not p.is_dir())
            if directory.exists():
                shutil.rmtree(directory)
        return freed

    def create_artifact(
        self,
        *,
        title: str,
        content: str,
        format: str = "markdown",
        project_name: str = "",
        task_id: str | None = None,
        summary: str = "",
        requires_response: bool = False,
        interactive: bool = False,
        terminal_id: str | None = None,
    ) -> dict[str, Any]:
        for label, value in (("title", title), ("content", content)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"INVALID_ARTIFACT: '{label}' must be a non-empty string.")
        for label, value in (("project_name", project_name), ("summary", summary), ("task_id", task_id or ""),
                             ("terminal_id", terminal_id or "")):
            if not isinstance(value, str):
                raise ValueError(f"INVALID_ARTIFACT: '{label}' must be a string.")
        if format not in ARTIFACT_FORMATS:
            raise ValueError(f"INVALID_ARTIFACT: 'format' must be one of {', '.join(ARTIFACT_FORMATS)}.")
        if not isinstance(requires_response, bool):
            raise ValueError("INVALID_ARTIFACT: 'requires_response' must be a boolean.")
        if not isinstance(interactive, bool):
            raise ValueError("INVALID_ARTIFACT: 'interactive' must be a boolean.")
        if len(content) > MAX_ARTIFACT_CONTENT_CHARS:
            raise ValueError(f"ARTIFACT_TOO_LARGE: content exceeds {MAX_ARTIFACT_CONTENT_CHARS} characters.")
        now = utc_now_iso()
        artifact_id = f"art-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO artifacts (artifact_id, title, project_name, task_id, format, summary,
                                       content, requires_response, interactive, terminal_id,
                                       created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    redact_secrets(title.strip())[:300],
                    project_name.strip()[:200],
                    task_id or None,
                    format,
                    redact_secrets(summary)[:2000],
                    redact_secrets(content),
                    int(requires_response),
                    int(interactive),
                    (terminal_id or "").strip()[:200] or None,
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_artifact(artifact_id)

    def _row_to_artifact_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["requires_response"] = bool(d["requires_response"])
        d["interactive"] = bool(d["interactive"])
        verdict = d.pop("verdict")
        d["status"] = verdict or ("pending" if d["requires_response"] else "info")
        return d

    def get_artifact(self, artifact_id: str) -> dict[str, Any]:
        """Artifact with content and all responses; attachments carry their absolute `local_path`."""
        with self._lock:
            row = self._conn.execute(f"{_ARTIFACT_SELECT} WHERE a.artifact_id = ?", (artifact_id,)).fetchone()
            if row is None:
                raise ValueError(f"ARTIFACT_NOT_FOUND: {artifact_id}")
            responses = self._conn.execute(
                "SELECT * FROM artifact_responses WHERE artifact_id = ? ORDER BY rowid", (artifact_id,)
            ).fetchall()
            uploads = self._conn.execute(
                "SELECT * FROM artifact_files WHERE artifact_id = ? ORDER BY rowid", (artifact_id,)
            ).fetchall()
        artifact = self._row_to_artifact_dict(row)
        files_dir = self._artifact_files_dir(artifact_id)
        artifact["responses"] = []
        for r in responses:
            item = dict(r)
            item["attachments"] = [
                {**a, "local_path": str(files_dir / a["filename"])} for a in json.loads(item.pop("attachments_json"))
            ]
            payload_json = item.pop("payload_json")
            item["payload"] = None if payload_json is None else json.loads(payload_json)
            artifact["responses"].append(item)
        artifact["files"] = []
        for r in uploads:
            upload = dict(r)
            del upload["artifact_id"]
            upload["local_path"] = str(files_dir / upload["filename"])
            artifact["files"].append(upload)
        return artifact

    def list_artifacts(
        self,
        *,
        project: str | None = None,
        pending_only: bool = False,
        limit: int = 100,
        terminal_id: str | None = None,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        """Newest first, without content."""
        where: list[str] = []
        params: list[Any] = []
        if not include_archived:
            where.append("archived_at IS NULL")
        if project:
            where.append("project_name = ?")
            params.append(project)
        if terminal_id:
            where.append("terminal_id = ?")
            params.append(terminal_id)
        if pending_only:
            where.append("requires_response = 1 AND verdict IS NULL")
        sql = f"SELECT * FROM ({_ARTIFACT_SELECT})"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, artifact_id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        items = [self._row_to_artifact_dict(r) for r in rows]
        for item in items:
            del item["content"]
        return items

    def set_artifact_archived(self, artifact_id: str, archived: bool) -> dict[str, Any]:
        """Archive (hide from default lists) or restore an artifact. Repeating a state changes nothing."""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                "UPDATE artifacts SET archived_at = ?, updated_at = ? "
                "WHERE artifact_id = ? AND (archived_at IS NOT NULL) != ?",
                (now if archived else None, now, artifact_id, bool(archived)),
            )
            self._conn.commit()
        return self.get_artifact(artifact_id)

    def add_artifact_response(
        self,
        artifact_id: str,
        *,
        decision: str | None = None,
        comment: str = "",
        attachments: list[tuple[str, str, bytes]] | None = None,
        payload: Any = None,
    ) -> str:
        """Store one response; `attachments` are (original_name, content_type, data). Returns response_id."""
        files = attachments or []
        # None means "no payload"; a payload without a decision is a plain submission.
        payload_json = None if payload is None else _encode_payload(payload)
        if decision is None and payload_json is not None:
            decision = "submitted"
        if decision not in ARTIFACT_DECISIONS:
            raise ValueError(f"INVALID_RESPONSE: 'decision' must be one of {', '.join(ARTIFACT_DECISIONS)}.")
        if not isinstance(comment, str) or len(comment) > MAX_ARTIFACT_COMMENT_CHARS:
            raise ValueError(f"INVALID_RESPONSE: 'comment' must be a string of at most {MAX_ARTIFACT_COMMENT_CHARS} characters.")
        if decision == "comment" and not comment.strip() and not files and payload_json is None:
            raise ValueError("INVALID_RESPONSE: a 'comment' response needs text or an attachment.")
        if decision == "submitted" and not comment.strip() and not files and payload_json is None:
            raise ValueError("INVALID_RESPONSE: a 'submitted' response needs a payload, text or an attachment.")
        if len(files) > MAX_ATTACHMENTS_PER_RESPONSE:
            raise ValueError(f"ATTACHMENT_TOO_LARGE: at most {MAX_ATTACHMENTS_PER_RESPONSE} attachments.")
        if any(len(data) > MAX_ATTACHMENT_BYTES for _, _, data in files):
            raise ValueError(f"ATTACHMENT_TOO_LARGE: each file must be at most {MAX_ATTACHMENT_BYTES} bytes.")
        if sum(len(data) for _, _, data in files) > MAX_ATTACHMENTS_TOTAL_BYTES:
            raise ValueError(f"ATTACHMENT_TOO_LARGE: attachments exceed {MAX_ATTACHMENTS_TOTAL_BYTES} bytes in total.")
        self.get_artifact(artifact_id)

        response_id = f"res-{uuid.uuid4().hex[:12]}"
        files_dir = self._artifact_files_dir(artifact_id)
        now = utc_now_iso()
        saved: list[dict[str, Any]] = []
        try:
            for index, (name, content_type, data) in enumerate(files):
                filename = f"{response_id}-{index}-{_safe_filename(name)}"
                files_dir.mkdir(parents=True, exist_ok=True)
                (files_dir / filename).write_bytes(data)
                saved.append(
                    {
                        "filename": filename,
                        "original_name": str(name)[:300],
                        "content_type": str(content_type)[:100],
                        "size": len(data),
                    }
                )
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO artifact_responses
                        (response_id, artifact_id, decision, comment, attachments_json, created_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (response_id, artifact_id, decision, redact_secrets(comment), json.dumps(saved), now, payload_json),
                )
                self._conn.execute("UPDATE artifacts SET updated_at = ? WHERE artifact_id = ?", (now, artifact_id))
                self._conn.commit()
        except Exception:
            for partial in files_dir.glob(f"{response_id}-*"):
                partial.unlink(missing_ok=True)
            raise
        return response_id

    def save_artifact_file(self, artifact_id: str, name: str, content_type: str, data: bytes) -> dict[str, Any]:
        """Store one standalone file for an artifact and return its record."""
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"ATTACHMENT_TOO_LARGE: each file must be at most {MAX_ATTACHMENT_BYTES} bytes.")
        self.get_artifact(artifact_id)
        files_dir = self._artifact_files_dir(artifact_id)
        file_id = f"file-{uuid.uuid4().hex[:12]}"
        record = {
            "file_id": file_id,
            "filename": f"{file_id}-{_safe_filename(name)}",
            "original_name": str(name)[:300],
            "content_type": str(content_type)[:100],
            "size_bytes": len(data),
        }
        path = files_dir / record["filename"]
        with self._lock:
            usage = self._conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS total FROM artifact_files WHERE artifact_id = ?",
                (artifact_id,),
            ).fetchone()
            if usage["n"] >= MAX_FILES_PER_ARTIFACT or usage["total"] + len(data) > MAX_ARTIFACT_FILES_TOTAL_BYTES:
                raise ValueError("ATTACHMENT_TOO_LARGE: this artifact has reached its file upload quota.")
            try:
                files_dir.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                self._conn.execute(
                    """
                    INSERT INTO artifact_files
                        (file_id, artifact_id, filename, original_name, content_type, size_bytes, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (file_id, artifact_id, record["filename"], record["original_name"],
                     record["content_type"], record["size_bytes"], utc_now_iso()),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                path.unlink(missing_ok=True)
                raise
        return {**record, "local_path": str(path)}

    def resolve_artifact_file(self, artifact_id: str, filename: str) -> Path:
        """Path of a saved file; only names recorded for this artifact are served."""
        artifact = self.get_artifact(artifact_id)
        records = [a for response in artifact["responses"] for a in response["attachments"]] + artifact["files"]
        for record in records:
            if record["filename"] == filename:
                path = Path(record["local_path"])
                root = self._artifact_files_dir(artifact_id).resolve()
                if path.is_file() and path.resolve().is_relative_to(root):
                    return path
        raise ValueError(f"ARTIFACT_FILE_NOT_FOUND: {filename}")

    def _row_to_task_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["spec"] = json.loads(d.pop("spec_json"))
        result_raw = d.pop("result_json")
        d["result"] = json.loads(result_raw) if result_raw else None
        return d

    def _row_to_event_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["is_cumulative"] = bool(d.get("is_cumulative"))
        raw_det = d.pop("details_json", None)
        d["details"] = json.loads(raw_det) if raw_det else None
        return d
