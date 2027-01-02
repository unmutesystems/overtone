import assert from "node:assert/strict";
import test from "node:test";
import { chromeOffset, scrollPosition } from "./src/components/mobileChrome.ts";

test("tracks fractional movement in either direction and clamps at both ends", () => {
  assert.equal(chromeOffset(0, 44, 100, 112.5, 500), 12.5);
  assert.equal(chromeOffset(12.5, 44, 112.5, 180, 500), 44);
  assert.equal(chromeOffset(44, 44, 180, 167, 500), 31);
  assert.equal(chromeOffset(31, 44, 167, 12, 500), 0);
});

test("overscroll and rebound add no artificial movement", () => {
  assert.equal(scrollPosition(-18, 500), 0);
  assert.equal(scrollPosition(520, 500), 500);
  assert.equal(chromeOffset(12, 44, 490, 520, 500), 22);
  assert.equal(chromeOffset(22, 44, 520, 500, 500), 22);
  assert.equal(chromeOffset(44, 44, 5, -18, 500), 0);
  assert.equal(chromeOffset(0, 44, -18, 0, 500), 0);
});

test("expanding a pane at the bottom does not reverse the drag", () => {
  assert.equal(chromeOffset(44, 44, 500, 456, 456), 44);
  assert.equal(chromeOffset(44, 44, 456, 452, 456), 40);
});

test("content shorter than one bar of overflow stays stable", () => {
  assert.equal(chromeOffset(0, 44, 0, 20, 35), 0);
  assert.equal(chromeOffset(0, 44, 0, 44, 44), 0);
  assert.equal(chromeOffset(0, 44, 0, 24, 50), 24);
  assert.equal(chromeOffset(24, 44, 24, 26, 26), 26);
  assert.equal(chromeOffset(26, 44, 26, 24, 24), 26);
});
