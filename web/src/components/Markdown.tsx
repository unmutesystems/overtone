/**
 * Zero-dependency Markdown subset rendered to React elements. Input is never parsed as HTML,
 * so raw tags show up as text and only the URL schemes below become links or images.
 */
import { destination, isImagePath, pathLinks, withoutLineSuffix } from "./pathLinks";
import { CopyButton } from "./shared";
import { useState, type ReactNode } from "react";

const SAFE_LINK = /^(https?:\/\/|mailto:|#|\/(?![/\\]))/i;
const SAFE_IMAGE = /^(data:image\/(png|jpe?g|gif|webp|svg\+xml)[;,]|\/api\/artifacts\/)/i;

const INLINE =
  /(`+)([\s\S]*?[^`])\1(?!`)|!\[([^\]]*)\]\(((?:[^()\s]|\([^()\s]*\))+)\)|\[([^\]]+)\]\(((?:[^()\s]|\([^()\s]*\))+)\)|\*\*([\s\S]+?)\*\*|~~([\s\S]+?)~~|\*([^*\s](?:[^*]*[^*\s])?)\*|(https?:\/\/[^\s<>()"'\u3001\u3002\uff09\u300d]+)/;

type OpenFile = (path: string) => void;
type OpenArtifact = (artifactId: string) => void;

const ARTIFACT_ID_PATH = /^\/artifacts\/(art-\d{8}-\d{6}-[a-z0-9]+)\/?$/i;

export function parseArtifactId(href: string): string | null {
  const trimmed = href.trim();
  if (!trimmed) return null;
  const fromPath = (path: string) => ARTIFACT_ID_PATH.exec(path)?.[1] ?? null;
  if (trimmed.startsWith("#/")) return fromPath(trimmed.slice(1).split("?")[0]);
  if (trimmed.startsWith("/")) return fromPath(trimmed.split(/[?#]/)[0]);
  try {
    const url = new URL(trimmed);
    if (url.protocol !== "http:" && url.protocol !== "https:") return null;
    return fromPath(url.pathname) ?? fromPath(url.hash.replace(/^#/, "").split("?")[0]);
  } catch {
    return null;
  }
}

function fileButton(path: string, label: ReactNode, open: OpenFile, key: number) {
  return <button type="button" className="md-file" key={key} title={path} onClick={() => open(path)}>{label}</button>;
}

type ResolveImageUrl = (path: string) => string;
type CollectImage = (path: string, alt?: string, fallback?: string) => ReactNode;

function LocalImage({ src, path, alt, fallback, open }: {
  src: string;
  path: string;
  alt?: string;
  fallback?: string;
  open: OpenFile;
}) {
  // Keep the same img through load so even uncached files are fetched only once.
  const [status, setStatus] = useState<"loading" | "ready" | "failed">("loading");
  if (status === "failed") return fallback ?? null;
  return (
    <>
      {status === "loading" && fallback}
      <button type="button" hidden={status !== "ready"} className="md-image" title={path} onClick={() => open(path)}>
        <img src={src} alt={alt || path} onLoad={() => setStatus("ready")} onError={() => setStatus("failed")} />
      </button>
    </>
  );
}

function fileText(text: string, open: OpenFile, collect?: CollectImage, code = false): ReactNode {
  const parts: ReactNode[] = [];
  let end = 0;
  for (const { start, path, target } of pathLinks(text, code)) {
    collect?.(target);
    parts.push(text.slice(end, start), fileButton(target, path, open, start));
    end = start + path.length;
  }
  return end ? [...parts, text.slice(end)] : text;
}

function link(href: string, children: ReactNode, key: number, openArtifact?: OpenArtifact): ReactNode {
  if (!SAFE_LINK.test(href)) return <span key={key}>{children}</span>;
  const artifactId = openArtifact ? parseArtifactId(href) : null;
  if (artifactId && openArtifact) {
    return (
      <a
        key={key}
        href={`#/artifacts/${encodeURIComponent(artifactId)}`}
        onClick={(e) => {
          if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
          e.preventDefault();
          openArtifact(artifactId);
        }}
      >
        {children}
      </a>
    );
  }
  const external = !href.startsWith("#") && !href.startsWith("/");
  return (
    <a key={key} href={href} {...(external ? { target: "_blank", rel: "noopener noreferrer" } : {})}>
      {children}
    </a>
  );
}

function inline(text: string, open?: OpenFile, openArtifact?: OpenArtifact, collect?: CollectImage): ReactNode[] {
  const plain = (value: string) => open ? fileText(value, open, collect) : value;
  const out: ReactNode[] = [];
  let rest = text;
  let key = 0;
  for (let m = INLINE.exec(rest); m; m = INLINE.exec(rest)) {
    if (m.index) out.push(plain(rest.slice(0, m.index)));
    if (m[1]) out.push(<code key={key}>{open ? fileText(m[2], open, collect, true) : m[2]}</code>);
    else if (m[4]) {
      out.push(SAFE_IMAGE.test(m[4])
        ? <img key={key} src={m[4]} alt={m[3]} />
        : collect?.(destination(m[4]), m[3], m[0]) ?? m[0]);
    } else if (m[6]) {
      const href = m[6];
      const artifactId = openArtifact ? parseArtifactId(href) : null;
      const local = !artifactId && (/^file:\/\/\//i.test(href) || !/^(?:[a-z][\w+.-]*:(?!\d+(?:-\d+)?$)|[#?]|\/\/|\/api\/)/i.test(href));
      if (open && local) {
        const target = destination(href);
        collect?.(target);
        out.push(fileButton(target, inline(m[5]), open, key));
      } else {
        out.push(link(href, inline(m[5]), key, openArtifact));
      }
    } else if (m[7]) out.push(<strong key={key}>{inline(m[7], open, openArtifact, collect)}</strong>);
    else if (m[8]) out.push(<del key={key}>{inline(m[8], open, openArtifact, collect)}</del>);
    else if (m[9]) out.push(<em key={key}>{inline(m[9], open, openArtifact, collect)}</em>);
    else out.push(link(m[10], m[10], key, openArtifact));
    key += 1;
    rest = rest.slice(m.index + m[0].length);
  }
  if (rest) out.push(plain(rest));
  return out;
}

export interface MarkdownTaskItem {
  index: number;
  text: string;
  defaultChecked: boolean;
}

const FENCE = /^\s*(```+|~~~+)\s*([^\s`]*)/;
const HEADING = /^(#{1,6})\s+(.*)$/;
const HR = /^\s*([-*_])(\s*\1){2,}\s*$/;
const QUOTE = /^\s*>\s?/;
const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const TASK_PREFIX = /^\[([ xX])\]\s+(.*)$/;
const TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

/** Extract task-list items in the exact render order used by Markdown. */
export function extractMarkdownTasks(source: string): MarkdownTaskItem[] {
  const tasks: MarkdownTaskItem[] = [];
  const walk = (lines: string[], depth = 0) => {
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      let m: RegExpExecArray | null;
      if (!line.trim()) {
        i += 1;
      } else if ((m = FENCE.exec(line))) {
        const fence = m[1];
        for (i += 1; i < lines.length && !lines[i].trim().startsWith(fence); i += 1);
        i += 1;
      } else if (HEADING.test(line) || HR.test(line)) {
        i += 1;
      } else if (QUOTE.test(line) && depth < 6) {
        const body: string[] = [];
        for (; i < lines.length && QUOTE.test(lines[i]); i += 1) body.push(lines[i].replace(QUOTE, ""));
        walk(body, depth + 1);
      } else if (isTable(lines, i)) {
        for (i += 2; i < lines.length && lines[i].includes("|") && lines[i].trim(); i += 1);
      } else if ((m = ITEM.exec(line)) && depth < 6) {
        const indent = m[1].length;
        const ordered = /\d/.test(m[2]);
        while (i < lines.length) {
          const item = ITEM.exec(lines[i]);
          if (!item || item[1].length !== indent || /\d/.test(item[2]) !== ordered) break;
          const width = lines[i].length - item[3].length;
          const body: string[] = [];
          for (i += 1; i < lines.length; i += 1) {
            const spaces = lines[i].length - lines[i].trimStart().length;
            if (lines[i].trim() && spaces <= indent) break;
            body.push(lines[i].slice(Math.min(spaces, width)));
          }
          const task = TASK_PREFIX.exec(item[3]);
          if (task) {
            tasks.push({ index: tasks.length, text: task[2], defaultChecked: task[1] !== " " });
          }
          if (body.some((l) => l.trim())) walk(body, depth + 1);
        }
      } else {
        for (i += 1; i < lines.length && lines[i].trim() && !startsBlock(lines, i); i += 1);
      }
    }
  };
  walk(source.replace(/\r\n?/g, "\n").split("\n"));
  return tasks;
}

const cells = (line: string) =>
  line
    .trim()
    .replace(/^\||\|$/g, "")
    .split(/(?<!\\)\|/)
    .map((c) => c.trim().replace(/\\\|/g, "|"));

const isTable = (lines: string[], i: number) =>
  lines[i].includes("|") && i + 1 < lines.length && lines[i + 1].includes("-") && TABLE_RULE.test(lines[i + 1]);

const startsBlock = (lines: string[], i: number) =>
  [FENCE, HEADING, HR, QUOTE, ITEM].some((re) => re.test(lines[i])) || isTable(lines, i);

interface RenderCtx {
  taskCursor: number;
  onOpenFile?: OpenFile;
  resolveImageUrl?: ResolveImageUrl;
  onOpenArtifact?: OpenArtifact;
  checked?: Record<number, boolean>;
  onToggleTask?: (index: number, nextChecked: boolean) => void;
}

function blocks(lines: string[], ctx: RenderCtx, depth = 0): ReactNode[] {
  const renderInline = (text: string) => {
    const { onOpenFile, resolveImageUrl, onOpenArtifact } = ctx;
    if (!onOpenFile || !resolveImageUrl) return inline(text, onOpenFile, onOpenArtifact);

    // Explicit image syntax takes precedence over previews appended below the block.
    const previews = new Map<string, ReactNode>();
    const collect: CollectImage = (target, alt, fallback) => {
      if (!isImagePath(target)) return;
      const path = withoutLineSuffix(target);
      const src = resolveImageUrl(path);
      if (previews.get(src) === null) return fallback;
      const image = <LocalImage key={src} src={src} path={path} alt={alt} fallback={fallback} open={onOpenFile} />;
      previews.set(src, fallback ? null : image);
      if (fallback) return image;
    };
    const content = inline(text, onOpenFile, onOpenArtifact, collect);
    return [...content, ...previews.values()];
  };
  const out: ReactNode[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const key = i;
    let m: RegExpExecArray | null;
    if (!line.trim()) {
      i += 1;
    } else if ((m = FENCE.exec(line))) {
      const fence = m[1];
      const lang = m[2] || "";
      const body: string[] = [];
      for (i += 1; i < lines.length && !lines[i].trim().startsWith(fence); i += 1) body.push(lines[i]);
      i += 1;
      const code = body.join("\n");
      out.push(
        <div className="md-code" key={key}>
          <div className="md-code-head">
            <span className="md-code-lang mono">{lang}</span>
            <CopyButton text={code} />
          </div>
          <pre>
            <code>{code}</code>
          </pre>
        </div>
      );
    } else if ((m = HEADING.exec(line))) {
      const Tag = `h${m[1].length}` as "h1";
      out.push(<Tag key={key}>{renderInline(m[2])}</Tag>);
      i += 1;
    } else if (HR.test(line)) {
      out.push(<hr key={key} />);
      i += 1;
    } else if (QUOTE.test(line) && depth < 6) {
      const body: string[] = [];
      for (; i < lines.length && QUOTE.test(lines[i]); i += 1) body.push(lines[i].replace(QUOTE, ""));
      out.push(<blockquote key={key}>{blocks(body, ctx, depth + 1)}</blockquote>);
    } else if (isTable(lines, i)) {
      const head = cells(line);
      const rows: string[][] = [];
      for (i += 2; i < lines.length && lines[i].includes("|") && lines[i].trim(); i += 1) rows.push(cells(lines[i]));
      out.push(
        <div className="table-wrap" key={key}>
          <table>
            <thead>
              <tr>
                {head.map((c, n) => (
                  <th key={n}>{renderInline(c)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, r) => (
                <tr key={r}>
                  {head.map((_, n) => (
                    <td key={n}>{renderInline(row[n] ?? "")}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    } else if ((m = ITEM.exec(line)) && depth < 6) {
      const indent = m[1].length;
      const ordered = /\d/.test(m[2]);
      const start = ordered ? parseInt(m[2], 10) : undefined;
      const items: ReactNode[] = [];
      while (i < lines.length) {
        const item = ITEM.exec(lines[i]);
        if (!item || item[1].length !== indent || /\d/.test(item[2]) !== ordered) break;
        const width = lines[i].length - item[3].length;
        const body: string[] = [];
        // Deeper-indented lines (and blank lines between them) belong to this item.
        for (i += 1; i < lines.length; i += 1) {
          const spaces = lines[i].length - lines[i].trimStart().length;
          if (lines[i].trim() && spaces <= indent) break;
          body.push(lines[i].slice(Math.min(spaces, width)));
        }
        const task = TASK_PREFIX.exec(item[3]);
        let taskNode: ReactNode = null;
        if (task) {
          const taskIndex = ctx.taskCursor++;
          const isChecked = ctx.checked && taskIndex in ctx.checked ? ctx.checked[taskIndex] : task[1] !== " ";
          taskNode = ctx.onToggleTask ? (
            <label className="md-task">
              <input
                type="checkbox"
                checked={isChecked}
                onChange={(e) => ctx.onToggleTask!(taskIndex, e.target.checked)}
              />
              <span>{renderInline(task[2])}</span>
            </label>
          ) : (
            <>
              <input type="checkbox" checked={isChecked} readOnly disabled /> {renderInline(task[2])}
            </>
          );
        }
        items.push(
          <li key={items.length}>
            {task ? taskNode : renderInline(item[3])}
            {body.some((l) => l.trim()) && blocks(body, ctx, depth + 1)}
          </li>
        );
      }
      out.push(
        ordered ? (
          <ol key={key} start={start}>
            {items}
          </ol>
        ) : (
          <ul key={key}>{items}</ul>
        )
      );
    } else {
      const body = [line];
      for (i += 1; i < lines.length && lines[i].trim() && !startsBlock(lines, i); i += 1) body.push(lines[i]);
      out.push(
        <p key={key} className="pre">
          {renderInline(body.join("\n"))}
        </p>
      );
    }
  }
  return out;
}

export function Markdown({
  source,
  checked,
  onToggleTask,
  onOpenFile,
  resolveImageUrl,
  onOpenArtifact,
}: {
  source: string;
  onOpenFile?: OpenFile;
  resolveImageUrl?: ResolveImageUrl;
  onOpenArtifact?: OpenArtifact;
  checked?: Record<number, boolean>;
  onToggleTask?: (index: number, nextChecked: boolean) => void;
}) {
  const ctx: RenderCtx = { taskCursor: 0, checked, onToggleTask, onOpenFile, resolveImageUrl, onOpenArtifact };
  return <div className="md">{blocks(source.replace(/\r\n?/g, "\n").split("\n"), ctx)}</div>;
}
