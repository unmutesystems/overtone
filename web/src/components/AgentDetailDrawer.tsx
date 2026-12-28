import { useLoadError, useStatusToast } from "./toast";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api, formatTime } from "../api";
import type { AgentDetail, AgentSummary, TelemetryEventItem, TokenBreakdown } from "../types";
import { ActionButtons } from "./actions";
import { BrandLogo } from "./BrandLogo";
import { DiffViewer } from "./DiffViewer";
import {
  CopyButton,
  Elapsed,
  Empty,
  errorText,
  fmtUsd,
  formatDuration,
  Notice,
  ResetTime,
  StatusBadge,
  Tabs,
  toList,
  toText,
  useNow,
  useThrottled,
} from "./shared";
import { isActive, isRunning, stalledFor } from "./status";
import type { StreamState } from "./useEventStream";

type TabId = "live" | "spec" | "result" | "tools" | "commands" | "diff" | "relations" | "raw";

const MAX_EVENTS = 3000;
/** Server-side cap on events returned by /api/agents/{id}. */
const SERVER_EVENT_LIMIT = 200;

function mergeEvents(a: TelemetryEventItem[], b: TelemetryEventItem[]): TelemetryEventItem[] {
  const byId = new Map(a.map((e) => [e.id, e]));
  for (const e of b) byId.set(e.id, e);
  if (byId.size === a.length) return a;
  return [...byId.values()].sort((x, y) => x.id - y.id).slice(-MAX_EVENTS);
}

const clock = (iso: string) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleTimeString("en-GB", { hour12: false });
};

/* ---------- scroll area that sticks to the newest line until the reader scrolls up ---------- */

function FollowScroll({ dep, className, children }: { dep: unknown; className: string; children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);
  useLayoutEffect(() => {
    const el = ref.current;
    if (el && follow) el.scrollTop = el.scrollHeight;
  }, [dep, follow]);
  return (
    <div className="follow">
      <div
        ref={ref}
        className={className}
        tabIndex={0}
        onScroll={(e) => {
          const el = e.currentTarget;
          setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < 40);
        }}
      >
        {children}
      </div>
      {!follow && (
        <button type="button" className="btn btn-xs follow-btn" onClick={() => setFollow(true)}>
          ↓ Latest
        </button>
      )}
    </div>
  );
}

/* ---------- tabs ---------- */

const EVENT_FILTERS: Array<{ id: string; label: string; match: (t: string) => boolean }> = [
  { id: "all", label: "All", match: () => true },
  { id: "message", label: "Messages", match: (t) => t === "assistant_message" },
  { id: "tool", label: "Tools", match: (t) => t === "tool_use" || t === "tool_result" },
  { id: "usage", label: "Usage", match: (t) => t === "model_call" || t === "token_usage" },
  {
    id: "status",
    label: "Status / errors",
    match: (t) => ["status_change", "agent_started", "agent_finished", "rate_limit", "error"].includes(t),
  },
];

function LiveTab({ events, stream, active }: { events: TelemetryEventItem[]; stream: StreamState; active: boolean }) {
  const [filter, setFilter] = useState("all");
  const match = EVENT_FILTERS.find((f) => f.id === filter)?.match ?? (() => true);
  const shown = events.filter((e) => match(e.event_type));
  return (
    <div className="fill">
      <div className="tab-bar">
        <Tabs
          label="Event type"
          value={filter}
          items={EVENT_FILTERS.map((f) => ({ id: f.id, label: f.label }))}
          onChange={setFilter}
        />
        <span className={`stream stream-${stream}`}>
          <i />
          {stream === "live" ? (active ? "SSE live" : "SSE live (run ended)") : "Reconnecting to SSE…"}
        </span>
      </div>
      <FollowScroll className="log" dep={shown.length}>
        {shown.length === 0 && <Empty>No events yet.</Empty>}
        {events.length >= SERVER_EVENT_LIMIT && (
          <p className="note log-note">Showing the last {SERVER_EVENT_LIMIT} events at load time and all subsequent updates.</p>
        )}
        {shown.map((e) => (
          <div key={e.id} className={`ev ev-${e.event_type}${e.details?.is_error === true ? " ev-error" : ""}`}>
            <time title={e.created_at}>{clock(e.created_at)}</time>
            <span className="ev-type">{e.event_type}</span>
            <span className="ev-msg">{e.message}</span>
          </div>
        ))}
      </FollowScroll>
    </div>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="doc-section">
      <h3>{title}</h3>
      {children}
    </section>
  );
}

function Bullets({ items, empty = "None" }: { items: string[]; empty?: string }) {
  if (items.length === 0) return <p className="dim">{empty}</p>;
  return (
    <ul className="bullets">
      {items.map((t, i) => (
        <li key={i}>{t}</li>
      ))}
    </ul>
  );
}

function SpecTab({ detail }: { detail: AgentDetail }) {
  const { spec } = detail;
  const lists: Array<[string, string]> = [
    ["scope", "Scope"],
    ["prohibitions", "Restrictions"],
    ["acceptance_criteria", "Acceptance criteria"],
    ["test_requirements", "Test requirements"],
    ["expected_deliverables", "Expected deliverables"],
    ["extra_instructions", "Additional instructions"],
  ];
  return (
    <div className="doc">
      <Section title="Objective">
        <p className="pre">{toText(spec.purpose) || "—"}</p>
      </Section>
      {toText(spec.background) && (
        <Section title="Background">
          <p className="pre">{toText(spec.background)}</p>
        </Section>
      )}
      {lists.map(([key, title]) => {
        const items = toList(spec[key]);
        return items.length > 0 ? (
          <Section key={key} title={title}>
            <Bullets items={items} />
          </Section>
        ) : null;
      })}
      <Section title="Run settings">
        <dl className="kv">
          <dt>Mode</dt>
          <dd className="mono">
            {spec.read_only === true ? "read_only" : "implementation"} / worktree={String(spec.use_worktree)}
          </dd>
          <dt>Base ref</dt>
          <dd className="mono">{toText(spec.base_ref) || "—"}</dd>
          <dt>Effort</dt>
          <dd className="mono">{toText(spec.effort) || "—"}</dd>
          <dt>Repository</dt>
          <dd className="mono">{detail.repo_path}</dd>
        </dl>
      </Section>
      <details>
        <summary>TaskSpec JSON</summary>
        <pre className="raw">{JSON.stringify(spec, null, 2)}</pre>
      </details>
    </div>
  );
}

function testStatus(t: { status?: string; passed?: boolean }): string {
  return toText(t.status) || (t.passed === true ? "passed" : t.passed === false ? "failed" : "unknown");
}

function ResultTab({ detail, events }: { detail: AgentDetail; events: TelemetryEventItem[] }) {
  const { result } = detail;
  const lastMessage = [...events].reverse().find((e) => e.event_type === "assistant_message");
  if (!result) {
    return (
      <div className="doc">
        <Empty>No final result yet ({detail.status}).</Empty>
        {lastMessage && (
          <Section title="Latest response">
            <p className="pre">{lastMessage.message}</p>
          </Section>
        )}
      </div>
    );
  }
  const tests = Array.isArray(result.test_results) ? result.test_results : [];
  const commits = result.commits ?? [];
  const uncommitted = result.uncommitted_files ?? [];
  const artifacts = Object.entries(result.artifacts ?? {});
  return (
    <div className="doc">
      <Section title="Summary">
        <p className="pre">{toText(result.summary) || lastMessage?.message || "No summary"}</p>
      </Section>
      <Section title="Test results">
        {tests.length === 0 ? (
          <p className="dim">No records</p>
        ) : (
          <ul className="tests">
            {tests.map((t, i) => {
              const status = testStatus(t);
              return (
                <li key={i}>
                  <span className={`test test-${status}`}>{status}</span>
                  <code>{toText(t.command ?? t.name) || "test"}</code>
                  {(t.details ?? t.output) && <p className="pre dim">{toText(t.details ?? t.output)}</p>}
                </li>
              );
            })}
          </ul>
        )}
      </Section>
      <Section title="Concerns">
        <Bullets items={toList(result.concerns)} />
      </Section>
      <Section title="Commits">
        {commits.length === 0 ? (
          <p className="dim">None</p>
        ) : (
          <ul className="plain">
            {commits.map((c) => (
              <li key={c.sha}>
                <code>{c.sha.slice(0, 10)}</code> {c.subject}
              </li>
            ))}
          </ul>
        )}
        {uncommitted.length > 0 && (
          <>
            <p className="note">Uncommitted changes: {uncommitted.length}</p>
            <pre className="raw">{uncommitted.join("\n")}</pre>
          </>
        )}
      </Section>
      <Section title="Deliverables / artifacts">
        {artifacts.length === 0 && <p className="dim">No artifacts recorded</p>}
        <ul className="plain">
          {artifacts.map(([name, path]) => (
            <li key={name} className="artifact">
              <b>{name}</b>
              <code>{toText(path)}</code>
              <CopyButton text={toText(path)} label="Copy Path" />
            </li>
          ))}
          <li className="artifact">
            <b>Result</b>
            <a href={`/api/agents/${encodeURIComponent(detail.task_id)}/result`} target="_blank" rel="noreferrer">
              Open JSON
            </a>
          </li>
        </ul>
      </Section>
    </div>
  );
}

interface ToolCall {
  use: TelemetryEventItem;
  result: TelemetryEventItem | null;
}

/** Pairs tool_use with its tool_result through details.tool_use_id. */
function pairTools(events: TelemetryEventItem[]): ToolCall[] {
  const results = new Map<string, TelemetryEventItem>();
  for (const e of events) {
    if (e.event_type === "tool_result" && e.details?.tool_use_id) results.set(toText(e.details.tool_use_id), e);
  }
  return events
    .filter((e) => e.event_type === "tool_use")
    .map((use) => ({ use, result: results.get(toText(use.details?.tool_use_id)) ?? null }));
}

function ToolsTab({ calls, active, commandsOnly }: { calls: ToolCall[]; active: boolean; commandsOnly: boolean }) {
  const shown = commandsOnly ? calls.filter((c) => c.use.command) : calls;
  const byTool = new Map<string, number>();
  for (const c of calls) byTool.set(c.use.tool_name ?? "tool", (byTool.get(c.use.tool_name ?? "tool") ?? 0) + 1);
  if (shown.length === 0) return <Empty>{commandsOnly ? "No commands executed." : "No tool calls."}</Empty>;
  return (
    <div className="doc">
      <p className="note">
        {commandsOnly
          ? `${shown.length} commands`
          : [...byTool].sort((a, b) => b[1] - a[1]).map(([name, n]) => `${name} ${n}`).join(" · ")}
         (loaded events only)
      </p>
      <div className="calls">
        {shown.map(({ use, result }) => {
          const failed = result?.details?.is_error === true;
          const input = use.command ?? (toText(use.details?.input_preview) || use.message);
          return (
            <details key={use.id}>
              <summary>
                <time>{clock(use.created_at)}</time>
                {!commandsOnly && <b className="call-name">{use.tool_name ?? "tool"}</b>}
                <code className="call-input">{input}</code>
                <span className={failed ? "test test-failed" : result ? "test test-passed" : "test"}>
                  {failed ? "error" : result ? "ok" : active ? "running" : "no result"}
                </span>
                <span className="mono dim call-time">
                  {result ? formatDuration(Date.parse(result.created_at) - Date.parse(use.created_at)) : ""}
                </span>
              </summary>
              <pre className="raw">{input}</pre>
              {result && <pre className="raw">{result.message}</pre>}
            </details>
          );
        })}
      </div>
    </div>
  );
}

function DiffTab({ detail }: { detail: AgentDetail }) {
  const [data, setData] = useState<{ diff: string; available: boolean } | null>(null);
  const [error, setError, retry] = useLoadError();
  useStatusToast(error && `Could not load the diff: ${error}`);
  const [tick, setTick] = useState(0);
  const { task_id, status } = detail;
  useEffect(() => {
    let stale = false;
    api.getAgentDiff(task_id).then(
      (res) => {
        if (stale) return;
        setData(res);
        setError("");
      },
      (e: unknown) => !stale && setError(errorText(e))
    );
    return () => {
      stale = true;
    };
  }, [task_id, status, tick, retry]);

  const changed = detail.result?.changed_files ?? [];
  const untracked = changed.filter((f) => f.status === "??");
  return (
    <div className="doc">
      <div className="tab-bar">
        <span className="note mono">
          {detail.base_commit ? `${detail.base_commit.slice(0, 10)} → working tree` : "No base commit"}
        </span>
        <button type="button" className="btn btn-xs" onClick={() => setTick((t) => t + 1)}>
          Reload diff
        </button>
      </div>
      {changed.length > 0 && (
        <Section title={`Changed files (${changed.length})`}>
          <ul className="plain mono changed">
            {changed.map((f) => (
              <li key={f.path}>
                <span className={`fs fs-${f.status[0] === "?" ? "A" : f.status[0]}`}>{f.status}</span>
                {f.path}
              </li>
            ))}
          </ul>
          {untracked.length > 0 && <p className="note">Files marked ?? are untracked and excluded from the diff below.</p>}
        </Section>
      )}
      {!data ? (
        !error && <Empty>Loading…</Empty>
      ) : !data.available ? (
        <Empty>No worktree available for comparison.</Empty>
      ) : data.diff.trim() === "" ? (
        <Empty>No changes since the base commit, or the worktree was removed.</Empty>
      ) : (
        <DiffViewer diff={data.diff} />
      )}
    </div>
  );
}

function RelationsTab({
  detail,
  agents,
  onOpen,
}: {
  detail: AgentDetail;
  agents: AgentSummary[];
  onOpen: (id: string) => void;
}) {
  const byId = useMemo(() => new Map(agents.map((a) => [a.task_id, a])), [agents]);
  const link = (id: string) => {
    const a = byId.get(id);
    return (
      <li key={id}>
        <button type="button" className="relation" onClick={() => onOpen(id)}>
          {a ? <StatusBadge status={a.status} /> : <span className="tag">Outside current list</span>}
          <span>{a?.title ?? id}</span>
          <code className="dim">{id}</code>
        </button>
      </li>
    );
  };
  const id = detail.task_id;
  const children = agents.filter((a) => a.parent_task_id === id).map((a) => a.task_id);
  const group = (title: string, ids: string[]) => (
    <Section title={title}>
      {ids.length === 0 ? <p className="dim">None</p> : <ul className="plain">{ids.map(link)}</ul>}
    </Section>
  );
  return (
    <div className="doc">
      <Section title="Parent agent">
        <p className="mono">{detail.parent_agent_id}</p>
      </Section>
      {group("Parent task", detail.parent_task_id ? [detail.parent_task_id] : [])}
      {group("Follow-up tasks", children)}
      {(detail.external_project_id || detail.external_task_id) && (
        <Section title="External IDs">
          <dl className="kv">
            <dt>Project</dt>
            <dd className="mono">{detail.external_project_id ?? "—"}</dd>
            <dt>Task</dt>
            <dd className="mono">{detail.external_task_id ?? "—"}</dd>
          </dl>
        </Section>
      )}
    </div>
  );
}

function RawLogTab({ taskId, status }: { taskId: string; status: string }) {
  const [data, setData] = useState<{ log: string; available: boolean } | null>(null);
  const [error, setError, retry] = useLoadError(!isRunning(status));
  useStatusToast(error && `Could not load logs: ${error}`);
  const [find, setFind] = useState("");
  const live = isRunning(status);
  useEffect(() => {
    let stale = false;
    let timer: number | undefined;
    const load = () =>
      api
        .getAgentLogs(taskId)
        .then(
          (res) => {
            if (stale) return;
            setData((prev) => (prev?.log === res.log && prev.available === res.available ? prev : res));
            setError("");
          },
          (e: unknown) => !stale && setError(errorText(e))
        )
        .finally(() => {
          if (!stale && live) timer = window.setTimeout(load, 3000);
        });
    void load();
    return () => {
      stale = true;
      window.clearTimeout(timer);
    };
  }, [taskId, live, retry]);

  const needle = find.trim().toLowerCase();
  const text = useMemo(
    () =>
      needle && data
        ? data.log
            .split("\n")
            .filter((l) => l.toLowerCase().includes(needle))
            .join("\n")
        : (data?.log ?? ""),
    [data, needle]
  );
  return (
    <div className="fill">
      <div className="tab-bar">
        <input
          type="search"
          placeholder="Show matching lines only"
          aria-label="Filter logs"
          value={find}
          onChange={(e) => setFind(e.target.value)}
        />
        <span className="note">Last 200,000 characters{live && " · Updates every 3 seconds"}</span>
        {data?.available && <CopyButton text={data.log} label="Copy Log" />}
      </div>
      {!data ? (
        !error && <Empty>Loading…</Empty>
      ) : !data.available ? (
        <Empty>No execution.log yet.</Empty>
      ) : (
        <FollowScroll className="log" dep={text}>
          <pre className="raw-log">{text || "No matching lines."}</pre>
        </FollowScroll>
      )}
    </div>
  );
}

/* ---------- drawer ---------- */

export interface DrawerProps {
  taskId: string;
  summary: AgentSummary | undefined;
  agents: AgentSummary[];
  stream: StreamState;
  subscribe: (listener: (e: TelemetryEventItem) => void) => () => void;
  onOpen: (id: string) => void;
  onClose: () => void;
}

function StalledNote({ agent }: { agent: AgentSummary }) {
  const idle = stalledFor(agent, useNow());
  if (idle === null) return null;
  return (
    <Notice level="warning">
      No events for {Math.floor(idle / 60_000)} min. The agent may be running a long command or may have stalled.
    </Notice>
  );
}

/** Mount with key={taskId}: all state belongs to one agent. */
export function AgentDetailDrawer({ taskId, summary, agents, stream, subscribe, onOpen, onClose }: DrawerProps) {
  const [detail, setDetail] = useState<AgentDetail | null>(null);
  const [events, setEvents] = useState<TelemetryEventItem[]>([]);
  const [error, setError, retry] = useLoadError();
  useStatusToast(error && `Could not load agent details: ${error}`);
  const [tab, setTab] = useState<TabId | null>(null);
  const [wide, setWide] = useState(false);
  const panel = useRef<HTMLElement>(null);
  const alive = useRef(true);

  const load = useCallback(async () => {
    try {
      const res = await api.getAgentDetail(taskId);
      if (!alive.current) return;
      setDetail(res);
      setEvents((prev) => mergeEvents(prev, res.events));
      setError("");
    } catch (e) {
      if (alive.current) setError(errorText(e));
    }
  }, [taskId]);
  const refresh = useThrottled(load, 1500);

  // Status changes seen through the list (including after an SSE gap) also reload the detail.
  const listStatus = summary?.status;
  useEffect(() => {
    alive.current = true;
    refresh();
    return () => {
      alive.current = false;
    };
  }, [refresh, listStatus, retry]);

  useEffect(
    () =>
      subscribe((e) => {
        if (e.task_id !== taskId) return;
        setEvents((prev) => mergeEvents(prev, [e]));
        refresh();
      }),
    [subscribe, taskId, refresh]
  );

  useEffect(() => {
    const opener = document.activeElement;
    panel.current?.focus({ preventScroll: true });
    return () => {
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus({ preventScroll: true });
    };
  }, []);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !document.querySelector("dialog[open]")) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const calls = useMemo(() => pairTools(events), [events]);
  const status = listStatus ?? detail?.status ?? "";
  const head = detail ?? summary;
  const active = isActive(status);
  const current: TabId = tab ?? (active || !detail?.result ? "live" : "result");
  const ledger: TokenBreakdown | null = summary?.tokens ?? detail?.result?.usage ?? null;

  return (
    <>
      {!wide && <div className="drawer-backdrop" aria-hidden="true" onClick={onClose} />}
      <aside ref={panel} className={wide ? "drawer wide" : "drawer"} tabIndex={-1} aria-label="Agent detail">
      <header className="drawer-head">
        <div className="drawer-title">
          {status && <StatusBadge status={status} />}
          <h2>{head?.title ?? taskId}</h2>
          <button type="button" className="btn btn-xs drawer-wide" onClick={() => setWide(!wide)}>
            {wide ? "Collapse" : "Expand"}
          </button>
          <button type="button" className="btn btn-xs" onClick={onClose} title="Esc">
            Close
          </button>
        </div>
        <div className="drawer-id">
          <code>{taskId}</code>
          <CopyButton text={taskId} label="Copy ID" />
          {head && <ActionButtons target={{ task_id: taskId, title: head.title, status }} showAll size="sm" />}
        </div>
        {head && (
          <dl className="facts">
            <div>
              <dt>Model</dt>
              <dd title={`requested: ${head.model_requested}`}>
                <BrandLogo name={head.model_used || head.model_requested} provider={head.provider} />
                {head.model_used || head.model_requested}
              </dd>
            </div>
            <div>
              <dt>Project</dt>
              <dd>{head.project_name || "—"}</dd>
            </div>
            <div>
              <dt>Auth / billing</dt>
              <dd>
                {head.auth_method || "—"} / {head.billing_mode || "—"}
              </dd>
            </div>
            <div>
              <dt>Started</dt>
              <dd>{formatTime(head.started_at)}</dd>
            </div>
            <div>
              <dt>Elapsed{detail && ` (limit ${formatDuration(detail.timeout_seconds * 1000)})`}</dt>
              <dd>
                <Elapsed start={head.started_at} end={head.finished_at} live={active} />
              </dd>
            </div>
            <div>
              <dt>Estimated API cost</dt>
              <dd>{fmtUsd(ledger?.estimated_api_equivalent_usd)}</dd>
            </div>
            {detail && (
              <div>
                <dt>Retries</dt>
                <dd>
                  {detail.retry_count} / {detail.max_retries}
                </dd>
              </div>
            )}
            <div className="fact-wide">
              <dt>Branch</dt>
              <dd title={head.branch_name ?? undefined}>{head.branch_name ?? "—"}</dd>
            </div>
            <div className="fact-wide">
              <dt>Worktree {head.worktree_path && <CopyButton text={head.worktree_path} />}</dt>
              <dd className="path" title={head.worktree_path ?? undefined}>
                <bdi>{head.worktree_path ?? "—"}</bdi>
              </dd>
            </div>
          </dl>
        )}
        {summary && <StalledNote agent={summary} />}
        {head && (head.error_code || head.error_message) && (
          <Notice level={status === "rate_limited" ? "warning" : "error"}>
            <b className="mono">{head.error_code ?? "ERROR"}</b> {head.error_message}
            {head.rate_limit_reset_at && (
              <>
                {" "}
                Reset: <ResetTime iso={head.rate_limit_reset_at} />
              </>
            )}
          </Notice>
        )}
      </header>
      <Tabs<TabId>
        label="Agent detail"
        value={current}
        onChange={setTab}
        items={[
          { id: "live", label: "Live log" },
          { id: "spec", label: "TaskSpec" },
          { id: "result", label: "Result" },
          { id: "tools", label: "Tools", count: calls.length },
          { id: "commands", label: "Commands", count: calls.filter((c) => c.use.command).length },
          { id: "diff", label: "Files / diff" },
          { id: "relations", label: "Relations" },
          { id: "raw", label: "Raw log" },
        ]}
      />
      <div className="drawer-body">
        {!detail ? (
          !error && <Empty>Loading…</Empty>
        ) : current === "live" ? (
          <LiveTab events={events} stream={stream} active={active} />
        ) : current === "spec" ? (
          <SpecTab detail={detail} />
        ) : current === "result" ? (
          <ResultTab detail={detail} events={events} />
        ) : current === "tools" || current === "commands" ? (
          <ToolsTab calls={calls} active={active} commandsOnly={current === "commands"} />
        ) : current === "diff" ? (
          <DiffTab detail={detail} />
        ) : current === "relations" ? (
          <RelationsTab detail={detail} agents={agents} onOpen={onOpen} />
        ) : (
          <RawLogTab taskId={taskId} status={status} />
        )}
      </div>
    </aside>
    </>
  );
}
