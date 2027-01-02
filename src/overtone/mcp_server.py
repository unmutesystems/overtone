"""Local MCP Server 'overtone' exposing asynchronous multi-model coding agent tools.

Automatically proxies to the running Overtone local daemon when healthy so Dispatcher
and GUI share one live scheduler & SSE event stream, and seamlessly falls back to an
embedded AgentDispatcher on the exact same SQLite store if the daemon is not running.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import Any, AsyncIterator, Callable, Iterator
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from overtone.config import DispatcherConfig, load_config
from overtone.dispatcher import AgentDispatcher

logger = logging.getLogger("overtone.mcp")


PROFILES = ("full", "artifacts")
_ARTIFACT_TOOLS = frozenset({"publish_artifact", "get_artifact", "list_artifacts"})

_FULL_INSTRUCTIONS = (
    "Overtone asynchronous local dispatcher for delegating design, implementation, review, and testing "
    "tasks to Claude, Codex, and Gemini subagents on the user's own subscriptions. "
    "Delegate by default: act as the orchestrator and delegate implementation, bug fixes, test writing, "
    "investigation, and review, which puts those subscriptions to use and preserves your own context and quota. "
    "Work directly only on questions or quick checks that change no code, and on trivial edits of a few lines "
    "with no logic change or new tests. Anything more, even in one or two files, goes to lightweight delegation "
    "(use_worktree=false); when in doubt, delegate. "
    "The model catalog and each model's routing role are the user's settings and can change at any time, so call "
    "list_models before choosing: pick from its available_models the model whose role best fits the task, and pass "
    "its official model ID. A model the user named takes precedence. Within those roles, balance work across "
    "providers, and prefer a different provider for review or a second opinion than for implementation. submit_task fails at once with MODEL_DISABLED "
    "or AUTH_REJECTED and lists 'Available models: ...' when the model cannot run; choose another one from that "
    "list, or ask the user if they had named the model themselves. "
    "Paid API use is never allowed without explicit user approval. Lightweight execution "
    "(use_worktree=false, no merge overhead; read_only=true for reviews and investigation) is the default; "
    "use an isolated Git worktree (use_worktree=true) for parallel, large, or high-risk work, or to protect "
    "uncommitted changes. "
    "Subagents have no external MCP servers by default; pass allow_mcp=True to submit_task when the task needs "
    "them (e.g. research in Notion). Subagents also cannot push, open pull requests, release, or deploy by default. "
    "When the user has approved or explicitly requested such an operation and it is heavy (e.g. writing and opening a "
    "pull request, or a release or deploy with long logs), delegate it with allow_remote=True and state the exact "
    "operations and target branch in the task; run a light one-command push or merge yourself. Never change a remote "
    "without the user's approval.\n\n"
    "Artifacts: use publish_artifact to show the user an explanation, diagram, or verification form in the "
    "Overtone GUI and give them the returned url. Read their answers and attachments with get_artifact, and "
    "find earlier artifacts with list_artifacts."
)
_ARTIFACTS_INSTRUCTIONS = (
    "Overtone Artifacts: show the user explanations, diagrams, and verification forms in the Overtone GUI.\n"
    "1. Call publish_artifact (markdown, html, or svg) and give the user the returned url. Set "
    "requires_response=True when you need an answer.\n"
    "2. When you run in an Overtone terminal, the artifact is linked to it, and the user's feedback arrives there "
    "as a message starting with 'Artifact response received for <artifact_id>'. End your turn and wait for it "
    "instead of polling.\n"
    "3. Call get_artifact with that artifact_id to read the full response, including attachments (open each "
    "local_path), then proceed.\n"
    "Use list_artifacts to find earlier artifacts or those still awaiting a response (pending_only=True)."
)
_SUBAGENT_INSTRUCTIONS = "Overtone tools are not available inside an Overtone subagent. Do the work yourself."


def _is_subagent() -> bool:
    return os.environ.get("OVERTONE_SUBAGENT", "").strip().lower() in ("1", "true", "yes")


def _configure_stderr_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )


async def _daemon_request(
    base_url: str,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any] | None:
    """Attempt a request against the running local Overtone daemon; return None if daemon unreachable.

    A write that times out is raised instead: the daemon may still complete it, so running it embedded as well
    could create the task twice.
    """
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
            resp = await client.request(method, path, json=json_body, params=params)
            if resp.status_code >= 400:
                payload = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
                raise ValueError(payload.get("error") or f"Daemon returned HTTP {resp.status_code}")
            return resp.json()
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return None
    except httpx.TimeoutException as exc:
        if method == "GET":
            return None
        raise ToolError(
            f"The Overtone daemon did not answer within {timeout:.0f}s. The request may still take effect: "
            "check list_tasks before repeating it."
        ) from exc


# The daemon may have to run the login checks of every vendor CLI before it answers.
AUTH_CHECK_TIMEOUT_SECONDS = 90.0
# Text returned to the orchestrator is capped to keep its context small.
MAX_MCP_CONTENT_CHARS = 20_000


async def _artifact_request(
    base_url: str,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Like _daemon_request, but None (use embedded) only if unreachable or too old to know artifacts.

    A timeout is raised rather than falling back, so a slow publish is never stored twice.
    """
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
            resp = await client.request(method, path, json=json_body, params=params)
    except httpx.ConnectError:
        return None
    if not resp.headers.get("content-type", "").startswith("application/json"):
        # An older daemon answers with its SPA page (GET) or a plain-text 405 (POST).
        if resp.status_code in (200, 404, 405):
            return None
        raise ValueError(f"Daemon returned HTTP {resp.status_code}")
    payload = resp.json()
    if resp.status_code >= 400:
        raise ValueError(payload.get("error") or f"Daemon returned HTTP {resp.status_code}")
    return payload


@contextmanager
def _visible_errors() -> Iterator[None]:
    """Let the client read why a request was refused; MCP hides the message of anything but a ToolError."""
    try:
        yield
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def _sanitize_session_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")[:32]


def _new_session_id() -> str:
    """Short ID shared by every task submitted through one MCP server instance.

    Derived from the Antigravity Conversation ID when present, so a resumed conversation keeps its ID.
    """
    override = _sanitize_session_id(os.environ.get("OVERTONE_SESSION_ID", ""))
    conversation = re.sub(r"[^A-Za-z0-9]+", "", os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""))[:8]
    return override or conversation or uuid.uuid4().hex[:6]


def create_mcp_server(
    config: DispatcherConfig | None = None,
    dispatcher: AgentDispatcher | None = None,
    *,
    enable_daemon_proxy: bool = True,
    profile: str = "full",
) -> tuple[MCPServer, AgentDispatcher]:
    """Build the server for a profile: 'full' has every tool, 'artifacts' only the Artifact tools.

    Inside an Overtone subagent no tools are registered, so it can neither delegate again nor publish.
    """
    if profile not in PROFILES:
        raise ValueError(f"Unknown MCP profile '{profile}'. Available: {', '.join(PROFILES)}")
    subagent = _is_subagent()
    cfg = config or load_config()
    disp = dispatcher or AgentDispatcher(cfg)
    base_url = cfg.server.local_base_url
    session_id = _new_session_id()

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[dict[str, Any]]:
        # Only a server that can submit tasks may take over scheduling them.
        if profile == "full" and not subagent:
            await disp.start()
        try:
            yield {"dispatcher": disp}
        finally:
            await disp.stop()

    if subagent:
        instructions = _SUBAGENT_INSTRUCTIONS
    else:
        instructions = _FULL_INSTRUCTIONS if profile == "full" else _ARTIFACTS_INSTRUCTIONS
    mcp = MCPServer(
        name="overtone",
        title="Overtone Artifacts" if profile == "artifacts" else "Overtone Multi-Model Coding Agent Dispatcher",
        instructions=instructions,
        lifespan=lifespan,
    )

    def tool(fn: Callable[..., Any]) -> Callable[..., Any]:
        """Register fn unless the profile or the subagent guard leaves it out."""
        if not subagent and (profile == "full" or fn.__name__ in _ARTIFACT_TOOLS):
            mcp.tool()(fn)
        return fn

    @tool
    async def submit_task(
        purpose: str,
        repo_path: str,
        model: str = "claude-sonnet-5-6",
        title: str = "",
        project_name: str = "",
        background: str = "",
        scope: list[str] | None = None,
        prohibitions: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        test_requirements: list[str] | None = None,
        expected_deliverables: list[str] | None = None,
        base_ref: str = "HEAD",
        read_only: bool = False,
        use_worktree: bool | None = None,
        effort: str | None = None,
        timeout_seconds: int | None = None,
        max_retries: int | None = None,
        parent_agent_id: str = "neon",
        external_project_id: str | None = None,
        external_task_id: str | None = None,
        human_effort_minutes: float | None = None,
        orchestrator_session_id: str | None = None,
        allow_mcp: bool = False,
        allow_remote: bool = False,
    ) -> dict[str, Any]:
        """Register a structured task specification and start asynchronous execution.

        Leave parent_agent_id at its default to get a per-session orchestrator ID
        ('{project}#{session}', shared across branches). Pass orchestrator_session_id (e.g. the first 8 characters
        of your Conversation ID) to keep conversations distinct and to resume under the same ID.

        allow_mcp=True lets the subagent use the user's external MCP servers (e.g. Notion), including their
        write tools, without asking. Overtone's own tools stay unavailable to it. Follow-ups inherit the setting.

        allow_remote=True lets the subagent run the remote operations the task explicitly states (git push, pull
        request, release, deploy). Use it only when the user has approved or requested them, and name the operations
        and target branch in the task. Force pushes stay forbidden. It cannot be combined with read_only=True.
        Follow-ups inherit the setting.
        """
        payload = {
            "purpose": purpose,
            "repo_path": repo_path,
            "model": model,
            "title": title,
            "project_name": project_name,
            "background": background,
            "scope": scope,
            "prohibitions": prohibitions,
            "acceptance_criteria": acceptance_criteria,
            "test_requirements": test_requirements,
            "expected_deliverables": expected_deliverables,
            "base_ref": base_ref,
            "read_only": read_only,
            "use_worktree": use_worktree,
            "effort": effort,
            "timeout_seconds": timeout_seconds,
            "max_retries": max_retries,
            "parent_agent_id": parent_agent_id,
            "external_project_id": external_project_id,
            "external_task_id": external_task_id,
            "human_effort_minutes": human_effort_minutes,
            "orchestrator_session_id": _sanitize_session_id(orchestrator_session_id or "") or session_id,
        }
        # Omitted when False so a daemon that predates the option still accepts the task. When True, such a
        # daemon's error is raised rather than running the task without the option.
        opt_ins = {"allow_mcp": allow_mcp, "allow_remote": allow_remote}
        payload.update({name: True for name, enabled in opt_ins.items() if enabled})
        with _visible_errors():
            if enable_daemon_proxy:
                try:
                    try:
                        proxied = await _daemon_request(
                            base_url, "POST", "/api/tasks", json_body=payload, timeout=AUTH_CHECK_TIMEOUT_SECONDS
                        )
                    except ValueError as exc:
                        if "orchestrator_session_id" not in str(exc):
                            raise
                        # A daemon started before this field existed rejects it; submit without.
                        legacy = {k: v for k, v in payload.items() if k != "orchestrator_session_id"}
                        proxied = await _daemon_request(
                            base_url, "POST", "/api/tasks", json_body=legacy, timeout=AUTH_CHECK_TIMEOUT_SECONDS
                        )
                except ValueError as exc:
                    unknown = next((n for n in opt_ins if f"unexpected keyword argument '{n}'" in str(exc)), None)
                    if unknown is None:
                        raise
                    # Only a ToolError's message reaches the client.
                    raise ToolError(
                        f"The running Overtone daemon predates {unknown}; restart it and submit again. ({exc})"
                    ) from exc
                if proxied is not None:
                    return proxied
            return await disp.submit_task(**payload)

    @tool
    async def list_tasks(
        status: str | None = None,
        model: str | None = None,
        project: str | None = None,
        external_task_id: str | None = None,
        external_project_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List registered tasks and their current execution statuses."""
        tasks = disp.list_tasks(
            status=status,
            model=model,
            project=project,
            external_task_id=external_task_id,
            external_project_id=external_project_id,
            limit=limit,
        )
        return {"count": len(tasks), "tasks": tasks}

    @tool
    async def get_task_status(task_id: str) -> dict[str, Any]:
        """Get detailed status, worktree/branch info, retry count, and passive telemetry summary for a task."""
        detail = disp.get_task_status(task_id)
        # Keep MCP response lean per Telemetry cost constraints (never dump raw logs into orchestrator context!)
        return {
            "task_id": detail["task_id"],
            "project_name": detail["project_name"],
            "title": detail["title"],
            "status": detail["status"],
            "model_requested": detail["model_requested"],
            "model_used": detail["model_used"],
            "provider": detail["provider"],
            "auth_method": detail["auth_method"],
            "billing_mode": detail["billing_mode"],
            "worktree_path": detail["worktree_path"],
            "branch_name": detail["branch_name"],
            "latest_activity": detail["latest_activity"],
            "rate_limit_reset_at": detail["rate_limit_reset_at"],
            "retry_count": detail["retry_count"],
            "error_code": detail["error_code"],
            "error_message": detail["error_message"],
            "created_at": detail["created_at"],
            "started_at": detail["started_at"],
            "finished_at": detail["finished_at"],
            "recent_events": [
                {"event_type": e["event_type"], "message": e["message"], "created_at": e["created_at"]}
                for e in detail["events"][-10:]
            ],
        }

    @tool
    async def get_result(task_id: str) -> dict[str, Any]:
        """Retrieve the structured deliverable (summary, changed files, commits, tests, concerns, usage)."""
        return disp.get_result(task_id)

    @tool
    async def send_instruction(
        task_id: str,
        instruction: str,
        model: str | None = None,
        additional_acceptance_criteria: list[str] | None = None,
        timeout_seconds: int | None = None,
        external_task_id: str | None = None,
    ) -> dict[str, Any]:
        """Register a follow-up instruction or revision task linked to an existing task and its worktree.

        The existing task must have finished (or been cancelled) first.
        """
        body = {
            "instruction": instruction,
            "model": model,
            "additional_acceptance_criteria": additional_acceptance_criteria,
            "timeout_seconds": timeout_seconds,
            "external_task_id": external_task_id,
        }
        with _visible_errors():
            if enable_daemon_proxy:
                proxied = await _daemon_request(
                    base_url,
                    "POST",
                    f"/api/agents/{task_id}/instruction",
                    json_body=body,
                    timeout=AUTH_CHECK_TIMEOUT_SECONDS,
                )
                if proxied is not None:
                    return proxied
            return await disp.send_instruction(task_id=task_id, **body)

    @tool
    async def cancel_task(task_id: str) -> dict[str, Any]:
        """Cancel a queued, waiting, rate-limited, or running task cleanly."""
        if enable_daemon_proxy:
            proxied = await _daemon_request(base_url, "POST", f"/api/agents/{task_id}/cancel")
            if proxied is not None:
                return proxied
        return await disp.cancel_task(task_id)

    @tool
    async def retry_task(task_id: str, force: bool = False) -> dict[str, Any]:
        """Retry a failed/timed-out/cancelled task. Refuses usage-limit tasks unless force=True."""
        if enable_daemon_proxy:
            proxied = await _daemon_request(
                base_url, "POST", f"/api/agents/{task_id}/retry", json_body={"force": force}
            )
            if proxied is not None:
                return proxied
        return await disp.retry_task(task_id, force=force)

    @tool
    async def resume_task(task_id: str) -> dict[str, Any]:
        """Resume a rate-limited task back to the queue without switching billing mode."""
        if enable_daemon_proxy:
            proxied = await _daemon_request(base_url, "POST", f"/api/agents/{task_id}/resume")
            if proxied is not None:
                return proxied
        return await disp.resume_task(task_id)

    @tool
    async def get_usage(include_live_auth: bool = True) -> dict[str, Any]:
        """Get aggregated usage/cost records, Antigravity quota, and subscription auth status."""
        return await disp.get_usage(include_live_auth=include_live_auth)

    @tool
    async def list_models(check_auth: bool = True, refresh: bool = False) -> dict[str, Any]:
        """List models with role, ON/OFF state, billing mode, and login status. Call this before choosing a model.

        Choose only from available_models: those switched on, installed, signed in, and on the user's plan.
        Each model's role is the user's current routing policy (config.yaml plus edits made in the GUI).
        Login checks are cached briefly; pass refresh=True after the user has signed in again.
        """
        if enable_daemon_proxy:
            params = {"check_auth": str(check_auth).lower(), "refresh": str(refresh).lower()}
            proxied = await _daemon_request(
                base_url, "GET", "/api/models", params=params, timeout=AUTH_CHECK_TIMEOUT_SECONDS
            )
            if proxied is not None:
                return proxied
        return await disp.list_models(check_auth=check_auth, refresh=refresh)

    @tool
    async def publish_artifact(
        title: str,
        content: str,
        format: str = "markdown",
        project_name: str = "",
        requires_response: bool = False,
        task_id: str | None = None,
        interactive: bool = False,
        terminal_id: str | None = None,
    ) -> dict[str, Any]:
        """Publish an explanation, diagram, or verification guide for the user to view in the Overtone GUI.

        format is 'markdown', 'html', or 'svg'. No external resources or network access (inline CSS/JS,
        data:/blob: images only); SVG runs no scripts.
        HTML may run scripts and build its own form with these async calls:
          window.overtone.submit(anyJson, {decision?: 'ok'|'ng'|'comment', comment?, files?: File[]})
          window.overtone.uploadFile(file) -> {file_id, filename, local_path, ...}  (10MB per file)
          window.overtone.getResponses() -> earlier responses
        Without a decision, a submit has decision 'submitted'. Set interactive=True for such a form
        (the built-in OK/NG form is then collapsed).
        Set requires_response=True to ask for an answer, then read it with get_artifact.
        Give the user the returned url.
        terminal_id links the artifact to a terminal; it defaults to the one you are running in.
        """
        payload = {
            "title": title,
            "content": content,
            "format": format,
            "project_name": project_name,
            "requires_response": requires_response,
            "task_id": task_id,
        }
        if interactive:
            # Omitted when False so a daemon that predates the option still accepts the publish.
            payload["interactive"] = True
        terminal_id = terminal_id or os.environ.get("OVERTONE_TERMINAL_ID") or None
        if terminal_id:
            payload["terminal_id"] = terminal_id
        artifact = None
        if enable_daemon_proxy:
            try:
                artifact = await _artifact_request(base_url, "POST", "/api/artifacts", json_body=payload)
            except ValueError as exc:
                if "unexpected keyword argument 'terminal_id'" not in str(exc):
                    raise
                # A daemon that predates terminal links: publish without one.
                unlinked = {k: v for k, v in payload.items() if k != "terminal_id"}
                artifact = await _artifact_request(base_url, "POST", "/api/artifacts", json_body=unlinked)
        if artifact is None:
            artifact = disp.publish_artifact(**payload)
        return {k: artifact[k] for k in ("artifact_id", "url", "local_url", "status")}

    @tool
    async def get_artifact(artifact_id: str, include_content: bool = True) -> dict[str, Any]:
        """Get an artifact and all user responses (OK/NG/comment, and the raw JSON `payload` of custom forms).

        Each attachment and each entry of `files` (window.overtone.uploadFile) has a local_path:
        use Read on it to view the user's screenshot or file.
        """
        artifact = None
        if enable_daemon_proxy:
            artifact = await _artifact_request(base_url, "GET", f"/api/artifacts/{quote(artifact_id, safe='')}")
        if artifact is None:
            artifact = disp.get_artifact(artifact_id)
        content = artifact.pop("content")
        if include_content:
            artifact["content"] = content[:MAX_MCP_CONTENT_CHARS]
            artifact["content_truncated"] = len(content) > MAX_MCP_CONTENT_CHARS
        return artifact

    @tool
    async def list_artifacts(
        project: str | None = None,
        pending_only: bool = False,
        limit: int = 50,
        terminal_id: str | None = None,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        """List artifacts (newest first). pending_only keeps those still awaiting an OK/NG verdict or submission.

        Archived artifacts are left out unless include_archived=True.
        """
        if enable_daemon_proxy:
            params: dict[str, Any] = {"pending_only": str(pending_only).lower(), "limit": limit}
            if project:
                params["project"] = project
            if terminal_id:
                params["terminal_id"] = terminal_id
            if include_archived:
                params["include_archived"] = "true"
            proxied = await _artifact_request(base_url, "GET", "/api/artifacts", params=params)
            if proxied is not None:
                if terminal_id:
                    # A daemon that predates terminal links ignores the parameter.
                    items = [a for a in proxied["artifacts"] if a.get("terminal_id") == terminal_id]
                    return {"count": len(items), "artifacts": items}
                return proxied
        items = disp.list_artifacts(
            project=project,
            pending_only=pending_only,
            limit=limit,
            terminal_id=terminal_id,
            include_archived=include_archived,
        )
        return {"count": len(items), "artifacts": items}

    return mcp, disp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the Overtone MCP stdio server")
    parser.add_argument("--profile", choices=PROFILES, default="full", help="Tools to expose (default: full)")
    args = parser.parse_args(argv)
    _configure_stderr_logging()
    mcp, _ = create_mcp_server(profile=args.profile)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
