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
  const [saving, setSaving] = useState<{ name?: string; enabled?: boolean } | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const editTrigger = useRef<HTMLButtonElement | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const loadedRevision = useRef<number | null>(null);

  const busy = refreshing || !!saving;
  const models = data?.models ?? [];
  const allowPaid = data?.billing_policy?.allow_paid_api;

  useEffect(() => {
    if (editing !== null && !models.some(m => m.name === editing && (m.billing_mode === "subscription" || allowPaid))) {
      setEditing(null);
    }
  }, [editing, models, allowPaid]);

  useEffect(() => {
    if (editing === null) {
      editTrigger.current?.focus();
      editTrigger.current = null;
    }
  }, [editing]);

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

  async function update(name: string, patch: { enabled: boolean } | { role: string }) {
    setSaving({ name, ...patch });
    try {
      const updated = await api.updateModel(name, patch);
      setData(prev => prev && {
        ...prev, models: prev.models.map(model => model.name === name ? updated : model),
      });
      if ("role" in patch) setEditing(null);
    } catch (e) {
      toast("error", `Could not update ${name}: ${errorText(e)}`);
    } finally {
      setSaving(null);
    }
  }

  async function reset(name?: string) {
    setSaving({ name });
    try {
      const result = await api.resetModels(name);
      setData(prev => prev && { ...prev, models: result.models });
      // Reload with auth checks even if the SSE event never arrives.
      loadedRevision.current = null;
      if (name === undefined || editing === name) setEditing(null);
    } catch (e) {
      toast("error", `Could not reset ${name ?? "models"}: ${errorText(e)}`);
    } finally {
      setSaving(null);
    }
  }

  function modelRow(model: ModelEntry) {
    const { name, role } = model;
    const pending = saving?.name === name;
    const enabled = pending ? saving.enabled ?? model.enabled : model.enabled;
    const blocked = model.billing_mode !== "subscription" && !allowPaid;
    const unavailable = enabled && (model.auth_status?.ok === false || model.available === false);
    const isEditing = editing === name && !blocked;
    return (
      <div key={name} className="model-row">
        <div className="model-controls" title={blocked ? "Paid API is disabled by billing policy" : model.auth_status?.reason}>
          <label className="mono">
            <input type="checkbox" checked={enabled} disabled={blocked || busy}
              onChange={event => update(name, { enabled: event.target.checked })} />
            {name}
          </label>
          {pending ? <span role="status" className="note">Saving…</span> :
            blocked ? <span className="note">Paid API disabled</span> :
            unavailable && <span className="provider-badge ng">Unavailable</span>}
          {model.overridden && (
            <button type="button" className="btn btn-xs btn-ghost" disabled={blocked || busy}
              aria-label={`Reset ${name}`} title="Restore enabled setting and role from config.yaml" onClick={() => reset(name)}>Reset</button>
          )}
        </div>
        <button type="button" className="model-role" hidden={isEditing}
          disabled={blocked || busy || editing !== null} title={blocked ? "Paid API is disabled by billing policy" : "Edit routing role"}
          aria-label={`Edit routing role for ${name}: ${role}`}
          onClick={event => { editTrigger.current = event.currentTarget; setEditing(name); }}>
          {role || "Add role"}
        </button>
        {isEditing && (
          <form className="model-editor" onSubmit={event => {
            event.preventDefault();
            if (!busy) update(name, { role: String(new FormData(event.currentTarget).get("role")) });
          }} onKeyDown={event => {
            if (event.key === "Escape" && !event.nativeEvent.isComposing && !busy) {
              event.preventDefault();
              event.stopPropagation();
              setEditing(null);
            }
          }}>
            <input type="text" name="role" aria-label={`Routing role for ${name}`} autoFocus
              defaultValue={role} placeholder={model.config_role} readOnly={busy} />
            <button className="btn btn-xs btn-primary" disabled={busy}>Save</button>
            <button type="button" className="btn btn-xs" disabled={busy} onClick={() => setEditing(null)}>Cancel</button>
          </form>
        )}
      </div>
    );
  }

  const paid = models.filter(model => model.billing_mode !== "subscription");
  const policy = overview.billing_policy;
  const flag = (on: boolean) => <b className={on ? "" : "dim"}>{on ? "ON" : "OFF"}</b>;

  return (
    <>
      <Panel title="Subscription Auth" actions={
        <span className="model-actions">
          <button type="button" className="btn btn-sm" disabled={busy || !models.some(m => m.overridden)}
            title="Restore enabled settings and roles for all models from config.yaml" onClick={() => reset()}>
            {saving && saving.name === undefined ? "Resetting…" : "Reset to defaults"}
          </button>
          <button type="button" className="btn btn-sm" disabled={busy} onClick={refresh}>
            {refreshing ? "Refreshing…" : "Refresh auth"}
          </button>
        </span>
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
