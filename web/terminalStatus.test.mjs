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
  created_at: iso(60),
  started_at: iso(60),
  finished_at: finished ? iso(finished) : null,
  updated_at: iso(finished || 200),
  ...overrides,
});

test("failed and usage_limit_stopped subagents clear once viewed and return on a newer failure", () => {
  const s = session({ last_output_at: iso(100), created_at: iso(50) });
  const failed = agent("failed", 150);
  // A parallel subagent that started BEFORE the failure does not hide the failure.
  const parallelRunning = agent("running", null, { created_at: iso(120), started_at: iso(120), updated_at: iso(180) });

  assert.deepEqual(terminalStatus(s, [failed, parallelRunning], [], 100_000, 200_000), {
    dot: "error",
    reason: "Agent failed",
    subagents: 1,
  });

  // Viewing updates seenAt to cover the failure finish timestamp -> clears to working/idle.
  const seenAfterView = Math.max(100_000, 200_000, latestTerminalFailureAt(s, [failed, parallelRunning]));
  assert.deepEqual(terminalStatus(s, [failed, parallelRunning], [], seenAfterView, 200_000), {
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

test("a newer running or completed subagent clears earlier subagent error without viewing", () => {
  const s = session({ last_output_at: iso(100), created_at: iso(50) });
  const failed = agent("failed", 150, { created_at: iso(100), started_at: iso(100) });
  const retryRunning = agent("running", null, { created_at: iso(160), started_at: iso(160), updated_at: iso(180) });

  // New subagent started after the failure -> immediately switches to blue (working).
  assert.deepEqual(terminalStatus(s, [failed, retryRunning], [], 100_000, 200_000), {
    dot: "working",
    subagents: 1,
  });

  // When the retry completes, the older failure does not return; new output shows ready (green).
  const retryCompleted = agent("completed", 210, { created_at: iso(160), started_at: iso(160) });
  const sAfterOutput = session({ last_output_at: iso(215), created_at: iso(50) });
  assert.deepEqual(terminalStatus(sAfterOutput, [failed, retryCompleted], [], 100_000, 230_000), {
    dot: "ready",
    subagents: 0,
  });
});

test("errorClearedAt clears past error when terminal starts a new blue turn without hiding green ready", () => {
  const s = session({ last_output_at: iso(210), created_at: iso(50) });
  const failed = agent("failed", 150);
  // Still working (blue) right after output at 210s.
  assert.equal(terminalStatus(s, [failed], [], 100_000, 212_000, 150_000).dot, "working");
  // Once quiet, output at 210s > seenAt 100s -> becomes ready (green), not error or idle.
  assert.equal(terminalStatus(s, [failed], [], 100_000, 220_000, 150_000).dot, "ready");
});

test("ongoing rate_limited, stalled, and non-zero terminal exit remain error after viewing or newer work", () => {
  const s = session();
  const seen = 500_000;
  const newer = agent("running", null, { created_at: iso(400), started_at: iso(400) });
  assert.equal(terminalStatus(s, [agent("rate_limited", null), newer], [], seen, 500_000, seen).dot, "error");
  assert.equal(terminalStatus(s, [agent("stalled", null), newer], [], seen, 500_000, seen).dot, "error");
  assert.equal(terminalStatus(session({ status: "exited", exit_code: 1 }), [newer], [], seen, 500_000, seen).dot, "error");
});

test("clock skew is absorbed when latestTerminalFailureAt exceeds local now", () => {
  const s = session();
  const futureFailure = agent("failed", 500);
  const seenOnView = Math.max(100_000, 495_000, latestTerminalFailureAt(s, [futureFailure]));
  assert.equal(seenOnView, 500_000);
  assert.equal(terminalStatus(s, [futureFailure], [], seenOnView, 495_000).dot, "idle");
});
