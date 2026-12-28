import { formatTime } from "../api";
import type { OverviewResponse } from "../types";
import { BrandLogo } from "./BrandLogo";
import { PROVIDERS } from "./QuotaPanel";
import { Empty, Panel, toText } from "./shared";

export function SubscriptionAuth({ overview }: { overview: OverviewResponse }) {
  const policy = overview.billing_policy;
  const flag = (on: boolean) => <b className={on ? "" : "dim"}>{on ? "ON" : "OFF"}</b>;

  return (
    <>
      <Panel title="Subscription Auth">
        <div className="provider-grid">
          {PROVIDERS.map(({ id, label }) => {
            const auth = overview.provider_auth?.[id] ?? (id === "claude" ? overview.claude_subscription_auth : null);
            const details = auth?.details;
            const plan = details?.plan_type ?? details?.planType ?? details?.plan ?? overview.provider_quotas?.[id]?.plan_type;
            return (
              <section key={id} className="provider-card">
                <header>
                  <h3><BrandLogo name={id} />{label}</h3>
                  {auth && <span className={`provider-badge ${auth.ok ? "ok" : "ng"}`}>{auth.ok ? "OK" : "Failed"}</span>}
                </header>
                {auth ? (
                  <>
                    <dl className="kv">
                      <FragmentRow label="Method" value={auth.auth_method} />
                      <FragmentRow label="Billing mode" value={auth.billing_mode} />
                      {!!plan && <FragmentRow label="Plan" value={toText(plan)} />}
                      {!!details?.subscriptionType && <FragmentRow label="Subscription" value={toText(details.subscriptionType)} />}
                      {!!details?.planTier && <FragmentRow label="Plan tier" value={toText(details.planTier)} />}
                      {typeof details?.loginExpiresAt === "string" && (
                        <FragmentRow label="Login expires" value={formatTime(details.loginExpiresAt)} />
                      )}
                    </dl>
                    {auth.reason && <footer className="note">{auth.reason}</footer>}
                  </>
                ) : (
                  <Empty>Authentication status unavailable.</Empty>
                )}
              </section>
            );
          })}
        </div>
      </Panel>

      <Panel title="Billing Policy">
        <dl className="kv">
          <dt>Prefer subscription</dt>
          <dd>{flag(policy.prefer_subscription)}</dd>
          <dt>Paid API</dt>
          <dd>{flag(policy.allow_paid_api)}</dd>
          <dt>Auto fallback to paid</dt>
          <dd>{flag(policy.allow_auto_fallback_to_paid)}</dd>
          <dt>Wait &amp; resume on rate limit</dt>
          <dd>{flag(policy.wait_and_resume_on_rate_limit)}</dd>
          <dt>Passive telemetry only</dt>
          <dd>{flag(overview.telemetry_policy.passive_only)}</dd>
          <dt>AI log summary</dt>
          <dd>{flag(overview.telemetry_policy.ai_summary_enabled)}</dd>
        </dl>
      </Panel>
    </>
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
