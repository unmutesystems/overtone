import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { chromeOffset, scrollPosition } from "./mobileChrome";
import { Icon } from "./shared";

export function MobileDrawer({ title, onClose, children }: {
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return (
    <dialog ref={ref} className="mobile-drawer" aria-label={title} onCancel={onClose}
      onClick={e => {
        if (e.target === e.currentTarget && e.clientX >= e.currentTarget.getBoundingClientRect().right) onClose();
      }}>
      <header>
        <h2>{title}</h2>
        <button type="button" className="btn btn-ghost icon-btn" aria-label="Close menu" onClick={onClose}>
          <Icon name="close" />
        </button>
      </header>
      {children}
    </dialog>
  );
}

const narrow = window.matchMedia("(max-width: 760px)");

export function useMobileChrome(route: object, terminal: string | null, drawer: boolean) {
  const [mobile, setMobile] = useState(narrow.matches);
  useLayoutEffect(() => {
    const update = () => setMobile(narrow.matches);
    narrow.addEventListener("change", update);
    return () => narrow.removeEventListener("change", update);
  }, []);

  useLayoutEffect(() => {
    if (!mobile || drawer) return;
    const bar = document.querySelector<HTMLElement>(".topbar")!;
    const root = document.documentElement;
    const height = bar.offsetHeight;
    const positions = new WeakMap<Element, number>();
    let hidden = 0;
    function apply(offset: number) {
      if (hidden === offset) return;
      hidden = offset;
      root.style.setProperty("--bar-hidden", offset + "px");
    }
    function remember(el: Element) {
      positions.set(el, scrollPosition(el.scrollTop, el.scrollHeight - el.clientHeight));
    }
    remember(root);
    document.querySelectorAll(".artifact-body, .peek-body, .term-launcher").forEach(remember);
    function onScroll(event: Event) {
      const el = event.target === document ? root : event.target;
      if (!(el instanceof Element) || (el !== root && !el.closest("main"))) return;
      if (el.closest('dialog, [role="dialog"], .drawer, [popover], [hidden]') || document.querySelector("dialog[open], .drawer")) return;
      const max = el.scrollHeight - el.clientHeight;
      const top = scrollPosition(el.scrollTop, max);
      // A freshly mounted Reader can jump straight to the latest message.
      const previous = positions.get(el) ?? (top === max && el.closest(".transcript") ? top : 0);
      positions.set(el, top);
      if (top !== previous) apply(chromeOffset(hidden, height, previous, top, max));
    }

    // xterm 6 has a virtual scrollbar, so it emits no native scroll event.
    // Only follow user gestures, never the live output advancing its slider.
    function terminalScroll(target: EventTarget | null, delta: number, touch = false) {
      if (!(target instanceof Element) || !delta || target.closest(".enable-mouse-events, .scrollbar")) return;
      const viewport = target.closest(".xterm-scrollable-element");
      const slider = viewport?.querySelector<HTMLElement>(".scrollbar.vertical > .slider");
      if (!viewport || !slider?.offsetHeight) return;
      const range = slider.parentElement!.clientHeight - slider.offsetHeight;
      if (range <= 0 || (delta > 0 ? slider.offsetTop >= range : slider.offsetTop <= 0)) return;
      apply(scrollPosition(hidden + delta, height));
      if (touch) {
        // This xterm version listens for wheel input only. Keep the event
        // local to its scrollbar, away from terminal mouse protocols.
        const wheel = new WheelEvent("wheel", { deltaY: delta, cancelable: true });
        // Chromium gives synthetic wheelDeltaY the opposite sign to a real
        // wheel event. Let xterm read the standard deltaY on every browser.
        Object.defineProperty(wheel, "wheelDeltaY", { value: undefined });
        viewport.dispatchEvent(wheel);
      }
    }
    let touchY = 0;
    function wheel(event: WheelEvent) {
      if (event.isTrusted && !event.ctrlKey) terminalScroll(event.target, event.deltaY);
    }
    function start(event: TouchEvent) {
      touchY = event.touches[0].clientY;
    }
    function move(event: TouchEvent) {
      if (event.touches.length !== 1) return;
      const y = event.touches[0].clientY;
      terminalScroll(event.target, touchY - y, true);
      touchY = y;
    }
    const controller = new AbortController();
    const options = { capture: true, passive: true, signal: controller.signal };
    bar.addEventListener("focusin", () => apply(0), options);
    document.addEventListener("scroll", onScroll, options);
    document.addEventListener("wheel", wheel, options);
    document.addEventListener("touchstart", start, options);
    document.addEventListener("touchmove", move, options);
    return () => {
      controller.abort();
      root.style.removeProperty("--bar-hidden");
    };
  }, [mobile, route, terminal, drawer]);
  return mobile;
}
