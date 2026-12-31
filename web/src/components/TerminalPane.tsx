import { createPortal } from "react-dom";
import { useEffect, useRef, useState } from "react";
import { FitAddon } from "@xterm/addon-fit";
import { Unicode11Addon } from "@xterm/addon-unicode11";
import { WebLinksAddon } from "@xterm/addon-web-links";
import { WebglAddon } from "@xterm/addon-webgl";
import { pathLinks } from "./pathLinks";
import { captureOutput, plainText, type ShellOutput } from "./shellWriteback";
import { ALT_SCREEN_RESTORE, bounceCols, isBrokenReplay } from "./terminalReplay";
import { parseArtifactId } from "./Markdown";
import { resolvedTheme, subscribeTheme } from "./theme";
import { Terminal, type ILinkProvider, type ILink, type ITheme } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { api } from "../api";
import type { TerminalMessage, TerminalSession } from "../types";

const palettes: Record<"light" | "dark", ITheme> = {
  dark: {
    background: "#0a0e16",
    foreground: "#dce4f0",
    cursor: "#38bdf8",
    cursorAccent: "#0a0e16",
    selectionBackground: "rgba(56, 189, 248, 0.24)",
    selectionInactiveBackground: "rgba(56, 189, 248, 0.14)",
    black: "#1b2434",
    red: "#f87171",
    green: "#4ade80",
    yellow: "#fbbf24",
    blue: "#60a5fa",
    magenta: "#c084fc",
    cyan: "#22d3ee",
    white: "#cbd5e1",
    brightBlack: "#5c6d87",
    brightRed: "#fca5a5",
    brightGreen: "#86efac",
    brightYellow: "#fde047",
    brightBlue: "#93c5fd",
    brightMagenta: "#d8b4fe",
    brightCyan: "#67e8f9",
    brightWhite: "#f8fafc",
  },
  light: {
    background: "#fbfcfe",
    foreground: "#192537",
    cursor: "#00669b",
    cursorAccent: "#fbfcfe",
    selectionBackground: "rgba(0, 110, 190, 0.20)",
    selectionInactiveBackground: "rgba(0, 110, 190, 0.12)",
    black: "#141c29",
    red: "#ad2034",
    green: "#12633a",
    yellow: "#795000",
    blue: "#184da4",
    magenta: "#772998",
    cyan: "#00616c",
    white: "#596679",
    brightBlack: "#617084",
    brightRed: "#c32938",
    brightGreen: "#007644",
    brightYellow: "#925900",
    brightBlue: "#0064c5",
    brightMagenta: "#9431ba",
    brightCyan: "#00737d",
    brightWhite: "#ffffff",
  },
};

export interface TerminalHandle {
  /** Writes text to the PTY as a paste. False when the socket is not connected. */
  paste: (text: string) => boolean;
  captureOutput: () => ShellOutput;
  submit: (text: string) => Promise<boolean>;
  focus: () => void;
}

type Connection = "connecting" | "open" | "reconnecting" | "exited" | "gone";

const PING_MS = 30_000;
const RESIZE_DEBOUNCE_MS = 80;
/** Without a gap the two SIGWINCHs of a resize bounce can merge, and the TUI sees an unchanged size. */
const RESIZE_BOUNCE_MS = 50;
const MAX_BACKOFF_MS = 15_000;
const IS_MAC = /Mac|iP(hone|ad|od)/.test(navigator.platform);
const FONT =
  'ui-monospace, "JetBrains Mono", "SF Mono", "Cascadia Mono", Menlo, Consolas, "Noto Sans Mono", "DejaVu Sans Mono", "Noto Sans Mono CJK JP", monospace';
/** Answers xterm.js gives to terminal queries (DA, DSR, DECRQM, OSC colors, DCS). */
const QUERY_REPLY = /^(\x1b\[[?>]?[\d;]*(R|c|n|\$y)|\x1b\][\s\S]*(\x07|\x1b\\)|\x1bP[\s\S]*\x1b\\)$/;

/**
 * Keeps Chrome from taking keys the TUIs (agy / claude / codex) use.
 * Returning false means xterm.js ignores the event.
 */
function keyHandler(term: Terminal, send: (data: string) => void) {
  const copy = () => {
    navigator.clipboard.writeText(term.getSelection()).catch((e) => console.warn(e));
  };
  // Track Alt+letter keydowns seen inside this terminal. On Windows Edge/Chrome, a browser/OS
  // accelerator (e.g. Alt+M) can swallow keydown while still delivering keyup with altKey=true;
  // synthesizing the Meta sequence on that orphaned keyup recovers the shortcut cleanly.
  let altActive = false;
  const altDownLetters = new Set<string>();
  return (e: KeyboardEvent): boolean => {
    const down = e.type === "keydown";
    const up = e.type === "keyup";
    // Prevent Windows/Linux Chrome from stealing focus to the browser menu bar on Alt press/release
    // (e.g. during Alt+M, Alt+], or Alt+Click on terminal links).
    if (e.key === "Alt") {
      if (down) {
        altActive = true;
        altDownLetters.clear();
      } else if (up) {
        altActive = false;
        altDownLetters.clear();
      }
      if (!IS_MAC && !e.ctrlKey && !e.metaKey && !e.getModifierState("AltGraph")) {
        e.preventDefault();
        return true;
      }
    }
    // Leave AltGraph and composing Alt+letters to the browser. In particular,
    // xterm can translate a normal A-Z keyCode into ESC even while composing.
    if (e.altKey && (e.isComposing || e.getModifierState("AltGraph"))) return !down;
    if (e.isComposing) return true;
    // Japanese IMEs may report Process/229 outside composition. xterm needs
    // a legacy A-Z keyCode for Meta, so use the physical key in that case.
    if (e.altKey && !e.metaKey && !e.ctrlKey) {
      const letter = /^[a-z]$/i.test(e.key) ? e.key : /^Key[A-Z]$/.test(e.code) ? e.code.slice(3) : "";
      const yen = IS_MAC && e.code === "IntlYen";
      if (yen || letter) {
        e.preventDefault();
        const keyId = letter.toLowerCase();
        if (down) {
          if (keyId) altDownLetters.add(keyId);
          send(yen ? "\\" : "\x1b" + (e.shiftKey ? letter.toUpperCase() : keyId));
        } else if (up && keyId) {
          if (altDownLetters.has(keyId)) {
            altDownLetters.delete(keyId);
          } else if (altActive) {
            send("\x1b" + (e.shiftKey ? letter.toUpperCase() : keyId));
          }
        }
        return false;
      }
      // Keep browser menu/accelerators from intercepting other Alt combos (Alt+Enter, Alt+Backspace, etc.)
      // while leaving Japanese IME mode keys untouched.
      if (!/^(Zenkaku|Hankaku|KanjiMode|Alphanumeric|KanaMode|Romaji|Process)$/.test(e.key)) {
        e.preventDefault();
      }
    }
    if (e.keyCode === 229) return true;

    if (e.key === "Enter" && e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey) {
      // Also swallow keypress, which would otherwise send a plain CR.
      e.preventDefault();
      if (down) send("\x1b[13;2u");
      return false;
    }
    const isC = e.code === "KeyC" || e.key.toLowerCase() === "c" || e.keyCode === 67;
    if (isC && !e.altKey) {
      const explicit = IS_MAC ? e.metaKey && !e.ctrlKey : e.ctrlKey && e.shiftKey;
      // Outside macOS, Ctrl+C copies a selection once and interrupts otherwise.
      const implicit = !IS_MAC && e.ctrlKey && !e.shiftKey && !e.metaKey;
      if ((explicit || implicit) && term.hasSelection()) {
        e.preventDefault();
        if (down) {
          copy();
          if (implicit) term.clearSelection();
        }
        return false;
      }
      if (explicit && !IS_MAC) {
        e.preventDefault(); // Chrome's element inspector
        return false;
      }
    }
    // Leave the default action alone so that the browser raises a `paste` event.
    // Match key/keyCode too: synthetic pastes (e.g. Typeless via SendInput with wScan=0) omit `e.code`.
    const isV = e.code === "KeyV" || e.key.toLowerCase() === "v" || e.key === "\x16" || e.keyCode === 86;
    if (!IS_MAC && ((isV && e.ctrlKey && !e.altKey && !e.metaKey) || (e.key === "Insert" && e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey))) {
      return false;
    }
    const modified = e.shiftKey || e.altKey || e.ctrlKey;
    if (!e.metaKey && (e.key === "Tab" || (modified && e.key.startsWith("Arrow")))) e.preventDefault();
    return true;
  };
}

function fileLinkProvider(term: Terminal, open: (event: MouseEvent, path: string) => void): ILinkProvider {
  return {
    provideLinks(y, callback) {
      const buffer = term.buffer.active;
      let first = y - 1;
      while (first > 0 && buffer.getLine(first)?.isWrapped) first--;

      // Regex offsets count UTF-16 units. Each unit of a combined character
      // points to the same cell, including both columns of a wide glyph.
      const cells: { x: number; y: number; width: number }[] = [];
      const cell = buffer.getNullCell();
      let text = "";
      for (let row = first; row < buffer.length; row++) {
        const line = buffer.getLine(row)!;
        const wraps = buffer.getLine(row + 1)?.isWrapped;
        for (let col = 0; col < term.cols; col++) {
          if (!line.getCell(col, cell)) break;
          const width = cell.getWidth();
          if (!width) continue;
          // A wide character wrapping at the last column leaves a null cell.
          if (wraps && col === term.cols - 1 && !cell.getChars()) continue;
          const chars = cell.getChars() || " ";
          const position = { x: col + 1, y: row + 1, width };
          for (let i = 0; i < chars.length; i++) cells.push(position);
          text += chars;
        }
        if (!wraps) break;
      }

      const links: ILink[] = [];
      for (const { start, path, target } of pathLinks(text)) {
        const a = cells[start];
        const b = cells[start + path.length - 1];
        if (y < a.y || y > b.y) continue;
        links.push({
          text: path,
          range: { start: { x: a.x, y: a.y }, end: { x: b.x + b.width - 1, y: b.y } },
          activate: (event) => open(event, target),
        });
      }
      callback(links);
    },
  };
}

export function TerminalPane({
  session,
  active,
  fresh,
  statusHost,
  onHandle,
  onExit,
  onClose,
  onOpenArtifact,
  onOpenFile,
}: {
  session: TerminalSession;
  active: boolean;
  /** Created by this tab and not attached yet: its first output is live, not a replay. */
  fresh: Set<string>;
  statusHost: HTMLElement | null;
  onHandle: (id: string, handle: TerminalHandle | null) => void;
  onClose: (id: string) => void;
  onExit: (id: string, exitCode: number | null) => void;
  onOpenFile?: (path: string) => void;
  onOpenArtifact?: (artifactId: string) => void;
}) {
  const id = session.terminal_id;
  const host = useRef<HTMLDivElement>(null);
  const reveal = useRef<() => void>(() => {});
  const [connection, setConnection] = useState<Connection>("connecting");
  const [problem, setProblem] = useState("");
  const closeAfter = useRef(0);
  const [exitCode, setExitCode] = useState(session.exit_code);
  const latest = useRef({ session, onHandle, onExit, onOpenArtifact, onOpenFile });
  useEffect(() => {
    latest.current = { session, onHandle, onExit, onOpenArtifact, onOpenFile };
  });

  useEffect(() => {
    const el = host.current;
    if (!el) return;
    const openFile = (path: string) => latest.current.onOpenFile?.(path);
    const swallowAltUp = (event: MouseEvent) => {
      if (IS_MAC || !event.altKey) return;
      const onUp = (k: KeyboardEvent) => {
        if (k.key === "Alt") {
          k.preventDefault();
          window.removeEventListener("keyup", onUp, true);
        }
      };
      window.addEventListener("keyup", onUp, true);
      window.setTimeout(() => window.removeEventListener("keyup", onUp, true), 2000);
    };
    const activate = (event: MouseEvent, uri: string) => {
      swallowAltUp(event);
      if (/^file:\/\/(?:localhost)?\//i.test(uri)) {
        let path: string;
        try {
          const url = new URL(uri);
          path = decodeURIComponent(url.pathname) + url.hash;
        } catch {
          return;
        }
        openFile(path);
        return;
      }
      if (!/^https?:\/\//i.test(uri)) return;
      const artifactId = parseArtifactId(uri);
      if (artifactId && latest.current.onOpenArtifact) {
        latest.current.onOpenArtifact(artifactId);
        return;
      }
      window.open(uri, "_blank", "noopener,noreferrer");
    };
    const term = new Terminal({
      linkHandler: { allowNonHttpProtocols: true, activate },
      allowProposedApi: true,
      cursorBlink: true,
      cursorStyle: "bar",
      cursorWidth: 2,
      fontFamily: FONT,
      fontSize: 13.5,
      lineHeight: 1.2,
      fontWeight: "400",
      fontWeightBold: "600",
      macOptionIsMeta: true,
      macOptionClickForcesSelection: true,
      scrollback: 10_000,
      theme: palettes[resolvedTheme()],
      minimumContrastRatio: 4.5,
    });
    const unsubscribeTheme = subscribeTheme(() => {
      term.options.theme = palettes[resolvedTheme()];
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.loadAddon(new Unicode11Addon());
    term.unicode.activeVersion = "11";
    term.loadAddon(new WebLinksAddon(activate));
    term.registerLinkProvider(fileLinkProvider(term, (event, path) => {
      swallowAltUp(event);
      openFile(path);
    }));
    term.open(el);
    try {
      const webgl = new WebglAddon();
      webgl.onContextLoss(() => webgl.dispose());
      term.loadAddon(webgl);
    } catch (e) {
      console.warn("WebGL renderer unavailable", e);
    }

    let socket: WebSocket | null = null;
    let retry: number | undefined;
    let resizeTimer: number | undefined;
    let attempts = 0;
    let disposed = false;
    let exited = false;
    let received = false;
    let replaying = false;
    let bounceTimer: number | undefined;
    /** A replay ended while the pane was hidden; the TUI is asked to redraw once it is shown. */
    let redrawPending = false;
    /** A broken replay that was not shown, kept in case the session turns out to have exited. */
    let skipped: Uint8Array<ArrayBuffer> | null = null;

    const isOpen = () => socket?.readyState === WebSocket.OPEN;
    const sendJson = (message: object) => {
      if (isOpen()) socket!.send(JSON.stringify(message));
    };
    const sendBytes = (bytes: Uint8Array<ArrayBuffer>) => {
      if (isOpen() && !exited) socket!.send(bytes);
    };
    const send = (data: string) => sendBytes(new TextEncoder().encode(data));
    const sendBracketedPaste = (text: string) => {
      const normalized = text.replace(/\r\n/g, "\r").replace(/\n/g, "\r").replace(/\x1b\[201~/g, "");
      send(`\x1b[200~${normalized}\x1b[201~`);
    };

    term.attachCustomKeyEventHandler(keyHandler(term, send));
    term.onData((data) => {
      // Replayed history can contain old queries; answering them again would type junk into the TUI.
      if (!(replaying && QUERY_REPLY.test(data))) send(data);
    });
    term.onBinary((data) => sendBytes(Uint8Array.from(data, (c) => c.charCodeAt(0))));
    const sendSize = (cols = term.cols) => sendJson({ type: "resize", cols, rows: term.rows });
    term.onResize(() => sendSize());

    // Replays past 128 KiB (or RIS on reconnect) drop the TUI's initial DECSET 2004, which would make
    // xterm.js turn pasted newlines into bare CRs that submit the prompt mid-paste. Always wrap multiline
    // pastes in bracketed paste for agent TUIs (and whenever the terminal has bracketed paste enabled).
    const onPaste = (e: ClipboardEvent) => {
      if (e.clipboardData?.files.length) return;
      const text = e.clipboardData?.getData("text/plain");
      if (!text) return;
      const useBracketed = term.modes.bracketedPasteMode || latest.current.session.preset !== "shell";
      if (!useBracketed || !/[\r\n]/.test(text)) return;
      e.preventDefault();
      e.stopPropagation();
      sendBracketedPaste(text);
    };
    el.addEventListener("paste", onPaste, true);

    const isVisible = () => el.clientWidth > 0 && el.clientHeight > 0;
    const hasExited = () => exited || latest.current.session.status === "exited";

    const endBounce = () => {
      if (bounceTimer === undefined) return;
      window.clearTimeout(bounceTimer);
      bounceTimer = undefined;
      sendSize();
    };
    /** Makes a full-screen TUI repaint after a replay by changing the PTY's width for a moment. */
    const requestRedraw = () => {
      redrawPending = false;
      if (!isOpen() || hasExited() || term.buffer.active.type !== "alternate") return;
      if (!isVisible()) {
        redrawPending = true;
        return;
      }
      window.clearTimeout(bounceTimer);
      sendSize(bounceCols(term.cols));
      bounceTimer = window.setTimeout(endBounce, RESIZE_BOUNCE_MS);
    };

    const refit = () => {
      // A hidden pane has no size; fitting it would shrink the PTY.
      if (!isVisible()) return;
      fit.fit();
      if (redrawPending) requestRedraw();
    };

    const connect = () => {
      const ws = new WebSocket(api.terminalSocketUrl(id));
      ws.binaryType = "arraybuffer";
      socket = ws;
      let firstFrame = true;
      redrawPending = false;
      skipped = null;
      ws.onopen = () => {
        attempts = 0;
        setConnection("open");
        setProblem("");
        refit();
        sendSize();
      };
      ws.onmessage = (event: MessageEvent<ArrayBuffer | string>) => {
        if (typeof event.data !== "string") {
          // The server replays history on every attach, so start from a clean screen (RIS).
          if (firstFrame && received) term.write("\x1bc");
          const replay = firstFrame && !fresh.has(id);
          if (replay) replaying = true;
          firstFrame = false;
          received = true;
          fresh.delete(id);
          const data = new Uint8Array(event.data);
          skipped = null;
          if (!replay) {
            term.write(data);
            return;
          }
          const broken = isBrokenReplay(latest.current.session.preset, hasExited(), data);
          if (broken) skipped = data;
          term.write(broken ? ALT_SCREEN_RESTORE : data, () => {
            replaying = false;
            if (!disposed && socket === ws) requestRedraw();
          });
          return;
        }
        let message: TerminalMessage;
        try {
          message = JSON.parse(event.data) as TerminalMessage;
        } catch {
          return;
        }
        if (message.type === "exit") {
          exited = true;
          // The status was outdated when the history arrived: nothing will redraw, so show the last output.
          if (skipped) {
            term.write("\x1bc");
            term.write(skipped);
            skipped = null;
          }
          // Ignore a second Ctrl+D sent while quitting a CLI.
          closeAfter.current = performance.now() + 350;
          setExitCode(message.exit_code);
          setConnection("exited");
          latest.current.onExit(id, message.exit_code);
        } else if (message.type === "error") {
          setProblem(message.error);
        }
      };
      ws.onclose = () => {
        if (disposed || socket !== ws || exited) return;
        if (latest.current.session.status === "exited") {
          setConnection("exited");
          return;
        }
        setConnection("reconnecting");
        retry = window.setTimeout(reconnect, Math.min(MAX_BACKOFF_MS, 500 * 2 ** attempts));
        attempts += 1;
      };
    };

    /** Reconnects only while the server still knows the session. */
    const reconnect = async () => {
      try {
        const { terminals } = await api.getTerminals();
        if (disposed) return;
        const found = terminals.find((t) => t.terminal_id === id);
        if (!found) {
          setConnection("gone");
          return;
        }
        // An exited session is attached once more to collect its remaining output.
        latest.current.session = found;
      } catch {
        // Server unreachable: let the socket fail and back off further.
      }
      if (!disposed) connect();
    };

    const observer = new ResizeObserver(() => {
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(refit, RESIZE_DEBOUNCE_MS);
    });
    observer.observe(el);
    const ping = window.setInterval(() => sendJson({ type: "ping" }), PING_MS);

    reveal.current = () => {
      refit();
      term.focus();
    };
    latest.current.onHandle(id, {
      paste: (text) => {
        if (!isOpen() || exited) return false;
        term.paste(text);
        return true;
      },
      captureOutput: () => captureOutput(term),
      submit: async (text) => {
        const ws = socket;
        const prompt = plainText(text);
        if (!prompt.trim() || !isOpen() || disposed || exited) return false;
        if (term.modes.bracketedPasteMode) term.paste(prompt);
        else sendBracketedPaste(prompt); // Replay may have missed DECSET 2004.
        await new Promise((resolve) => window.setTimeout(resolve, 150));
        if (socket !== ws || !isOpen() || disposed || exited) return false;
        send("\r");
        return true;
      },
      focus: () => term.focus(),
    });
    refit();
    connect();

    return () => {
      disposed = true;
      window.clearTimeout(retry);
      window.clearTimeout(resizeTimer);
      window.clearInterval(ping);
      endBounce();
      el.removeEventListener("paste", onPaste, true);
      observer.disconnect();
      latest.current.onHandle(id, null);
      socket?.close();
      unsubscribeTheme();
      term.dispose();
    };
  }, [id, fresh]);

  useEffect(() => {
    if (!active) return;
    const frame = window.requestAnimationFrame(() => reveal.current());
    return () => window.cancelAnimationFrame(frame);
  }, [active]);

  const code = exitCode ?? session.exit_code;
  const isExited = connection === "exited" || session.status === "exited";
  const canClose = isExited && code === 0;
  const state =
    isExited
      ? `Exited (code ${code ?? "—"})${canClose ? " · Ctrl+D to close" : ""}`
      : connection === "gone"
        ? "Session not found on the server"
        : connection === "reconnecting"
          ? "Reconnecting…"
          : connection === "connecting"
            ? "Connecting…"
            : "";
  return (
    <div
      className="term-pane"
      data-exited={isExited ? (canClose ? "clean" : "error") : undefined}
      hidden={!active}
      onKeyDownCapture={(e) => {
        const isD = e.code === "KeyD" || e.key.toLowerCase() === "d" || e.keyCode === 68;
        if (!active || !canClose || !isD || !e.ctrlKey || e.altKey || e.metaKey ||
            e.shiftKey || e.repeat || e.nativeEvent.isComposing) return;
        e.preventDefault();
        e.stopPropagation();
        if (performance.now() >= closeAfter.current) onClose(id);
      }}
    >
      <div className="term-screen" ref={host} />
      {isExited && (
        <div className={`term-exited-bar ${canClose ? "clean" : "error"}`} role="status">
          <span className="term-exited-dot" aria-hidden="true" />
          {canClose ? (
            <span>Session ended (0) · Press <kbd>Ctrl+D</kbd> to close</span>
          ) : (
            <span>Session exited ({code ?? "—"})</span>
          )}
          <button type="button" className="btn btn-sm" onClick={() => onClose(id)}>Close</button>
        </div>
      )}
      {active && statusHost && (state || problem) && createPortal(
        <span className="term-state" role="status">
          {[state, problem].filter(Boolean).join(" / ")}
        </span>,
        statusHost
      )}
    </div>
  );
}
