"""Passive Telemetry normalization, anti-double-counting helpers, cost calculator, and provider quota collectors.

Strictly passive: NEVER invokes an LLM, NEVER performs AI log summarization.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from overtone.config import DispatcherConfig, ModelPricing
from overtone.models import TelemetryEvent, UsageInfo
from overtone.security import (
    CLAUDE_PAYG_BLOCKED_ENV_VARS,
    CODEX_PAYG_BLOCKED_ENV_VARS,
    build_isolated_env,
    redact_secrets,
)

_ISO_TS_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\b")
_CLOCK_RESET_RE = re.compile(r"(?i)resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?")
_IN_DURATION_RE = re.compile(r"(?i)\b(?:in|after)\s+(?:(\d+)\s*h(?:ours?|r)?\s*)?(?:(\d+)\s*m(?:in(?:ute)?s?)?)?")


def parse_rate_limit_reset_at(text: str, *, now: datetime | None = None) -> str | None:
    """Deterministically extract a reset timestamp if explicitly present in a rate-limit message."""
    if not text:
        return None
    base = now or datetime.now(timezone.utc)

    iso_m = _ISO_TS_RE.search(text)
    if iso_m:
        try:
            dt = datetime.fromisoformat(iso_m.group(1).replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc).isoformat()
        except ValueError:
            pass

    clock_m = _CLOCK_RESET_RE.search(text)
    if clock_m:
        hour = int(clock_m.group(1))
        minute = int(clock_m.group(2) or 0)
        ampm = (clock_m.group(3) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            local_now = datetime.now().astimezone()
            candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= local_now:
                candidate += timedelta(days=1)
            return candidate.astimezone(timezone.utc).isoformat()

    for dur_m in _IN_DURATION_RE.finditer(text):
        hours = int(dur_m.group(1) or 0)
        mins = int(dur_m.group(2) or 0)
        if hours > 0 or mins > 0:
            return (base + timedelta(hours=hours, minutes=mins)).isoformat()

    return None


def compute_estimated_api_cost(
    usage: UsageInfo,
    pricing_reference: dict[str, ModelPricing],
) -> float | None:
    """Compute API-list-price equivalent cost (strictly labeled as an estimate, never actual PAYG)."""
    model_key = (usage.model_used or "").lower()
    matched: ModelPricing | None = None
    for k, p in pricing_reference.items():
        if k.lower() == model_key or k.lower() in model_key or model_key in k.lower():
            matched = p
            break

    if matched is not None:
        usd = (
            (usage.input_tokens or 0) * matched.input
            + (usage.output_tokens or 0) * matched.output
            + (usage.cache_read_tokens or 0) * matched.cache_read
            + (usage.cache_creation_tokens or 0) * matched.cache_creation
        ) / 1_000_000.0
        return round(usd, 6)

    if usage.reported_cost_usd is not None:
        return round(float(usage.reported_cost_usd), 6)

    return None


def enrich_usage_costs(usage: UsageInfo, config: DispatcherConfig) -> UsageInfo:
    """Populate total_tokens and strictly separated estimated vs actual PAYG cost fields."""
    usage.recompute_total()
    est = compute_estimated_api_cost(usage, config.pricing_reference)
    usage.estimated_api_equivalent_usd = est
    if usage.billing_mode == "api_payg":
        usage.actual_api_payg_usd = usage.reported_cost_usd if usage.reported_cost_usd is not None else est
    else:
        usage.actual_api_payg_usd = 0.0
    return usage


def parse_claude_stream_json_line(
    task_id: str,
    raw_line: str,
    *,
    default_model: str,
) -> tuple[list[TelemetryEvent], dict[str, Any] | None]:
    """Normalize one NDJSON line from `claude -p --output-format stream-json --verbose`.

    Individual assistant turns emit `model_call` events with `is_cumulative=False`.
    Final `result` emits `token_usage` with `is_cumulative=True` and returns the final payload.
    """
    line = raw_line.strip()
    if not line or not line.startswith("{"):
        return [], None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return [], None
    if not isinstance(obj, dict):
        return [], None

    ev_type = obj.get("type")
    events: list[TelemetryEvent] = []

    if ev_type == "rate_limit_event":
        snapshot = parse_claude_rate_limit_event(obj)
        if snapshot is not None:
            events.append(
                TelemetryEvent(
                    task_id=task_id,
                    event_type="quota_snapshot",
                    provider="claude_code",
                    model=default_model,
                    message="Claude subscription quota snapshot",
                    details={"quota": snapshot},
                )
            )
        return events, None

    if ev_type == "system":
        subtype = str(obj.get("subtype") or "init")
        model = str(obj.get("model") or default_model)
        events.append(
            TelemetryEvent(
                task_id=task_id,
                event_type="agent_started",
                provider="claude_code",
                model=model,
                message=f"Session initialized ({subtype}) with model={model}",
                details={
                    "session_id": obj.get("session_id"),
                    "subtype": subtype,
                    "permission_mode": obj.get("permissionMode"),
                },
            )
        )
        return events, None

    if ev_type == "assistant":
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        model = str(msg.get("model") or default_model)
        content = msg.get("content") if isinstance(msg.get("content"), list) else []

        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                tool_name = str(block.get("name") or "tool")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                cmd = None
                if tool_name.lower() == "bash" and isinstance(inp.get("command"), str):
                    cmd = redact_secrets(inp["command"])[:400]
                preview = cmd or redact_secrets(json.dumps(inp, ensure_ascii=False))[:300]
                events.append(
                    TelemetryEvent(
                        task_id=task_id,
                        event_type="tool_use",
                        provider="claude_code",
                        model=model,
                        tool_name=tool_name,
                        command=cmd,
                        message=f"Tool call: {tool_name} — {preview}",
                        details={"tool_use_id": block.get("id"), "input_preview": preview},
                    )
                )
            elif btype == "text":
                txt = redact_secrets(str(block.get("text") or "")).strip()
                if txt:
                    events.append(
                        TelemetryEvent(
                            task_id=task_id,
                            event_type="assistant_message",
                            provider="claude_code",
                            model=model,
                            message=txt[:500],
                            details={"length": len(txt)},
                        )
                    )

        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
        if usage:
            in_tok = int(usage.get("input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
            c_read = int(usage.get("cache_read_input_tokens") or 0)
            c_create = int(usage.get("cache_creation_input_tokens") or 0)
            out_details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
            thinking = int(out_details.get("thinking_tokens") or 0)
            events.append(
                TelemetryEvent(
                    task_id=task_id,
                    event_type="model_call",
                    provider="claude_code",
                    model=model,
                    is_cumulative=False,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    thinking_tokens=thinking,
                    cache_read_tokens=c_read,
                    cache_creation_tokens=c_create,
                    message=f"Turn usage: in={in_tok} out={out_tok} think={thinking} cache_r={c_read} cache_w={c_create}",
                    details={"message_id": msg.get("id")},
                )
            )
        return events, None

    if ev_type == "user":
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                is_err = bool(block.get("is_error"))
                raw_content = block.get("content")
                if isinstance(raw_content, list):
                    preview = " ".join(str(c.get("text", "")) for c in raw_content if isinstance(c, dict))
                else:
                    preview = str(raw_content or "")
                preview = redact_secrets(preview).strip()[:300]
                events.append(
                    TelemetryEvent(
                        task_id=task_id,
                        event_type="tool_result",
                        provider="claude_code",
                        model=default_model,
                        message=f"Tool result ({'error' if is_err else 'ok'}): {preview}",
                        details={"tool_use_id": block.get("tool_use_id"), "is_error": is_err},
                    )
                )
        return events, None

    if ev_type == "result":
        u = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        out_details = u.get("output_tokens_details") if isinstance(u.get("output_tokens_details"), dict) else {}
        model_usage = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else {}
        model = next(iter(model_usage.keys()), default_model) if model_usage else default_model
        in_tok = int(u.get("input_tokens") or 0)
        out_tok = int(u.get("output_tokens") or 0)
        thinking = int(out_details.get("thinking_tokens") or 0)
        c_read = int(u.get("cache_read_input_tokens") or 0)
        c_create = int(u.get("cache_creation_input_tokens") or 0)
        events.append(
            TelemetryEvent(
                task_id=task_id,
                event_type="token_usage",
                provider="claude_code",
                model=model,
                is_cumulative=True,
                input_tokens=in_tok,
                output_tokens=out_tok,
                thinking_tokens=thinking,
                cache_read_tokens=c_read,
                cache_creation_tokens=c_create,
                message=(
                    f"Cumulative task usage: in={in_tok} out={out_tok} think={thinking} "
                    f"cache_r={c_read} cache_w={c_create} turns={obj.get('num_turns')}"
                ),
                details={"duration_ms": obj.get("duration_ms"), "num_turns": obj.get("num_turns")},
            )
        )
        return events, obj

    if ev_type == "error":
        err = obj.get("error")
        msg = redact_secrets(json.dumps(err, ensure_ascii=False) if isinstance(err, dict) else str(err))
        events.append(
            TelemetryEvent(
                task_id=task_id,
                event_type="error",
                provider="claude_code",
                model=default_model,
                message=msg[:500],
            )
        )
        return events, obj

    return [], None


def extract_codex_usage(usage: dict[str, Any]) -> dict[str, int]:
    """Map one `turn.completed` usage block to canonical token fields.

    Codex `input_tokens` INCLUDES `cached_input_tokens`, and `output_tokens` includes
    reasoning tokens, so cached input is subtracted and reasoning is never added again.
    """
    raw_input = int(usage.get("input_tokens") or 0)
    cached = int(usage.get("cached_input_tokens") or 0)
    return {
        "input_tokens": max(0, raw_input - cached),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "thinking_tokens": int(usage.get("reasoning_output_tokens") or 0),
        "cache_read_tokens": cached,
    }


def codex_error_message(obj: dict[str, Any]) -> str:
    """Extract the message from a Codex `error` / `turn.failed` payload or error item."""
    err = obj.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or json.dumps(err, ensure_ascii=False))
    return str(err or obj.get("message") or "")


def parse_codex_jsonl_line(
    task_id: str,
    raw_line: str,
    *,
    default_model: str,
) -> tuple[list[TelemetryEvent], dict[str, Any] | None]:
    """Normalize one JSONL line from `codex exec --json`.

    Returns the telemetry events and the decoded object (None if the line is not a JSON object).
    Each `turn.completed` emits a per-turn `model_call`; the adapter sums them.
    """
    line = raw_line.strip()
    if not line.startswith("{"):
        return [], None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return [], None
    if not isinstance(obj, dict):
        return [], None

    def _event(event_type: str, message: str, **kwargs: Any) -> TelemetryEvent:
        return TelemetryEvent(
            task_id=task_id,
            event_type=event_type,
            provider="codex_cli",
            model=default_model,
            message=message,
            **kwargs,
        )

    ev_type = obj.get("type")
    if ev_type == "thread.started":
        thread_id = obj.get("thread_id")
        return [
            _event(
                "agent_started",
                f"Codex thread started with model={default_model}",
                details={"session_id": thread_id},
            )
        ], obj

    if ev_type == "turn.completed":
        usage = obj.get("usage")
        if not isinstance(usage, dict):
            return [], obj
        t = extract_codex_usage(usage)
        return [
            _event(
                "model_call",
                f"Turn usage: in={t['input_tokens']} out={t['output_tokens']} "
                f"think={t['thinking_tokens']} cache_r={t['cache_read_tokens']}",
                is_cumulative=False,
                **t,
            )
        ], obj

    if ev_type in ("error", "turn.failed"):
        return [_event("error", redact_secrets(codex_error_message(obj))[:500])], obj

    item = obj.get("item")
    if ev_type not in ("item.started", "item.completed") or not isinstance(item, dict):
        return [], obj

    itype = str(item.get("type") or "")
    completed = ev_type == "item.completed"

    if itype in ("agent_message", "reasoning"):
        text = redact_secrets(str(item.get("text") or "")).strip()
        if not completed or not text:
            return [], obj
        return [_event("assistant_message", text[:500], details={"kind": itype, "length": len(text)})], obj

    if itype == "error":
        if not completed:
            return [], obj
        return [_event("error", redact_secrets(codex_error_message(item))[:500])], obj

    command: str | None = None
    if itype == "command_execution":
        tool_name = "Bash"
        command = redact_secrets(str(item.get("command") or ""))[:400]
        preview = command
    elif itype == "file_change":
        tool_name = "file_change"
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        preview = ", ".join(f"{c.get('kind', '?')} {c.get('path', '')}" for c in changes if isinstance(c, dict))
    elif itype in ("mcp_tool_call", "web_search", "collab_tool_call"):
        tool_name = str(item.get("tool") or itype)
        preview = str(item.get("query") or json.dumps(item.get("arguments") or {}, ensure_ascii=False))
    else:
        return [], obj

    preview = redact_secrets(preview)[:300]
    details: dict[str, Any] = {"tool_use_id": item.get("id"), "input_preview": preview}

    # file_change / web_search are reported once, on completion.
    single_shot = itype in ("file_change", "web_search")
    if (not completed and not single_shot) or (completed and single_shot):
        return [
            _event(
                "tool_use",
                f"Tool call: {tool_name} — {preview}",
                tool_name=tool_name,
                command=command,
                details=details,
            )
        ], obj
    if completed:
        exit_code = item.get("exit_code")
        is_error = item.get("status") == "failed" or exit_code not in (None, 0)
        output = redact_secrets(str(item.get("aggregated_output") or "")).strip()[:300]
        return [
            _event(
                "tool_result",
                f"Tool result ({'error' if is_error else 'ok'}): {output or preview}",
                details={"tool_use_id": item.get("id"), "is_error": is_error, "exit_code": exit_code},
            )
        ], obj
    return [], obj


def extract_agy_usage(usage: dict[str, Any]) -> dict[str, int]:
    """Map one agy `usage` block to canonical token fields.

    Unlike Codex, agy's `input_tokens` already EXCLUDES `cache_read_tokens`, so nothing is subtracted.
    `output_tokens` already includes `thinking_tokens`, which must not be added again.
    """
    return {
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "thinking_tokens": int(usage.get("thinking_tokens") or 0),
        "cache_read_tokens": int(usage.get("cache_read_tokens") or 0),
        "cache_creation_tokens": 0,
    }


def agy_error_message(error: Any) -> str:
    """Text of an agy `error` value: a string or {"type", "message"}."""
    if isinstance(error, dict):
        parts = [str(error[key]) for key in ("type", "message") if error.get(key)]
        return ": ".join(parts) or json.dumps(error, ensure_ascii=False)
    return str(error or "")


def _agy_step_key(step: dict[str, Any]) -> str:
    """Step indexes are only unique within one conversation."""
    return f"{step.get('conversation_id') or ''}:{step.get('step_index')}"


def parse_agy_stream_json_line(
    task_id: str,
    raw_line: str,
    *,
    default_model: str,
    text_buffer: dict[str, str] | None = None,
) -> tuple[list[TelemetryEvent], dict[str, Any] | None]:
    """Normalize one NDJSON line from `agy --output-format stream-json`.

    Returns the telemetry events and the decoded object (None if the line is not a JSON object).
    A finished `agent_response` emits a per-turn `model_call`; `result` emits the cumulative `token_usage`.

    Responses are streamed as `text_delta`. With `text_buffer` (one dict for the whole run), the deltas are joined
    and the finished step of the returned object holds the whole text.
    """
    line = raw_line.strip()
    if not line.startswith("{"):
        return [], None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return [], None
    if not isinstance(obj, dict):
        return [], None

    def _event(event_type: str, message: str, **kwargs: Any) -> TelemetryEvent:
        return TelemetryEvent(
            task_id=task_id,
            event_type=event_type,
            provider="agy_cli",
            model=kwargs.pop("model", default_model),
            message=message,
            **kwargs,
        )

    kind = obj.get("event")
    payload = obj.get(kind) if isinstance(kind, str) else None
    if not isinstance(payload, dict):
        payload = {}

    if kind == "init":
        model = str(payload.get("model") or default_model)
        return [
            _event(
                "agent_started",
                f"Antigravity session initialized with model={model}",
                model=model,
                details={
                    "session_id": obj.get("conversation_id") or payload.get("conversation_id"),
                    "permission_mode": payload.get("permission_mode"),
                },
            )
        ], obj

    if kind == "result":
        events: list[TelemetryEvent] = []
        status = str(payload.get("status") or "")
        if status != "SUCCESS":
            message = redact_secrets(agy_error_message(payload.get("error")))[:500]
            events.append(_event("error", message or f"agy finished with status={status or 'unknown'}"))
        usage = payload.get("usage")
        if isinstance(usage, dict):
            t = extract_agy_usage(usage)
            events.append(
                _event(
                    "token_usage",
                    f"Cumulative task usage: in={t['input_tokens']} out={t['output_tokens']} "
                    f"think={t['thinking_tokens']} cache_r={t['cache_read_tokens']} turns={payload.get('num_turns')}",
                    is_cumulative=True,
                    details={"status": status, "num_turns": payload.get("num_turns")},
                    **t,
                )
            )
        return events, obj

    if kind == "error":
        return [_event("error", redact_secrets(agy_error_message(obj.get("error") or obj.get("message")))[:500])], obj

    if kind != "step_update":
        return [], obj

    state = payload.get("state")
    step_key = _agy_step_key(payload)

    if payload.get("step_type") == "agent_response":
        text = str(payload.get("text_delta") or "")
        if text_buffer is not None:
            earlier = text_buffer.pop(step_key, "")
            # The last update may carry either the final delta or the whole text.
            if not (state == "DONE" and earlier and text.startswith(earlier)):
                text = earlier + text
            if state != "DONE":
                text_buffer[step_key] = text
        if state != "DONE":
            return [], obj
        payload["text_delta"] = text
        events = []
        clean = redact_secrets(text).strip()
        if clean:
            events.append(
                _event("assistant_message", clean[:500], details={"step": step_key, "length": len(clean)})
            )
        usage = payload.get("usage")
        if isinstance(usage, dict):
            t = extract_agy_usage(usage)
            events.append(
                _event(
                    "model_call",
                    f"Turn usage: in={t['input_tokens']} out={t['output_tokens']} "
                    f"think={t['thinking_tokens']} cache_r={t['cache_read_tokens']}",
                    is_cumulative=False,
                    details={"step": step_key},
                    **t,
                )
            )
        return events, obj

    if payload.get("step_type") != "tool":
        return [], obj

    info = payload.get("tool_info") if isinstance(payload.get("tool_info"), dict) else {}
    tool_name = str(payload.get("tool_name") or info.get("name") or "tool")
    params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
    if state == "ACTIVE":
        command = None
        if tool_name == "run_command":
            raw = next((params[k] for k in ("command", "CommandLine", "command_line") if params.get(k)), None)
            command = redact_secrets(str(raw))[:400] if raw else None
        preview = command or redact_secrets(json.dumps(params, ensure_ascii=False))[:300]
        return [
            _event(
                "tool_use",
                f"Tool call: {tool_name} — {preview}",
                tool_name=tool_name,
                command=command,
                details={"step": step_key, "input_preview": preview},
            )
        ], obj
    if state in ("DONE", "ERROR"):
        error = info.get("error")
        is_error = state == "ERROR" or bool(error)
        raw_output = agy_error_message(error) if error else info.get("output")
        if raw_output is not None and not isinstance(raw_output, str):
            raw_output = json.dumps(raw_output, ensure_ascii=False)
        output = redact_secrets(raw_output or "").strip()[:300]
        return [
            _event(
                "tool_result",
                f"Tool result ({'error' if is_error else 'ok'}): {output or tool_name}",
                details={"step": step_key, "tool_name": tool_name, "is_error": is_error},
            )
        ], obj
    return [], obj


PROVIDER_LABELS = {"antigravity": "Antigravity", "claude": "Claude", "codex": "Codex"}

_WINDOW_NAMES = {"5h": "Five Hour Limit Remaining", "7d": "Weekly Limit Remaining"}
_LOG_HEAD_BYTES = 256 * 1024
_LOG_TAIL_BYTES = 1024 * 1024


def _to_utc_iso(value: Any) -> str | None:
    """Convert an epoch (seconds or milliseconds) or ISO-8601 value to a UTC ISO string."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            seconds = value / 1000.0 if value > 1e11 else float(value)
            return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def parse_utc_iso(value: Any) -> str | None:
    """Normalized UTC ISO string of a timestamp (None if unusable); these sort chronologically."""
    return _to_utc_iso(value)


def _parse_iso(value: str | None) -> datetime:
    iso = _to_utc_iso(value)
    return datetime.fromisoformat(iso) if iso else datetime.min.replace(tzinfo=timezone.utc)


def _clamp_fraction(value: float) -> float:
    return round(min(1.0, max(0.0, value)), 6)


def classify_quota_window(window: str, bucket_id: str) -> tuple[str, int | None]:
    """Canonical (window_kind, window_seconds) of a quota bucket."""
    text = f"{window} {bucket_id}".lower()
    if "5h" in text or "five_hour" in text:
        return "5h", 18000
    if "7d" in text or "weekly" in text or "seven_day" in text:
        return "7d", 604800
    return "other", None


def _claude_window_label(window_type: str) -> str:
    if window_type.startswith("five_hour"):
        return "5h"
    if window_type.startswith("seven_day"):
        return "7d"
    return window_type


_KNOWN_CLAUDE_USAGE_SCOPES = {
    # Claude Code's dedicated Fable weekly quota scope (observed as `usageScopes.claimed` on claude-fable runs).
    "264d05e766ec": "Fable (7d)",
}


def _claude_scope_label(scope_id: str) -> str:
    return _KNOWN_CLAUDE_USAGE_SCOPES.get(scope_id, f"Scope {scope_id[:6]}")


def parse_claude_rate_limit_event(obj: dict[str, Any], *, collected_at: str | None = None) -> dict[str, Any] | None:
    """Turn a Claude Code `rate_limit_event` object into a ProviderQuota snapshot (None if unusable)."""
    info = obj.get("rate_limit_info")
    if obj.get("type") != "rate_limit_event" or not isinstance(info, dict):
        return None

    top_type = str(info.get("rateLimitType") or "")
    raw_windows = info.get("unifiedWindows")
    windows = dict(raw_windows) if isinstance(raw_windows, dict) else {}
    if top_type and not isinstance(windows.get(top_type), dict):
        windows[top_type] = {"status": info.get("status")}

    # Collect per-model/special usage scopes (e.g. Claude Fable's separate quota scope),
    # which Claude Code reports under `usageScopes.claimed` (on Fable runs) and `usageScopes.others` (on Sonnet/Opus runs).
    scopes: dict[str, dict[str, Any]] = {}
    raw_scopes = info.get("usageScopes")
    if isinstance(raw_scopes, dict):
        claimed = raw_scopes.get("claimed")
        if isinstance(claimed, dict) and claimed.get("usage_scope"):
            scopes[str(claimed["usage_scope"])] = claimed
        others = raw_scopes.get("others")
        if isinstance(others, dict):
            for sid, entry in others.items():
                if isinstance(entry, dict) and str(sid) not in scopes:
                    scopes[str(sid)] = entry

    buckets: list[dict[str, Any]] = []
    for window_type, window in windows.items():
        if not isinstance(window, dict):
            continue
        # When usageScopes already reports the separate scope, skip the duplicate `seven_day_overage_included` mirror.
        if scopes and window_type == "seven_day_overage_included":
            continue
        utilization = window.get("utilization")
        status = str(window.get("status") or (info.get("status") if window_type == top_type else "") or "")
        remaining: float | None = None
        if isinstance(utilization, (int, float)) and not isinstance(utilization, bool):
            remaining = _clamp_fraction(1.0 - utilization)
        elif status == "rejected":
            remaining = 0.0
        resets_at = window.get("resetsAt")
        if resets_at is None and window_type == top_type:
            resets_at = info.get("resetsAt")
        label = _claude_window_label(str(window_type))
        name = _WINDOW_NAMES.get(label, "Limit Remaining")
        if window_type not in ("five_hour", "seven_day"):
            name = f"{name} ({window_type})"
        bucket = {
            "id": f"claude-{window_type}",
            "name": name,
            "window": label,
            "remaining_fraction": remaining,
            "reset_time": _to_utc_iso(resets_at),
        }
        if status:
            bucket["description"] = f"status: {status}"
        buckets.append(bucket)

    for sid, entry in sorted(scopes.items()):
        utilization = entry.get("utilization")
        at_limit = bool(entry.get("at_limit"))
        remaining = None
        if isinstance(utilization, (int, float)) and not isinstance(utilization, bool):
            remaining = _clamp_fraction(1.0 - utilization)
        elif at_limit:
            remaining = 0.0
        resets_at = entry.get("resets_at") or entry.get("resetsAt")
        label = _claude_scope_label(sid)
        buckets.append(
            {
                "id": f"claude-scope-{sid}",
                "name": f"{label} Limit Remaining",
                "window": label,
                "remaining_fraction": remaining,
                "reset_time": _to_utc_iso(resets_at),
                "description": f"scope: {sid}" + (" (at limit)" if at_limit else ""),
            }
        )

    if not buckets:
        return None
    return {
        "provider": "claude",
        "groups": [{"name": "Claude subscription", "buckets": buckets}],
        "collected_at": collected_at or _to_utc_iso(obj.get("written_at")) or datetime.now(timezone.utc).isoformat(),
        "source": "claude_stream_json_rate_limit_event",
        "plan_type": None,
    }


def merge_quota_snapshots(old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """Combine two single-group snapshots, newest values winning.

    An event does not necessarily report every window, so a window seen only in the
    older snapshot is kept until it resets.
    """
    if not old or not old.get("groups"):
        return new
    older, newer = sorted((old, new), key=lambda s: _parse_iso(s.get("collected_at")))
    observed = _parse_iso(newer.get("collected_at"))
    buckets = {b["id"]: b for b in newer["groups"][0]["buckets"]}
    for prev in older["groups"][0]["buckets"]:
        current = buckets.get(prev["id"])
        still_open = _parse_iso(prev.get("reset_time")) > observed
        if current is None:
            if still_open:
                buckets[prev["id"]] = prev
        elif current.get("remaining_fraction") is None and still_open and current.get("reset_time") == prev.get("reset_time"):
            buckets[prev["id"]] = {**current, "remaining_fraction": prev.get("remaining_fraction")}
    return {**newer, "groups": [{**newer["groups"][0], "buckets": list(buckets.values())}]}


def build_provider_quota(
    provider: str,
    snapshot: dict[str, Any] | None,
    *,
    reason: str | None = None,
    account: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Shape a stored snapshot into the ProviderQuota contract.

    A window whose reset time has passed since it was observed has an unknown remaining
    value, so the stale number is not reported.
    """
    now = now or datetime.now(timezone.utc)
    snapshot = snapshot or {}
    groups: list[dict[str, Any]] = []
    for group in snapshot.get("groups") or []:
        buckets = []
        for bucket in group.get("buckets") or []:
            if bucket.get("reset_time") and _parse_iso(bucket["reset_time"]) <= now:
                bucket = {
                    **bucket,
                    "remaining_fraction": None,
                    "reset_time": None,
                    "description": f"Window reset at {bucket['reset_time']}; no newer observation.",
                }
            buckets.append(bucket)
        groups.append({**group, "buckets": buckets})

    result: dict[str, Any] = {
        "provider": provider,
        "label": PROVIDER_LABELS[provider],
        "available": bool(groups),
        "groups": groups,
        "collected_at": snapshot.get("collected_at"),
        "plan_type": snapshot.get("plan_type"),
        "account": account,
    }
    if snapshot.get("source"):
        result["source"] = snapshot["source"]
    if not groups:
        result["reason"] = reason or snapshot.get("reason") or "No quota data observed yet."
    return result


def _read_head_tail(path: Path, head: int, tail: int) -> str:
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(0)
        if size <= head + tail:
            data = f.read()
        else:
            data = f.read(head)
            f.seek(size - tail)
            data += b"\n" + f.read()
    return data.decode("utf-8", errors="replace")


def _newest_files(root: Path, pattern: str, limit: int) -> list[tuple[float, Path]]:
    found: list[tuple[float, Path]] = []
    for path in root.glob(pattern):
        try:
            found.append((path.stat().st_mtime, path))
        except OSError:
            continue
    found.sort(reverse=True)
    return found[:limit]


def find_claude_quota_in_logs(tasks_dir: Path, *, max_files: int = 30) -> dict[str, Any] | None:
    """Recover the latest Claude quota snapshot from past `<tasks_dir>/*/execution.log` files."""
    best: dict[str, Any] | None = None
    for mtime, path in _newest_files(Path(tasks_dir), "*/execution.log", max_files):
        # A file cannot hold an observation newer than its own mtime.
        if best and mtime <= _parse_iso(best["collected_at"]).timestamp():
            break
        try:
            text = _read_head_tail(path, _LOG_HEAD_BYTES, _LOG_TAIL_BYTES)
        except OSError:
            continue
        for line in text.splitlines():
            if not line.startswith("{") or "rate_limit_event" not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            snapshot = parse_claude_rate_limit_event(
                obj, collected_at=_to_utc_iso(obj.get("written_at")) or _to_utc_iso(mtime)
            )
            if snapshot:
                snapshot["source"] = "claude_execution_log"
                best = merge_quota_snapshots(best, snapshot)
    return best


def collect_claude_quota_history_in_logs(
    tasks_dir: Path, *, max_days: int = 14, max_files: int = 50
) -> list[dict[str, Any]]:
    """Past Claude quota snapshots from `<tasks_dir>/*/execution.log`, oldest first."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_days)
    found: list[dict[str, Any]] = []
    for mtime, path in _newest_files(Path(tasks_dir), "*/execution.log", max_files):
        if mtime < cutoff.timestamp():
            break
        try:
            text = _read_head_tail(path, _LOG_HEAD_BYTES, _LOG_TAIL_BYTES)
        except OSError:
            continue
        undated: dict[str, Any] | None = None
        for line in text.splitlines():
            if not line.startswith("{") or "rate_limit_event" not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            written_at = _to_utc_iso(obj.get("written_at"))
            snapshot = parse_claude_rate_limit_event(obj, collected_at=written_at or _to_utc_iso(mtime))
            if not snapshot:
                continue
            if written_at:
                found.append(snapshot)
            else:
                # Only the last event of a file can be dated by the file's mtime.
                undated = snapshot
        if undated:
            found.append(undated)
    found = [s for s in found if _parse_iso(s["collected_at"]) >= cutoff]
    return sorted(found, key=lambda s: _parse_iso(s["collected_at"]))


def _pick(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def parse_codex_rate_limits(
    rate_limits: Any, *, observed_at: str, source: str = "codex_session_log"
) -> dict[str, Any] | None:
    """Turn a Codex `rate_limits` object (session log snake_case or app-server camelCase) into a ProviderQuota snapshot."""
    if not isinstance(rate_limits, dict):
        return None
    limit_id = str(_pick(rate_limits, "limit_id", "limitId") or "codex")
    buckets: list[dict[str, Any]] = []
    for slot in ("primary", "secondary"):
        window = rate_limits.get(slot)
        if not isinstance(window, dict):
            continue
        used = _pick(window, "used_percent", "usedPercent")
        minutes = _pick(window, "window_minutes", "windowDurationMins")
        if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0:
            if minutes % 1440 == 0:
                label = f"{minutes // 1440}d"
            elif minutes % 60 == 0:
                label = f"{minutes // 60}h"
            else:
                label = f"{minutes}m"
        else:
            label = slot
        resets_at = _to_utc_iso(_pick(window, "resets_at", "resetsAt"))
        relative = _pick(window, "resets_in_seconds", "resetsInSeconds")
        if resets_at is None and isinstance(relative, (int, float)) and not isinstance(relative, bool):
            resets_at = (_parse_iso(observed_at) + timedelta(seconds=relative)).isoformat()
        buckets.append(
            {
                "id": f"{limit_id}-{slot}",
                "name": _WINDOW_NAMES.get(label, f"{label} Limit Remaining"),
                "window": label,
                "remaining_fraction": (
                    _clamp_fraction(1.0 - used / 100.0)
                    if isinstance(used, (int, float)) and not isinstance(used, bool)
                    else None
                ),
                "reset_time": resets_at,
            }
        )
    if not buckets:
        return None
    plan_type = _pick(rate_limits, "plan_type", "planType")
    limit_name = _pick(rate_limits, "limit_name", "limitName")
    return {
        "provider": "codex",
        "groups": [{"name": str(limit_name or "Codex subscription"), "buckets": buckets}],
        "collected_at": observed_at,
        "source": source,
        "plan_type": str(plan_type) if plan_type else None,
    }


def parse_codex_app_server_rate_limits(result: Any, *, observed_at: str) -> dict[str, Any] | None:
    """Turn a `codex app-server` `account/rateLimits/read` result into a ProviderQuota snapshot."""
    if not isinstance(result, dict):
        return None
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    primary_rl = result.get("rateLimits")
    if isinstance(primary_rl, dict):
        entries.append(primary_rl)
        seen_ids.add(str(_pick(primary_rl, "limit_id", "limitId") or "codex"))
    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, dict):
        for key, item in by_id.items():
            if not isinstance(item, dict):
                continue
            item_id = str(_pick(item, "limit_id", "limitId") or key or "codex")
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            entries.append(item)

    groups: list[dict[str, Any]] = []
    plan_type: str | None = None
    for entry in entries:
        parsed = parse_codex_rate_limits(entry, observed_at=observed_at, source="codex_app_server")
        if not parsed:
            continue
        groups.extend(parsed["groups"])
        if plan_type is None and parsed.get("plan_type"):
            plan_type = parsed["plan_type"]
    if not groups:
        return None
    return {
        "provider": "codex",
        "groups": groups,
        "collected_at": observed_at,
        "source": "codex_app_server",
        "plan_type": plan_type,
    }


class CodexQuotaCollector:
    """Reads live Codex rate limits via `codex app-server` (zero LLM calls), falling back to session JSONL logs."""

    def __init__(
        self,
        sessions_dir: Path | None = None,
        *,
        cache_seconds: int = 60,
        max_files: int = 20,
        binary: str | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        codex_home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        self.sessions_dir = Path(sessions_dir) if sessions_dir else Path(codex_home) / "sessions"
        self.cache_seconds = cache_seconds
        self.max_files = max_files
        self.binary = binary
        self.timeout_seconds = timeout_seconds
        self._cached: dict[str, Any] | None = None
        self._cached_at: float | None = None
        self._lock: asyncio.Lock | None = None

    def invalidate(self) -> None:
        self._cached_at = None

    def _find_codex(self) -> str | None:
        if not self.binary:
            return None
        found = shutil.which(self.binary)
        if found:
            return found
        local = Path.home() / ".local" / "bin" / self.binary
        if local.is_file():
            return str(local)
        return None

    async def _fetch_live(self) -> dict[str, Any] | None:
        codex_bin = self._find_codex()
        if not codex_bin:
            return None
        env = build_isolated_env(strip_vars=CODEX_PAYG_BLOCKED_ENV_VARS)
        try:
            proc = await asyncio.create_subprocess_exec(
                codex_bin,
                "app-server",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
        except OSError:
            return None

        async def _send(obj: dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write((json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8"))
            await proc.stdin.drain()

        async def _read_response(req_id: int) -> dict[str, Any] | None:
            assert proc.stdout is not None
            for _ in range(64):
                raw = await proc.stdout.readline()
                if not raw:
                    return None
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == req_id:
                    return msg
            return None

        async def _query() -> dict[str, Any] | None:
            await _send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "overtone", "version": "1.0"}},
                }
            )
            init_resp = await _read_response(1)
            if not init_resp or "error" in init_resp:
                return None
            await _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            await _send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}})
            rl_resp = await _read_response(2)
            if not rl_resp or "error" in rl_resp:
                return None
            return parse_codex_app_server_rate_limits(
                rl_resp.get("result"),
                observed_at=datetime.now(timezone.utc).isoformat(),
            )

        try:
            return await asyncio.wait_for(_query(), timeout=self.timeout_seconds)
        except Exception:
            return None
        finally:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()

    def _scan(self) -> dict[str, Any] | None:
        best: dict[str, Any] | None = None
        for mtime, path in _newest_files(self.sessions_dir, "**/*.jsonl", self.max_files):
            if best and mtime <= _parse_iso(best["collected_at"]).timestamp():
                break
            try:
                text = _read_head_tail(path, 0, _LOG_TAIL_BYTES)
            except OSError:
                continue
            for line in reversed(text.splitlines()):
                if '"rate_limits"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = obj.get("payload") if isinstance(obj, dict) else None
                if not isinstance(payload, dict):
                    continue
                snapshot = parse_codex_rate_limits(
                    payload.get("rate_limits"),
                    observed_at=_to_utc_iso(obj.get("timestamp")) or _to_utc_iso(mtime) or "",
                )
                if snapshot:
                    if not best or _parse_iso(snapshot["collected_at"]) > _parse_iso(best["collected_at"]):
                        best = snapshot
                    break
        return best

    def collect_history(self, max_days: int = 14, *, max_files: int = 50) -> list[dict[str, Any]]:
        """Past rate_limits snapshots, oldest first. Blocking; `record_quota_history` thins them out."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_days)
        found: list[dict[str, Any]] = []
        for mtime, path in _newest_files(self.sessions_dir, "**/*.jsonl", max_files):
            if mtime < cutoff.timestamp():
                break
            try:
                text = _read_head_tail(path, _LOG_HEAD_BYTES, _LOG_TAIL_BYTES)
            except OSError:
                continue
            for line in text.splitlines():
                if '"rate_limits"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = obj.get("payload") if isinstance(obj, dict) else None
                if not isinstance(payload, dict):
                    continue
                observed_at = _to_utc_iso(obj.get("timestamp"))
                if not observed_at or _parse_iso(observed_at) < cutoff:
                    continue
                snapshot = parse_codex_rate_limits(payload.get("rate_limits"), observed_at=observed_at)
                if snapshot:
                    found.append(snapshot)
        return sorted(found, key=lambda s: _parse_iso(s["collected_at"]))

    async def collect(self, *, force: bool = False) -> dict[str, Any] | None:
        now = time.monotonic()
        if not force and self._cached_at is not None and (now - self._cached_at) < self.cache_seconds:
            return self._cached
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            now = time.monotonic()
            if not force and self._cached_at is not None and (now - self._cached_at) < self.cache_seconds:
                return self._cached
            live = await self._fetch_live()
            self._cached = live if live is not None else await asyncio.to_thread(self._scan)
            self._cached_at = time.monotonic()
            return self._cached


class AgyUsageCollector:
    """Passively collects Antigravity CLI orchestrator quota info via `agy usage --json` (zero LLM calls)."""

    def __init__(self, cache_seconds: int = 60, *, binary: str = "agy") -> None:
        self.cache_seconds = cache_seconds
        self.binary = binary
        self._cached: dict[str, Any] | None = None
        self._cached_at: float = 0.0

    def invalidate(self) -> None:
        self._cached = None

    def cached_within(self, max_age_seconds: float) -> dict[str, Any] | None:
        """The last result if it is younger than `max_age_seconds`, without running anything."""
        if self._cached is not None and (time.monotonic() - self._cached_at) < max_age_seconds:
            return self._cached
        return None

    def _find_agy(self) -> str | None:
        found = shutil.which(self.binary)
        if found:
            return found
        local = Path.home() / ".local" / "bin" / self.binary
        if local.is_file():
            return str(local)
        return None

    async def collect(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and self._cached is not None and (now - self._cached_at) < self.cache_seconds:
            return self._cached

        agy_bin = self._find_agy()
        if not agy_bin:
            res = {"available": False, "reason": "agy binary not found", "groups": [], "collected_at": datetime.now(timezone.utc).isoformat()}
            self._cached = res
            self._cached_at = now
            return res

        try:
            proc = await asyncio.create_subprocess_exec(
                agy_bin,
                "usage",
                "--json",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=10.0)
            if proc.returncode != 0:
                res = {
                    "available": False,
                    "reason": redact_secrets(stderr_b.decode("utf-8", errors="replace"))[:200],
                    "groups": [],
                    "collected_at": datetime.now(timezone.utc).isoformat(),
                }
            else:
                parsed = json.loads(stdout_b.decode("utf-8", errors="replace"))
                cmd_data = (parsed.get("command") or {}).get("data") or {}
                res = {
                    "available": True,
                    "groups": cmd_data.get("groups") or [],
                    "description": cmd_data.get("description") or "",
                    "collected_at": datetime.now(timezone.utc).isoformat(),
                }
        except Exception as exc:
            res = {
                "available": False,
                "reason": redact_secrets(str(exc))[:200],
                "groups": [],
                "collected_at": datetime.now(timezone.utc).isoformat(),
            }

        self._cached = res
        self._cached_at = now
        return res


_AGY_SIGNED_IN = re.compile(r"^\s*Signed in as[ \t]+(.+?)(?:[ \t]+\([^()\n]*\))?\.?[ \t\r]*$", re.MULTILINE)


def _account_label(value: Any) -> str | None:
    """Accept only a short printable account identifier; anything resembling a credential is dropped."""
    if not isinstance(value, str):
        return None
    label = value.strip()
    if not label or len(label) > 254 or not label.isprintable():
        return None
    if label.startswith("eyJ") or redact_secrets(label) != label:
        return None
    return label


def parse_agy_login_status(output: str) -> str | None:
    match = _AGY_SIGNED_IN.search(output)
    return _account_label(match.group(1)) if match else None


def parse_claude_auth_status(output: str) -> str | None:
    start, end = output.find("{"), output.rfind("}")
    try:
        data = json.loads(output[start : end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("loggedIn") is False:
        return None
    return _account_label(data.get("email"))


def read_codex_account(auth_path: Path) -> str | None:
    """Return the `email` (or `name`) claim of the Codex id_token. No token leaves this function."""
    try:
        auth = json.loads(auth_path.read_text(encoding="utf-8"))
        payload = auth["tokens"]["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return _account_label(claims.get("email")) or _account_label(claims.get("name"))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        # Deliberately silent: an error message could quote file contents.
        return None


class ProviderAccountCollector:
    """Passively resolves the logged-in account label of each provider (zero LLM calls, cached)."""

    def __init__(
        self,
        *,
        collect_agy: bool = True,
        claude_binary: str | None = "claude",
        codex_auth_path: Path | None = None,
        cache_seconds: int = 300,
        agy_binary: str = "agy",
    ) -> None:
        """`collect_agy=False` and `claude_binary=None` skip the respective CLI."""
        codex_home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        self.collect_agy = collect_agy
        self.agy_binary = agy_binary
        self.claude_binary = claude_binary
        self.codex_auth_path = Path(codex_auth_path) if codex_auth_path else Path(codex_home) / "auth.json"
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, str | None]] = {}

    def invalidate(self) -> None:
        self._cache.clear()

    @staticmethod
    def _find_cli(binary: str) -> str | None:
        found = shutil.which(binary)
        if found:
            return found
        local = Path.home() / ".local" / "bin" / binary
        return str(local) if local.is_file() else None

    async def _run(self, binary: str, *args: str, env: dict[str, str] | None = None) -> str:
        """Stdout of a successful status command, or an empty string."""
        executable = self._find_cli(binary)
        if not executable:
            return ""
        try:
            proc = await asyncio.create_subprocess_exec(
                executable,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
        except OSError:
            return ""
        try:
            stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return ""
        return stdout_b.decode("utf-8", errors="replace") if proc.returncode == 0 else ""

    async def _antigravity(self) -> str | None:
        if not self.collect_agy:
            return None
        return parse_agy_login_status(await self._run(self.agy_binary, "login", "--status"))

    async def _claude(self) -> str | None:
        if not self.claude_binary:
            return None
        env = build_isolated_env(strip_vars=CLAUDE_PAYG_BLOCKED_ENV_VARS)
        return parse_claude_auth_status(await self._run(self.claude_binary, "auth", "status", env=env))

    async def _codex(self) -> str | None:
        return await asyncio.to_thread(read_codex_account, self.codex_auth_path)

    async def _cached(self, provider: str, resolve: Callable[[], Awaitable[str | None]]) -> str | None:
        now = time.monotonic()
        hit = self._cache.get(provider)
        if hit and now - hit[0] < self.cache_seconds:
            return hit[1]
        account = await resolve()
        self._cache[provider] = (now, account)
        return account

    async def collect(self, *, claude_email: str | None = None) -> dict[str, str | None]:
        """`claude_email` from an auth check that already ran spares a second `claude auth status`."""
        known = _account_label(claude_email)
        if known:
            self._cache["claude"] = (time.monotonic(), known)
        antigravity, claude, codex = await asyncio.gather(
            self._cached("antigravity", self._antigravity),
            self._cached("claude", self._claude),
            self._cached("codex", self._codex),
        )
        return {"antigravity": antigravity, "claude": claude, "codex": codex}
