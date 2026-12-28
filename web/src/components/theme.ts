import { useSyncExternalStore } from "react";

type Theme = "light" | "dark";
type Preference = "system" | Theme;

const os = window.matchMedia("(prefers-color-scheme: dark)");
const listeners = new Set<() => void>();
// index.html applies a saved override before the first paint.
const initial = document.documentElement.dataset.theme;
let preference: Preference = initial === "light" || initial === "dark" ? initial : "system";

export function resolvedTheme(): Theme {
  return preference === "system" ? (os.matches ? "dark" : "light") : preference;
}

function applyTheme() {
  const theme = resolvedTheme();
  document.documentElement.dataset.theme = theme;
  for (const meta of document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]')) {
    meta.content = theme === "dark" ? "#090C12" : "#F6F8FB";
  }
  listeners.forEach(listener => listener());
}

os.addEventListener("change", () => {
  if (preference === "system") applyTheme();
});
applyTheme();

export function subscribeTheme(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function cycle() {
  preference = preference === "system" ? "light" : preference === "light" ? "dark" : "system";
  try {
    localStorage.setItem("overtone.theme", preference);
  } catch {
    // Storage may be disabled. Keep the choice for this page.
  }
  applyTheme();
}

export function useTheme() {
  const mode = useSyncExternalStore(subscribeTheme, () => preference);
  const theme = useSyncExternalStore(subscribeTheme, resolvedTheme);
  const color = theme === "light" ? "Light" : "Dark";
  const title = mode === "system" ? `Theme: System (${color})` : `Theme: ${color}`;
  return { mode, title, cycle };
}
