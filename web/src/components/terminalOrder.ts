import { useEffect, useState, type DragEvent } from "react";
import type { TerminalSession } from "../types";
import type { TerminalStatus } from "./terminalStatus";
import { UNCATEGORIZED } from "./useOrder.ts";

const key = "overtone.order.terminals";
const mime = "application/x-overtone-terminals";
type Project = { name: string; pinned: boolean; collapsed: boolean; ids: string[] };
type Position = { scope: string | null; id: string };
type Row = TerminalStatus & { session: TerminalSession; readySince: number };

export function readTerminalOrder(): Project[] {
  try {
    const data = JSON.parse(localStorage.getItem(key) ?? "[]");
    if (Array.isArray(data)) return data.filter(p =>
      typeof p?.name === "string" && typeof p.collapsed === "boolean" &&
      Array.isArray(p.ids) && p.ids.every((id: unknown) => typeof id === "string")
    ).map(p => ({ name: p.name, pinned: p.pinned === true, collapsed: p.collapsed, ids: p.ids }));
  } catch { /* Storage may be unavailable. */ }
  return [];
}

function priority(row: Row) {
  return row.dot === "error" ? 0 : row.dot === "ready" ? 1 : 2;
}

function timestamp(iso: string | undefined) {
  const value = iso ? Date.parse(iso) : NaN;
  return Number.isFinite(value) ? value : 0;
}

// Project ties use the project name, never the representative terminal's ID.
function compare(a: Row, b: Row) {
  return priority(a) - priority(b) ||
    (priority(a) < 2 ? b.readySince - a.readySince : 0) ||
    timestamp(b.session.last_output_at) - timestamp(a.session.last_output_at) ||
    timestamp(b.session.created_at) - timestamp(a.session.created_at);
}

export function terminalOrder(items: Row[] | null, saved: Project[]) {
  const live = new Map<string, Map<string, Row>>();
  for (const row of items ?? []) {
    const s = row.session;
    const name = s.project_name?.trim() || s.cwd.split(/[\\/]/).filter(Boolean).pop() || UNCATEGORIZED;
    if (!live.has(name)) live.set(name, new Map());
    live.get(name)!.set(s.terminal_id, row);
  }

  const previous = new Map(saved.map(p => [p.name, p]));
  // Keep manual order independent of status updates. Incoming rows are newest first.
  const names = new Set([...previous.keys(), ...live.keys()]);
  const order = items === null ? saved : [...names].filter(name => live.has(name)).map(name => {
    const old = previous.get(name);
    const added = new Set(live.get(name)!.keys());
    const known = old?.pinned ? old.ids.filter(id => added.delete(id)) : [];
    return { name, pinned: old?.pinned ?? false, collapsed: old?.collapsed ?? false, ids: [...added, ...known] };
  });

  const groups = items === null ? [] : order.map(project => {
    const rows = project.ids.map(id => live.get(project.name)!.get(id)!);
    if (!project.pinned) rows.sort((a, b) => compare(a, b) || a.session.terminal_id.localeCompare(b.session.terminal_id));
    return { ...project, rows };
  });
  groups.sort((a, b) => {
    if (a.pinned || b.pinned) return Number(b.pinned) - Number(a.pinned);
    return compare(a.rows[0], b.rows[0]) || a.name.localeCompare(b.name);
  });
  return { order, groups };
}

export function togglePin(order: Project[], name: string, rows: Row[]) {
  const project = order.find(p => p.name === name);
  if (!project) return order;
  // Appending preserves the other pins and freezes the currently visible row order.
  return [...order.filter(p => p !== project), {
    ...project, pinned: !project.pinned, ids: rows.map(row => row.session.terminal_id),
  }];
}

function draggable(order: Project[], { scope, id }: Position) {
  return order.some(p => p.pinned && p.name === (scope ?? id) && (scope === null || p.ids.includes(id)));
}

export function canDrop(order: Project[], from: Position, to: Position) {
  return from.scope === to.scope && from.id !== to.id && draggable(order, from) && draggable(order, to);
}

export function reorder(order: Project[], from: Position, to: Position, after: boolean) {
  if (!canDrop(order, from, to)) return order;
  function move<T>(list: T[], id: (item: T) => string) {
    const next = list.slice();
    const [item] = next.splice(next.findIndex(x => id(x) === from.id), 1);
    next.splice(next.findIndex(x => id(x) === to.id) + Number(after), 0, item);
    return next;
  }
  return from.scope === null ? move(order, p => p.name) :
    order.map(p => p.name === from.scope ? { ...p, ids: move(p.ids, id => id) } : p);
}

export function useTerminalOrder(items: Row[] | null) {
  const [saved, setSaved] = useState(readTerminalOrder);
  const [drag, setDrag] = useState<Position | null>(null);
  const [target, setTarget] = useState<(Position & { after: boolean }) | null>(null);
  const { order, groups } = terminalOrder(items, saved);
  const serialized = items === null ? null : JSON.stringify(order);
  if (serialized !== null && serialized !== JSON.stringify(saved)) setSaved(order);
  useEffect(() => {
    if (serialized === null) return;
    try { localStorage.setItem(key, serialized); } catch { /* Keep in-memory ordering. */ }
  }, [serialized]);

  function clearDrag() {
    setDrag(null);
    setTarget(null);
  }

  function bind(scope: string | null, id: string) {
    const pos = { scope, id };
    if (!draggable(order, pos)) return { source: {}, zone: {} };
    const matches = (p: Position | null) => p?.scope === scope && p.id === id;
    const accepts = (e: DragEvent) => drag && canDrop(order, drag, pos) && e.dataTransfer.types.includes(mime);
    const after = (e: DragEvent) => {
      const rect = e.currentTarget.getBoundingClientRect();
      return e.clientY >= rect.top + rect.height / 2;
    };
    return {
      source: {
        draggable: true,
        onDragStart(e: DragEvent) {
          e.dataTransfer.clearData();
          e.dataTransfer.setData(mime, id);
          e.dataTransfer.effectAllowed = "move";
          setDrag(pos);
        },
        onDragEnd: clearDrag,
      },
      zone: {
        "data-dragging": matches(drag) || undefined,
        "data-drop": target && matches(target) ? (target.after ? "after" : "before") : undefined,
        onDragOver(e: DragEvent) {
          if (!accepts(e)) return;
          e.preventDefault();
          e.dataTransfer.dropEffect = "move";
          const below = after(e);
          if (!matches(target) || target?.after !== below) setTarget({ ...pos, after: below });
        },
        onDragLeave(e: DragEvent) {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setTarget(old => matches(old) ? null : old);
        },
        onDrop(e: DragEvent) {
          if (!drag || !accepts(e)) return;
          e.preventDefault();
          setSaved(reorder(order, drag, pos, after(e)));
          clearDrag();
        },
      },
    };
  }

  return {
    groups, bind,
    pin: (name: string, rows: Row[]) => setSaved(togglePin(order, name, rows)),
    toggle: (name: string) => setSaved(order.map(p => p.name === name ? { ...p, collapsed: !p.collapsed } : p)),
  };
}
