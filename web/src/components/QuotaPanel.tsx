import { useEffect, useState, type ReactNode } from "react";
import { api, formatTime } from "../api";
import type { CostAnalyticsResponse, OverviewResponse, ProviderId, QuotaUsage } from "../types";
import { BrandLogo } from "./BrandLogo";
import { Empty, errorText, Panel, ResetTime, toText, useThrottled } from "./shared";
import { useLoadError, useStatusToast } from "./toast";

const PROVIDERS = [
  { id: "antigravity", label: "Antigravity" },
  { id: "claude", label: "Claude (claude.ai)" },
  { id: "codex", label: "Codex (ChatGPT)" },
] as const satisfies readonly { id: ProviderId; label: string }[];

export function QuotaPanel({ overview, revision, actions }: {
  overview: OverviewResponse;
  revision: number;
  actions: ReactNode;
}) {
  const [limits, setLimits] = useState<CostAnalyticsResponse["plan_limits_and_resets"]>();
  const [error, setError, retry] = useLoadError();
  useStatusToast(error && `Could not load quota history: ${error}`);

  // Limit events and quota fallbacks share an endpoint that runs auth checks.
  const load = useThrottled(async () => {
    try {
      setLimits((await api.getCostAnalytics()).plan_limits_and_resets);
      setError("");
    } catch (e) {
      setError(errorText(e));
    }
  }, 20_000);
  useEffect(load, [load, revision, retry]);

  const events = limits?.claude_recent_limit_events ?? [];
  const antigravity = overview.antigravity_orchestrator_usage ?? limits?.antigravity;
  const claudeNote = limits?.claude_plan_quota?.note;
  return (
    <Panel title="Provider Quotas & Auth" actions={actions}>
      <div className="provider-grid">
        {PROVIDERS.map(({ id, label }) => {
          const quota = overview.provider_quotas?.[id] ?? limits?.providers?.[id];
          const auth = overview.provider_auth?.[id] ?? (id === "claude" ? overview.claude_subscription_auth : null);
          const account = quota?.account || auth?.account;
          const details = auth?.details;
          const plan = details?.plan_type ?? details?.planType ?? details?.plan ?? quota?.plan_type;
          const usage = quota ?? (id === "antigravity" ? antigravity : undefined);
          return (
            <section className="provider-card" key={id}>
              <header>
                <div className="provider-title">
                  <h3><BrandLogo name={id} />{label}</h3>
                  {account && <p className="provider-account" title={account}>{account}</p>}
                </div>
                {auth && <span className={`provider-badge ${auth.ok ? "ok" : "ng"}`}>{auth.ok ? "OK" : "Failed"}</span>}
              </header>
              <dl className="kv">
                {auth && (
                  <>
                    <FragmentRow label="Method" value={auth.auth_method} />
                    <FragmentRow label="Billing mode" value={auth.billing_mode} />
                    {!!details?.subscriptionType && <FragmentRow label="Subscription" value={toText(details.subscriptionType)} />}
                    {!!details?.planTier && <FragmentRow label="Plan tier" value={toText(details.planTier)} />}
                    {typeof details?.loginExpiresAt === "string" && (
                      <FragmentRow label="Login expires" value={formatTime(details.loginExpiresAt)} />
                    )}
                  </>
                )}
                {!!plan && <FragmentRow label="Plan" value={toText(plan)} />}
              </dl>
              {!auth && <Empty>Authentication status unavailable.</Empty>}
              {auth?.reason && <p className="note">{auth.reason}</p>}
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
      {events.length > 0 && (
        <details>
          <summary>Recent limit events ({events.length})</summary>
          <div className="table-wrap">
            <table className="data">
              <thead>
                <tr>
                  <th>Observed</th>
                  <th>Provider / scope</th>
                  <th>Reset</th>
                  <th>Message</th>
                </tr>
              </thead>
              <tbody>
                {events.map((ev, i) => (
                  <tr key={i}>
                    <td className="mono">{formatTime(ev.observed_at)}</td>
                    <td className="mono">
                      {ev.provider} / {ev.scope}
                    </td>
                    <td>
                      <ResetTime iso={ev.reset_at} />
                    </td>
                    <td className="wrap">{ev.message}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </Panel>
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

function FragmentRow({ label, value }: { label: string; value: string }) {
  return (
    <>
      <dt>{label}</dt>
      <dd className="mono">{value}</dd>
    </>
  );
}
