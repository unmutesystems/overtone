import assert from "node:assert/strict";
import test from "node:test";
import { latestTerminalFailureAt, terminalStatus } from "./src/components/terminalStatus.ts";

const iso = (s) => new Date(s * 1000).toISOString();
const session = (overrides = {}) => ({
  terminal_id: "term-1",
  preset: "agy",
  cwd: "/repo/nsfp",
  title: "nsfp",
  project_name: "nsfp",
  branch: "main",
  last_output_at: iso(100),
  pid: 1,
  cols: 80,
  rows: 24,
  created_at: iso(50),
  status: "running",
  exit_code: null,
  ...overrides,
});
const agent = (status, finished, overrides = {}) => ({
  task_id: `task-${status}-${finished}`,
  status,
  repo_path: "/repo/nsfp",
  worktree_path: null,
  finished_at: finished ? iso(finished) : null,
  updated_at: iso(finished || 200),
  ...overrides,
});

test("failed and usage_limit_stopped subagents clear once viewed and return on a newer failure", () => {
  const s = session({ last_output_at: iso(100), created_at: iso(50) });
  const failed = agent("failed", 150);
  const running = agent("running", null, { updated_at: iso(180) });

  // Unseen failure shows error even if another subagent is running.
  assert.deepEqual(terminalStatus(s, [failed, running], [], 100_000, 200_000), {
    dot: "error",
    reason: "Agent failed",
    subagents: 1,
  });

  // Viewing updates seenAt to cover the failure finish timestamp -> clears to working/idle.
  const seenAfterView = Math.max(100_000, 200_000, latestTerminalFailureAt(s, [failed, running]));
  assert.deepEqual(terminalStatus(s, [failed, running], [], seenAfterView, 200_000), {
    dot: "working",
    subagents: 1,
  });
  assert.deepEqual(terminalStatus(s, [failed], [], seenAfterView, 200_000), {
    dot: "idle",
    subagents: 0,
  });

  // A subsequent failure after seenAt triggers error again.
  const newerFailure = agent("timeout", 250);
  assert.deepEqual(terminalStatus(s, [failed, newerFailure], [], seenAfterView, 260_000), {
    dot: "error",
    reason: "Agent failed",
    subagents: 0,
  });

  // usage_limit_stopped also clears once seen.
  const stopped = agent("usage_limit_stopped", 300);
  assert.equal(terminalStatus(s, [stopped], [], seenAfterView, 310_000).dot, "error");
  assert.equal(terminalStatus(s, [stopped], [], 300_000, 310_000).dot, "idle");
});

test("ongoing rate_limited, stalled, and non-zero terminal exit remain error after viewing", () => {
  const s = session();
  const seen = 500_000;
  assert.equal(terminalStatus(s, [agent("rate_limited", null)], [], seen, 500_000).dot, "error");
  assert.equal(terminalStatus(s, [agent("stalled", null)], [], seen, 500_000).dot, "error");
  assert.equal(terminalStatus(session({ status: "exited", exit_code: 1 }), [], [], seen, 500_000).dot, "error");
});

test("clock skew is absorbed when latestTerminalFailureAt exceeds local now", () => {
  const s = session();
  const futureFailure = agent("failed", 500);
  const seenOnView = Math.max(100_000, 495_000, latestTerminalFailureAt(s, [futureFailure]));
  assert.equal(seenOnView, 500_000);
  assert.equal(terminalStatus(s, [futureFailure], [], seenOnView, 495_000).dot, "idle");
});
