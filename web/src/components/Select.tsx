import { useCallback, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type RefObject, type ReactElement } from "react";
import { createPortal } from "react-dom";
import { BrandLogo } from "./BrandLogo";

type Option<T> = { value: T; label: string };
type Group<T> = { label: string; options: Option<T>[] };

interface SelectProps<T extends string> {
  label: string;
  value: T;
  options: (Option<T> | Group<T>)[];
  onChange: (value: T) => void;
  defaultValue?: T;
  disabled?: boolean;
  showModelLogo?: boolean;
  triggerIcon?: ReactElement;
}

export function filterOptions(all: string, values: string[]) {
  return [{ value: "", label: all }, ...values.filter(Boolean).map((value) => ({ value, label: value }))];
}

export function useSelectMenu(
  trigger: RefObject<HTMLElement | null>,
  menu: RefObject<HTMLDivElement | null>,
  open: boolean,
  close: () => void,
  activeId: string | undefined,
  itemCount: number,
  selectionCount = 0,
) {
  useLayoutEffect(() => {
    if (!open) return close();
    const button = trigger.current!;
    const list = menu.current!;
    function dismiss(event: Event) {
      const path = event.composedPath();
      if (!path.includes(list) && !path.includes(button)) close();
    }
    document.addEventListener("pointerdown", dismiss, true);
    document.addEventListener("scroll", dismiss, true);
    window.addEventListener("resize", close);
    return () => {
      document.removeEventListener("pointerdown", dismiss, true);
      document.removeEventListener("scroll", dismiss, true);
      window.removeEventListener("resize", close);
    };
  }, [open, close]);

  useLayoutEffect(() => {
    if (!open) return;
    const rect = trigger.current!.getBoundingClientRect();
    const list = menu.current!;
    const width = document.documentElement.clientWidth;
    const height = document.documentElement.clientHeight;
    const gap = 6;
    const margin = 8;
    const below = height - rect.bottom - gap - margin;
    const above = rect.top - gap - margin;
    list.style.minWidth = Math.min(rect.width, width - 2 * margin) + "px";
    const flip = below < Math.min(list.scrollHeight + 2, 320) && above > below;
    list.style.maxHeight = Math.min(320, flip ? above : below) + "px";
    list.style.top = (flip ? rect.top - list.offsetHeight - gap : rect.bottom + gap) + "px";
    list.style.left = Math.max(margin, Math.min(rect.left, width - list.offsetWidth - margin)) + "px";
    if (activeId) document.getElementById(activeId)?.scrollIntoView({ block: "nearest" });
  }, [open, activeId, itemCount, selectionCount]);
}

export function Select<T extends string>({
  label, value, options, onChange, defaultValue, disabled, showModelLogo, triggerIcon,
}: SelectProps<T>) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const [cursor, setCursor] = useState<T | null>(null);
  const items = options.flatMap((item) => "options" in item ? item.options : [item]);
  const open = cursor !== null && !disabled && items.length > 0;
  const selected = items.find((item) => item.value === value);
  const active = items.find((item) => item.value === cursor) ?? selected ?? items[0];
  const optionId = (item: Option<T>) => id + "-" + encodeURIComponent(item.value);
  const activeId = active && optionId(active);
  const caption = selected?.label ?? value;

  const close = useCallback(() => setCursor(null), []);
  useSelectMenu(trigger, menu, open, close, activeId, items.length);

  function choose(next: T) {
    setCursor(null);
    if (next !== value) onChange(next);
  }

  function navigate(event: KeyboardEvent<HTMLButtonElement>) {
    const index = items.indexOf(active);
    switch (event.key) {
      case "ArrowDown":
      case "ArrowUp": {
        const step = event.key === "ArrowDown" ? 1 : -1;
        const next = open ? items[index + step] : active;
        setCursor((next ?? active).value);
        break;
      }
      case "Home": setCursor(items[0].value); break;
      case "End": setCursor(items[items.length - 1].value); break;
      case "Enter":
      case " ":
        if (event.repeat) break;
        if (open) choose(active.value);
        else setCursor(active.value);
        break;
      case "Escape":
        if (!open) return;
        setCursor(null);
        break;
      default: return;
    }
    event.preventDefault();
    event.stopPropagation();
  }

  function renderOption(item: Option<T>) {
    return (
      <div
        key={item.value}
        id={optionId(item)}
        role="option"
        aria-selected={item.value === value}
        className="select-option"
        data-current={item === active}
        onClick={() => choose(item.value)}
      >
        {showModelLogo && item.value && <BrandLogo name={item.value} />}
        <span>{item.label}</span>
        {item.value === value && (
          <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
            <path d="M3 8l3 3 7-7" />
          </svg>
        )}
      </div>
    );
  }

  return (
    <>
      <button
        type="button"
        ref={trigger}
        className={triggerIcon ? "btn btn-ghost icon-btn" : "select-trigger"}
        role="combobox"
        aria-label={label}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        aria-activedescendant={open ? activeId : undefined}
        disabled={disabled || !items.length}
        data-filtered={value !== (defaultValue ?? items[0]?.value)}
        title={triggerIcon ? label : caption}
        onClick={() => setCursor(open ? null : active.value)}
        onKeyDown={navigate}
        onBlur={() => setCursor(null)}
      >
        {triggerIcon ?? (
          <>
            {showModelLogo && value && <BrandLogo name={value} />}
            <span>{caption}</span>
            <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
              <path d="M3 5l4 4 4-4" />
            </svg>
          </>
        )}
      </button>
      {open && createPortal(
        <div
          className="select-menu"
          ref={menu}
          id={id}
          role="listbox"
          aria-label={label}
          onMouseDown={(event) => event.preventDefault()}
        >
          {options.map((item) => "options" in item ? (
            <div key={item.label} role="group" aria-label={item.label}>
              <div className="select-heading" aria-hidden="true">{item.label}</div>
              {item.options.map(renderOption)}
            </div>
          ) : renderOption(item))}
        </div>,
        document.body,
      )}
    </>
  );
}
