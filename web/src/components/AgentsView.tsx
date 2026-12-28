import { MultiSelect } from "./MultiSelect";
import { Select, filterOptions } from "./Select";
import { BrandLogo } from "./BrandLogo";
import { memo, useMemo } from "react";
import { formatTime } from "../api";
import type { AgentSummary } from "../types";
import { ActionButtons } from "./actions";
import { Elapsed, Empty, ResetTime, shortId, StatusBadge, useNow } from "./shared";
import { isActive, isLimited, matchesStatus, stalledFor, STATUS_GROUPS, STATUS_META, STATUS_ORDER } from "./status";

export type SortKey = "status" | "created" | "started" | "elapsed";

export interface AgentFilters {
  text: string;
  projects: string[];
  model: string;
  status: string;
  sort: SortKey;
  desc: boolean;
}

export const DEFAULT_FILTERS: AgentFilters = { text: "", projects: [], model: "", status: "", sort: "status", desc: false };

const time = (iso: string | null) => (iso ? Date.parse(iso) : 0);
const elapsedMs = (a: AgentSummary) =>
  a.started_at ? (a.finished_at ? time(a.finished_at) : Date.now()) - time(a.started_at) : 0;

const SORT_VALUE: Record<SortKey, (a: AgentSummary) => number> = {
  status: (a) => STATUS_ORDER.indexOf(a.status),
  created: (a) => time(a.created_at),
  started: (a) => time(a.started_at),
  elapsed: elapsedMs,
};

function matchesText(a: AgentSummary, needle: string): boolean {
  return [
    a.task_id,
    a.parent_agent_id,
    a.external_task_id,
    a.title,
    a.project_name,
    a.model_requested,
    a.model_used,
    a.branch_name,
    a.latest_activity,
    a.error_code,
    a.error_message,
  ].some((v) => v?.toLowerCase().includes(needle));
}

function StalledMark({ agent }: { agent: AgentSummary }) {
  const idle = stalledFor(agent, useNow());
  if (idle === null) return null;
  return <b className="stalled">{Math.floor(idle / 60_000)} min without a response </b>;
}

const AgentRow = memo(function AgentRow({
  agent: a,
  selected,
  onOpen,
}: {
  agent: AgentSummary;
  selected: boolean;
  onOpen: (id: string) => void;
}) {
  const model = a.model_used || a.model_requested;
  return (
    <tr className={`row-${a.status}${selected ? " selected" : ""}`} onClick={() => onOpen(a.task_id)}>
      <td>
        <StatusBadge status={a.status} />
      </td>
      <td className="mono">
        <span className="l1" title={a.task_id}>
          {shortId(a.task_id)}
        </span>
        <span
          className="l2"
          title={`${a.parent_task_id ? `parent task ${a.parent_task_id}\n` : ""}orchestrator ${a.parent_agent_id}`}
        >
          ↳ {a.parent_task_id ? shortId(a.parent_task_id) : a.parent_agent_id}
        </span>
      </td>
      <td className="col-task">
        <button
          type="button"
          className="l1 row-open"
          title={a.title}
          onClick={(e) => {
            e.stopPropagation();
            onOpen(a.task_id);
          }}
        >
          {a.title}
        </button>
        <span className="l2" title={a.latest_activity ?? undefined}>
          <StalledMark agent={a} />
          {a.latest_activity ?? "—"}
        </span>
      </td>
      <td className="mono">
        <span className="l1" title={model}>
          <BrandLogo name={model} provider={a.provider} />{model}
        </span>
        <span className="l2">{a.auth_method || a.provider || "—"}</span>
      </td>
      <td className="mono clip" title={a.repo_path}>
        {a.project_name || "—"}
      </td>
      <td className="mono num">
        <span className="l1">{formatTime(a.started_at)}</span>
        <span className="l2">
          <Elapsed start={a.started_at} end={a.finished_at} live={isActive(a.status)} />
        </span>
      </td>
      <td className="mono col-branch">
        <span className="l1" title={a.branch_name ?? undefined}>
          {a.branch_name ?? "—"}
        </span>
        <span className="l2 path" title={a.worktree_path ?? undefined}>
          {/* The end of the path identifies the worktree, so truncate at the start. */}
          <bdi>{a.worktree_path ?? "—"}</bdi>
        </span>
      </td>
      <td className="col-error">
        {a.error_code || a.error_message ? (
          <>
            <span className="l1 mono err">{a.error_code ?? "ERROR"}</span>
            <span className="l2" title={a.error_message ?? undefined}>
              {isLimited(a.status) && a.rate_limit_reset_at ? <ResetTime iso={a.rate_limit_reset_at} /> : a.error_message}
            </span>
          </>
        ) : (
          <span className="dim">—</span>
        )}
      </td>
      <td className="col-actions">
        <ActionButtons target={a} />
      </td>
    </tr>
  );
});

export function AgentsView({
  agents,
  limit,
  filters,
  onFilters,
  selected,
  onOpen,
}: {
  agents: AgentSummary[];
  limit: number;
  filters: AgentFilters;
  onFilters: (f: AgentFilters) => void;
  selected: string | null;
  onOpen: (id: string) => void;
}) {
  const set = (patch: Partial<AgentFilters>) => onFilters({ ...filters, ...patch });

  const projects = useMemo(() => [...new Set(agents.map((a) => a.project_name).filter(Boolean))].sort(), [agents]);
  const models = useMemo(
    () => [...new Set(agents.flatMap((a) => [a.model_requested, a.model_used ?? ""]).filter(Boolean))].sort(),
    [agents]
  );

  // Everything except the status filter, so the status chips can show what each one would match.
  const scoped = useMemo(() => {
    const needle = filters.text.trim().toLowerCase();
    return agents.filter(
      (a) =>
        (!filters.projects.length || filters.projects.includes(a.project_name)) &&
        (!filters.model || a.model_requested === filters.model || a.model_used === filters.model) &&
        (!needle || matchesText(a, needle))
    );
  }, [agents, filters.text, filters.projects, filters.model]);

  const rows = useMemo(() => {
    const value = SORT_VALUE[filters.sort];
    const sign = filters.desc ? -1 : 1;
    return scoped
      .filter((a) => matchesStatus(filters.status, a.status))
      .sort((a, b) => sign * (value(a) - value(b)) || time(b.created_at) - time(a.created_at));
  }, [scoped, filters.status, filters.sort, filters.desc]);

  const count = (status: string) => scoped.filter((a) => matchesStatus(status, a.status)).length;
  const filtered = Boolean(filters.text || filters.projects.length || filters.model || filters.status);

  const sortHead = (key: SortKey, label: string, className = "") => (
    <th
      className={className}
      aria-sort={filters.sort === key ? (filters.desc ? "descending" : "ascending") : undefined}
    >
      <button
        type="button"
        className="sort"
        onClick={() => set(filters.sort === key ? { desc: !filters.desc } : { sort: key, desc: key !== "status" })}
      >
        {label}
        <span aria-hidden="true">{filters.sort === key ? (filters.desc ? " ↓" : " ↑") : ""}</span>
      </button>
    </th>
  );

  return (
    <div className="view view-agents">
      <div className="filters">
        <input
          type="search"
          placeholder="Search by ID, title, branch or error"
          aria-label="Search agents"
          value={filters.text}
          onChange={(e) => set({ text: e.target.value })}
        />
        <MultiSelect
          label="Project"
          placeholder="All projects"
          searchPlaceholder="Filter projects…"
          value={filters.projects}
          onChange={(projects) => set({ projects })}
          options={projects}
        />
        <Select
          label="Model"
          value={filters.model}
          onChange={(model) => set({ model })}
          options={filterOptions("All models", models)}
          showModelLogo
        />
        <Select
          label="Status"
          value={filters.status}
          onChange={(status) => set({ status })}
          options={[
            { value: "", label: "All statuses" },
            {
              label: "Groups",
              options: Object.entries(STATUS_GROUPS).map(([value, group]) => ({ value, label: group.label })),
            },
            {
              label: "Status",
              options: STATUS_ORDER.map((value) => ({ value, label: STATUS_META[value].label })),
            },
          ]}
        />
        <div className="chips">
          {["", "group:running", "group:waiting", "group:limited", "group:failed", "completed"].map((id) => (
            <button
              key={id}
              type="button"
              aria-pressed={filters.status === id}
              className={filters.status === id ? "chip on" : "chip"}
              onClick={() => set({ status: id })}
            >
              {id === "" ? "All" : (STATUS_GROUPS[id]?.label ?? STATUS_META[id].label)} <b>{count(id)}</b>
            </button>
          ))}
        </div>
        {filtered && (
          <button
            type="button"
            className="btn btn-xs"
            onClick={() => set({ text: "", projects: [], model: "", status: "" })}
          >
            Clear
          </button>
        )}
        <span className="note filters-end">
          {rows.length} / {agents.length} agents
          {agents.length >= limit && ` (latest ${limit})`}
        </span>
      </div>
      <div className="table-wrap agents-wrap">
        <table className="data agents">
          <thead>
            <tr>
              {sortHead("status", "Status", "w-status")}
              <th className="w-id">Agent / Parent</th>
              <th>Task / Latest activity</th>
              <th className="w-model">Model / Auth</th>
              <th className="w-project">Project</th>
              <th
                className="num w-time"
                aria-sort={
                  filters.sort === "started" || filters.sort === "elapsed"
                    ? filters.desc
                      ? "descending"
                      : "ascending"
                    : undefined
                }
              >
                {(["started", "elapsed"] as const).map((key) => (
                  <button
                    key={key}
                    type="button"
                    className="sort"
                    onClick={() => set(filters.sort === key ? { desc: !filters.desc } : { sort: key, desc: true })}
                  >
                    {key === "started" ? "Started" : "Elapsed"}
                    {filters.sort === key ? (filters.desc ? " ↓" : " ↑") : ""}
                  </button>
                ))}
              </th>
              <th className="w-branch">Branch / Worktree</th>
              <th className="w-error">Error</th>
              <th className="w-actions">Actions</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((a) => (
              <AgentRow key={a.task_id} agent={a} selected={a.task_id === selected} onOpen={onOpen} />
            ))}
          </tbody>
        </table>
        {rows.length === 0 && (
          <Empty>
            {agents.length === 0
              ? "No agents yet. Submit a task to see it here."
              : "No matching agents."}
          </Empty>
        )}
      </div>
    </div>
  );
}
