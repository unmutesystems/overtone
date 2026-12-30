import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { OverviewResponse } from "../types";
import { errorText } from "./shared";
import { useToast } from "./toast";

interface Props {
  agents: OverviewResponse["agents"];
  onSaved: (result: Awaited<ReturnType<typeof api.setConcurrency>>) => void;
}

export function ConcurrencyMeter({ agents, onSaved }: Props) {
  const { running, max_concurrency: max, max_concurrency_limit: limit = 20 } = agents;
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const root = useRef<HTMLSpanElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const toast = useToast();

  useEffect(() => {
    if (!open) return;
    const outside = (e: Event) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false);
    };
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        trigger.current?.focus();
      }
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);

  async function save(value: number) {
    if (saving || value < 1 || value > limit || value === max) return;
    setSaving(true);
    try {
      onSaved(await api.setConcurrency(value));
    } catch (e) {
      toast("error", `Could not change concurrency: ${errorText(e)}`);
    } finally {
      setSaving(false);
    }
  }

  const label = `Adjust concurrency (${running} running, ${max} slots)`;
  return (
    <span className="concurrency" ref={root}>
      <button type="button" className="btn concurrency-meter" ref={trigger}
        aria-label={label} title={label} aria-expanded={open} aria-haspopup="dialog"
        onClick={() => setOpen(!open)}>
        {Array.from({ length: max }, (_, i) => (
          <i key={i} aria-hidden="true" className={i < running ? "running" : ""} />
        ))}
      </button>
      {open && (
        <span className="concurrency-panel" role="dialog" aria-label="Concurrency">
          <strong>Concurrent agents</strong>
          <span className="concurrency-stepper">
            <button type="button" className="btn icon-btn" aria-label="Decrease concurrency"
              disabled={saving || max <= 1} onClick={() => save(max - 1)}>−</button>
            <output>{max}</output>
            <button type="button" className="btn icon-btn" aria-label="Increase concurrency"
              disabled={saving || max >= limit} onClick={() => save(max + 1)}>+</button>
          </span>
          <span role="status">{saving ? "Saving…" : `${running} running · Limit 1–${limit}`}</span>
        </span>
      )}
    </span>
  );
}
