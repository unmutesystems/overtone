import { BrandLogo } from "./BrandLogo";
import { formatTime } from "../api";
import type { QuotaUsage, OverviewResponse, ProviderId } from "../types";
import { Empty, ResetTime } from "./shared";

export const PROVIDERS = [
  { id: "antigravity", label: "Antigravity" },
  { id: "claude", label: "Claude (claude.ai)" },
  { id: "codex", label: "Codex (ChatGPT)" },
] as const satisfies readonly { id: ProviderId; label: string }[];

export function ProviderQuotasGrid({
  providers,
  antigravity,
  claudeNote,
}: {
  providers?: OverviewResponse["provider_quotas"];
  antigravity?: QuotaUsage;
  claudeNote?: string;
}) {
  return (
    <div className="provider-grid">
      {PROVIDERS.map(({ id, label }) => {
        const quota = providers?.[id];
        const usage = quota ?? (id === "antigravity" ? antigravity : undefined);
        return (
          <section className="provider-card" key={id}>
            <header>
              <div className="provider-title">
                <h3><BrandLogo name={id} />{label}</h3>
                {quota?.account && <p className="provider-account" title={quota.account}>{quota.account}</p>}
              </div>
              {quota?.plan_type && <span className="provider-badge">{quota.plan_type}</span>}
            </header>
            {usage?.available && usage.groups.some((group) => group.buckets.length) ? (
              <QuotaGroups usage={usage} />
            ) : (
              <Empty>{usage?.reason || (id === "claude" && !quota && claudeNote) || "Remaining quota unavailable."}</Empty>
            )}
            {(quota?.source || usage?.collected_at) && (
              <footer className="note">
                {quota?.source && <span>Source: {quota.source}</span>}
                {usage?.collected_at && <span>Updated: {formatTime(usage.collected_at)}</span>}
              </footer>
            )}
          </section>
        );
      })}
    </div>
  );
}

function QuotaGroups({ usage }: { usage: QuotaUsage }) {
  return (
    <div className="quota">
      {usage.groups.map((group) => (
        <div key={group.name} className="quota-group">
          <strong title={group.description}>{group.name}</strong>
          {group.buckets.map((b) => {
            const fraction = b.remaining_fraction;
            const known = typeof fraction === "number" && Number.isFinite(fraction);
            const pct = known ? Math.min(100, Math.max(0, fraction * 100)) : 0;
            const level = !known ? "none" : pct <= 10 ? "critical" : pct <= 25 ? "warning" : "good";
            return (
              <div key={b.id} className="quota-row" title={b.description}>
                <span className="quota-window">{b.window || b.name}</span>
                <span
                  className={`meter meter-${level}`}
                  role={known ? "meter" : undefined}
                  aria-valuenow={known ? Math.round(pct) : undefined}
                  aria-valuemin={known ? 0 : undefined}
                  aria-valuemax={known ? 100 : undefined}
                  aria-label={known ? `${group.name} ${b.name}` : undefined}
                >
                  <i style={{ width: `${pct}%` }} />
                </span>
                <span className="quota-pct">{known ? `${pct.toFixed(0)}% left` : "N/A"}</span>
                <span className="quota-reset">
                  {b.reset_time ? <ResetTime iso={b.reset_time} /> : <span className="dim">No scheduled reset</span>}
                </span>
              </div>
            );
          })}
        </div>
      ))}
    </div>
  );
}
