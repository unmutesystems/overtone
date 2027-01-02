export function scrollPosition(top: number, max: number) {
  return Math.max(0, Math.min(top, max));
}

/** Re-clamp both samples to the current range. Growing the pane can move
 * scrollTop backwards at the bottom without any upward gesture. */
export function chromeOffset(hidden: number, height: number, previous: number, top: number, max: number) {
  const position = scrollPosition(top, max);
  if (!position || max + hidden <= height) return 0;
  return scrollPosition(hidden + position - scrollPosition(previous, max), height);
}
