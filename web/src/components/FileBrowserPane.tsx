import { useCallback, useEffect, useRef, useState } from "react";
import { useToast } from "./toast";
import { api } from "../api";
import type { TerminalFile } from "../types";
import { FilePeekPane } from "./FilePeekPane";
import { Empty, errorText, Icon } from "./shared";

export function FileBrowserPane({ terminalId, active, pinned, onClose }: {
  terminalId: string;
  pinned?: { path: string; seq: number } | null;
  active: boolean;
  onClose: () => void;
}) {
  const [history, setHistory] = useState(["."]);
  const [file, setFile] = useState<TerminalFile>();
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const hasFile = useRef(false);
  const toast = useToast();
  const path = history[history.length - 1];
  const canGoBack = history.length > 1;

  const load = useCallback(async (target: string, action: "open" | "back" | "refresh") => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    setError("");
    try {
      const next = await api.getTerminalFile(terminalId, target, signal);
      if (signal.aborted) return;
      hasFile.current = true;
      setFile(next);
      if (action === "open") setHistory(paths => paths.at(-1) === target ? paths : [...paths, target]);
      if (action === "back") setHistory(paths => paths.slice(0, -1));
    } catch (e) {
      if (signal.aborted) return;
      toast("error", `Could not open ${target}. ${errorText(e)}`);
      if (action === "refresh") setError(errorText(e));
      // A failed link may have been the very first navigation.
      if (action === "open" && !hasFile.current) void load(".", "refresh");
    }
  }, [terminalId, toast]);

  const back = useCallback(() => {
    if (history.length > 1) void load(history[history.length - 2], "back");
  }, [history, load]);
  const refresh = () => load(path, "refresh");

  useEffect(() => {
    void load(pinned?.path ?? ".", pinned?.path ? "open" : "refresh");
    return () => request.current?.abort();
  }, [load, pinned?.path, pinned?.seq]);

  useEffect(() => {
    if (!active || !canGoBack) return;
    function escape(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      event.stopPropagation();
      back();
    }
    window.addEventListener("keydown", escape, true);
    return () => window.removeEventListener("keydown", escape, true);
  }, [active, canGoBack, back]);

  return (
    <section className="artifact-main" aria-label="Files">
      {file ? (
        // Reset preview/source mode when navigating to a line in Markdown or HTML.
        <FilePeekPane key={path} file={file} onOpenFile={next => load(next, "open")}
          onBack={canGoBack ? back : undefined} onRefresh={refresh} onClose={onClose} />
      ) : (
        <>
          <header className="artifact-head">
            {canGoBack && <button className="btn btn-sm" onClick={back}>← Back</button>}
            <h2>Files</h2>
            <button className="btn btn-ghost icon-btn" title="Close Files" aria-label="Close Files"
              onClick={onClose}><Icon name="close" /></button>
          </header>
          {error ? <Empty>Could not open {path}. {error} <button className="btn btn-sm" onClick={refresh}>Retry</button></Empty>
            : <Empty>Loading…</Empty>}
        </>
      )}
    </section>
  );
}
