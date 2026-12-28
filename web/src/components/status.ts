import type { AgentSummary } from "../types";

export type Glyph = "ring" | "link" | "dots" | "play" | "pause" | "check" | "cross" | "slash" | "clock" | "lock" | "coin";

export interface StatusMeta {
  label: string;
  glyph: Glyph;
  hint: string;
}

/** Every TaskStatus in src/overtone/models.py, in display / sort order. */
export const STATUS_META: Record<string, StatusMeta> = {
  running: { label: "Running", glyph: "play", hint: "Task in progress" },
  preparing: { label: "Preparing", glyph: "dots", hint: "Preparing the worktree and checking authentication" },
  rate_limited: { label: "Rate limited", glyph: "pause", hint: "Paused until the limit resets. Resumes automatically." },
  usage_limit_stopped: { label: "Limit reached", glyph: "pause", hint: "Usage limit reached. Select Resume to continue." },
  waiting_dependencies: { label: "Waiting on deps", glyph: "link", hint: "Waiting for dependencies to finish" },
  queued: { label: "Queued", glyph: "ring", hint: "Waiting for an available slot" },
  failed: { label: "Failed", glyph: "cross", hint: "Task failed" },
  timeout: { label: "Timeout", glyph: "clock", hint: "Time limit exceeded" },
  auth_rejected: { label: "Auth rejected", glyph: "lock", hint: "Authentication check failed" },
  billing_rejected: { label: "Billing blocked", glyph: "coin", hint: "Blocked by billing policy" },
  dependency_failed: { label: "Dependency failed", glyph: "link", hint: "A dependency failed" },
  cancelled: { label: "Cancelled", glyph: "slash", hint: "Task cancelled" },
  completed: { label: "Completed", glyph: "check", hint: "Task completed" },
};

export const STATUS_ORDER = Object.keys(STATUS_META);

const ACTIVE = new Set(["queued", "waiting_dependencies", "preparing", "running", "rate_limited"]);
const RUNNING = new Set(["running", "preparing"]);
const LIMITED = new Set(["rate_limited", "usage_limit_stopped"]);
const FAILED = new Set(["failed", "timeout", "auth_rejected", "billing_rejected", "dependency_failed"]);

export const isActive = (s: string) => ACTIVE.has(s);
export const isRunning = (s: string) => RUNNING.has(s);
export const isLimited = (s: string) => LIMITED.has(s);
export const isFailed = (s: string) => FAILED.has(s);

/** Status filters: either one exact status or one of these groups (same buckets as /api/overview). */
export const STATUS_GROUPS: Record<string, { label: string; match: (s: string) => boolean }> = {
  "group:active": { label: "Active", match: isActive },
  "group:running": { label: "Running", match: isRunning },
  "group:waiting": { label: "Queued / waiting", match: (s) => s === "queued" || s === "waiting_dependencies" },
  "group:limited": { label: "Rate limited", match: isLimited },
  "group:failed": { label: "Failed", match: isFailed },
};

export function matchesStatus(filter: string, status: string): boolean {
  if (!filter) return true;
  const group = STATUS_GROUPS[filter];
  return group ? group.match(status) : status === filter;
}

/* Control rules mirror dispatcher.cancel_task / resume_task / retry_task. */
export type ActionKind = "cancel" | "resume" | "retry";

export const canCancel = isActive;
export const canResume = isLimited;
export const canRetry = (s: string) => isLimited(s) || isFailed(s) || s === "cancelled";
export const retryNeedsForce = (s: string) => isLimited(s) || s === "billing_rejected";

export function allowedActions(status: string): ActionKind[] {
  const out: ActionKind[] = [];
  if (canResume(status)) out.push("resume");
  if (canRetry(status)) out.push("retry");
  if (canCancel(status)) out.push("cancel");
  return out;
}

const STALL_MS = 5 * 60_000;

/** A running agent that has emitted no telemetry for 5 minutes. Returns the idle time in ms, or null. */
export function stalledFor(agent: Pick<AgentSummary, "status" | "updated_at"> | undefined, now: number): number | null {
  if (!agent || !isRunning(agent.status)) return null;
  const idle = now - Date.parse(agent.updated_at);
  return idle >= STALL_MS ? idle : null;
}
