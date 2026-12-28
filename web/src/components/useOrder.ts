import { useEffect, useState, type DragEvent } from "react";

// Keep the persisted group ID stable across UI languages.
export const UNCATEGORIZED = "(\u672a\u5206\u985e)";

type Project = { name: string; ids: string[]; collapsed: boolean };
type Position = { scope: string | null; id: string };

function readOrder(key: string): Project[] {
  try {
    const data = JSON.parse(localStorage.getItem(key) ?? "[]");
    if (Array.isArray(data) && data.every(p =>
      typeof p.name === "string" && typeof p.collapsed === "boolean" &&
      Array.isArray(p.ids) && p.ids.every((id: unknown) => typeof id === "string")
    )) return data;
  } catch { /* Storage may be unavailable. */ }
  return [];
}

// Input is newest first. Keep that order for additions, then append surviving IDs.
function reconcile(live: Iterable<string>, saved: string[]) {
  const remaining = new Set(live);
  const known = saved.filter(id => remaining.delete(id));
  return [...remaining, ...known];
}

function move<T>(list: T[], from: T, to: T, after: boolean) {
  if (from === to || !list.includes(from) || !list.includes(to)) return list;
  const next = list.filter(item => item !== from);
  next.splice(next.indexOf(to) + Number(after), 0, from);
  return next;
}

export function useOrder<T>(
  view: "terminals" | "artifacts",
  items: T[] | null,
  projectOf: (item: T) => string,
  idOf: (item: T) => string,
) {
  const key = `overtone.order.${view}`;
  const mime = `application/x-overtone-${view}`;
  const [saved, setSaved] = useState(() => readOrder(key));
  const [drag, setDrag] = useState<Position | null>(null);
  const [target, setTarget] = useState<(Position & { after: boolean }) | null>(null);

  const live = new Map<string, Map<string, T>>();
  for (const item of items ?? []) {
    const name = projectOf(item);
    if (!live.has(name)) live.set(name, new Map());
    live.get(name)!.set(idOf(item), item);
  }
  const previous = new Map(saved.map(p => [p.name, p]));
  const order = reconcile(live.keys(), [...previous.keys()]).map(name => {
    const old = previous.get(name);
    return {
      name,
      ids: reconcile(live.get(name)!.keys(), old?.ids ?? []),
      collapsed: old?.collapsed ?? false,
    };
  });

  // A null list is still loading. Never prune persisted IDs during that interval.
  const serialized = items === null ? null : JSON.stringify(order);
  useEffect(() => {
    if (serialized === null) return;
    try { localStorage.setItem(key, serialized); } catch { /* Keep in-memory ordering. */ }
  }, [key, serialized]);
  if (serialized !== null && serialized !== JSON.stringify(saved)) setSaved(order);

  const groups = order.map(({ name, ids, collapsed }) => ({
    name, collapsed,
    projectLabel: name === UNCATEGORIZED ? "Uncategorized" : name,
    rows: ids.map(id => live.get(name)!.get(id)!),
    toggle: () => setSaved(order.map(p => p.name === name ? { ...p, collapsed: !collapsed } : p)),
  }));

  function clearDrag() {
    setDrag(null);
    setTarget(null);
  }

  // null scope orders projects, including singleton terminal rows. Let project
  // drags bubble through nested rows to the surrounding project drop zone.
  function bind(scope: string | null, id: string) {
    const active = drag?.scope === scope && drag.id === id;
    const accepts = (e: DragEvent) => drag?.scope === scope && !active && e.dataTransfer.types.includes(mime);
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
          setDrag({ scope, id });
        },
        onDragEnd: clearDrag,
      },
      zone: {
        "data-dragging": active || undefined,
        "data-drop": target?.scope === scope && target.id === id ? (target.after ? "after" : "before") : undefined,
        onDragOver(e: DragEvent) {
          if (!accepts(e)) return;
          e.preventDefault();
          e.dataTransfer.dropEffect = "move";
          const below = after(e);
          if (target?.scope !== scope || target.id !== id || target.after !== below) {
            setTarget({ scope, id, after: below });
          }
        },
        onDragLeave(e: DragEvent) {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
            setTarget(old => old?.scope === scope && old.id === id ? null : old);
          }
        },
        onDrop(e: DragEvent) {
          if (!drag || !accepts(e)) return;
          e.preventDefault();
          const below = after(e);
          if (scope === null) {
            const projects = new Map(order.map(p => [p.name, p]));
            setSaved(move([...projects.keys()], drag.id, id, below).map(name => projects.get(name)!));
          } else {
            setSaved(order.map(p => p.name === scope ? { ...p, ids: move(p.ids, drag.id, id, below) } : p));
          }
          clearDrag();
        },
      },
    };
  }

  return { groups, bind };
}
