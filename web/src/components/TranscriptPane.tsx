import { useStatusToast, useToast } from "./toast";
import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { api, formatTime } from "../api";
import { FilePeekPane } from "./FilePeekPane";
import type { TerminalFile, TerminalTranscriptResponse, TranscriptMessage } from "../types";
import { Markdown } from "./Markdown";
import { Select } from "./Select";
import { Empty, errorText, Icon } from "./shared";

const PAGE_SIZE = 50;
function nearBottom(el: HTMLElement) {
  return el.scrollHeight - el.clientHeight - el.scrollTop < 64;
}

const MessageBody = memo(Markdown);

function Message({
  message,
  resolveImageUrl,
  open,
  openArtifact,
}: {
  message: TranscriptMessage;
  resolveImageUrl: (path: string) => string;
  open: (path: string) => void;
  openArtifact?: (artifactId: string) => void;
}) {
  const { role, model, timestamp, thinking, tools, content } = message;
  return (
    <article className={`transcript-message ${role}`}>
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
      <div className="artifact-body" ref={body} inert={!!peek} onScroll={({ currentTarget: el }) => {
        setFollowing(nearBottom(el));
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
