import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { TerminalFile } from "../types";
import { Markdown } from "./Markdown";
import { Icon } from "./shared";

const HTML_POLICY = `<!doctype html><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; form-action 'none'; base-uri 'none'">`;

const MAX_HIGHLIGHT_BYTES = 250 * 1024;

function Source({ file }: { file: TerminalFile }) {
  const { name, size, line_start: start, line_end: end } = file;
  const text = file.text ?? "";
  const lines = useMemo(() => text.split(/\r?\n/), [text]);
  const [highlighted, setHighlighted] = useState<{ name: string; text: string; rows: ReactNode[][] }>();
  useEffect(() => {
    if (!text || size > MAX_HIGHLIGHT_BYTES || lines.length > 5000) return;
    let active = true;
    import("./codeHighlight").then(({ highlightLines }) => {
      if (!active) return;
      const rows = highlightLines(name, text);
      if (rows?.length === lines.length) setHighlighted({ name, text, rows });
    }).catch(() => {
      // Keep the plain source visible if loading or tokenization fails.
    });
    return () => { active = false; };
  }, [name, size, text, lines]);

  const first = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    first.current?.scrollIntoView({ block: "center" });
  }, [start, name, text]);
  const rows = highlighted?.name === name && highlighted.text === text ? highlighted.rows : lines;
  return (
    <div className="peek-code">
      {rows.map((line, index) => {
        const n = index + 1;
        const highlight = start && n >= start && n <= (end ?? start);
        return (
          <div key={n} ref={n === start ? first : undefined} className={highlight ? "highlight" : undefined}>
            <span className="peek-ln" aria-hidden="true">{n}</span>{line}
          </div>
        );
      })}
    </div>
  );
}

function Preview({ file, open }: { file: TerminalFile; open: (path: string) => void }) {
  const { name, raw_url: url, text } = file;
  switch (file.kind) {
    case "image":
      return <img className="peek-media" src={url} alt={name} />;
    case "video":
      return <video className="peek-media" controls src={url} />;
    case "audio":
      return <audio className="peek-media" controls src={url} />;
    case "pdf":
      return <iframe title={name} src={url} />;
    case "html":
      return <iframe title={name} sandbox="allow-scripts allow-forms" srcDoc={HTML_POLICY + (text ?? "")} />;
    case "markdown": {
      const parent = file.path.slice(0, file.path.lastIndexOf("/") + 1);
      const resolve = (path: string) => /^(?:\/|~\/|file:\/\/)/i.test(path) ? path : parent + path;
      const endpoint = url.split("?")[0];
      return <Markdown source={text ?? ""} onOpenFile={path => open(resolve(path))}
        resolveImageUrl={path => `${endpoint}?path=${encodeURIComponent(resolve(path))}`} />;
    }
    case "text":
      return <Source file={file} />;
    case "directory":
      return file.entries?.length ? file.entries.map(entry => (
        <button type="button" className="peek-entry" key={entry.path} onClick={() => open(entry.path)}>
          <span>{entry.name}{entry.is_dir && "/"}</span>
          <small>{entry.is_dir ? "Folder" : entry.size != null && `${entry.size.toLocaleString()} bytes`}</small>
        </button>
      )) : <p className="dim">Empty folder</p>;
    case "binary":
      return (
        <div className="peek-binary">
          <strong>{name}</strong>
          <span>{file.mime_type} · {file.size.toLocaleString()} bytes</span>
          <a className="btn" download href={file.download_url}>Download</a>
        </div>
      );
  }
}

function Breadcrumbs({ path, open }: { path: string; open: (path: string) => void }) {
  const root = path.startsWith("/") ? "/" : path === "~" || path.startsWith("~/") ? "~" : ".";
  const parts = path.split("/").filter(Boolean);
  if (parts[0] === root) parts.shift();
  const segments = [root, ...parts];
  return (
    <nav className="peek-crumbs" aria-label="File path" title={path}>
      {segments.map((segment, index) => {
        const ancestor = root === "/" ? "/" + parts.slice(0, index).join("/") : segments.slice(0, index + 1).join("/");
        return (
          <Fragment key={ancestor}>
            {index > 0 && !(root === "/" && index === 1) && <span aria-hidden="true">/</span>}
            {index === segments.length - 1 ? <span aria-current="location">{segment}</span> : (
              <button type="button" className="peek-crumb" title={ancestor} onClick={() => open(ancestor)}>
                {segment}
              </button>
            )}
          </Fragment>
        );
      })}
    </nav>
  );
}

export function FilePeekPane({ file, onOpenFile, onBack, onClose, onRefresh }: {
  file: TerminalFile;
  onOpenFile: (path: string) => void;
  onBack?: () => void;
  onRefresh?: () => void;
  onClose: () => void;
}) {
  const closeLabel = onRefresh ? "Close Files" : "Close file preview";
  const toggle = file.kind === "html" || file.kind === "markdown";
  const [source, setSource] = useState(toggle && !!file.line_start);
  return (
    <section className="file-peek" aria-label="File preview">
      <header className="artifact-head peek-head">
        <div className="peek-head-row">
          {onBack && <button type="button" className="btn btn-sm" autoFocus onClick={onBack}>← Back</button>}
          <h2 title={file.name}>{file.name}</h2>
          <div className="peek-actions">
            {file.kind !== "directory" && (
              <a className="btn btn-ghost icon-btn" download href={file.download_url} title="Download" aria-label="Download">
                <Icon name="download" />
              </a>
            )}
            {onRefresh && (
              <button type="button" className="btn btn-ghost icon-btn" title="Refresh" aria-label="Refresh" onClick={onRefresh}>
                <Icon name="refresh" />
              </button>
            )}
            <button type="button" className="btn btn-ghost icon-btn" title={closeLabel} aria-label={closeLabel} onClick={onClose}>
              <Icon name="close" />
            </button>
          </div>
        </div>
        <div className="peek-subbar">
          <Breadcrumbs path={file.display_path} open={onOpenFile} />
          {toggle && (
            <div className="peek-mode" role="group" aria-label="View">
              <button type="button" className="btn btn-sm" aria-pressed={!source} onClick={() => setSource(false)}>Preview</button>
              <button type="button" className="btn btn-sm" aria-pressed={source} onClick={() => setSource(true)}>Source</button>
            </div>
          )}
        </div>
      </header>
      {file.truncated && <small className="peek-warning">Preview truncated</small>}
      <div className="peek-body" key={source ? "source" : "preview"}>
        {source ? <Source file={file} /> : <Preview file={file} open={onOpenFile} />}
      </div>
    </section>
  );
}
