import { useToast } from "./toast";
import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { api, type ArtifactUpload } from "../api";
import type { Artifact, ArtifactDecision } from "../types";
import { MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES, readBase64 } from "./artifactFiles";
import { errorText } from "./shared";

const MAX_FRAME_HEIGHT = 20_000;
const MIN_FRAME_HEIGHT = 80;

export function usesOvertoneApi(content: string): boolean {
  return /\bovertone\s*\??\.\s*(submit|uploadFile|getResponses)\b/.test(content);
}

/**
 * Runs inside the sandboxed frame. It is stringified into srcdoc, so it must stay self-contained.
 * The frame has an opaque origin, hence the "*" target; both sides check the source window and nonce.
 */
function bridge(nonce: string) {
  const host = window.parent;
  const waiting = new Map<number, { resolve: (v: unknown) => void; reject: (e: Error) => void }>();
  let seq = 0;
  const send = (type: string, data: Record<string, unknown>) =>
    host.postMessage({ ...data, overtone: nonce, type }, "*");
  const call = (type: string, data: Record<string, unknown>) =>
    new Promise((resolve, reject) => {
      const id = ++seq;
      waiting.set(id, { resolve, reject });
      try {
        send(type, { ...data, id });
      } catch (err) {
        waiting.delete(id);
        reject(err);
      }
    });
  window.addEventListener("message", (e) => {
    const m = e.data;
    if (e.source !== host || !m || m.overtone !== nonce) return;
    const entry = waiting.get(m.id);
    if (!entry) return;
    waiting.delete(m.id);
    if (m.ok) entry.resolve(m.result);
    else entry.reject(new Error(m.error));
  });

  let manual = false;
  let sent = 0;
  let viewport = 0;
  let excess = 0;
  const measure = () => {
    if (manual) return;
    const height = Math.ceil(document.documentElement.getBoundingClientRect().height);
    const nextExcess = height - window.innerHeight;
    // Content sized from the viewport (100vh etc.) would grow forever after each resize.
    const feedback = viewport !== window.innerHeight && nextExcess > 0 && nextExcess === excess;
    viewport = window.innerHeight;
    excess = nextExcess;
    if (feedback || height === sent) return;
    sent = height;
    send("resize", { height });
  };

  Object.defineProperty(window, "overtone", {
    value: Object.freeze({
      submit(payload: unknown, opts?: { decision?: string; comment?: string; files?: ArrayLike<File> }) {
        let json: unknown;
        try {
          const text = JSON.stringify(payload);
          json = text === undefined ? null : JSON.parse(text);
        } catch (err) {
          return Promise.reject(err);
        }
        if (json === null) return Promise.reject(new Error("submit() needs a JSON value"));
        return call("submit", {
          payload: json,
          decision: opts?.decision,
          comment: opts?.comment,
          files: Array.from(opts?.files ?? []),
        });
      },
      uploadFile: (file: Blob) => call("uploadFile", { file }),
      getResponses: () => call("getResponses", {}),
      resize(height?: number) {
        manual = typeof height === "number";
        if (manual) send("resize", { height });
        else {
          sent = 0;
          measure();
        }
      },
    }),
  });
  document.addEventListener("DOMContentLoaded", () => {
    const observer = new ResizeObserver(measure);
    observer.observe(document.documentElement);
    if (document.body) observer.observe(document.body);
    measure();
  });
  document.currentScript?.remove();
}

/** connect-src 'none' and no allow-same-origin: the frame reaches Overtone only through postMessage. */
function frameDocument(content: string, nonce: string): string {
  return `<!doctype html><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'">
<style>body{margin:16px;font:14px/1.6 system-ui,sans-serif;color:#111;background:#fff}svg,img{max-width:100%;height:auto}</style>
<script>(${bridge.toString()})(${JSON.stringify(nonce)})</script>
${content}`;
}

// crypto.randomUUID needs a secure context, which a plain-http LAN address is not.
function newNonce(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function toUpload(file: unknown): Promise<ArtifactUpload> {
  if (!(file instanceof Blob)) throw new Error("Expected a File or Blob");
  const name = file instanceof File ? file.name : "blob";
  if (file.size > MAX_FILE_BYTES) throw new Error(`${name} exceeds 10 MiB.`);
  const named = file instanceof File ? file : new File([file], name, { type: file.type });
  return { filename: name, content_type: file.type, data_base64: await readBase64(named) };
}

export function HtmlRuntime({
  artifact,
  onResponded,
  onApiUse,
}: {
  artifact: Artifact;
  onResponded: (a: Artifact) => void;
  onApiUse: () => void;
}) {
  const id = artifact.artifact_id;
  const frame = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState<number | null>(null);
  const toast = useToast();
  const { nonce, srcDoc } = useMemo(() => {
    const nonce = newNonce();
    return { nonce, srcDoc: frameDocument(artifact.content, nonce) };
  }, [artifact.content]);

  // Layout effect: listening before the frame's first script can post.
  useLayoutEffect(() => {
    const run = async (m: Record<string, unknown>): Promise<unknown> => {
      if (m.type === "getResponses") return (await api.getArtifact(id)).responses;
      if (m.type === "uploadFile") return api.uploadArtifactFile(id, await toUpload(m.file));
      if (m.type !== "submit") throw new Error("unknown request");
      const files = Array.isArray(m.files) ? (m.files as File[]) : [];
      if (files.length > MAX_FILES) throw new Error(`Attach up to ${MAX_FILES} files.`);
      if (files.reduce((sum, f) => sum + f.size, 0) > MAX_TOTAL_BYTES) throw new Error("Attachments cannot exceed 25 MiB in total.");
      const updated = await api.addArtifactResponse(id, {
        decision: m.decision as ArtifactDecision | undefined,
        comment: typeof m.comment === "string" ? m.comment : "",
        payload: m.payload,
        attachments: await Promise.all(files.map(toUpload)),
      });
      onResponded(updated);
      return updated.responses[updated.responses.length - 1];
    };

    const onMessage = (e: MessageEvent) => {
      const target = frame.current?.contentWindow;
      const m = e.data;
      if (!target || e.source !== target || !m || m.overtone !== nonce) return;
      if (m.type === "resize") {
        if (Number.isFinite(m.height) && m.height > 0) setHeight(Math.min(MAX_FRAME_HEIGHT, Math.max(MIN_FRAME_HEIGHT, m.height)));
        return;
      }
      onApiUse();
      const reply = (body: Record<string, unknown>) => target.postMessage({ ...body, overtone: nonce, id: m.id }, "*");
      run(m).then(
        (result) => {
          reply({ ok: true, result });
          if (m.type === "uploadFile") toast("info", "File uploaded.");
          if (m.type === "submit") toast("info", "Response sent.");
        },
        (err) => {
          reply({ ok: false, error: errorText(err) });
          toast("error", errorText(err));
        }
      );
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [id, nonce, onResponded, onApiUse, toast]);

  return (
    <>
      <div className={height === null ? "artifact-frame" : "artifact-frame auto"} style={height === null ? undefined : { height: height + 2 }}>
        <iframe ref={frame} sandbox="allow-scripts allow-forms" title={artifact.title} srcDoc={srcDoc} />
      </div>
    </>
  );
}
