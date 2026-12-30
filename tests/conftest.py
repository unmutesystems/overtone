"""Shared fixtures for Overtone test suite."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator

import httpx
import pytest
import uvicorn

from overtone.adapters import AdapterRegistry, ClaudeApiAdapter, ClaudeCodeAdapter, DeepSeekAdapter
from overtone.adapters.mock import MockAdapter, MockBehavior
from overtone.config import (
    BillingPolicy,
    ClaudeCodeConfig,
    DispatcherConfig,
    ModelConfig,
    ModelPricing,
    TelemetryConfig,
    UpdatesConfig,
)
from overtone.dispatcher import AgentDispatcher
from overtone.models import TERMINAL_STATUSES, TaskSpec, TaskStatus
from overtone.server import create_http_app
from overtone.storage import DispatcherStore


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
    (repo_dir / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")

    git(repo_dir, "init", "-b", "main")
    git(repo_dir, "config", "user.name", "Test User")
    git(repo_dir, "config", "user.email", "test@example.com")
    git(repo_dir, "add", ".")
    git(repo_dir, "commit", "-m", "initial commit")
    return repo_dir


@pytest.fixture
def sample_git_repo(tmp_path: Path) -> Path:
    return init_git_repo(tmp_path / "repo-alpha")


@pytest.fixture
def second_git_repo(tmp_path: Path) -> Path:
    return init_git_repo(tmp_path / "repo-beta")


@pytest.fixture(autouse=True)
def outside_subagent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Overtone subagents run this suite too, and their environment would hide every MCP tool."""
    monkeypatch.delenv("OVERTONE_SUBAGENT", raising=False)


@pytest.fixture(autouse=True)
def isolated_codex_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Quota collection must not read the host's ~/.codex sessions."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))


@pytest.fixture(autouse=True)
def close_stores(monkeypatch: pytest.MonkeyPatch):
    """`AgentDispatcher.stop()` leaves SQLite open; close every store a test created."""
    stores: list[DispatcherStore] = []
    init = DispatcherStore.__init__

    def tracking_init(self: DispatcherStore, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        stores.append(self)

    monkeypatch.setattr(DispatcherStore, "__init__", tracking_init)
    yield
    for store in stores:
        store.close()


@pytest.fixture(autouse=True)
def fast_uvicorn_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """uvicorn polls every 100ms while serving and shutting down, which dominates each server test's teardown."""
    sleep = asyncio.sleep
    fast = SimpleNamespace(**{**vars(asyncio), "sleep": lambda delay: sleep(min(delay, 0.01))})
    monkeypatch.setattr(uvicorn.server, "asyncio", fast)


def make_test_config(
    state_dir: Path,
    *,
    max_concurrency: int = 10,
    max_concurrency_per_project: int = 10,
    allow_paid_api: bool = False,
    wait_and_resume_on_rate_limit: bool = True,
    retry_backoff_seconds: float = 0.05,
    claude_binary: str = "claude",
    use_mock_models: bool = True,
) -> DispatcherConfig:
    models: dict[str, ModelConfig] = {}
    mocked = [
        ("claude-fable-5-2", "design/rca"),
        ("claude-opus-5-6", "complex-impl/review"),
        ("claude-sonnet-5-6", "impl/test"),
    ]
    for canonical, role in mocked if use_mock_models else []:
        models[canonical] = ModelConfig(
            name=canonical,
            provider="mock",
            model_id=canonical,
            canonical_model_id=canonical,
            role=role,
            enabled=True,
            billing_mode="subscription",
        )
    if not use_mock_models:
        models["claude-sonnet-5-6"] = ModelConfig(
            name="claude-sonnet-5-6",
            provider="claude_code",
            model_id="claude-sonnet-5-6",
            canonical_model_id="claude-sonnet-5-6",
            role="impl/test",
            enabled=True,
            billing_mode="subscription",
            requires_auth_method="claude.ai",
            allowed_api_providers=("firstParty",),
        )

    models["claude-api-sonnet"] = ModelConfig(
        name="claude-api-sonnet",
        provider="claude_api",
        model_id="claude-sonnet-5-6",
        canonical_model_id="claude-sonnet-5-6",
        role="paid api",
        enabled=False,
        billing_mode="api_payg",
        api_key_env="ANTHROPIC_API_KEY",
    )
    models["deepseek-reasoner"] = ModelConfig(
        name="deepseek-reasoner",
        provider="deepseek",
        model_id="deepseek-reasoner",
        canonical_model_id="deepseek-reasoner",
        role="future low-cost",
        enabled=False,
        billing_mode="api_payg",
        api_key_env="DEEPSEEK_API_KEY",
    )

    return DispatcherConfig(
        state_dir=state_dir,
        max_concurrency=max_concurrency,
        max_concurrency_limit=20,
        max_concurrency_per_project=max_concurrency_per_project,
        default_timeout_seconds=30,
        default_max_retries=1,
        retry_backoff_seconds=retry_backoff_seconds,
        poll_interval_seconds=0.05,
        telemetry=TelemetryConfig(
            passive_only=True, ai_summary_enabled=False, collect_agy_usage=False, quota_sample_interval_seconds=0
        ),
        billing=BillingPolicy(
            prefer_subscription=True,
            allow_paid_api=allow_paid_api,
            allow_auto_fallback_to_paid=False,
            stop_on_usage_limit=True,
            wait_and_resume_on_rate_limit=wait_and_resume_on_rate_limit,
            subscription_fixed_monthly_usd={"claude_code": 200.0, "antigravity": None},
        ),
        pricing_reference={
            "claude-sonnet-5-6": ModelPricing(input=3.0, output=15.0, cache_read=0.3, cache_creation=3.75),
            "claude-opus-5-6": ModelPricing(input=15.0, output=75.0, cache_read=1.5, cache_creation=18.75),
            "claude-fable-5-2": ModelPricing(input=15.0, output=75.0, cache_read=1.5, cache_creation=18.75),
        },
        updates=UpdatesConfig(enabled=False),  # /api/overview would otherwise start a real download.
        claude_code=ClaudeCodeConfig(binary=claude_binary, graceful_shutdown_seconds=1),
        models=models,
    )


def make_mock_registry(
    cfg: DispatcherConfig,
    default_behavior: MockBehavior | None = None,
    behaviors_by_task: dict[str, MockBehavior] | None = None,
) -> tuple[AdapterRegistry, MockAdapter]:
    reg = AdapterRegistry()
    mock = MockAdapter(cfg, default_behavior=default_behavior, behaviors_by_task=behaviors_by_task)
    reg.register(mock)
    reg.register(ClaudeCodeAdapter(cfg))
    reg.register(ClaudeApiAdapter(cfg))
    reg.register(DeepSeekAdapter(cfg))
    return reg, mock


def make_dispatcher(
    state_dir: Path,
    *,
    default_behavior: MockBehavior | None = None,
    behaviors: dict[str, MockBehavior] | None = None,
    **config: Any,
) -> tuple[AgentDispatcher, MockAdapter]:
    cfg = make_test_config(state_dir, **config)
    registry, mock = make_mock_registry(cfg, default_behavior, behaviors)
    return AgentDispatcher(cfg, registry=registry), mock


@pytest.fixture
def dispatcher(tmp_path: Path) -> AgentDispatcher:
    """A mock-backed dispatcher that is never started: submitted tasks stay queued."""
    return make_dispatcher(tmp_path / "state")[0]


@asynccontextmanager
async def running(disp: AgentDispatcher) -> AsyncIterator[AgentDispatcher]:
    await disp.start()
    try:
        yield disp
    finally:
        await disp.stop()


async def wait_for_statuses(
    dispatcher: AgentDispatcher,
    task_ids: list[str],
    *,
    stop_states: set[TaskStatus] | None = None,
    timeout: float = 15.0,
) -> dict[str, dict]:
    target = stop_states or set(TERMINAL_STATUSES)
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        statuses = {tid: dispatcher.get_task_status(tid) for tid in task_ids}
        if all(TaskStatus(s["status"]) in target for s in statuses.values()):
            return statuses
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"Timed out waiting for tasks: { {k: v['status'] for k, v in statuses.items()} }")
        await asyncio.sleep(0.02)


def make_spec(repo: Path, task_id: str = "t1", **overrides: Any) -> TaskSpec:
    values: dict[str, Any] = dict(
        task_id=task_id,
        purpose="p",
        background="",
        scope=[],
        prohibitions=[],
        acceptance_criteria=[],
        test_requirements=[],
        expected_deliverables=[],
        model="claude-sonnet-5-6",
        repo_path=str(repo),
    )
    values.update(overrides)
    return TaskSpec(**values)


@asynccontextmanager
async def serve(disp: AgentDispatcher, port: int = 0) -> AsyncIterator[str]:
    """A real uvicorn server: ASGITransport supports neither WebSockets nor endless SSE streams."""
    app, _ = create_http_app(disp.config, dispatcher=disp, manage_lifecycle=False)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=0)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    async with asyncio.timeout(5):
        while not server.started:
            await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


def asgi_client(disp: AgentDispatcher) -> httpx.AsyncClient:
    app, _ = create_http_app(disp.config, dispatcher=disp, manage_lifecycle=False)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8798")


def mcp_result(out: Any) -> dict[str, Any]:
    return out[1] if isinstance(out, tuple) else json.loads(out.content[0].text)


def write_fake_claude(path: Path, events: list[dict[str, Any]], *, exit_code: int = 0) -> Path:
    """A `claude` stand-in: subscription auth status, then the given stream-json events.

    It reports API-key auth, or exits 99, if ANTHROPIC_API_KEY reaches it.
    """
    auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max",
            "loginExpiresAt": "2099-01-01T00:00:00Z"}
    stream = "".join(json.dumps(event) + "\n" for event in events)
    path.write_text(
        f"""#!{sys.executable}
import json, os, sys

leaked = bool(os.environ.get("ANTHROPIC_API_KEY"))
if sys.argv[1:3] == ["auth", "status"]:
    # Trailing noise after the JSON object must be tolerated.
    sys.stdout.write(json.dumps({{**{auth!r}, **({{"authMethod": "api_key"}} if leaked else {{}})}}) + "\\nB ")
    sys.exit(0)
_ = sys.stdin.read()
if leaked:
    sys.exit(99)
sys.stdout.write({stream!r})
sys.exit({exit_code})
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path
