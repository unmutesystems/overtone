/// <reference types="vite/client" />
import antigravity from "../assets/logos/antigravity.svg";
import claude from "../assets/logos/claude.svg";
import openai from "../assets/logos/openai.svg";
import gemini from "../assets/logos/gemini.svg";
import deepseek from "../assets/logos/deepseek.svg";

function logoFor(name: string) {
  // Prefer the model family over provider or alias text elsewhere in the ID.
  if (/^(gpt-|codex)/i.test(name)) return openai;
  if (/^claude/i.test(name)) return claude;
  if (/^gemini/i.test(name)) return gemini;
  if (/deepseek/i.test(name)) return deepseek;
  if (/gemini/i.test(name)) return gemini;
  if (/claude|anthropic|sonnet|opus|haiku|fable/i.test(name)) return claude;
  if (/openai|codex|chatgpt|gpt|^o[134]\b/i.test(name)) return openai;
  if (/antigravity|^agy(?:$|[-_:])/i.test(name)) return antigravity;
}

export function BrandLogo({ name, provider }: { name: string; provider?: string | null }) {
  if (name === "shell") {
    return (
      <svg className="brand-logo glyph" viewBox="0 0 24 24" aria-hidden="true">
        <path strokeWidth="1.8" d="M2 4h20v16H2zM6 9l3 3-3 3m6 0h5" />
      </svg>
    );
  }
  const src = logoFor(name) ?? logoFor(provider ?? "");
  if (src === openai) {
    return <span className="brand-logo" aria-hidden="true"
      style={{ background: "var(--ink)", mask: `url("${src}") center / contain no-repeat` }} />;
  }
  return src ? <img className="brand-logo" src={src} alt="" /> : null;
}
