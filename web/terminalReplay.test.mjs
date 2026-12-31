import assert from "node:assert/strict";
import test from "node:test";
import {
  ALT_SCREEN_RESTORE, TRUNCATED_REPLAY_BYTES, bounceCols, hasAltScreenSwitch, isBrokenReplay,
} from "./src/components/terminalReplay.ts";

const bytes = (text) => new TextEncoder().encode(text);
const DIFF = "\x1b[45;42H\x1b[1K \x1b[33ma\x1b[m";
const history = (size, extra = "") => bytes(extra + DIFF.repeat(Math.ceil(size / DIFF.length))).slice(0, size);

test("detects every alt screen switch, alone or among other modes", () => {
  for (const mode of ["1049", "1047", "47", "1049;2004", "25;47", "1;1047;25"]) {
    for (const end of "hl") assert.equal(hasAltScreenSwitch(bytes(`あ\x1b[?${mode}${end}x`)), true, mode + end);
  }
  for (const text of ["", DIFF, "\x1b[?2004h", "\x1b[?10490h", "\x1b[?147h", "\x1b[47h", "[?1049h", "\x1b[?1049", "\x1b[?1049$p"]) {
    assert.equal(hasAltScreenSwitch(bytes(text)), false, JSON.stringify(text));
  }
});

test("only a trimmed history of a running agy without a switch is broken", () => {
  const trimmed = history(TRUNCATED_REPLAY_BYTES);
  assert.equal(isBrokenReplay("agy", false, trimmed), true);
  assert.equal(isBrokenReplay("agy", false, history(128 * 1024)), true);
  assert.equal(isBrokenReplay("agy", false, trimmed.slice(1)), false);
  assert.equal(isBrokenReplay("agy", true, trimmed), false);
  for (const preset of ["shell", "claude", "codex"]) assert.equal(isBrokenReplay(preset, false, trimmed), false);
  assert.equal(isBrokenReplay("agy", false, history(128 * 1024, "\x1b[?1049h")), false);
});

test("the restore sequence resets first and enters the alt screen", () => {
  assert.ok(ALT_SCREEN_RESTORE.startsWith("\x1bc\x1b[?1049h"));
  assert.equal(hasAltScreenSwitch(bytes(ALT_SCREEN_RESTORE)), true);
  for (const mode of [2004, 1004, 1002, 1003, 1006]) assert.ok(ALT_SCREEN_RESTORE.includes(`\x1b[?${mode}h`));
});

test("a resize bounce always changes the width and stays valid", () => {
  assert.equal(bounceCols(120), 119);
  assert.equal(bounceCols(2), 1);
  assert.equal(bounceCols(1), 2);
});
