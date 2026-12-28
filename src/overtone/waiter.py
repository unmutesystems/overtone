"""Wait for tasks to finish using the daemon's SSE stream (backs `overtone wait`).

Task state is read from `/api/agents/{task_id}`; `/api/stream/events` only says *when* to re-read it.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, AsyncIterator, Iterable
from urllib.parse import quote

import httpx

from overtone.models import LEGACY_DEPENDENCY_FAILED, TERMINAL_STATUSES, TaskStatus

# A rate-limited task may sit for hours, so the orchestrator has to hear about it now.
WAIT_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {s.value for s in TERMINAL_STATUSES | {TaskStatus.RATE_LIMITED}} | {LEGACY_DEPENDENCY_FAILED}
)

# Telemetry events that accompany status changes. They also cover writes made outside the daemon process
# (embedded MCP dispatcher), which never produce 'task_updated'.
_STATE_CHANGE_EVENT_TYPES = frozenset({"agent_finished", "status_change", "error"})

REQUEST_TIMEOUT_SECONDS = 15.0
# The daemon sends a keepalive every 1.5s when idle, so this much silence means a dead stream.
STREAM_READ_TIMEOUT_SECONDS = 30.0
RECONNECT_GRACE_SECONDS = 60.0


class WaitError(RuntimeError):
    """The wait cannot continue: unknown task, or daemon unreachable."""


class _DaemonUnavailable(Exception):
    """Possibly transient failure talking to the daemon."""


@dataclass
class WaitOutcome:
    tasks: list[dict[str, Any]]
    timed_out: bool = False


def _summarize(task_id: str, detail: dict[str, Any]) -> dict[str, Any]:
    status = detail["status"]
    terminal = status in WAIT_TERMINAL_STATUSES
    # A retried or resumed task keeps its previous result until it finishes again.
    result = (detail.get("result") or {}) if terminal else {}
    return {
        "task_id": task_id,
        "status": status,
        "terminal": terminal,
        "title": detail.get("title") or "",
        "model": detail.get("model_used") or detail.get("model_requested") or "",
        "duration_seconds": result.get("duration_seconds"),
        "error_code": detail.get("error_code"),
    }


class _Waiter:
    def __init__(
        self,
        client: httpx.AsyncClient,
        task_ids: list[str],
        mode: str,
        reconnect_grace: float,
    ) -> None:
        self.client = client
        self.task_ids = task_ids
        self.mode = mode
        self.reconnect_grace = reconnect_grace
        self.snapshots: dict[str, dict[str, Any]] = {}

    def done(self) -> bool:
        finished = [self.snapshots.get(t, {}).get("terminal", False) for t in self.task_ids]
        return any(finished) if self.mode == "any" else all(finished)

    def results(self) -> list[dict[str, Any]]:
        unknown = {"status": "unknown", "terminal": False, "title": "", "model": "",
                   "duration_seconds": None, "error_code": None}
        return [self.snapshots.get(t) or {"task_id": t, **unknown} for t in self.task_ids]

    def pending(self) -> list[str]:
        return [t for t in self.task_ids if not self.snapshots.get(t, {}).get("terminal")]

    async def refresh(self, task_ids: Iterable[str]) -> None:
        for task_id in task_ids:
            try:
                resp = await self.client.get(f"/api/agents/{quote(task_id, safe='')}")
            except httpx.HTTPError as exc:
                raise _DaemonUnavailable(str(exc) or type(exc).__name__) from exc
            if resp.status_code == 404:
                raise WaitError(f"Task '{task_id}' not found.")
            if resp.status_code != 200:
                raise _DaemonUnavailable(f"HTTP {resp.status_code} for task '{task_id}'")
            try:
                self.snapshots[task_id] = _summarize(task_id, resp.json())
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                # e.g. an ID containing '/' falls through to the GUI catch-all route.
                raise WaitError(f"Task '{task_id}' not found (unexpected response from daemon).") from exc

    async def _events(self) -> AsyncIterator[tuple[str, str]]:
        timeout = httpx.Timeout(REQUEST_TIMEOUT_SECONDS, read=STREAM_READ_TIMEOUT_SECONDS)
        async with self.client.stream("GET", "/api/stream/events", timeout=timeout) as resp:
            if resp.status_code != 200:
                raise _DaemonUnavailable(f"HTTP {resp.status_code} from event stream")
            event, data = "", []
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].strip())
                elif not line:
                    if event:
                        yield event, "\n".join(data)
                    event, data = "", []

    def _affected(self, event: str, data: str) -> list[str]:
        """Pending tasks that need to be re-read because of this event."""
        if event == "connected":
            # Closes the gap between the previous read and the subscription.
            return self.pending()
        if event not in ("task_updated", "telemetry"):
            return []
        try:
            payload = json.loads(data)
            task_id = payload.get("task_id")
        except (ValueError, AttributeError):
            return []
        if event == "telemetry" and payload.get("event_type") not in _STATE_CHANGE_EVENT_TYPES:
            return []
        return [task_id] if task_id in self.pending() else []

    async def run(self) -> None:
        try:
            await self.refresh(self.task_ids)
        except _DaemonUnavailable as exc:
            raise WaitError(
                f"Cannot reach the Overtone daemon at {self.client.base_url} ({exc}). Start it with 'overtone start'."
            ) from exc

        loop = asyncio.get_running_loop()
        outage_started: float | None = None
        delay = 0.2
        while not self.done():
            events = self._events()
            try:
                async for event, data in events:
                    await self.refresh(self._affected(event, data))
                    if event == "connected":
                        outage_started, delay = None, 0.2
                    if self.done():
                        return
                reason = "event stream closed"
            except (httpx.HTTPError, _DaemonUnavailable) as exc:
                reason = str(exc) or type(exc).__name__
            finally:
                await events.aclose()

            now = loop.time()
            if outage_started is None:
                outage_started = now
            elif now - outage_started >= self.reconnect_grace:
                raise WaitError(f"Lost connection to the Overtone daemon at {self.client.base_url} ({reason}).")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 3.0)
            try:
                await self.refresh(self.pending())
            except _DaemonUnavailable:
                pass  # The next connection attempt reports it once the grace period is over.


async def wait_for_tasks(
    base_url: str,
    task_ids: Iterable[str],
    *,
    mode: str = "all",
    timeout: float | None = None,
    reconnect_grace: float = RECONNECT_GRACE_SECONDS,
) -> WaitOutcome:
    """Block until all (or any, per `mode`) tasks reach a terminal status or `timeout` seconds pass."""
    ids = list(dict.fromkeys(task_ids))
    # The daemon is local; proxy environment variables must not apply.
    async with httpx.AsyncClient(base_url=base_url, timeout=REQUEST_TIMEOUT_SECONDS, trust_env=False) as client:
        waiter = _Waiter(client, ids, mode, reconnect_grace)
        deadline = asyncio.timeout(timeout)
        try:
            async with deadline:
                await waiter.run()
        except TimeoutError:
            if not deadline.expired():
                raise
            # One last look so the report is current.
            try:
                async with asyncio.timeout(2.0):
                    await waiter.refresh(waiter.pending())
            except (TimeoutError, _DaemonUnavailable):
                pass
        return WaitOutcome(tasks=waiter.results(), timed_out=not waiter.done())


def format_outcome(outcome: WaitOutcome) -> str:
    lines = []
    for task in outcome.tasks:
        duration = task["duration_seconds"]
        fields = [
            task["task_id"],
            task["status"],
            f"title={task['title']!r}",
            f"model={task['model'] or '-'}",
            f"duration={'-' if duration is None else f'{duration:.1f}s'}",
        ]
        if task["error_code"]:
            fields.append(f"error_code={task['error_code']}")
        lines.append("  ".join(fields))
    return "\n".join(lines)
