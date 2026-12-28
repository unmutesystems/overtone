"""Strict tests for billing control, subscription-only auth, stream-json telemetry, and secret redaction."""

from __future__ import annotations

from pathlib import Path

import pytest

from overtone.adapters.claude_code import extract_first_json_object
from overtone.dispatcher import AgentDispatcher
from overtone.models import TaskStatus
from overtone.security import redact_secrets
from overtone.telemetry import parse_rate_limit_reset_at
from tests.conftest import make_test_config, running, wait_for_statuses, write_fake_claude


async def test_disabled_paid_models_blocked_by_default(dispatcher: AgentDispatcher, sample_git_repo: Path) -> None:
    async with running(dispatcher):
        for model in ("deepseek-reasoner", "claude-api-sonnet"):
            with pytest.raises(ValueError, match="MODEL_DISABLED"):
                await dispatcher.submit_task(
                    purpose="Try paid", repo_path=str(sample_git_repo), model=model, use_worktree=False
                )


async def test_claude_stream_json_events_and_zero_double_counting(
    tmp_path: Path, sample_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-SHOULDBESTRIPPED123456")
    ndjson = [
        {"type": "system", "subtype": "init", "session_id": "sess-1", "model": "claude-sonnet-5-6"},
        {
            "type": "assistant",
            "message": {
                "id": "msg_1",
                "model": "claude-sonnet-5-6",
                "content": [
                    {"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "pytest -q"}},
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 40,
                    "cache_read_input_tokens": 500,
                    "cache_creation_input_tokens": 50,
                    "output_tokens_details": {"thinking_tokens": 12},
                },
            },
        },
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "2 passed", "is_error": False}]
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "msg_2",
                "model": "claude-sonnet-5-6",
                "content": [{"type": "text", "text": "Fixed and verified."}],
                "usage": {
                    "input_tokens": 150,
                    "output_tokens": 60,
                    "cache_read_input_tokens": 700,
                    "cache_creation_input_tokens": 0,
                    "output_tokens_details": {"thinking_tokens": 18},
                },
            },
        },
        {
            "type": "result",
            "is_error": False,
            "session_id": "sess-1",
            "duration_ms": 1450,
            "num_turns": 2,
            "result": (
                "All done.\n<<<DELIVERABLE_JSON>>>\n"
                '{"summary": "Stream parsed cleanly", "test_results": [{"command": "pytest -q", "status": "passed"}], "concerns": []}\n'
                "<<<END_DELIVERABLE_JSON>>>"
            ),
            "usage": {
                "input_tokens": 250,
                "output_tokens": 100,
                "cache_read_input_tokens": 1200,
                "cache_creation_input_tokens": 50,
                "output_tokens_details": {"thinking_tokens": 30},
            },
            "modelUsage": {"claude-sonnet-5-6": {"inputTokens": 250, "outputTokens": 100, "thinkingTokens": 30}},
        },
    ]
    fake_bin = write_fake_claude(tmp_path / "claude", ndjson)
    cfg = make_test_config(tmp_path / "state", claude_binary=str(fake_bin), use_mock_models=False)
    async with running(AgentDispatcher(cfg)) as dispatcher:
        sub = await dispatcher.submit_task(
            purpose="Stream JSON test",
            repo_path=str(sample_git_repo),
            model="claude-sonnet-5-6",
            use_worktree=False,
        )
        tid = sub["task_id"]
        st = await wait_for_statuses(dispatcher, [tid])
        assert st[tid]["status"] == TaskStatus.COMPLETED.value

        detail = dispatcher.get_task_status(tid)
        # Verify per-turn progression captured 2 separate non-cumulative turns
        assert len(detail["token_progression"]) == 2
        assert detail["token_progression"][0]["input_tokens"] == 100
        assert detail["token_progression"][1]["input_tokens"] == 150
        # Verify tool call & bash command captured passively
        assert any(e["tool_name"] == "Bash" and e["command"] == "pytest -q" for e in detail["tool_calls"])

        # Verify canonical usage_ledger did NOT double-count per-turn + final cumulative!
        rows = dispatcher.store.query_usage_analytics(group_by="model")
        assert len(rows) == 1
        assert rows[0]["input_tokens"] == 250
        assert rows[0]["output_tokens"] == 100
        assert rows[0]["thinking_tokens"] == 30
        assert rows[0]["cache_read_tokens"] == 1200
        assert rows[0]["cache_creation_tokens"] == 50
        assert rows[0]["total_tokens"] == 250 + 100 + 1200 + 50
        assert rows[0]["actual_api_payg_usd"] == 0.0
        assert rows[0]["estimated_api_equivalent_usd"] > 0.0


async def test_stream_json_rate_limit_transitions_to_rate_limited_without_retry(
    tmp_path: Path, sample_git_repo: Path
) -> None:
    error = "You've hit your session limit · resets 2099-05-01T10:00:00Z"
    fake_bin = write_fake_claude(
        tmp_path / "claude", [{"type": "result", "is_error": True, "errors": [error]}], exit_code=1
    )
    cfg = make_test_config(tmp_path / "state", claude_binary=str(fake_bin), use_mock_models=False)
    async with running(AgentDispatcher(cfg)) as dispatcher:
        sub = await dispatcher.submit_task(
            purpose="Rate limit check",
            repo_path=str(sample_git_repo),
            model="claude-sonnet-5-6",
            max_retries=5,
            use_worktree=False,
        )
        tid = sub["task_id"]
        st = await wait_for_statuses(dispatcher, [tid], stop_states={TaskStatus.RATE_LIMITED})
        assert st[tid]["retry_count"] == 0
        assert st[tid]["rate_limit_reset_at"] == "2099-05-01T10:00:00+00:00"


def test_secret_redaction_and_reset_time_parsing() -> None:
    raw = "ANTHROPIC_API_KEY=sk-ant-api03-abcdef1234567890 Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    cleaned = redact_secrets(raw)
    assert "sk-ant-" not in cleaned
    assert "eyJhbGciOi" not in cleaned
    assert extract_first_json_object('{"loggedIn": true}\nB ') == {"loggedIn": True}
    assert parse_rate_limit_reset_at("resets 2099-01-01T12:00:00Z") == "2099-01-01T12:00:00+00:00"
    assert parse_rate_limit_reset_at("no timestamp here") is None
