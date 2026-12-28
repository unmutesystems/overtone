import { memo, useMemo, useState, type ReactNode } from "react";
import { Empty } from "./shared";

interface DiffLine {
  kind: "add" | "del" | "ctx" | "hunk" | "meta";
  text: string;
  oldNo?: number;
  newNo?: number;
}

export interface DiffFile {
  path: string;
  change: "added" | "deleted" | "renamed" | "modified";
  lines: DiffLine[];
  adds: number;
  dels: number;
}

export function parseDiff(diff: string): DiffFile[] {
  const files: DiffFile[] = [];
  let file: DiffFile | null = null;
  let oldNo = 0;
  let newNo = 0;
  let oldLeft = 0;
  let newLeft = 0;
  for (const text of diff.split("\n")) {
    // Hunk line counts decide what is content, so a removed "-- foo" line is never read as a header.
    if (file && (oldLeft > 0 || newLeft > 0)) {
      const mark = text[0];
      if (mark === "+") {
        file.lines.push({ kind: "add", text: text.slice(1), newNo: newNo++ });
        file.adds++;
        newLeft--;
        continue;
      }
      if (mark === "-") {
        file.lines.push({ kind: "del", text: text.slice(1), oldNo: oldNo++ });
        file.dels++;
        oldLeft--;
        continue;
      }
      if (mark === " " || text === "") {
        file.lines.push({ kind: "ctx", text: text.slice(1), oldNo: oldNo++, newNo: newNo++ });
        oldLeft--;
        newLeft--;
        continue;
      }
    }
    if (text.startsWith("diff --git ")) {
      const m = / b\/(.+)$/.exec(text);
      file = { path: m ? m[1] : text.slice(11), change: "modified", lines: [], adds: 0, dels: 0 };
      files.push(file);
      oldLeft = newLeft = 0;
      continue;
    }
    if (!file) continue;
    const hunk = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(text);
    if (hunk) {
      oldNo = Number(hunk[1]);
      oldLeft = Number(hunk[2] ?? 1);
      newNo = Number(hunk[3]);
      newLeft = Number(hunk[4] ?? 1);
      file.lines.push({ kind: "hunk", text });
    } else if (text.startsWith("new file")) file.change = "added";
    else if (text.startsWith("deleted file")) file.change = "deleted";
    else if (text.startsWith("rename to ")) {
      file.change = "renamed";
      file.path = text.slice(10);
    } else if (/^(Binary files|\\ No newline|\.\.\. \[diff truncated)/.test(text)) {
      file.lines.push({ kind: "meta", text });
    }
  }
  return files;
}

const KEYWORDS =
  "abstract|and|as|assert|async|await|break|case|catch|class|const|continue|def|default|del|do|elif|else|enum|except|export|extends|finally|fn|for|from|func|function|global|if|impl|implements|import|in|interface|is|lambda|let|match|mod|mut|new|not|or|package|pass|private|protected|pub|public|raise|readonly|return|self|static|struct|super|switch|this|throw|trait|try|type|typeof|use|var|void|while|with|yield|None|True|False|null|undefined|true|false";
const STRINGS = String.raw`"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|` + "`(?:\\\\.|[^`\\\\])*`";
const REST = String.raw`(\b\d[\w.]*\b)|\b(${KEYWORDS})\b`;
const SLASH = new RegExp(String.raw`(\/\/.*$|\/\*.*?(?:\*\/|$)|^\s*\*(?:\s.*)?$)|(${STRINGS})|${REST}`, "g");
const HASH = new RegExp(String.raw`((?:^|\s)#.*$)|(${STRINGS})|${REST}`, "g");
const SLASH_EXT = /\.(?:[cm]?[jt]sx?|s?css|less|go|rs|java|kt|swift|c|cc|cpp|h|hpp|cs|php)$/;
const HASH_EXT = /(?:\.(?:py|pyi|sh|bash|ya?ml|toml|rb|ini|cfg|conf)|Dockerfile|Makefile)$/;
const JSON_EXT = /\.jsonc?$/;
const CLASSES = ["hl-com", "hl-str", "hl-num", "hl-kw"];

/** Line-local highlighting: comments, strings, numbers, keywords. No multi-line state. */
function highlight(text: string, path: string): ReactNode {
  const re = SLASH_EXT.test(path) || JSON_EXT.test(path) ? SLASH : HASH_EXT.test(path) ? HASH : null;
  if (!re || text.length > 1000) return text;
  const out: ReactNode[] = [];
  let at = 0;
  for (const m of text.matchAll(re)) {
    const group = m.slice(1).findIndex((g) => g !== undefined);
    if (m.index > at) out.push(text.slice(at, m.index));
    out.push(
      <span key={m.index} className={CLASSES[group]}>
        {m[0]}
      </span>
    );
    at = m.index + m[0].length;
  }
  if (at < text.length) out.push(text.slice(at));
  return out;
}

const SIGN = { add: "+", del: "−", ctx: " ", hunk: "", meta: "" };
const COLLAPSE_OVER = 500;

const FileDiff = memo(function FileDiff({ file, anchor }: { file: DiffFile; anchor: string }) {
  const [open, setOpen] = useState(file.lines.length <= COLLAPSE_OVER);
  return (
    <section className="diff-file" id={anchor}>
      <button type="button" className="diff-file-head" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="caret">{open ? "▾" : "▸"}</span>
        <span className="mono diff-path">{file.path}</span>
        {file.change !== "modified" && <span className="tag">{file.change}</span>}
        <span className="mono diff-stat">
          <b className="plus">+{file.adds}</b> <b className="minus">−{file.dels}</b>
        </span>
      </button>
      {open && (
        <div className="diff-body">
          <div className="diff-lines">
            {file.lines.map((line, i) => (
              <div key={i} className={`dl dl-${line.kind}`}>
                <span className="ln">{line.oldNo}</span>
                <span className="ln">{line.newNo}</span>
                <span className="sign">{SIGN[line.kind]}</span>
                <code>{line.kind === "hunk" || line.kind === "meta" ? line.text : highlight(line.text, file.path)}</code>
              </div>
            ))}
          </div>
          {file.lines.length === 0 && <Empty>Only the file mode or name changed.</Empty>}
        </div>
      )}
    </section>
  );
});

export function DiffViewer({ diff }: { diff: string }) {
  const files = useMemo(() => parseDiff(diff), [diff]);
  // git errors come back in the same field; show them as they are.
  if (files.length === 0) return <pre className="raw">{diff}</pre>;
  const adds = files.reduce((n, f) => n + f.adds, 0);
  const dels = files.reduce((n, f) => n + f.dels, 0);
  return (
    <div className="diff">
      <div className="diff-index">
        <p className="note">
          {files.length} files <b className="plus">+{adds}</b> <b className="minus">−{dels}</b>
        </p>
        {files.map((f, i) => (
          <button
            key={f.path}
            type="button"
            className="diff-index-row mono"
            onClick={() => document.getElementById(`diff-${i}`)?.scrollIntoView({ block: "start" })}
          >
            <span className="diff-path">{f.path}</span>
            <b className="plus">+{f.adds}</b>
            <b className="minus">−{f.dels}</b>
          </button>
        ))}
      </div>
      {files.map((f, i) => (
        <FileDiff key={f.path} file={f} anchor={`diff-${i}`} />
      ))}
    </div>
  );
}
