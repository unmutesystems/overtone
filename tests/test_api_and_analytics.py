"""HTTP API and GUI endpoints, usage analytics accuracy, strict cost separation, and CSV/JSON export."""

from __future__ import annotations

import csv
import io
from pathlib import Path

from overtone.adapters.mock import MockBehavior
from tests.conftest import asgi_client, make_dispatcher, running, wait_for_statuses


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
