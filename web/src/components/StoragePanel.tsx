import { useLoadError, useStatusToast, useToast } from "./toast";
import { Select } from "./Select";
import { useEffect, useState } from "react";
import { api, formatBytes } from "../api";
import type { CleanupResult, CleanupTarget, StorageSummary } from "../types";
import { Empty, errorText, Panel } from "./shared";

const TARGETS = [
  { id: "uploads", label: "Uploads" },
  { id: "artifacts", label: "Reviewed artifacts" },
  { id: "worktrees", label: "Completed worktrees" },
] as const;
const AGES = {
  all: "All ages",
  "1": "At least 1 day old",
  "7": "At least 7 days old",
  "30": "At least 30 days old",
};

function StorageBreakdown({ summary }: { summary: StorageSummary }) {
  const { items, total_bytes: total } = summary;
  const [active, setActive] = useState<string | null>(null);
  const rows = [
    ["Uploads", items.uploads, "var(--accent)", ""],
    ["Artifacts", items.artifacts, "var(--wait)", `${items.artifacts.responded_count} reviewed`],
    ["Worktrees", items.worktrees, "var(--run)", `${items.worktrees.removable_count} removable`],
    ["Database", items.database, "var(--limit)", ""],
    ["Tasks / Logs", items.tasks_logs, "var(--auth)", ""],
  ] as const;
  let offset = 0;
  const slices = rows.map(([label, item, color, note]) => {
    const percent = total ? 100 * item.bytes / total : 0;
    const share = percent > 0 && percent < 0.1 ? "<0.1%" : `${percent.toFixed(1)}%`;
    const start = offset;
    offset += percent;
    return { label, item, color, note, percent, share, start };
  });

  return (
    <div className="storage-breakdown">
      <div className="storage-donut">
        <svg viewBox="0 0 120 120" aria-hidden="true" onPointerLeave={() => setActive(null)}>
          <g fill="none" strokeWidth="14" transform="rotate(-90 60 60)">
            <circle cx="60" cy="60" r="49" stroke="var(--line)" />
            {slices.map(({ label, item, color, percent, share, start }) => percent > 0 && (
              <circle
                key={label} cx="60" cy="60" r="49" pathLength="100"
                stroke={color} strokeDasharray={`${percent} 100`} strokeDashoffset={-start}
                strokeWidth={active === label ? 18 : 14}
                opacity={active && active !== label ? 0.45 : 1}
                onPointerEnter={() => setActive(label)}
                onPointerLeave={() => setActive(null)}
              >
                <title>{`${label} · ${share} · ${formatBytes(item.bytes)}`}</title>
              </circle>
            ))}
          </g>
        </svg>
        <div><span className="note">Total</span><strong>{formatBytes(total)}</strong></div>
      </div>
      <div className="storage-legend">
        {slices.map(({ label, item, color, note, share }) => (
          <div
            key={label} tabIndex={0} className={active === label ? "active" : ""}
            onPointerEnter={() => setActive(label)} onPointerLeave={() => setActive(null)}
            onFocus={() => setActive(label)} onBlur={() => setActive(null)}
          >
            <i style={{ background: color }} />
            <div>
              <strong>{label}</strong>
              {"count" in item && <p className="note">Count: {item.count.toLocaleString("en-US")} {note && `· ${note}`}</p>}
            </div>
            <span className="note">{share}</span>
            <strong title={`${item.bytes.toLocaleString("en-US")} bytes`}>{formatBytes(item.bytes)}</strong>
          </div>
        ))}
      </div>
    </div>
  );
}

export function StoragePanel() {
  const [summary, setSummary] = useState<StorageSummary | null>(null);
  const [revision, setRevision] = useState(0);
  const [loadError, setLoadError, retry] = useLoadError();
  const [targets, setTargets] = useState<CleanupTarget[]>([]);
  const [age, setAge] = useState<keyof typeof AGES>("all");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<CleanupResult | null>(null);
  const toast = useToast();
  useStatusToast(loadError && `Could not load storage usage: ${loadError}`);

  useEffect(() => {
    let stale = false;
    api.getStorageSummary().then(
      (data) => {
        if (stale) return;
        setLoadError("");
        setSummary(data);
      },
      (e) => !stale && setLoadError(errorText(e))
    );
    return () => { stale = true; };
  }, [revision, retry]);

  async function cleanup(dryRun: boolean) {
    const labels = TARGETS.filter(({ id }) => targets.includes(id)).map(({ label }) => label);
    const branches = targets.includes("worktrees") ? "Associated branches will also be deleted.\n" : "";
    if (!dryRun && !window.confirm(`Delete ${labels.join(", ")} (${AGES[age]})?\n${branches}This cannot be undone.`)) return;
    setBusy(true);
    setResult(null);
    try {
      const data = await api.cleanupStorage({
        targets,
        older_than_days: age === "all" ? null : Number(age),
        responded_only: true,
        dry_run: dryRun,
      });
      setResult(data);
      toast("info", data.dry_run ? "Cleanup preview ready." : "Cleanup complete.");
      if (!data.dry_run) setRevision((r) => r + 1);
    } catch (e) {
      toast("error", errorText(e));
    } finally {
      setBusy(false);
    }
  }

  const disabled = busy || !targets.length || !summary || !!loadError;
  return (
    <>
      <Panel
        title="Storage"
        actions={<button type="button" className="btn btn-xs" disabled={busy} onClick={() => setRevision((r) => r + 1)}>Refresh</button>}
      >
        {summary ? <StorageBreakdown summary={summary} /> : !loadError && <Empty>Loading…</Empty>}
      </Panel>
      <Panel title="Cleanup" note="Preview which items will be deleted and how much space you can free.">
        <div className="stack">
          <div className="filters">
            {TARGETS.map(({ id, label }) => (
              <label className="check" key={id}>
                <input
                  type="checkbox"
                  disabled={busy}
                  checked={targets.includes(id)}
                  onChange={(e) => {
                    setResult(null);
                    setTargets(e.target.checked ? [...targets, id] : targets.filter((t) => t !== id));
                  }}
                />
                {label}
              </label>
            ))}
            <Select<keyof typeof AGES>
              label="Age"
              value={age}
              defaultValue="all"
              disabled={busy}
              onChange={(next) => {
                setAge(next);
                setResult(null);
              }}
              options={(["all", "1", "7", "30"] as const).map((value) => ({ value, label: AGES[value] }))}
            />
          </div>
          <div className="filters">
            <button type="button" className="btn" disabled={disabled} onClick={() => cleanup(true)}>Preview</button>
            <button type="button" className="btn btn-danger" disabled={disabled} onClick={() => cleanup(false)}>Run Cleanup</button>
            {busy ? (
              <span role="status">Processing…</span>
            ) : !targets.length ? (
              <span className="note">Select at least one target above.</span>
            ) : null}
          </div>
          {result && (
            <div className="notice" role="status">
              <strong>{result.dry_run ? "Space to free:" : "Space freed:"} {formatBytes(result.freed_bytes)}</strong>
              <p>Uploads {result.removed.uploads} · Artifacts {result.removed.artifacts} · Worktrees {result.removed.worktrees} · Branches {result.removed.branches}</p>
              {result.dry_run &&
                result.removed.uploads + result.removed.artifacts + result.removed.worktrees + result.removed.branches === 0 &&
                age !== "all" && (
                  <p className="note">No items match "{AGES[age]}". Switch Age to "All ages" to include newer items.</p>
                )}
              {result.details.length > 0 && (
                <details className="cleanup-details" open={result.dry_run}>
                  <summary>Details ({result.details.length})</summary>
                  <div className="cleanup-details-list mono">
                    {result.details.map((line, i) => <p key={i}>{line}</p>)}
                  </div>
                </details>
              )}
            </div>
          )}
        </div>
      </Panel>
    </>
  );
}
