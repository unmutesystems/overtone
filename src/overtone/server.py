"""Overtone HTTP API, SSE real-time stream, and static React GUI server (binds localhost only by default)."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable
from urllib.parse import unquote, urlsplit

import uvicorn
from starlette.applications import Starlette
from starlette.requests import HTTPConnection, Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket

from overtone import APP_NAME, __version__
from overtone.cleanup import get_storage_summary, run_storage_cleanup
from overtone.config import PACKAGE_DIR, DispatcherConfig, load_config
from overtone.dispatcher import AgentDispatcher
from overtone.models import utc_now_iso
from overtone.terminals import (
    CwdNotFoundError,
    browse_directories,
    classify_peek_file,
    create_directory,
    delete_upload,
    detect_presets,
    list_uploads,
    peek_metadata,
    resolve_peek_path,
    resolve_upload,
    upload_file,
    upload_file_stream,
    upload_metadata,
)
from overtone.transcripts import DEFAULT_LIMIT, read_transcript, resolve_terminal_titles
from overtone.updater import (
    UpdateChecker,
    UpdateError,
    read_upgrade_state,
    require_no_active_tasks,
    start_background_upgrade,
)

WEB_DIST_DIR = PACKAGE_DIR / "web_dist"
_UI_BUILD_CACHE: tuple[Path, int, int, str] | None = None
_AGENT_TERMINAL_PRESETS = frozenset({"agy", "claude", "codex"})
_ARTIFACT_NOTIFY_ENTER_DELAY = 0.12
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
logger = logging.getLogger("overtone")


def _clean_terminal_text(value: Any, limit: int) -> str:
    text = _CTRL_CHARS_RE.sub(" ", str(value or "")).strip()
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


async def _notify_artifact_terminal(disp: AgentDispatcher, artifact: dict[str, Any]) -> bool:
    """Send a concise bracketed-paste + Enter prompt to the linked agent terminal after a response."""
    terminal_id = artifact.get("terminal_id")
    session = None
    if isinstance(terminal_id, str) and terminal_id:
        try:
            candidate = disp.terminals.get(terminal_id)
            info = candidate.to_dict()
            if info.get("status") == "running" and info.get("preset") in _AGENT_TERMINAL_PRESETS:
                session = candidate
        except Exception:
            session = None
    if session is None:
        project_name = str(artifact.get("project_name") or "").strip()
        if project_name:
            try:
                matches = [
                    t for t in disp.terminals.list()
                    if t.get("status") == "running"
                    and t.get("preset") in _AGENT_TERMINAL_PRESETS
                    and t.get("project_name") == project_name
                ]
                if len(matches) == 1:
                    terminal_id = matches[0]["terminal_id"]
                    session = disp.terminals.get(terminal_id)
            except Exception:
                session = None
    if session is None:
        return False

    artifact_id = _clean_terminal_text(artifact.get("artifact_id"), 64)
    title = _clean_terminal_text(artifact.get("title"), 80)
    responses = artifact.get("responses") or []
    latest = responses[-1] if isinstance(responses, list) and responses else {}
    decision = _clean_terminal_text(latest.get("decision"), 32)
    comment = _clean_terminal_text(latest.get("comment"), 160)
    attachments = latest.get("attachments") or []
    has_payload = latest.get("payload") is not None

    parts = [f'Artifact response received for {artifact_id} ("{title}")']
    if decision:
        parts.append(f"decision={decision}")
    if comment:
        parts.append(f"comment={json.dumps(comment, ensure_ascii=False)}")
    if attachments:
        parts.append(f"attachments={len(attachments)}")
    if has_payload:
        parts.append("payload=yes")
    message = " · ".join(parts) + f'. Call get_artifact("{artifact_id}") to review and proceed.'
    try:
        session.write(b"\x1b[200~" + message.encode("utf-8") + b"\x1b[201~")
        if _ARTIFACT_NOTIFY_ENTER_DELAY > 0:
            await asyncio.sleep(_ARTIFACT_NOTIFY_ENTER_DELAY)
        session.write(b"\r")
        return True
    except Exception as exc:
        logger.warning("Could not notify terminal %s for artifact %s: %s", terminal_id, artifact_id, exc)
        return False


def _current_ui_build() -> str | None:
    """Short content hash of web_dist/index.html, re-hashed only when stat changes."""
    global _UI_BUILD_CACHE
    index = WEB_DIST_DIR / "index.html"
    try:
        st = index.stat()
    except OSError:
        return None
    if _UI_BUILD_CACHE is not None and _UI_BUILD_CACHE[:3] == (index, st.st_mtime_ns, st.st_size):
        return _UI_BUILD_CACHE[3]
    try:
        digest = hashlib.sha256(index.read_bytes()).hexdigest()[:12]
    except OSError:
        return None
    _UI_BUILD_CACHE = (index, st.st_mtime_ns, st.st_size, digest)
    return digest
# Base64 of the 25 MiB attachment total, plus room for the comment and JSON framing.
MAX_ARTIFACT_BODY_BYTES = 36 * 1024 * 1024
# Only raster images render inline; anything else (HTML, SVG, ...) must not execute on this origin.
INLINE_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


async def _read_json_object(request: Request, *, enforce_limit: bool = True) -> dict[str, Any]:
    """JSON object body with an optional size cap. Requiring the JSON content type blocks cross-site form posts."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise ValueError("INVALID_REQUEST: Content-Type must be application/json.")
    body = bytearray()
    limit = MAX_ARTIFACT_BODY_BYTES if enforce_limit else None
    async for chunk in request.stream():
        body.extend(chunk)
        if limit is not None and len(body) > limit:
            raise ValueError("ATTACHMENT_TOO_LARGE: request body is too large.")
    try:
        data = json.loads(bytes(body))
    except RecursionError as exc:
        raise ValueError("INVALID_REQUEST: JSON is nested too deeply.") from exc
    if not isinstance(data, dict):
        raise ValueError("INVALID_REQUEST: body must be a JSON object.")
    return data


def _query_flag(request: Request, name: str) -> bool:
    return request.query_params.get(name, "").lower() in ("1", "true", "yes")


def _error_response(exc: Exception, status_code: int = 400) -> JSONResponse:
    msg = str(exc)
    code = msg.split(":", 1)[0] if ":" in msg and msg.split(":", 1)[0].isupper() else "ERROR"
    content = {"error": msg, "error_code": code}
    if isinstance(exc, CwdNotFoundError):
        content["cwd"] = exc.cwd
    return JSONResponse(content, status_code=status_code)


def create_http_app(
    config: DispatcherConfig | None = None,
    dispatcher: AgentDispatcher | None = None,
    *,
    manage_lifecycle: bool = True,
) -> tuple[Starlette, AgentDispatcher]:
    cfg = config or load_config()
    disp = dispatcher or AgentDispatcher(cfg)
    updates = UpdateChecker(cfg)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        if manage_lifecycle:
            await disp.start()
        try:
            yield
        finally:
            if manage_lifecycle:
                await disp.stop()

    async def api_health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "name": APP_NAME,
                "version": __version__,
                "host": cfg.server.host,
                "port": cfg.server.port,
                "public_url": cfg.server.public_url,
                "state_dir": str(cfg.state_dir),
            }
        )

    async def api_overview(request: Request) -> JSONResponse:
        check_auth = request.query_params.get("check_auth", "true").lower() != "false"
        data = await disp.get_overview(include_live_auth=check_auth, refresh=_query_flag(request, "refresh"))
        data["ui_build"] = _current_ui_build()
        data["version"] = __version__
        updates.refresh_in_background()
        data["updates"] = updates.summary()
        return JSONResponse(data)

    async def api_patch_concurrency(request: Request) -> JSONResponse:
        if not _is_trusted_request(request, cfg):
            return _error_response(ValueError("FORBIDDEN_ORIGIN: untrusted Origin or Host."), 403)
        try:
            body = await _read_json_object(request)
            if set(body) != {"max_concurrency"}:
                raise ValueError("INVALID_REQUEST: body must be {\"max_concurrency\": <integer>}.")
            return JSONResponse(disp.set_max_concurrency(body["max_concurrency"]))
        except ValueError as exc:
            return _error_response(exc, 413 if "TOO_LARGE" in str(exc) else 400)

    async def api_updates(request: Request) -> JSONResponse:
        if request.query_params.get("refresh", "").lower() in ("1", "true", "yes"):
            if not _is_trusted_request(request, cfg):
                return _error_response(ValueError("FORBIDDEN_ORIGIN: untrusted Origin or Host."), 403)
            if cfg.updates.enabled:
                await asyncio.to_thread(updates.refresh, force=True)
        else:
            updates.refresh_in_background()
        return JSONResponse(updates.details())

    async def api_upgrade(request: Request) -> JSONResponse:
        if not _is_trusted_request(request, cfg):
            return _error_response(ValueError("FORBIDDEN_ORIGIN: untrusted Origin or Host."), 403)
        try:
            if not cfg.updates.enabled:
                raise UpdateError("UPDATES_DISABLED: updates are turned off in the config (updates.enabled).")
            if read_upgrade_state(cfg)["status"] == "running":
                raise UpdateError("UPGRADE_IN_PROGRESS: another upgrade is already running.")
            if not updates.summary()["update_available"]:
                # The cached answer can be hours old.
                await asyncio.to_thread(updates.refresh, force=True)
                if not updates.summary()["update_available"]:
                    raise UpdateError(
                        updates.error() or f"ALREADY_UP_TO_DATE: Overtone v{__version__} is the latest version."
                    )
            require_no_active_tasks(cfg)
            state = start_background_upgrade(cfg, updates.summary()["latest_version"])
        except UpdateError as exc:
            return _error_response(exc, 409 if exc.code in ("ACTIVE_TASKS_RUNNING", "UPGRADE_IN_PROGRESS") else 400)
        return JSONResponse(state, status_code=202)

    async def api_agents(request: Request) -> JSONResponse:
        qp = request.query_params
        items = disp.list_tasks(
            status=qp.get("status") or None,
            model=qp.get("model") or None,
            project=qp.get("project") or None,
            external_task_id=qp.get("external_task_id") or None,
            external_project_id=qp.get("external_project_id") or None,
            limit=int(qp.get("limit", "100")),
        )
        return JSONResponse({"count": len(items), "agents": items})

    async def api_agent_detail(request: Request) -> JSONResponse:
        task_id = request.path_params["task_id"]
        try:
            return JSONResponse(disp.get_task_status(task_id))
        except ValueError as exc:
            return _error_response(exc, 404)

    async def api_agent_result(request: Request) -> JSONResponse:
        task_id = request.path_params["task_id"]
        try:
            return JSONResponse(disp.get_result(task_id))
        except ValueError as exc:
            return _error_response(exc, 404)

    async def api_agent_diff(request: Request) -> JSONResponse:
        task_id = request.path_params["task_id"]
        try:
            return JSONResponse(await disp.get_agent_diff(task_id))
        except ValueError as exc:
            return _error_response(exc, 404)

    async def api_agent_logs(request: Request) -> JSONResponse:
        task_id = request.path_params["task_id"]
        try:
            return JSONResponse(disp.get_agent_log(task_id))
        except ValueError as exc:
            return _error_response(exc, 404)

    async def api_submit_task(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            # MCP servers started before depends_on was removed still send it, normally empty.
            if isinstance(body, dict) and not body.get("depends_on"):
                body.pop("depends_on", None)
            res = await disp.submit_task(**body)
            return JSONResponse(res, status_code=201)
        except (ValueError, TypeError) as exc:
            return _error_response(exc, 400)

    async def api_cancel_agent(request: Request) -> JSONResponse:
        task_id = request.path_params["task_id"]
        try:
            return JSONResponse(await disp.cancel_task(task_id))
        except ValueError as exc:
            return _error_response(exc, 404)

    async def api_retry_agent(request: Request) -> JSONResponse:
        task_id = request.path_params["task_id"]
        force = False
        try:
            if await request.body():
                body = await request.json()
                force = bool(body.get("force", False))
            return JSONResponse(await disp.retry_task(task_id, force=force))
        except ValueError as exc:
            return _error_response(exc, 400)

    async def api_resume_agent(request: Request) -> JSONResponse:
        task_id = request.path_params["task_id"]
        try:
            return JSONResponse(await disp.resume_task(task_id))
        except ValueError as exc:
            return _error_response(exc, 400)

    async def api_send_instruction(request: Request) -> JSONResponse:
        task_id = request.path_params["task_id"]
        try:
            body = await request.json()
            res = await disp.send_instruction(
                task_id=task_id,
                instruction=body["instruction"],
                model=body.get("model"),
                additional_acceptance_criteria=body.get("additional_acceptance_criteria"),
                timeout_seconds=body.get("timeout_seconds"),
                external_task_id=body.get("external_task_id"),
            )
            return JSONResponse(res, status_code=201)
        except (ValueError, KeyError, TypeError) as exc:
            return _error_response(exc, 400)

    async def api_analytics_usage(request: Request) -> JSONResponse:
        qp = request.query_params
        group_by = qp.get("group_by", "model")
        rows = disp.store.query_usage_analytics(
            group_by=group_by,
            since=qp.get("since") or None,
            project=qp.get("project") or None,
            model=qp.get("model") or None,
            provider=qp.get("provider") or None,
            auth_method=qp.get("auth_method") or None,
        )
        return JSONResponse(
            {
                "group_by": group_by,
                "rows": rows,
                "periods": disp.store.get_period_tokens(),
            }
        )

    async def api_analytics_quota_history(_request: Request) -> JSONResponse:
        return JSONResponse(await disp.get_quota_history())

    async def api_analytics_export(request: Request) -> Response:
        fmt = request.query_params.get("format", "json").lower()
        if fmt == "csv":
            csv_data = disp.export_usage_csv()
            return PlainTextResponse(
                csv_data,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="overtone-usage.csv"'},
            )
        rows = disp.store.export_usage_ledger_rows()
        return JSONResponse(
            {"exported_at": __version__, "count": len(rows), "records": rows},
            headers={"Content-Disposition": 'attachment; filename="overtone-usage.json"'},
        )

    async def api_analytics_cost(_request: Request) -> JSONResponse:
        return JSONResponse(await disp.get_cost_analytics())

    async def api_orchestration(request: Request) -> JSONResponse:
        qp = request.query_params
        try:
            orchestrator_limit = qp.get("orchestrator_limit")
            graph = disp.store.get_orchestration_graph(
                limit=int(qp.get("limit", "100")),
                scope=qp.get("scope") or "all",
                projects=qp.getlist("project"),
                q=qp.get("q"),
                orchestrator_limit=None if orchestrator_limit is None else int(orchestrator_limit),
                orchestrator_offset=int(qp.get("orchestrator_offset", "0")),
            )
        except ValueError as exc:
            return _error_response(exc, 400)
        return JSONResponse(graph)

    async def api_list_artifacts(request: Request) -> JSONResponse:
        qp = request.query_params
        try:
            items = disp.list_artifacts(
                project=qp.get("project") or None,
                pending_only=qp.get("pending_only", "false").lower() == "true",
                limit=int(qp.get("limit", "100")),
                terminal_id=qp.get("terminal_id") or None,
                include_archived=qp.get("include_archived", "").lower() in ("1", "true", "yes"),
            )
        except ValueError as exc:
            return _error_response(exc, 400)
        return JSONResponse({"count": len(items), "artifacts": items})

    async def api_publish_artifact(request: Request) -> JSONResponse:
        try:
            body = await _read_json_object(request)
            # The daemon's own OVERTONE_TERMINAL_ID says nothing about the HTTP client.
            if body.get("terminal_id") is None:
                body["terminal_id"] = ""
            return JSONResponse(disp.publish_artifact(**body), status_code=201)
        except (ValueError, TypeError) as exc:
            return _error_response(exc, 413 if "TOO_LARGE" in str(exc) else 400)

    async def api_get_artifact(request: Request) -> JSONResponse:
        try:
            return JSONResponse(disp.get_artifact(request.path_params["artifact_id"]))
        except ValueError as exc:
            return _error_response(exc, 404)

    async def api_patch_artifact(request: Request) -> JSONResponse:
        if not _is_trusted_request(request, cfg):
            return _error_response(ValueError("FORBIDDEN_ORIGIN: untrusted Origin or Host."), 403)
        try:
            body = await _read_json_object(request)
            if set(body) != {"archived"} or not isinstance(body["archived"], bool):
                raise ValueError("INVALID_REQUEST: body must be {\"archived\": true or false}.")
        except ValueError as exc:
            return _error_response(exc, 413 if "TOO_LARGE" in str(exc) else 400)
        try:
            return JSONResponse(disp.set_artifact_archived(request.path_params["artifact_id"], body["archived"]))
        except ValueError as exc:
            return _error_response(exc, 404)

    async def api_delete_artifact(request: Request) -> JSONResponse:
        if not _is_trusted_request(request, cfg):
            return _error_response(ValueError("FORBIDDEN_ORIGIN: untrusted Origin or Host."), 403)
        artifact_id = request.path_params["artifact_id"]
        try:
            freed = disp.store.delete_artifact(artifact_id)
        except ValueError as exc:
            return _error_response(exc, 404)
        _publish_artifact_updated(artifact_id)
        return JSONResponse({"deleted": True, "artifact_id": artifact_id, "freed_bytes": freed})

    def _publish_artifact_updated(artifact_id: str) -> None:
        disp._publish({"kind": "artifact_updated", "artifact_id": artifact_id})

    async def api_storage_summary(_request: Request) -> JSONResponse:
        return JSONResponse(await asyncio.to_thread(get_storage_summary, cfg, disp.store))

    async def api_storage_cleanup(request: Request) -> JSONResponse:
        if not _is_trusted_request(request, cfg):
            return _error_response(ValueError("FORBIDDEN_ORIGIN: untrusted Origin or Host."), 403)
        loop = asyncio.get_running_loop()
        try:
            body = await _read_json_object(request)
            # A misspelt 'dry_run' must not turn a preview into a real deletion.
            unknown = set(body) - {"targets", "older_than_days", "responded_only", "dry_run"}
            if unknown:
                raise ValueError(f"INVALID_REQUEST: unknown fields: {', '.join(sorted(unknown))}.")
            result = await asyncio.to_thread(
                run_storage_cleanup,
                cfg,
                disp.store,
                targets=body.pop("targets", None),
                # SSE queues belong to the event loop, not to the cleanup thread.
                on_artifact_deleted=lambda aid: loop.call_soon_threadsafe(_publish_artifact_updated, aid),
                **body,
            )
        except (ValueError, TypeError) as exc:
            return _error_response(exc, 413 if "TOO_LARGE" in str(exc) else 400)
        return JSONResponse(result)

    async def api_artifact_response(request: Request) -> JSONResponse:
        artifact_id = request.path_params["artifact_id"]
        try:
            body = await _read_json_object(request)
            updated = disp.add_artifact_response(artifact_id, **body)
        except (ValueError, TypeError) as exc:
            msg = str(exc)
            status = 404 if msg.startswith("ARTIFACT_NOT_FOUND") else 413 if "TOO_LARGE" in msg else 400
            return _error_response(exc, status)
        await _notify_artifact_terminal(disp, updated)
        return JSONResponse(updated, status_code=201)

    async def api_upload_artifact_file(request: Request) -> JSONResponse:
        artifact_id = request.path_params["artifact_id"]
        try:
            body = await _read_json_object(request)
            return JSONResponse(disp.upload_artifact_file(artifact_id, **body), status_code=201)
        except (ValueError, TypeError) as exc:
            msg = str(exc)
            status = 404 if msg.startswith("ARTIFACT_NOT_FOUND") else 413 if "TOO_LARGE" in msg else 400
            return _error_response(exc, status)

    async def api_artifact_file(request: Request) -> Response:
        try:
            path = disp.resolve_artifact_file(request.path_params["artifact_id"], request.path_params["filename"])
        except ValueError as exc:
            return _error_response(exc, 404)
        image_type = INLINE_IMAGE_TYPES.get(path.suffix.lower())
        return FileResponse(
            path,
            media_type=image_type or "application/octet-stream",
            filename=path.name,
            content_disposition_type="inline" if image_type else "attachment",
            headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"},
        )

    async def api_models(request: Request) -> JSONResponse:
        check_auth = request.query_params.get("check_auth", "true").lower() != "false"
        return JSONResponse(await disp.list_models(check_auth=check_auth, refresh=_query_flag(request, "refresh")))

    async def api_patch_model(request: Request) -> JSONResponse:
        if not _is_trusted_request(request, cfg):
            return _error_response(ValueError("FORBIDDEN_ORIGIN: untrusted Origin or Host."), 403)
        try:
            body = await _read_json_object(request)
            if (
                not body
                or not set(body) <= {"enabled", "role"}
                or ("enabled" in body and not isinstance(body["enabled"], bool))
                or ("role" in body and not isinstance(body["role"], (str, type(None))))
            ):
                raise ValueError(
                    "INVALID_REQUEST: body must have \"enabled\" (true or false) and/or \"role\" (string or null)."
                )
            return JSONResponse(disp.update_model(request.path_params["model_name"], **body))
        except ValueError as exc:
            return _error_response(exc, 404 if str(exc).startswith("MODEL_UNKNOWN") else 400)

    async def api_reset_models(request: Request) -> JSONResponse:
        if not _is_trusted_request(request, cfg):
            return _error_response(ValueError("FORBIDDEN_ORIGIN: untrusted Origin or Host."), 403)
        try:
            body = await _read_json_object(request)
            if not set(body) <= {"model"} or not isinstance(body.get("model"), (str, type(None))):
                raise ValueError("INVALID_REQUEST: body must be {} or {\"model\": \"<model name>\"}.")
            return JSONResponse(disp.reset_models(body.get("model")))
        except ValueError as exc:
            return _error_response(exc, 404 if str(exc).startswith("MODEL_UNKNOWN") else 400)

    async def api_usage(request: Request) -> JSONResponse:
        include_live_auth = request.query_params.get("include_live_auth", "true").lower() != "false"
        return JSONResponse(await disp.get_usage(include_live_auth=include_live_auth))

    async def api_stream_events(request: Request) -> StreamingResponse:
        """Real-time Server-Sent Events stream combining in-process EventBus and SQLite polling."""
        last_id = int(request.query_params.get("after_id") or disp.store.get_latest_event_id())
        q = disp.subscribe()

        async def event_generator() -> AsyncIterator[str]:
            nonlocal last_id
            try:
                yield f"event: connected\ndata: {json.dumps({'last_event_id': last_id})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    # Check SQLite for any new events (captures external embedded MCP writes too!)
                    new_events = disp.store.get_events_since(after_id=last_id, limit=50)
                    for ev in new_events:
                        last_id = max(last_id, int(ev["id"]))
                        yield f"id: {ev['id']}\nevent: telemetry\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"

                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=1.5)
                        if msg.get("kind") in (
                            "task_updated",
                            "orchestrator_updated",
                            "artifact_updated",
                            "models_updated",
                            "notification",
                        ):
                            yield f"event: {msg['kind']}\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                disp.unsubscribe(q)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def spa_fallback(request: Request) -> Response:
        index = WEB_DIST_DIR / "index.html"
        if index.exists():
            # Allow same-origin iframes (Reader PDF preview) and srcdoc (Artifacts/HTML preview), block external hosts.
            return FileResponse(
                index,
                headers={
                    "Content-Security-Policy": "frame-src 'self'",
                    "Cache-Control": "no-cache",
                },
            )
        return PlainTextResponse(
            "Overtone backend is running, but GUI assets are not built yet. Run: cd web && npm run build",
            status_code=200,
        )

    async def icon_svg(_request: Request) -> Response:
        for candidate in (WEB_DIST_DIR / "icon.svg", PACKAGE_DIR.parent.parent / "web" / "public" / "icon.svg"):
            if candidate.exists():
                return FileResponse(candidate, media_type="image/svg+xml")
        return PlainTextResponse(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 144 144">'
            '<rect x="2" y="2" width="140" height="140" rx="30" fill="#090C12" stroke="#1E293B" stroke-width="3"/>'
            '<g transform="translate(17 20) scale(0.764)">'
            '<path d="M6 114C17 105.1 28 96.25 39 89.96 50 83.66 61 80 72 80s22 3.66 33 9.96C116 96.25 127 105.1 138 114c-11-4.19-22-8.35-33-11.31C94 99.72 83 98 72 98s-22 1.72-33 4.69C28 105.65 17 109.81 6 114Z" fill="#5E6C82"/>'
            '<path d="M22 82c8.33-8.9 16.67-17.75 25-24.04C55.33 51.66 63.67 48 72 48s16.67 3.66 25 9.96C105.33 64.25 113.67 73.1 122 82c-8.33-3.67-16.67-7.31-25-9.9C88.67 69.51 80.33 68 72 68s-16.67 1.51-25 4.1C38.67 74.69 30.33 78.33 22 82Z" fill="#A6B4C8"/>'
            '<path d="M44 50c4.67-7.85 9.33-15.66 14-21.21C62.67 23.23 67.33 20 72 20s9.33 3.23 14 8.79C90.67 34.34 95.33 42.15 100 50c-4.67-2.62-9.33-5.22-14-7.07C81.33 41.08 76.67 40 72 40s-9.33 1.08-14 2.93C53.33 44.78 48.67 47.38 44 50Z" fill="#F1F5F9"/>'
            '</g></svg>',
            media_type="image/svg+xml",
        )

    def _public_static(filename: str, media_type: str):
        async def _handler(_request: Request) -> Response:
            for candidate in (WEB_DIST_DIR / filename, PACKAGE_DIR.parent.parent / "web" / "public" / filename):
                if candidate.exists():
                    return FileResponse(candidate, media_type=media_type)
            return PlainTextResponse("Not Found", status_code=404)

        return _handler

    routes: list[Any] = [
        Route("/icon.svg", icon_svg),
        Route("/favicon.ico", _public_static("favicon.ico", "image/x-icon")),
        Route("/icon-192.png", _public_static("icon-192.png", "image/png")),
        Route("/icon-512.png", _public_static("icon-512.png", "image/png")),
        Route("/apple-touch-icon.png", _public_static("apple-touch-icon.png", "image/png")),
        Route("/manifest.webmanifest", _public_static("manifest.webmanifest", "application/manifest+json")),
        Route("/api/health", api_health),
        Route("/api/overview", api_overview),
        Route("/api/system/concurrency", api_patch_concurrency, methods=["PATCH"]),
        Route("/api/system/updates", api_updates),
        Route("/api/system/upgrade", api_upgrade, methods=["POST"]),
        Route("/api/agents", api_agents),
        Route("/api/agents/{task_id}", api_agent_detail),
        Route("/api/agents/{task_id}/result", api_agent_result),
        Route("/api/agents/{task_id}/diff", api_agent_diff),
        Route("/api/agents/{task_id}/logs", api_agent_logs),
        Route("/api/agents/{task_id}/cancel", api_cancel_agent, methods=["POST"]),
        Route("/api/agents/{task_id}/retry", api_retry_agent, methods=["POST"]),
        Route("/api/agents/{task_id}/resume", api_resume_agent, methods=["POST"]),
        Route("/api/agents/{task_id}/instruction", api_send_instruction, methods=["POST"]),
        Route("/api/tasks", api_submit_task, methods=["POST"]),
        Route("/api/analytics/usage", api_analytics_usage),
        Route("/api/analytics/usage/export", api_analytics_export),
        Route("/api/analytics/cost", api_analytics_cost),
        Route("/api/analytics/quota-history", api_analytics_quota_history),
        Route("/api/orchestration", api_orchestration),
        Route("/api/artifacts", api_list_artifacts),
        Route("/api/artifacts", api_publish_artifact, methods=["POST"]),
        Route("/api/artifacts/{artifact_id}", api_get_artifact),
        Route("/api/artifacts/{artifact_id}", api_patch_artifact, methods=["PATCH"]),
        Route("/api/artifacts/{artifact_id}", api_delete_artifact, methods=["DELETE"]),
        Route("/api/storage/summary", api_storage_summary),
        Route("/api/storage/cleanup", api_storage_cleanup, methods=["POST"]),
        Route("/api/artifacts/{artifact_id}/responses", api_artifact_response, methods=["POST"]),
        Route("/api/artifacts/{artifact_id}/files", api_upload_artifact_file, methods=["POST"]),
        Route("/api/artifacts/{artifact_id}/files/{filename:path}", api_artifact_file),
        Route("/api/models", api_models),
        Route("/api/models/reset", api_reset_models, methods=["POST"]),
        Route("/api/models/{model_name}", api_patch_model, methods=["PATCH"]),
        Route("/api/usage", api_usage),
        Route("/api/stream/events", api_stream_events),
    ]
    routes.extend(_remote_client_routes(cfg, disp))

    if (WEB_DIST_DIR / "assets").exists():
        routes.append(Mount("/assets", app=StaticFiles(directory=str(WEB_DIST_DIR / "assets")), name="assets"))

    routes.append(Route("/", spa_fallback))
    routes.append(Route("/{path:path}", spa_fallback))

    app = Starlette(routes=routes, lifespan=lifespan)
    return app, disp


# --- Remote clients (Chrome PWA): PTY terminals, uploads, notification hook ---------------------------

_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1"}


def _is_trusted_request(conn: HTTPConnection, cfg: DispatcherConfig) -> bool:
    """Reject cross-site pages (WebSockets ignore same-origin policy) and DNS-rebound Host names.

    Clients without an Origin header (curl hooks and other non-browser clients) are accepted: this is not authentication.
    """
    host_header = conn.headers.get("host", "")
    public_host = urlsplit(cfg.server.public_url).hostname
    try:
        host = urlsplit(f"//{host_header}").hostname or ""
        if host not in _LOOPBACK_NAMES | {public_host, cfg.server.host}:
            ipaddress.ip_address(host)  # IP literals cannot be DNS-rebound.
        origin = conn.headers.get("origin")
        if origin is None:
            return True
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https"):
            return False
        return parsed.netloc == host_header or parsed.hostname in _LOOPBACK_NAMES | {public_host}
    except ValueError:
        return False


def _remote_client_routes(cfg: DispatcherConfig, disp: AgentDispatcher) -> list[Any]:
    terminals = disp.terminals

    def guarded(handler: Callable[[Request], Any]) -> Callable[[Request], Any]:
        async def _wrapped(request: Request) -> Response:
            if not _is_trusted_request(request, cfg):
                return _error_response(ValueError("FORBIDDEN_ORIGIN: untrusted Origin or Host."), 403)
            try:
                return await handler(request)
            except (ValueError, TypeError) as exc:
                msg = str(exc)
                if msg.startswith("ACCESS_DENIED"):
                    status = 403
                elif msg.startswith(("TERMINAL_NOT_FOUND", "CONVERSATION_NOT_FOUND", "UPLOAD_NOT_FOUND", "NOT_FOUND")):
                    status = 404
                elif msg.startswith("ALREADY_EXISTS"):
                    status = 409
                else:
                    status = 413 if "TOO_LARGE" in msg else 400
                return _error_response(exc, status)

        return _wrapped

    async def api_terminals(request: Request) -> Response:
        if request.method != "POST":
            await terminals.refresh_branches()
            items = terminals.list()
            titles = await asyncio.to_thread(resolve_terminal_titles, items)
            for item in items:
                item["conversation_title"] = titles.get(item["terminal_id"])
            # 'server_time' lets clients judge 'last_output_at' without trusting their own clock.
            return JSONResponse(
                {
                    "count": len(items),
                    "terminals": items,
                    "available_presets": detect_presets(cfg),
                    "server_time": utc_now_iso(),
                }
            )
        body = await _read_json_object(request)
        session = terminals.create(**body)
        await session.refresh_branch()
        return JSONResponse(session.to_dict(), status_code=201)

    async def api_terminal_directories(request: Request) -> Response:
        if request.method == "POST":
            body = await _read_json_object(request)
            created = await asyncio.to_thread(create_directory, body.get("parent"), body.get("name"))
            return JSONResponse(created, status_code=201)
        show_hidden = request.query_params.get("show_hidden", "").lower() in ("1", "true", "yes")
        listing = await asyncio.to_thread(
            browse_directories, request.query_params.get("path"), show_hidden=show_hidden
        )
        return JSONResponse(listing)

    async def api_close_terminal(request: Request) -> Response:
        return JSONResponse(await terminals.close(request.path_params["terminal_id"]))

    async def api_rename_terminal(request: Request) -> Response:
        body = await _read_json_object(request)
        session = terminals.rename(request.path_params["terminal_id"], body.get("title"))
        return JSONResponse(session.to_dict())

    async def api_resize_terminal(request: Request) -> Response:
        session = terminals.get(request.path_params["terminal_id"])
        body = await _read_json_object(request)
        session.resize(body.get("cols"), body.get("rows"))
        return JSONResponse(session.to_dict())

    async def api_terminal_transcript(request: Request) -> Response:
        info = terminals.get(request.path_params["terminal_id"]).to_dict()
        try:
            limit = int(request.query_params.get("limit", DEFAULT_LIMIT))
        except ValueError:
            raise ValueError("INVALID_REQUEST: 'limit' must be an integer.") from None
        result = await asyncio.to_thread(
            read_transcript,
            info["terminal_id"],
            info["preset"],
            info["cwd"],
            conversation_id=request.query_params.get("conversation_id") or None,
            limit=limit,
        )
        return JSONResponse(result)

    async def api_terminal_file_meta(request: Request) -> Response:
        info = terminals.get(request.path_params["terminal_id"]).to_dict()
        result = await asyncio.to_thread(
            peek_metadata, info["terminal_id"], info["cwd"], request.query_params.get("path")
        )
        return JSONResponse(result)

    async def api_terminal_file(request: Request) -> Response:
        cwd = terminals.get(request.path_params["terminal_id"]).to_dict()["cwd"]

        def inspect() -> tuple[Path, str, str]:
            path, _, _ = resolve_peek_path(cwd, request.query_params.get("path"))
            if path.is_dir():
                raise ValueError("INVALID_REQUEST: a directory cannot be served; use file/meta to list it.")
            kind, mime, _, _ = classify_peek_file(path)
            return path, kind, mime

        path, kind, mime = await asyncio.to_thread(inspect)
        headers = {"X-Content-Type-Options": "nosniff"}
        disposition = "inline"
        if request.query_params.get("download") == "1" or kind in ("binary", "html"):
            disposition, mime = "attachment", "application/octet-stream"
            headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        elif mime == "image/svg+xml":
            headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"
        elif kind in ("markdown", "text"):
            # Source view only: the browser must not interpret it.
            mime = "text/plain; charset=utf-8"
            headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        # No CSP sandbox for PDF: it stops the browser's built-in viewer.
        return FileResponse(
            path, media_type=mime, filename=path.name, content_disposition_type=disposition, headers=headers
        )

    async def api_terminal_upload(request: Request) -> Response:
        if request.method != "POST":
            terminal_id = request.query_params.get("terminal_id") or None
            items = list_uploads(cfg.state_dir, terminal_id=terminal_id)
            return JSONResponse({"count": len(items), "uploads": items})
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type == "application/octet-stream":
            raw_name = request.headers.get("x-upload-filename")
            raw_proj = request.headers.get("x-upload-project-name")
            raw_title = request.headers.get("x-upload-terminal-title")
            filename = unquote(raw_name) if raw_name else None
            mime_type = request.headers.get("x-upload-mime-type") or None
            terminal_id = request.headers.get("x-upload-terminal-id") or None
            project_name = unquote(raw_proj) if raw_proj else None
            terminal_title = unquote(raw_title) if raw_title else None
            result = await upload_file_stream(
                cfg.state_dir,
                request.stream(),
                filename=filename,
                mime_type=mime_type,
                terminal_id=terminal_id,
                project_name=project_name,
                terminal_title=terminal_title,
            )
            return JSONResponse(result, status_code=201)
        body = await _read_json_object(request, enforce_limit=False)
        result = await asyncio.to_thread(
            upload_file,
            cfg.state_dir,
            body.get("filename"),
            body.get("content_base64"),
            body.get("mime_type"),
            terminal_id=body.get("terminal_id"),
            project_name=body.get("project_name"),
            terminal_title=body.get("terminal_title"),
        )
        return JSONResponse(result, status_code=201)

    async def api_terminal_upload_file(request: Request) -> Response:
        filename = request.path_params["filename"]
        if request.method == "DELETE":
            return JSONResponse(delete_upload(cfg.state_dir, filename))
        path = resolve_upload(cfg.state_dir, filename)
        info = upload_metadata(path)
        return FileResponse(
            path,
            media_type=info["mime_type"] if info["is_image"] else "application/octet-stream",
            filename=path.name,
            content_disposition_type="inline" if info["is_image"] else "attachment",
            headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"},
        )

    async def api_hook_event(request: Request) -> Response:
        body = await _read_json_object(request)
        # Claude Code hooks send their payload with 'hook_event_name' on stdin; accept it as-is.
        event = body.get("event") or body.get("hook_event_name")
        if not isinstance(event, str) or not event.strip():
            raise ValueError("INVALID_REQUEST: 'event' must be a non-empty string.")
        payload = disp.publish_notification(
            event="session-stop" if event == "Stop" else event.strip(),
            **{key: body.get(key) for key in ("title", "message", "source", "terminal_id", "cwd")},
        )
        return JSONResponse(payload, status_code=202)

    async def ws_terminal(websocket: WebSocket) -> None:
        """Binary frames carry raw PTY bytes both ways; text frames carry JSON control messages."""
        if not _is_trusted_request(websocket, cfg):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        try:
            session = terminals.get(websocket.path_params["terminal_id"])
        except ValueError as exc:
            await websocket.close(code=4404, reason=str(exc)[:120])
            return
        history, sub = session.attach()

        async def send_output() -> None:
            if history:
                await websocket.send_bytes(history)
            while True:
                item = await sub.get()
                if isinstance(item, bytes):
                    await websocket.send_bytes(item)
                elif item is None:
                    await websocket.close(code=1013, reason="client too slow; reconnect")
                    return
                else:
                    await websocket.send_json(item)
                    if item.get("type") == "exit":
                        await websocket.close(code=1000)
                        return

        async def receive_input() -> None:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                try:
                    if message.get("bytes") is not None:
                        session.write(message["bytes"])
                        continue
                    control = json.loads(message.get("text") or "")
                    kind = control.get("type") if isinstance(control, dict) else None
                    if kind == "resize":
                        session.resize(control.get("cols"), control.get("rows"))
                    elif kind == "input" and isinstance(control.get("data"), str):
                        session.write(control["data"].encode("utf-8", "replace"))
                    elif kind == "ping":
                        sub.queue.put_nowait({"type": "pong"})
                    else:
                        raise ValueError("INVALID_REQUEST: unknown control frame.")
                except ValueError as exc:
                    await websocket.send_json({"type": "error", "error": str(exc)})

        tasks = [asyncio.create_task(send_output()), asyncio.create_task(receive_input())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            session.detach(sub)
            for task in tasks:
                task.cancel()
            # Send/receive errors after the peer vanished are expected.
            await asyncio.gather(*tasks, return_exceptions=True)

    return [
        WebSocketRoute("/ws/terminals/{terminal_id}", ws_terminal),
        Route("/api/terminals", guarded(api_terminals), methods=["GET", "POST"]),
        Route("/api/terminals/uploads", guarded(api_terminal_upload), methods=["GET", "POST"]),
        # ':path' lets names with an encoded '/' reach the handler, which rejects them.
        Route("/api/terminals/uploads/{filename:path}", guarded(api_terminal_upload_file), methods=["GET", "DELETE"]),
        # Before the '{terminal_id}' routes, which would take 'directories' for an ID.
        Route("/api/terminals/directories", guarded(api_terminal_directories), methods=["GET", "POST"]),
        Route("/api/terminals/{terminal_id}", guarded(api_close_terminal), methods=["DELETE"]),
        Route("/api/terminals/{terminal_id}", guarded(api_rename_terminal), methods=["PATCH"]),
        Route("/api/terminals/{terminal_id}/resize", guarded(api_resize_terminal), methods=["POST"]),
        Route("/api/terminals/{terminal_id}/transcript", guarded(api_terminal_transcript), methods=["GET"]),
        Route("/api/terminals/{terminal_id}/file/meta", guarded(api_terminal_file_meta), methods=["GET"]),
        Route("/api/terminals/{terminal_id}/file", guarded(api_terminal_file), methods=["GET"]),
        Route("/api/hooks/event", guarded(api_hook_event), methods=["POST"]),
    ]


def run_http_server(
    config: DispatcherConfig | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> None:
    cfg = config or load_config()
    bind_host = host or cfg.server.host
    bind_port = port or cfg.server.port
    app, _ = create_http_app(cfg)
    # Without a timeout, open SSE streams keep the lifespan shutdown (and PTY cleanup) from ever running.
    uvicorn.run(app, host=bind_host, port=bind_port, log_level="info", timeout_graceful_shutdown=5)
