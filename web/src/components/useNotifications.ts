import { useCallback, useRef, useState } from "react";
import { readPreference, savePreference } from "./shared";
import type { HookNotification } from "../types";

const KEY = "overtone.notifications";
const supported = typeof window !== "undefined" && "Notification" in window;

/** Chrome Web Notifications for hook events, opt-in and remembered in localStorage. */
export function useNotifications(openTerminal: (terminalId: string) => void) {
  const [wanted, setWanted] = useState(() => readPreference(KEY) === "1");
  const [permission, setPermission] = useState(() => (supported ? Notification.permission : "denied"));
  const seen = useRef(new Set<string>());
  const enabled = wanted && permission === "granted";

  const toggle = useCallback(async () => {
    if (!supported) return;
    const next = !enabled;
    const result = next ? await Notification.requestPermission() : Notification.permission;
    setPermission(result);
    setWanted(next && result === "granted");
    savePreference(KEY, next && result === "granted" ? "1" : "0");
  }, [enabled]);

  const notify = (n: HookNotification, onOtherView: boolean) => {
    if (seen.current.has(n.notification_id)) return;
    seen.current.add(n.notification_id);
    if (!enabled || Notification.permission !== "granted" || !(document.hidden || onOtherView)) return;
    try {
      const popup = new Notification(n.title, { body: n.message, icon: "/icon-192.png", tag: n.notification_id });
      popup.onclick = () => {
        window.focus();
        if (n.terminal_id) openTerminal(n.terminal_id);
        popup.close();
      };
    } catch (e) {
      // Some platforms (Android Chrome) only allow notifications through a service worker.
      console.warn(e);
    }
  };

  return { supported, enabled, blocked: supported && permission === "denied", toggle, notify };
}
