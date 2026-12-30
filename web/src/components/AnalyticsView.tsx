import { useLoadError, useStatusToast } from "./toast";
import { useEffect, useState } from "react";
import { api, formatTime } from "../api";
import type { AnalyticsRow, CostAnalyticsResponse, OverviewResponse } from "../types";
import { BrandLogo } from "./BrandLogo";
import { ProviderQuotasGrid } from "./QuotaPanel";
import { StoragePanel } from "./StoragePanel";
import { SubscriptionAuth } from "./SubscriptionAuth";
import { Empty, errorText, fmtUsd, Panel, ResetTime, Tabs, useThrottled } from "./shared";

type Amount = number | null | undefined;

function CostBar({ label, value, max, missing = "N/A" }: {
  label: string;
  value: Amount;
  max: number;
  missing?: string;
}) {
  return (
    <div className="cost-bar">
      <span>{label}</span>
      <strong>{value == null ? missing : fmtUsd(value)}</strong>
      <div className="cost-track" aria-hidden="true">
        {value != null && max > 0 && <i style={{ width: `${100 * value / max}%` }} />}
      </div>
    </div>
  );
}

function CostBars({ entries, missing }: { entries: [string, Amount][]; missing?: string }) {
  const max = Math.max(0, ...entries.map(([, value]) => value ?? 0));
  return (
    <div className="cost-bars">
      {entries.map(([label, value]) => (
        <CostBar key={label} label={label} value={value} max={max} missing={missing} />
      ))}
    </div>
  );
}

function CostRows({ rows, models }: {
  rows: AnalyticsRow[];
  models?: CostAnalyticsResponse["auth_and_models"];
}) {
  const aliases = new Map(models?.map((m) => [m.name, m]));
  const estimate = (row: AnalyticsRow) => row.estimated_api_equivalent_usd ?? 0;
  const sorted = [...rows].sort((a, b) => estimate(b) - estimate(a));
  const maxEstimate = sorted.length ? estimate(sorted[0]) : 0;
  const maxActual = rows.reduce((max, row) => Math.max(max, row.actual_api_payg_usd ?? 0), 0);
  return (
    <Panel title={models ? "Cost by model" : "Cost by project"} note="All time">
      {!rows.length && <Empty>No completed runs yet.</Empty>}
      {sorted.map((row) => {
        const model = aliases.get(row.dimension);
        const label = model?.canonical_model_id || row.dimension || "Unspecified";
        return (
          <div key={row.dimension} className="cost-row">
            <div className="mono" title={row.dimension}>
              {models && <BrandLogo name={label} provider={model?.provider} />}{label}
            </div>
            <span className="note">{row.runs.toLocaleString("en-US")} runs</span>
            <CostBar label="API PAYG" value={row.actual_api_payg_usd} max={maxActual} />
            <CostBar label="Estimated API cost" value={row.estimated_api_equivalent_usd} max={maxEstimate} />
          </div>
        );
      })}
    </Panel>
  );
}

function CostOverview({ data }: { data: CostAnalyticsResponse }) {
  const fixed = Object.entries(data.subscription_fixed_monthly_usd);
  const est = data.estimated_api_equivalent_usd;
  const extra = data.actual_extra_billing_usd;
  const checkUrl = data.billing_policy?.extra_usage_check_url;

  return (
    <>
      <Panel
        title="Cost Overview"
        note="USD · Bars are scaled to the highest cost in each category."
        actions={
          <span className="filters">
            <span className="note">Export (all time)</span>
            {(["csv", "json"] as const).map((format) => (
              <a key={format} className="btn btn-xs" href={api.usageExportUrl(format)} download>
                {format.toUpperCase()}
              </a>
            ))}
          </span>
        }
      >
        <div className="cost-grid">
          <Panel title="Subscriptions" note="Monthly fees">
            {fixed.length ? <CostBars entries={fixed} missing="Not configured" /> : <Empty>Not configured</Empty>}
          </Panel>
          <Panel title="API charges" note="Pay as you go" className="cost-actual">
            <CostBars entries={[["This month", data.api_payg_actual_usd.month], ["All time", data.api_payg_actual_usd.all_time]]} />
            <p className="note">When the API omits the cost, we calculate it using listed rates.</p>
          </Panel>
          <Panel title="API equivalent" note="Estimated cost" className="cost-estimate">
            <CostBars entries={[["Today", est.today], ["This week", est.week], ["This month", est.month], ["All time", est.all_time]]} />
            <p className="note">{est.note}</p>
          </Panel>
          <Panel title="Additional charges" className="cost-actual">
            <CostBars entries={[[extra.status, extra.value]]} />
            <p className="note">
              {extra.note}{" "}
              {checkUrl?.startsWith("https://") && (
                <a href={checkUrl} target="_blank" rel="noreferrer">Check usage with provider</a>
              )}
            </p>
          </Panel>
          <CostRows rows={data.by_model} models={data.auth_and_models} />
          <CostRows rows={data.by_project} />
        </div>
      </Panel>

      <Panel title="Models & Auth">
        <div className="table-wrap">
          <table className="data">
            <thead>
              <tr>
                <th>Model ID</th>
                <th>Billing</th>
                <th>Enabled</th>
                <th>Auth</th>
                <th>Role</th>
              </tr>
            </thead>
            <tbody>
              {data.auth_and_models.map((m) => (
                <tr key={m.name} className={m.enabled ? "" : "disabled"}>
                  <td className="mono" title={m.name !== m.canonical_model_id ? m.name : undefined}>
                    <BrandLogo name={m.canonical_model_id || m.provider} provider={m.provider} />
                    {m.canonical_model_id || "—"}
                  </td>
                  <td className="mono">{m.billing_mode}</td>
                  <td>{m.enabled ? "ON" : "OFF"}</td>
                  <td title={m.auth_status?.reason}>
                    {!m.auth_status
                      ? "N/A"
                      : !m.enabled
                        ? "—"
                        : m.auth_status.ok
                          ? `OK (${m.auth_status.auth_method})`
                          : `Failed (${m.auth_status.auth_method})`}
                  </td>
                  <td className="wrap">{m.role}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>
    </>
  );
}

interface AnalyticsProps {
  overview: OverviewResponse;
  revision: number;
  modelRevision: number;
  refreshAuth: () => Promise<void>;
}

function QuotaAndCost({ overview, revision }: Pick<AnalyticsProps, "overview" | "revision">) {
  const [data, setData] = useState<CostAnalyticsResponse | null>(null);
  const [error, setError, retry] = useLoadError();
  useStatusToast(error && `Could not load costs: ${error}`);
  const [loading, setLoading] = useState(true);

  // This endpoint runs an auth check per call, so bursts of agent events reload it at most every 20 s.
  const load = useThrottled(async () => {
    setLoading(true);
    try {
      setData(await api.getCostAnalytics());
      setError("");
    } catch (e) {
      setError(errorText(e));
    } finally {
      setLoading(false);
    }
  }, 20_000);
  useEffect(load, [load, revision, retry]);

  const limits = data?.plan_limits_and_resets;
  const events = limits?.claude_recent_limit_events ?? [];
  return (
    <>
      <Panel title="Provider quotas">
        <ProviderQuotasGrid
          providers={overview.provider_quotas ?? limits?.providers}
          antigravity={overview.antigravity_orchestrator_usage ?? limits?.antigravity}
          claudeNote={limits?.claude_plan_quota?.note}
        />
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
      {data ? (
        <div className={loading ? "stack reloading" : "stack"}>
          <CostOverview data={data} />
        </div>
      ) : loading && <Empty>Loading…</Empty>}
    </>
  );
}

export function AnalyticsView(props: AnalyticsProps) {
  const [tab, setTab] = useState<"cost" | "models" | "storage">("cost");
  return (
    <div className="view">
      <Tabs
        label="Usage"
        value={tab}
        items={[
          { id: "cost", label: "Quota & Cost", icon: "cost" },
          { id: "models", label: "Models & Auth", icon: "agents" },
          { id: "storage", label: "Storage", icon: "storage" },
        ]}
        onChange={setTab}
      />
      {tab === "cost" ? (
        <QuotaAndCost overview={props.overview} revision={props.revision} />
      ) : tab === "models" ? (
        <SubscriptionAuth
          overview={props.overview}
          modelRevision={props.modelRevision}
          refreshAuth={props.refreshAuth}
        />
      ) : (
        <StoragePanel />
      )}
    </div>
  );
}
