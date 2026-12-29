import { useLoadError, useStatusToast, useToast } from "./toast";
import { MultiSelect } from "./MultiSelect";
import { Select } from "./Select";
import { BrandLogo } from "./BrandLogo";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type HTMLAttributes, type PointerEvent } from "react";
import { api, formatTime } from "../api";
import type { AgentSummary, OrchestrationEdge, OrchestrationGraph, OrchestrationNode } from "../types";
import { Empty, errorText, Icon, StatusBadge, useNow, useWidth } from "./shared";
import { isActive, isFailed, isLimited, isRunning, stalledFor } from "./status";

export const ORCHESTRATION_TABS = [
  { id: "orchestration", label: "Graph" },
  { id: "agents", label: "Agents" },
] as const;

export function OrchestrationTabs({ current }: { current: string }) {
  return (
    <nav className="orchestration-tabs" aria-label="Orchestration">
      {ORCHESTRATION_TABS.map(({ id, label }) => (
        <a key={id} href={`#/${id}`} aria-current={current === id ? "page" : undefined}>
          <Icon name={id === "agents" ? "agents" : "graph"} />{label}
        </a>
      ))}
    </nav>
  );
}

const CARD_W = 236;
const CARD_H = 74;
const COL_GAP = 60;
const ROW_GAP = 18;
const ORCH_W = 200;
const ORCH_H = 118;
const ORCH_GAP = 56;
const PAD = 20;
const COL = CARD_W + COL_GAP;
const ROW = CARD_H + ROW_GAP;
const RECENT_MS = 24 * 60 * 60_000;

type Scope = "live_recent" | "active" | "all";

const SCOPE_STORAGE_KEY = "overtone.orchestration.scope";
const PROJECTS_STORAGE_KEY = "overtone.orchestration.projects";
const LEGACY_PROJECT_STORAGE_KEY = "overtone.orchestration.project";

function loadStoredScope(): Scope {
  try {
    const raw = window.localStorage.getItem(SCOPE_STORAGE_KEY);
    if (raw === "active" || raw === "live_recent" || raw === "all") return raw;
  } catch {
    // Ignore storage access errors (e.g. privacy mode).
  }
  return "active";
}

function loadStoredProjects(): string[] {
  try {
    const raw = window.localStorage.getItem(PROJECTS_STORAGE_KEY);
    if (raw !== null) {
      const stored: unknown = JSON.parse(raw);
      if (Array.isArray(stored)) {
        return [...new Set(stored.filter((item): item is string => typeof item === "string" && item !== ""))];
      }
    }
  } catch {
    // Fall back to the legacy key if the saved array is invalid.
  }
  try {
    const legacy = window.localStorage.getItem(LEGACY_PROJECT_STORAGE_KEY);
    return legacy ? [legacy] : [];
  } catch {
    return [];
  }
}

const LIFECYCLE_ORDER = { live: 0, ended: 1, archived: 2 };

interface Placed {
  node: OrchestrationNode;
  x: number;
  y: number;
  w: number;
}

interface Layout {
  placed: Map<string, Placed>;
  width: number;
  height: number;
}

interface Block {
  ids: string[][]; // [rank][row]
  priority: number;
}

const priorityOf = (n: OrchestrationNode) =>
  isRunning(n.status) ? 0 : isLimited(n.status) ? 1 : isActive(n.status) ? 2 : isFailed(n.status) ? 3 : 4;

/** Splits agents into groups linked by follow_up, and ranks each group left to right. */
function buildBlocks(agents: OrchestrationNode[], links: OrchestrationEdge[]): Block[] {
  const byId = new Map(agents.map((n) => [n.id, n]));
  const next = new Map<string, string[]>();
  const prev = new Map<string, string[]>();
  for (const e of links) {
    next.set(e.source, [...(next.get(e.source) ?? []), e.target]);
    prev.set(e.target, [...(prev.get(e.target) ?? []), e.source]);
  }
  const seen = new Set<string>();
  const blocks: Block[] = [];
  for (const start of agents) {
    if (seen.has(start.id)) continue;
    const members: string[] = [];
    const queue = [start.id];
    seen.add(start.id);
    while (queue.length) {
      const id = queue.pop()!;
      members.push(id);
      for (const n of [...(next.get(id) ?? []), ...(prev.get(id) ?? [])]) {
        if (!seen.has(n)) {
          seen.add(n);
          queue.push(n);
        }
      }
    }
    // Longest-path rank. Bounded by the member count, so a cycle cannot loop forever.
    const rank = new Map(members.map((id) => [id, 0]));
    for (let pass = 0, moved = true; moved && pass < members.length; pass++) {
      moved = false;
      for (const id of members) {
        for (const p of prev.get(id) ?? []) {
          const r = Math.min(members.length - 1, (rank.get(p) ?? 0) + 1);
          if (r > (rank.get(id) ?? 0)) {
            rank.set(id, r);
            moved = true;
          }
        }
      }
    }
    const ranks: string[][] = [];
    for (const id of members) (ranks[rank.get(id) ?? 0] ??= []).push(id);
    const ids = Array.from(ranks, (r) => r ?? []).filter((r) => r.length > 0);
    // Order each column by the average row of its parents to reduce crossings.
    const row = new Map<string, number>();
    ids.forEach((column) => {
      const weight = (id: string) => {
        const rows = (prev.get(id) ?? []).flatMap((p) => row.get(p) ?? []);
        return rows.length ? rows.reduce((a, b) => a + b, 0) / rows.length : 0;
      };
      column.sort((a, b) => weight(a) - weight(b) || a.localeCompare(b));
      column.forEach((id, i) => row.set(id, i));
    });
    blocks.push({ ids, priority: Math.min(...members.map((id) => priorityOf(byId.get(id)!))) });
  }
  return blocks;
}

/** Maps an agent ID to its orchestrator's node ID. */
function ownerLookup(graph: OrchestrationGraph): (id: string) => string | undefined {
  const owner = new Map<string, string>();
  for (const e of graph.edges) if (e.relation === "delegated") owner.set(e.target, e.source);
  // A follow-up has no delegated edge, so it inherits the orchestrator of its parent.
  const followed = new Map(graph.edges.filter((e) => e.relation === "follow_up").map((e) => [e.target, e.source]));
  return (id) => {
    let at: string | undefined = id;
    for (let i = 0; at !== undefined && i <= graph.nodes.length; i++) {
      const found = owner.get(at);
      if (found) return found;
      at = followed.get(at);
    }
    return undefined;
  };
}

function inScope(orch: OrchestrationNode, scope: Scope, now: number): boolean {
  if (scope === "all") return true;
  if (orch.lifecycle === "archived") return false;
  if (orch.lifecycle === "live") return true;
  return scope === "live_recent" && now - Date.parse(orch.last_activity_at ?? "") < RECENT_MS;
}

/** Drops out-of-scope orchestrators together with their agents. */
function scopeGraph(graph: OrchestrationGraph, scope: Scope, now: number): OrchestrationGraph {
  const shown = new Set(
    graph.nodes.filter((n) => n.kind === "orchestrator" && inScope(n, scope, now)).map((n) => n.id)
  );
  const ownerOf = ownerLookup(graph);
  const visible = new Set(
    graph.nodes
      .filter((n) => (n.kind === "orchestrator" ? shown.has(n.id) : shown.has(ownerOf(n.id) ?? "")))
      .map((n) => n.id)
  );
  return {
    nodes: graph.nodes.filter((n) => visible.has(n.id)),
    edges: graph.edges.filter((e) => visible.has(e.source) && visible.has(e.target)),
  };
}

/** Live lanes first, then ended, then archived; most recent activity first within each. */
function byLifecycle(a: OrchestrationNode, b: OrchestrationNode): number {
  return (
    LIFECYCLE_ORDER[a.lifecycle ?? "ended"] - LIFECYCLE_ORDER[b.lifecycle ?? "ended"] ||
    (b.last_activity_at ?? "").localeCompare(a.last_activity_at ?? "")
  );
}

function computeLayout(graph: OrchestrationGraph, viewWidth: number): Layout {
  const placed = new Map<string, Placed>();
  const byId = new Map(graph.nodes.map((n) => [n.id, n]));
  const links = graph.edges.filter((e) => e.relation !== "delegated");
  const ownerOf = ownerLookup(graph);

  const orchestrators = graph.nodes.filter((n) => n.kind === "orchestrator").sort(byLifecycle);
  const agents = graph.nodes.filter((n) => n.kind === "agent");
  const lanes = new Map(
    orchestrators.map((orch) => {
      const own = agents.filter((n) => ownerOf(n.id) === orch.id);
      const ids = new Set(own.map((n) => n.id));
      return [
        orch.id,
        buildBlocks(
          own,
          links.filter((e) => ids.has(e.source) && ids.has(e.target))
        ),
      ];
    })
  );
  const blocks = [...lanes.values()].flat();
  const left = PAD + ORCH_W + ORCH_GAP;
  const cols = Math.max(
    2,
    Math.min(6, Math.floor((viewWidth - left - PAD + COL_GAP) / COL)),
    ...blocks.map((b) => b.ids.length)
  );
  let y = PAD;
  let maxX = left + CARD_W;

  for (const orch of orchestrators) {
    const mine = lanes
      .get(orch.id)!
      // Chains first so single cards pack into a clean grid below them.
      .sort((a, b) => Number(b.ids.length > 1) - Number(a.ids.length > 1) || a.priority - b.priority);
    if (mine.length === 0) continue;
    placed.set(orch.id, { node: orch, x: PAD, y, w: ORCH_W });
    const laneTop = y;
    let col = 0;
    let shelf = 0;
    for (const block of mine) {
      const rows = Math.max(...block.ids.map((c) => c.length));
      if (col + block.ids.length > cols) {
        y += shelf * ROW;
        col = 0;
        shelf = 0;
      }
      block.ids.forEach((column, c) =>
        column.forEach((id, r) => {
          const x = left + (col + c) * COL;
          placed.set(id, { node: byId.get(id)!, x, y: y + r * ROW, w: CARD_W });
          maxX = Math.max(maxX, x + CARD_W);
        })
      );
      col += block.ids.length;
      shelf = Math.max(shelf, rows);
    }
    y = Math.max(y + shelf * ROW, laneTop + ORCH_H) + ROW_GAP;
  }
  return { placed, width: maxX + PAD, height: y + PAD };
}

function edgePath(e: OrchestrationEdge, a: Placed, b: Placed): string {
  const y1 = a.y + CARD_H / 2;
  const y2 = b.y + CARD_H / 2;
  if (e.relation === "delegated") {
    // Trunk beside the orchestrator, then along the gap above the target's row, then into the card.
    const trunk = a.x + a.w + 22;
    const lane = b.y - ROW_GAP / 2;
    const drop = b.x - 16;
    const r = 6;
    const start = `M${a.x + a.w} ${y1}`;
    if (drop - trunk < 30) {
      if (Math.abs(y2 - y1) < 1) return `${start}H${b.x}`;
      return `${start}H${trunk - r}Q${trunk} ${y1} ${trunk} ${y1 + r}V${y2 - r}Q${trunk} ${y2} ${trunk + r} ${y2}H${b.x}`;
    }
    const s = lane > y1 ? 1 : -1;
    return `${start}H${trunk - r}Q${trunk} ${y1} ${trunk} ${y1 + s * r}V${lane - s * r}Q${trunk} ${lane} ${trunk + r} ${lane}H${drop - r}Q${drop} ${lane} ${drop} ${lane + r}V${y2 - r}Q${drop} ${y2} ${drop + r} ${y2}H${b.x}`;
  }
  const x1 = a.x + a.w;
  const bend = Math.max(24, (b.x - x1) / 2);
  return `M${x1} ${y1}C${x1 + bend} ${y1} ${b.x - bend} ${y2} ${b.x - 2} ${y2}`;
}

function NodeCard({
  node,
  agent,
  now,
}: {
  node: OrchestrationNode;
  agent: AgentSummary | undefined;
  now: number;
}) {
  const idle = stalledFor(agent, now);
  const foot =
    idle !== null ? (
      <b className="stalled">{Math.floor(idle / 60_000)} min without a response</b>
    ) : isLimited(node.status) && node.rate_limit_reset_at ? (
      <>reset {formatTime(node.rate_limit_reset_at)}</>
    ) : isFailed(node.status) && node.error_code ? (
      <span className="err">{node.error_code}</span>
    ) : (
      node.project || "—"
    );
  return (
    <>
      <span className="node-top">
        <StatusBadge status={node.status} />
        <span className="node-foot mono" title={node.model}>
          <BrandLogo name={node.model} provider={agent?.provider} />{node.model || "—"}
        </span>
      </span>
      <span className="node-title">{node.label}</span>
      <span className="node-foot mono">{foot}</span>
    </>
  );
}

function OrchestratorCard({
  node,
  busy,
  onArchive,
  ...props
}: {
  node: OrchestrationNode;
  busy: boolean;
  onArchive: (archived: boolean) => void;
} & HTMLAttributes<HTMLDivElement>) {
  const archived = node.lifecycle === "archived";
  const session = node.session_id ? `#${node.session_id}` : "";
  const branches = node.branches ?? [];
  return (
    <div {...props} title={[node.label, node.model].filter(Boolean).join("\n")}>
      <span className="node-top">
        <span className="note">{archived ? "Archived" : "Orchestrator"}</span>
        <StatusBadge status={node.status} />
      </span>
      <span className="node-title">{node.project || node.label}</span>
      <span className="node-branch mono">
        <span className="node-branch-name">{node.branch_name || "—"}</span>
        {branches.length > 1 && (
          <span className="node-branch-more" title={branches.join("\n")}>
            +{branches.length - 1}
          </span>
        )}
        <span>{session}</span>
      </span>
      <span className="node-foot mono"><BrandLogo name={node.model} />{node.model || "—"}</span>
      <span className="node-actions">
        <span className="node-foot mono">
          running {node.running_count ?? 0} / {node.agent_count ?? 0}
        </span>
        <button type="button" className="btn btn-xs" disabled={busy} onClick={() => onArchive(!archived)}>
          {archived ? "Unarchive" : "Archive"}
        </button>
      </span>
    </div>
  );
}

/** Keeps linked groups that contain at least one node matching `keep`. */
function filterGraph(graph: OrchestrationGraph, keep: (n: OrchestrationNode) => boolean): OrchestrationGraph {
  const linked = new Map<string, string[]>();
  for (const e of graph.edges) {
    if (e.relation === "delegated") continue;
    linked.set(e.source, [...(linked.get(e.source) ?? []), e.target]);
    linked.set(e.target, [...(linked.get(e.target) ?? []), e.source]);
  }
  const visible = new Set(graph.nodes.filter((n) => n.kind === "agent" && keep(n)).map((n) => n.id));
  const queue = [...visible];
  while (queue.length) {
    for (const id of linked.get(queue.pop()!) ?? []) {
      if (!visible.has(id)) {
        visible.add(id);
        queue.push(id);
      }
    }
  }
  return {
    nodes: graph.nodes.filter((n) => n.kind === "orchestrator" || visible.has(n.id)),
    edges: graph.edges.filter((e) => visible.has(e.target)),
  };
}

export function OrchestrationView({
  revision,
  agents,
  selected,
  onOpen,
}: {
  revision: number;
  agents: AgentSummary[];
  selected: string | null;
  onOpen: (id: string) => void;
}) {
  const [raw, setRaw] = useState<OrchestrationGraph | null>(null);
  const [error, setError, retry] = useLoadError();
  useStatusToast(error && `Could not load the graph: ${error}`);
  const [selectedProjects, setSelectedProjects] = useState(loadStoredProjects);
  const [scope, setScope] = useState<Scope>(loadStoredScope);

  useEffect(() => {
    try {
      window.localStorage.setItem(SCOPE_STORAGE_KEY, scope);
    } catch {
      // Ignore storage access errors.
    }
  }, [scope]);

  useEffect(() => {
    try {
      window.localStorage.setItem(PROJECTS_STORAGE_KEY, JSON.stringify(selectedProjects));
      window.localStorage.removeItem(LEGACY_PROJECT_STORAGE_KEY);
    } catch {
      // Ignore storage access errors.
    }
  }, [selectedProjects]);
  const [busy, setBusy] = useState<string | null>(null);
  const toast = useToast();
  const [reload, setReload] = useState(0);
  const [hover, setHover] = useState<string | null>(null);
  const [zoom, setZoom] = useState(1);
  const [canvas, viewWidth] = useWidth<HTMLDivElement>();
  const drag = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  const now = useNow();

  useEffect(() => {
    let stale = false;
    api.getOrchestration(500).then(
      (g) => {
        if (stale) return;
        setRaw({ ...g, edges: g.edges.filter((e) => e.relation === "delegated" || e.relation === "follow_up") });
        setError("");
      },
      (e: unknown) => !stale && setError(errorText(e))
    );
    return () => {
      stale = true;
    };
  }, [revision, reload, retry]);

  const agentById = useMemo(() => new Map(agents.map((a) => [a.task_id, a])), [agents]);
  // The 24h fade-out only needs minute precision; a finer clock would redo the layout on every tick.
  const minute = Math.floor(now / 60_000) * 60_000;
  const matchesProject = useMemo(() => {
    const selected = new Set(selectedProjects);
    return (node: OrchestrationNode) => !selected.size || selected.has(node.project);
  }, [selectedProjects]);
  const graph = useMemo(
    () =>
      raw &&
      filterGraph(
        scopeGraph(raw, scope, minute),
        (n) => matchesProject(n) && (scope !== "active" || isActive(n.status))
      ),
    [raw, matchesProject, scope, minute]
  );
  // Orchestrators in selected projects that the scope hides.
  const hidden = useMemo(() => {
    if (!raw) return { total: 0, archived: 0 };
    const ownerOf = ownerLookup(raw);
    const inProject = new Set(
      raw.nodes.filter((n) => n.kind === "agent" && matchesProject(n)).map((n) => ownerOf(n.id))
    );
    const out = raw.nodes.filter(
      (n) => n.kind === "orchestrator" && inProject.has(n.id) && !inScope(n, scope, minute)
    );
    return { total: out.length, archived: out.filter((n) => n.lifecycle === "archived").length };
  }, [raw, matchesProject, scope, minute]);
  const layout = useMemo(() => (graph && viewWidth ? computeLayout(graph, viewWidth) : null), [graph, viewWidth]);
  const projects = useMemo(
    () => [...new Set(raw?.nodes.filter((n) => n.kind === "agent").map((n) => n.project) ?? [])].filter(Boolean).sort(),
    [raw]
  );

  // Hovering a node lights up everything upstream and downstream of it.
  const related = useMemo(() => {
    if (!graph || !hover) return null;
    const walk = (from: "source" | "target", to: "source" | "target") => {
      const out = new Set([hover]);
      const queue = [hover];
      while (queue.length) {
        const id = queue.pop()!;
        for (const e of graph.edges) {
          if (e[from] === id && !out.has(e[to])) {
            out.add(e[to]);
            queue.push(e[to]);
          }
        }
      }
      return out;
    };
    const up = walk("target", "source");
    const down = walk("source", "target");
    return { up, down, all: new Set([...up, ...down]) };
  }, [graph, hover]);

  const setArchived = async (id: string, archived: boolean) => {
    setBusy(id);
    try {
      await api.setOrchestratorArchived(id, archived);
      toast("info", archived ? "Orchestrator archived." : "Orchestrator unarchived.");
      setHover(null); // The card may leave the view without a pointerleave.
      setReload((r) => r + 1);
    } catch (e) {
      toast("error", `Could not update archive status: ${errorText(e)}`);
    } finally {
      setBusy(null);
    }
  };

  const fit = () => {
    const el = canvas.current;
    if (!el || !layout) return;
    setZoom(Math.max(0.3, Math.min(1, el.clientWidth / layout.width, el.clientHeight / layout.height)));
  };
  const step = (delta: number) => setZoom((z) => Math.min(1.6, Math.max(0.3, Math.round((z + delta) * 10) / 10)));

  useLayoutEffect(() => {
    const el = canvas.current;
    if (!el) return;
    // React attaches wheel listeners as passive, so ctrl+wheel zoom needs a native one.
    const onWheel = (e: WheelEvent) => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      setZoom((z) => Math.min(1.6, Math.max(0.3, z * (e.deltaY < 0 ? 1.08 : 0.92))));
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [canvas]);

  const onDown = (e: PointerEvent<HTMLDivElement>) => {
    if (e.pointerType !== "mouse" || (e.target as Element).closest("button")) return;
    const el = e.currentTarget;
    drag.current = { x: e.clientX, y: e.clientY, left: el.scrollLeft, top: el.scrollTop };
    el.setPointerCapture(e.pointerId);
  };
  const onMove = (e: PointerEvent<HTMLDivElement>) => {
    if (!drag.current) return;
    e.currentTarget.scrollLeft = drag.current.left - (e.clientX - drag.current.x);
    e.currentTarget.scrollTop = drag.current.top - (e.clientY - drag.current.y);
  };

  const agentCount = graph?.nodes.filter((n) => n.kind === "agent").length ?? 0;
  return (
    <div className="view view-graph">
      <div className="filters">
        <MultiSelect
          label="Project"
          placeholder="All projects"
          searchPlaceholder="Filter projects…"
          value={selectedProjects}
          onChange={setSelectedProjects}
          options={projects}
        />
        <Select<Scope>
          label="Scope"
          value={scope}
          onChange={setScope}
          options={[
            { value: "active", label: "Active and related tasks" },
            { value: "live_recent", label: "Live + last 24 hours" },
            { value: "all", label: "All, including ended and archived" },
          ]}
        />
        <div className="legend edges">
          <span>
            <svg width="26" height="8" aria-hidden="true">
              <path className="edge edge-delegated" d="M0 4H26" />
            </svg>
            delegated
          </span>
          <span>
            <svg width="26" height="8" aria-hidden="true">
              <path className="edge edge-follow_up" d="M0 4H26" />
            </svg>
            follow-up
          </span>
        </div>
        <span className="filters-end zoom">
          {hidden.total > 0 && (
            <span className="note">
              Hidden orchestrators: {hidden.total} ({hidden.archived} archived)
            </span>
          )}
          <span className="note">{agentCount} agents</span>
          <button type="button" className="btn btn-xs" aria-label="Zoom out" onClick={() => step(-0.1)}>
            −
          </button>
          <button type="button" className="btn btn-xs mono" title="Reset zoom to 100%" onClick={() => setZoom(1)}>
            {Math.round(zoom * 100)}%
          </button>
          <button type="button" className="btn btn-xs" aria-label="Zoom in" onClick={() => step(0.1)}>
            +
          </button>
          <button type="button" className="btn btn-xs" onClick={fit}>
            Fit
          </button>
        </span>
      </div>
      <div
        ref={canvas}
        className="canvas"
        onPointerDown={onDown}
        onPointerMove={onMove}
        onPointerUp={() => (drag.current = null)}
        onPointerCancel={() => (drag.current = null)}
      >
        {!graph && !error && <Empty>Loading…</Empty>}
        {graph && agentCount === 0 && (
          <Empty>
            {raw && raw.nodes.length > 0 ? "No matching agents." : "No delegated tasks yet."}
          </Empty>
        )}
        {graph && layout && agentCount > 0 && (
          <div style={{ width: layout.width * zoom, height: layout.height * zoom }}>
            <div
              className={related ? "graph focusing" : "graph"}
              style={{ width: layout.width, height: layout.height, transform: `scale(${zoom})` }}
            >
              <svg width={layout.width} height={layout.height} aria-hidden="true">
                <defs>
                  <marker id="arrow-follow_up" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto">
                    <path className="arrow arrow-follow_up" d="M0 0 8 4 0 8Z" />
                  </marker>
                </defs>
                {graph.edges.map((e) => {
                  const a = layout.placed.get(e.source);
                  const b = layout.placed.get(e.target);
                  if (!a || !b) return null;
                  const lit =
                    related &&
                    ((related.up.has(e.source) && related.up.has(e.target)) ||
                      (related.down.has(e.source) && related.down.has(e.target)));
                  return (
                    <path
                      key={`${e.source}>${e.target}:${e.relation}`}
                      className={`edge edge-${e.relation}${lit ? " lit" : ""}`}
                      d={edgePath(e, a, b)}
                      markerEnd={e.relation === "delegated" ? undefined : "url(#arrow-follow_up)"}
                    />
                  );
                })}
              </svg>
              {[...layout.placed.values()].map(({ node, x, y, w }) => {
                const style = { left: x, top: y, width: w, height: node.kind === "orchestrator" ? ORCH_H : CARD_H };
                const hooks = {
                  onPointerEnter: () => setHover(node.id),
                  onPointerLeave: () => setHover(null),
                };
                const lit = related?.all.has(node.id) ? " lit" : "";
                if (node.kind === "orchestrator") {
                  return (
                    <OrchestratorCard
                      key={node.id}
                      node={node}
                      busy={busy === node.id}
                      onArchive={(archived) => void setArchived(node.id, archived)}
                      className={`node node-orch node-orch-${node.lifecycle}${lit}`}
                      style={style}
                      {...hooks}
                    />
                  );
                }
                const agent = agentById.get(node.id);
                const stalled = stalledFor(agent, now) !== null ? " node-stalled" : "";
                return (
                  <button
                    key={node.id}
                    type="button"
                    className={`node node-${node.status}${stalled}${lit}${selected === node.id ? " selected" : ""}`}
                    style={style}
                    title={`${node.label}\n${node.id}\n${node.latest_activity ?? ""}`}
                    onClick={() => onOpen(node.id)}
                    onFocus={() => setHover(node.id)}
                    onBlur={() => setHover(null)}
                    {...hooks}
                  >
                    <NodeCard node={node} agent={agent} now={now} />
                  </button>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
