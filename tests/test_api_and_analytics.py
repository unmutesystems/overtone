"""HTTP API and GUI endpoints, usage analytics accuracy, strict cost separation, and CSV/JSON export."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from overtone.adapters.base import AuthCheckResult
from overtone.adapters.mock import MockBehavior
from overtone.config import BillingPolicy, ModelConfig
from overtone.dispatcher import AgentDispatcher
from overtone.storage import DispatcherStore, ModelOverride
from tests.conftest import (
    asgi_client, make_dispatcher, make_mock_registry, make_test_config, running, serve, wait_for_statuses,
)


async def test_http_api_endpoints_and_gui_controls(tmp_path: Path, sample_git_repo: Path) -> None:
    behavior = MockBehavior(
        write_file_rel="hello.py",
        write_file_content="print('hello overtone')\n",
        commit_changes=True,
        summary="Added hello.py",
    )
    dispatcher, _ = make_dispatcher(tmp_path / "state", behaviors={"api-t1": behavior})
    async with running(dispatcher):
        async with asgi_client(dispatcher) as client:
            assert (await client.get("/api/health")).json()["ok"] is True
            assert (await client.get("/icon.svg")).status_code == 200

            # Submit task via HTTP API
            r_sub = await client.post(
                "/api/tasks",
                json={
                    "task_id": "api-t1",
                    "purpose": "Add hello.py",
                    "repo_path": str(sample_git_repo),
                    "model": "claude-sonnet-5-6",
                    "use_worktree": True,
                },
            )
            assert r_sub.status_code == 201
            await wait_for_statuses(dispatcher, ["api-t1"])

            # Overview & Agents
            ov = (await client.get("/api/overview?check_auth=false")).json()
            assert ov["agents"]["completed"] == 1
            assert ov["telemetry_policy"]["passive_only"] is True
            assert ov["telemetry_policy"]["ai_summary_enabled"] is False

            agents = (await client.get("/api/agents?project=repo-alpha")).json()
            assert agents["count"] == 1

            # Detail + Diff + Logs
            detail = (await client.get("/api/agents/api-t1")).json()
            assert detail["result"]["summary"] == "Added hello.py"
            diff = (await client.get("/api/agents/api-t1/diff")).json()
            assert diff["available"] is True
            assert "hello.py" in diff["diff"]
            logs = (await client.get("/api/agents/api-t1/logs")).json()
            assert logs["available"] is True

            # Usage & Cost Analytics + Exports
            ua = (await client.get("/api/analytics/usage?group_by=project")).json()
            assert ua["rows"][0]["dimension"] == "repo-alpha"
            csv_resp = await client.get("/api/analytics/usage/export?format=csv")
            assert csv_resp.status_code == 200
            assert "api-t1" in csv_resp.text
            json_resp = await client.get("/api/analytics/usage/export?format=json")
            assert json_resp.json()["count"] == 1

            cost = (await client.get("/api/analytics/cost")).json()
            assert cost["actual_extra_billing_usd"]["status"] == "untracked"

            # Orchestration DAG
            graph = (await client.get("/api/orchestration")).json()
            assert any(n["id"] == "orch:repo-alpha@main" for n in graph["nodes"])
            assert any(n["id"] == "api-t1" for n in graph["nodes"])
            assert any(e["target"] == "api-t1" for e in graph["edges"])


async def test_multi_axis_usage_analytics_and_strict_cost_separation(
    tmp_path: Path, sample_git_repo: Path, second_git_repo: Path
) -> None:
    behaviors = {
        "t1": MockBehavior(
            input_tokens=1000, output_tokens=500, thinking_tokens=100,
            cache_read_tokens=2000, cache_creation_tokens=400, num_turns=4,
        ),
        "t2": MockBehavior(
            input_tokens=3000, output_tokens=1000, thinking_tokens=250,
            cache_read_tokens=0, cache_creation_tokens=0, num_turns=2,
        ),
    }
    dispatcher, _ = make_dispatcher(tmp_path / "state", behaviors=behaviors)
    async with running(dispatcher):
        await dispatcher.submit_task(
            task_id="t1",
            purpose="Alpha feature",
            repo_path=str(sample_git_repo),
            model="claude-sonnet-5-6",
            external_project_id="ut-proj-1",
            external_task_id="UT-101",
            human_effort_minutes=45.0,
            use_worktree=False,
        )
        await dispatcher.submit_task(
            task_id="t2",
            purpose="Beta review",
            repo_path=str(second_git_repo),
            model="claude-opus-5-6",
            external_project_id="ut-proj-2",
            external_task_id="UT-202",
            human_effort_minutes=30.0,
            use_worktree=False,
        )
        await wait_for_statuses(dispatcher, ["t1", "t2"])

        # Verify exact totals across all grouping axes (NO double-counting despite 4+2 per-turn events!)
        for axis in ("model", "provider", "project", "task", "agent", "auth_method", "day", "week", "month"):
            rows = dispatcher.store.query_usage_analytics(group_by=axis)
            assert sum(r["input_tokens"] for r in rows) == 4000
            assert sum(r["output_tokens"] for r in rows) == 1500
            assert sum(r["thinking_tokens"] for r in rows) == 350
            assert sum(r["cache_read_tokens"] for r in rows) == 2000
            assert sum(r["cache_creation_tokens"] for r in rows) == 400
            assert sum(r["total_tokens"] for r in rows) == 4000 + 1500 + 2000 + 400

        # Verify strict Cost Analytics separation
        cost = await dispatcher.get_cost_analytics()
        assert cost["subscription_fixed_monthly_usd"]["claude_code"] == 200.0
        assert cost["subscription_fixed_monthly_usd"]["antigravity"] is None
        assert cost["api_payg_actual_usd"]["all_time"] == 0.0
        assert cost["estimated_api_equivalent_usd"]["all_time"] > 0.0
        assert cost["actual_extra_billing_usd"]["status"] == "untracked"
        assert cost["actual_extra_billing_usd"]["value"] is None

        # Verify CSV export integrity & external ID columns
        csv_text = dispatcher.export_usage_csv()
        parsed = list(csv.DictReader(io.StringIO(csv_text)))
        assert len(parsed) == 2
        by_id = {r["task_id"]: r for r in parsed}
        assert by_id["t1"]["external_task_id"] == "UT-101"
        assert float(by_id["t1"]["human_effort_minutes"]) == 45.0
        assert int(by_id["t1"]["total_tokens"]) == 3900


# --- Model ON/OFF, availability and fail-fast routing ---


class PlanAdapter:
    """An agy_cli stand-in whose plan includes only some models; counts live checks."""

    provider_name = "agy_cli"

    def __init__(self, *plan: str) -> None:
        self.plan = set(plan)
        self.calls: list[str] = []
        self.error: Exception | None = None

    async def verify_auth(self, model: ModelConfig) -> AuthCheckResult:
        if not model.enabled:
            return AuthCheckResult(False, "agy_cli", "disabled", "subscription", "off", "MODEL_DISABLED")
        self.calls.append(model.model_id)
        if self.error:
            raise self.error
        if model.model_id in self.plan:
            return AuthCheckResult(True, "agy_cli", "google_oauth", "subscription", "signed in")
        return AuthCheckResult(False, "agy_cli", "plan_unavailable", "subscription", "not in plan.", "AUTH_REJECTED")


NEON, HELIUM = "gemini-4-neon-high", "gemini-helium-high"


def plan_dispatcher(tmp_path: Path, *plan: str) -> tuple[AgentDispatcher, PlanAdapter]:
    cfg = make_test_config(tmp_path / "state")
    for name in (NEON, HELIUM):
        cfg.models[name] = ModelConfig(name, "agy_cli", name, name, "role")
    registry, _ = make_mock_registry(cfg)
    adapter = PlanAdapter(*plan)
    registry.register(adapter)
    disp = AgentDispatcher(cfg, registry=registry)
    # Never touch the real CLIs or ~/.codex of the host.
    disp.account_collector.codex_auth_path = tmp_path / "auth.json"
    disp.codex_collector.sessions_dir = tmp_path / "sessions"
    return disp, adapter


def by_name(listing: dict) -> dict[str, dict]:
    return {m["name"]: m for m in listing["models"]}


async def test_model_toggle_applies_at_once_and_persists(tmp_path: Path, sample_git_repo: Path) -> None:
    disp, _ = make_dispatcher(tmp_path / "state")
    task = {"purpose": "p", "repo_path": str(sample_git_repo), "model": "claude-opus-5-6", "use_worktree": False}
    events = disp.subscribe()
    async with asgi_client(disp) as client:
        reply = await client.patch("/api/models/claude-opus-5-6", json={"enabled": False})
        assert reply.status_code == 200 and reply.json()["enabled"] is False
        assert events.get_nowait() == {"kind": "models_updated", "model": "claude-opus-5-6", "enabled": False}

        listing = (await client.get("/api/models")).json()
        opus, sonnet = by_name(listing)["claude-opus-5-6"], by_name(listing)["claude-sonnet-5-6"]
        assert [opus[k] for k in ("enabled", "config_enabled", "overridden", "available")] == [False, True, True, False]
        assert [sonnet[k] for k in ("enabled", "config_enabled", "overridden", "available")] == [True, True, False, True]
        assert listing["available_models"] == ["claude-fable-5-2", "claude-sonnet-5-6"]

        refused = await client.post("/api/tasks", json=task)
        assert refused.status_code == 400 and refused.json()["error_code"] == "MODEL_DISABLED"
        assert refused.json()["error"].endswith("Available models: claude-fable-5-2, claude-sonnet-5-6")
        assert disp.list_tasks() == []

        # Another dispatcher on the same database, e.g. after a restart or embedded in an MCP server.
        other, _ = make_dispatcher(tmp_path / "state")
        with pytest.raises(ValueError, match="MODEL_DISABLED"):
            await other.submit_task(**task)

        assert (await client.patch("/api/models/claude-opus-5-6", json={"enabled": True})).status_code == 200
        assert (await client.post("/api/tasks", json=task)).status_code == 201


async def test_disabling_a_model_stops_its_queued_tasks(tmp_path: Path, sample_git_repo: Path) -> None:
    disp, _ = make_dispatcher(tmp_path / "state")
    res = await disp.submit_task(purpose="p", repo_path=str(sample_git_repo), use_worktree=False)
    disp.set_model_enabled("claude-sonnet-5-6", False)
    async with running(disp):
        done = (await wait_for_statuses(disp, [res["task_id"]]))[res["task_id"]]
    assert (done["status"], done["error_code"]) == ("billing_rejected", "MODEL_DISABLED")


async def test_model_toggle_rejects_bad_requests_and_paid_models(tmp_path: Path) -> None:
    disp, _ = make_dispatcher(tmp_path / "state")
    url = "/api/models/deepseek-reasoner"
    async with asgi_client(disp) as client:
        paid = await client.patch(url, json={"enabled": True})
        assert (paid.status_code, paid.json()["error_code"]) == (400, "BILLING_POLICY_VIOLATION")
        for body in ({}, {"enabled": 1}, {"enabled": "true"}, {"enabled": True, "x": 1}):
            assert (await client.patch(url, json=body)).status_code == 400
        assert (await client.patch("/api/models/nope", json={"enabled": True})).status_code == 404
        evil = await client.patch(url, json={"enabled": False}, headers={"Origin": "https://evil.example"})
        assert evil.status_code == 403
        # Without the permission, a paid model cannot be edited at all.
        for body in ({"enabled": False}, {"role": "cheap"}, {"role": None}):
            refused = await client.patch(url, json=body)
            assert (refused.status_code, refused.json()["error_code"]) == (400, "BILLING_POLICY_VIOLATION")
        assert disp.store.get_model_overrides() == {}

        disp.config.billing = BillingPolicy(allow_paid_api=True)
        assert (await client.patch(url, json={"enabled": True})).status_code == 200
        # The override does not outlive the permission it needed.
        disp.config.billing = BillingPolicy(allow_paid_api=False)
        listing = (await client.get("/api/models?check_auth=false")).json()
        assert "deepseek-reasoner" not in listing["available_models"]


async def test_role_override_persists_and_each_field_is_kept(tmp_path: Path) -> None:
    disp, _ = make_dispatcher(tmp_path / "state")
    name, url = "claude-opus-5-6", "/api/models/claude-opus-5-6"
    default = disp.config.models[name].role
    fields = ("role", "config_role", "enabled", "config_enabled", "overridden")
    events = disp.subscribe()
    async with asgi_client(disp) as client:

        async def patch(**body: object) -> list:
            reply = await client.patch(url, json=body)
            assert reply.status_code == 200, reply.text
            return [reply.json()[k] for k in fields]

        assert await patch(role="  reviews only \n") == ["reviews only", default, True, True, True]
        assert events.get_nowait() == {"kind": "models_updated", "model": name, "enabled": True}
        assert await patch(enabled=False) == ["reviews only", default, False, True, True]

        # Both survive a new dispatcher, and reach its routing data.
        other, _ = make_dispatcher(tmp_path / "state")
        listed = by_name(await other.list_models(check_auth=False))[name]
        assert (listed["role"], listed["enabled"]) == ("reviews only", False)

        assert await patch(role="docs") == ["docs", default, False, True, True]
        assert await patch(enabled=True) == ["docs", default, True, True, True]
        for cleared in (None, "", "   ", f" {default} "):
            await patch(role="temporary")
            assert await patch(role=cleared) == [default, default, True, True, False], repr(cleared)
            assert disp.store.get_model_overrides() == {}
        assert await patch(enabled=False, role="x" * 500) == ["x" * 500, default, False, True, True]
        assert disp.store.get_model_overrides() == {name: ModelOverride(False, "x" * 500)}

        for body in ({"role": "y" * 501}, {"role": 1}, {"role": ["a"]}, {"enabled": None}, {"role": "a", "x": 1}):
            refused = await client.patch(url, json=body)
            assert (refused.status_code, refused.json()["error_code"]) == (400, "INVALID_REQUEST"), body
        assert (await client.patch("/api/models/nope", json={"role": "a"})).status_code == 404
        assert disp.store.get_model_overrides() == {name: ModelOverride(False, "x" * 500)}


async def test_reset_one_or_all_models(tmp_path: Path) -> None:
    disp, _ = make_dispatcher(tmp_path / "state")
    opus, sonnet = "claude-opus-5-6", "claude-sonnet-5-6"

    def change_both() -> None:
        for name in (opus, sonnet):
            disp.update_model(name, enabled=False, role="changed")

    async with asgi_client(disp) as client:
        change_both()
        events = disp.subscribe()
        reply = await client.post("/api/models/reset", json={"model": opus})
        assert reply.status_code == 200 and reply.json()["reset"] is True
        models = by_name(reply.json())
        assert list(models) == list(disp.config.models)
        assert (models[opus]["enabled"], models[opus]["role"], models[opus]["overridden"]) == (
            True, disp.config.models[opus].role, False)
        assert (models[sonnet]["enabled"], models[sonnet]["role"], models[sonnet]["overridden"]) == (False, "changed", True)
        assert events.get_nowait() == {"kind": "models_updated", "model": opus, "reset": True}

        for body in ({}, {"model": None}):
            change_both()
            while not events.empty():
                events.get_nowait()
            models = (await client.post("/api/models/reset", json=body)).json()["models"]
            assert not any(m["overridden"] for m in models)
            assert disp.store.get_model_overrides() == {}
            assert events.get_nowait() == {"kind": "models_updated", "model": None, "reset": True}

        change_both()
        unknown = await client.post("/api/models/reset", json={"model": "nope"})
        assert (unknown.status_code, unknown.json()["error_code"]) == (404, "MODEL_UNKNOWN")
        for body in ({"model": 1}, {"x": 1}, []):
            assert (await client.post("/api/models/reset", json=body)).status_code == 400
        evil = await client.post("/api/models/reset", json={}, headers={"Origin": "https://evil.example"})
        assert evil.status_code == 403
        assert (await client.post("/api/models/reset", content=b"{}")).status_code == 400
        assert set(disp.store.get_model_overrides()) == {opus, sonnet}


async def test_model_writes_keep_the_cached_auth_status(tmp_path: Path) -> None:
    disp, adapter = plan_dispatcher(tmp_path, NEON)
    async with asgi_client(disp) as client:
        # Nothing is cached yet, and a write does not run the vendor CLIs.
        reply = (await client.patch(f"/api/models/{NEON}", json={"role": "a"})).json()
        assert reply["auth_status"] is None and adapter.calls == []

        await client.get("/api/models")
        calls = len(adapter.calls)
        reply = (await client.patch(f"/api/models/{HELIUM}", json={"role": "b"})).json()
        assert (reply["auth_status"]["auth_method"], reply["available"]) == ("plan_unavailable", False)
        reset = by_name((await client.post("/api/models/reset", json={})).json())
        assert reset[NEON]["auth_status"]["ok"] and reset[NEON]["available"]
        assert len(adapter.calls) == calls


def test_overrides_table_of_an_earlier_build_is_migrated(tmp_path: Path) -> None:
    path = tmp_path / "dispatcher.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE model_overrides (model_name TEXT PRIMARY KEY, enabled INTEGER NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO model_overrides VALUES ('a', 0, 't')")
    conn.close()

    for _ in range(2):
        store = DispatcherStore(path)
        assert store.get_model_overrides()["a"] == ModelOverride(False, None)
        store.close()

    store = DispatcherStore(path)
    store.set_model_override("b", role="only a role")
    store.set_model_override("a", role="kept")
    assert store.get_model_overrides() == {"a": ModelOverride(False, "kept"), "b": ModelOverride(None, "only a role")}
    store.set_model_override("a", enabled=None)
    store.set_model_override("b", role=None)
    assert store.get_model_overrides() == {"a": ModelOverride(None, "kept")}
    store.delete_model_override()
    assert store.get_model_overrides() == {}
    store.close()


async def test_models_updated_is_streamed(tmp_path: Path) -> None:
    disp, _ = make_dispatcher(tmp_path / "state")
    async with serve(disp) as url, httpx.AsyncClient(base_url=url, timeout=8) as client:
        async with client.stream("GET", "/api/stream/events") as stream:
            lines = stream.aiter_lines()
            assert await anext(lines) == "event: connected"
            await client.patch("/api/models/claude-opus-5-6", json={"enabled": False})
            async for line in lines:
                if line == "event: models_updated":
                    break
            data = json.loads((await anext(lines)).removeprefix("data: "))
    assert data == {"kind": "models_updated", "model": "claude-opus-5-6", "enabled": False}


async def test_auth_is_cached_per_model_and_refreshable(tmp_path: Path) -> None:
    disp, adapter = plan_dispatcher(tmp_path, NEON)
    async with asgi_client(disp) as client:
        unchecked = (await client.get("/api/models?check_auth=false")).json()
        assert adapter.calls == [] and by_name(unchecked)[NEON]["auth_status"] is None
        assert HELIUM in unchecked["available_models"]

        listing = (await client.get("/api/models")).json()
        assert by_name(listing)[NEON]["auth_status"]["ok"] is True
        assert by_name(listing)[HELIUM]["auth_status"]["auth_method"] == "plan_unavailable"
        assert NEON in listing["available_models"] and HELIUM not in listing["available_models"]

        await client.get("/api/models")
        await client.get("/api/overview")
        assert sorted(adapter.calls) == [NEON, HELIUM]

        adapter.plan.add(HELIUM)
        assert HELIUM in (await client.get("/api/models?refresh=true")).json()["available_models"]
        calls = len(adapter.calls)
        await client.get("/api/overview?refresh=true")
        assert len(adapter.calls) > calls


async def test_submit_fails_fast_when_the_plan_or_cli_is_unavailable(tmp_path: Path, sample_git_repo: Path) -> None:
    disp, adapter = plan_dispatcher(tmp_path, NEON)
    task = {"purpose": "p", "repo_path": str(sample_git_repo), "use_worktree": False}
    with pytest.raises(ValueError, match=r"^AUTH_REJECTED: .*not in plan\. Available models: .*") as exc:
        await disp.submit_task(model=HELIUM, **task)
    available = str(exc.value).split("Available models: ")[1].split(", ")
    assert available == ["claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6", NEON]
    assert (await disp.submit_task(model=NEON, **task))["status"] == "queued"

    adapter.error = OSError("exec format error")
    disp._invalidate_live_caches()
    with pytest.raises(ValueError, match="^AUTH_REJECTED: .*exec format error"):
        await disp.submit_task(model=NEON, **task)
    assert len(disp.list_tasks()) == 1


async def test_antigravity_auth_uses_the_adapter_only_with_an_enabled_agy_model(tmp_path: Path) -> None:
    disp, adapter = plan_dispatcher(tmp_path, HELIUM)
    # Neon is missing from the plan, which does not mean that the account is signed out.
    auth = (await disp.get_overview())["provider_auth"]["antigravity"]
    assert auth["ok"] and auth["auth_method"] == "google_oauth"

    adapter.plan.clear()
    overview = await disp.get_overview(refresh=True)
    assert [w["code"] for w in overview["warnings"]] == ["AUTH_REJECTED"]

    for name in (NEON, HELIUM):
        disp.set_model_enabled(name, False)
    overview = await disp.get_overview()
    assert overview["provider_auth"]["antigravity"]["auth_method"] == "disabled"
    assert overview["warnings"] == []


async def test_patch_concurrency_updates_every_report_and_notifies(tmp_path: Path) -> None:
    disp, _ = make_dispatcher(tmp_path / "state", max_concurrency=4)
    events = disp.subscribe()
    async with asgi_client(disp) as client:
        agents = (await client.get("/api/overview?check_auth=false")).json()["agents"]
        assert (agents["max_concurrency"], agents["max_concurrency_limit"]) == (4, 20)

        resp = await client.patch("/api/system/concurrency", json={"max_concurrency": 7})
        assert resp.status_code == 200
        assert resp.json() == {"max_concurrency": 7, "max_concurrency_limit": 20, "running": 0}
        assert events.get_nowait() == {"kind": "orchestrator_updated"}

        agents = (await client.get("/api/overview?check_auth=false")).json()["agents"]
        assert agents["max_concurrency"] == 7
        assert (await client.get("/api/usage?include_live_auth=false")).json()["max_concurrency"] == 7
        assert (await client.get("/api/models?check_auth=false")).json()["max_concurrency"] == 7


async def test_patch_concurrency_rejects_invalid_input_and_untrusted_origin(tmp_path: Path) -> None:
    disp, _ = make_dispatcher(tmp_path / "state", max_concurrency=4)
    events = disp.subscribe()
    url = "/api/system/concurrency"
    async with asgi_client(disp) as client:
        for body in (
            {"max_concurrency": 0},
            {"max_concurrency": 21},
            {"max_concurrency": -1},
            {"max_concurrency": True},
            {"max_concurrency": 2.5},
            {"max_concurrency": "3"},
            {"max_concurrency": None},
            {"max_concurrency": 3, "extra": 1},
            {},
            [3],
        ):
            assert (await client.patch(url, json=body)).status_code == 400, body
        assert (await client.patch(url, content=b"not json")).status_code == 400

        resp = await client.patch(url, json={"max_concurrency": 3}, headers={"Origin": "http://evil.example"})
        assert resp.status_code == 403

    assert disp.max_concurrency == 4
    assert disp.store.get_runtime_setting("max_concurrency") is None
    assert events.empty()
