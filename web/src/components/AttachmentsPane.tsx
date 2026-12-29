import { useLoadError, useStatusToast, useToast } from "./toast";
import { useEffect, useMemo, useRef, useState } from "react";
import { api, formatBytes, formatTime } from "../api";
import type { TerminalUploadItem } from "../types";
import { CopyButton, Empty, errorText, Icon } from "./shared";

type Scope = "current" | "all";

export function AttachmentsPane({ terminalId, revision, onRefresh, onUpload, onInsert, onClose }: {
  terminalId: string;
  revision: number;
  onRefresh: () => void;
  onUpload: (files: File[]) => Promise<{ failures: string[] }>;
  onInsert?: (path: string) => boolean;
  onClose: () => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [allItems, setAllItems] = useState<TerminalUploadItem[] | null>(null);
  const [scope, setScope] = useState<Scope>("current");
  const [loadError, setLoadError, retry] = useLoadError();
  const toast = useToast();
  useStatusToast(loadError);
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [deleting, setDeleting] = useState<string | null>(null);

  useEffect(() => {
    setScope("current");
  }, [terminalId]);

  useEffect(() => {
    let stale = false;
    api.getTerminalUploads().then(({ uploads }) => {
      if (stale) return;
      setLoadError("");
      setAllItems(uploads.sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at)));
    }).catch((e) => {
      if (!stale) setLoadError(`Could not load attachments: ${errorText(e)}`);
    });
    return () => { stale = true; };
  }, [revision, retry]);

  const scopedItems = useMemo(
    () => (allItems ? allItems.filter((item) => item.terminal_id === terminalId) : null),
    [allItems, terminalId]
  );
  const items = scope === "current" ? scopedItems : allItems;

  async function upload(files: File[]) {
    if (!files.length || uploading) return;
    setUploading(true);
    try {
      const { failures } = await onUpload(files);
      if (failures.length) toast("error", failures.join(" / "));
      else toast("info", `Uploaded ${files.length} ${files.length === 1 ? "file" : "files"}.`);
    } catch (e) {
      toast("error", errorText(e));
    } finally {
      setUploading(false);
    }
  }

  async function remove(item: TerminalUploadItem) {
    if (!window.confirm(`Delete “${item.display_name}”? This cannot be undone.`)) return;
    setDeleting(item.filename);
    try {
      const result = await api.deleteTerminalUpload(item.filename);
      if (!result.deleted) toast("error", "The attachment was not deleted.");
      else toast("info", `Deleted “${item.display_name}”.`);
      onRefresh();
    } catch (e) {
      toast("error", `Could not delete attachment: ${errorText(e)}`);
    } finally {
      setDeleting(null);
    }
  }

  return (
    <section className="artifact-main" aria-label="Attachments">
      <header className="artifact-head">
        <h2>Attachments{items && ` (${items.length})`}</h2>
        <button type="button" className="btn btn-ghost icon-btn" title="Refresh" aria-label="Refresh"
          onClick={onRefresh}><Icon name="refresh" /></button>
        <button type="button" className="btn btn-ghost icon-btn" title="Close Attachments" aria-label="Close Attachments"
          onClick={onClose}><Icon name="close" /></button>
      </header>
      <div className="artifact-body">
        <div className="attachment-scope">
          <div className="tabs" role="tablist" aria-label="Attachment scope">
            <button
              type="button"
              role="tab"
              aria-selected={scope === "current"}
              className={scope === "current" ? "tab on" : "tab"}
              onClick={() => setScope("current")}
            >
              This orchestrator{scopedItems && <span className="tab-count">{scopedItems.length}</span>}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={scope === "all"}
              className={scope === "all" ? "tab on" : "tab"}
              onClick={() => setScope("all")}
            >
              All{allItems && <span className="tab-count">{allItems.length}</span>}
            </button>
          </div>
        </div>
        <div className="attachment-drop" data-dragging={dragging}
          onDragOver={(e) => {
            if (!e.dataTransfer.types.includes("Files")) return;
            e.preventDefault();
            e.dataTransfer.dropEffect = uploading ? "none" : "copy";
            setDragging(!uploading);
          }}
          onDragLeave={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragging(false);
          }}
          onDrop={(e) => {
            e.preventDefault();
            setDragging(false);
            upload([...e.dataTransfer.files]);
          }}>
          <input ref={input} type="file" multiple hidden onChange={(e) => {
            upload([...(e.target.files ?? [])]);
            e.target.value = "";
          }} />
          <button type="button" className="btn btn-sm" disabled={uploading} onClick={() => input.current?.click()}>
            {uploading ? "Uploading…" : "Choose files"}
          </button>
          <span className="note">Drop files or Ctrl+V in terminal</span>
        </div>
        {!items && !loadError && <Empty>Loading attachments…</Empty>}
        {items?.length === 0 && (
          <Empty>
            {scope === "current" && allItems && allItems.length > 0 ? (
              <span>
                No attachments for this orchestrator.{" "}
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => setScope("all")}>
                  Show all ({allItems.length})
                </button>
              </span>
            ) : (
              "No attachments yet."
            )}
          </Empty>
        )}
        {items?.map((item) => {
          const origin =
            item.project_name && item.terminal_title && item.terminal_title !== item.project_name
              ? `${item.project_name} · ${item.terminal_title}`
              : item.project_name || item.terminal_title || null;
          return (
            <article className="attachment-item" key={item.filename}>
              {item.is_image && <img src={item.url} alt="" loading="lazy" width="44" height="44" />}
              <div className="attachment-info">
                <strong>{item.display_name}</strong>
                <div className="note">
                  {formatBytes(item.size)} · <time dateTime={item.created_at}>{formatTime(item.created_at)}</time>
                  {scope === "all" && (
                    <>
                      {" · "}
                      <span className="tag">{origin ?? "Unassigned"}</span>
                    </>
                  )}
                </div>
              </div>
              <div className="attachment-actions">
                <button type="button" className="btn btn-xs" disabled={!onInsert}
                  title={onInsert ? "Insert path" : "Select a running terminal to insert a path"}
                  onClick={() => { if (!onInsert?.(item.local_path)) toast("error", "Terminal disconnected. Could not insert path."); }}>
                  Insert
                </button>
                <CopyButton text={item.local_path} />
                <a className="btn btn-xs btn-ghost" href={item.url} target="_blank" rel="noopener noreferrer">Open</a>
                <button type="button" className="btn btn-xs btn-danger" disabled={deleting !== null}
                  onClick={() => remove(item)}>{deleting === item.filename ? "Deleting…" : "Delete"}</button>
              </div>
            </article>
          );
        })}
      </div>
    </section>
  );
}
