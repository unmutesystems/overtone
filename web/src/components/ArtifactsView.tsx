import { MobileDrawer } from "./MobileNavigation";
import { useLoadError, useStatusToast, useToast } from "./toast";
import { UNCATEGORIZED, useOrder } from "./useOrder";
import { useCallback, useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { api, formatBytes, formatTime } from "../api";
import { MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES, readBase64 } from "./artifactFiles";
import type { Artifact, ArtifactDecision, ArtifactFile, ArtifactStatus, ArtifactSummary, TerminalSession } from "../types";
import { HtmlRuntime, usesOvertoneApi } from "./HtmlRuntime";
import { extractMarkdownTasks, Markdown, type MarkdownTaskItem } from "./Markdown";
import { CopyButton, Empty, errorText, Icon, SidebarToggle, useSidebar } from "./shared";
import { SplitHandle } from "./SplitHandle";
import { BrandLogo } from "./BrandLogo";

const STATUS_LABEL: Record<ArtifactStatus, string> = {
  pending: "Pending",
  ok: "Approved",
  ng: "Rejected",
  submitted: "Submitted",
  info: "Info",
};
const DECISION_LABEL: Record<ArtifactDecision, string> = { ok: "Approve", ng: "Reject", comment: "Comment", submitted: "Submitted" };

function Verdict({ value }: { value: ArtifactStatus | ArtifactDecision }) {
  return <span className={`badge verdict-${value}`}>{value === "comment" ? "Comment" : STATUS_LABEL[value]}</span>;
}

/** SVG only: scripts stay disabled (sandbox=""); the CSP also blocks every external request. */
function frameDocument(content: string): string {
  return `<!doctype html><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:">
<style>body{margin:16px;font:14px/1.6 system-ui,sans-serif;color:#111;background:#fff}svg,img{max-width:100%;height:auto}</style>
${content}`;
}

function ArtifactContent({
  artifact,
  checked,
  onToggleTask,
  onResponded,
  onApiUse,
}: {
  artifact: Artifact;
  checked?: Record<number, boolean>;
  onToggleTask?: (index: number, nextChecked: boolean) => void;
  onResponded: (a: Artifact) => void;
  onApiUse: () => void;
}) {
  if (artifact.format === "markdown") {
    return <Markdown source={artifact.content} checked={checked} onToggleTask={onToggleTask} />;
  }
  if (artifact.format === "html") {
    return <HtmlRuntime artifact={artifact} onResponded={onResponded} onApiUse={onApiUse} />;
  }
  return (
    <div className="artifact-frame">
      <iframe sandbox="" title={artifact.title} srcDoc={frameDocument(artifact.content)} />
    </div>
  );
}

function loadStoredChecks(artifactId: string): Record<number, boolean> {
  try {
    const raw = window.localStorage.getItem(`overtone.artifact.checks.${artifactId}`);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return {};
    const out: Record<number, boolean> = {};
    for (const [k, v] of Object.entries(parsed)) {
      const idx = Number(k);
      if (Number.isInteger(idx) && typeof v === "boolean") out[idx] = v;
    }
    return out;
  } catch {
    return {};
  }
}

// Preserve the existing header in comments sent to agents.
const CHECKLIST_HEADER = "\u30c1\u30a7\u30c3\u30af\u72b6\u614b:";

function formatChecklistSummary(tasks: MarkdownTaskItem[], checks: Record<number, boolean>): string {
  if (!tasks.length) return "";
  const lines = tasks.map((t) => {
    const on = t.index in checks ? checks[t.index] : t.defaultChecked;
    return `- [${on ? "x" : " "}] ${t.text}`;
  });
  return `${CHECKLIST_HEADER}\n${lines.join("\n")}`;
}

interface Pending {
  key: number;
  file: File;
  preview: string | null;
}

let nextKey = 0;

function ResponseForm({
  artifactId,
  tasks,
  checks,
  pasteEnabled,
  onSent,
}: {
  artifactId: string;
  /** False while the form is collapsed, so a paste is not attached to a hidden form. */
  pasteEnabled: boolean;
  tasks: MarkdownTaskItem[];
  checks: Record<number, boolean>;
  onSent: (a: Artifact) => void;
}) {
  const [decision, setDecision] = useState<ArtifactDecision | null>(null);
  const [comment, setComment] = useState("");
  const [includeChecks, setIncludeChecks] = useState(true);
  const [files, setFiles] = useState<Pending[]>([]);
  const toast = useToast();
  const [sending, setSending] = useState(false);
  const [dragging, setDragging] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const current = useRef<Pending[]>([]);
  current.current = files;

  const hasChecklistChanges = useMemo(
    () => tasks.some((t) => t.index in checks && checks[t.index] !== t.defaultChecked),
    [tasks, checks]
  );
  const checkedCount = useMemo(
    () => tasks.filter((t) => (t.index in checks ? checks[t.index] : t.defaultChecked)).length,
    [tasks, checks]
  );

  const addFiles = useCallback((added: File[]) => {
    const next = [...current.current];
    let total = next.reduce((sum, p) => sum + p.file.size, 0);
    let problem = "";
    for (const file of added) {
      if (next.length >= MAX_FILES) problem = `Attach up to ${MAX_FILES} files.`;
      else if (file.size > MAX_FILE_BYTES) problem = `${file.name} exceeds 10 MiB.`;
      else if (total + file.size > MAX_TOTAL_BYTES) problem = "Attachments cannot exceed 25 MiB in total.";
      else {
        total += file.size;
        const preview = /^image\/(png|jpe?g|gif|webp)$/.test(file.type) ? URL.createObjectURL(file) : null;
        next.push({ key: nextKey++, file, preview });
      }
    }
    current.current = next;
    setFiles(next);
    if (problem) toast("error", problem);
  }, [toast]);

  // Ctrl+V anywhere on the page attaches clipboard files; plain text pastes are left alone.
  useEffect(() => {
    if (!pasteEnabled) return;
    const onPaste = (e: ClipboardEvent) => {
      // In split view, only handle files pasted inside this Artifact.
      const pane = picker.current?.closest(".artifact-main");
      if (pane?.closest(".term-split") && !pane.contains(e.target as Node)) return;
      const pasted = Array.from(e.clipboardData?.files ?? []);
      if (!pasted.length) return;
      e.preventDefault();
      addFiles(pasted);
    };
    document.addEventListener("paste", onPaste);
    return () => document.removeEventListener("paste", onPaste);
  }, [addFiles, pasteEnabled]);

  useEffect(() => () => current.current.forEach((p) => p.preview && URL.revokeObjectURL(p.preview)), []);

  const remove = (target: Pending) => {
    if (target.preview) URL.revokeObjectURL(target.preview);
    setFiles((list) => list.filter((p) => p.key !== target.key));
  };

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (sending) return;
    const effectiveDecision: ArtifactDecision = decision ?? "comment";
    const parts: string[] = [];
    if (comment.trim()) parts.push(comment.trim());
    if (includeChecks && hasChecklistChanges) parts.push(formatChecklistSummary(tasks, checks));
    const finalComment = parts.join("\n\n");
    if (effectiveDecision === "comment" && !finalComment && !files.length) return;
    setSending(true);
    try {
      const attachments = await Promise.all(
        files.map(async ({ file }) => ({
          filename: file.name,
          content_type: file.type,
          data_base64: await readBase64(file),
        }))
      );
      const updated = await api.addArtifactResponse(artifactId, {
        decision: effectiveDecision,
        comment: finalComment,
        attachments,
      });
      files.forEach((p) => p.preview && URL.revokeObjectURL(p.preview));
      setFiles([]);
      setComment("");
      setDecision(null);
      toast("info", "Response sent.");
      onSent(updated);
    } catch (err) {
      toast("error", errorText(err));
    } finally {
      setSending(false);
    }
  };

  const canSubmit = Boolean(decision) || Boolean(comment.trim()) || files.length > 0 || (includeChecks && hasChecklistChanges);

  return (
    <form
      className={dragging ? "response-form dragging" : "response-form"}
      onSubmit={submit}
      onDragOver={(e) => {
        if (!e.dataTransfer.types.includes("Files")) return;
        e.preventDefault();
        setDragging(true);
      }}
      onDragLeave={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragging(false);
      }}
      onDrop={(e) => {
        if (!e.dataTransfer.types.includes("Files")) return;
        e.preventDefault();
        setDragging(false);
        addFiles(Array.from(e.dataTransfer.files));
      }}
    >
      <div className="decisions" role="group" aria-label="Decision (optional)">
        {(["ok", "ng"] as ArtifactDecision[]).map((d) => (
          <button
            key={d}
            type="button"
            className={decision === d ? `btn decision-${d} on` : `btn decision-${d}`}
            aria-pressed={decision === d}
            onClick={() => setDecision((prev) => (prev === d ? null : d))}
          >
            {DECISION_LABEL[d]}
          </button>
        ))}
        <span className="note">A decision is optional. You can send just a comment or checklist.</span>
      </div>
      {tasks.length > 0 && (
        <label className="check">
          <input type="checkbox" checked={includeChecks} onChange={(e) => setIncludeChecks(e.target.checked)} />
          Include checklist ({checkedCount} of {tasks.length} checked)
        </label>
      )}
      <textarea
        rows={4}
        maxLength={20000}
        value={comment}
        placeholder="Add a comment or explain your decision. Press Ctrl+V to paste a screenshot."
        aria-label="Comment"
        onChange={(e) => setComment(e.target.value)}
      />
      <div className="dropzone">
        <button type="button" className="btn btn-sm" onClick={() => picker.current?.click()}>
          Choose Files
        </button>
        <span className="note">Drop files here or press Ctrl+V to paste</span>
        <input
          ref={picker}
          type="file"
          multiple
          hidden
          onChange={(e) => {
            addFiles(Array.from(e.target.files ?? []));
            e.target.value = "";
          }}
        />
      </div>
      {files.length > 0 && (
        <ul className="attachments">
          {files.map((p) => (
            <li key={p.key}>
              {p.preview && <img src={p.preview} alt={p.file.name} />}
              <span className="mono">{p.file.name}</span>
              <button type="button" className="btn btn-xs" onClick={() => remove(p)}>
                Remove
              </button>
            </li>
          ))}
        </ul>
      )}
      <button type="submit" className="btn" disabled={!canSubmit || sending}>
        {sending ? "Sending…" : "Send Response"}
      </button>
    </form>
  );
}

function ResponseHistory({ artifact }: { artifact: Artifact }) {
  if (!artifact.responses.length) return <Empty>No responses yet.</Empty>;
  return (
    <ul className="timeline">
      {[...artifact.responses].reverse().map((r) => (
        <li key={r.response_id}>
          <div>
            <Verdict value={r.decision} /> <time className="dim">{formatTime(r.created_at)}</time>
          </div>
          {r.payload != null && <pre className="payload mono">{JSON.stringify(r.payload, null, 2)}</pre>}
          {r.comment && <p className="pre">{r.comment.replace(`${CHECKLIST_HEADER}\n- [`, "Checklist:\n- [")}</p>}
          {r.attachments.length > 0 && (
            <ul className="attachments">
              {r.attachments.map((a) => (
                <li key={a.filename}>
                  <a href={a.url} target="_blank" rel="noopener noreferrer">
                    {/\.(png|jpe?g|gif|webp)$/i.test(a.filename) && <img src={a.url} alt={a.original_name} />}
                    <span className="mono">{a.original_name}</span>
                  </a>
                </li>
              ))}
            </ul>
          )}
        </li>
      ))}
    </ul>
  );
}

function UploadedFiles({ files }: { files: ArtifactFile[] }) {
  if (!files.length) return null;
  return (
    <details>
      <summary>Uploaded files ({files.length})</summary>
      <ul className="attachments">
        {files.map((f) => (
          <li key={f.file_id}>
            <a href={f.url} target="_blank" rel="noopener noreferrer">
              {/\.(png|jpe?g|gif|webp)$/i.test(f.filename) && <img src={f.url} alt={f.original_name} />}
              <span className="mono">{f.original_name}</span>
            </a>
          </li>
        ))}
      </ul>
    </details>
  );
}

function linkedTerminal(artifact: ArtifactSummary, terminals: TerminalSession[]) {
  const exact = terminals.find((s) => s.terminal_id === artifact.terminal_id);
  if (exact || !artifact.project_name) return exact;
  return terminals
    .filter((s) => s.status === "running" && (
      s.project_name === artifact.project_name || s.cwd.split(/[\\/]/).filter(Boolean).pop() === artifact.project_name
    ))
    .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))[0];
}

function TerminalLink({ session, afterSubmit = false }: { session: TerminalSession; afterSubmit?: boolean }) {
  const title = [session.title, session.branch && `@${session.branch}`, session.preset].filter(Boolean).join(" · ");
  return (
    <a
      href={`#/terminals/${encodeURIComponent(session.terminal_id)}`}
      className={afterSubmit ? "terminal-return" : "btn btn-sm terminal-jump"}
      title={title}
      aria-label={afterSubmit ? undefined : `Open Terminal · ${title}`}
    >
      <BrandLogo name={session.preset} />
      {afterSubmit ? "Back to Terminal" : <span>Open Terminal</span>}
    </a>
  );
}

export function ArtifactPane({ header, children }: { header: ReactNode; children: ReactNode }) {
  return (
    <div className="artifact-main">
      <header className="artifact-head">{header}</header>
      <div className="artifact-body">{children}</div>
    </div>
  );
}

export function ArtifactDetail({ active, id, terminals, revision, onChanged, onArchivedChange, onDeleted, headerStart, openHref, onClosePanel }: {
  active: boolean;
  headerStart?: ReactNode;
  openHref?: string;
  onClosePanel?: () => void;
  terminals: TerminalSession[] | null;
  id: string;
  revision: number;
  onChanged: () => void;
  onArchivedChange: (artifact: ArtifactSummary) => void;
  onDeleted: () => void;
}) {
  const actionsId = useId();
  const toast = useToast();
  const [action, setAction] = useState<"delete" | "archive" | null>(null);

  async function toggleArchive(artifact: Artifact) {
    setAction("archive");
    try {
      const updated = await api.setArtifactArchived(id, !artifact.archived_at);
      setArtifact(updated);
      toast("info", `${updated.archived_at ? "Archived" : "Unarchived"} “${updated.title}”.`);
      onArchivedChange(updated);
    } catch (e) {
      toast("error", errorText(e));
    } finally {
      setAction(null);
    }
  }

  async function remove(title: string) {
    if (!window.confirm(`Delete “${title}”? This cannot be undone.`)) return;
    setAction("delete");
    try {
      const result = await api.deleteArtifact(id);
      if (!result.deleted) throw new Error("Could not delete artifact.");
      onDeleted();
      toast("info", `Deleted “${title}” and freed ${formatBytes(result.freed_bytes)}.`);
    } catch (e) {
      toast("error", errorText(e));
    } finally {
      setAction(null);
    }
  }

  const [artifact, setArtifact] = useState<Artifact | null>(null);
  const [error, setError, retry] = useLoadError();
  useStatusToast(active && error && `Could not load artifact: ${error}`);
  const [checks, setChecks] = useState<Record<number, boolean>>(() => loadStoredChecks(id));

  const [apiUsed, setApiUsed] = useState(false);
  const [fixedFormOpen, setFixedFormOpen] = useState(false);
  const markApiUsed = useCallback(() => setApiUsed(true), []);
  const [responded, setResponded] = useState(false);
  const onResponded = useCallback(
    (updated: Artifact) => {
      setArtifact(updated);
      setResponded(true);
      onChanged();
    },
    [onChanged]
  );

  useEffect(() => {
    setChecks(loadStoredChecks(id));
  }, [id]);

  const toggleTask = useCallback(
    (index: number, nextChecked: boolean) => {
      setChecks((prev) => {
        const next = { ...prev, [index]: nextChecked };
        try {
          window.localStorage.setItem(`overtone.artifact.checks.${id}`, JSON.stringify(next));
        } catch {
          // Ignore storage errors.
        }
        return next;
      });
    },
    [id]
  );

  const tasks = useMemo(
    () => (artifact && artifact.format === "markdown" ? extractMarkdownTasks(artifact.content) : []),
    [artifact]
  );

  useEffect(() => {
    let stale = false;
    api.getArtifact(id).then(
      (next) => {
        if (stale) return;
        setArtifact(next);
        setError("");
      },
      (e) => !stale && setError(errorText(e))
    );
    return () => {
      stale = true;
    };
  }, [id, revision, retry]);

  const closeButton = onClosePanel && (
    <button
      type="button"
      className="btn btn-ghost icon-btn"
      aria-label="Close artifact panel"
      title="Close artifact panel"
      onClick={onClosePanel}
    >
      <Icon name="close" />
    </button>
  );

  if (!artifact) {
    return (
      <ArtifactPane
        header={
          <>
            {headerStart}
            {closeButton && <div className="panel-actions artifact-actions">{closeButton}</div>}
          </>
        }
      >
        {!error && <span className="dim">Loading…</span>}
      </ArtifactPane>
    );
  }
  const terminal = linkedTerminal(artifact, terminals ?? []);
  const customForm =
    artifact.format === "html" && (artifact.interactive || apiUsed || usesOvertoneApi(artifact.content));
  const responseForm = (
    <ResponseForm
      artifactId={artifact.artifact_id}
      tasks={tasks}
      checks={checks}
      pasteEnabled={active && (!customForm || fixedFormOpen)}
      onSent={onResponded}
    />
  );
  return (
    <ArtifactPane
      header={
        <>
          {headerStart}
          <Verdict value={artifact.status} />
          {artifact.archived_at && <span className="tag">Archived</span>}
          <h2 title={artifact.title}>{artifact.title}</h2>
          <span className="note">
            {artifact.project_name && `${artifact.project_name} · `}
            {formatTime(artifact.created_at)}
          </span>
          <div className="panel-actions artifact-actions">
            {!openHref && terminal && <TerminalLink session={terminal} />}
            <button
              type="button"
              className="btn btn-sm artifact-archive-btn"
              aria-label={artifact.archived_at ? "Unarchive" : "Archive"}
              title={artifact.archived_at ? "Unarchive" : "Archive"}
              disabled={action !== null}
              onClick={() => toggleArchive(artifact)}
            >
              <Icon name="archive" />
              <span>{action === "archive" ? (artifact.archived_at ? "Unarchiving…" : "Archiving…") : artifact.archived_at ? "Unarchive" : "Archive"}</span>
            </button>
            <button
              type="button"
              className="btn btn-ghost icon-btn"
              popoverTarget={actionsId}
              aria-label="Artifact actions"
              title="Artifact actions"
            >
              <Icon name="more" />
            </button>
            {closeButton}
            {active && (
              <div id={actionsId} className="artifact-menu" popover="auto">
                {openHref && <a className="btn btn-ghost" href={openHref}>Open in Artifacts</a>}
                <CopyButton text={artifact.url} label="Copy URL" compact={false} />
                <button
                  type="button"
                  className="btn btn-danger"
                  popoverTarget={actionsId}
                  popoverTargetAction="hide"
                  disabled={action !== null}
                  onClick={() => remove(artifact.title)}
                >
                  {action === "delete" ? "Deleting…" : "Delete"}
                </button>
              </div>
            )}
          </div>
        </>
      }
    >
      <section className="panel">
        <ArtifactContent
          artifact={artifact}
          checked={checks}
          onToggleTask={toggleTask}
          onResponded={onResponded}
          onApiUse={markApiUsed}
        />
      </section>
      <section className="panel">
        <header className="panel-head">
          <h2>Responses</h2>
          {artifact.requires_response && artifact.status === "pending" && <span className="note">Awaiting response</span>}
        </header>
        {customForm ? (
          <details onToggle={(e) => setFixedFormOpen(e.currentTarget.open)}>
            <summary>Use the standard response form</summary>
            {responseForm}
          </details>
        ) : (
          responseForm
        )}
        {responded && terminal && (
          <p className="note response-sent" role="status">
            Response sent. <TerminalLink session={terminal} afterSubmit />
          </p>
        )}
      </section>
      <section className="panel">
        <header className="panel-head">
          <h2>History</h2>
        </header>
        <ResponseHistory artifact={artifact} />
        <UploadedFiles files={artifact.files ?? []} />
      </section>
    </ArtifactPane>
  );
}

export function ArtifactsView({
  mobile, drawerOpen, openDrawer, closeDrawer,
  active,
  terminals,
  revision,
  reload,
  items,
  seenIds,
  onMarkSeen,
  onArchivedChange,
  onSelect,
  selected,
  hrefFor,
  clearDeleted,
}: {
  mobile: boolean;
  drawerOpen: boolean;
  openDrawer: () => void;
  closeDrawer: () => void;
  active: boolean;
  revision: number;
  reload: () => void;
  terminals: TerminalSession[] | null;
  items: ArtifactSummary[] | null;
  seenIds: ReadonlySet<string> | null;
  onMarkSeen: (id: string) => void;
  onArchivedChange: (artifact: ArtifactSummary) => void;
  onSelect: (id: string | null) => void;
  selected: string | null;
  clearDeleted: (id: string, nextId: string | null) => void;
  hrefFor: (id: string) => string;
}) {
  const desktopSidebar = useSidebar("artifacts");
  const sidebar = mobile ? { collapsed: !drawerOpen, toggle: openDrawer } : desktopSidebar;
  const [lastSelected, setLastSelected] = useState<string | null>(null);
  const current = selected ?? (items === null || items.some(a => a.artifact_id === lastSelected) ? lastSelected : null);
  if (current !== lastSelected) setLastSelected(current);

  useEffect(() => {
    if (active && current && seenIds && !seenIds.has(current)) onMarkSeen(current);
  }, [active, current, seenIds, onMarkSeen]);

  const [archiveOpen, setArchiveOpen] = useState(false);
  const activeItems = items && items.filter(a => !a.archived_at);
  const archived = items?.filter(a => a.archived_at) ?? [];
  const { groups, bind } = useOrder(
    "artifacts",
    activeItems && activeItems.sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at)),
    a => a.project_name?.trim() || UNCATEGORIZED,
    a => a.artifact_id,
  );
  const orderedActive = groups.flatMap(g => g.rows);
  function nextActiveAfter(id: string): string | null {
    const index = orderedActive.findIndex(a => a.artifact_id === id);
    if (index === -1) return orderedActive[0]?.artifact_id ?? null;
    return (orderedActive[index + 1] ?? orderedActive[index - 1])?.artifact_id ?? null;
  }

  const needsAttention = activeItems?.some(a => a.status === "pending" || (seenIds && !seenIds.has(a.artifact_id)));
  const sidebarToggle = (
    <SidebarToggle {...sidebar} label="artifact list" notice={needsAttention ? "Unread or pending artifacts" : undefined} />
  );

  function renderArtifact(a: ArtifactSummary, name?: string) {
    const drag = name ? bind(name, a.artifact_id) : undefined;
    return (
      <li key={a.artifact_id} {...drag?.zone} {...drag?.source}>
        <a onClick={mobile ? closeDrawer : undefined} draggable={false} href={hrefFor(a.artifact_id)} aria-current={a.artifact_id === current ? "page" : undefined}>
          <span>
            {!a.archived_at && seenIds && !seenIds.has(a.artifact_id) && (
              <span className="artifact-unread-dot" role="img" aria-label="Unread" title="Unread" />
            )}
            <Verdict value={a.status} /> <span className="tag">{a.format}</span>
          </span>
          <span className="strong">{a.title}</span>
          <span className="note">
            {a.archived_at && a.project_name && `${a.project_name} · `}
            {formatTime(a.created_at)} · Responses: {a.response_count}
          </span>
        </a>
      </li>
    );
  }

  const list = (
    <ul className="artifact-list" aria-label="Artifacts">
      {groups.map(({ name, projectLabel, rows, collapsed, toggle }) => {
        const unread = seenIds ? rows.filter(a => !seenIds.has(a.artifact_id)).length : 0;
        const group = bind(null, name);
        return (
          <li key={name} {...group.zone}>
            <button type="button" className="project-heading" {...group.source}
              aria-expanded={!collapsed} onClick={toggle}>
              <span className="project-grip" aria-hidden="true" />
              <span className="project-name" title={projectLabel}>{projectLabel}</span>
              {unread > 0 && <span className="nav-badge nav-badge-new" title={`${unread} unread`}>{unread}</span>}
              <span className="project-count">{rows.length}</span>
            </button>
            {!collapsed && (
              <ul className="project-rows">
                {rows.map(a => renderArtifact(a, name))}
              </ul>
            )}
          </li>
        );
      })}
      {archived.length > 0 && (
        <li className="artifact-archive">
          <button type="button" className="project-heading" aria-expanded={archiveOpen}
            onClick={() => setArchiveOpen(open => !open)}>
            <span className="project-name">Archived ({archived.length})</span>
          </button>
          {archiveOpen && (
            <ul className="project-rows">
              {archived.map(a => renderArtifact(a))}
            </ul>
          )}
        </li>
      )}
      {items && !items.length && <Empty>No artifacts yet.</Empty>}
    </ul>
  );

  return (
    <div className="view" hidden={!active}>
      <div className="artifacts" data-collapsed={sidebar.collapsed}>
        {mobile ? drawerOpen && (
          <MobileDrawer title="Artifacts" onClose={closeDrawer}>{list}</MobileDrawer>
        ) : list}
        <SplitHandle label="artifact list" storageKey="overtone.split.artifacts" defaultWidth={280} min={200} max={520} />
        {current ? (
          <ArtifactDetail
            key={current}
            active={active}
            id={current}
            headerStart={sidebarToggle}
            terminals={terminals}
            revision={revision}
            onChanged={reload}
            onArchivedChange={(updated) => {
              onArchivedChange(updated);
              if (updated.archived_at) {
                const nextId = nextActiveAfter(updated.artifact_id);
                setLastSelected(nextId);
                onSelect(nextId);
              }
            }}
            onDeleted={() => {
              const nextId = nextActiveAfter(current);
              setLastSelected(nextId);
              clearDeleted(current, nextId);
              reload();
            }}
          />
        ) : (
          <ArtifactPane header={sidebarToggle}>
            <span className="dim">Select an artifact.</span>
          </ArtifactPane>
        )}
      </div>
    </div>
  );
}
