import type { AgentSummary, HookNotification, TerminalSession } from "../types";
import { isActive, isRunning, stalledFor } from "./status.ts";

export const DOTS = {
  error: "Error or usage limit",
  ready: "Unseen completion, approval request or input prompt",
  working: "AI working",
  idle: "Idle (seen)",
  exited: "Exited",
};

export type Dot = keyof typeof DOTS;
export type TerminalStatus = { dot: Dot; reason?: string; subagents: number };

const WORKING_MS = 6000;
const failures = new Set(["failed", "timeout", "auth_rejected", "billing_rejected"]);
export const trimSlash = (path: string) => path.replace(/(.)\/+$/, "$1");

export function concerns(n: HookNotification, s: TerminalSession): boolean {
  return n.terminal_id ? n.terminal_id === s.terminal_id : Boolean(n.cwd) && trimSlash(n.cwd) === trimSlash(s.cwd);
}

function localAgents(s: TerminalSession, agents: AgentSummary[]): AgentSummary[] {
  const cwd = trimSlash(s.cwd);
  return agents.filter((a) => [a.repo_path, a.worktree_path].some((p) => p && trimSlash(p) === cwd));
}

function agentFinishedAt(a: AgentSummary): number {
  const ts = Date.parse(a.finished_at ?? a.updated_at);
  return Number.isFinite(ts) ? ts : 0;
}

/** Latest finish timestamp among failed or usage-limit-stopped subagents for this terminal. */
export function latestTerminalFailureAt(s: TerminalSession, agents: AgentSummary[]): number {
  let latest = 0;
  for (const a of localAgents(s, agents)) {
    if (a.status === "usage_limit_stopped" || failures.has(a.status)) {
      const ts = agentFinishedAt(a);
      if (ts > latest) latest = ts;
    }
  }
  return latest;
}

/** Both timestamps are milliseconds on the server clock. */
export function terminalStatus(
  s: TerminalSession, agents: AgentSummary[], unread: HookNotification[], seenAt: number, now: number
): TerminalStatus {
  const local = localAgents(s, agents);
  const subagents = local.filter((a) => isActive(a.status)).length;
  // Ignore failures and stopped tasks that predate this terminal or were already seen.
  const createdAt = Date.parse(s.created_at) || 0;
  const cutoff = Math.max(createdAt, Number.isFinite(seenAt) ? seenAt : 0);
  const unseen = (a: AgentSummary) => agentFinishedAt(a) > cutoff;
  if (s.exit_code !== null && s.exit_code !== 0) return { dot: "error", subagents };
  if (local.some((a) => a.status === "rate_limited" || (a.status === "usage_limit_stopped" && unseen(a)))) {
    return { dot: "error", reason: "Usage limit reached", subagents };
  }
  if (local.some((a) => a.status === "stalled" || stalledFor(a, now) !== null)) {
    return { dot: "error", reason: "No response", subagents };
  }
  if (local.some((a) => failures.has(a.status) && unseen(a))) {
    return { dot: "error", reason: "Agent failed", subagents };
  }
  if (unread.some((n) => concerns(n, s))) return { dot: "ready", subagents };
  if (s.status === "exited") return { dot: "exited", subagents };
  const outputAt = Date.parse(s.last_output_at);
  if (now - outputAt < WORKING_MS || local.some((a) => isRunning(a.status))) {
    return { dot: "working", subagents };
  }
  return { dot: s.preset !== "shell" && outputAt > seenAt ? "ready" : "idle", subagents };
}
