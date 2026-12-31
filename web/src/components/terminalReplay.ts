/** Below the server's 128 KiB history limit, because trimming there removes a varying amount. */
export const TRUNCATED_REPLAY_BYTES = 120 * 1024;

/** RIS, then the modes a full-screen TUI set in the output that was trimmed: alt screen, paste, focus, mouse. */
export const ALT_SCREEN_RESTORE =
  "\x1bc\x1b[?1049h\x1b[?2004h\x1b[?1004h\x1b[?1002h\x1b[?1003h\x1b[?1006h";

const ALT_SCREEN_SWITCH = /\x1b\[\?(?:\d*;)*(?:1049|1047|47)(?:;\d*)*[hl]/;

export function hasAltScreenSwitch(history: Uint8Array): boolean {
  return ALT_SCREEN_SWITCH.test(new TextDecoder("latin1").decode(history));
}

/**
 * True if the history of a running agy, which always uses the alt screen, has lost its beginning.
 * What is left are updates to a frame that is gone, and they would be drawn on the main screen.
 */
export function isBrokenReplay(preset: string, exited: boolean, history: Uint8Array): boolean {
  return preset === "agy" && !exited && history.length >= TRUNCATED_REPLAY_BYTES && !hasAltScreenSwitch(history);
}

/** A width that differs from `cols`: the kernel sends no SIGWINCH for an unchanged size. */
export function bounceCols(cols: number): number {
  return cols > 1 ? cols - 1 : cols + 1;
}
