import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from "react";
import { api } from "../api";
import type { DirectoryListing } from "../types";
import { errorText, Icon } from "./shared";

// Keep the server's absolute paths intact, including backslashes in POSIX names.
function breadcrumbs(path: string) {
  const root = path.match(/^(?:[A-Za-z]:[\\/]|\\\\[^\\]+\\[^\\]+\\?|\/)/)?.[0] ?? "";
  const separator = root.includes("\\") ? "\\" : "/";
  const parts = [{ name: root, path: root }];
  let prefix = root;
  for (const name of path.slice(root.length).split(separator)) {
    if (!name) continue;
    prefix += name;
    parts.push({ name, path: prefix });
    prefix += separator;
  }
  return parts;
}

export function DirectoryPickerModal({ initialPath, onSelect, onClose }: {
  initialPath: string;
  onSelect: (path: string) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const trail = useRef<HTMLElement>(null);
  const [request, setRequest] = useState({ path: initialPath, hidden: false });
  const [listing, setListing] = useState<DirectoryListing>();
  const [filter, setFilter] = useState("");
  const [name, setName] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");

  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    api.browseDirectories(request.path || undefined, request.hidden, signal).then(
      result => { if (!signal.aborted) setListing(result); },
      e => { if (!signal.aborted) setError(errorText(e)); },
    );
    return () => controller.abort();
  }, [request]);

  useLayoutEffect(() => {
    if (trail.current) trail.current.scrollLeft = trail.current.scrollWidth;
  }, [listing]);

  function browse(path: string, hidden = request.hidden) {
    setListing(undefined);
    setError("");
    setName(null);
    if (hidden === request.hidden) setFilter("");
    setRequest({ path, hidden });
  }

  async function create(event: FormEvent) {
    event.preventDefault();
    if (!listing?.can_create || !name?.trim() || creating) return;
    setCreating(true);
    setError("");
    try {
      const folder = await api.createDirectory(listing.path, name.trim());
      browse(folder.path);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setCreating(false);
    }
  }

  const query = filter.toLowerCase();
  const entries = listing?.entries.filter(entry => entry.name.toLowerCase().includes(query));
  return (
    <dialog ref={dialog} className="confirm directory-picker" aria-labelledby="directory-heading"
      onCancel={onClose} onClick={e => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="directory-body">
        <header>
          <h2 id="directory-heading">Choose a directory</h2>
          <button className="btn btn-ghost icon-btn" aria-label="Close" onClick={onClose}><Icon name="close" /></button>
        </header>
        <div className="directory-bar">
          <button className="btn" disabled={creating || !listing?.parent} onClick={() => browse(listing!.parent!)}>↑ Up</button>
          <button className="btn" disabled={creating} onClick={() => browse(listing?.home ?? "")}>Home</button>
          <nav ref={trail} aria-label="Directory path">
            {listing && breadcrumbs(listing.path).map(({ name, path }) => (
              <button key={path} title={path} aria-current={path === listing.path ? "location" : undefined}
                disabled={creating} onClick={() => browse(path)}>{name}</button>
            ))}
          </nav>
        </div>
        <div className="directory-tools">
          <input type="text" placeholder="Filter folders" aria-label="Filter folders" spellCheck={false}
            value={filter} onChange={e => setFilter(e.target.value)} />
          <label><input type="checkbox" checked={request.hidden} disabled={creating}
            onChange={e => browse(listing?.path ?? request.path, e.target.checked)} /> Show hidden</label>
          <button className="btn" disabled={!listing?.can_create || name !== null}
            title={listing && !listing.can_create ? "No permission to create folders here" : undefined}
            onClick={() => setName("")}>+ New folder</button>
        </div>
        {name !== null && (
          <form onSubmit={create}>
            <input type="text" autoFocus disabled={creating} aria-label="Folder name" placeholder="Folder name"
              value={name} onChange={e => { setName(e.target.value); setError(""); }} />
            <button className="btn btn-primary" disabled={creating || !name.trim()}>{creating ? "Creating…" : "Create"}</button>
            <button type="button" className="btn" disabled={creating} onClick={() => { setName(null); setError(""); }}>Discard</button>
          </form>
        )}
        {error && <div role="alert">{error} {!listing && <button className="btn btn-sm" onClick={() => browse(request.path)}>Retry</button>}</div>}
        {listing?.requested_missing && <div role="status">Requested directory not found. Showing {listing.path} instead.</div>}
        {listing?.truncated && <div role="status">Only {listing.entries.length} of {listing.total_entries} folders loaded. Filtering covers loaded folders only.</div>}
        <div className="directory-list" aria-busy={!listing && !error}>
          {!listing && !error && <p>Loading folders…</p>}
          {entries?.length === 0 && <p>{query ? "No folders match this filter." : "No visible folders here."}</p>}
          {entries?.map(entry => (
            <button key={entry.path} disabled={!entry.readable || creating}
              title={entry.readable ? entry.path : "You don’t have permission to open this folder."}
              onClick={() => browse(entry.path)}>
              <Icon name="folder" />
              <span>{entry.name}</span>
              {entry.is_git_repo && <small className="directory-git">git</small>}
              {!entry.readable ? (
                <small>
                  <svg className="glyph" width="14" height="14" viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3M12 14v3" />
                  </svg> Locked
                </small>
              ) : !entry.writable && <small>Read only</small>}
              {entry.readable && <b aria-hidden="true">›</b>}
            </button>
          ))}
        </div>
        <footer>
          <div>
            <code title={listing?.path}>{listing?.path}</code>
            {listing && !listing.can_create && <span>Folder creation unavailable</span>}
          </div>
          <button className="btn" onClick={onClose}>Cancel</button>
          <button className="btn btn-primary" disabled={!listing || creating || name !== null}
            onClick={() => listing && onSelect(listing.path)}>Use this folder</button>
        </footer>
      </div>
    </dialog>
  );
}
