import type { QuotaBucket, QuotaBurndownSeries } from "../types";

// Keep in sync with telemetry.classify_quota_window.
export function classifyQuotaWindow(window: string, bucketId: string) {
  const text = `${window} ${bucketId}`.toLowerCase();
  if (text.includes("5h") || text.includes("five_hour")) return { kind: "5h", seconds: 18000 };
  if (text.includes("7d") || text.includes("weekly") || text.includes("seven_day")) {
    return { kind: "7d", seconds: 604800 };
  }
  return { kind: "other", seconds: null };
}

function quotaWindowRank(bucket: QuotaBucket) {
  const { kind } = classifyQuotaWindow(bucket.window, bucket.id || bucket.name);
  if (kind === "7d") {
    const scoped = /scope/i.test(bucket.id) || /\([^)]+\)/.test(bucket.window);
    return scoped ? 2 : 0;
  }
  return kind === "5h" ? 1 : 3;
}

type QuotaItem = { b: QuotaBucket; priority: number };

export function compareQuotaItems(a: QuotaItem, b: QuotaItem) {
  return b.priority - a.priority || quotaWindowRank(a.b) - quotaWindowRank(b.b);
}

export function activeBurndown(bucket: QuotaBucket, now: number, history?: QuotaBurndownSeries) {
  const { kind, seconds } = classifyQuotaWindow(bucket.window, bucket.id || bucket.name);
  if (!seconds) return null;
  const reset = Date.parse(bucket.reset_time ?? "");
  const start = reset - seconds * 1000;
  if (!(start <= now && now < reset)) return null;

  // A refresh can leave the previous window's history in memory.
  const series = Date.parse(history?.reset_time ?? "") === reset ? history : undefined;
  const samples = (series?.points ?? [])
    .map(p => ({ time: Date.parse(p.observed_at), value: p.remaining_fraction }))
    .filter(p => p.time >= start && p.time <= now && p.value >= 0 && p.value <= 1)
    .sort((a, b) => a.time - b.time);
  const remaining = bucket.remaining_fraction ?? series?.current_remaining ?? samples.at(-1)?.value;
  if (remaining != null) {
    if (samples.at(-1)?.time === now) samples.pop();
    samples.push({ time: now, value: remaining });
  }
  return { kind, now, start, reset, samples, remaining, showCurve: samples.length > 1 };
}
