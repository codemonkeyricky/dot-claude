import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";
import type { LiveSession, LiveSnapshot, LiveTask } from "../src/types";

// Drives the real browser client (src/livepage.ts) in jsdom with made-up task data, and checks the
// order the task DAG renders in: column by column, and inside each column unfinished tasks first,
// then completed, including after a refresh where a task completes.
const T0 = 1_800_000_000_000;
const here = dirname(fileURLToPath(import.meta.url));
const html = readFileSync(join(here, "..", "live.html"), "utf8");
const body = html.slice(html.indexOf("<body"), html.indexOf("</body>")).replace(/^<body[^>]*>/, "");

// The session's task list is open from the start (livepage reads this key when it loads).
const OPEN_KEY = "session-plot.tasksOpen";
const SID = "sess-order";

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
w.localStorage.setItem(OPEN_KEY, JSON.stringify([SID]));

// The task endpoint: each test sets the list the server will return next.
let served: LiveTask[] = [];
const fakeFetch = async (_url: string): Promise<{ ok: boolean; status: number; json: () => Promise<unknown> }> => ({
  ok: true,
  status: 200,
  json: async () => ({ tasks: served }),
});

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

function session(id: string): LiveSession {
  return {
    id,
    projectDir: `-home-example-${id}`,
    title: `session ${id}`,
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

function snapshot(): LiveSnapshot {
  const costByDay = [0, 0, 0, 0, 0, 0, 1].map((cost) => ({ day: 0, cost }));
  const totals = { costToday: 1, costLastHour: 0.5, outLastHour: 2, outToday: 3, cost7d: 1, costByDay };
  return { now: Date.now(), windowMin: 60, totals, perMinute: [], sessions: [session(SID)] };
}

function push(s: LiveSnapshot): void {
  if (!snapshotListener) throw new Error("livepage did not subscribe to snapshots");
  snapshotListener({ data: JSON.stringify(s) });
}

function flush(): Promise<void> {
  return new Promise((r) => setTimeout(r, 5));
}

// The ids of the rendered task nodes, grouped by DAG column. Each group is in DOM order (top to
// bottom within the column), and the groups are in column order (left to right).
function renderedColumns(): string[][] {
  const cols: string[][] = [];
  for (const el of w.document.querySelectorAll<SVGElement>(`.card[data-id="${SID}"] svg.tdag rect.tdag-node`)) {
    const c = Number(el.getAttribute("data-col"));
    (cols[c] ??= []).push(el.getAttribute("data-id") ?? "");
  }
  return cols;
}

function task(id: string, status: string, updatedMs: number, blockedBy: string[] = []): LiveTask {
  return { id, subject: `subject ${id}`, status, blockedBy, updatedMs };
}

test("the task DAG renders unfinished tasks first, then completed newest first, in one column", async () => {
  await loaded;
  // Served in id order (highest first), as the server lists them.
  served = [task("4", "in_progress", T0 - 500), task("3", "completed", T0 - 1_000), task("2", "pending", T0 - 9_000), task("1", "completed", T0 - 5_000)];
  push(snapshot());
  await flush();
  assert.deepEqual(renderedColumns(), [["4", "2", "3", "1"]]);
});

test("the order changes on refresh when a task completes", async () => {
  await loaded;
  // Task 4 completes now (newest time). The page refetches after its 3 s gap; the fake clock moves past it.
  served = [task("4", "completed", T0), task("3", "completed", T0 - 1_000), task("2", "pending", T0 - 9_000), task("1", "completed", T0 - 5_000)];
  mock.timers.tick(4_000);
  push(snapshot());
  await flush();
  assert.deepEqual(renderedColumns(), [["2", "4", "3", "1"]]);
});

test("in_progress renders above a pending task listed first, and both above completed", async () => {
  await loaded;
  served = [task("5", "pending", T0 - 100), task("7", "completed", T0 - 50), task("6", "in_progress", T0 - 200)];
  mock.timers.tick(4_000);
  push(snapshot());
  await flush();
  assert.deepEqual(renderedColumns(), [["6", "5", "7"]]);
});

test("within each column the same status order holds, and columns run left to right by blocking", async () => {
  await loaded;
  // "1" and "9" have no blockers (column 0). "2" and "3" are blocked by "1" (column 1).
  served = [
    task("3", "pending", T0 - 100, ["1"]),
    task("1", "completed", T0 - 300),
    task("9", "pending", T0 - 200),
    task("2", "in_progress", T0 - 150, ["1"]),
  ];
  mock.timers.tick(4_000);
  push(snapshot());
  await flush();
  assert.deepEqual(renderedColumns(), [["9", "1"], ["2", "3"]]);
});
