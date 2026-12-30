import { useEffect, useRef, useState } from "react";
import { api, formatTime } from "../api";
import type { ModelEntry, ModelsResponse, OverviewResponse } from "../types";
import { BrandLogo } from "./BrandLogo";
import { PROVIDERS } from "./QuotaPanel";
import { Empty, errorText, Panel, toText } from "./shared";
import { useToast } from "./toast";

const providerKeys = { antigravity: "agy_cli", claude: "claude_code", codex: "codex_cli" };

export function SubscriptionAuth({ overview, modelRevision, refreshAuth }: {
  overview: OverviewResponse;
  modelRevision: number;
  refreshAuth: () => Promise<void>;
}) {
  const toast = useToast();
  const [data, setData] = useState<ModelsResponse>();
  const [saving, setSaving] = useState<{ name: string; enabled: boolean } | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const loadedRevision = useRef<number | null>(null);

  // Queue stream updates during writes so an older snapshot cannot undo a toggle.
  useEffect(() => {
    if (saving || refreshing || loadedRevision.current === modelRevision) return;
    let cancelled = false;
    api.getModels().then(result => {
      if (cancelled) return;
      loadedRevision.current = modelRevision;
      setData(result);
    }).catch(e => {
      if (!cancelled) toast("error", `Could not load models: ${errorText(e)}`);
    });
    return () => { cancelled = true; };
  }, [modelRevision, saving, refreshing, toast]);

  async function refresh() {
    setRefreshing(true);
    const results = await Promise.allSettled([
      api.getModels(true).then(result => {
        loadedRevision.current = modelRevision;
        setData(result);
      }),
      refreshAuth(),
    ]);
    setRefreshing(false);
    for (const result of results) {
      if (result.status === "rejected") toast("error", `Could not refresh auth: ${errorText(result.reason)}`);
    }
  }

  async function toggle(name: string, enabled: boolean) {
    setSaving({ name, enabled });
    try {
      const updated = await api.setModelEnabled(name, enabled);
      setData(prev => prev && {
        ...prev, models: prev.models.map(model => model.name === name ? updated : model),
      });
    } catch (e) {
      toast("error", `Could not update ${name}: ${errorText(e)}`);
    } finally {
      setSaving(null);
    }
  }

  function modelRow(model: ModelEntry) {
    const pending = saving?.name === model.name;
    const enabled = pending ? saving.enabled : model.enabled;
    const blocked = model.billing_mode !== "subscription" && !data?.billing_policy?.allow_paid_api;
    const unavailable = enabled && (model.auth_status?.ok === false || model.available === false);
    return (
      <label key={model.name} className="model-row" title={blocked ? "Paid API is disabled by billing policy" : model.auth_status?.reason}>
        <input type="checkbox" checked={enabled} disabled={blocked || !!saving || refreshing}
          onChange={event => toggle(model.name, event.target.checked)} />
        <span>
          <span className="mono">{model.name}</span>
          <small>{model.role}</small>
        </span>
        {pending ? <span role="status" className="note">Saving…</span> :
          blocked ? <span className="note">Paid API disabled</span> :
          unavailable && <span className="provider-badge ng">Unavailable</span>}
      </label>
    );
  }

  const models = data?.models ?? [];
  const paid = models.filter(model => model.billing_mode !== "subscription");
  const policy = overview.billing_policy;
  const flag = (on: boolean) => <b className={on ? "" : "dim"}>{on ? "ON" : "OFF"}</b>;

  return (
    <>
      <Panel title="Subscription Auth" actions={
        <button type="button" className="btn btn-sm" disabled={refreshing || !!saving} onClick={refresh}>
          {refreshing ? "Refreshing…" : "Refresh auth"}
        </button>
      }>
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
                {models.filter(model => model.provider === providerKeys[id] && model.billing_mode === "subscription")
                  .map(modelRow)}
              </section>
            );
          })}
        </div>
        {paid.length > 0 && (
          <details className="paid-models">
            <summary>Paid API models ({paid.length})</summary>
            {paid.map(modelRow)}
          </details>
        )}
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
