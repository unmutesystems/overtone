"""Tests for the Antigravity CLI subscription adapter using a fake `agy` binary."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from overtone import cli
from overtone.adapters import AdapterRegistry
from overtone.adapters.agy_cli import AgyCliAdapter, parse_agy_models
from overtone.adapters.claude_code import DELIVERABLE_END, DELIVERABLE_START
from overtone.config import AgyCliConfig, ModelPricing, load_config
from overtone.dispatcher import AgentDispatcher
from overtone.models import TaskSpec, TaskStatus
from overtone.security import AGY_PAYG_BLOCKED_ENV_VARS, redact_secrets
from overtone.telemetry import parse_agy_stream_json_line
from tests.conftest import make_spec, make_test_config, running, wait_for_statuses

NEON, HELIUM = "gemini-4-neon-high", "gemini-helium-high"
SIGNED_IN = "Signed in as a@example.com (Google OAuth)."
MODELS = (
    "\x1b[2K\r\u280b Fetching available models...\r\x1b[2K"
    f"{NEON}            Gemini Neon (High)\n{HELIUM}            Gemini Helium (High)\n"
)
DELIVERABLE = (
    f"Done.\n{DELIVERABLE_START}\n"
    + json.dumps({"summary": "done", "test_results": [{"command": "t", "status": "passed"}], "concerns": ["c"]})
    + f"\n{DELIVERABLE_END}"
)
BASE_DENY = ["command(git push)", "command(git remote set-url)", "command(gh pr create)", "command(gh release)"]


def usage(inp: int, out: int, think: int, cached: int) -> dict[str, int]:
    return {
        "input_tokens": inp, "output_tokens": out, "thinking_tokens": think, "cache_read_tokens": cached,
        "total_tokens": inp + out,
    }


def step(index: int, state: str, step_type: str, **fields: Any) -> dict[str, Any]:
    update = {"conversation_id": "c-1", "step_index": index, "state": state, "step_type": step_type, **fields}
    return {"event": "step_update", "step_update": update}


def tool(index: int, state: str, **info: Any) -> dict[str, Any]:
    info = {"name": "run_command", "parameters": {"command": "pytest -q"}, **info}
    return step(index, state, "tool", tool_name=info["name"], tool_info=info)


def result(status: str = "SUCCESS", **fields: Any) -> dict[str, Any]:
    return {"event": "result", "result": {"conversation_id": "c-1", "status": status, **fields}}


INIT = {
    "event": "init", "conversation_id": "c-1",
    "init": {"model": NEON, "cwd": "/w", "tools": [], "permission_mode": "always-proceed"},
}
OK_EVENTS = [
    INIT,
    step(1, "DONE", "agent_response", text_delta="Checking.", usage=usage(1000, 40, 10, 500)),
    tool(2, "ACTIVE"),
    tool(2, "ACTIVE"),
    tool(2, "DONE", output="2 passed"),
    step(3, "ACTIVE", "agent_response", text_delta="Do"),
    step(3, "DONE", "agent_response", text_delta="ne.", usage=usage(2365, 69, 14, 11003)),
    result(response=DELIVERABLE, duration_seconds=4.2, num_turns=1, usage=usage(3365, 109, 24, 11503)),
]


def make_fake_agy(
    tmp_path: Path,
    *,
    events: list[dict[str, Any]] = OK_EVENTS,
    login: str = SIGNED_IN,
    login_rc: int = 0,
    models: str = MODELS,
    models_rc: int = 0,
    exit_code: int = 0,
    stderr: str = "",
    body: str = "",
) -> Path:
    """Fake CLI: records the env of every command, and argv/stdin/cwd of the run."""
    path = tmp_path / "agy"
    path.write_text(
        f"""#!{sys.executable}
import json, os, subprocess, sys, time
from pathlib import Path
here = Path({str(tmp_path)!r})
args = sys.argv[1:]
name = "login" if args[:2] == ["login", "--status"] else "models" if args == ["models"] else "run"
(here / f"env-{{name}}.json").write_text(json.dumps(dict(os.environ)))
with (here / "calls.log").open("a") as log:
    log.write(name + "\\n")
if name == "login":
    print({login!r})
    sys.exit({login_rc})
if name == "models":
    sys.stdout.write({models!r})
    sys.exit({models_rc})
(here / "run.json").write_text(json.dumps({{"argv": args, "stdin": sys.stdin.read(), "cwd": os.getcwd()}}))
{body}
for ev in {events!r}:
    print(json.dumps(ev), flush=True)
sys.stderr.write({stderr!r})
sys.exit({exit_code})
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def make_adapter(tmp_path: Path, *, sandbox: bool = False, **fake_kwargs: Any) -> AgyCliAdapter:
    fake = make_fake_agy(tmp_path, **fake_kwargs)
    defaults = load_config(tmp_path / "missing.yaml")
    return AgyCliAdapter(
        dataclasses.replace(
            make_test_config(tmp_path / "state"),
            agy_cli=AgyCliConfig(binary=str(fake), graceful_shutdown_seconds=1, sandbox=sandbox),
            models=defaults.models,
            pricing_reference={NEON: ModelPricing(input=2.0, output=12.0, cache_read=0.2)},
        )
    )


def agy_spec(workdir: Path, **overrides: Any) -> TaskSpec:
    return make_spec(workdir, "agy-1", **{"model": NEON, "use_worktree": False, **overrides})


async def run(adapter: AgyCliAdapter, tmp_path: Path, cancel: asyncio.Event | None = None, **spec: Any):
    events = []

    async def on_event(ev):
        events.append(ev)

    task_dir = tmp_path / "task"
    task_dir.mkdir(exist_ok=True)
    outcome = await adapter.execute(
        spec=agy_spec(tmp_path, **spec),
        model=adapter.config.models[NEON],
        workdir=tmp_path,
        task_dir=task_dir,
        cancel_event=cancel or asyncio.Event(),
        on_event=on_event,
    )
    return outcome, events


# --- Auth and plan verification ---


async def test_auth_strips_payg_env_and_marks_the_subagent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
                 "VERTEX_API_KEY"):
        assert name in AGY_PAYG_BLOCKED_ENV_VARS
    blocked = {*AGY_PAYG_BLOCKED_ENV_VARS, "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OVERTONE_TERMINAL_ID"}
    for var in blocked:
        monkeypatch.setenv(var, "secret-value")
    adapter = make_adapter(tmp_path)

    for name in (NEON, HELIUM):
        res = await adapter.verify_auth(adapter.config.models[name])
        assert (res.ok, res.auth_method, res.billing_mode) == (True, "google_oauth", "subscription")
        assert "a@example.com" not in json.dumps(dataclasses.asdict(res))
    assert "GEMINI_API_KEY" in res.details["stripped_payg_env_vars"]

    outcome, _ = await run(adapter, tmp_path)
    assert outcome.status == TaskStatus.COMPLETED
    for command in ("login", "models", "run"):
        env = json.loads((tmp_path / f"env-{command}.json").read_text())
        assert not blocked & set(env), command
        assert env["OVERTONE_SUBAGENT"] == "1"


@pytest.mark.parametrize(
    ("fake", "method"),
    [
        ({"login": "Not signed in.", "login_rc": 1}, "unauthenticated"),
        ({"login_rc": 1}, "unauthenticated"),
        ({"login": "Ready."}, "unauthenticated"),
        ({"login": "Signed in as a@example.com (API key)."}, "api_key"),
        ({"login": "Signed in as robot (Vertex AI service account)."}, "api_key"),
        ({"models": f"{HELIUM}  Gemini Helium (High)\n"}, "plan_unavailable"),
        # A longer or merely mentioned ID is a different model.
        ({"models": f"{NEON}-preview  Preview\nDefault: {NEON} x\n"}, "plan_unavailable"),
        ({"models_rc": 1}, "plan_unverified"),
    ],
)
async def test_rejected_auth_never_starts_a_run(tmp_path: Path, fake: dict[str, Any], method: str) -> None:
    adapter = make_adapter(tmp_path, **fake)
    res = await adapter.verify_auth(adapter.config.models[NEON])
    assert (res.ok, res.auth_method, res.error_code) == (False, method, "AUTH_REJECTED")
    outcome, _ = await run(adapter, tmp_path)
    assert (outcome.status, outcome.error_code) == (TaskStatus.AUTH_REJECTED, "AUTH_REJECTED")
    assert not (tmp_path / "run.json").exists()


async def test_missing_cli_disabled_model_paid_billing_and_hanging_cli(tmp_path: Path) -> None:
    adapter = make_adapter(tmp_path)
    neon = adapter.config.models[NEON]
    paid = await adapter.verify_auth(dataclasses.replace(neon, billing_mode="api_payg"))
    assert (paid.ok, paid.error_code) == (False, "BILLING_POLICY_VIOLATION")
    off = await adapter.verify_auth(dataclasses.replace(neon, enabled=False))
    assert (off.ok, off.error_code) == (False, "MODEL_DISABLED")

    adapter.config.agy_cli = AgyCliConfig(binary=str(tmp_path / "none"))
    missing = await adapter.verify_auth(neon)
    assert (missing.auth_method, missing.error_code) == ("missing_cli", "AUTH_REJECTED")

    slow = tmp_path / "slow"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    adapter.config.agy_cli = AgyCliConfig(binary=str(slow), auth_check_timeout_seconds=0.2)
    assert (await adapter.verify_auth(neon)).auth_method == "timeout"


def commands(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    return log.read_text().split() if log.exists() else []


async def test_plan_lookup_is_shared_and_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter(tmp_path)
    models = [adapter.config.models[NEON], adapter.config.models[HELIUM]]
    assert all(r.ok for r in await asyncio.gather(*(adapter.verify_auth(m) for m in models)))
    outcome, _ = await run(adapter, tmp_path)
    assert outcome.status == TaskStatus.COMPLETED
    assert commands(tmp_path) == ["login", "models", "run"]

    adapter.invalidate_auth_cache()
    await adapter.verify_auth(models[0])
    assert commands(tmp_path)[3:] == ["login", "models"]

    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + 61)
    await adapter.verify_auth(models[0])
    assert commands(tmp_path)[5:] == ["login", "models"]


async def test_failed_lookups_are_not_cached(tmp_path: Path) -> None:
    adapter = make_adapter(tmp_path, login_rc=1)
    assert not (await adapter.verify_auth(adapter.config.models[NEON])).ok
    make_fake_agy(tmp_path)  # The user signs in.
    assert (await adapter.verify_auth(adapter.config.models[NEON])).ok


async def test_a_gemini_task_lists_the_plan_once_until_refreshed(tmp_path: Path, sample_git_repo: Path) -> None:
    adapter = make_adapter(tmp_path)
    cfg = adapter.config
    cfg.models = {NEON: cfg.models[NEON]}
    registry = AdapterRegistry()
    registry.register(adapter)
    disp = AgentDispatcher(cfg, registry=registry)
    async with running(disp):
        res = await disp.submit_task(purpose="p", repo_path=str(sample_git_repo), model=NEON, use_worktree=False)
        done = (await wait_for_statuses(disp, [res["task_id"]]))[res["task_id"]]
        assert done["status"] == "completed"
        assert commands(tmp_path) == ["login", "models", "run"]

        await disp.list_models(refresh=True)
        assert commands(tmp_path)[3:] == ["login", "models"]


def test_model_list_parsing() -> None:
    assert parse_agy_models(MODELS) == [NEON, HELIUM]
    assert parse_agy_models(f"Fetching available models...\n{NEON}\tGemini Neon (High)\r\nlonely-id\n\n") == [NEON]


# --- Command line ---


@pytest.mark.parametrize(
    ("spec", "sandbox", "deny", "extra", "expected_model"),
    [
        ({}, False, ["mcp(*)"], [], NEON),
        ({"allow_mcp": True}, False, ["mcp(overtone/*)"], [], NEON),
        ({"read_only": True}, False, ["mcp(*)", "write_file(*)", "command(*)"], ["--mode", "plan"], NEON),
        ({"effort": "low"}, True, ["mcp(*)"], ["--sandbox"], "gemini-4-neon-low"),
    ],
)
async def test_command_settings_and_stdin(
    tmp_path: Path, spec: dict[str, Any], sandbox: bool, deny: list[str], extra: list[str], expected_model: str
) -> None:
    outcome, _ = await run(make_adapter(tmp_path, sandbox=sandbox), tmp_path, **spec)
    assert outcome.status == TaskStatus.COMPLETED

    seen = json.loads((tmp_path / "run.json").read_text())
    argv = seen["argv"]
    assert argv[:9] == [
        "--no-server", "--input-format", "stream-json", "--output-format", "stream-json",
        "--model", expected_model, "--disable-slash-commands", "--settings",
    ]
    assert json.loads(argv[9]) == {
        "toolPermission": "always-proceed", "useG1Credits": False, "permissions": {"deny": BASE_DENY + deny},
    }
    assert argv[10:] == extra
    assert seen["cwd"] == str(tmp_path)
    assert seen["stdin"].count("\n") == 1 and seen["stdin"].endswith("\n")
    message = json.loads(seen["stdin"])
    assert message["event"] == "user"
    assert "# Task Specification: agy-1" in message["message"]["content"]
    assert ("READ-ONLY" in message["message"]["content"]) is bool(spec.get("read_only"))


# --- Stream parsing and token accounting ---


async def test_successful_run_counts_tokens_once(tmp_path: Path) -> None:
    outcome, events = await run(make_adapter(tmp_path), tmp_path)

    assert (outcome.status, outcome.summary, outcome.concerns) == (TaskStatus.COMPLETED, "done", ["c"])
    assert outcome.test_results[0]["status"] == "passed"
    u = outcome.usage
    # input_tokens is already uncached and output_tokens already includes thinking.
    assert (u.input_tokens, u.output_tokens, u.thinking_tokens, u.cache_read_tokens) == (3365, 109, 24, 11503)
    assert (u.cache_creation_tokens, u.total_tokens) == (0, 3365 + 109 + 11503)
    assert u.estimated_api_equivalent_usd == round((3365 * 2 + 109 * 12 + 11503 * 0.2) / 1e6, 6)
    assert (u.actual_api_payg_usd, u.num_turns, u.duration_ms, u.session_id) == (0.0, 1, 4200, "c-1")

    kinds = [e.event_type for e in events]
    # The repeated ACTIVE update of the tool step is reported once.
    assert kinds == ["agent_started", "assistant_message", "model_call", "tool_use", "tool_result",
                     "assistant_message", "model_call", "token_usage"]
    assert events[3].command == "pytest -q" and events[5].message == "Done."
    assert sum(e.input_tokens for e in events if e.event_type == "model_call") == u.input_tokens
    assert [e.is_cumulative for e in events if e.input_tokens is not None] == [False, False, True]


def test_parser_handles_errors_noise_and_whole_text_updates() -> None:
    def parse(obj: Any, **kwargs: Any):
        return parse_agy_stream_json_line("t", json.dumps(obj), default_model=NEON, **kwargs)[0]

    for noise in ("", "not json", "{broken", "[]", '"x"'):
        assert parse_agy_stream_json_line("t", noise, default_model=NEON) == ([], None)
    for odd in ({}, {"event": 1}, {"event": "result"}, {"event": "step_update", "step_update": None}, {"event": "new"}):
        parse(odd)

    denied = parse(tool(1, "ERROR", error={"type": "PERMISSION", "message": "denied by rule"}))[0]
    assert denied.event_type == "tool_result" and denied.details["is_error"]
    assert "PERMISSION: denied by rule" in denied.message
    assert parse(tool(1, "DONE", output={"a": 1}))[0].details["is_error"] is False
    # Falls back to a preview of the parameters for tools other than run_command.
    view = parse(tool(1, "ACTIVE", name="view_file", parameters={"path": "a.py"}))[0]
    assert (view.tool_name, view.command) == ("view_file", None) and "a.py" in view.message

    failed = parse(result("ERROR", error="boom", usage=usage(5, 2, 1, 9)))
    assert [e.event_type for e in failed] == ["error", "token_usage"]
    assert (failed[1].input_tokens, failed[1].cache_read_tokens) == (5, 9)

    buffer: dict[str, str] = {}
    assert parse(step(4, "ACTIVE", "agent_response", text_delta="Hel"), text_buffer=buffer) == []
    assert parse(step(4, "DONE", "agent_response", text_delta="Hello"), text_buffer=buffer)[0].message == "Hello"
    assert buffer == {}


async def test_missing_response_falls_back_to_the_streamed_text(tmp_path: Path) -> None:
    outcome, _ = await run(make_adapter(tmp_path, events=[*OK_EVENTS[:-1], result()]), tmp_path)
    assert (outcome.status, outcome.summary) == (TaskStatus.COMPLETED, "Done.")
    # Without cumulative usage, the per-turn values are summed.
    assert (outcome.usage.input_tokens, outcome.usage.cache_read_tokens) == (3365, 11503)


async def test_huge_line_is_handled_and_truncated_in_the_log(tmp_path: Path) -> None:
    events = [INIT, tool(2, "DONE", output="A" * 200_000), OK_EVENTS[-1]]
    outcome, emitted = await run(make_adapter(tmp_path, events=events), tmp_path)
    assert outcome.status == TaskStatus.COMPLETED
    assert any(e.event_type == "tool_result" for e in emitted)
    log = (tmp_path / "task" / "execution.log").read_text(encoding="utf-8")
    assert "[truncated " in log and len(log) < 40_000


# --- Failures ---


@pytest.mark.parametrize(
    ("events", "fake", "status", "code", "retryable"),
    [
        ([result("ERROR", error="RESOURCE_EXHAUSTED: resets in 3h25m")], {}, "rate_limited", "USAGE_LIMIT_REACHED", False),
        ([], {"exit_code": 1, "stderr": "429 Too Many Requests"}, "rate_limited", "USAGE_LIMIT_REACHED", False),
        ([result("ERROR", error={"type": "UNAUTHENTICATED"})], {}, "auth_rejected", "AUTH_REJECTED", False),
        ([result("ERROR", error="boom")], {}, "failed", "PROCESS_ERROR", True),
        ([result("INVALID", error="bad input")], {}, "failed", "PROCESS_ERROR", False),
        ([result("WAITING")], {}, "failed", "PROCESS_ERROR", False),
        ([result(response="ok")], {"exit_code": 3}, "failed", "PROCESS_ERROR", True),
        ([INIT], {}, "failed", "PROCESS_ERROR", True),
    ],
)
async def test_failed_runs(
    tmp_path: Path, events: list[dict[str, Any]], fake: dict[str, Any], status: str, code: str, retryable: bool
) -> None:
    outcome, emitted = await run(make_adapter(tmp_path, events=events, **fake), tmp_path)
    assert (outcome.status.value, outcome.error_code, outcome.retryable) == (status, code, retryable)
    assert outcome.error_message
    assert any(e.event_type == "rate_limit" for e in emitted) is (status == "rate_limited")
    if "3h25m" in json.dumps(events):
        assert outcome.rate_limit_reset_at


async def test_success_that_mentions_limits_stays_completed(tmp_path: Path) -> None:
    events = [INIT, result(response="Handled 'quota exceeded' and 401 unauthorized.")]
    outcome, _ = await run(make_adapter(tmp_path, events=events, stderr="429 Too Many Requests, retrying"), tmp_path)
    assert outcome.status == TaskStatus.COMPLETED


async def test_timeout_and_cancel_kill_the_process_group_and_keep_usage(tmp_path: Path) -> None:
    body = (
        f"print(json.dumps({OK_EVENTS[1]!r}), flush=True)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "(here / 'child.tmp').write_text(str(child.pid))\n"
        "(here / 'child.tmp').rename(here / 'child.pid')\n"
        "time.sleep(60)\n"
    )
    adapter = make_adapter(tmp_path, body=body)
    pid_file = tmp_path / "child.pid"
    cancel = asyncio.Event()

    async def cancel_when_started() -> None:
        while not pid_file.exists():
            await asyncio.sleep(0.02)
        cancel.set()

    for event, timeout, status in ((None, 1.5, TaskStatus.TIMEOUT), (cancel, 30, TaskStatus.CANCELLED)):
        pid_file.unlink(missing_ok=True)
        canceller = asyncio.create_task(cancel_when_started()) if event else None
        outcome, _ = await run(adapter, tmp_path, cancel=event, timeout_seconds=timeout)
        if canceller:
            await canceller
        assert outcome.status == status
        assert (outcome.usage.input_tokens, outcome.usage.total_tokens) == (1000, 1540)
        pid = int(pid_file.read_text())
        for _ in range(100):
            stat = Path(f"/proc/{pid}/stat")
            if not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                break
            await asyncio.sleep(0.02)
        else:
            os.kill(pid, 9)
            pytest.fail("grandchild process survived")


# --- Configuration and integration ---


def test_default_config_registry_and_redaction(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "missing.yaml")
    assert cfg.agy_cli == AgyCliConfig()
    for name in (NEON, HELIUM):
        model = cfg.models[name]
        assert (model.provider, model.model_id, model.billing_mode, model.enabled, model.effort) == (
            "agy_cli", name, "subscription", True, None,
        )
        assert name in cfg.pricing_reference
    path = tmp_path / "config.yaml"
    path.write_text("agy_cli:\n  binary: /opt/agy\n  sandbox: true\n", encoding="utf-8")
    assert load_config(path).agy_cli == AgyCliConfig(binary="/opt/agy", sandbox=True)

    disp = AgentDispatcher(dataclasses.replace(cfg, state_dir=tmp_path / "state"))
    assert isinstance(disp.registry.get("agy_cli"), AgyCliAdapter)

    for secret in ("AIza" + "x" * 35, "ya29." + "y" * 30):
        assert secret not in redact_secrets(f"key {secret} end")


async def test_end_to_end_ledger(tmp_path: Path, sample_git_repo: Path) -> None:
    async with running(AgentDispatcher(make_adapter(tmp_path).config)) as disp:
        # No effort is passed on for a model whose ID already selects it.
        res = await disp.submit_task(purpose="p", repo_path=str(sample_git_repo), model=NEON, use_worktree=False)
        done = (await wait_for_statuses(disp, [res["task_id"]]))[res["task_id"]]
        assert done["status"] == "completed", done["error_message"]
        rows = disp.store.query_usage_analytics(group_by="model")
        assert [(r["input_tokens"], r["cache_read_tokens"], r["total_tokens"]) for r in rows] == [(3365, 11503, 14977)]
        assert len(done["token_progression"]) == 2
    assert "--effort" not in json.loads((tmp_path / "run.json").read_text())["argv"]


def test_cli_status_reports_gemini_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def check(_config: str | None, provider: str) -> dict[str, Any]:
        return {"ok": provider == "agy_cli", "reason": f"{provider} checked"}

    monkeypatch.setattr(cli, "_check_provider_auth", check)
    monkeypatch.setattr(cli, "probe_daemon_health", lambda _cfg: None)
    config = tmp_path / "config.yaml"
    config.write_text(f"state_dir: {tmp_path / 'state'}\n", encoding="utf-8")
    paths = [a for flag in ("install-dir", "config-dir", "bin-dir", "gemini-config-dir", "claude-dir", "codex-dir")
             for a in (f"--{flag}", str(tmp_path / flag))]
    argv = ["--config", str(config), "status", *paths, "--claude-config-file", str(tmp_path / "claude.json")]
    assert cli.main(argv) == 0
    assert "Gemini Auth : OK — agy_cli checked" in capsys.readouterr().out
    assert cli.main([*argv, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agy_auth"]["ok"] is True
