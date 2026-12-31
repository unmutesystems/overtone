import assert from "node:assert/strict";
import test from "node:test";
import { computeStickyPrompt } from "./src/components/transcriptSticky.ts";

const user = (id, top, height = 60) => ({ id, top, height, bottom: top + height });
const sticky = (...users) => computeStickyPrompt(users, 108, 60);

test("no user prompts", () => {
  assert.equal(sticky(), null);
});

test("prompts still in view, including exactly at the top, stay inline", () => {
  assert.equal(sticky(user("a", 0), user("b", 80)), null);
});

test("short prompts stick immediately, including at the height limit", () => {
  for (const height of [60, 108]) {
    assert.deepEqual(sticky(user("a", -0.5, height)), { id: "a", offsetY: 0 });
  }
});

test("long prompts scroll normally until only the compact height remains", () => {
  assert.equal(sticky(user("a", -191, 300)), null);
  assert.deepEqual(sticky(user("a", -192, 300)), { id: "a", offsetY: 0 });
  assert.deepEqual(sticky(user("a", -400, 300)), { id: "a", offsetY: 0 });
});

test("the next prompt pushes by the measured bar height", () => {
  const a = user("a", -100);
  assert.equal(sticky(a, user("b", 60)).offsetY, 0);
  assert.equal(sticky(a, user("b", 45)).offsetY, -15);
  assert.equal(computeStickyPrompt([a, user("b", 45)], 108, 200).offsetY, -155);
  assert.equal(sticky(a, user("b", 0)).offsetY, -60);
});

test("consecutive prompts replace the previous one even while a long prompt is scrolling", () => {
  const a = user("a", -81);
  assert.deepEqual(sticky(a, user("b", -1)), { id: "b", offsetY: 0 });
  assert.equal(sticky(a, user("b", -1, 300)), null);
});
