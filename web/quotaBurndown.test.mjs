import assert from "node:assert/strict";
import test from "node:test";
import { activeBurndown, classifyQuotaWindow, compareQuotaItems, quotaBucketText, quotaItems } from "./src/components/quotaWindow.ts";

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

const item = (id, window, priority = 2) => ({ b: { ...bucket, id, window }, priority });
const orderedWindows = items => items.sort(compareQuotaItems).map(({ b }) => b.window);

test("Antigravity, Claude and Codex align weekly windows before 5h and scoped weeks", () => {
  assert.deepEqual(orderedWindows([
    item("gemini-weekly", "weekly"), item("gemini-5h", "5h"), item("gemini-3p", "3p", 0),
  ]), ["weekly", "5h", "3p"]);
  assert.deepEqual(orderedWindows([
    item("claude-five_hour", "5h"), item("claude-seven_day", "7d"), item("claude-scope-fable", "Fable (7d)"),
  ]), ["7d", "5h", "Fable (7d)"]);
  assert.deepEqual(orderedWindows([item("codex-primary", "7d")]), ["7d"]);
});

test("priority wins, then window rank, preserving provider order for tied scopes", () => {
  assert.deepEqual(orderedWindows([
    item("unknown", "weekly", 0), item("daily", "daily", 1), item("z", "Fable (7d)", 1),
    item("scope-a", "7d", 1), item("short", "5h", 1), item("standard", "weekly", 1),
    item("active", "5h"),
  ]), ["5h", "weekly", "5h", "Fable (7d)", "7d", "daily", "weekly"]);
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
  assert.equal(activeBurndown(bucket, start - 1), null);
  assert.equal(activeBurndown(bucket, start).scheduled, true);
  assert.equal(activeBurndown(bucket, start + 5 * hour - 1).scheduled, true);
  assert.equal(activeBurndown({ ...bucket, reset_time: null }, now), null);
  assert.equal(activeBurndown({ ...bucket, window: "other" }, now), null);
});

test("at and after reset, stale readings are ignored and the waiting frame stays visible", () => {
  for (const window of ["5h", "7d"]) {
    const stale = { ...bucket, window, remaining_fraction: 0.4 };
    const reset = Date.parse(stale.reset_time);
    assert.equal(quotaBucketText(stale, reset - 1).pct, 40);
    for (const time of [reset, reset + hour]) {
      assert.deepEqual(quotaBucketText(stale, time), {
        pct: null, remainingLabel: "Reset", resetLabel: `Next ${window} starts on use`,
      });
      assert.deepEqual(activeBurndown(stale, time), { kind: window, scheduled: false });
    }
  }
});

test("Claude reset windows show when the next window starts without assuming a reading", () => {
  const waiting = { ...bucket, reset_time: null, remaining_fraction: null };
  assert.deepEqual(quotaBucketText(waiting, now), {
    pct: null, remainingLabel: "Reset", resetLabel: "Next 5h starts on use",
  });
  for (const reset_time of [null, iso(2)]) {
    assert.deepEqual(quotaBucketText({ ...waiting, window: "weekly", reset_time }, now), {
      pct: null, remainingLabel: "Reset", resetLabel: "Next 7d starts on use",
    });
  }
});

test("a full Antigravity 3p bucket keeps its measured percentage without a chart", () => {
  const full = { ...bucket, id: "3p", reset_time: null, remaining_fraction: 1 };
  assert.equal(activeBurndown(full, now), null);
  assert.deepEqual(quotaBucketText(full, now), {
    pct: 100, remainingLabel: "100% left", resetLabel: "Next 5h starts on use",
  });
});

test("unknown windows and scheduled windows retain their existing fallbacks", () => {
  const unread = { ...bucket, remaining_fraction: null };
  assert.deepEqual(quotaBucketText({ ...unread, window: "other", reset_time: null }, now), {
    pct: null, remainingLabel: "N/A", resetLabel: "No scheduled reset",
  });
  assert.deepEqual(quotaBucketText(unread, now), {
    pct: null, remainingLabel: "N/A", resetLabel: null,
  });
});

test("Claude keeps the waiting 5h chart between weekly and Fable windows", () => {
  const waiting = { ...bucket, reset_time: null, remaining_fraction: null };
  const weekly = { ...bucket, id: "weekly", window: "7d", reset_time: iso(168) };
  const fable = { ...weekly, id: "scope-fable", window: "Fable (7d)" };
  assert.deepEqual(activeBurndown(waiting, now), { kind: "5h", scheduled: false });
  const items = quotaItems([{ name: "Claude", buckets: [fable, waiting, weekly] }], now, []);
  assert.deepEqual(items.map(item => item.b.window), ["7d", "5h", "Fable (7d)"]);
  assert.equal(items[1].chart.scheduled, false);
});

test("only a scheduled sibling keeps a full unscheduled window visible", () => {
  const full = { ...bucket, reset_time: null, remaining_fraction: 1 };
  const weekly = { ...bucket, id: "weekly", window: "7d", reset_time: iso(168) };
  const items = quotaItems([
    { name: "3p", buckets: [full] },
    { name: "Gemini", buckets: [full, weekly] },
  ], now, []);
  assert.deepEqual(items.map(item => item.group.name), ["Gemini", "Gemini", "3p"]);
  assert.equal(items[0].chart.scheduled, true);
  assert.equal(items[1].chart.scheduled, false);
  assert.equal(items[2].chart, null);
});

test("expired weekly windows discard history while waiting for a reset schedule", () => {
  const weekly = { ...bucket, window: "7d", reset_time: iso(2), remaining_fraction: null };
  const history = { reset_time: iso(2), points: [point(1, 0.8)] };
  assert.deepEqual(activeBurndown(weekly, now, history), { kind: "7d", scheduled: false });
});
