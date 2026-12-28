import { useCallback, useId, useRef, useState, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { useSelectMenu } from "./Select";

interface MultiSelectProps {
  label: string;
  placeholder: string;
  searchPlaceholder: string;
  value: string[];
  options: string[];
  onChange: (value: string[]) => void;
}

const TAG_LIMIT = 2;

export function MultiSelect({ label, placeholder, searchPlaceholder, value, options, onChange }: MultiSelectProps) {
  const id = useId();
  const trigger = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [cursor, setCursor] = useState(0);
  const selected = new Set(value);
  const needle = query.trim().toLowerCase();
  // Keep missing selections available even when a refresh removes their last agent.
  const items = [...new Set([...options, ...value])].filter((item) => item.toLowerCase().includes(needle));
  const active = Math.min(cursor, items.length - 1);
  const optionId = (index: number) => id + "-" + index;
  const close = useCallback(() => {
    setOpen(false);
    setQuery("");
    setCursor(0);
  }, []);
  const activeId = active >= 0 ? optionId(active) : undefined;
  useSelectMenu(trigger, menu, open, close, activeId, items.length, value.length);

  function toggle(item: string) {
    onChange(selected.has(item) ? value.filter((v) => v !== item) : [...value, item]);
    (open ? search : button).current?.focus();
  }

  function navigate(event: KeyboardEvent) {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Escape" && open) {
      close();
      button.current?.focus();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      const down = event.key === "ArrowDown";
      if (!open) setOpen(true);
      if (items.length) {
        const next = open ? active + (down ? 1 : -1) : down ? 0 : -1;
        setCursor((next + items.length) % items.length);
      }
    } else if (event.key === "Enter" && event.target === search.current) {
      if (!event.repeat && active >= 0) toggle(items[active]);
    } else {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
  }

  return (
    <>
      <div
        ref={trigger}
        className="select-trigger multi-select"
        data-filtered={value.length > 0}
        data-open={open}
        title={value.join(", ") || placeholder}
      >
        <button
          type="button"
          className="multi-toggle"
          ref={button}
          aria-label={label}
          aria-description={value.join(", ") || placeholder}
          aria-expanded={open}
          aria-haspopup="listbox"
          aria-controls={open ? id : undefined}
          onClick={() => open ? close() : setOpen(true)}
          onKeyDown={navigate}
        >
          <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
            <path d="M3 5l4 4 4-4" />
          </svg>
        </button>
        {!value.length && <span>{placeholder}</span>}
        {value.slice(0, TAG_LIMIT).map((item) => (
          <span className="multi-tag" key={item}>
            <span>{item}</span>
            <button type="button" aria-label={`Remove ${item}`} onClick={() => toggle(item)}>×</button>
          </span>
        ))}
        {value.length > TAG_LIMIT && <span className="multi-more">+{value.length - TAG_LIMIT}</span>}
      </div>
      {open && createPortal(
        <div
          className="select-menu multi-menu"
          ref={menu}
          onKeyDown={navigate}
          onBlur={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget) && !trigger.current?.contains(event.relatedTarget)) close();
          }}
        >
          <div className="multi-header">
            <input
              autoFocus
              ref={search}
              type="search"
              role="combobox"
              aria-label={searchPlaceholder}
              aria-expanded="true"
              aria-controls={id}
              aria-activedescendant={activeId}
              placeholder={searchPlaceholder}
              value={query}
              onChange={(event) => { setQuery(event.target.value); setCursor(0); }}
            />
            {value.length > 0 && (
              <button type="button" onClick={() => { search.current?.focus(); onChange([]); }}>Clear</button>
            )}
          </div>
          <div role="listbox" id={id} aria-label={label} aria-multiselectable="true" onMouseDown={(e) => e.preventDefault()}>
            {items.map((item, index) => (
              <div
                key={item}
                id={optionId(index)}
                role="option"
                className="select-option"
                aria-selected={selected.has(item)}
                data-current={index === active}
                onClick={() => { setCursor(index); toggle(item); }}
              >
                <span>{item}</span>
                {selected.has(item) && (
                  <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
                    <path d="M3 8l3 3 7-7" />
                  </svg>
                )}
              </div>
            ))}
          </div>
          {!items.length && <div className="note">No matches</div>}
        </div>,
        document.body,
      )}
    </>
  );
}
