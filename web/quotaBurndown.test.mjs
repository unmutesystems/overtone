import assert from "node:assert/strict";
import test from "node:test";
import { activeBurndown, classifyQuotaWindow } from "./src/components/quotaWindow.ts";

const start = Date.parse("2027-01-02T00:00:00Z");
const hour = 3600000;
const now = start + 2 * hour;
const iso = hours => new Date(start + hours * hour).toISOString();
const bucket = { id: "primary", name: "Primary", window: "5h", reset_time: iso(5), remaining_fraction: 0.7 };
const point = (hours, value) => ({ observed_at: iso(hours), remaining_fraction: value });

test("window classification matches provider labels and bucket IDs, with 5h first", () => {
  for (const [window, id] of [["5h", ""], ["weekly", "five_hour_extra"]]) {
    assert.deepEqual(classifyQuotaWindow(window, id), { kind: "5h", seconds: 18000 });
  }
  for (const [window, id] of [["7d", ""], ["Weekly", ""], ["", "seven_day_sonnet"]]) {
    assert.deepEqual(classifyQuotaWindow(window, id), { kind: "7d", seconds: 604800 });
  }
  assert.deepEqual(classifyQuotaWindow("daily", "other"), { kind: "other", seconds: null });
});

test("overview alone provides the active window and current dot without a synthetic curve", () => {
  const chart = activeBurndown(bucket, now);
  assert.equal(chart.start, start);
  assert.equal(chart.reset, start + 5 * hour);
  assert.equal(chart.remaining, 0.7);
  assert.deepEqual(chart.samples, [{ time: now, value: 0.7 }]);
  assert.equal(chart.showCurve, false);
  assert.equal(activeBurndown({ ...bucket, remaining_fraction: 0 }, now).remaining, 0);
});

test("an unknown weekly reading keeps the frame and can be filled by history", () => {
  const weekly = { ...bucket, window: "weekly", reset_time: iso(168), remaining_fraction: null };
  const chart = activeBurndown(weekly, now);
  assert.equal(chart.start, start);
  assert.deepEqual(chart.samples, []);
  assert.equal(chart.showCurve, false);
  const loaded = activeBurndown(weekly, now, { reset_time: iso(168), current_remaining: 0.8, points: [] });
  assert.equal(loaded.remaining, 0.8);
  assert.equal(loaded.showCurve, false);
});

test("merge only observations from this reset, preserving the overview dot at now", () => {
  const history = {
    reset_time: iso(5), current_remaining: 0.75,
    points: [point(1, 0.8), point(-1, 1), point(0, 0.9), point(2, 0.75), point(3, 0.6)],
  };
  const chart = activeBurndown(bucket, now, history);
  assert.equal(chart.showCurve, true);
  assert.deepEqual(chart.samples, [
    { time: start, value: 0.9 }, { time: start + hour, value: 0.8 }, { time: now, value: 0.7 },
  ]);
  assert.deepEqual(activeBurndown(bucket, now, { ...history, reset_time: iso(4) }), activeBurndown(bucket, now));
});

test("start is inclusive, reset is exclusive, and invalid windows are omitted", () => {
  assert.ok(activeBurndown(bucket, start));
  for (const time of [start - 1, start + 5 * hour, start + 6 * hour]) {
    assert.equal(activeBurndown(bucket, time), null);
  }
  assert.equal(activeBurndown({ ...bucket, reset_time: null }, now), null);
  assert.equal(activeBurndown({ ...bucket, window: "other" }, now), null);
});
