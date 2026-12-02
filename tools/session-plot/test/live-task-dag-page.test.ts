import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";
import type { LiveSession, LiveSnapshot, LiveTask } from "../src/types";
import { layoutTaskDag } from "../src/taskdag";

// Drives the real browser client (src/livepage.ts) in jsdom and checks the expanded task list drawn
// as a DAG: one node per task, one edge per layout edge, dashed edges from completed blockers, raw
// unknown statuses, the sideways scroll kept across a re-render, and the non-DAG panel texts.
const T0 = 1_800_000_000_000;
const here = dirname(fileURLToPath(import.meta.url));
const html = readFileSync(join(here, "..", "live.html"), "utf8");
const body = html.slice(html.indexOf("<body"), html.indexOf("</body>")).replace(/^<body[^>]*>/, "");

// Sessions whose task lists are open from the start (livepage reads this key when it loads).
const OPEN_KEY = "session-plot.tasksOpen";
const SID = "sess-dag";
const LOAD_SID = "sess-loading"; // its task request never answers: the panel says "Loading tasks…"
const FAIL_SID = "sess-failed"; // its task request answers HTTP 500: the panel says "Could not load tasks."
const EMPTY_SID = "sess-empty"; // its task list is empty
const SESSION_IDS = [SID, LOAD_SID, FAIL_SID, EMPTY_SID];

let snapshotListener: ((ev: { data: string }) => void) | undefined;
class FakeEventSource {
  onopen: unknown = null;
  onerror: unknown = null;
  constructor(_url: string) {}
  addEventListener(type: string, fn: (ev: { data: string }) => void): void {
    if (type === "snapshot") snapshotListener = fn;
  }
}

const dom = new JSDOM(`<!doctype html><html><body>${body}</body></html>`, { url: "http://127.0.0.1/live" });
const w = dom.window;
w.localStorage.setItem(OPEN_KEY, JSON.stringify(SESSION_IDS));

// The task endpoint: each session's list is set by the test before a snapshot is pushed.
const servedBy = new Map<string, LiveTask[]>();
const fakeFetch = async (url: string): Promise<{ ok: boolean; status: number; json: () => Promise<unknown> }> => {
  const sid = new URL(url, "http://127.0.0.1").searchParams.get("session") ?? "";
  if (sid === LOAD_SID) return new Promise<never>(() => {});
  if (sid === FAIL_SID) return { ok: false, status: 500, json: async () => ({}) };
  return { ok: true, status: 200, json: async () => ({ tasks: servedBy.get(sid) ?? [] }) };
};

for (const [k, v] of Object.entries({
  window: w,
  document: w.document,
  localStorage: w.localStorage,
  EventSource: FakeEventSource,
  fetch: fakeFetch,
})) {
  Object.defineProperty(globalThis, k, { value: v, configurable: true, writable: true });
}

// Fake clock for Date (the task fetch gap) and the one-second tick. setTimeout stays real.
mock.timers.enable({ apis: ["Date", "setInterval"], now: T0 });

const loaded = import("../src/livepage");

function session(id: string, title = `session ${id}`): LiveSession {
  return {
    id,
    projectDir: `-home-example-${id}`,
    title,
    lastActivity: T0 - 5_000,
    mainModel: "model-a",
    mainCtx: 1000,
    mainPeakCtx: 1000,
    mainTurns: 2,
    costToday: 1,
    costLastHour: 0.5,
    tokToday: { in: 10, cacheWrite: 0, cacheRead: 0, out: 5 },
    tokLastHour: { in: 4, cacheWrite: 0, cacheRead: 0, out: 2 },
    byModel: [],
    subagentCount: 0,
    activeSubagents: [],
    branches: { start: 0, end: 0, trunk: [], branches: [], agenticMs: 0, activeMs: 0, maxLane: 0, mainTurns: 0, agenticTurns: 0 },
  };
}

// The title of the main session can change between snapshots (that rebuilds its card).
function snapshot(title?: string): LiveSnapshot {
  const costByDay = [0, 0, 0, 0, 0, 0, 1].map((cost) => ({ day: 0, cost }));
  const totals = { costToday: 1, costLastHour: 0.5, outLastHour: 2, outToday: 3, cost7d: 1, costByDay };
  const sessions = SESSION_IDS.map((id) => session(id, id === SID ? title : undefined));
  return { now: Date.now(), windowMin: 60, totals, perMinute: [], sessions };
}

function push(s: LiveSnapshot): void {
  if (!snapshotListener) throw new Error("livepage did not subscribe to snapshots");
  snapshotListener({ data: JSON.stringify(s) });
}

function flush(): Promise<void> {
  return new Promise((r) => setTimeout(r, 5));
}

function cardOf(id: string): Element {
  const card = w.document.querySelector(`.card[data-id="${id}"]`);
  if (!card) throw new Error(`no card for ${id}`);
  return card;
}

function task(id: string, status: string, updatedMs: number, extra: Partial<LiveTask> = {}): LiveTask {
  return { id, subject: `subject ${id}`, status, blockedBy: [], updatedMs, ...extra };
}

// Renders the main session's list (the fetch gap is passed first so the new list is requested).
async function render(title?: string): Promise<void> {
  mock.timers.tick(4_000);
  push(snapshot(title));
  await flush();
}

test("each task is one node in the DAG", async () => {
  await loaded;
  servedBy.set(SID, [task("1", "completed", T0 - 5_000), task("2", "pending", T0 - 1_000, { blockedBy: ["1"] }), task("3", "in_progress", T0 - 500)]);
  await render();
  const nodes = cardOf(SID).querySelectorAll("svg.tdag rect.tdag-node");
  assert.equal(nodes.length, 3);
  const ids = [...nodes].map((n) => n.getAttribute("data-id")).sort();
  assert.deepEqual(ids, ["1", "2", "3"]);
  // Each node shows its id and subject, and its status label.
  const text = cardOf(SID).querySelector("svg.tdag")?.textContent ?? "";
  assert.match(text, /#2 subject 2/);
  assert.match(text, /in progress/);
  assert.match(text, /done/);
  assert.match(text, /pending/);
});

test("there is one edge per layout edge, and the DAG sits in a sideways-scrolling wrapper", async () => {
  await loaded;
  const list = [task("1", "pending", T0), task("2", "pending", T0, { blockedBy: ["1"] }), task("3", "pending", T0, { blockedBy: ["1", "2"] })];
  servedBy.set(SID, list);
  await render();
  const expected = layoutTaskDag(list).edges.length;
  assert.equal(expected, 3);
  assert.equal(cardOf(SID).querySelectorAll("svg.tdag path.tdag-edge").length, expected);
  assert.ok(cardOf(SID).querySelector(".card-tasks .task-dag-wrap svg.tdag"));
});

test("an edge from a completed blocker is dashed, an edge from an unfinished blocker is not", async () => {
  await loaded;
  // 1 is completed and blocks 2. 2 is pending and blocks 3.
  servedBy.set(SID, [task("1", "completed", T0 - 5_000), task("2", "pending", T0 - 1_000, { blockedBy: ["1"] }), task("3", "pending", T0 - 500, { blockedBy: ["2"] })]);
  await render();
  const fromDone = cardOf(SID).querySelector('svg.tdag path.tdag-edge[data-from="1"][data-to="2"]');
  const fromOpen = cardOf(SID).querySelector('svg.tdag path.tdag-edge[data-from="2"][data-to="3"]');
  assert.ok(fromDone, "edge 1 -> 2 is drawn");
  assert.ok(fromOpen, "edge 2 -> 3 is drawn");
  assert.ok(fromDone.classList.contains("tdag-edge-done"));
  assert.equal(fromDone.getAttribute("stroke-dasharray"), "4 3");
  assert.ok(!fromOpen.classList.contains("tdag-edge-done"));
  assert.equal(fromOpen.getAttribute("stroke-dasharray"), null);
});

test("a task with an unknown status shows its raw status and no undefined", async () => {
  await loaded;
  servedBy.set(SID, [task("8", "blocked_on_ci", T0 - 200), task("9", "constructor", T0 - 100)]);
  await render();
  const svg = cardOf(SID).querySelector("svg.tdag");
  assert.ok(svg);
  const text = svg.textContent ?? "";
  assert.match(text, /blocked_on_ci/);
  assert.match(text, /constructor/);
  assert.doesNotMatch(text, /undefined/);
  assert.ok(cardOf(SID).querySelector('rect.tdag-node[data-id="8"].tdag-st-blocked_on_ci'));
});

test("the sideways scroll of the DAG is kept across a re-render", async () => {
  await loaded;
  servedBy.set(SID, [task("1", "completed", T0 - 5_000), task("2", "pending", T0 - 1_000, { blockedBy: ["1"] })]);
  await render("before");
  const before = cardOf(SID).querySelector<HTMLElement>(".task-dag-wrap");
  assert.ok(before);
  before.scrollLeft = 60;
  assert.equal(before.scrollLeft, 60);
  // A new title changes the card's html, so the card is rebuilt and the DAG wrapper is replaced.
  await render("after");
  const after = cardOf(SID).querySelector<HTMLElement>(".task-dag-wrap");
  assert.ok(after);
  assert.notEqual(after, before, "the card was rebuilt");
  assert.equal(after.scrollLeft, 60);
});

test("the loading, failed, empty and counts-header texts are unchanged", async () => {
  await loaded;
  servedBy.set(SID, [task("1", "in_progress", T0 - 100), task("2", "completed", T0 - 50)]);
  servedBy.set(EMPTY_SID, []);
  await render();
  assert.equal(cardOf(SID).querySelector(".tasks-head")?.textContent, "2 tasks · 1 in progress · 0 pending · 1 done");
  assert.equal(cardOf(EMPTY_SID).querySelector(".card-tasks")?.textContent, "No tasks recorded for this session.");
  assert.equal(cardOf(FAIL_SID).querySelector(".card-tasks")?.textContent, "Could not load tasks.");
  assert.equal(cardOf(LOAD_SID).querySelector(".card-tasks")?.textContent, "Loading tasks…");
  // The empty, failed and loading panels draw no DAG.
  assert.equal(cardOf(EMPTY_SID).querySelector("svg.tdag"), null);
  assert.equal(cardOf(LOAD_SID).querySelector("svg.tdag"), null);
});
