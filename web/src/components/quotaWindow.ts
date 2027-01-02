import type { QuotaBucket, QuotaBurndownSeries, QuotaGroup } from "../types";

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

export function quotaItems(groups: QuotaGroup[], now: number, series: QuotaBurndownSeries[]) {
  return groups.flatMap(group => {
    const hasActiveWindow = group.buckets.some(b => windowBounds(b, now)?.scheduled);
    return group.buckets.map(b => {
      const matches = series.filter(item => item.bucket_id === (b.id || b.name));
      const match = matches.length === 1 ? matches[0] : matches.find(item => item.group_name === group.name);
      const chart = activeBurndown(b, now, match, hasActiveWindow);
      return { group, b, chart, priority: chart ? 2 : b.reset_time ? 1 : 0 };
    });
  }).sort(compareQuotaItems);
}

function windowBounds(bucket: QuotaBucket, now: number) {
  const { kind, seconds } = classifyQuotaWindow(bucket.window, bucket.id || bucket.name);
  if (!seconds) return null;
  const reset = Date.parse(bucket.reset_time ?? "");
  const start = reset - seconds * 1000;
  const expired = Boolean(bucket.reset_time) && reset <= now;
  if (!bucket.reset_time || expired) return { kind, scheduled: false, expired } as const;
  if (!(start <= now)) return null;
  return { kind, scheduled: true, start, reset } as const;
}

export function nextWindowLabel(kind: string) {
  return `Next ${kind} starts on use`;
}

export function quotaBucketText(bucket: QuotaBucket, now: number) {
  const bounds = windowBounds(bucket, now);
  const waiting = bounds?.scheduled === false;
  const fraction = waiting && bounds.expired ? null : bucket.remaining_fraction;
  const pct = fraction !== null && Number.isFinite(fraction)
    ? Math.min(100, Math.max(0, fraction * 100)) : null;
  return {
    pct,
    remainingLabel: pct !== null ? `${pct.toFixed(0)}% left` : waiting ? "Reset" : "N/A",
    resetLabel: waiting ? nextWindowLabel(bounds.kind) : bucket.reset_time ? null : "No scheduled reset",
  };
}

export function activeBurndown(
  bucket: QuotaBucket, now: number, history?: QuotaBurndownSeries, hasActiveWindow = false,
) {
  const bounds = windowBounds(bucket, now);
  if (!bounds) return null;
  if (!bounds.scheduled) {
    if (!bounds.expired && !hasActiveWindow && bucket.remaining_fraction !== null) return null;
    return { kind: bounds.kind, scheduled: false } as const;
  }
  const { start, reset } = bounds;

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
  return { ...bounds, now, samples, remaining, showCurve: samples.length > 1 };
}
