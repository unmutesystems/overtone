import type { Terminal } from "@xterm/xterm";

// xterm already parses escape sequences. Also protect against controls in pasted comments.
export function plainText(text: string) {
  return text.replace(/\r\n?/g, "\n")
    .replace(/(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]/g, "")
    .replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, "");
}

export function captureOutput(term: Pick<Terminal, "buffer" | "rows" | "getSelection">) {
  const buffer = term.buffer.active;
  const read = (start: number, end: number) => {
    const parts: string[] = [];
    for (let i = start; i < end; i++) {
      const line = buffer.getLine(i);
      if (!line) break;
      if (i > start && !line.isWrapped) parts.push("\n");
      // Preserve real spaces at a soft wrap, but omit final row padding.
      const continues = i + 1 < end && buffer.getLine(i + 1)?.isWrapped;
      parts.push(line.translateToString(!continues));
    }
    return plainText(parts.join("")).trimEnd();
  };
  return {
    selection: plainText(term.getSelection()).trimEnd(),
    screen: read(buffer.viewportY, buffer.viewportY + term.rows),
    all: read(0, buffer.length),
  };
}

export type ShellOutput = ReturnType<typeof captureOutput>;

export function delivery(text: string) {
  const lines = text ? text.split("\n").length : 0;
  return {
    inline: lines <= 30 && text.length <= 2000,
    count: `${lines} ${lines === 1 ? "line" : "lines"}`,
  };
}

export function shellPrompt(text: string, comment: string, path?: string) {
  const note = plainText(comment).replace(/\n/g, " ").trim();
  if (path) {
    return `${note ? note + " — " : ""}Shell output (${delivery(text).count}): ${plainText(path).replace(/\n/g, " ")}`;
  }
  // Choose a fence longer than any backtick run in the captured output.
  const width = (text.match(/`+/g) ?? []).reduce((n, run) => Math.max(n, run.length + 1), 3);
  const fence = "`".repeat(width);
  return `${note || "Shell output:"}\n${fence}text\n${text}\n${fence}`;
}
