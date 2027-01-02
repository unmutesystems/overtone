import {
  Component,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type ErrorInfo,
  type ReactNode,
} from "react";
import { formatElapsed, formatTime } from "../api";
import { STATUS_META, type Glyph } from "./status";

/* ---------- clock ---------- */

let clockNow = Date.now();
let clockTimer: number | undefined;
const clockListeners = new Set<() => void>();

function subscribeClock(listener: () => void) {
  clockListeners.add(listener);
  if (clockTimer === undefined) {
    clockNow = Date.now();
    clockTimer = window.setInterval(() => {
      clockNow = Date.now();
      clockListeners.forEach((l) => l());
    }, 1000);
  }
  return () => {
    clockListeners.delete(listener);
    if (clockListeners.size === 0) {
      window.clearInterval(clockTimer);
      clockTimer = undefined;
    }
  };
}

/** One shared 1 Hz clock, so live timers re-render only the components that show them. */
export function useNow(): number {
  return useSyncExternalStore(subscribeClock, () => clockNow);
}

function LiveElapsed({ start }: { start: string }) {
  useNow();
  return <>{formatElapsed(start, null)}</>;
}

export function Elapsed({ start, end, live }: { start: string | null; end: string | null; live: boolean }) {
  if (start && live) return <LiveElapsed start={start} />;
  return <>{start && !end ? "—" : formatElapsed(start, end)}</>;
}

export function formatDuration(ms: number | null | undefined): string {
  if (!ms) return "—";
  if (ms < 1000) return `${ms}ms`;
  return formatElapsed(new Date(0).toISOString(), new Date(ms).toISOString());
}

export function ResetTime({ iso }: { iso: string | null | undefined }) {
  const now = useNow();
  if (!iso) return <span className="dim">Reset time unavailable</span>;
  const left = Date.parse(iso) - now;
  return (
    <span className="mono" title={iso}>
      {formatTime(iso)}
      <span className="dim">{left > 0 ? ` (in ${formatDuration(left)})` : " (past)"}</span>
    </span>
  );
}

/* ---------- data helpers ---------- */

export function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** Agent deliverables are model-written JSON, so a "string" field can hold anything. */
export function toText(value: unknown): string {
  if (value == null) return "";
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

export function toList(value: unknown): string[] {
  return Array.isArray(value) ? value.map(toText).filter(Boolean) : [];
}

export function shortId(id: string): string {
  return id.replace(/^task-\d{4}/, "");
}

export function fmtUsd(n: number | null | undefined): string {
  if (n == null) return "—";
  return `$${n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 6 })}`;
}

/** Runs `fn` at most once per `ms`, always with a trailing call, never concurrently. */
export function useThrottled(fn: () => Promise<void> | void, ms: number): () => void {
  const latest = useRef(fn);
  useEffect(() => {
    latest.current = fn;
  });
  const slot = useRef<{ timer?: number; last: number; busy: boolean; again: boolean }>({
    last: 0,
    busy: false,
    again: false,
  });
  useEffect(() => {
    const s = slot.current;
    return () => {
      window.clearTimeout(s.timer);
      s.timer = undefined;
    };
  }, []);
  return useCallback(() => {
    const s = slot.current;
    const schedule = () => {
      if (s.timer !== undefined) return;
      s.timer = window.setTimeout(
        async () => {
          s.timer = undefined;
          s.busy = true;
          s.last = Date.now();
          try {
            await latest.current();
          } finally {
            s.busy = false;
            if (s.again) {
              s.again = false;
              schedule();
            }
          }
        },
        Math.max(0, s.last + ms - Date.now())
      );
    };
    if (s.busy) s.again = true;
    else schedule();
  }, [ms]);
}

export function useWidth<T extends HTMLElement>(): [React.RefObject<T | null>, number] {
  const ref = useRef<T | null>(null);
  const [width, setWidth] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    setWidth(el.clientWidth);
    const observer = new ResizeObserver(() => setWidth(el.clientWidth));
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  return [ref, width];
}

/* ---------- small UI ---------- */

const GLYPH_PATHS: Record<Glyph, ReactNode> = {
  ring: <circle cx="5" cy="5" r="3.2" />,
  link: <path d="M1 5h3M6 5h3M4 3v4M6 3v4" />,
  dots: <path d="M2 5h.01M5 5h.01M8 5h.01" strokeWidth="2.2" />,
  play: <path d="M3 1.8 8 5 3 8.2Z" fill="currentColor" />,
  pause: <path d="M3.5 2v6M6.5 2v6" strokeWidth="1.8" />,
  check: <path d="m1.8 5.3 2.2 2.2 4.2-5" />,
  cross: <path d="m2.2 2.2 5.6 5.6M7.8 2.2 2.2 7.8" />,
  slash: <path d="M5 1.6a3.4 3.4 0 1 0 0 6.8 3.4 3.4 0 0 0 0-6.8M2.6 7.4l4.8-4.8" />,
  clock: <path d="M5 1.4a3.6 3.6 0 1 0 0 7.2 3.6 3.6 0 0 0 0-7.2M5 3v2.2l1.5 1" />,
  lock: <path d="M2.4 4.6h5.2v3.8H2.4zM3.5 4.6V3a1.5 1.5 0 0 1 3 0v1.6" />,
  coin: <path d="M6.9 3.2C6.4 2.5 3.3 2.2 3.3 3.8c0 1.5 3.6.9 3.6 2.5 0 1.5-3 1.5-3.8.6M5 1.2v7.6" />,
};

export function StatusGlyph({ status }: { status: string }) {
  const glyph = STATUS_META[status]?.glyph ?? "ring";
  return (
    <svg className="glyph" viewBox="0 0 10 10" width="10" height="10" aria-hidden="true">
      {GLYPH_PATHS[glyph]}
    </svg>
  );
}

export function StatusBadge({ status }: { status: string }) {
  const meta = STATUS_META[status];
  return (
    <span className={`badge st-${status}`} title={meta?.hint}>
      <StatusGlyph status={status} />
      {meta?.label ?? status}
    </span>
  );
}

export function Panel({
  title,
  note,
  actions,
  children,
  className = "",
}: {
  title: ReactNode;
  note?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={`panel ${className}`}>
      <header className="panel-head">
        <h2>{title}</h2>
        {note && <span className="note">{note}</span>}
        {actions && <span className="panel-actions">{actions}</span>}
      </header>
      {children}
    </section>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="empty">{children}</p>;
}

export function Notice({ level, children }: { level: string; children: ReactNode }) {
  return (
    <div className={`notice notice-${level}`} role={level === "error" ? "alert" : undefined}>
      {children}
    </div>
  );
}

const ICON_PATHS = {
  terminals: "M3 4h18v16H3zM7 9l3 3-3 3m6 0h4",
  orchestration: "M9 3h6v5H9zM3 16h6v5H3zM15 16h6v5h-6zM12 8v4m-6 4v-4h12v4",
  reader: "M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14",
  artifacts: "M5 3h9l5 5v13H5zM14 3v6h5M9 13h6m-6 4h4",
  usage: "M3 3v18h18M8 16v-5m5 5V5m5 11V8",
  graph: "M3 9h6v6H3zM15 3h6v6h-6zM15 15h6v6h-6zM9 12l6-6m-6 6 6 6",
  agents: "M12 3v4M4 7h16v13H4zM9 12v2m6-2v2M2 12v3m20-3v3",
  cost: "M3 5h18v14H3zM3 10h18M7 15h4",
  storage: "M4 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0",
  bell: "M18 9a6 6 0 0 0-12 0c0 5-2 6-2 8h16c0-2-2-3-2-8M10 20a2.5 2.5 0 0 0 4 0",
  blocked: "M3 3l18 18M9 4a6 6 0 0 1 9 5l.3 4M6 8v1c0 5-2 6-2 8h13M10 20a2.5 2.5 0 0 0 4 0",
  menu: "M3 5h18M3 12h18M3 19h18",
  panelLeft: "M5 3h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM9 3v18",
  system: "M2 4h20v13H2zM12 17v4m-5 0h10",
  light: "M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5",
  dark: "M21 13A9 9 0 0 1 11 3a9 9 0 1 0 10 10Z",
  refresh: "M20 4v6h-6M20 10a8 8 0 1 0-1 6",
  list: "M4 6h1m4 0h11M4 12h1m4 0h11M4 18h1m4 0h11",
  pin: "M8 3h8M9 3v7l-4 4v1h14v-1l-4-4V3M12 15v6",
  more: "M5 12h.5M12 12h.5M19 12h.5",
  archive: "M3 5h18v4H3zM5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9M10 13h4",
  close: "M6 6l12 12M18 6 6 18",
  expand: "M14 4h6v6M20 4l-7 7M10 20H4v-6M4 20l7-7",
  shell: "M2 4h20v16H2zM6 9l3 3-3 3m6 0h5",
  folder: "M2 6a2 2 0 0 1 2-2h5l2 2h9a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2ZM2 10h20",
  download: "M12 3v12m0 0-4-4m4 4 4-4M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2",
  attach: "M20 11 11 20a5.7 5.7 0 0 1-8-8l9-9a4 4 0 0 1 6 6l-9 9a2 2 0 0 1-3-3l8-8",
};

export function Icon({ name }: { name: keyof typeof ICON_PATHS }) {
  return (
    <svg className="glyph" width="18" height="18" viewBox="0 0 24 24" aria-hidden="true">
      <path d={ICON_PATHS[name]} strokeWidth={name === "more" ? 3 : 1.8} />
    </svg>
  );
}

export function readPreference(key: string) {
  try { return localStorage.getItem(key); } catch { return null; }
}

export function savePreference(key: string, value: string) {
  try { localStorage.setItem(key, value); } catch { /* Keep the in-memory setting. */ }
}

export function useSidebar(view: "artifacts" | "terminals") {
  const key = `overtone.sidebar.${view}.collapsed`;
  const [collapsed, setCollapsed] = useState(() => readPreference(key) === "true");
  function toggle() {
    setCollapsed(!collapsed);
    savePreference(key, String(!collapsed));
  }
  return { collapsed, toggle };
}

export function SidebarToggle({ label, collapsed, toggle, notice }: {
  label: string;
  collapsed: boolean;
  toggle: () => void;
  notice?: string;
}) {
  const title = `${collapsed ? "Show" : "Hide"} ${label}${collapsed && notice ? ` (${notice})` : ""}`;
  return (
    <button type="button" className="btn btn-ghost icon-btn sidebar-toggle"
      aria-expanded={!collapsed} aria-label={title} title={title} onClick={toggle}>
      <Icon name="panelLeft" />
      {collapsed && notice && <span className="artifact-unread-dot" aria-hidden="true" />}
    </button>
  );
}

export function CopyButton({ text, label = "Copy", compact = true }: { text: string; label?: string; compact?: boolean }) {
  const [state, setState] = useState<"idle" | "ok" | "ng">("idle");
  useEffect(() => {
    if (state === "idle") return;
    const t = window.setTimeout(() => setState("idle"), 1500);
    return () => window.clearTimeout(t);
  }, [state]);
  return (
    <button
      type="button"
      className={compact ? "btn btn-ghost btn-xs" : "btn btn-ghost"}
      aria-live="polite"
      title={text.length < 200 ? text : undefined}
      onClick={() => {
        // navigator.clipboard is undefined on non-secure origins.
        Promise.resolve()
          .then(() => navigator.clipboard.writeText(text))
          .then(
            () => setState("ok"),
            () => setState("ng")
          );
      }}
    >
      {state === "ok" ? "Copied" : state === "ng" ? "Copy failed" : label}
    </button>
  );
}

export function Tabs<T extends string>({
  value,
  items,
  onChange,
  label,
}: {
  value: T;
  items: Array<{ id: T; label: ReactNode; icon?: keyof typeof ICON_PATHS; count?: number }>;
  onChange: (id: T) => void;
  label: string;
}) {
  return (
    <div className="tabs" role="group" aria-label={label}>
      {items.map((item) => (
        <button
          key={item.id}
          type="button"
          aria-pressed={item.id === value}
          className={item.id === value ? "tab on" : "tab"}
          onClick={() => onChange(item.id)}
        >
          {item.icon && <Icon name={item.icon} />}{item.label}
          {item.count !== undefined && <span className="tab-count">{item.count}</span>}
        </button>
      ))}
    </div>
  );
}

export class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null };
  static getDerivedStateFromError(error: Error) {
    return { error };
  }
  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error(error, info.componentStack);
  }
  render() {
    if (!this.state.error) return this.props.children;
    return (
      <Notice level="error">
        Could not render this view: {this.state.error.message}{" "}
        <button type="button" className="btn btn-xs" onClick={() => this.setState({ error: null })}>
          Try Again
        </button>
      </Notice>
    );
  }
}
