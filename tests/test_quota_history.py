"""Passive quota history: recording, seeding, the API and the background sampler."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from overtone.config import TelemetryConfig, load_config
from overtone.dispatcher import AgentDispatcher
from overtone.storage import DispatcherStore
from overtone.telemetry import (
    CodexQuotaCollector,
    ProviderAccountCollector,
    classify_quota_window,
    collect_claude_quota_history_in_logs,
    parse_claude_stream_json_line,
)
from tests.conftest import asgi_client, make_dispatcher, running

NOW = datetime.now(timezone.utc).replace(microsecond=0)
RESET = NOW + timedelta(days=3)


def _at(**ago) -> str:
    return (NOW - timedelta(**ago)).isoformat()


def _snap(observed_at: str, remaining: float | None, reset: datetime | None = RESET, **bucket) -> dict:
    values = {"id": "b", "name": "Weekly", "window": "weekly", "remaining_fraction": remaining}
    values["reset_time"] = reset.isoformat() if reset else None
    return {"collected_at": observed_at, "groups": [{"name": "G", "buckets": [{**values, **bucket}]}]}


def _points(store: DispatcherStore, provider: str = "p", bucket: str = "b") -> list[float]:
    return [p["remaining_fraction"] for p in store.get_quota_history().get((provider, bucket), [])]


@pytest.fixture
def store(tmp_path: Path) -> DispatcherStore:
    return DispatcherStore(tmp_path / "d.db")


def test_recording_is_deduplicated_and_throttled(store: DispatcherStore):
    record = lambda *a, **k: store.record_quota_history("p", _snap(*a, **k))
    assert record(_at(hours=3), None) == 0
    assert record(_at(hours=3), 0.9) == 1
    assert record(_at(hours=3), 0.5) == 0  # same observation time
    assert record(_at(hours=2, minutes=50), 0.9) == 0  # unchanged
    assert record(_at(hours=2, minutes=49), 0.8999) == 0  # below the threshold
    assert record(_at(hours=2, minutes=48), 0.899) == 1
    assert record(_at(hours=2, minutes=47), 0.899, RESET + timedelta(seconds=1)) == 0  # reset time jitter
    assert record(_at(hours=2, minutes=46), 0.899, RESET + timedelta(days=7)) == 1
    assert record(_at(hours=2), 0.899, RESET + timedelta(days=7)) == 1  # heartbeat
    # A late historical point is compared with the point just before it.
    assert record(_at(hours=5), 0.95) == 1
    assert record(_at(hours=5), 0.95) == 0
    assert record(_at(hours=4, minutes=50), 0.95) == 0
    assert _points(store) == [0.95, 0.9, 0.899, 0.899, 0.899]


def test_rows_older_than_retention_are_pruned_at_most_hourly(store: DispatcherStore):
    count = lambda: store._conn.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0]
    store.record_quota_history("p", _snap(_at(days=20), 0.9), retention_days=30)
    assert store.record_quota_history("p", _snap(_at(days=15), 0.8)) == 0  # already expired
    store.record_quota_history("p", _snap(_at(days=1), 0.7))
    assert count() == 2  # pruned less than an hour ago
    store._quota_history_pruned_at -= 3601
    store.record_quota_history("p", _snap(_at(hours=1), 0.6))
    assert count() == 2 and _points(store) == [0.7, 0.6]


@pytest.mark.parametrize(
    ("window", "bucket_id", "expected"),
    [
        ("weekly", "gemini-weekly", ("7d", 604800)),
        ("7d", "codex-primary", ("7d", 604800)),
        ("Fable (7d)", "claude-scope-x", ("7d", 604800)),
        ("", "claude-seven_day", ("7d", 604800)),
        ("5h", "3p-5h", ("5h", 18000)),
        ("", "claude-five_hour", ("5h", 18000)),
        ("30d", "codex-primary", ("other", None)),
    ],
)
def test_window_classification(window: str, bucket_id: str, expected: tuple):
    assert classify_quota_window(window, bucket_id) == expected


def _claude_line(utilization: float, written_at: str) -> str:
    resets = int(RESET.timestamp())
    info = {"rateLimitType": "seven_day", "unifiedWindows": {"seven_day": {"utilization": utilization, "resetsAt": resets}}}
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": info, "written_at": written_at})


def _write_log(tasks_dir: Path, task: str, *lines: str) -> None:
    path = tasks_dir / task / "execution.log"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_session(sessions: Path, name: str, *observations: tuple[str, float]) -> None:
    lines = [
        {
            "timestamp": timestamp,
            "payload": {
                "rate_limits": {
                    "primary": {"used_percent": used, "window_minutes": 10080, "resets_at": int(RESET.timestamp())}
                }
            },
        }
        for timestamp, used in observations
    ]
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / name).write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def _dispatcher(tmp_path: Path) -> AgentDispatcher:
    disp = make_dispatcher(tmp_path / "state")[0]
    disp.codex_collector = CodexQuotaCollector(tmp_path / "sessions")
    disp.account_collector = ProviderAccountCollector(
        collect_agy=False, claude_binary=None, codex_auth_path=tmp_path / "auth.json"
    )
    return disp


def test_history_collectors(tmp_path: Path):
    _write_log(tmp_path / "tasks", "a", _claude_line(0.2, _at(hours=2)), "{broken rate_limit_event")
    _write_log(tmp_path / "tasks", "b", _claude_line(0.1, _at(hours=3)), _claude_line(0.5, _at(days=15)))
    claude = collect_claude_quota_history_in_logs(tmp_path / "tasks")
    assert [s["collected_at"] for s in claude] == [_at(hours=3), _at(hours=2)]

    _write_session(tmp_path / "sessions", "a.jsonl", (_at(days=15), 1), (_at(hours=3), 10), (_at(hours=2), 20))
    codex = CodexQuotaCollector(tmp_path / "sessions").collect_history()
    assert [s["collected_at"] for s in codex] == [_at(hours=3), _at(hours=2)]


async def test_api_seeds_history_and_returns_current_window(tmp_path: Path):
    disp = _dispatcher(tmp_path)
    _write_log(disp.config.tasks_dir, "a", _claude_line(0.1, _at(hours=3)), _claude_line(0.3, _at(hours=1)))
    _write_session(tmp_path / "sessions", "a.jsonl", (_at(days=5), 5), (_at(hours=3), 10), (_at(hours=2), 20))
    soon = NOW + timedelta(hours=1)

    async def usage():
        bucket = {"id": "gemini-5h", "name": "Five Hour", "window": "5h", "remaining_fraction": 0.4}
        groups = [{"name": "Gemini Models", "buckets": [{**bucket, "reset_time": soon.isoformat()}]}]
        return {"available": True, "groups": groups, "collected_at": NOW.isoformat()}

    disp._collect_agy_usage = usage
    # A previous window of the same bucket is not part of the current chart.
    old = _snap(_at(hours=6), 0.01, NOW - timedelta(hours=4, minutes=30), id="gemini-5h", window="5h")
    disp.store.record_quota_history("antigravity", old)

    async with asgi_client(disp) as client:
        response = await client.get("/api/analytics/quota-history")
    assert response.status_code == 200
    body = response.json()
    assert body["sample_interval_seconds"] == 0 and body["generated_at"]
    series = {s["bucket_id"]: s for s in body["series"]}
    assert set(series) == {"gemini-5h", "claude-seven_day", "codex-primary"}

    claude = series["claude-seven_day"]
    assert (claude["provider"], claude["label"], claude["group_name"]) == ("claude", "Claude", "Claude subscription")
    assert (claude["window_kind"], claude["window_seconds"]) == ("7d", 604800)
    assert claude["reset_time"] == RESET.isoformat()
    assert claude["window_start"] == (RESET - timedelta(days=7)).isoformat()
    assert claude["current_remaining"] == 0.7
    assert claude["points"] == [
        {"observed_at": _at(hours=3), "remaining_fraction": 0.9},
        {"observed_at": _at(hours=1), "remaining_fraction": 0.7},
    ]
    # The point from 5 days ago precedes the start of the window (4 days ago).
    assert [p["remaining_fraction"] for p in series["codex-primary"]["points"]] == [0.9, 0.8]
    assert _points(disp.store, "codex", "codex-primary") == [0.95, 0.9, 0.8]
    assert [p["remaining_fraction"] for p in series["gemini-5h"]["points"]] == [0.4]
    assert series["gemini-5h"]["window_start"] == (soon - timedelta(hours=5)).isoformat()


async def test_live_claude_event_is_recorded_after_seeding(tmp_path: Path):
    disp = _dispatcher(tmp_path)
    _write_log(disp.config.tasks_dir, "a", _claude_line(0.1, _at(hours=3)))
    events, _ = parse_claude_stream_json_line("t", _claude_line(0.3, _at(hours=1)), default_model="m")
    await disp._emit_event(events[0])
    assert _points(disp.store, "claude", "claude-seven_day") == [0.9, 0.7]


def test_interval_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert TelemetryConfig().quota_sample_interval_seconds == 1800
    path = tmp_path / "config.yaml"
    path.write_text("telemetry:\n  quota_sample_interval_seconds: 0\n", encoding="utf-8")
    monkeypatch.setenv("OVERTONE_STATE_DIR", str(tmp_path / "state"))
    assert load_config(path).telemetry.quota_sample_interval_seconds == 0


async def test_sampler_is_disabled_by_zero_interval(tmp_path: Path):
    async with running(_dispatcher(tmp_path)) as disp:
        assert disp._quota_sampler_task is None


async def test_sampler_records_and_stops_cleanly(tmp_path: Path):
    disp = _dispatcher(tmp_path)
    object.__setattr__(disp.config.telemetry, "quota_sample_interval_seconds", 0.01)
    _write_session(tmp_path / "sessions", "a.jsonl", (_at(hours=1), 10))
    sampled = asyncio.Event()
    sample = disp._sample_quota_history

    async def tracked():
        await sample()
        sampled.set()

    disp._sample_quota_history = tracked
    await disp.start()
    task = disp._quota_sampler_task
    async with asyncio.timeout(5):
        await sampled.wait()
    assert _points(disp.store, "codex", "codex-primary") == [0.9]
    await disp.stop()
    assert task.done() and disp._quota_sampler_task is None
