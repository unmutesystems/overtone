import { type activeBurndown, nextWindowLabel } from "./quotaWindow";

const percent = (fraction: number) => `${Math.round(fraction * 100)}%`;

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

type Burndown = NonNullable<ReturnType<typeof activeBurndown>>;

export function BucketBurndown({ chart, title }: { chart: Burndown; title: string }) {
  const { kind, scheduled } = chart;
  const duration = scheduled ? chart.reset - chart.start : 0;
  const elapsed = scheduled ? (chart.now - chart.start) / duration : 0;
  const tick = (time: number) => kind === "7d"
    ? new Date(time).toLocaleDateString("en-US", { month: "short", day: "numeric" })
    : new Date(time).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });

  const startLabel = scheduled ? tick(chart.start) : kind === "7d" ? "0d" : "0h";
  const endLabel = scheduled ? tick(chart.reset) : kind;
  const status = scheduled && chart.remaining != null ? pace(chart.remaining, elapsed, duration) : undefined;
  const projection = status?.projection;
  const points = scheduled ? chart.samples.map(({ time, value }) => ({
    time, value, x: (time - chart.start) / duration * 100, y: (1 - value) * 100,
  })) : [];
  const current = points.at(-1);
  const curve = points.map(p => `${p.x},${p.y}`).join(" ");
  const nowX = `${elapsed * 100}%`;

  return (
    <div className="bucket-burndown">
      <svg className="burndown-plot" role="img" aria-label={`${title} remaining, ${startLabel} to ${endLabel}. Dashed line shows ideal pace.`}>
        {[0, 25, 50, 75, 100].map(y => (
          <g key={y}>
            <line x2="100%" y1={`${y}%`} y2={`${y}%`} stroke="var(--line)" />
            {y % 50 === 0 && <text x="-7" y={`${y}%`} dy="4" textAnchor="end">{100 - y}%</text>}
          </g>
        ))}
        {scheduled && (
          <>
            <line x1={nowX} x2={nowX} y2="100%" stroke="var(--line2)" />
            <text x={nowX} y="-9" textAnchor={elapsed < .1 ? "start" : elapsed > .9 ? "end" : "middle"}>Now</text>
          </>
        )}
        <text y="100%" dy="18">{startLabel}</text>
        <text x="100%" y="100%" dy="18" textAnchor="end">{endLabel}</text>
        <line x2="100%" y2="100%" stroke="var(--ink3)" strokeDasharray="5 4"><title>Ideal pace</title></line>
        <svg viewBox="0 0 100 100" preserveAspectRatio="none" overflow="visible">
          {scheduled && chart.showCurve && current && (
            <>
              <polygon points={`${points[0].x},100 ${curve} ${current.x},100`} fill="var(--accent)" fillOpacity=".1" />
              <polyline points={curve} fill="none" stroke="var(--accent)" strokeWidth="2"
                strokeLinejoin="round" vectorEffect="non-scaling-stroke" />
            </>
          )}
          {current && projection && <line x1={current.x} y1={current.y} x2={projection.x} y2={projection.y}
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
      <div className="burndown-pace">
        {status ? (
          <>
            <span className={`provider-badge ${status.tone ?? ""}`}>{status.label}</span>
            <span>{status.summary}</span>
          </>
        ) : <span className="dim">{scheduled ? "Waiting for a quota reading." : nextWindowLabel(kind)}</span>}
      </div>
    </div>
  );
}
