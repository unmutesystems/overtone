"""Passive 3-provider quota collection and unified provider auth status."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from overtone.adapters.base import AuthCheckResult
from overtone.adapters.claude_code import ClaudeCodeAdapter
from overtone.dispatcher import AgentDispatcher
from overtone.storage import DispatcherStore
from overtone.telemetry import (
    CodexQuotaCollector,
    ProviderAccountCollector,
    build_provider_quota,
    find_claude_quota_in_logs,
    parse_agy_login_status,
    parse_claude_auth_status,
    parse_claude_stream_json_line,
    parse_codex_app_server_rate_limits,
    read_codex_account,
)
from tests.conftest import make_mock_registry, make_spec, make_test_config, write_fake_claude

NOW = datetime.now(timezone.utc).replace(microsecond=0)
FUTURE = int((NOW + timedelta(days=3)).timestamp())


def _claude_line(utilization: float = 0.38, *, written_at: str | None = None, **info) -> str:
    payload = {
        "status": "allowed",
        "resetsAt": FUTURE,
        "rateLimitType": "seven_day",
        "unifiedWindows": {"seven_day": {"utilization": utilization, "resetsAt": FUTURE, "status": "allowed"}},
        **info,
    }
    obj = {"type": "rate_limit_event", "rate_limit_info": payload}
    if written_at:
        obj["written_at"] = written_at
    return json.dumps(obj, separators=(",", ":"))


def _snapshot(line: str) -> dict:
    events, result = parse_claude_stream_json_line("t1", line, default_model="m")
    assert result is None and events[0].event_type == "quota_snapshot"
    return events[0].details["quota"]


def _buckets(quota: dict) -> dict:
    return {b["id"]: b for g in quota["groups"] for b in g["buckets"]}


def _write_log(tasks_dir: Path, task: str, *lines: str, mtime: float | None = None) -> None:
    path = tasks_dir / task / "execution.log"
    path.parent.mkdir(parents=True)
    path.write_text("=== STDOUT ===\n" + "\n".join(lines) + "\n", encoding="utf-8")
    if mtime:
        os.utime(path, (mtime, mtime))


def _write_session(path: Path, timestamp: str, rate_limits: dict | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": rate_limits}}
    path.write_text(json.dumps(line) + "\n", encoding="utf-8")


def test_claude_rate_limit_event_parsing():
    bucket = _buckets(_snapshot(_claude_line()))["claude-seven_day"]
    assert bucket["remaining_fraction"] == 0.62
    assert bucket["window"] == "7d"
    assert bucket["reset_time"] == datetime.fromtimestamp(FUTURE, timezone.utc).isoformat()

    over = _snapshot(
        _claude_line(unifiedWindows={"five_hour": {"utilization": 1.4, "resetsAt": "2099-01-01T00:00:00Z"}})
    )
    assert _buckets(over)["claude-five_hour"]["remaining_fraction"] == 0.0
    assert _buckets(over)["claude-five_hour"]["reset_time"] == "2099-01-01T00:00:00+00:00"
    # Top-level rateLimitType not listed in unifiedWindows is still reported.
    assert _buckets(over)["claude-seven_day"]["remaining_fraction"] is None

    rejected = _snapshot(_claude_line(unifiedWindows=None, status="rejected", rateLimitType="five_hour"))
    assert _buckets(rejected)["claude-five_hour"]["remaining_fraction"] == 0.0


def test_persistence_merges_windows_and_ignores_older_observations(tmp_path: Path):
    db = tmp_path / "d.db"
    # A database created before provider_quotas existed.
    sqlite3.connect(db).close()
    store = DispatcherStore(db)
    five = {"five_hour": {"utilization": 0.5, "resetsAt": FUTURE}}
    store.save_provider_quota(
        "claude",
        _snapshot(_claude_line(written_at="2026-01-02T00:00:00Z", unifiedWindows=five, rateLimitType="five_hour")),
    )
    store.save_provider_quota("claude", _snapshot(_claude_line(0.2, written_at="2026-01-03T00:00:00Z")))
    store.save_provider_quota("claude", _snapshot(_claude_line(0.9, written_at="2026-01-01T00:00:00Z")))
    store.close()

    reopened = DispatcherStore(db)
    buckets = _buckets(reopened.get_provider_quota("claude"))
    assert buckets["claude-seven_day"]["remaining_fraction"] == 0.8
    assert buckets["claude-five_hour"]["remaining_fraction"] == 0.5
    reopened.close()


def test_execution_log_seeding_picks_latest_event(tmp_path: Path):
    tasks = tmp_path / "tasks"
    _write_log(tasks, "old", _claude_line(0.1, written_at="2026-01-01T00:00:00Z"), mtime=1_700_000_000)
    # Quoted inside another message: not a real event.
    _write_log(
        tasks,
        "new",
        _claude_line(0.3, written_at="2026-02-01T00:00:00Z"),
        json.dumps({"type": "user", "text": _claude_line(0.99, written_at="2026-03-01T00:00:00Z")}),
        "{broken rate_limit_event",
    )
    found = find_claude_quota_in_logs(tasks)
    assert _buckets(found)["claude-seven_day"]["remaining_fraction"] == 0.7
    assert found["source"] == "claude_execution_log"
    assert find_claude_quota_in_logs(tmp_path / "missing") is None


async def test_codex_session_rate_limits(tmp_path: Path):
    sessions = tmp_path / "sessions"
    window = {"used_percent": 3.0, "window_minutes": 10080, "resets_at": FUTURE}
    _write_session(
        sessions / "2026/01/01/a.jsonl",
        "2026-01-01T00:00:00Z",
        {"primary": {**window, "used_percent": 50}, "secondary": None},
    )
    _write_session(
        sessions / "2026/01/02/b.jsonl",
        "2026-01-02T00:00:00Z",
        {"primary": window, "secondary": {"used_percent": 25, "window_minutes": 300}, "plan_type": "pro"},
    )
    _write_session(sessions / "2026/01/03/no-limits.jsonl", "2026-01-03T00:00:00Z", None)

    quota = build_provider_quota("codex", await CodexQuotaCollector(sessions).collect())
    assert quota["plan_type"] == "pro" and quota["available"]
    primary, secondary = quota["groups"][0]["buckets"]
    assert (primary["window"], primary["remaining_fraction"]) == ("7d", 0.97)
    assert (secondary["window"], secondary["remaining_fraction"]) == ("5h", 0.75)

    # After the window resets, the old percentage is no longer reported.
    later = build_provider_quota(
        "codex", await CodexQuotaCollector(sessions).collect(), now=NOW + timedelta(days=4)
    )
    assert later["groups"][0]["buckets"][0]["remaining_fraction"] is None
    assert await CodexQuotaCollector(tmp_path / "none").collect() is None


async def test_codex_app_server_live_quota_and_fallback(tmp_path: Path, monkeypatch):
    sessions = tmp_path / "sessions"
    _write_session(
        sessions / "2026/01/01/old.jsonl",
        "2026-01-01T00:00:00Z",
        {"primary": {"used_percent": 50.0, "window_minutes": 10080, "resets_at": FUTURE}, "plan_type": "pro"},
    )

    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys
if sys.argv[1:] != ["app-server"]:
    sys.exit(2)
if os.environ.get("OPENAI_API_KEY"):
    sys.exit(3)
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({{"id": msg["id"], "result": {{"userAgent": "fake"}}}}), flush=True)
    elif method == "account/rateLimits/read":
        # Interleave a server notification before the response to verify skipping.
        print(json.dumps({{"method": "account/rateLimits/updated", "params": {{}}}}), flush=True)
        print(json.dumps({{
            "id": msg["id"],
            "result": {{
                "rateLimits": {{
                    "limitId": "codex",
                    "limitName": None,
                    "primary": {{"usedPercent": 2, "windowDurationMins": 10080, "resetsAt": {FUTURE}}},
                    "secondary": {{"usedPercent": 15, "windowDurationMins": 300, "resetsAt": {FUTURE}}},
                    "planType": "pro",
                }},
                "rateLimitsByLimitId": {{
                    "codex": {{
                        "limitId": "codex",
                        "limitName": None,
                        "primary": {{"usedPercent": 2, "windowDurationMins": 10080, "resetsAt": {FUTURE}}},
                        "planType": "pro",
                    }},
                    "codex-spark": {{
                        "limitId": "codex-spark",
                        "limitName": "Spark",
                        "primary": {{"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": {FUTURE}}},
                        "planType": "pro",
                    }},
                }},
            }},
        }}), flush=True)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-be-stripped")

    collector = CodexQuotaCollector(sessions, binary=str(fake_codex))
    snapshot = await collector.collect()
    assert snapshot is not None
    assert snapshot["source"] == "codex_app_server"
    assert snapshot["plan_type"] == "pro"
    assert [g["name"] for g in snapshot["groups"]] == ["Codex subscription", "Spark"]
    buckets = _buckets(snapshot)
    assert buckets["codex-primary"]["remaining_fraction"] == 0.98
    assert buckets["codex-primary"]["window"] == "7d"
    assert buckets["codex-secondary"]["remaining_fraction"] == 0.85
    assert buckets["codex-secondary"]["window"] == "5h"
    assert buckets["codex-spark-primary"]["remaining_fraction"] == 0.9

    # Failing app-server falls back cleanly to the local session JSONL log.
    broken_codex = tmp_path / "broken-codex"
    broken_codex.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    broken_codex.chmod(0o755)
    fallback = await CodexQuotaCollector(sessions, binary=str(broken_codex)).collect()
    assert fallback is not None
    assert fallback["source"] == "codex_session_log"
    assert _buckets(fallback)["codex-primary"]["remaining_fraction"] == 0.5

    # Unusable payloads return None cleanly.
    assert parse_codex_app_server_rate_limits({}, observed_at=NOW.isoformat()) is None


class _FakeAdapter:
    def __init__(self, name: str, ok: bool) -> None:
        self.provider_name = name
        self.ok = ok

    async def verify_auth(self, model):
        return AuthCheckResult(
            ok=self.ok,
            provider=self.provider_name,
            auth_method="fake",
            billing_mode="subscription",
            reason=f"{self.provider_name} status",
        )


def _dispatcher(tmp_path: Path) -> AgentDispatcher:
    cfg = make_test_config(tmp_path / "state", use_mock_models=False)
    sonnet = cfg.models["claude-sonnet-5-6"]
    cfg.models["codex"] = type(sonnet)(
        name="codex", provider="codex_cli", model_id="c", canonical_model_id="c", role="impl"
    )
    registry, _ = make_mock_registry(cfg)
    registry.register(_FakeAdapter("claude_code", True))
    registry.register(_FakeAdapter("codex_cli", False))
    dispatcher = AgentDispatcher(cfg, registry=registry)
    dispatcher.codex_collector = CodexQuotaCollector(tmp_path / "sessions")
    # Never touch the real CLIs or ~/.codex of the host.
    dispatcher.account_collector = ProviderAccountCollector(
        collect_agy=False, claude_binary=None, codex_auth_path=tmp_path / "auth.json"
    )
    return dispatcher


async def test_overview_and_cost_expose_provider_quotas_and_auth(tmp_path: Path):
    dispatcher = _dispatcher(tmp_path)
    _write_log(dispatcher.config.tasks_dir, "past", _claude_line())

    overview = await dispatcher.get_overview()
    auth = overview["provider_auth"]
    assert set(auth) == set(overview["provider_quotas"]) == {"antigravity", "claude", "codex"}
    assert auth["claude"]["ok"] and not auth["codex"]["ok"]
    assert auth["antigravity"]["auth_method"] == "disabled"
    assert overview["claude_subscription_auth"]["ok"]
    assert "antigravity_orchestrator_usage" in overview
    assert [w["message"] for w in overview["warnings"] if w["code"] == "AUTH_REJECTED"] == ["codex_cli status"]
    assert _buckets(overview["provider_quotas"]["claude"])["claude-seven_day"]["remaining_fraction"] == 0.62
    assert overview["provider_quotas"]["codex"]["available"] is False
    assert overview["provider_quotas"]["codex"]["reason"]

    unchecked = await dispatcher.get_overview(include_live_auth=False)
    assert unchecked["provider_auth"] is None
    assert unchecked["provider_quotas"]["claude"]["available"]

    limits = (await dispatcher.get_cost_analytics())["plan_limits_and_resets"]
    assert limits["providers"]["claude"]["available"]
    assert limits["claude_plan_quota"]["status"] == "observed"
    assert "antigravity" in limits and "claude_recent_limit_events" in limits
    dispatcher.store.close()


async def test_antigravity_quota_and_auth_from_agy_usage(tmp_path: Path):
    dispatcher = _dispatcher(tmp_path)
    groups = [{"name": "Gemini Models", "buckets": [{"id": "g", "name": "n", "window": "5h", "remaining_fraction": 0.5}]}]

    async def _usage():
        return {"available": True, "groups": groups, "collected_at": NOW.isoformat()}

    dispatcher._collect_agy_usage = _usage
    overview = await dispatcher.get_overview()
    assert overview["provider_auth"]["antigravity"]["ok"]
    assert overview["provider_quotas"]["antigravity"]["groups"] == groups
    dispatcher.store.close()


async def test_live_quota_event_is_persisted_without_task_telemetry(tmp_path: Path):
    dispatcher = _dispatcher(tmp_path)
    events, _ = parse_claude_stream_json_line("no-such-task", _claude_line(), default_model="m")
    await dispatcher._emit_event(events[0])
    assert dispatcher.store.get_provider_quota("claude")
    assert dispatcher.store.get_events("no-such-task") == []
    dispatcher.store.close()


def _jwt(claims: dict) -> str:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part(claims)}.fake-signature"


def _write_codex_auth(path: Path, claims: dict) -> list[str]:
    tokens = {"id_token": _jwt(claims), "access_token": "fake-access-value", "refresh_token": "fake-refresh-value"}
    path.write_text(json.dumps({"tokens": tokens}), encoding="utf-8")
    return [*tokens.values(), "fake-signature"]


def _fake_cli(path: Path, expected_args: str, output: str) -> str:
    path.write_text(f"#!/bin/sh\n[ \"$*\" = '{expected_args}' ] || exit 1\ncat <<'OUT'\n{output}\nOUT\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def test_account_parsing(tmp_path: Path):
    assert parse_agy_login_status("Signed in as a@example.com (Google OAuth).\n") == "a@example.com"
    assert parse_agy_login_status("Signed in as some-account.\r\n") == "some-account"
    assert parse_agy_login_status("Not signed in.") is None
    assert parse_claude_auth_status('{"loggedIn": true, "email": "c@example.com"}') == "c@example.com"
    assert parse_claude_auth_status('{"loggedIn": false, "email": "c@example.com"}') is None
    assert parse_claude_auth_status("not json") is None

    path = tmp_path / "auth.json"
    assert read_codex_account(path) is None
    # The last case is a token smuggled into a claim: not an account label.
    for claims, account in (
        ({"email": "x@example.com", "name": "X User"}, "x@example.com"),
        ({"name": "X User"}, "X User"),
        ({"email": _jwt({})}, None),
    ):
        _write_codex_auth(path, claims)
        assert read_codex_account(path) == account
    for broken in ("{", "[]", '{"tokens": null}', '{"tokens": {"id_token": "no-dots"}}', '{"tokens": {"id_token": "a.!.c"}}'):
        path.write_text(broken, encoding="utf-8")
        assert read_codex_account(path) is None


def _fake_account_clis(tmp_path: Path, monkeypatch) -> tuple[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    agy = _fake_cli(bin_dir / "agy", "login --status", "Signed in as a@example.com (Google OAuth).")
    claude = _fake_cli(bin_dir / "claude", "auth status", '{"loggedIn": true, "email": "c@example.com"}')
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return agy, claude


ACCOUNTS = {"antigravity": "a@example.com", "claude": "c@example.com", "codex": "x@example.com"}


async def test_account_collector_runs_status_commands_and_caches(tmp_path: Path, monkeypatch):
    agy, claude = _fake_account_clis(tmp_path, monkeypatch)
    auth_path = tmp_path / "auth.json"
    _write_codex_auth(auth_path, {"email": "x@example.com"})

    collector = ProviderAccountCollector(claude_binary=claude, codex_auth_path=auth_path)
    assert await collector.collect() == ACCOUNTS

    Path(agy).unlink()
    auth_path.unlink()
    assert await collector.collect() == ACCOUNTS

    # An email from an auth check that already ran is used without calling the CLI.
    reused = ProviderAccountCollector(collect_agy=False, claude_binary=None, codex_auth_path=auth_path)
    assert (await reused.collect(claude_email="known@example.com"))["claude"] == "known@example.com"


async def test_overview_and_cost_expose_accounts_without_tokens(tmp_path: Path, monkeypatch):
    _, claude = _fake_account_clis(tmp_path, monkeypatch)
    secrets = _write_codex_auth(tmp_path / "auth.json", {"email": "x@example.com"})

    dispatcher = _dispatcher(tmp_path)
    dispatcher.account_collector = ProviderAccountCollector(
        claude_binary=claude, codex_auth_path=tmp_path / "auth.json"
    )

    overview = await dispatcher.get_overview()
    cost = await dispatcher.get_cost_analytics()
    for providers in (
        overview["provider_quotas"],
        overview["provider_auth"],
        cost["plan_limits_and_resets"]["providers"],
    ):
        assert {name: entry["account"] for name, entry in providers.items()} == ACCOUNTS
    dumped = json.dumps([overview, cost])
    assert not any(secret in dumped for secret in secrets)
    dispatcher.store.close()


def test_provider_quotas_migrate_to_account_key(tmp_path: Path):
    db = tmp_path / "d.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE provider_quotas (provider TEXT PRIMARY KEY, snapshot_json TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    legacy = _snapshot(_claude_line(0.2))
    conn.execute("INSERT INTO provider_quotas VALUES ('claude', ?, '2026-01-01')", (json.dumps(legacy),))
    conn.commit()
    conn.close()

    store = DispatcherStore(db)
    assert store.get_provider_quota("claude") == legacy
    # Whose data it was is unknown, so no named account gets it.
    assert store.get_provider_quota("claude", account="b@example.com") is None
    assert store.has_provider_quota("claude") and not store.has_provider_quota("codex")
    store.save_provider_quota("claude", _snapshot(_claude_line(0.7)), account="b@example.com")
    store.close()

    reopened = DispatcherStore(db)
    remaining = lambda account: _buckets(reopened.get_provider_quota("claude", account=account))[
        "claude-seven_day"
    ]["remaining_fraction"]
    assert (remaining(""), remaining("b@example.com")) == (0.8, 0.3)
    schema = lambda s: [tuple(r) for r in s._conn.execute("PRAGMA table_info(provider_quotas)")]
    new = DispatcherStore(tmp_path / "new.db")
    assert schema(reopened) == schema(new)
    assert [r[1] for r in schema(new) if r[5]] == ["provider", "account"]
    new.close()
    reopened.close()


def test_codex_snapshots_are_replaced_not_merged(tmp_path: Path):
    store = DispatcherStore(tmp_path / "d.db")
    groups = [{"name": n, "buckets": [{"id": n, "remaining_fraction": 0.5}]} for n in ("Codex", "Spark")]
    newer = {"groups": groups, "collected_at": "2026-01-02T00:00:00Z"}
    store.save_provider_quota("codex", newer)
    store.save_provider_quota("codex", {"groups": groups[:1], "collected_at": "2026-01-01T00:00:00Z"})
    assert store.get_provider_quota("codex") == newer
    store.close()


def _login_claude(tmp_path: Path, email: str) -> str:
    return _fake_cli(tmp_path / "claude", "auth status", json.dumps({"loggedIn": True, "email": email}))


async def _claude_event(dispatcher: AgentDispatcher, utilization: float, account: str | None) -> None:
    events, _ = parse_claude_stream_json_line("t", _claude_line(utilization), default_model="m")
    if account:
        events[0].details["account"] = account
    await dispatcher._emit_event(events[0])


async def _claude_view(dispatcher: AgentDispatcher, *, refresh: bool = False) -> tuple:
    """(account, remaining, burndown points) of Claude, after checking that every endpoint agrees."""
    usage = await dispatcher.get_usage(refresh=refresh)
    overview = await dispatcher.get_overview()
    limits = (await dispatcher.get_cost_analytics())["plan_limits_and_resets"]
    quotas = [usage["provider_quotas"]["claude"], overview["provider_quotas"]["claude"], limits["providers"]["claude"]]
    assert quotas[0] == quotas[1] == quotas[2]
    quota = quotas[0]
    assert (limits["claude_plan_quota"]["status"] == "observed") == quota["available"]
    series = [s for s in (await dispatcher.get_quota_history())["series"] if s["provider"] == "claude"]
    if not quota["available"]:
        assert quota["account"] in quota["reason"] and series == []
        return quota["account"], None, []
    remaining = _buckets(quota)["claude-seven_day"]["remaining_fraction"]
    assert [s["current_remaining"] for s in series] == [remaining]
    return quota["account"], remaining, [p["remaining_fraction"] for p in series[0]["points"]]


async def test_switching_claude_accounts_switches_quota_and_burndown(tmp_path: Path):
    a, b = "a@example.com", "b@example.com"
    dispatcher = _dispatcher(tmp_path)
    dispatcher.account_collector.claude_binary = _login_claude(tmp_path, a)
    past = (NOW - timedelta(hours=2)).isoformat()
    _write_log(dispatcher.config.tasks_dir, "past", _claude_line(0.1, written_at=past))
    # The first account ever seen is seeded from the logs.
    assert await _claude_view(dispatcher) == (a, 0.9, [0.9])
    await _claude_event(dispatcher, 0.4, None)  # no account in the event: the current login
    assert await _claude_view(dispatcher) == (a, 0.6, [0.9, 0.6])

    _login_claude(tmp_path, b)
    assert await _claude_view(dispatcher, refresh=True) == (b, None, [])
    # A task started before the switch still reports the quota of its own account.
    await _claude_event(dispatcher, 0.5, a)
    assert await _claude_view(dispatcher) == (b, None, [])
    dispatcher.store.close()

    # Neither does a restart seed the new account from the old account's logs.
    dispatcher = _dispatcher(tmp_path)
    dispatcher.account_collector.claude_binary = str(tmp_path / "claude")
    assert await _claude_view(dispatcher) == (b, None, [])
    await _claude_event(dispatcher, 0.05, b)
    assert await _claude_view(dispatcher) == (b, 0.95, [0.95])

    _login_claude(tmp_path, a)
    assert await _claude_view(dispatcher, refresh=True) == (a, 0.5, [0.9, 0.6, 0.5])
    dispatcher.store.close()


async def test_data_of_older_versions_is_not_shown_for_a_known_account(tmp_path: Path):
    dispatcher = _dispatcher(tmp_path)
    _write_log(dispatcher.config.tasks_dir, "past", _claude_line(0.1))
    dispatcher.store.save_provider_quota("claude", _snapshot(_claude_line(0.2)))
    dispatcher.account_collector.claude_binary = _login_claude(tmp_path, "b@example.com")
    assert await _claude_view(dispatcher) == ("b@example.com", None, [])
    assert dispatcher.store.get_quota_history() == {}
    dispatcher.store.close()


async def test_claude_adapter_tags_quota_events_with_the_login(tmp_path: Path):
    line = json.loads(_claude_line())
    fake = write_fake_claude(tmp_path / "claude", [line, {"type": "result", "result": "ok"}])
    fake.write_text(fake.read_text().replace("'loggedIn': True", "'loggedIn': True, 'email': 'b@example.com'"))
    cfg = make_test_config(tmp_path / "state", claude_binary=str(fake), use_mock_models=False)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    events = []

    async def on_event(event):
        events.append(event)

    await ClaudeCodeAdapter(cfg).execute(
        spec=make_spec(tmp_path, use_worktree=False),
        model=cfg.models["claude-sonnet-5-6"],
        workdir=tmp_path,
        task_dir=task_dir,
        cancel_event=asyncio.Event(),
        on_event=on_event,
    )
    assert [e.details["account"] for e in events if e.event_type == "quota_snapshot"] == ["b@example.com"]
