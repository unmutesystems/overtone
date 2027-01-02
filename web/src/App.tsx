import { MobileDrawer, useMobileChrome } from "./components/MobileNavigation";
import { ReleaseNotesModal, useReleaseNotes, versionLabel } from "./components/ReleaseNotesModal";
import { useTheme } from "./components/theme";
import { useLoadError, ToastProvider, useStatusToast, useToast } from "./components/toast";
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { api } from "./api";
import type { AgentSummary, ArtifactSummary, HookNotification, OverviewResponse, TelemetryEventItem, TerminalsResponse, TerminalSession } from "./types";
import { ActionsProvider } from "./components/actions";
import { AgentDetailDrawer } from "./components/AgentDetailDrawer";
import { AgentsView, DEFAULT_FILTERS, type AgentFilters } from "./components/AgentsView";
import { AnalyticsView } from "./components/AnalyticsView";
import { ArtifactsView } from "./components/ArtifactsView";
import { ORCHESTRATION_TABS, OrchestrationTabs, OrchestrationView } from "./components/OrchestrationView";
import { Empty, ErrorBoundary, errorText, Icon, useThrottled } from "./components/shared";
import { concerns, latestTerminalFailureAt, terminalStatus, WORKING_MS, type TerminalStatus } from "./components/terminalStatus";
import "./components/nav-badges.css";
import { useEventStream } from "./components/useEventStream";
import { ConcurrencyMeter } from "./components/ConcurrencyMeter";
import { useNotifications } from "./components/useNotifications";

// xterm.js is only downloaded once the Terminals view is first opened.
const TerminalsView = lazy(() => import("./components/TerminalsView").then((m) => ({ default: m.TerminalsView })));

const VIEWS = [
  { id: "orchestration", label: "Orchestration" },
  { id: "terminals", label: "Terminals" },
  { id: "artifacts", label: "Artifacts" },
  { id: "usage", label: "Usage" },
] as const;
const ROUTES = [...VIEWS, ...ORCHESTRATION_TABS];
type ViewId = (typeof ROUTES)[number]["id"];

const AGENT_LIMIT = 500;
const UNREAD_LIMIT = 200;
const AUTH_RECHECK_MS = 5 * 60_000;
const POLL_LIVE_MS = 30_000;
const POLL_OFFLINE_MS = 10_000;

/** Events after which task status, graph, or usage ledger may differ. External MCP writes only show up here. */
const STRUCTURAL = new Set(["status_change", "agent_started", "agent_finished", "rate_limit", "error", "instruction_submitted"]);

/* ---------- hash routing: #/agents?agent=<task_id>, #/artifacts/<artifact_id>, #/terminals/<terminal_id> ---------- */

interface Route {
  view: ViewId;
  agent: string | null;
  artifact: string | null;
  terminal: string | null;
}

/** Shared links are real paths (/artifacts/<id>); rewrite them to the hash route once on load. */
function adoptDeepLink() {
  const match = /^\/artifacts(\/[^/]+)?\/?$/.exec(window.location.pathname);
  if (match) window.history.replaceState(null, "", `/${window.location.hash || `#/artifacts${match[1] ?? ""}`}`);
}
adoptDeepLink();

function normalizeUsageLink() {
  const hash = window.location.hash.replace(/^#\/?(?:overview|analytics)\/?(?=\?|$)/, "#/usage");
  if (hash !== window.location.hash) window.history.replaceState(null, "", hash);
}
normalizeUsageLink();

function readRoute(): Route {
  const [path, query = ""] = window.location.hash.replace(/^#\/?/, "").split("?");
  const [section, id] = path.split("/");
  return {
    view: ROUTES.find((v) => v.id === section)?.id ?? "terminals",
    artifact: section === "artifacts" && id ? id : null,
    terminal: section === "terminals" && id ? decodeURIComponent(id) : null,
    agent: new URLSearchParams(query).get("agent"),
  };
}

function hashFor(route: Route): string {
  const item = route.view === "artifacts" ? route.artifact : route.view === "terminals" ? route.terminal : null;
  const id = item ? `/${encodeURIComponent(item)}` : "";
  return `#/${route.view}${id}${route.agent ? `?agent=${encodeURIComponent(route.agent)}` : ""}`;
}

function useRoute(): [Route, (patch: Partial<Route>, replace?: boolean) => void] {
  const [route, setRoute] = useState(readRoute);
  useEffect(() => {
    const onChange = () => {
      normalizeUsageLink();
      setRoute(readRoute());
    };
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  const go = useCallback((patch: Partial<Route>, replace = false) => {
    const hash = hashFor({ ...readRoute(), ...patch });
    if (replace) window.location.replace(hash);
    else window.location.hash = hash;
  }, []);
  return [route, go];
}

/** Responses fetched without the auth check carry no auth info; keep the last known result. */
function mergeOverview(prev: OverviewResponse | null, next: OverviewResponse, checkedAuth: boolean): OverviewResponse {
  if (checkedAuth || !prev) return next;
  return {
    ...next,
    provider_auth: prev.provider_auth,
    claude_subscription_auth: prev.claude_subscription_auth,
    warnings: [...prev.warnings.filter((w) => w.code === "AUTH_REJECTED"), ...next.warnings],
  };
}

const SEEN_KEY = "overtone.artifacts.seen";
const SEEN_LIMIT = 500;

function loadSeenIds(): Set<string> | null {
  try {
    const ids = JSON.parse(localStorage.getItem(SEEN_KEY) ?? "null");
    if (Array.isArray(ids) && ids.every((id) => typeof id === "string")) {
      return new Set(ids.slice(-SEEN_LIMIT));
    }
  } catch {
    // Storage may be unavailable or malformed.
  }
  return null;
}

type Notifications = ReturnType<typeof useNotifications>;

function useArtifacts(
  { view, artifact }: Route, upgrading: boolean, { enabled, notifyEvent }: Notifications,
  go: ReturnType<typeof useRoute>[1],
) {
  const [revision, setRevision] = useState(0);
  const reload = useCallback(() => setRevision((r) => r + 1), []);
  const [items, setItems] = useState<ArtifactSummary[] | null>(null);
  const [error, setError, retry] = useLoadError();
  useStatusToast(!upgrading && error && `Could not load artifacts: ${error}`);
  const [seenIds, setSeenIds] = useState(loadSeenIds);

  useEffect(() => {
    let stale = false;
    api.getArtifacts(false, true).then(
      ({ artifacts }) => {
        if (stale) return;
        // Only the first successful snapshot establishes the baseline, even when it is empty.
        setSeenIds((ids) => {
          if (ids) return ids;
          const existing = artifacts.filter((a) => a.status !== "pending").slice(0, SEEN_LIMIT);
          return new Set(existing.reverse().map((a) => a.artifact_id));
        });
        setItems(artifacts);
        setError("");
      },
      (e) => !stale && setError(errorText(e))
    );
    return () => { stale = true; };
  }, [view, revision, retry]);

  const previousIds = useRef<Set<string> | null>(null);
  useEffect(() => {
    if (!items) return;
    const previous = previousIds.current;
    previousIds.current = new Set(items.map(a => a.artifact_id));
    if (!previous) return;
    for (const a of items) {
      const id = a.artifact_id;
      if (previous.has(id) || a.archived_at || !a.requires_response || a.status !== "pending") continue;
      notifyEvent({
        id: `artifact:${id}`, title: "Artifact needs a response", body: a.title,
        alwaysAllow: view !== "artifacts" || artifact !== id,
        onClick: () => go({ view: "artifacts", artifact: id, agent: null }),
      });
    }
  }, [items, view, artifact, notifyEvent, go]);

  // Publishes without the daemon emit no SSE event.
  useEffect(() => {
    if (!enabled && view !== "artifacts" && view !== "terminals") return;
    const timer = window.setInterval(() => (enabled || !document.hidden) && reload(), 30_000);
    return () => window.clearInterval(timer);
  }, [view, reload, enabled]);

  useEffect(() => {
    if (!seenIds) return;
    try {
      localStorage.setItem(SEEN_KEY, JSON.stringify([...seenIds]));
    } catch {
      // Keep tracking views in memory when storage is disabled.
    }
  }, [seenIds]);

  const onMarkSeen = useCallback((id: string) => {
    setSeenIds((ids) => {
      if (!ids || ids.has(id)) return ids;
      return new Set([...ids, id].slice(-SEEN_LIMIT));
    });
  }, []);

  const remove = useCallback((id: string) => {
    setItems((list) => list?.filter((a) => a.artifact_id !== id) ?? null);
  }, []);
  const updateArchived = useCallback(({ artifact_id, archived_at }: ArtifactSummary) => {
    setItems((list) => list?.map((a) => a.artifact_id === artifact_id ? { ...a, archived_at } : a) ?? null);
    reload();
  }, [reload]);
  const unread = items?.filter((a) => !a.archived_at && !seenIds?.has(a.artifact_id)).length ?? 0;
  return { revision, reload, items, seenIds, onMarkSeen, remove, updateArchived, unread };
}

const TERMINAL_SEEN_KEY = "overtone.terminal.seenAt";
const TERMINAL_ERROR_CLEARED_KEY = "overtone.terminal.errorClearedAt";

function loadTimestamps(key: string): Record<string, number> {
  try {
    const stored = JSON.parse(localStorage.getItem(key) ?? "{}");
    return Object.fromEntries(Object.entries(stored).filter(([, value]) => Number.isFinite(value))) as Record<string, number>;
  } catch {
    return {};
  }
}

function useTerminals(agents: AgentSummary[], active: boolean, selected: string | null, background: boolean) {
  const [unread, setUnread] = useState<HookNotification[]>([]);
  const [seenAt, setSeenAt] = useState(() => loadTimestamps(TERMINAL_SEEN_KEY));
  const [errorClearedAt, setErrorClearedAt] = useState(() => loadTimestamps(TERMINAL_ERROR_CLEARED_KEY));
  const prevOutputAt = useRef(new Map<string, number>());
  const [viewedId, setViewedId] = useState<string | null>(null);
  const [clock, setClock] = useState(Date.now);
  const [sessions, setSessions] = useState<TerminalSession[] | null>(null);
  const [availablePresets, setAvailablePresets] = useState<TerminalsResponse["available_presets"]>();
  const [clockSkew, setClockSkew] = useState(0);
  const [error, setError] = useState("");
  const generation = useRef(0);

  const onView = useCallback((id: string | null) => {
    setViewedId(id);
    setClock(Date.now());
  }, []);

  // A stale poll must never undo a local create, rename, close or exit.
  const updateSessions = useCallback((update: (list: TerminalSession[] | null) => TerminalSession[] | null) => {
    generation.current++;
    setSessions(update);
    setError("");
  }, []);

  const reload = useCallback(async () => {
    if (document.hidden && !background) return;
    const request = ++generation.current;
    try {
      const list = await api.getTerminals();
      if (request !== generation.current) return;
      setSessions(list.terminals);
      setAvailablePresets(list.available_presets);
      const received = Date.now();
      setClock(received);
      setClockSkew(Date.parse(list.server_time) - received || 0);
      setError("");
    } catch (e) {
      if (request === generation.current) setError(errorText(e));
    }
  }, [background]);

  useEffect(() => {
    reload();
    const timer = window.setInterval(reload, active ? 3000 : 5000);
    document.addEventListener("visibilitychange", reload);
    return () => {
      generation.current++;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", reload);
    };
  }, [active, selected, unread, reload]);

  const hasSessions = Boolean(sessions?.length);
  // Let quiet terminals become ready even between polls, on every route.
  useEffect(() => {
    if (!hasSessions) return;
    const tick = () => setClock(Date.now());
    const timer = window.setInterval(() => {
      if (!document.hidden) tick();
    }, 1000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [hasSessions]);

  useLayoutEffect(() => {
    if (!sessions) return;
    const viewed = active && !document.hidden && document.hasFocus() ? sessions.find((s) => s.terminal_id === viewedId) : undefined;
    const now = clock + clockSkew;
    const next = { ...seenAt };
    const nextCleared = { ...errorClearedAt };
    let changed = false;
    let clearedChanged = false;
    for (const s of sessions) {
      const id = s.terminal_id;
      const output = Date.parse(s.last_output_at || s.created_at);
      const previous = seenAt[id] ?? output;
      const latestFailure = latestTerminalFailureAt(s, agents);
      const timestamp = s === viewed ? Math.max(previous, output, now, latestFailure) : previous;
      if (timestamp !== seenAt[id] && Number.isFinite(timestamp)) {
        next[id] = timestamp;
        changed = true;
      }
      // When a terminal starts working again (blue) after a quiet gap, clear earlier subagent errors
      // without marking the new output itself as seen.
      const prevOutput = prevOutputAt.current.get(id);
      if (Number.isFinite(output)) {
        if (prevOutput !== undefined && output - prevOutput >= WORKING_MS && now - output < WORKING_MS && latestFailure > (nextCleared[id] ?? 0)) {
          nextCleared[id] = latestFailure;
          clearedChanged = true;
        }
        prevOutputAt.current.set(id, output);
      }
    }
    if (changed) {
      setSeenAt(next);
      try {
        localStorage.setItem(TERMINAL_SEEN_KEY, JSON.stringify(next));
      } catch {
        // Keep tracking reads in memory when storage is unavailable.
      }
    }
    if (clearedChanged) {
      setErrorClearedAt(nextCleared);
      try {
        localStorage.setItem(TERMINAL_ERROR_CLEARED_KEY, JSON.stringify(nextCleared));
      } catch {
        // Keep tracking cleared errors in memory when storage is unavailable.
      }
    }
    if (viewed && unread.some((n) => concerns(n, viewed))) {
      setUnread((list) => list.filter((n) => !concerns(n, viewed)));
    }
  }, [sessions, agents, active, viewedId, clock, clockSkew, unread, seenAt, errorClearedAt]);

  const counts = useMemo(() => {
    const statuses = new Map<string, TerminalStatus>();
    const now = clock + clockSkew;
    let readyCount = 0;
    let errorCount = 0;
    for (const s of sessions ?? []) {
      const status = terminalStatus(
        s,
        agents,
        unread,
        seenAt[s.terminal_id] ?? Date.parse(s.last_output_at || s.created_at),
        now,
        errorClearedAt[s.terminal_id] ?? 0,
      );
      statuses.set(s.terminal_id, status);
      if (status.dot === "ready") readyCount++;
      if (status.dot === "error") errorCount++;
    }
    return { statuses, readyCount, errorCount };
  }, [agents, sessions, clock, clockSkew, unread, seenAt, errorClearedAt]);
  return { ...counts, unread, viewedId, sessions, availablePresets, updateSessions, onView, setUnread, error, reload };
}

function terminalLabel(s: TerminalSession) {
  return s.title !== s.project_name ? s.title : s.conversation_title?.trim() || s.title;
}

type TerminalArrival = { dot: TerminalStatus["dot"]; readySince: number };

function useWaitingQueue(
  { sessions, statuses, viewedId, unread }: ReturnType<typeof useTerminals>,
  notifyEvent: Notifications["notifyEvent"],
  selectTerminal: (id: string) => void,
) {
  const notify = useToast();
  const [arrivals, setArrivals] = useState(new Map<string, TerminalArrival>());
  useLayoutEffect(() => {
    if (!sessions) return;
    const next = new Map<string, TerminalArrival>();
    const now = Date.now();
    let changed = arrivals.size !== sessions.length;
    for (const s of sessions) {
      const id = s.terminal_id;
      const { dot, reason } = statuses.get(id)!;
      const previous = arrivals.get(id);
      if (previous?.dot === dot) {
        next.set(id, previous);
        continue;
      }
      changed = true;
      next.set(id, { dot, readySince: now });
      // A terminal’s first observation establishes its baseline.
      // Hook-driven ready transitions already have their own desktop notification.
      if (previous && (dot === "error" || (dot === "ready" && !unread.some(n => concerns(n, s))))) {
        notifyEvent({
          id: `terminal:${id}`, title: terminalLabel(s),
          body: dot === "ready" ? "Ready for input" : reason ?? "Terminal error",
          alwaysAllow: id !== viewedId, onClick: () => selectTerminal(id),
        });
      }
      if (previous && dot === "ready" && (id !== viewedId || document.hidden || !document.hasFocus())) {
        notify("info", `${terminalLabel(s)} is ready for input`, {
          label: "Open", onClick: () => selectTerminal(id),
        });
      }
    }
    if (changed) setArrivals(next);
  }, [sessions, statuses, arrivals, viewedId, unread, notifyEvent, notify, selectTerminal]);

  const waitingQueue = (sessions ?? []).flatMap(s => {
    const arrival = arrivals.get(s.terminal_id);
    if (s.terminal_id === viewedId || !arrival || (arrival.dot !== "ready" && arrival.dot !== "error")) return [];
    return [{ ...arrival, session: s }];
  }).sort((a, b) => Number(b.dot === "error") - Number(a.dot === "error") || a.readySince - b.readySince);

  const nextId = waitingQueue[0]?.session.terminal_id;
  useEffect(() => {
    if (!nextId) return;
    let swallowAltUp = false;
    function onKeyDown(event: KeyboardEvent) {
      if (event.code !== "BracketRight" || !event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      swallowAltUp = true;
      selectTerminal(nextId);
    }
    function onKeyUp(event: KeyboardEvent) {
      if (swallowAltUp && event.key === "Alt") {
        swallowAltUp = false;
        event.preventDefault();
      }
    }
    window.addEventListener("keydown", onKeyDown, true);
    window.addEventListener("keyup", onKeyUp, true);
    return () => {
      window.removeEventListener("keydown", onKeyDown, true);
      window.removeEventListener("keyup", onKeyUp, true);
    };
  }, [nextId, selectTerminal]);
  return { waitingQueue, arrivals };
}

function NavBadge({ count, description, tone }: { count: number; description: string; tone: "ready" | "error" | "new" }) {
  if (!count) return null;
  return <span className={`nav-badge nav-badge-${tone}`} role="img" aria-label={description} title={description}>{count}</span>;
}

export function App() {
  return <ToastProvider><Dashboard /></ToastProvider>;
}

const SEEN_VERSION = "overtone.seen_version";

// Match the daemon's SemVer ordering, including pre-releases and ignoring build metadata.
function parseVersion(version: string) {
  const match = /^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*))?(?:\+[A-Za-z0-9.-]+)?$/.exec(version.trim());
  if (!match) return;
  return { core: match.slice(1, 4).map(Number), pre: match[4]?.split(".") };
}

type ParsedVersion = NonNullable<ReturnType<typeof parseVersion>>;

function isNewer(current: ParsedVersion, seen: ParsedVersion) {
  for (const [i, value] of current.core.entries()) {
    if (value !== seen.core[i]) return value > seen.core[i];
  }
  if (!current.pre || !seen.pre) return !current.pre && !!seen.pre;
  for (const [i, a] of current.pre.entries()) {
    const b = seen.pre[i];
    if (b === undefined) return true;
    if (a === b) continue;
    const numeric = /^\d+$/;
    if (numeric.test(a) !== numeric.test(b)) return numeric.test(b);
    return numeric.test(a) ? Number(a) > Number(b) : a > b;
  }
  return false;
}

function useUpdatedToast(version: string | undefined, show: () => void) {
  const [pending, setPending] = useState<string>();
  useEffect(() => {
    if (!version) return;
    const current = parseVersion(version);
    if (!current) return;
    try {
      const seen = parseVersion(localStorage.getItem(SEEN_VERSION) ?? "");
      if (!seen) localStorage.setItem(SEEN_VERSION, version);
      else if (isNewer(current, seen)) setPending(version);
    } catch { /* Storage may be unavailable. */ }
  }, [version]);

  const action = useMemo(() => {
    function markSeen() {
      setPending(undefined);
      try {
        if (pending) localStorage.setItem(SEEN_VERSION, pending);
      } catch { /* Keep the dismissal for this session. */ }
    }
    return {
      label: "View release notes",
      onClick: () => { markSeen(); show(); },
      onDismiss: markSeen,
    };
  }, [pending, show]);
  useStatusToast(!!pending && pending === version && `Updated to ${versionLabel(pending)}.`, "info", action);
}

function Dashboard() {
  const theme = useTheme();
  const [route, go] = useRoute();
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [agents, setAgents] = useState<AgentSummary[]>([]);
  const [filters, setFilters] = useState<AgentFilters>(DEFAULT_FILTERS);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const initialUiBuild = useRef<string | null>(null);
  const [updateAvailable, setUpdateAvailable] = useState(false);
  const reloadApp = useCallback(() => window.location.reload(), []);
  const updateAction = useMemo(() => ({ label: "Reload", onClick: reloadApp }), [reloadApp]);
  const releases = useReleaseNotes(overview?.ui_build);
  const details = useMemo(() => ({ label: "Details", onClick: releases.show }), [releases.show]);
  const summary = overview?.updates;
  const updates = releases.data && (!summary || (releases.data.checked_at ?? "") > (summary.checked_at ?? ""))
    ? releases.data : summary;
  const version = overview?.version || updates?.current_version;
  const available = updates?.update_available && updates.latest_version;
  const busy = !!releases.status;
  const install = useMemo(() => ({
    label: "Install & restart",
    onClick: () => { if (available) void releases.upgrade(available); },
  }), [available, releases.upgrade]);
  useUpdatedToast(busy || updateAvailable ? undefined : version, releases.show);
  useStatusToast(!busy && error && `Cannot connect to the Overtone API: ${error}${overview ? " (Showing the last available data)" : ""}`);
  useStatusToast(!busy && updateAvailable && "A new version of Overtone is available.", "info", updateAction);
  useStatusToast(!busy && !updateAvailable && !releases.checking && releases.data?.enabled !== false && !releases.error && !updates?.upgrading && !!available &&
    `Overtone ${versionLabel(available)} is available.`, "info", install);
  useStatusToast(!releases.open && releases.status, "info", releases.timedOut ? updateAction : details);
  useStatusToast(!releases.open && releases.error, "error", details);

  const monitoring = ORCHESTRATION_TABS.some((tab) => tab.id === route.view);
  const primary = monitoring ? "orchestration" : route.view;

  // Once opened, the terminals stay mounted so that their sockets and scrollback survive view switches.
  const terminalsActive = route.view === "terminals";
  const [terminalsOpened, setTerminalsOpened] = useState(terminalsActive);
  if (terminalsActive && !terminalsOpened) setTerminalsOpened(true);
  // Keep the artifact iframe, draft and scroll position across view switches.
  const artifactsActive = route.view === "artifacts";
  const [artifactsOpened, setArtifactsOpened] = useState(artifactsActive);
  if (artifactsActive && !artifactsOpened) setArtifactsOpened(true);

  const selectTerminal = useCallback((id: string | null) => go({ view: "terminals", terminal: id, agent: null }), [go]);
  const notifications = useNotifications(selectTerminal);
  const artifacts = useArtifacts(route, busy, notifications, go);
  const terminals = useTerminals(agents, terminalsActive, route.terminal, notifications.enabled);
  const { readyCount, errorCount } = terminals;
  const { waitingQueue, arrivals } = useWaitingQueue(terminals, notifications.notifyEvent, selectTerminal);
  const next = waitingQueue[0];
  const [drawer, setDrawer] = useState<"projects" | "artifacts" | null>(null);
  const [projectHost, setProjectHost] = useState<HTMLDivElement | null>(null);
  const mobile = useMobileChrome(route, terminals.viewedId, !!drawer);
  useLayoutEffect(() => setDrawer(null), [route, mobile]);
  const closeDrawer = () => setDrawer(null);
  function openProjects() {
    setTerminalsOpened(true);
    setDrawer("projects");
  }
  useStatusToast(!busy && terminals.error && `Could not load terminals: ${terminals.error}`);

  const [modelRevision, setModelRevision] = useState(0);
  const authRequest = useRef(0);
  const loadOverview = useCallback(async (checkAuth: boolean, refresh = false) => {
    const request = checkAuth ? ++authRequest.current : authRequest.current;
    const next = await api.getOverview(checkAuth, refresh);
    if (request !== authRequest.current) return;
    if (next.ui_build) {
      if (initialUiBuild.current === null) initialUiBuild.current = next.ui_build;
      else if (next.ui_build !== initialUiBuild.current) setUpdateAvailable(true);
    }
    setOverview((prev) => mergeOverview(prev, next, checkAuth));
  }, []);

  const refresh = useThrottled(async () => {
    try {
      await Promise.all([
        api.getAgents({ limit: AGENT_LIMIT }).then((list) => setAgents(list.agents)),
        loadOverview(false),
      ]);
      setError("");
    } catch (e) {
      setError(errorText(e));
    }
  }, 1000);

  // The auth check spawns `claude auth status` on the server, so it runs apart from the frequent refreshes.
  const checkAuth = useThrottled(() => loadOverview(true).catch(() => {}), 1000);
  useEffect(() => {
    checkAuth();
    const timer = window.setInterval(checkAuth, AUTH_RECHECK_MS);
    return () => window.clearInterval(timer);
  }, [checkAuth]);

  /** Refreshes the shared state and tells the open view that its own data may be outdated. */
  const refreshAll = useCallback(() => {
    refresh();
    setRevision((r) => r + 1);
  }, [refresh]);
  const structuralChange = useThrottled(refreshAll, 1500);

  /* Latest activity is patched in place, batched so that 20 busy agents do not cause 20 renders. */
  const listeners = useRef(new Set<(e: TelemetryEventItem) => void>());
  const pending = useRef(new Map<string, TelemetryEventItem>());
  const flush = useThrottled(() => {
    const batch = pending.current;
    pending.current = new Map();
    setAgents((list) =>
      list.map((a) => {
        const e = batch.get(a.task_id);
        return e ? { ...a, latest_activity: e.message.slice(0, 200), updated_at: e.created_at } : a;
      })
    );
  }, 250);

  const stream = useEventStream({
    onTelemetry: (e) => {
      listeners.current.forEach((l) => l(e));
      pending.current.set(e.task_id, e);
      flush();
      if (STRUCTURAL.has(e.event_type)) structuralChange();
    },
    onTaskUpdated: (taskId, status) => {
      setAgents((list) => list.map((a) => (a.task_id === taskId ? { ...a, status } : a)));
      structuralChange();
    },
    onModelsUpdated: () => setModelRevision(r => r + 1),
    onOrchestratorUpdated: structuralChange,
    onArtifactUpdated: artifacts.reload,
    onNotification: (n) => {
      const viewed = terminals.sessions?.find(s => s.terminal_id === terminals.viewedId);
      notifications.notify(n, !viewed || !concerns(n, viewed));
      terminals.setUnread((list) => [...list.filter((u) => u.notification_id !== n.notification_id), n].slice(-UNREAD_LIMIT));
    },
    onReconnected: () => {
      setModelRevision(r => r + 1);
      structuralChange();
      artifacts.reload();
    },
  });
  const subscribe = useCallback((listener: (e: TelemetryEventItem) => void) => {
    listeners.current.add(listener);
    return () => {
      listeners.current.delete(listener);
    };
  }, []);

  // SSE drives updates; this poll covers disconnects and anything that emits no event.
  useEffect(() => {
    refresh();
    const onVisible = () => {
      if (notifications.enabled || !document.hidden) refresh();
    };
    const timer = window.setInterval(onVisible, stream === "live" ? POLL_LIVE_MS : POLL_OFFLINE_MS);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [refresh, stream, notifications.enabled]);

  const openAgent = useCallback((id: string) => go({ agent: id }), [go]);
  const closeAgent = useCallback(() => go({ agent: null }), [go]);

  const versionButton = version && (
    <button type="button" className="brand-version mono" aria-haspopup="dialog"
      aria-label={`Overtone ${versionLabel(version)} release notes${available ? ", update available" : ""}`}
      title="Release notes & updates" onClick={() => { closeDrawer(); releases.show(); }}>
      {versionLabel(version)}{available && <i aria-hidden="true" />}
    </button>
  );

  const concurrency = overview && (
    <ConcurrencyMeter agents={overview.agents} onSaved={(result) => {
      // Ignore overview requests started before the change.
      authRequest.current++;
      setOverview(prev => prev && { ...prev, agents: { ...prev.agents, ...result } });
    }} />
  );

  const preferences = (
    <>
      <button type="button" className="btn btn-ghost icon-btn"
        title={theme.title} aria-label={theme.title} onClick={theme.cycle}>
        <Icon name={theme.mode} />
      </button>
      {notifications.supported && (
        <button
          type="button"
          className="btn btn-ghost icon-btn"
          aria-label={notifications.blocked ? "Notifications (blocked)" : "Notifications"}
          aria-pressed={notifications.enabled}
          title={
            notifications.blocked
              ? "Notifications are blocked in Chrome site settings"
              : "Notify me when terminals or artifacts need attention"
          }
          onClick={notifications.toggle}
        >
          <Icon name={notifications.blocked ? "blocked" : "bell"} />
        </button>
      )}
    </>
  );

  return (
    <ActionsProvider onDone={refreshAll}>
      <header className="topbar">
        {mobile && (
          <button type="button" className="btn btn-ghost icon-btn" aria-label="Switch project"
            aria-haspopup="dialog" aria-expanded={drawer === "projects"} onClick={openProjects}>
            <Icon name="menu" />
          </button>
        )}
        <div className="brand-lockup">
          <a className="brand" href="#/terminals">
            <img src="/icon.svg?v=3" alt="" width="22" height="22" />
            Overtone
          </a>
          {!mobile && versionButton}
        </div>
        <nav aria-label="Views">
          {VIEWS.filter(v => !mobile || v.id !== "orchestration").map((v) => (
            <a
              key={v.id}
              href={hashFor({ view: v.id, agent: null, artifact: null, terminal: null })}
              aria-current={primary === v.id ? "page" : undefined}
            >
              <Icon name={v.id} />{v.label}
              {v.id === "terminals" && (
                <NavBadge
                  count={readyCount + errorCount}
                  description={errorCount
                    ? `Errors or limits: ${errorCount} · Done or awaiting input: ${readyCount}`
                    : `Done or awaiting input: ${readyCount}`}
                  tone={errorCount ? "error" : "ready"}
                />
              )}
              {v.id === "artifacts" && <NavBadge count={artifacts.unread} description={`Unread artifacts: ${artifacts.unread}`} tone="new" />}
            </a>
          ))}
        </nav>
        <span className="topbar-end">
          {next && (
            <button type="button" className="btn btn-sm terminal-next"
              title={`Open ${terminalLabel(next.session)} (Alt+])`}
              aria-keyshortcuts="Alt+]" onClick={() => selectTerminal(next.session.terminal_id)}>
              <i aria-hidden="true" className={`term-dot ${next.dot}`} />
              Next ({waitingQueue.length})
            </button>
          )}
          {!mobile && concurrency}
          <span className={`stream stream-${stream}`} role="status" title="/api/stream/events">
            <i />
            {stream === "live" ? "Live" : stream === "connecting" ? "Connecting…" : "Reconnecting…"}
          </span>
          {!mobile && preferences}
        </span>
      </header>
      {mobile && drawer === "projects" && (
        <MobileDrawer title="Switch project" onClose={closeDrawer}>
          <div className="project-host" ref={setProjectHost} />
          <footer>{concurrency}{preferences}{versionButton}</footer>
        </MobileDrawer>
      )}
      {releases.open && version && <ReleaseNotesModal releases={releases} version={version} />}
      <main>
        {terminalsOpened && (
          <ErrorBoundary>
            <Suspense fallback={terminalsActive && <Empty>Loading…</Empty>}>
              <TerminalsView
                projectHost={projectHost}
                narrow={mobile}
                openProjects={openProjects}
                closeProjects={closeDrawer}
                sessions={terminals.sessions}
                availablePresets={terminals.availablePresets}
                updateSessions={terminals.updateSessions}
                statuses={terminals.statuses}
                arrivals={arrivals}
                error={terminals.error}
                reload={terminals.reload}
                artifacts={artifacts}
                active={terminalsActive}
                selected={route.terminal}
                agents={agents}
                onSelect={selectTerminal}
                onView={terminals.onView}
              />
            </Suspense>
          </ErrorBoundary>
        )}
        {artifactsOpened && (
          <ErrorBoundary>
            <ArtifactsView
              mobile={mobile}
              drawerOpen={drawer === "artifacts"}
              openDrawer={() => setDrawer("artifacts")}
              closeDrawer={closeDrawer}
              active={artifactsActive}
              terminals={terminals.sessions}
              revision={artifacts.revision}
              reload={artifacts.reload}
              items={artifacts.items}
              seenIds={artifacts.seenIds}
              onMarkSeen={artifacts.onMarkSeen}
              onArchivedChange={artifacts.updateArchived}
              onSelect={(id) => go({ view: "artifacts", artifact: id, agent: null }, true)}
              clearDeleted={(id, nextId) => {
                artifacts.remove(id);
                if (readRoute().artifact === id) go({ view: "artifacts", artifact: nextId, agent: null }, true);
              }}
              selected={route.artifact}
              hrefFor={(id) => hashFor({ view: "artifacts", agent: null, artifact: id, terminal: null })}
            />
          </ErrorBoundary>
        )}
        {monitoring && <OrchestrationTabs current={route.view} />}
        <ErrorBoundary key={route.view}>
          {terminalsActive || artifactsActive ? null : !overview ? (
            !error && <Empty>Loading…</Empty>
          ) : route.view === "agents" ? (
            <AgentsView
              agents={agents}
              limit={AGENT_LIMIT}
              filters={filters}
              onFilters={setFilters}
              selected={route.agent}
              onOpen={openAgent}
            />
          ) : route.view === "orchestration" ? (
            <OrchestrationView revision={revision} agents={agents} selected={route.agent} onOpen={openAgent} />
          ) : (
            <AnalyticsView overview={overview} revision={revision} modelRevision={modelRevision}
              refreshAuth={() => loadOverview(true, true)} />
          )}
        </ErrorBoundary>
      </main>
      {route.agent && (
        <ErrorBoundary key={route.agent}>
          <AgentDetailDrawer
            taskId={route.agent}
            summary={agents.find((a) => a.task_id === route.agent)}
            agents={agents}
            stream={stream}
            subscribe={subscribe}
            onOpen={openAgent}
            onClose={closeAgent}
          />
        </ErrorBoundary>
      )}
    </ActionsProvider>
  );
}
