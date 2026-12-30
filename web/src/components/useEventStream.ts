import { useEffect, useRef, useState } from "react";
import type { HookNotification, TelemetryEventItem } from "../types";

export type StreamState = "connecting" | "live" | "reconnecting";

export interface StreamHandlers {
  onTelemetry: (event: TelemetryEventItem) => void;
  onTaskUpdated: (taskId: string, status: string) => void;
  onOrchestratorUpdated: () => void;
  onModelsUpdated: () => void;
  onArtifactUpdated: () => void;
  onNotification: (notification: HookNotification) => void;
  /** Called after every successful (re)connect except the first one. */
  onReconnected: () => void;
}

const MAX_BACKOFF_MS = 15_000;

function parse<T>(raw: Event): T | null {
  try {
    return JSON.parse((raw as MessageEvent<string>).data) as T;
  } catch {
    return null;
  }
}

/**
 * Subscribes to /api/stream/events.
 *
 * Reconnection is handled here rather than by EventSource itself: the server resumes from the
 * `after_id` query parameter and ignores Last-Event-ID, so the native retry would lose every event
 * emitted while disconnected.
 */
export function useEventStream(handlers: StreamHandlers): StreamState {
  const [state, setState] = useState<StreamState>("connecting");
  const latest = useRef(handlers);
  useEffect(() => {
    latest.current = handlers;
  });

  useEffect(() => {
    let source: EventSource | null = null;
    let timer: number | undefined;
    let attempts = 0;
    let lastId: number | null = null;
    let connectedOnce = false;
    let disposed = false;

    const connect = () => {
      window.clearTimeout(timer);
      source?.close();
      const es = new EventSource(`/api/stream/events${lastId === null ? "" : `?after_id=${lastId}`}`);
      source = es;

      es.addEventListener("connected", (raw) => {
        const data = parse<{ last_event_id: number }>(raw);
        if (data && lastId === null) lastId = data.last_event_id;
        attempts = 0;
        setState("live");
        if (connectedOnce) latest.current.onReconnected();
        connectedOnce = true;
      });
      es.addEventListener("telemetry", (raw) => {
        const event = parse<TelemetryEventItem>(raw);
        if (!event) return;
        lastId = Math.max(lastId ?? 0, event.id);
        latest.current.onTelemetry(event);
      });
      es.addEventListener("task_updated", (raw) => {
        const data = parse<{ task_id: string; status: string }>(raw);
        if (data) latest.current.onTaskUpdated(data.task_id, data.status);
      });
      es.addEventListener("orchestrator_updated", () => latest.current.onOrchestratorUpdated());
      es.addEventListener("models_updated", () => latest.current.onModelsUpdated());
      es.addEventListener("artifact_updated", () => latest.current.onArtifactUpdated());
      es.addEventListener("notification", (raw) => {
        const data = parse<HookNotification>(raw);
        if (data?.notification_id) latest.current.onNotification(data);
      });
      es.onerror = () => {
        es.close();
        if (disposed || source !== es) return;
        setState("reconnecting");
        const delay = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** attempts);
        attempts += 1;
        timer = window.setTimeout(connect, delay);
      };
    };

    const onOnline = () => {
      if (source?.readyState !== EventSource.OPEN) connect();
    };

    connect();
    window.addEventListener("online", onOnline);
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      window.removeEventListener("online", onOnline);
      source?.close();
    };
  }, []);

  return state;
}
