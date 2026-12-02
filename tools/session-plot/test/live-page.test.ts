import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";
import type { BashCall, BashGroup, LiveBashStats, LiveSession, LiveSnapshot } from "../src/types";

// The chart's SVG classes. A CSS rule that targets one of them outside ".chart" would restyle
// the chart (for example ".seg" width collapses the bars).
const CHART_CLASSES = ["grid", "tick", "seg", "col", "sel"];
// Class names used by the session cards. None may be a chart class.
const CARD_CLASSES = [
  "card", "card-main", "card-meta", "card-ctx", "card-figs", "card-subs", "card-link", "ctitle", "dot", "ago",
  "card-tasks", "card-toggles", "tasks", "task-chip",
  "task-dag-wrap", "tdag", "tdag-node", "tdag-line", "tdag-title", "tdag-meta", "tdag-ago", "tdag-edge", "tdag-edge-done",
  "tdag-arrow", "tdag-st-pending", "tdag-st-in_progress", "tdag-st-completed",
];

function liveCss(): string {
  const here = dirname(fileURLToPath(import.meta.url));
  return readFileSync(join(here, "..", "live.html"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
}

// Selector text of every rule (the part before each "{").
function selectors(css: string): string[] {
  return [...css.matchAll(/([^{}]+)\{/g)].map((m) => m[1].trim());
}

// The bar rects carry class "seg" (src/livepage.ts). A CSS rule for ".seg" would restyle them.
test("live.html has no CSS selector .seg, which the chart bars use", () => {
  assert.doesNotMatch(liveCss(), /\.seg(?![\w-])/);
});

test("every CSS selector that names a chart class is scoped under .chart", () => {
  const offenders = selectors(liveCss()).filter((sel) => {
    const usesChartClass = CHART_CLASSES.some((c) => new RegExp(`\\.${c}(?![\\w-])`).test(sel));
    return usesChartClass && !sel.split(",").every((part) => part.trim().startsWith(".chart"));
  });
  assert.deepEqual(offenders, []);
});

test("the session card class names do not collide with chart SVG classes", () => {
  const clash = CARD_CLASSES.filter((c) => CHART_CLASSES.includes(c));
  assert.deepEqual(clash, []);
});

// The row has no Cost/Tokens figures toggle any more, and the page no longer reads or writes the
// old per-card mode key or its classes.
test("the live page has no figures toggle and no card-mode storage", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const src = readFileSync(join(here, "..", "src", "livepage.ts"), "utf8");
  const page = readFileSync(join(here, "..", "live.html"), "utf8");
  for (const text of [src, page]) {
    assert.doesNotMatch(text, /mode-toggle|mode-btn|session-plot\.cardMode|cardMode/);
  }
});

// Session titles are shown in full (the title is clamped by CSS, not cut in the script).
test("the card title is not shortened in the script", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const src = readFileSync(join(here, "..", "src", "livepage.ts"), "utf8");
  assert.doesNotMatch(src, /shorten\(x\.title/);
});

// The title wraps to two lines; the card-meta rule may not force nowrap onto the title.
test("the card title clamps to two lines and is not forced onto one line", () => {
  const css = liveCss();
  assert.match(css, /\.ctitle \{[^}]*-webkit-line-clamp: 2/);
  assert.doesNotMatch(css, /\.card-meta, \.ctitle/);
});

// The title link no longer stretches over the whole row: a click on the row body toggles the task list.
test("the title link has no full-row overlay", () => {
  assert.doesNotMatch(liveCss(), /\.card-link::after/);
});

// The task list is a full-width row under the card, and it has its own page-level styles.
test("live.html styles the full-width task panel", () => {
  const css = liveCss();
  assert.match(css, /\.card-tasks \{[^}]*grid-column: 1 \/ -1/);
  assert.match(css, /\.card-tasks \{[^}]*max-height: 60vh/);
  assert.match(css, /\.tasks-toggle \{/);
});

// The open state is stored under its own key, and the tasks come from the server's task endpoint.
test("livepage.ts stores the open task lists and fetches them from /api/live/tasks", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const src = readFileSync(join(here, "..", "src", "livepage.ts"), "utf8");
  assert.match(src, /"session-plot\.tasksOpen"/);
  assert.match(src, /\/api\/live\/tasks\?session=/);
});

// The long command ellipsizes instead of widening the bash list.
test("a long bash command ellipsizes in the per-session bash list", () => {
  assert.match(liveCss(), /\.bash-cmd \{[^}]*text-overflow: ellipsis/);
});

// ---- DOM tests: the session chip, through the real client (src/livepage.ts) ----
// Same setup as live-card-meta.test.ts: the page's markup in jsdom, a fake EventSource that keeps the
// snapshot listener, and a mocked clock so the one-second tick does not keep the process alive.

const T0 = 1_800_000_000_000;
const pageDir = dirname(fileURLToPath(import.meta.url));
const liveMarkup = readFileSync(join(pageDir, "..", "live.html"), "utf8");
const liveBody = liveMarkup.slice(liveMarkup.indexOf("<body"), liveMarkup.indexOf("</body>")).replace(/^<body[^>]*>/, "");

let snapshotListener: ((ev: { data: string }) => void) | undefined;
class FakeEventSource {
  onopen: unknown = null;
  onerror: unknown = null;
  constructor(_url: string) {}
  addEventListener(type: string, fn: (ev: { data: string }) => void): void {
    if (type === "snapshot") snapshotListener = fn;
  }
}

// The per-card Bash list loads /api/live/bash for each session. Each test sets the calls served for its session.
const servedBash = new Map<string, BashCall[]>();
const fakeFetch = async (url: string): Promise<{ ok: boolean; status: number; json: () => Promise<unknown> }> => {
  const u = new URL(url, "http://127.0.0.1/live");
  if (u.pathname !== "/api/live/bash") return { ok: true, status: 200, json: async () => ({ tasks: [] }) };
  const sid = u.searchParams.get("session") ?? "";
  return { ok: true, status: 200, json: async () => ({ calls: servedBash.get(sid) ?? [] }) };
};

const pageDom = new JSDOM(`<!doctype html><html><body>${liveBody}</body></html>`, { url: "http://127.0.0.1/live" });
const pageWin = pageDom.window;
for (const [k, v] of Object.entries({ window: pageWin, document: pageWin.document, localStorage: pageWin.localStorage, EventSource: FakeEventSource, fetch: fakeFetch })) {
  Object.defineProperty(globalThis, k, { value: v, configurable: true, writable: true });
}
mock.timers.enable({ apis: ["Date", "setInterval"], now: T0 });
const livePage = import("../src/livepage");

type SnapWithBash = LiveSnapshot & { bash?: LiveBashStats };

function sessionRow(id: string, title: string): LiveSession {
  return {
    id,
    projectDir: `-home-example-${id}`,
    title,
    lastActivity: T0 - 5_000,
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
    branches: {
      start: T0 - 600_000,
      end: T0 - 1_000,
      trunk: [[T0 - 600_000, T0 - 1_000]],
      branches: [],
      agenticMs: 0,
      activeMs: 0,
      maxLane: 0,
      mainTurns: 2,
      agenticTurns: 0,
    },
  };
}

function snapshotWith(sessions: LiveSession[], bash?: LiveBashStats): SnapWithBash {
  const costByDay = [0, 0, 0, 0, 0, 0, 1].map((cost) => ({ day: 0, cost }));
  const totals = { costToday: 1, costLastHour: 0.5, outLastHour: 2, outToday: 3, cost7d: 1, costByDay };
  const s: SnapWithBash = { now: T0, windowMin: 60, totals, perMinute: [{ t: T0 - 60_000, byModel: {} }], sessions };
  if (bash) s.bash = bash;
  return s;
}

function push(s: LiveSnapshot): void {
  if (!snapshotListener) throw new Error("livepage did not subscribe to snapshots");
  snapshotListener({ data: JSON.stringify(s) });
}

function groupOf(key: string, over: Partial<BashGroup> = {}): BashGroup {
  return {
    key,
    count: 3,
    runMs: 120_000,
    waitMs: 60_000,
    totalMs: 180_000,
    p50: 30_000,
    p90: 90_000,
    max: 90_000,
    errors: 1,
    capped: 0,
    sample: `${key} --verbose`,
    example: {
      cwd: "/home/example/work/app",
      transcript: "/home/example/.claude/projects/-home-example-app/sess-a.jsonl",
      sessionId: "sess-a",
      agentId: null,
      start: T0 - 3_600_000,
      ms: 90_000,
      capped: false,
      kind: "run",
      cmd: `${key} --verbose`,
      cmdTruncated: false,
    },
    ...over,
  };
}

function callOf(over: Partial<BashCall> = {}): BashCall {
  return {
    sessionId: "sess-a",
    agentId: null,
    start: T0 - 3_600_000,
    ms: 200_000,
    key: "npm run gates",
    cmd: "npm run gates",
    isError: false,
    capped: false,
    kind: "run",
    waitsOn: null,
    ...over,
  };
}

function bashPayload(over: Partial<LiveBashStats> = {}): LiveBashStats {
  return {
    groups: [groupOf("npm run gates")],
    slowest: [callOf()],
    stalled: [],
    perSession: { "sess-a": { busyPct: 62, bashMs: 14_760_000, calls: 5 } },
    calls: 5,
    totalMs: 180_000,
    ...over,
  };
}

function doc(): Document {
  return pageWin.document;
}

function flush(): Promise<void> {
  return new Promise((r) => setTimeout(r, 5));
}

// Pushes one session card, opens its Bash list (serving the given calls), and returns the card.
async function openCardBash(sid: string, calls: BashCall[]): Promise<HTMLElement> {
  servedBash.set(sid, calls);
  push(snapshotWith([sessionRow(sid, "Session A")]));
  await flush();
  doc().querySelector<HTMLButtonElement>(`.card[data-id="${sid}"] button.bash-row-toggle`)?.click();
  await flush();
  const card = doc().querySelector<HTMLElement>(`.card[data-id="${sid}"]`);
  if (!card?.querySelector(".card-bash")) throw new Error(`no Bash list on card ${sid}`);
  return card;
}

test("a session row gets a bash chip with its busy share and time; none without an entry or with zero time", async () => {
  await livePage;
  const payload = bashPayload({
    perSession: {
      "sess-a": { busyPct: 62, bashMs: 14_760_000, calls: 5 },
      "sess-b": { busyPct: 0, bashMs: 0, calls: 1 },
    },
  });
  push(snapshotWith([sessionRow("sess-a", "A"), sessionRow("sess-b", "B"), sessionRow("sess-c", "C")], payload));
  const chip = doc().querySelector<HTMLElement>('.card[data-id="sess-a"] .bash-chip');
  assert.equal(chip?.textContent, "bash 62% · 4.1 h");
  assert.match(chip?.getAttribute("title") ?? "", /share of this session's active time with at least one Bash command running/);
  assert.equal(doc().querySelector('.card[data-id="sess-b"] .bash-chip'), null, "zero bashMs: no chip");
  assert.equal(doc().querySelector('.card[data-id="sess-c"] .bash-chip'), null, "no entry: no chip");
});

test("with no bash field the session rows still render, with no chip and no Commands panel", async () => {
  await livePage;
  push(snapshotWith([sessionRow("sess-a", "Session A")]));
  assert.equal(doc().querySelector('[aria-label="Bash commands, last 24 hours"]'), null, "no Commands panel in the page");
  assert.equal(doc().querySelector('.card[data-id="sess-a"] .bash-chip'), null);
  assert.ok(doc().querySelector('.card[data-id="sess-a"]'), "the session row is still drawn");
});

test("the per-session Bash list: capped runs read 'hit time limit', never 'killed'", async () => {
  await livePage;
  const sid = "sess-capped";
  const card = await openCardBash(sid, [
    callOf({ sessionId: sid, capped: true, ms: 180_000, key: "sleep 900", cmd: "sleep 900" }),
    callOf({ sessionId: sid, capped: true, ms: 180_000, key: "sleep 901", cmd: "sleep 901" }),
  ]);
  const durs = [...card.querySelectorAll(".card-bash .bash-dur")].map((el) => el.textContent);
  assert.deepEqual(durs, ["≥ 3 min (hit time limit)", "≥ 3 min (hit time limit)"], "both capped calls are floors");
  assert.doesNotMatch(card.querySelector(".card-bash")?.textContent ?? "", /killed/i);
});

test("the per-session Bash list: a capped run of 30 s reads its own duration, not 3 min", async () => {
  await livePage;
  const sid = "sess-capped-30s";
  const card = await openCardBash(sid, [callOf({ sessionId: sid, capped: true, ms: 30_000, key: "sleep 30", cmd: "sleep 30" })]);
  const dur = card.querySelector(".card-bash .bash-dur")?.textContent ?? "";
  assert.equal(dur, "≥ 30 s (hit time limit)", "capped 30 s call");
  assert.doesNotMatch(dur, /3 min/);
});

test("the per-session Bash list: a capped run of 10 min reads its own duration, not 3 min", async () => {
  await livePage;
  const sid = "sess-capped-10m";
  const card = await openCardBash(sid, [callOf({ sessionId: sid, capped: true, ms: 600_000, key: "npm run long", cmd: "npm run long" })]);
  const dur = card.querySelector(".card-bash .bash-dur")?.textContent ?? "";
  assert.equal(dur, "≥ 10 min (hit time limit)", "capped 10 min call");
  assert.doesNotMatch(dur, /3 min/);
});

test("the per-session Bash list: a wait call reads 'waiting on <launch>'", async () => {
  await livePage;
  const sid = "sess-wait";
  const card = await openCardBash(sid, [
    callOf({ sessionId: sid, kind: "wait", key: "sleep 60", cmd: "sleep 60", waitsOn: "npm run dev", ms: 60_000 }),
  ]);
  const where = card.querySelector(".card-bash .bash-where")?.textContent ?? "";
  assert.equal(where, "main · waiting on npm run dev", "agent and launch the wait is on");
  assert.equal(card.querySelector(".card-bash .bash-dur")?.textContent, "1 min", "wait duration");
});

test("the per-session Bash list: command text is escaped, markup in a key or command shows as text", async () => {
  await livePage;
  const sid = "sess-escape";
  const evil = "<img src=x onerror=1>";
  const card = await openCardBash(sid, [callOf({ sessionId: sid, key: evil, cmd: evil })]);
  const list = card.querySelector<HTMLElement>(".card-bash")!;
  assert.equal(list.querySelector("img"), null, "no element was created");
  assert.ok(list.innerHTML.includes("&lt;img src=x onerror=1&gt;"), "escaped in the markup");
  assert.equal(list.querySelector(".bash-ckey")?.textContent, evil, "key shown as text");
  assert.equal(list.querySelector(".bash-cmd")?.getAttribute("title"), evil, "full command in the title");
  assert.equal(list.querySelector(".bash-where")?.textContent, "main", "session and agent text");
});
