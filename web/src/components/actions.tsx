import { useToast } from "./toast";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { api } from "../api";
import { errorText } from "./shared";
import { allowedActions, isRunning, retryNeedsForce, type ActionKind } from "./status";

export interface ActionTarget {
  task_id: string;
  title: string;
  status: string;
}

interface ActionsValue {
  request: (kind: ActionKind, target: ActionTarget) => void;
  busy: ReadonlySet<string>;
}

const ActionsContext = createContext<ActionsValue>({ request: () => {}, busy: new Set() });

const LABEL: Record<ActionKind, string> = { cancel: "Cancel", retry: "Retry", resume: "Resume" };

function confirmText(kind: ActionKind, target: ActionTarget): string | null {
  if (kind === "cancel" && isRunning(target.status)) {
    return "This sends a stop signal to the agent. Worktree changes are preserved.";
  }
  if (kind === "cancel") return "This cancels the task before it runs.";
  if (kind === "retry" && target.status === "billing_rejected") {
    return "This retries the task with force=true. The billing policy will block it again if the settings are unchanged.";
  }
  if (kind === "retry" && retryNeedsForce(target.status)) {
    return "This restarts the task with force=true. It will stop again if the usage limit still applies. Select Resume to continue where it left off.";
  }
  return null;
}

export function ActionsProvider({ onDone, children }: { onDone: () => void; children: ReactNode }) {
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  const [pending, setPending] = useState<{ kind: ActionKind; target: ActionTarget; text: string } | null>(null);
  const toast = useToast();
  const dialog = useRef<HTMLDialogElement>(null);

  const run = useCallback(
    async (kind: ActionKind, target: ActionTarget) => {
      const id = target.task_id;
      setBusy((s) => new Set(s).add(id));
      try {
        const res =
          kind === "cancel"
            ? await api.cancelAgent(id)
            : kind === "resume"
              ? await api.resumeAgent(id)
              : await api.retryAgent(id, retryNeedsForce(target.status));
        const refused = res.cancelled === false;
        toast(refused ? "error" : "info", `${LABEL[kind]}: ${target.title} — ${res.message ?? res.status}`);
      } catch (e) {
        toast("error", `${LABEL[kind]} failed: ${target.title} — ${errorText(e)}`);
      } finally {
        setBusy((s) => {
          const next = new Set(s);
          next.delete(id);
          return next;
        });
        onDone();
      }
    },
    [onDone, toast]
  );

  const request = useCallback(
    (kind: ActionKind, target: ActionTarget) => {
      const text = confirmText(kind, target);
      if (text) setPending({ kind, target, text });
      else void run(kind, target);
    },
    [run]
  );

  useEffect(() => {
    if (pending) dialog.current?.showModal();
    else dialog.current?.close();
  }, [pending]);

  const value = useMemo(() => ({ request, busy }), [request, busy]);

  return (
    <ActionsContext.Provider value={value}>
      {children}
      <dialog ref={dialog} className="confirm" onClose={() => setPending(null)} aria-labelledby="confirm-title">
        {pending && (
          <>
            <h2 id="confirm-title">{LABEL[pending.kind]} this task?</h2>
            <p className="confirm-target">{pending.target.title}</p>
            <p className="mono dim">{pending.target.task_id}</p>
            <p>{pending.text}</p>
            <div className="confirm-actions">
              <button type="button" className="btn" onClick={() => setPending(null)}>
                Back
              </button>
              <button
                type="button"
                className={`btn act-${pending.kind} solid`}
                onClick={() => {
                  setPending(null);
                  void run(pending.kind, pending.target);
                }}
              >
                {LABEL[pending.kind]}
                {pending.kind === "retry" && " (force)"}
              </button>
            </div>
          </>
        )}
      </dialog>
    </ActionsContext.Provider>
  );
}

/** Cancel / Retry / Resume buttons. `showAll` keeps unavailable ones visible but disabled. */
export function ActionButtons({
  target,
  showAll = false,
  size = "xs",
}: {
  target: ActionTarget;
  showAll?: boolean;
  size?: "xs" | "sm";
}) {
  const { request, busy } = useContext(ActionsContext);
  const allowed = allowedActions(target.status);
  const kinds: ActionKind[] = showAll ? ["resume", "retry", "cancel"] : allowed;
  return (
    <span className="actions">
      {kinds.map((kind) => (
        <button
          key={kind}
          type="button"
          className={`btn btn-${size} act-${kind}`}
          disabled={!allowed.includes(kind) || busy.has(target.task_id)}
          title={allowed.includes(kind) ? undefined : `Unavailable for status: ${target.status}`}
          onClick={(e) => {
            e.stopPropagation();
            request(kind, target);
          }}
        >
          {showAll && kind === "cancel" ? "Cancel / Stop" : LABEL[kind]}
        </button>
      ))}
    </span>
  );
}
