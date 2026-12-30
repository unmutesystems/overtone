import { useCallback, useRef, useState } from "react";
import { readPreference, savePreference } from "./shared";
import type { HookNotification } from "../types";

const KEY = "overtone.notifications";
const supported = typeof window !== "undefined" && "Notification" in window;

interface DesktopEvent {
  id: string;
  title: string;
  body: string;
  onClick?: () => void;
  /** Also show in a focused tab, e.g. when another terminal is selected. */
  alwaysAllow?: boolean;
}

function show({ id, title, body, onClick }: DesktopEvent) {
  try {
    const popup = new Notification(title, { body, icon: "/icon-192.png", tag: id });
    popup.onclick = () => {
      window.focus();
      onClick?.();
      popup.close();
    };
  } catch (e) {
    // Some platforms only allow notifications through a service worker.
    console.warn(e);
  }
}

export function useNotifications(openTerminal: (terminalId: string) => void) {
  const [wanted, setWanted] = useState(() => readPreference(KEY) === "1");
  const [permission, setPermission] = useState(() => (supported ? Notification.permission : "denied"));
  const seen = useRef(new Set<string>());
  const enabled = wanted && permission === "granted";

  const toggle = useCallback(async () => {
    if (!supported) return;
    const result = enabled ? Notification.permission : await Notification.requestPermission();
    const next = !enabled && result === "granted";
    setPermission(result);
    setWanted(next);
    savePreference(KEY, next ? "1" : "0");
    if (next) show({
      id: "notifications-enabled",
      title: "Overtone notifications enabled",
      body: "You’ll be notified when terminals or artifacts need attention.",
    });
  }, [enabled]);

  const notifyEvent = useCallback((event: DesktopEvent) => {
    if (!enabled || Notification.permission !== "granted") return;
    if (document.hidden || !document.hasFocus() || event.alwaysAllow) show(event);
  }, [enabled]);

  const notify = (n: HookNotification, onOtherView: boolean) => {
    if (seen.current.has(n.notification_id)) return;
    seen.current.add(n.notification_id);
    notifyEvent({
      id: n.notification_id, title: n.title, body: n.message, alwaysAllow: onOtherView,
      onClick: () => { if (n.terminal_id) openTerminal(n.terminal_id); },
    });
  };

  return { supported, enabled, blocked: supported && permission === "denied", toggle, notify, notifyEvent };
}
