import assert from "node:assert/strict";
import test from "node:test";
import { captureOutput, delivery, shellPrompt } from "./src/components/shellWriteback.ts";

test("captures a scrolled viewport independently of history and selection", () => {
  const rows = ["older", "a ", "wrap", "  next", "", "latest", "", ""];
  const active = {
    viewportY: 1,
    length: rows.length,
    getLine: i => i >= rows.length ? undefined : ({
      isWrapped: i === 2,
      translateToString: trim => trim ? rows[i].trimEnd() : rows[i],
    }),
  };
  const term = { buffer: { active }, rows: 4, getSelection: () => "\x1b[31mred\x1b[0m\r\nblue\r\n" };
  assert.deepEqual(captureOutput(term), {
    selection: "red\nblue", screen: "a wrap\n  next", all: "older\na wrap\n  next\n\nlatest",
  });
  active.viewportY = 2;
  assert.equal(captureOutput(term).screen, "wrap\n  next\n\nlatest");
  active.viewportY = 6;
  assert.equal(captureOutput(term).screen, "");
});

test("inline limits are inclusive and either overflow requires a log", () => {
  const lines = n => Array(n).fill("x").join("\n");
  assert.deepEqual(delivery(lines(30)), { inline: true, count: "30 lines" });
  assert.equal(delivery(lines(31)).inline, false);
  assert.deepEqual(delivery("x".repeat(2000)), { inline: true, count: "1 line" });
  assert.equal(delivery("x".repeat(2001)).inline, false);
});

test("inline output keeps nested fences and log references stay single-line", () => {
  assert.equal(shellPrompt("ok", ""), "Shell output:\n```text\nok\n```");
  assert.equal(shellPrompt("```", " check "), "check\n````text\n```\n````");
  assert.equal(shellPrompt("a\nb", "check\r\n\x1b[201~this", "/a b.log"),
    "check this — Shell output (2 lines): /a b.log");
});
