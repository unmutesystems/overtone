import { createElement, type ReactNode } from "react";
import hljs from "highlight.js/lib/core";
import bash from "highlight.js/lib/languages/bash";
import c from "highlight.js/lib/languages/c";
import cpp from "highlight.js/lib/languages/cpp";
import css from "highlight.js/lib/languages/css";
import diff from "highlight.js/lib/languages/diff";
import dockerfile from "highlight.js/lib/languages/dockerfile";
import go from "highlight.js/lib/languages/go";
import ini from "highlight.js/lib/languages/ini";
import java from "highlight.js/lib/languages/java";
import javascript from "highlight.js/lib/languages/javascript";
import json from "highlight.js/lib/languages/json";
import makefile from "highlight.js/lib/languages/makefile";
import markdown from "highlight.js/lib/languages/markdown";
import php from "highlight.js/lib/languages/php";
import python from "highlight.js/lib/languages/python";
import ruby from "highlight.js/lib/languages/ruby";
import rust from "highlight.js/lib/languages/rust";
import scss from "highlight.js/lib/languages/scss";
import sql from "highlight.js/lib/languages/sql";
import typescript from "highlight.js/lib/languages/typescript";
import xml from "highlight.js/lib/languages/xml";
import yaml from "highlight.js/lib/languages/yaml";

const languages = {
  bash, c, cpp, css, diff, dockerfile, go, ini, java, javascript, json, makefile,
  markdown, php, python, ruby, rust, scss, sql, typescript, xml, yaml,
};
for (const [name, grammar] of Object.entries(languages)) hljs.registerLanguage(name, grammar);

const extensions: Record<string, keyof typeof languages> = {
  ts: "typescript", tsx: "typescript", mts: "typescript", cts: "typescript",
  js: "javascript", jsx: "javascript", mjs: "javascript", cjs: "javascript",
  py: "python", pyi: "python", rs: "rust", go: "go", java: "java", c: "c", h: "c",
  cpp: "cpp", cc: "cpp", cxx: "cpp", hpp: "cpp", hh: "cpp", hxx: "cpp",
  html: "xml", htm: "xml", xml: "xml", svg: "xml", css: "css", scss: "scss",
  json: "json", jsonc: "json", yaml: "yaml", yml: "yaml", toml: "ini", ini: "ini", env: "ini",
  sh: "bash", bash: "bash", zsh: "bash", bashrc: "bash", zshrc: "bash", sql: "sql",
  md: "markdown", markdown: "markdown", dockerfile: "dockerfile", makefile: "makefile",
  mk: "makefile", diff: "diff", patch: "diff", rb: "ruby", php: "php",
};

// highlight.js exposes the token tree on its internal emitter. Keep the dependency
// local and fall back to plain text if a future version changes the tree.
type Token = string | { scope?: string; children: Token[] };

export function highlightLines(filename: string, text: string): ReactNode[][] | null {
  const name = filename.toLowerCase();
  const key = name.match(/^(dockerfile|makefile|\.env)\./)?.[1].replace(/^\./, "")
    ?? name.slice(name.lastIndexOf(".") + 1);
  if (!Object.hasOwn(extensions, key)) return null;

  const result = hljs.highlight(text.replace(/\r\n/g, "\n"), { language: extensions[key] });
  const { root } = result._emitter as { root?: Token };
  if (!root) return null;

  // Split after parsing so a comment or string keeps its scope across newlines.
  const lines: ReactNode[][] = [[]];
  function append(token: Token, scope?: string) {
    if (typeof token !== "string") {
      for (const child of token.children) append(child, token.scope ?? scope);
      return;
    }
    token.split("\n").forEach((part, index) => {
      if (index) lines.push([]);
      if (!part) return;
      const line = lines[lines.length - 1];
      const className = scope && "hljs-" + scope.split(".")[0];
      line.push(className ? createElement("span", { key: line.length, className }, part) : part);
    });
  }
  append(root);
  return lines;
}
