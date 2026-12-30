import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Icon } from "./shared";

type Level = "info" | "error";
export type ToastAction = { label: string; onClick: () => void; onDismiss?: () => void };
type Toast = { id: number; level: Level; text: string; action?: ToastAction };
type Notifications = {
  notify: (level: Level, text: string, action?: ToastAction) => void;
  register: (text: string, level: Level, action?: ToastAction) => () => void;
};

const ToastContext = createContext<Notifications | null>(null);

function useNotifications() {
  const context = useContext(ToastContext);
  if (!context) throw new Error("Missing ToastProvider");
  return context;
}

export function useToast() {
  return useNotifications().notify;
}

export function useStatusToast(text: string | false, level: Level = "error", action?: ToastAction) {
  const { register } = useNotifications();
  useEffect(() => {
    if (text) return register(text, level, action);
  }, [register, text, level, action]);
}

const connectionFailure = /HTTP 5\d\d\b|Failed to fetch|NetworkError|Load failed/i;

// Event-driven reads may not get another event after an outage. Retry only after
// a failed response, so a slow retry cannot be superseded by its own timer.
export function useLoadError(retry = true) {
  const [failure, setFailure] = useState<{ message: string } | null>(null);
  const [attempt, setAttempt] = useState(0);
  const setError = useCallback((message: string) => setFailure(message ? { message } : null), []);
  useEffect(() => {
    if (!retry || !failure || !connectionFailure.test(failure.message)) return;
    const timer = window.setTimeout(() => setAttempt(n => n + 1), 5000);
    return () => window.clearTimeout(timer);
  }, [failure, retry]);
  return [failure?.message ?? "", setError, attempt] as const;
}

function ToastItem({ item, remove }: { item: Toast; remove?: (id: number) => void }) {
  // A status stays dismissed until the last source in its group recovers.
  const [dismissed, setDismissed] = useState(false);
  useEffect(() => {
    if (!remove) return;
    const timer = window.setTimeout(() => remove(item.id), item.action ? 7000 : item.level === "error" ? 9000 : 3000);
    return () => window.clearTimeout(timer);
  }, [item, remove]);

  if (dismissed) return null;
  return (
    <div className={`toast toast-${item.level}`}>
      <span>{item.text}</span>
      {item.action && (
        <button type="button" className="btn btn-sm toast-action" onClick={() => {
          item.action?.onClick();
          remove?.(item.id);
        }}>
          {item.action.label}
        </button>
      )}
      <button type="button" className="btn btn-ghost icon-btn" aria-label="Dismiss notification"
        onClick={() => {
          item.action?.onDismiss?.();
          if (remove) remove(item.id);
          else setDismissed(true);
        }}>
        <Icon name="close" />
      </button>
    </div>
  );
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const next = useRef(0);
  const [statuses, setStatuses] = useState<Toast[]>([]);
  const [messages, setMessages] = useState<Toast[]>([]);
  const remove = useCallback((id: number) => setMessages(list => list.filter(t => t.id !== id)), []);
  const context = useMemo<Notifications>(() => ({
    notify(level, text, action) {
      const item = { id: next.current++, level, text, action };
      setMessages(list => [...list.filter(t => action || t.text !== text).slice(-3), item]);
    },
    register(text, level, action) {
      const item = { id: next.current++, level, text, action };
      setStatuses(list => [...list, item]);
      return () => setStatuses(list => list.filter(t => t.id !== item.id));
    },
  }), []);

  const groups = new Map<string, Toast>();
  for (const item of statuses) {
    const failure = item.level === "error" && item.text.match(connectionFailure);
    // Pollers can report the same outage with different prefixes and URLs.
    const key = item.level + ":" + (failure ? failure[0].toLowerCase() : item.text);
    if (groups.has(key) && failure) {
      groups.set(key, { ...item, text: `Cannot connect to the Overtone API: ${failure[0]}` });
    } else {
      groups.set(key, item);
    }
  }
  return (
    <ToastContext.Provider value={context}>
      {children}
      <div className="toasts" role="status" aria-relevant="additions text">
        {[...groups].map(([key, item]) => <ToastItem key={key} item={item} />)}
        {messages.map(item => <ToastItem key={item.id} item={item} remove={remove} />)}
      </div>
    </ToastContext.Provider>
  );
}
