import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";
import type { BashCall, LiveSession, LiveSnapshot } from "../src/types";

// Drives the real browser client (src/livepage.ts) in jsdom with a stubbed /api/live/bash. Checks the
// card's "▸ bash" toggle, the longest-first order capped at ten, the saved open state, a failed
// request, and that a click inside the Bash list leaves the task list alone.
const T0 = 1_800_000_000_000;
const here = dirname(fileURLToPath(import.meta.url));
const html = readFileSync(join(here, "..", "live.html"), "utf8");
const body = html.slice(html.indexOf("<body"), html.indexOf("</body>")).replace(/^<body[^>]*>/, "");

const BASH_KEY = "session-plot.bashOpen";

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

// The Bash endpoint: each test sets the calls served for its session (or makes the request fail).
const servedBash = new Map<string, BashCall[]>();
const failBash = new Set<string>();
const fakeFetch = async (
  url: string,
): Promise<{ ok: boolean; status: number; json: () => Promise<unknown> }> => {
  const u = new URL(url, "http://127.0.0.1/live");
  if (u.pathname !== "/api/live/bash") return { ok: true, status: 200, json: async () => ({ tasks: [] }) };
  const sid = u.searchParams.get("session") ?? "";
  if (failBash.has(sid)) throw new Error("network down");
  return { ok: true, status: 200, json: async () => ({ calls: servedBash.get(sid) ?? [] }) };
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

// Fake clock for Date (the fetch gap) and the one-second tick. setTimeout stays real.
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

function snapshot(ids: string[]): LiveSnapshot {
  const costByDay = [0, 0, 0, 0, 0, 0, 1].map((cost) => ({ day: 0, cost }));
  const totals = { costToday: 1, costLastHour: 0.5, outLastHour: 2, outToday: 3, cost7d: 1, costByDay };
  return { now: Date.now(), windowMin: 60, totals, perMinute: [], sessions: ids.map(session) };
}

function push(s: LiveSnapshot): void {
  if (!snapshotListener) throw new Error("livepage did not subscribe to snapshots");
  snapshotListener({ data: JSON.stringify(s) });
}

function flush(): Promise<void> {
  return new Promise((r) => setTimeout(r, 5));
}

// A main-session Bash call of the given duration. The key names the duration, so rows read back by key.
function call(sid: string, ms: number): BashCall {
  return {
    sessionId: sid,
    agentId: null,
    start: T0,
    ms,
    key: `ms-${ms}`,
    cmd: `sleep ${ms}`,
    isError: false,
    capped: false,
    kind: "run",
    waitsOn: null,
  };
}

function cardOf(sid: string): HTMLElement | null {
  return w.document.querySelector<HTMLElement>(`.card[data-id="${sid}"]`);
}

function bashToggleOf(sid: string): HTMLButtonElement | null {
  return cardOf(sid)?.querySelector<HTMLButtonElement>("button.bash-row-toggle") ?? null;
}

// The keys of the rendered Bash rows for a session, in display order.
function bashKeysOf(sid: string): string[] {
  return [...(cardOf(sid)?.querySelectorAll<HTMLElement>(".card-bash .bash-ckey") ?? [])].map((el) => el.textContent ?? "");
}

test("the bash button opens and closes the card's Bash list", async () => {
  await loaded;
  const sid = "sess-toggle";
  servedBash.set(sid, [call(sid, 5_000)]);
  push(snapshot([sid]));
  await flush();
  assert.equal(cardOf(sid)?.querySelector(".card-bash"), null);
  assert.equal(bashToggleOf(sid)?.textContent, "▸ bash");
  assert.equal(bashToggleOf(sid)?.getAttribute("aria-expanded"), "false");

  bashToggleOf(sid)?.click();
  await flush();
  assert.equal(bashToggleOf(sid)?.textContent, "▾ bash");
  assert.equal(bashToggleOf(sid)?.getAttribute("aria-expanded"), "true");
  assert.deepEqual(bashKeysOf(sid), ["ms-5000"]);

  bashToggleOf(sid)?.click();
  assert.equal(cardOf(sid)?.querySelector(".card-bash"), null);
  assert.equal(bashToggleOf(sid)?.textContent, "▸ bash");
});

test("the Bash list shows at most ten calls, longest first", async () => {
  await loaded;
  const sid = "sess-rows";
  // Twelve calls in no particular order: the two shortest must be left out.
  const ms = [4_000, 90_000, 1_000, 30_000, 70_000, 2_000, 110_000, 8_000, 50_000, 3_000, 20_000, 60_000];
  servedBash.set(sid, ms.map((m) => call(sid, m)));
  push(snapshot([sid]));
  await flush();
  bashToggleOf(sid)?.click();
  await flush();
  const expected = [...ms].sort((a, b) => b - a).slice(0, 10).map((m) => `ms-${m}`);
  assert.deepEqual(bashKeysOf(sid), expected);
  assert.equal(cardOf(sid)?.querySelectorAll(".card-bash ol.bash-top > li.bash-call").length, 10);
});

test("the open Bash list is saved in localStorage", async () => {
  await loaded;
  const sid = "sess-saved";
  servedBash.set(sid, [call(sid, 1_000)]);
  push(snapshot([sid]));
  await flush();
  bashToggleOf(sid)?.click();
  await flush();
  const opened = JSON.parse(w.localStorage.getItem(BASH_KEY) ?? "[]") as string[];
  assert.ok(opened.includes(sid));
  bashToggleOf(sid)?.click();
  const closed = JSON.parse(w.localStorage.getItem(BASH_KEY) ?? "[]") as string[];
  assert.ok(!closed.includes(sid));
});

test("a failed Bash request says so in the panel", async () => {
  await loaded;
  const sid = "sess-failed";
  failBash.add(sid);
  push(snapshot([sid]));
  await flush();
  bashToggleOf(sid)?.click();
  await flush();
  assert.equal(cardOf(sid)?.querySelector(".card-bash p")?.textContent, "Could not load Bash calls.");
});

test("a click inside the Bash list does not toggle the task list", async () => {
  await loaded;
  const sid = "sess-inside";
  servedBash.set(sid, [call(sid, 5_000)]);
  push(snapshot([sid]));
  await flush();
  bashToggleOf(sid)?.click();
  await flush();
  assert.equal(cardOf(sid)?.querySelector(".card-tasks"), null);

  cardOf(sid)?.querySelector<HTMLElement>(".card-bash .bash-cmd")?.click();
  await flush();
  assert.equal(cardOf(sid)?.querySelector(".card-tasks"), null);
  assert.equal(cardOf(sid)?.querySelector(".tasks-toggle")?.getAttribute("aria-expanded"), "false");
  assert.ok(cardOf(sid)?.querySelector(".card-bash"), "the Bash list stays open");
});
