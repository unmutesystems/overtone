import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { QuotaBurndownSeries, QuotaHistoryResponse } from "../types";
import { BrandLogo } from "./BrandLogo";
import { Panel, useThrottled } from "./shared";

const windows = ["7d", "5h"] as const;
const percent = (fraction: number) => `${Math.round(fraction * 100)}%`;

function activeWindow(series: QuotaBurndownSeries, now: number) {
  const reset = Date.parse(series.reset_time ?? "");
  const start = series.window_start ? Date.parse(series.window_start)
    : reset - (series.window_seconds ?? 0) * 1000;
  if (!(start <= now && now < reset)) return [];
  return [{ series, start, reset, now }];
}

interface Pace {
  label: string;
  tone?: "fail" | "limit" | "run";
  summary: string;
  projection?: { x: number; y: number };
}

function pace(remaining: number, elapsed: number, duration: number): Pace {
  const burned = 1 - remaining;
  if (!burned) return { label: "Unused", summary: "No usage yet in this window" };
  if (!remaining) return { label: "Depleted", tone: "fail", summary: "No quota left until reset" };
  if (elapsed < 0.05) return { label: "Early", summary: "Waiting for 5% of the window to estimate pace" };

  // Average consumption since the window opened, in full quotas per window.
  const rate = burned / elapsed;
  const end = Math.min(1, 1 / rate);
  const minutes = Math.max(1, Math.round((1 - end) * duration / 60_000));
  const early = minutes >= 60 ? `${Math.round(minutes / 60)}h` : `${minutes}m`;
  const summary = rate > 1 ? `May run out ~${early} before reset`
    : `At current pace: ~${percent(1 - rate)} left at reset`;
  const status: Pick<Pace, "label" | "tone"> = rate > 1.1 ? { label: "Fast burn", tone: "limit" }
    : rate < 0.9 ? { label: "Ahead of pace", tone: "run" }
    : { label: "On pace", tone: "run" };
  return { ...status, summary, projection: { x: end * 100, y: Math.min(rate, 1) * 100 } };
}

function BurndownCard({ series, start, reset, now }: ReturnType<typeof activeWindow>[number]) {
  const duration = reset - start;
  const elapsed = (now - start) / duration;
  const samples = series.points.map(p => ({ time: Date.parse(p.observed_at), value: p.remaining_fraction }))
    .filter(p => p.time >= start && p.time <= now && p.value >= 0 && p.value <= 1)
    .sort((a, b) => a.time - b.time);
  const remaining = series.current_remaining ?? samples.at(-1)?.value;
  const title = series.bucket_name || series.group_name || series.bucket_id;
  const tick = (time: number) => series.window_kind === "7d"
    ? new Date(time).toLocaleDateString("en-US", { month: "short", day: "numeric" })
    : new Date(time).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });

  const status = remaining == null ? undefined : pace(remaining, elapsed, duration);
  const projection = status?.projection;
  if (remaining != null) {
    if (samples.at(-1)?.time === now) samples.pop();
    samples.push({ time: now, value: remaining });
  }
  const points = samples.map(({ time, value }) => ({
    time, value, x: (time - start) / duration * 100, y: (1 - value) * 100,
  }));
  const current = points.at(-1);
  const path = points.map(p => `${p.x},${p.y}`).join(" ");
  const curve = points.length === 1 ? `0,0 ${path}` : path;
  const nowX = `${elapsed * 100}%`;

  return (
    <section className="provider-card burndown-card">
      <header>
        <div className="provider-title">
          <h3><BrandLogo name={series.provider} />{series.label}</h3>
          <span className="note">{title}</span>
        </div>
        {remaining != null && <strong>{percent(remaining)} left</strong>}
      </header>
      {current && status ? <>
        <svg className="burndown-plot" role="img" aria-label={`${title} remaining, ${tick(start)} to ${tick(reset)}. Dashed line shows ideal pace.`}>
          {[0, 25, 50, 75, 100].map(y => (
            <g key={y}>
              <line x2="100%" y1={`${y}%`} y2={`${y}%`} stroke="var(--line)" />
              {y % 50 === 0 && <text x="-7" y={`${y}%`} dy="4" textAnchor="end">{100 - y}%</text>}
            </g>
          ))}
          <line x1={nowX} x2={nowX} y2="100%" stroke="var(--line2)" />
          <text x={nowX} y="-9" textAnchor={elapsed < .1 ? "start" : elapsed > .9 ? "end" : "middle"}>Now</text>
          <text y="100%" dy="18">{tick(start)}</text>
          <text x="100%" y="100%" dy="18" textAnchor="end">{tick(reset)}</text>
          <line x2="100%" y2="100%" stroke="var(--ink3)" strokeDasharray="5 4"><title>Ideal pace</title></line>
          <svg viewBox="0 0 100 100" preserveAspectRatio="none" overflow="visible">
            <polygon points={`${points.length === 1 ? 0 : points[0].x},100 ${curve} ${current.x},100`} fill="var(--accent)" fillOpacity=".1" />
            <polyline points={curve} fill="none" stroke="var(--accent)" strokeWidth="2"
              strokeLinejoin="round" vectorEffect="non-scaling-stroke" />
            {projection && <line x1={current.x} y1={current.y} x2={projection.x} y2={projection.y}
              stroke="var(--accent)" strokeWidth="2" strokeDasharray="1 5" strokeLinecap="round"
              vectorEffect="non-scaling-stroke"><title>{status.summary}</title></line>}
          </svg>
          {points.map((p, i) => (
            <circle key={i} cx={`${p.x}%`} cy={`${p.y}%`} r={p === current ? 4 : 1.6}
              fill="var(--accent)" stroke="transparent" strokeWidth="6">
              <title>{`${new Date(p.time).toLocaleString()} · ${Number((p.value * 100).toFixed(2))}% left`}</title>
            </circle>
          ))}
        </svg>
        <footer className="note">
          <span className={`provider-badge ${status.tone ?? ""}`}>{status.label}</span>
          {status.summary}
        </footer>
      </> : <p className="note">Waiting for a quota reading.</p>}
    </section>
  );
}

export function QuotaBurndown({ revision, refresh }: { revision: number; refresh: number }) {
  const [history, setHistory] = useState<QuotaHistoryResponse | null>();
  const [selected, setSelected] = useState<typeof windows[number]>("7d");
  const request = useRef(0);
  async function load() {
    const id = ++request.current;
    // Older daemons may lack this endpoint. Ignore late responses after a manual refresh.
    const result = await api.getQuotaHistory().catch(() => null);
    if (request.current === id) setHistory(result);
  }
  const scheduledLoad = useThrottled(load, 20_000);
  useEffect(scheduledLoad, [revision, scheduledLoad]);
  useEffect(() => { if (refresh) void load(); }, [refresh]);

  const now = Date.parse(history?.generated_at ?? "");
  const cards = history?.series?.flatMap(series => activeWindow(series, now)) ?? [];
  const available = windows.filter(kind => cards.some(c => c.series.window_kind === kind));
  const active = available.includes(selected) ? selected : available[0];
  return (
    <Panel title="Quota Burndown" actions={
      <div className="burndown-tabs" role="group" aria-label="Quota window">
        {available.map(kind => (
          <button key={kind} type="button" className={`btn btn-xs${kind === active ? " btn-primary" : ""}`}
            aria-pressed={kind === active} onClick={() => setSelected(kind)}>{kind}</button>
        ))}
      </div>
    }>
      {active ? <div className="provider-grid burndown-grid">
        {cards.filter(c => c.series.window_kind === active).map(card => (
          <BurndownCard key={JSON.stringify([card.series.provider, card.series.group_name, card.series.bucket_id])} {...card} />
        ))}
      </div> : <p className="note">{history === undefined ? "Loading quota history…"
        : history === null ? "Quota history unavailable." : "Waiting for an active quota window with a reset time."}</p>}
    </Panel>
  );
}
