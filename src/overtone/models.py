"""Structured Task Specification, Result, Telemetry Event, and Usage domain models."""

from __future__ import annotations

import enum
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# Status strings of the removed task dependency feature, possibly still present in the database.
LEGACY_DEPENDENCY_FAILED = "dependency_failed"
LEGACY_WAITING_DEPENDENCIES = "waiting_dependencies"


class TaskStatus(str, enum.Enum):
    QUEUED = "queued"
    PREPARING = "preparing"
    RUNNING = "running"
    RATE_LIMITED = "rate_limited"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    USAGE_LIMIT_STOPPED = "usage_limit_stopped"
    AUTH_REJECTED = "auth_rejected"
    BILLING_REJECTED = "billing_rejected"

    @classmethod
    def _missing_(cls, value: object) -> "TaskStatus | None":
        # Rows written by earlier versions still parse.
        return cls.FAILED if value in (LEGACY_DEPENDENCY_FAILED, LEGACY_WAITING_DEPENDENCIES) else None


TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        TaskStatus.TIMEOUT,
        TaskStatus.USAGE_LIMIT_STOPPED,
        TaskStatus.AUTH_REJECTED,
        TaskStatus.BILLING_REJECTED,
    }
)

ACTIVE_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.QUEUED,
        TaskStatus.PREPARING,
        TaskStatus.RUNNING,
        TaskStatus.RATE_LIMITED,
    }
)

NON_RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "USAGE_LIMIT_REACHED",
        "AUTH_REJECTED",
        "BILLING_POLICY_VIOLATION",
        "MODEL_DISABLED",
        "MODEL_UNKNOWN",
        "CANCELLED",
        "INVALID_SPEC",
        "WORKTREE_ERROR",
    }
)


@dataclass
class TaskSpec:
    """Structured task specification exchanged between Neon and coding subagents."""

    task_id: str
    purpose: str
    background: str
    scope: list[str]
    prohibitions: list[str]
    acceptance_criteria: list[str]
    test_requirements: list[str]
    expected_deliverables: list[str]
    model: str
    repo_path: str
    title: str = ""
    project_name: str = ""
    base_ref: str = "HEAD"
    read_only: bool = False
    use_worktree: bool = True
    effort: str | None = None
    timeout_seconds: int = 1800
    max_retries: int = 1
    parent_agent_id: str = "neon"
    # Set only when parent_agent_id was generated: '{project}#{session}', or '{project}@{branch}' without a session.
    orchestrator_branch: str | None = None
    orchestrator_session_id: str | None = None
    external_project_id: str | None = None
    external_task_id: str | None = None
    human_effort_minutes: float | None = None
    # Opt-in: let the subagent use the user's external MCP servers (never Overtone itself).
    allow_mcp: bool = False
    # Opt-in: let the subagent run the remote operations (push, PR, release, deploy) the task explicitly asks for.
    allow_remote: bool = False
    parent_task_id: str | None = None
    reuse_worktree_from: str | None = None
    extra_instructions: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskSpec":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)

    def to_markdown(self) -> str:
        def _bullets(items: list[str], empty_label: str = "なし") -> str:
            if not items:
                return f"- {empty_label}"
            return "\n".join(f"- {item}" for item in items)

        lines = [
            f"# Task Specification: {self.task_id}",
            "",
            f"- **タスクID**: `{self.task_id}`",
            f"- **タイトル**: {self.title or self.purpose[:80]}",
            f"- **プロジェクト**: `{self.project_name or self.repo_path}`",
            f"- **親エージェント**: `{self.parent_agent_id}`",
            f"- **使用モデル**: `{self.model}`",
            f"- **対象リポジトリ**: `{self.repo_path}` (base: `{self.base_ref}`)",
            f"- **実行モード**: `{'read_only' if self.read_only else 'implementation'}` / worktree=`{self.use_worktree}`",
            f"- **作成日時 (UTC)**: `{self.created_at}`",
        ]
        if self.allow_mcp:
            lines.append("- **外部MCPサーバー**: 利用可")
        if self.allow_remote:
            lines.append("- **リモート操作**: この仕様に明示されたもののみ許可（push・PR 作成・リリース・デプロイ等）")
        if self.external_project_id:
            lines.append(f"- **外部プロジェクトID**: `{self.external_project_id}`")
        if self.external_task_id:
            lines.append(f"- **外部タスクID**: `{self.external_task_id}`")
        if self.parent_task_id:
            lines.append(f"- **親タスクID**: `{self.parent_task_id}`")

        lines.extend(
            [
                "",
                "## 目的",
                self.purpose,
                "",
                "## 背景・コンテキスト",
                self.background or "特記事項なし",
                "",
                "## 実装範囲",
                _bullets(self.scope),
                "",
                "## 変更禁止事項",
                _bullets(self.prohibitions),
                "",
                "## 受入条件",
                _bullets(self.acceptance_criteria),
                "",
                "## テスト要件",
                _bullets(self.test_requirements),
                "",
                "## 期待する成果物",
                _bullets(self.expected_deliverables),
            ]
        )

        if self.extra_instructions:
            lines.extend(["", "## 追加指示", _bullets(self.extra_instructions)])

        return "\n".join(lines) + "\n"


@dataclass
class UsageInfo:
    """Canonical deduplicated token and cost telemetry for one task execution."""

    provider: str = ""
    model_used: str = ""
    auth_method: str = ""
    billing_mode: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    total_tokens: int = 0
    estimated_api_equivalent_usd: float | None = None
    actual_api_payg_usd: float | None = None
    reported_cost_usd: float | None = None
    duration_ms: int | None = None
    num_turns: int | None = None
    session_id: str | None = None
    is_cumulative_final: bool = True
    raw_usage: dict[str, Any] = field(default_factory=dict)

    def recompute_total(self) -> int:
        # Note: thinking_tokens is typically counted inside output_tokens on Anthropic API,
        # so total_tokens = input + output + cache_read + cache_creation (never double-adding thinking).
        self.total_tokens = (
            (self.input_tokens or 0)
            + (self.output_tokens or 0)
            + (self.cache_read_tokens or 0)
            + (self.cache_creation_tokens or 0)
        )
        return self.total_tokens

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UsageInfo":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class TelemetryEvent:
    """Normalized passive telemetry event emitted during agent execution."""

    task_id: str
    event_type: str  # agent_started | model_call | tool_use | tool_result | assistant_message | token_usage | rate_limit | error | agent_finished | status_change
    message: str
    provider: str = ""
    model: str = ""
    tool_name: str | None = None
    command: str | None = None
    is_cumulative: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    thinking_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    details: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TaskResult:
    """Common structured deliverable returned by every coding agent adapter."""

    task_id: str
    status: str
    model_requested: str
    model_used: str = ""
    provider: str = ""
    auth_method: str = ""
    billing_mode: str = ""
    project_name: str = ""
    external_project_id: str | None = None
    external_task_id: str | None = None
    summary: str = ""
    changed_files: list[dict[str, str]] = field(default_factory=list)
    commits: list[dict[str, str]] = field(default_factory=list)
    test_results: list[dict[str, Any]] = field(default_factory=list)
    concerns: list[str] = field(default_factory=list)
    worktree_path: str | None = None
    branch_name: str | None = None
    base_commit: str | None = None
    head_commit: str | None = None
    uncommitted_files: list[str] = field(default_factory=list)
    usage: UsageInfo = field(default_factory=UsageInfo)
    error_code: str | None = None
    error_message: str | None = None
    rate_limit_reset_at: str | None = None
    retry_count: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    duration_seconds: float | None = None
    artifacts: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskResult":
        copied = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        usage_raw = copied.get("usage")
        if isinstance(usage_raw, dict):
            copied["usage"] = UsageInfo.from_dict(usage_raw)
        return cls(**copied)

    def to_markdown(self) -> str:
        lines = [
            f"# Task Result: {self.task_id}",
            "",
            f"- **ステータス**: `{self.status}`",
            f"- **プロジェクト**: `{self.project_name or '-'}`",
            f"- **要求モデル / 実行モデル**: `{self.model_requested}` / `{self.model_used or '-'}`",
            f"- **プロバイダ / 認証 / 課金方式**: `{self.provider or '-'}` / `{self.auth_method or '-'}` / `{self.billing_mode or '-'}`",
            f"- **ブランチ**: `{self.branch_name or '-'}`",
            f"- **Worktree**: `{self.worktree_path or '-'}`",
            f"- **コミット範囲**: `{self.base_commit or '-'}` -> `{self.head_commit or '-'}`",
            f"- **実行時間**: `{self.duration_seconds:.2f}s`" if self.duration_seconds is not None else "- **実行時間**: `-`",
        ]
        if self.external_project_id:
            lines.append(f"- **外部プロジェクトID**: `{self.external_project_id}`")
        if self.external_task_id:
            lines.append(f"- **外部タスクID**: `{self.external_task_id}`")
        if self.rate_limit_reset_at:
            lines.append(f"- **利用制限リセット予定**: `{self.rate_limit_reset_at}`")
        if self.error_code or self.error_message:
            lines.append(f"- **エラー**: `{self.error_code or 'ERROR'}` - {self.error_message or ''}")

        lines.extend(["", "## サマリー", self.summary or "（サマリーなし）"])

        lines.append("")
        lines.append("## 変更ファイル")
        if self.changed_files:
            for item in self.changed_files:
                lines.append(f"- `{item.get('status', '?')}` `{item.get('path', '')}`")
        else:
            lines.append("- なし")

        lines.append("")
        lines.append("## コミット")
        if self.commits:
            for c in self.commits:
                lines.append(f"- `{c.get('sha', '')[:10]}` {c.get('subject', '')}")
        else:
            lines.append("- なし")

        lines.append("")
        lines.append("## テスト結果")
        if self.test_results:
            for t in self.test_results:
                name = t.get("command") or t.get("name") or "test"
                passed = t.get("status") or ("passed" if t.get("passed") else "failed")
                detail = t.get("details") or t.get("output") or ""
                lines.append(f"- `{name}`: **{passed}** {detail}".strip())
        else:
            lines.append("- 記録なし")

        lines.append("")
        lines.append("## 懸念事項・リスク")
        if self.concerns:
            for concern in self.concerns:
                lines.append(f"- {concern}")
        else:
            lines.append("- なし")

        return "\n".join(lines) + "\n"
