import { useStatusToast, useToast } from "./toast";
import { createPortal } from "react-dom";
import { AttachmentsPane } from "./AttachmentsPane";
import { DirectoryPickerModal } from "./DirectoryPickerModal";
import { FileBrowserPane } from "./FileBrowserPane";
import { TranscriptPane } from "./TranscriptPane";
import { ArtifactDetail } from "./ArtifactsView";
import { Select } from "./Select";
import { useTerminalOrder } from "./terminalOrder";
import { UNCATEGORIZED } from "./useOrder";
import { SplitHandle } from "./SplitHandle";
import { BrandLogo } from "./BrandLogo";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type RefObject, type DragEvent, type FormEvent, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { api, ApiError } from "../api";
import type { AgentSummary, ArtifactSummary, TerminalPreset, TerminalsResponse, TerminalSession } from "../types";
import { CopyButton, Empty, errorText, Icon, readPreference, savePreference, SidebarToggle, useSidebar } from "./shared";
import { DOTS, trimSlash, type Dot, type TerminalStatus } from "./terminalStatus";
import { TerminalPane, type TerminalHandle } from "./TerminalPane";
import { delivery, shellPrompt, type ShellOutput } from "./shellWriteback";

const PRESETS: TerminalPreset[] = ["agy", "claude", "codex", "shell"];
const PRESET_LABELS = { agy: "Antigravity", claude: "Claude", codex: "Codex", shell: "Shell" };

function launchError(error: unknown, preset: TerminalPreset, binary?: string) {
  const message = errorText(error);
  const prefix = message.match(/^(?:HTTP \d{3}:\s*)?([A-Z][A-Z0-9_]*):\s*/);
  const detail = message.slice(prefix?.[0].length ?? 0);
  if (prefix?.[1] === "TERMINAL_COMMAND_NOT_FOUND" ||
      (error instanceof ApiError && error.code === "TERMINAL_COMMAND_NOT_FOUND")) {
    const command = detail.match(/^['"`]([^'"`]+)['"`]/)?.[1];
    const label = preset === "shell" ? "Shell" : `${PRESET_LABELS[preset]} CLI`;
    return `${label} (${binary || command || preset}) is not installed on this host.`;
  }
  if (prefix) return detail || "Could not create terminal.";
  return `Could not create terminal: ${message}`;
}

type RowLabel = { title: string; subtitle?: string; hideBranch?: boolean; hidePreset?: boolean };

function rowLabels(rows: { session: TerminalSession }[], projectLabel: string): RowLabel[] {
  const branches = new Set(rows.map(({ session }) => session.branch).filter(Boolean));
  const titles = rows.map(({ session: s }) => {
    if (s.title !== s.project_name && s.title !== projectLabel) return s.title;
    return s.conversation_title?.trim();
  });
  const branchCounts = new Map<string, number>();
  rows.forEach(({ session: s }, i) => {
    if (!titles[i] && s.branch) branchCounts.set(s.branch, (branchCounts.get(s.branch) ?? 0) + 1);
  });

  const byPreset = new Map<TerminalPreset, { session: TerminalSession; label: RowLabel }[]>();
  const labels = rows.map(({ session: s }, i) => {
    const title = titles[i];
    if (rows.length === 1) return { title: s.title, subtitle: title !== s.title ? title : undefined };
    if (title) return { title };
    if (s.branch && branches.size > 1 && branchCounts.get(s.branch) === 1) {
      return { title: `@${s.branch}`, hideBranch: true };
    }
    const label = { title: PRESET_LABELS[s.preset], hidePreset: true };
    const peers = byPreset.get(s.preset) ?? [];
    peers.push({ session: s, label });
    byPreset.set(s.preset, peers);
    return label;
  });
  for (const peers of byPreset.values()) {
    if (peers.length < 2) continue;
    // Keep fallback numbers attached to the same sessions as status changes reorder rows.
    peers.sort(({ session: a }, { session: b }) =>
      Date.parse(b.created_at) - Date.parse(a.created_at) || a.terminal_id.localeCompare(b.terminal_id));
    peers.forEach(({ label }, i) => { label.title += ` #${i + 1}`; });
  }
  return labels;
}

const PRESET_KEY = "overtone.terminal.preset";
const CWD_KEY = "overtone.terminal.cwd";
const PATH_CHIP_LIMIT = 12;
/** Route id of the launcher; real ids start with "term-". */
const NEW = "new";

function StatusDot({ dot }: { dot: Dot }) {
  return <i className={`term-dot ${dot}`} role="img" aria-label={DOTS[dot]} title={DOTS[dot]} />;
}

/** The last path segment, or the last two when another path ends the same way. */
function shortPath(path: string, all: string[]): string {
  const tail = (p: string, n: number) => trimSlash(p).split("/").slice(-n).join("/") || p;
  return tail(path, all.some((p) => p !== path && tail(p, 1) === tail(path, 1)) ? 2 : 1);
}

/** A title that turns into a text field while being renamed. */
function RenameInput({ initial, onDone }: {
  initial: string;
  onDone: (title: string | null) => void;
}) {
  const [draft, setDraft] = useState(initial);
  const save = () => onDone(draft === initial ? null : draft);
  const cancel = () => onDone(null);
  const handleKey = (e: ReactKeyboardEvent) => {
    // Enter and Escape also confirm or cancel an IME conversion.
    if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
    if (e.key === "Escape") {
      e.preventDefault();
      cancel();
    } else if (e.key === "Enter" && e.target instanceof HTMLInputElement) {
      e.preventDefault();
      save();
    }
  };
  return (
    <input
      type="text"
      className="term-rename"
      draggable={false}
      aria-label="Title"
      autoFocus
      maxLength={200}
      value={draft}
      onFocus={(e) => e.target.select()}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={save}
      onKeyDown={handleKey}
    />
  );
}

/** Paths are typed as-is unless a shell would split or expand them. */
function quotePath(path: string): string {
  return /[\s'"\\$`&|;<>()*?[\]{}!#]/.test(path) ? `'${path.replace(/'/g, `'\\''`)}'` : path;
}

const hasFiles = (data: DataTransfer | null) => Boolean(data?.types.includes("Files"));

type Panel = "none" | "artifact" | "reader" | "attachments" | "files" | "shell";
const DOCK_KEY = "overtone.terminal.dockedShells";

function ShellSendBar({ output, sending, onSend, onCancel }: {
  output: ShellOutput;
  sending: boolean;
  onSend: (text: string) => Promise<void>;
  onCancel: () => void;
}) {
  const screen = useMemo(() => delivery(output.screen), [output.screen]);
  const all = useMemo(() => delivery(output.all), [output.all]);
  return (
    <div className="shell-send" role="region" aria-label="Choose shell output to send" onKeyDown={(e) => {
      if (e.key === "Escape" && !e.nativeEvent.isComposing && !sending) onCancel();
    }}>
      <span className="shell-send-label">{sending ? "Sending…" : "Send:"}</span>
      <button type="button" className="btn btn-sm btn-primary" autoFocus disabled={sending || !output.screen}
        title="Send only what is currently visible in the Shell viewport"
        onClick={() => void onSend(output.screen)}>
        Visible screen <small>({screen.count}{screen.inline ? "" : " · .log"})</small>
      </button>
      <button type="button" className="btn btn-sm" disabled={sending || !output.all}
        title="Send the entire Shell scrollback history"
        onClick={() => void onSend(output.all)}>
        Full scrollback <small>({all.count}{all.inline ? "" : " · .log"})</small>
      </button>
      <button type="button" className="btn btn-sm btn-ghost" disabled={sending} onClick={onCancel}>Cancel</button>
    </div>
  );
}

function readDocks(): Record<string, string> {
  try {
    const saved = JSON.parse(readPreference(DOCK_KEY) ?? "{}");
    return saved && typeof saved === "object" && !Array.isArray(saved) ? saved : {};
  } catch {
    return {};
  }
}

// Keep the same xterm, socket and scrollback even when a shell moves between stages.
function PaneHost({ stage, children }: { stage: RefObject<HTMLDivElement | null>; children: ReactNode }) {
  const [host] = useState(() => document.createElement("div"));
  useLayoutEffect(() => {
    stage.current?.append(host);
    return () => host.remove();
  }, [stage, host]);
  return createPortal(children, host);
}

const PANEL_KEY = "overtone.terminal.artifacts.open";
const narrowScreen = window.matchMedia("(max-width: 760px)");
const artifactHref = (id: string) => `#/artifacts/${encodeURIComponent(id)}`;

type ArtifactState = {
  items: ArtifactSummary[] | null;
  seenIds: ReadonlySet<string> | null;
  revision: number;
  reload: () => void;
  onMarkSeen: (id: string) => void;
  remove: (id: string) => void;
  updateArchived: (artifact: ArtifactSummary) => void;
};

function linkedArtifacts(session: TerminalSession, artifacts: ArtifactSummary[], seenIds: ReadonlySet<string> | null) {
  const linked = artifacts.filter((a) =>
    a.terminal_id ? a.terminal_id === session.terminal_id : a.project_name && a.project_name === session.project_name
  );
  if (!linked.length) return null;
  const attention = linked.filter((a) => a.status === "pending" || !seenIds?.has(a.artifact_id));
  return { linked, target: attention[0] ?? linked[0], count: attention.length };
}

type LinkedArtifacts = NonNullable<ReturnType<typeof linkedArtifacts>>;

function TerminalArtifacts({ link, pinned, artifacts, sessions, active, onClose }: {
  link: LinkedArtifacts | null;
  pinned?: { artifactId: string; seq: number } | null;
  artifacts: ArtifactState;
  sessions: TerminalSession[] | null;
  active: boolean;
  onClose: () => void;
}) {
  // Pin the selection so marking it seen or answering never advances to another form.
  const [selected, setSelected] = useState(pinned?.artifactId ?? link?.target.artifact_id ?? "");
  useEffect(() => {
    if (pinned?.artifactId) setSelected(pinned.artifactId);
  }, [pinned]);
  const linked = link?.linked ?? [];
  const validSelected = selected && (selected === pinned?.artifactId || linked.some((a) => a.artifact_id === selected));
  const id = validSelected ? selected : (pinned?.artifactId ?? link?.target.artifact_id ?? "");
  if (id && id !== selected) setSelected(id);
  const { seenIds, onMarkSeen } = artifacts;
  useEffect(() => {
    if (active && id && seenIds && !seenIds.has(id)) onMarkSeen(id);
  }, [active, id, seenIds, onMarkSeen]);
  if (!id) return null;

  return (
    <ArtifactDetail
      key={id}
      active={active}
      id={id}
      terminals={sessions}
      revision={artifacts.revision}
      onChanged={artifacts.reload}
      onArchivedChange={artifacts.updateArchived}
      onDeleted={() => {
        artifacts.remove(id);
        artifacts.reload();
      }}
      openHref={artifactHref(id)}
      onClosePanel={onClose}
      headerStart={linked.length > 1 && (
        <Select
          label="Switch artifact"
          triggerIcon={<Icon name="list" />}
          value={id}
          onChange={setSelected}
          options={linked.map((a) => ({
            value: a.artifact_id,
            label: `${a.status === "pending" ? "Pending · " : !seenIds?.has(a.artifact_id) ? "Unread · " : ""}${a.title}`,
          }))}
        />
      )}
    />
  );
}

function ArtifactToggle({ link, narrow, open, toggle }: {
  link: LinkedArtifacts;
  narrow: boolean;
  open: boolean;
  toggle: () => void;
}) {
  const label = link.count ? `Pending or unread artifacts: ${link.count}` : "Artifact";
  const action = narrow ? "Open in Artifacts" : open ? "Close" : "Open";
  const title = `${label} · ${action}`;
  const content = (
    <>
      <Icon name="artifacts" />
      <span>Artifact</span>
      {link.count > 0 && <b>{link.count}</b>}
    </>
  );
  const props = { className: "btn btn-sm artifact-jump", title, "aria-label": title };
  return narrow ? (
    <a {...props} href={artifactHref(link.target.artifact_id)}>{content}</a>
  ) : (
    <button {...props} type="button" aria-expanded={open} onClick={toggle}>{content}</button>
  );
}

export function TerminalsView({
  narrow, projectHost, openProjects, closeProjects,
  sessions,
  availablePresets,
  updateSessions,
  statuses,
  arrivals,
  error,
  reload,
  artifacts,
  active,
  selected,
  agents,
  onSelect,
  onView,
}: {
  narrow: boolean;
  projectHost: HTMLDivElement | null;
  openProjects: () => void;
  closeProjects: () => void;
  sessions: TerminalSession[] | null;
  availablePresets?: TerminalsResponse["available_presets"];
  updateSessions: (update: (list: TerminalSession[] | null) => TerminalSession[] | null) => void;
  statuses: ReadonlyMap<string, TerminalStatus>;
  arrivals: ReadonlyMap<string, { readySince: number }>;
  error: string;
  reload: () => void;
  artifacts: ArtifactState;
  active: boolean;
  selected: string | null;
  agents: AgentSummary[];
  onSelect: (id: string | null) => void;
  onView: (id: string | null) => void;
}) {
  const desktopSidebar = useSidebar("terminals");
  const [preferredPreset, setPreset] = useState<TerminalPreset>(() => {
    const saved = readPreference(PRESET_KEY) as TerminalPreset | null;
    return saved && PRESETS.includes(saved) ? saved : "agy";
  });
  const preset = availablePresets?.[preferredPreset]?.installed === false
    ? PRESETS.find(p => availablePresets[p]?.installed === true)
    : preferredPreset;
  const [browsing, setBrowsing] = useState(false);
  const [cwd, setCwd] = useState(() => readPreference(CWD_KEY) ?? "");
  const [creating, setCreating] = useState(false);
  const [title, setTitle] = useState("");
  // The resolved directory that the launcher offers to create.
  const [missingCwd, setMissingCwd] = useState<string | null>(null);
  // Bumped whenever the offer is dismissed, so that a late reply cannot bring up a stale one.
  const launchSeq = useRef(0);
  const dismissMissingCwd = useCallback(() => {
    launchSeq.current += 1;
    setMissingCwd(null);
  }, []);
  const [editingHeader, setEditingHeader] = useState<string | null>(null);
  const [statusHost, setStatusHost] = useState<HTMLDivElement | null>(null);
  const [shellStatusHost, setShellStatusHost] = useState<HTMLDivElement | null>(null);
  const mainStage = useRef<HTMLDivElement>(null);
  const shellStage = useRef<HTMLDivElement>(null);
  const [dockedShells, setDockedShells] = useState(readDocks);
  const [lastSelected, setLastSelected] = useState<string | null>(null);
  const [opened, setOpened] = useState<ReadonlySet<string>>(new Set());
  const [dragging, setDragging] = useState<string | null>(null);
  const [uploading, setUploading] = useState(0);
  useStatusToast(uploading > 0 && "Uploading files…", "info");
  const toast = useToast();
  const handles = useRef(new Map<string, TerminalHandle>());
  const fresh = useRef(new Set<string>()).current;
  const main = useRef<HTMLDivElement>(null);
  const [uploadRevision, setUploadRevision] = useState(0);
  const [uploadCounts, setUploadCounts] = useState<Record<string, number>>({});
  const [pinnedFile, setPinnedFile] = useState<{ terminalId: string; path: string; seq: number } | null>(null);
  const [pinnedArtifact, setPinnedArtifact] = useState<{ terminalId: string; artifactId: string; seq: number } | null>(null);
  const [panel, setPanel] = useState<Panel>(() => {
    const saved = readPreference(PANEL_KEY);
    if (saved === "false" || saved === "none") return "none";
    return saved === "reader" || saved === "attachments" || saved === "files" || saved === "shell" ? saved : "artifact";
  });
  const changePanel = useCallback((next: Panel) => {
    if (next !== "files") setPinnedFile(null);
    setPanel(next);
    savePreference(PANEL_KEY, next);
  }, []);
  const sidebar = narrow ? { collapsed: !projectHost, toggle: openProjects } : desktopSidebar;
  const newestArtifacts = useMemo(
    () => (artifacts.items ?? []).filter(a => !a.archived_at)
      .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at)),
    [artifacts.items]
  );
  const byId = useMemo(() => new Map(sessions?.map(s => [s.terminal_id, s])), [sessions]);
  const docks = useMemo(() => {
    if (!sessions) return dockedShells;
    const valid: Record<string, string> = Object.create(null);
    const children = new Set<string>();
    for (const [parent, child] of Object.entries(dockedShells)) {
      if (!byId.has(parent) || byId.get(child)?.preset !== "shell" || children.has(child)) continue;
      // Ignore cycles in stale or edited preferences so every group has a visible root.
      let root = child;
      while (valid[root]) root = valid[root];
      if (root === parent) continue;
      valid[parent] = child;
      children.add(child);
    }
    return children.size === Object.keys(dockedShells).length ? dockedShells : valid;
  }, [sessions, byId, dockedShells]);
  useEffect(() => {
    if (docks !== dockedShells) setDockedShells(docks);
  }, [docks, dockedShells]);
  useEffect(() => savePreference(DOCK_KEY, JSON.stringify(docks)), [docks]);

  const dockIds = useMemo(() => new Set(Object.values(docks)), [docks]);
  const newestFirst = useMemo(
    () => (sessions ?? []).filter(s => s.terminal_id === selected || !dockIds.has(s.terminal_id))
      .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at)),
    [sessions, selected, dockIds]
  );
  const current = !sessions
    ? selected
    : sessions.length === 0
      ? NEW
      : (selected ??
        (lastSelected === NEW || newestFirst.some((s) => s.terminal_id === lastSelected)
          ? lastSelected
          : newestFirst[0].terminal_id));
  const launching = current === NEW && sessions !== null;
  const currentSession = current ? byId.get(current) : undefined;
  const shellSession = current ? byId.get(docks[current]) : undefined;
  const shellId = shellSession?.terminal_id;
  const shellOpen = panel === "shell" && Boolean(shellSession);
  const canSend = currentSession?.status === "running" && currentSession.preset !== "shell";
  const [snapshot, setSnapshot] = useState<ShellOutput | null>(null);
  const [sendingShell, setSendingShell] = useState(false);
  const shellSendSeq = useRef(0);
  useLayoutEffect(() => {
    shellSendSeq.current += 1;
    setSnapshot(null);
  }, [active, current, shellId, shellOpen, canSend]);
  const currentLink = currentSession && linkedArtifacts(currentSession, newestArtifacts, artifacts.seenIds);
  const currentPinned = current && pinnedArtifact?.terminalId === current ? pinnedArtifact : null;
  const openFileInPane = useCallback((path: string) => {
    if (!current) return;
    setPinnedFile(prev => ({ terminalId: current, path, seq: (prev?.seq ?? 0) + 1 }));
    changePanel("files");
  }, [current, changePanel]);
  const openArtifactInPane = useCallback((artifactId: string) => {
    if (!current) return;
    setPinnedArtifact((prev) => ({ terminalId: current, artifactId, seq: (prev?.seq ?? 0) + 1 }));
    changePanel("artifact");
    artifacts.reload();
  }, [current, changePanel, artifacts.reload]);
  const readerOpen = panel === "reader" && Boolean(currentSession);
  const attachmentsOpen = panel === "attachments" && Boolean(currentSession);
  const filesOpen = panel === "files" && Boolean(currentSession);
  const artifactOpen = panel === "artifact" && Boolean(currentPinned || (!narrow && currentLink));
  const showPanel = filesOpen || shellOpen || readerOpen || attachmentsOpen || artifactOpen;
  const panelName = filesOpen ? "Files" : shellOpen ? "Shell" : attachmentsOpen ? "Attachments" : readerOpen ? "Reader" : "Artifact";

  useEffect(() => {
    if (panel === "shell" && current && dockedShells[current] && !docks[current]) changePanel("none");
  }, [panel, current, dockedShells, docks]);

  useEffect(() => {
    setEditingHeader(null);
  }, [active, current]);

  // Report the actual pane, including the default selection on #/terminals.
  const viewedId = active ? currentSession?.terminal_id ?? null : null;
  useLayoutEffect(() => {
    onView(viewedId);
    return () => onView(null);
  }, [viewedId, onView]);

  // A pane is created the first time its session is shown, and then kept.
  if (active && currentSession) {
    const visible = [currentSession.terminal_id];
    if (shellOpen && shellId) visible.push(shellId);
    if (visible.some(id => !opened.has(id))) setOpened(new Set([...opened, ...visible]));
  }
  if (current && current !== lastSelected) setLastSelected(current);

  const cwdOptions = useMemo(
    () => [...new Set([...newestFirst.map((s) => s.cwd), ...agents.map((a) => a.repo_path)].filter(Boolean))],
    [agents, newestFirst]
  );

  useEffect(() => {
    if (!active || !launching) {
      dismissMissingCwd();
      setBrowsing(false);
    }
  }, [active, launching, dismissMissingCwd]);

  useEffect(() => {
    if (missingCwd === null || creating || browsing) return;
    const onKey = (e: KeyboardEvent) => {
      // Escape also cancels an IME conversion.
      if (e.key === "Escape" && !e.isComposing) dismissMissingCwd();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [missingCwd, creating, browsing, dismissMissingCwd]);

  const spawnTerminal = async (
    nextPreset: TerminalPreset,
    nextCwd?: string,
    nextTitle?: string,
    { dockParent, createCwd, onMissingCwd }: {
      dockParent?: string;
      createCwd?: boolean;
      /** Returns whether it took over the error. */
      onMissingCwd?: (path: string) => boolean;
    } = {},
  ) => {
    setCreating(true);
    // Start the TUI close to its final size; the pane sends the exact size once attached.
    const width = main.current?.clientWidth ?? 0;
    const height = main.current?.clientHeight ?? 0;
    const size =
      width > 100 && height > 100
        ? { cols: Math.floor((width - 24) / 7.8), rows: Math.floor((height - 84) / 17) }
        : {};
    try {
      const session = await api.createTerminal({
        preset: nextPreset,
        cwd: nextCwd?.trim() || undefined,
        title: nextTitle?.trim() || undefined,
        create_cwd: createCwd,
        ...size,
      });
      toast("info", `Created “${session.title}”.`);
      fresh.add(session.terminal_id);
      updateSessions((list) => [...(list ?? []).filter((s) => s.terminal_id !== session.terminal_id), session]);
      if (dockParent) {
        setDockedShells(prev => ({ ...prev, [dockParent]: session.terminal_id }));
        changePanel("shell");
      } else {
        onSelect(session.terminal_id);
      }
      return true;
    } catch (e) {
      const path = e instanceof ApiError && e.code === "CWD_NOT_FOUND" ? e.payload.cwd : undefined;
      if (typeof path === "string" && onMissingCwd?.(path)) return false;
      toast("error", launchError(e, nextPreset, availablePresets?.[nextPreset]?.binary));
      return false;
    } finally {
      setCreating(false);
    }
  };

  function spinOut() {
    if (!current || !shellId) return;
    const next = { ...docks };
    delete next[current];
    setDockedShells(next);
    changePanel("none");
    onSelect(shellId);
  }

  const create = async (event: FormEvent) => {
    event.preventDefault();
    if (!preset) return;
    savePreference(PRESET_KEY, preset);
    savePreference(CWD_KEY, cwd);
    dismissMissingCwd();
    const seq = launchSeq.current;
    const onMissingCwd = (path: string) => {
      if (seq !== launchSeq.current) return false;
      setMissingCwd(path);
      return true;
    };
    if (await spawnTerminal(preset, cwd, title, { onMissingCwd })) setTitle("");
  };

  const createDirectory = async (path: string) => {
    if (!preset) return;
    savePreference(PRESET_KEY, preset);
    const launched = await spawnTerminal(preset, path, title, { createCwd: true });
    dismissMissingCwd();
    if (launched) setTitle("");
  };

  const changeCwd = (next: string) => {
    setCwd(next);
    dismissMissingCwd();
  };

  const close = async (session: TerminalSession) => {
    if (session.status === "running" && !window.confirm(`Stop and close “${session.title}”?`)) return;
    try {
      await api.deleteTerminal(session.terminal_id);
      toast("info", `Closed “${session.title}”.`);
      updateSessions((list) => list?.filter((s) => s.terminal_id !== session.terminal_id) ?? null);
      if (session.terminal_id === current) onSelect(null);
    } catch (e) {
      toast("error", `Could not close terminal: ${errorText(e)}`);
    }
    reload();
  };

  const rename = async (session: TerminalSession, next: string | null) => {
    if (next === null) return;
    try {
      const updated = await api.renameTerminal(session.terminal_id, next);
      toast("info", `Renamed terminal to “${updated.title}”.`);
      updateSessions((list) => list?.map((s) => (s.terminal_id === updated.terminal_id ? updated : s)) ?? null);
    } catch (e) {
      toast("error", `Could not rename terminal: ${errorText(e)}`);
    }
  };

  const refreshUploads = useCallback(() => setUploadRevision((n) => n + 1), []);

  useEffect(() => {
    if (!active) return;
    let stale = false;
    api.getTerminalUploads().then(({ uploads }) => {
      if (stale) return;
      const counts: Record<string, number> = {};
      for (const item of uploads) {
        if (item.terminal_id) counts[item.terminal_id] = (counts[item.terminal_id] ?? 0) + 1;
      }
      setUploadCounts(counts);
    }).catch(() => {});
    return () => { stale = true; };
  }, [active, uploadRevision, current]);

  const uploadFiles = useCallback(async (files: File[], ownerId?: string | null) => {
    const scopeId = ownerId ?? current;
    const owner = scopeId ? sessions?.find((s) => s.terminal_id === scopeId) : undefined;
    const meta = owner ? {
      terminalId: owner.terminal_id,
      projectName: owner.project_name || undefined,
      terminalTitle: owner.conversation_title || owner.title || undefined,
    } : undefined;
    const paths: string[] = [];
    const failures: string[] = [];
    // Upload one at a time to preserve order and stream directly to disk without a size cap.
    for (const file of files) {
      try {
        const result = await api.uploadTerminalFile(file, meta);
        paths.push(result.local_path);
        refreshUploads();
      } catch (e) {
        failures.push(`${file.name || "clipboard"}: ${errorText(e)}`);
      }
    }
    return { paths, failures };
  }, [current, sessions, refreshUploads]);

  const sendShellOutput = async (text: string) => {
    if (!current || !canSend || sendingShell) return;
    if (!text) return toast("info", "No shell output to send.");
    const agent = handles.current.get(current);
    if (!agent) return toast("error", "Agent disconnected. Could not submit shell output.");
    const seq = shellSendSeq.current;
    const { inline, count } = delivery(text);
    setSendingShell(true);
    try {
      let path: string | undefined;
      if (!inline) {
        const timestamp = new Date().toISOString().replace(/[:.]/g, "-");
        const file = new File([text], `shell-output-${timestamp}.log`, { type: "text/plain" });
        const { paths, failures } = await uploadFiles([file], current);
        if (!paths[0]) throw new Error(failures[0] || "Shell output upload failed.");
        path = paths[0];
      }
      if (seq !== shellSendSeq.current) {
        if (path) toast("info", "Shell log saved to Attachments. Send canceled.");
        return;
      }
      if (!await agent.submit(shellPrompt(text, "", path))) {
        toast("error", "Agent disconnected. Could not submit shell output.");
        return;
      }
      toast("info", `Sent shell ${inline ? "output" : "log"} to agent · ${count}`);
      if (seq !== shellSendSeq.current) return;
      setSnapshot(null);
      if (narrowScreen.matches) changePanel("none");
      agent.focus();
    } catch (error) {
      toast("error", errorText(error));
    } finally {
      setSendingShell(false);
    }
  };

  const insertPaths = useCallback((terminalId: string, paths: string[]) => {
    const handle = handles.current.get(terminalId);
    if (!handle?.paste(paths.map((path) => quotePath(path) + " ").join(""))) return false;
    // An upload may finish after focus has moved to the other terminal.
    if (!document.activeElement?.closest(".term-screen")) handle.focus();
    return true;
  }, []);

  const attach = useCallback(async (files: File[], terminalId: string | null) => {
    if (!files.length) return;
    if (!terminalId || !handles.current.has(terminalId)) {
      toast("error", "Select a terminal to attach files.");
      return;
    }
    setUploading((n) => n + 1);
    const ownerId = terminalId === shellId ? current : terminalId;
    const { paths, failures } = await uploadFiles(files, ownerId);
    setUploading((n) => n - 1);
    if (paths.length && !insertPaths(terminalId, paths)) {
      failures.push(`Terminal disconnected. Could not paste: ${paths.join(" ")}`);
    }
    if (failures.length) toast("error", failures.join(" / "));
    else toast("info", `Pasted ${paths.length} ${paths.length === 1 ? "path" : "paths"}`);
  }, [insertPaths, uploadFiles, toast, current, shellId]);

  useEffect(() => {
    if (!active || launching) return;
    // Capture phase: runs before xterm.js's own paste handler.
    const onPaste = (e: ClipboardEvent) => {
      const target = e.target instanceof Element ? e.target : null;
      const inShell = target?.closest(".shell-panel .term-stage");
      if (target?.closest(".artifact-main") && !inShell) return;
      if (target?.closest("input, textarea, select") && !target.closest(".term-screen")) return;
      const data = e.clipboardData;
      if (!data?.files.length) return;
      // Office apps add a rendered picture to copied text; the user means the text there.
      if (data.getData("text/plain") && data.getData("text/html").includes("urn:schemas-microsoft-com:office")) return;
      e.preventDefault();
      e.stopPropagation();
      attach([...data.files], inShell ? shellId ?? null : current);
    };
    // A file dropped outside the terminal must not navigate the PWA away.
    const block = (e: globalThis.DragEvent) => {
      if (hasFiles(e.dataTransfer)) e.preventDefault();
    };
    window.addEventListener("paste", onPaste, true);
    window.addEventListener("dragover", block);
    window.addEventListener("drop", block);
    return () => {
      window.removeEventListener("paste", onPaste, true);
      window.removeEventListener("dragover", block);
      window.removeEventListener("drop", block);
      setDragging(null);
    };
  }, [active, launching, current, shellId, attach]);

  // Portal events bubble through the React tree, so route drops at the shared split.
  const dragTarget = (target: EventTarget | null) => {
    if (!(target instanceof Node)) return null;
    if (mainStage.current?.contains(target)) return current;
    return shellStage.current?.contains(target) ? shellId ?? null : null;
  };
  const onDragOver = (e: DragEvent) => {
    const id = dragTarget(e.target);
    if (!id || !hasFiles(e.dataTransfer)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
    setDragging(id);
  };
  const dropHint = <div className="term-drop">Drop files here to attach</div>;

  const onHandle = useCallback((id: string, handle: TerminalHandle | null) => {
    if (handle) handles.current.set(id, handle);
    else handles.current.delete(id);
  }, []);

  // Moving an already visible pane does not trigger TerminalPane's reveal effect.
  useEffect(() => {
    if (active && current && !showPanel) handles.current.get(current)?.focus();
  }, [active, current, showPanel]);

  const onExit = useCallback((id: string, exitCode: number | null) => {
    updateSessions(
      (list) => list?.map((s) => (s.terminal_id === id ? { ...s, status: "exited", exit_code: exitCode } : s)) ?? null
    );
  }, [updateSessions]);

  const rows = newestFirst.map((session) => ({
    session,
    ...statuses.get(session.terminal_id)!,
    readySince: arrivals.get(session.terminal_id)?.readySince ?? 0,
  }));
  const { groups, bind, pin, toggle } = useTerminalOrder(sessions === null ? null : rows);
  const currentRow = rows.find((r) => r.session.terminal_id === current);

  function choose(id: string) {
    if (narrow) {
      closeProjects();
      changePanel("none");
    }
    onSelect(id);
    handles.current.get(id)?.focus();
  }

  function renderRow(row: (typeof rows)[number], scope: string | null, id: string, label: RowLabel, pinButton?: ReactNode) {
    const { session: s, dot, subagents } = row;
    const { source, zone } = bind(scope, id);
    return (
      <li key={id} className={s.terminal_id === current ? "term-item on" : "term-item"}
        {...zone} {...source}>
        <div className="term-item-row">
          <StatusDot dot={dot} />
          <button
            type="button"
            className="term-item-main"
            title={`${s.cwd} · pid ${s.pid} · ${s.status}`}
            aria-current={s.terminal_id === current || undefined}
            onClick={() => choose(s.terminal_id)}
          >
            <span className="term-item-title">
              <BrandLogo name={s.preset} />
              <span title={label.title}>{label.title}</span>
            </span>
            {label.subtitle && <span className="term-item-subtitle" title={label.subtitle}>{label.subtitle}</span>}
            <span className="term-item-meta">
              {!label.hideBranch && s.branch && <span className="term-branch" title={s.branch}>@{s.branch}</span>}
              {!label.hidePreset && <span className="term-badge">{s.preset}</span>}
              {subagents > 0 && <span className="term-subagents">{subagents} {subagents === 1 ? "subagent" : "subagents"}</span>}
            </span>
          </button>
          {pinButton}
        </div>
      </li>
    );
  }

  const projectList = (
    <aside className="term-side">
      <button
        type="button"
        className={launching ? "term-item term-add on" : "term-item term-add"}
        aria-current={launching || undefined}
        onClick={() => {
          if (currentSession?.cwd) changeCwd(currentSession.cwd);
          choose(NEW);
        }}
      >
        + Add new
      </button>
      <ul className="term-list">
        {groups.map(({ name, pinned, rows, collapsed }) => {
          const projectLabel = name === UNCATEGORIZED ? "Uncategorized" : name;
          const action = `${pinned ? "Unpin" : "Pin"} project ${projectLabel}`;
          const pinButton = (
            <button type="button" className="term-pin" draggable={false} aria-pressed={pinned} aria-label={action}
              title={action} onClick={() => pin(name, rows)}>
              <Icon name="pin" />
            </button>
          );
          const labels = rowLabels(rows, projectLabel);
          if (rows.length === 1) {
            const label = labels[0];
            if (narrow && label.title !== projectLabel) label.subtitle = projectLabel;
            return renderRow(rows[0], null, name, label, pinButton);
          }
          const group = bind(null, name);
          const status = (Object.keys(DOTS) as Dot[]).find(dot => rows.some(row => row.dot === dot))!;
          return (
            <li key={name} {...group.zone}>
              <div className="term-project-heading">
                <button type="button" className="project-heading" {...group.source}
                  aria-expanded={!collapsed} onClick={() => toggle(name)}>
                  {pinned && <span className="project-grip" aria-hidden="true" />}
                  <span className="project-name" title={projectLabel}>{projectLabel}</span>
                  {collapsed && <StatusDot dot={status} />}
                  <span className="project-count">{rows.length}</span>
                </button>
                {pinButton}
              </div>
              {!collapsed && (
                <ul className="project-rows">
                  {rows.map((row, i) => renderRow(row, name, row.session.terminal_id, labels[i]))}
                </ul>
              )}
            </li>
          );
        })}
      </ul>
    </aside>
  );

  return (
    <section className="terminals" hidden={!active} aria-label="Terminals">
      <div className="term-split" data-collapsed={sidebar.collapsed} data-artifacts={showPanel && !narrow} data-panel-open={showPanel}
        onDragEnter={onDragOver} onDragOver={onDragOver}
        onDragLeave={e => { if (!dragTarget(e.relatedTarget)) setDragging(null); }}
        onDrop={e => {
          setDragging(null);
          const id = dragTarget(e.target);
          if (!id || !hasFiles(e.dataTransfer)) return;
          e.preventDefault();
          attach([...e.dataTransfer.files], id);
        }}>
        {narrow ? projectHost && createPortal(projectList, projectHost) : projectList}
        <SplitHandle label="terminal list" storageKey="overtone.split.terminals" defaultWidth={280} min={200} max={480} />
        <div className="term-main" ref={main}>
          {(!currentSession || !currentRow) && (
            <header className="term-head term-heading">
              <SidebarToggle {...sidebar} label="terminal list" />
              {launching && <h2>New Terminal</h2>}
            </header>
          )}
          {launching && browsing && (
            <DirectoryPickerModal initialPath={cwd.trim()} onClose={() => setBrowsing(false)}
              onSelect={path => { changeCwd(path); setBrowsing(false); }} />
          )}
          {launching && (
            <form className="term-launcher" onSubmit={create}>
              <fieldset>
                <legend>Directory</legend>
                <div className="term-directory">
                  <input
                    type="text"
                    aria-label="Directory"
                    placeholder="Path (defaults to home directory)"
                    list="term-cwd-options"
                    spellCheck={false}
                    value={cwd}
                    onChange={(e) => changeCwd(e.target.value)}
                  />
                  <button type="button" className="btn" disabled={creating} aria-haspopup="dialog"
                    onClick={() => setBrowsing(true)}>
                    <Icon name="folder" /> Browse
                  </button>
                </div>
                <datalist id="term-cwd-options">
                  {cwdOptions.map((path) => (
                    <option key={path} value={path} />
                  ))}
                </datalist>
                {cwdOptions.length > 0 && (
                  <div className="chips">
                    <span className="note">Recent projects</span>
                    {cwdOptions.slice(0, PATH_CHIP_LIMIT).map((path) => (
                      <button
                        key={path}
                        type="button"
                        className={cwd === path ? "chip on" : "chip"}
                        aria-pressed={cwd === path}
                        title={path}
                        onClick={() => changeCwd(path)}
                      >
                        {shortPath(path, cwdOptions)}
                      </button>
                    ))}
                  </div>
                )}
              </fieldset>
              <fieldset>
                <legend>Agent / Shell</legend>
                <div className="term-presets">
                  {PRESETS.map((p) => {
                    const missing = availablePresets?.[p]?.installed === false;
                    return (
                      <button key={p} type="button" aria-pressed={preset === p} disabled={missing}
                        title={missing ? `${availablePresets[p].binary} — Not installed` : undefined}
                        onClick={() => setPreset(p)}>
                        <BrandLogo name={p} />{p}
                        {missing && <small>Not installed</small>}
                      </button>
                    );
                  })}
                </div>
              </fieldset>
              <fieldset>
                <legend>Title (optional)</legend>
                <input
                  type="text"
                  aria-label="Title"
                  placeholder="Defaults to folder name"
                  maxLength={200}
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                />
              </fieldset>
              {missingCwd !== null && (
                <div className="term-mkdir" role="alert">
                  <p>Directory does not exist: <code>{missingCwd}</code></p>
                  <div>
                    <button type="button" className="btn btn-primary" disabled={creating || !preset}
                      onClick={() => createDirectory(missingCwd)}>
                      Create &amp; launch
                    </button>
                    <button type="button" className="btn" disabled={creating} onClick={dismissMissingCwd}>Cancel</button>
                  </div>
                </div>
              )}
              <button type="submit" className="btn btn-primary term-start" disabled={creating || !preset}>
                {creating ? "Starting…" : "Start"}
              </button>
            </form>
          )}
          {currentSession && currentRow && (
            <header className="term-head" key={currentSession.terminal_id}>
              <div className="term-heading">
                <SidebarToggle {...sidebar} label="terminal list" />
                <StatusDot dot={currentRow.dot} />
                <BrandLogo name={currentSession.preset} />
                {editingHeader === currentSession.terminal_id ? (
                  <RenameInput
                    initial={currentSession.title}
                    onDone={(next) => {
                      setEditingHeader(null);
                      rename(currentSession, next);
                    }}
                  />
                ) : (
                  <h2 title={currentSession.title}>{currentSession.title}</h2>
                )}
                {currentSession.branch && (
                  <span className="term-branch" title={currentSession.branch}>@{currentSession.branch}</span>
                )}
                <span className="term-badge">{currentSession.preset}</span>
                {currentRow.reason && (
                  <small className="err">{currentRow.reason}</small>
                )}
                {currentLink && (
                  <ArtifactToggle link={currentLink} narrow={narrow} open={panel === "artifact"}
                    toggle={() => changePanel(panel === "artifact" ? "none" : "artifact")} />
                )}
                <button type="button" className="btn btn-sm reader-jump" aria-expanded={readerOpen}
                  title={readerOpen ? "Close Reader" : "Open Reader"} aria-label="Reader"
                  onClick={() => changePanel(readerOpen ? "none" : "reader")}>
                  <Icon name="reader" />
                  <span>Reader</span>
                </button>
                <button type="button" className="btn btn-sm term-attach" aria-expanded={attachmentsOpen}
                  title={attachmentsOpen ? "Close Attachments" : "Open Attachments"} aria-label="Attachments"
                  onClick={() => changePanel(attachmentsOpen ? "none" : "attachments")}>
                  <Icon name="attach" />
                  <span>Attachments</span>
                  {(uploadCounts[currentSession.terminal_id] ?? 0) > 0 && (
                    <b>{uploadCounts[currentSession.terminal_id]}</b>
                  )}
                </button>
                <button type="button" className="btn btn-sm files-jump" aria-expanded={filesOpen}
                  title={filesOpen ? "Close Files" : "Open Files"} aria-label="Files"
                  onClick={() => changePanel(filesOpen ? "none" : "files")}>
                  <Icon name="folder" />
                  <span>Files</span>
                </button>
                <button
                  type="button"
                  className="btn btn-sm shell-jump"
                  aria-label="Shell"
                  aria-expanded={shellOpen}
                  title={shellOpen ? "Hide shell" : `Open shell in ${currentSession.cwd}`}
                  disabled={creating}
                  onClick={() => shellSession
                    ? changePanel(shellOpen ? "none" : "shell")
                    : spawnTerminal("shell", currentSession.cwd, undefined, { dockParent: currentSession.terminal_id })}
                >
                  <Icon name="shell" />
                  <span>Shell</span>
                </button>
                <button
                  type="button"
                  className="btn btn-ghost icon-btn"
                  popoverTarget="terminal-actions"
                  aria-label="Terminal actions"
                  title="Terminal actions"
                >
                  <Icon name="more" />
                </button>
                {active && (
                  <div id="terminal-actions" popover="auto">
                    <button
                      type="button"
                      className="btn btn-ghost"
                      popoverTarget="terminal-actions"
                      popoverTargetAction="hide"
                      onClick={() => setEditingHeader(currentSession.terminal_id)}
                    >
                      Rename
                    </button>
                    <button
                      type="button"
                      className="btn btn-danger"
                      popoverTarget="terminal-actions"
                      popoverTargetAction="hide"
                      onClick={() => close(currentSession)}
                    >
                      Close
                    </button>
                  </div>
                )}
              </div>
              <div className="term-location">
                <span className="term-cwd mono" title={currentSession.cwd}>{currentSession.cwd}</span>
                <CopyButton text={currentSession.cwd} />
                <div className="term-connection" ref={setStatusHost} />
              </div>
            </header>
          )}
          {/* Hidden rather than removed while launching, so that the panes keep their WebSockets. */}
          <div className="term-stage" ref={mainStage} hidden={launching}>
            {!sessions ? (
              !error && <Empty>Loading…</Empty>
            ) : !currentSession ? (
              <Empty>Terminal not found.</Empty>
            ) : null}
            {dragging && dragging === current && dropHint}
          </div>
        </div>
        {showPanel && !narrow && (
          <SplitHandle label={`${panelName} panel width`}
            storageKey="overtone.split.terminal-artifacts" cssVar="--artifact-width"
            side="right" defaultWidth={420} min={280} minMainWidth={340} />
        )}
        {attachmentsOpen && currentSession && (
          <AttachmentsPane
            terminalId={currentSession.terminal_id}
            revision={uploadRevision}
            onRefresh={refreshUploads}
            onUpload={(files) => uploadFiles(files, currentSession.terminal_id)}
            onInsert={currentSession.status === "running" ? (path) => {
              if (!insertPaths(currentSession.terminal_id, [path])) return false;
              if (narrow) changePanel("none");
              return true;
            } : undefined}
            onClose={() => changePanel("none")} />
        )}
        {filesOpen && currentSession && (
          <FileBrowserPane pinned={pinnedFile?.terminalId === current ? pinnedFile : null}
            key={current} terminalId={currentSession.terminal_id}
            active={active && !projectHost} onClose={() => changePanel("none")} />
        )}
        {readerOpen && currentSession && (
          <TranscriptPane key={current} terminalId={currentSession.terminal_id}
            lastOutputAt={currentSession.last_output_at} active={active && !projectHost}
            onOpenArtifact={openArtifactInPane} onClose={() => changePanel("none")} />
        )}
        {artifactOpen && (
          <TerminalArtifacts
            key={current}
            link={currentLink ?? null}
            pinned={currentPinned}
            artifacts={artifacts}
            sessions={sessions}
            active={active}
            onClose={() => {
              setPinnedArtifact(null);
              changePanel("none");
            }}
          />
        )}
        <div className="artifact-main shell-panel" hidden={!shellOpen}>
          <header className="artifact-head">
            <BrandLogo name="shell" />
            <h2 title={shellSession?.cwd}>Shell</h2>
            <div className="shell-status" ref={setShellStatusHost} />
            <button type="button" className="btn btn-sm" disabled={!canSend || !!snapshot || sendingShell}
              onMouseDown={(e) => e.preventDefault()} onClick={() => {
                const output = shellId && handles.current.get(shellId)?.captureOutput();
                if (!output) return toast("error", "Shell unavailable. Could not capture output.");
                if (output.selection) return void sendShellOutput(output.selection);
                if (!output.screen && !output.all) return toast("info", "No shell output to send.");
                if (output.screen === output.all) return void sendShellOutput(output.screen);
                setSnapshot(output);
              }}>{sendingShell ? "Sending…" : "Send to agent"}</button>
            <button type="button" className="btn btn-ghost icon-btn" title="Spin out to full terminal"
              aria-label="Spin out to full terminal" onClick={spinOut}>
              <Icon name="expand" />
            </button>
            <button type="button" className="btn btn-ghost icon-btn" title="Shell actions"
              aria-label="Shell actions" popoverTarget="shell-actions">
              <Icon name="more" />
            </button>
            {active && shellOpen && shellSession && (
              <div key={shellSession.terminal_id} className="artifact-menu" id="shell-actions" popover="auto">
                <button type="button" className="btn btn-danger" popoverTarget="shell-actions"
                  popoverTargetAction="hide" onClick={() => close(shellSession)}>Close shell</button>
              </div>
            )}
            <button type="button" className="btn btn-ghost icon-btn" title="Hide shell"
              aria-label="Hide shell" onClick={() => changePanel("none")}>
              <Icon name="close" />
            </button>
          </header>
          {snapshot && <ShellSendBar output={snapshot} sending={sendingShell} onSend={sendShellOutput} onCancel={() => {
            shellSendSeq.current += 1;
            setSnapshot(null);
            if (shellId) handles.current.get(shellId)?.focus();
          }} />}
          <div className="term-stage" ref={shellStage}>
            {dragging === shellId && dropHint}
          </div>
        </div>
        {sessions?.filter(s => opened.has(s.terminal_id)).map(s => {
          const id = s.terminal_id;
          const docked = dockIds.has(id) && id !== current;
          const visible = docked ? shellOpen && id === shellId : id === current && !(narrow && showPanel);
          return (
            <PaneHost key={id} stage={docked ? shellStage : mainStage}>
              <TerminalPane session={s} active={active && visible} fresh={fresh}
                statusHost={visible ? (docked ? shellStatusHost : statusHost) : null}
                onHandle={onHandle} onExit={onExit} onOpenArtifact={openArtifactInPane}
                onOpenFile={openFileInPane} onClose={() => close(s)} />
            </PaneHost>
          );
        })}
      </div>
    </section>
  );
}
