import assert from "node:assert/strict";
import test from "node:test";
import { canDrop, readTerminalOrder, reorder, terminalOrder, togglePin } from "./src/components/terminalOrder.ts";

const date = n => new Date(n * 1000).toISOString();
const row = (name, dot = "working", readySince = 0, output = 0, created = 0, id = name) => ({
  session: { project_name: name, terminal_id: id, last_output_at: date(output), created_at: date(created) },
  dot, readySince, subagents: 0,
});
const names = result => result.groups.map(g => g.name);
const ids = group => group.rows.map(r => r.session.terminal_id);
const project = id => ({ scope: null, id });
const child = (scope, id) => ({ scope, id });
function pin(items, saved, name) {
  const { order, groups } = terminalOrder(items, saved);
  return togglePin(order, name, groups.find(g => g.name === name).rows);
}

test("pins append, take precedence over error, ready and normal, and can move across group sizes", () => {
  const items = [row("ready", "ready", 99), row("single"), row("error", "error", 1),
    row("normal", "working", 100, 100), row("group"), row("group", "error", 2, 1, 1, "other")];
  let saved = pin(items, [], "single");
  saved = pin(items, saved, "group");
  assert.deepEqual(names(terminalOrder(items, saved)), ["single", "group", "error", "ready", "normal"]);
  saved = reorder(saved, project("single"), project("group"), true);
  assert.deepEqual(names(terminalOrder(items, saved)), ["group", "single", "error", "ready", "normal"]);
  saved = pin(items, saved, "single");
  assert.deepEqual(names(terminalOrder(items, saved)), ["group", "error", "ready", "normal", "single"]);
});

for (const dot of ["error", "ready"]) {
  test(dot + " uses latest matching transition, then output, creation and name", () => {
    const items = [
      row("z", dot, 2, 1), row("a", dot, 2, 1), row("created", dot, 2, 1, 3),
      row("output", dot, 2, 2), row("new", dot, 1), row("new", dot, 3, 0, 0, "another"),
      row("z", dot === "error" ? "ready" : "working", 99, 99, 99, "irrelevant"),
    ];
    assert.deepEqual(names(terminalOrder(items, [])), ["new", "output", "created", "a", "z"]);
    const children = items.map(r => ({ ...r, session: { ...r.session, project_name: "one" } }));
    assert.deepEqual(ids(terminalOrder(children, []).groups[0]),
      ["another", "output", "created", "a", "z", "new", "irrelevant"]);
  });
}

test("normal ranks by maximum output and matching creation, ignoring transitions", () => {
  const items = [row("a", "idle", 90, 1, 99), row("b", "working", 1, 4, 2),
    row("c", "exited", 2, 4, 1), row("a", "working", 1, 4, 0, "second"), row("d", "idle", 0, 5)];
  assert.deepEqual(names(terminalOrder(items, [])), ["d", "b", "c", "a"]);
});

test("pin captures automatic order, drag persists, new rows prepend and unpin restores priority", () => {
  const items = [row("p", "working", 0, 10, 1, "w"), row("p", "error", 1, 1, 1, "e"),
    row("p", "ready", 2, 2, 1, "r")];
  let saved = pin(items, [], "p");
  assert.deepEqual(saved[0].ids, ["e", "r", "w"]);
  saved = reorder(saved, child("p", "w"), child("p", "e"), false);
  items.unshift(row("p", "idle", 0, 0, 3, "added"));
  const result = terminalOrder(items, saved);
  assert.deepEqual(result.order[0].ids, ["added", "w", "e", "r"]);
  assert.deepEqual(ids(terminalOrder(items.slice().reverse(), result.order).groups[0]), result.order[0].ids);
  assert.deepEqual(ids(terminalOrder(items, pin(items, result.order, "p")).groups[0]), ["e", "r", "w", "added"]);
});

test("reject unpinned sources and targets, mixed scopes and cross-project drops", () => {
  const items = ["a", "b", "c"].flatMap(name => [row(name), row(name, "idle", 0, 0, 0, name + "2")]);
  const saved = pin(items, pin(items, [], "a"), "b");
  for (const [from, to] of [
    [project("a"), project("c")], [project("c"), project("a")],
    [child("c", "c"), child("c", "c2")], [child("a", "a"), child("b", "b")],
    [child("a", "a"), project("b")], [child("a", "gone"), child("a", "a")],
  ]) {
    assert.equal(canDrop(saved, from, to), false);
    assert.equal(reorder(saved, from, to, true), saved);
  }
});

test("legacy collapsed state survives migration and loading never prunes saved pins", () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  const legacy = [{ name: "a", collapsed: true, ids: ["a"] }];
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: key => key === "overtone.order.terminals" ? JSON.stringify(legacy) : null,
  } });
  try {
    const saved = readTerminalOrder();
    assert.deepEqual(saved, [{ ...legacy[0], pinned: false }]);
    const pinned = pin([row("a")], saved, "a");
    assert.equal(pinned[0].collapsed, true);
    assert.strictEqual(terminalOrder(null, pinned).order, pinned);
    assert.deepEqual(terminalOrder([], pinned).order, []);
  } finally {
    if (original) Object.defineProperty(globalThis, "localStorage", original);
    else delete globalThis.localStorage;
  }
});
