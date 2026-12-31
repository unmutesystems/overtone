type PromptBounds = { id: string; top: number; bottom: number; height: number };

// Bounds are in log order, relative to the top of the scrolling viewport.
export function computeStickyPrompt(users: readonly PromptBounds[], maxHeight: number, barHeight: number) {
  let index = users.length - 1;
  while (index >= 0 && users[index].top >= 0) index--;
  if (index < 0) return null;
  const user = users[index];
  if (user.height > maxHeight && user.bottom > maxHeight) return null;

  const next = users[index + 1];
  return { id: user.id, offsetY: next ? Math.min(0, next.top - barHeight) : 0 };
}
