import { useEffect, useLayoutEffect, useRef, useState } from "react";

type WidthOptions = { defaultWidth: number; min: number; max?: number };

export function useSplitWidth(storageKey: string, { defaultWidth, min, max }: WidthOptions) {
  const clamp = (value: number, ceiling = max) => {
    const rounded = Math.round(value);
    return Math.max(min, ceiling === undefined ? rounded : Math.min(ceiling, rounded));
  };
  const [width, setWidth] = useState(() => {
    try {
      const saved = localStorage.getItem(storageKey);
      if (saved?.trim() && Number.isFinite(Number(saved))) return clamp(Number(saved));
    } catch {
      // Storage may be disabled.
    }
    return defaultWidth;
  });
  const [drag, setDrag] = useState<{ id: number; x: number; width: number } | null>(null);

  useEffect(() => {
    if (drag) return;
    try {
      localStorage.setItem(storageKey, String(width));
    } catch {
      // Keep resizing available without persistence.
    }
  }, [drag, storageKey, width]);

  return { width, resize: (value: number, ceiling?: number) => setWidth(clamp(value, ceiling)), drag, setDrag };
}

export function SplitHandle({
  label, storageKey, defaultWidth, min, max, minMainWidth, cssVar = "--split-width", side = "left",
}: WidthOptions & {
  label: string;
  storageKey: string;
  minMainWidth?: number;
  cssVar?: string;
  side?: "left" | "right";
}) {
  const direction = side === "right" ? -1 : 1;
  const handle = useRef<HTMLDivElement>(null);
  const { width, resize, drag, setDrag } = useSplitWidth(storageKey, { defaultWidth, min, max });

  // A narrow grid can cap a pane below its saved preference.
  function visibleWidth() {
    const pane = side === "right" ? handle.current?.nextElementSibling : handle.current?.previousElementSibling;
    return pane?.getBoundingClientRect().width || width;
  }

  function dynamicMax() {
    if (max !== undefined) return max;
    const parent = handle.current?.parentElement;
    if (!parent || minMainWidth === undefined) return undefined;
    const parentWidth = parent.getBoundingClientRect().width;
    if (!parentWidth) return undefined;
    const list = parent.dataset.collapsed === "true"
      ? 0
      : (parent.querySelector<HTMLElement>(".term-side")?.getBoundingClientRect().width ?? 0);
    return Math.max(min, Math.floor(parentWidth - list - minMainWidth));
  }

  // Update the grid without re-rendering either pane during a drag.
  useLayoutEffect(() => {
    handle.current?.parentElement?.style.setProperty(cssVar, `${width}px`);
  }, [cssVar, width]);

  const ceiling = dynamicMax();
  return (
    <div
      ref={handle}
      className={drag ? "split-handle resizing" : "split-handle"}
      data-side={side}
      role="separator"
      tabIndex={0}
      aria-label={label}
      aria-orientation="vertical"
      aria-valuemin={min}
      aria-valuemax={ceiling}
      aria-valuenow={width}
      aria-valuetext={`${width}px`}
      title="Drag to resize. Double-click to reset."
      onPointerDown={(event) => {
        if (drag || !event.isPrimary || event.button !== 0) return;
        event.currentTarget.setPointerCapture(event.pointerId);
        setDrag({ id: event.pointerId, x: event.clientX, width: visibleWidth() });
      }}
      onPointerMove={(event) => {
        if (drag?.id === event.pointerId) resize(drag.width + direction * (event.clientX - drag.x), dynamicMax());
      }}
      onLostPointerCapture={(event) => {
        if (drag?.id === event.pointerId) setDrag(null);
      }}
      onDoubleClick={() => resize(defaultWidth, dynamicMax())}
      onKeyDown={(event) => {
        if (event.key === "ArrowLeft") resize(visibleWidth() - direction * 16, dynamicMax());
        else if (event.key === "ArrowRight") resize(visibleWidth() + direction * 16, dynamicMax());
        else if (event.key === "Home") resize(defaultWidth, dynamicMax());
        else return;
        event.preventDefault();
      }}
    />
  );
}
