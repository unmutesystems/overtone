import { useStatusToast, useToast } from "./toast";
import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { api, formatTime } from "../api";
import { FilePeekPane } from "./FilePeekPane";
import type { TerminalFile, TerminalTranscriptResponse, TranscriptMessage } from "../types";
import { Markdown } from "./Markdown";
import { computeStickyPrompt } from "./transcriptSticky";
import { Select } from "./Select";
import { Empty, errorText, Icon } from "./shared";

const PAGE_SIZE = 50;
function nearBottom(el: HTMLElement) {
  return el.scrollHeight - el.clientHeight - el.scrollTop < 64;
}

const MessageBody = memo(Markdown);

type MessageProps = {
  message: TranscriptMessage;
  resolveImageUrl: (path: string) => string;
  open: (path: string) => void;
  openArtifact?: (artifactId: string) => void;
};

function Message({ message, resolveImageUrl, open, openArtifact }: MessageProps) {
  const { role, model, timestamp, thinking, tools, content } = message;
  return (
    <article data-message-id={message.id} className={`transcript-message ${role}`}>
      <header>
        <strong>{role === "user" ? "You" : "Assistant"}</strong>
        {model && <span>{model}</span>}
        {timestamp && <time dateTime={timestamp}>{formatTime(timestamp)}</time>}
      </header>
      {thinking && (
        <details>
          <summary>Thinking</summary>
          <MessageBody onOpenFile={open} resolveImageUrl={resolveImageUrl} onOpenArtifact={openArtifact} source={thinking} />
        </details>
      )}
      {content && <MessageBody onOpenFile={open} resolveImageUrl={resolveImageUrl} onOpenArtifact={openArtifact} source={content} />}
      {!!tools?.length && (
        <footer>{[...new Set(tools)].map(tool => <span key={tool}>{tool}</span>)}</footer>
      )}
    </article>
  );
}

// 38px for the border, padding and header, plus three lines of Markdown.
const COMPACT_CONTENT_HEIGHT = 70;
const COMPACT_HEIGHT = COMPACT_CONTENT_HEIGHT + 38;

function useStickyPrompt(body: React.RefObject<HTMLDivElement | null>, data?: TerminalTranscriptResponse) {
  const bar = useRef<HTMLDivElement>(null);
  const [sticky, setSticky] = useState<{
    id: string; element: HTMLElement; offsetY: number; gutter: number;
  } | null>(null);

  useLayoutEffect(() => {
    const viewport = body.current;
    const log = viewport?.querySelector(".transcript-log");
    if (!data || !viewport || !log) {
      setSticky(null);
      return;
    }
    const users = [...log.querySelectorAll<HTMLElement>(":scope > article.user")];
    let frame = 0;
    function schedule() {
      if (!frame) frame = requestAnimationFrame(update);
    }
    const update = () => {
      frame = 0;
      const origin = viewport.getBoundingClientRect().top;
      const bounds = users.map(element => {
        const { top, bottom, height } = element.getBoundingClientRect();
        return { id: element.dataset.messageId!, top: top - origin, bottom: bottom - origin, height };
      });
      const result = computeStickyPrompt(bounds, COMPACT_HEIGHT, bar.current?.getBoundingClientRect().height ?? COMPACT_HEIGHT);
      if (!result) {
        setSticky(null);
        return;
      }
      const element = users.find(el => el.dataset.messageId === result.id)!;
      const gutter = viewport.offsetWidth - viewport.clientWidth;
      setSticky(prev => prev?.element === element && prev.offsetY === result.offsetY && prev.gutter === gutter
        ? prev : { ...result, element, gutter });
    };
    update();
    const observer = new ResizeObserver(schedule);
    observer.observe(viewport);
    observer.observe(log);
    if (bar.current) observer.observe(bar.current);
    viewport.addEventListener("scroll", schedule);
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      viewport.removeEventListener("scroll", schedule);
    };
  }, [body, data, sticky?.id]);

  return { bar, sticky, message: data?.messages.find(m => m.id === sticky?.id) };
}

function StickyPrompt({ message, resolveImageUrl, open, openArtifact, jump }: MessageProps & { jump: () => void }) {
  const [expanded, setExpanded] = useState(false);
  const [overflow, setOverflow] = useState(false);
  const content = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const el = content.current!;
    if (!expanded) el.scrollTop = 0;
    const measure = () => {
      const clipped = el.scrollHeight > (expanded ? COMPACT_CONTENT_HEIGHT : el.clientHeight);
      setOverflow(clipped);
      if (!clipped) setExpanded(false);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    if (el.firstElementChild) observer.observe(el.firstElementChild);
    return () => observer.disconnect();
  }, [expanded, message.content]);

  return (
    <>
      <header>
        <button type="button" onClick={jump} title="Jump to original message" aria-label="Jump to original message">
          <strong>You ↑</strong>
        </button>
        {overflow && (
          <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
            {expanded ? "Show less" : "Show more"}
          </button>
        )}
      </header>
      <div ref={content} className="transcript-prompt-content" style={{ maxHeight: expanded ? undefined : COMPACT_CONTENT_HEIGHT }}
        data-expanded={expanded} data-clipped={overflow && !expanded}>
        <MessageBody onOpenFile={open} resolveImageUrl={resolveImageUrl} onOpenArtifact={openArtifact} source={message.content} />
      </div>
    </>
  );
}

export function TranscriptPane({ terminalId, lastOutputAt, active, onOpenArtifact, onClose }: {
  terminalId: string;
  lastOutputAt: string;
  active: boolean;
  onOpenArtifact?: (artifactId: string) => void;
  onClose: () => void;
}) {
  const [conversationId, setConversationId] = useState<string>();
  const [limit, setLimit] = useState(PAGE_SIZE);
  const [data, setData] = useState<TerminalTranscriptResponse>();
  const [error, setError] = useState("");
  useStatusToast(active && error && `Could not load the conversation: ${error}`);
  const [following, setFollowing] = useState(true);
  const body = useRef<HTMLDivElement>(null);
  const refresh = useRef(() => {});
  const anchor = useRef<{ element: Element; top: number } | null>(null);
  const switching = !!conversationId && data?.conversation_id !== conversationId;

  const toast = useToast();
  const [peekStack, setPeekStack] = useState<TerminalFile[]>([]);
  const peek = peekStack.at(-1);
  const reading = active && !peek;
  const pendingFile = useRef<AbortController | null>(null);
  useEffect(() => () => pendingFile.current?.abort(), [terminalId, active]);

  const resolveImageUrl = useCallback((path: string) =>
    `/api/terminals/${encodeURIComponent(terminalId)}/file?path=${encodeURIComponent(path)}`, [terminalId]);

  const open = useCallback(async (path: string) => {
    pendingFile.current?.abort();
    const request = new AbortController();
    pendingFile.current = request;
    try {
      const file = await api.getTerminalFile(terminalId, path, request.signal);
      if (!request.signal.aborted) setPeekStack(stack => [...stack, file]);
    } catch (e) {
      if (!request.signal.aborted) toast("error", `Could not open ${path}: ${errorText(e)}`);
    }
  }, [terminalId, toast]);

  const back = useCallback(() => {
    pendingFile.current?.abort();
    setPeekStack(stack => stack.slice(0, -1));
  }, []);

  useEffect(() => {
    if (!active || !peek) return;
    function escape(e: KeyboardEvent) {
      if (e.key !== "Escape" || e.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      e.stopPropagation();
      back();
    }
    window.addEventListener("keydown", escape, true);
    return () => window.removeEventListener("keydown", escape, true);
  }, [active, peek, back]);

  // Leave the log mounted and suspend polling so a moving transcript window
  // cannot displace the reader's position while a file is open.
  useEffect(() => {
    if (!reading) return;
    let disposed = false;
    let busy = false;
    let pending = false;
    async function load() {
      if (disposed || document.hidden) return;
      if (busy) {
        pending = true;
        return;
      }
      busy = true;
      try {
        const next = await api.getTerminalTranscript(terminalId, { conversationId, limit });
        if (disposed) return;
        // Keep the first visible message in place when history is prepended or the tail window moves.
        const viewport = body.current;
        if (viewport && !nearBottom(viewport)) {
          const top = viewport.getBoundingClientRect().top;
          const element = [...viewport.querySelectorAll("article")].find(el => el.getBoundingClientRect().bottom > top);
          anchor.current = element ? { element, top: element.getBoundingClientRect().top } : null;
        }
        setData(next);
        setError("");
      } catch (e) {
        if (!disposed) setError(errorText(e));
      } finally {
        busy = false;
        if (pending) {
          pending = false;
          void load();
        }
      }
    }
    refresh.current = load;
    const timer = window.setInterval(load, 2500);
    document.addEventListener("visibilitychange", load);
    return () => {
      disposed = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", load);
    };
  }, [reading, terminalId, conversationId, limit]);

  useEffect(() => {
    if (reading) refresh.current();
  }, [reading, terminalId, conversationId, limit, lastOutputAt]);

  useLayoutEffect(() => {
    const viewport = body.current;
    if (!viewport || !active) return;
    const saved = anchor.current;
    anchor.current = null;
    if (following) viewport.scrollTop = viewport.scrollHeight;
    else if (saved?.element.isConnected) viewport.scrollTop += saved.element.getBoundingClientRect().top - saved.top;
  }, [data, following, active]);

  // Images can change the log height between transcript polls.
  useLayoutEffect(() => {
    const viewport = body.current;
    const log = viewport?.querySelector(".transcript-log");
    if (!viewport || !log || !active || !following) return;
    const observer = new ResizeObserver(() => { viewport.scrollTop = viewport.scrollHeight; });
    observer.observe(log);
    return () => observer.disconnect();
  }, [active, following, switching, data?.conversation_id, !!data?.messages.length]);

  const { bar, sticky, message } = useStickyPrompt(body, reading && !switching ? data : undefined);
  const jumpPosition = useRef<number | null>(null);

  function select(id: string) {
    setConversationId(id);
    setLimit(PAGE_SIZE);
    setError("");
    setFollowing(true);
  }

  return (
    <section className="artifact-main transcript" aria-label="Reader">
      <header className="artifact-head" inert={!!peek}>
        {data && data.conversations.length > 1 && (
          <Select label="Switch conversation" triggerIcon={<Icon name="list" />}
            value={conversationId ?? data.conversation_id ?? ""} onChange={select}
            options={data.conversations.map(c => ({ value: c.conversation_id, label: c.title || c.conversation_id }))} />
        )}
        <h2>{switching ? "Reader" : data?.title || "Reader"}</h2>
        <button type="button" className="btn btn-ghost icon-btn" title="Refresh" aria-label="Refresh"
          onClick={() => refresh.current()}><Icon name="refresh" /></button>
        <button type="button" className="btn btn-ghost icon-btn" title="Close Reader" aria-label="Close Reader"
          onClick={onClose}><Icon name="close" /></button>
      </header>
      <div className="transcript-viewport">
        <div className="artifact-body" ref={body} inert={!!peek} onScroll={({ currentTarget: el }) => {
          const jumped = jumpPosition.current === el.scrollTop;
          jumpPosition.current = null;
          if (!jumped) setFollowing(nearBottom(el));
        }}>
          {!data || switching ? (
            !error && <Empty>Loading conversation…</Empty>
          ) : data.messages.length === 0 ? (
            <Empty>No messages yet.</Empty>
          ) : (
            <div className="transcript-log" key={data.conversation_id}>
              {data.truncated && (
                <button type="button" className="btn btn-sm" onClick={() => {
                  setFollowing(false);
                  setLimit(n => n + PAGE_SIZE);
                }}>Load earlier messages</button>
              )}
              {data.messages.map(message => <Message resolveImageUrl={resolveImageUrl} open={open} openArtifact={onOpenArtifact} key={message.id} message={message} />)}
            </div>
          )}
        </div>
        {sticky && message && (
          <div ref={bar} className="transcript-message user transcript-prompt"
            style={{ right: 16 + sticky.gutter, transform: `translateY(${sticky.offsetY}px)` }}>
            <StickyPrompt key={message.id} message={message} resolveImageUrl={resolveImageUrl} open={open}
              openArtifact={onOpenArtifact} jump={() => {
                const viewport = body.current!;
                setFollowing(false);
                const delta = sticky.element.getBoundingClientRect().top - viewport.getBoundingClientRect().top;
                // Round toward the start so a fractional pixel cannot re-pin the prompt.
                viewport.scrollTop = Math.floor(viewport.scrollTop + delta);
                jumpPosition.current = viewport.scrollTop;
              }} />
          </div>
        )}
      </div>
      {!peek && !following && !switching && !!data?.messages.length && (
        <button type="button" className="btn btn-sm transcript-latest" onClick={() => setFollowing(true)}>
          Jump to latest
        </button>
      )}
      {peek && <FilePeekPane key={peekStack.length} file={peek} onOpenFile={open} onBack={back}
        onClose={() => {
          pendingFile.current?.abort();
          setPeekStack([]);
        }} />}
    </section>
  );
}
