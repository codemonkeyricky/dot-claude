import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";
import type { BashCall, BashGroup, LiveBashStats, LiveSession, LiveSnapshot } from "../src/types";
import { UNATTRIBUTED } from "../src/bashstats";

// The chart's SVG classes. A CSS rule that targets one of them outside ".chart" would restyle
// the chart (for example ".seg" width collapses the bars).
const CHART_CLASSES = ["grid", "tick", "seg", "col", "sel"];
// Class names used by the session cards. None may be a chart class.
const CARD_CLASSES = [
  "card", "card-main", "card-meta", "card-ctx", "card-figs", "card-subs", "card-link", "ctitle", "dot", "ago",
  "card-tasks", "card-toggles", "tasks", "task-chip",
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

// The long command ellipsizes instead of widening the panel.
test("a long bash command ellipsizes in the commands panel", () => {
  assert.match(liveCss(), /\.bash-cmd \{[^}]*text-overflow: ellipsis/);
});

// ---- DOM tests: the commands panel and the session chip, through the real client (src/livepage.ts) ----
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

const pageDom = new JSDOM(`<!doctype html><html><body>${liveBody}</body></html>`, { url: "http://127.0.0.1/live" });
const pageWin = pageDom.window;
for (const [k, v] of Object.entries({ window: pageWin, document: pageWin.document, localStorage: pageWin.localStorage, EventSource: FakeEventSource })) {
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

test("commands panel: one row per group, run and wait segments, legend, sample as the row title", async () => {
  await livePage;
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload()));
  assert.equal(doc().querySelector<HTMLElement>("#bashPanel")?.hidden, false, "panel shown");
  const rows = doc().querySelectorAll<HTMLElement>("#bash .bash-group");
  assert.equal(rows.length, 1);
  const row = rows[0];
  assert.equal(row.getAttribute("title"), "npm run gates --verbose", "sample is the row title");
  assert.match(row.textContent ?? "", /npm run gates/);
  assert.equal(row.querySelector(".bash-total")?.textContent, "3 min", "total time");
  assert.equal(row.querySelector<HTMLElement>(".bash-seg-run")?.style.width, "66.67%", "run segment");
  assert.equal(row.querySelector<HTMLElement>(".bash-seg-wait")?.style.width, "33.33%", "wait segment");
  assert.match(row.textContent ?? "", /3 runs · p50 30 s · max 2 min · 1 error/);
  const legend = doc().querySelector("#bash .bash-legend")?.textContent ?? "";
  assert.match(legend, /running/);
  assert.match(legend, /waiting on it/);
});

test("capped runs read 'hit time limit', never 'killed'", async () => {
  await livePage;
  const payload = bashPayload({
    groups: [groupOf("sleep 900", { capped: 2 })],
    slowest: [callOf({ capped: true, ms: 180_000, key: "sleep 900", cmd: "sleep 900" })],
  });
  push(snapshotWith([sessionRow("sess-a", "Session A")], payload));
  const panel = doc().querySelector<HTMLElement>("#bash")!;
  assert.match(panel.textContent ?? "", /2 hit time limit/, "group count");
  assert.equal(panel.querySelector(".bash-dur")?.textContent, "≥ 3 min (hit time limit)", "capped call is a floor");
  assert.doesNotMatch(panel.textContent ?? "", /killed/i);
});

test("a capped run of 30 s reads its own duration, not 3 min", async () => {
  await livePage;
  const payload = bashPayload({
    groups: [groupOf("sleep 30", { capped: 1 })],
    slowest: [callOf({ capped: true, ms: 30_000, key: "sleep 30", cmd: "sleep 30" })],
  });
  push(snapshotWith([sessionRow("sess-a", "Session A")], payload));
  const panel = doc().querySelector<HTMLElement>("#bash")!;
  assert.equal(panel.querySelector(".bash-dur")?.textContent, "≥ 30 s (hit time limit)", "capped 30 s call");
});

test("a capped run of 10 min reads its own duration, not 3 min", async () => {
  await livePage;
  const payload = bashPayload({
    groups: [groupOf("npm run long", { capped: 1 })],
    slowest: [callOf({ capped: true, ms: 600_000, key: "npm run long", cmd: "npm run long" })],
  });
  push(snapshotWith([sessionRow("sess-a", "Session A")], payload));
  const panel = doc().querySelector<HTMLElement>("#bash")!;
  assert.equal(panel.querySelector(".bash-dur")?.textContent, "≥ 10 min (hit time limit)", "capped 10 min call");
});

test("a wait call reads 'waiting on <launch>'", async () => {
  await livePage;
  const payload = bashPayload({
    slowest: [callOf({ kind: "wait", key: "sleep 60", cmd: "sleep 60", waitsOn: "npm run dev", ms: 60_000 })],
  });
  push(snapshotWith([sessionRow("sess-a", "Session A")], payload));
  const call = doc().querySelector<HTMLElement>("#bash .bash-call")!;
  assert.match(call.textContent ?? "", /waiting on npm run dev/);
  assert.match(call.textContent ?? "", /1 min/);
  assert.match(call.textContent ?? "", /Session A · executor|Session A · main/, "session title shown");
});

test("the stalled list is absent when empty, and one collapsed line with a count when not", async () => {
  await livePage;
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload({ stalled: [] })));
  assert.equal(doc().querySelector("#bash .bash-toggle"), null, "no stalled toggle");
  assert.doesNotMatch(doc().querySelector("#bash")?.textContent ?? "", /Stalled/);

  const stalled = [callOf({ ms: 9_000_000, key: "sleep 9999", cmd: "sleep 9999" }), callOf({ ms: 8_000_000, key: "sleep 8888", cmd: "sleep 8888" })];
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload({ stalled })));
  const toggle = doc().querySelector<HTMLButtonElement>("#bash .bash-toggle")!;
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  assert.match(toggle.textContent ?? "", /Stalled \/ clock gap · 2 calls/);
  assert.equal(doc().querySelector("#bash .bash-note"), null, "the note shows only when expanded");

  toggle.dispatchEvent(new pageWin.MouseEvent("click", { bubbles: true, detail: 1 }));
  assert.equal(doc().querySelector("#bash .bash-toggle")?.getAttribute("aria-expanded"), "true");
  assert.match(doc().querySelector("#bash .bash-note")?.textContent ?? "", /probably machine sleep or a stall/);

  // Collapse again so later tests start from the default.
  doc().querySelector<HTMLButtonElement>("#bash .bash-toggle")!.dispatchEvent(new pageWin.MouseEvent("click", { bubbles: true, detail: 1 }));
  assert.equal(doc().querySelector("#bash .bash-note"), null);
});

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

test("command text is escaped: markup in a key, sample or command shows as text", async () => {
  await livePage;
  const evil = "<img src=x onerror=1>";
  const payload = bashPayload({ groups: [groupOf(evil, { sample: evil })], slowest: [callOf({ key: evil, cmd: evil })] });
  push(snapshotWith([sessionRow("sess-a", "Session A")], payload));
  const panel = doc().querySelector<HTMLElement>("#bash")!;
  assert.equal(panel.querySelector("img"), null, "no element was created");
  assert.ok(panel.innerHTML.includes("&lt;img src=x onerror=1&gt;"), "escaped in the markup");
  assert.equal(panel.querySelector(".bash-key")?.textContent, evil, "shown as text");
  assert.equal(panel.querySelector(".bash-cmd")?.getAttribute("title"), evil, "full command in the title");
});

test("with no bash field the panel stays hidden, renders nothing, and the session rows still render", async () => {
  await livePage;
  push(snapshotWith([sessionRow("sess-a", "Session A")]));
  assert.equal(doc().querySelector<HTMLElement>("#bashPanel")?.hidden, true);
  assert.equal(doc().querySelector("#bash")?.innerHTML, "");
  assert.equal(doc().querySelector('.card[data-id="sess-a"] .bash-chip'), null);
  assert.ok(doc().querySelector('.card[data-id="sess-a"]'), "the session row is still drawn");
});

// Replaces navigator in the page's global scope (the page reads it at click time).
function stubClipboard(writeText: ((text: string) => Promise<void>) | undefined): void {
  const clipboard = writeText ? { writeText } : undefined;
  Object.defineProperty(globalThis, "navigator", { value: { clipboard }, configurable: true, writable: true });
}

// Lets the promise from the clipboard call settle.
function settle(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

function clickEl(el: Element): void {
  el.dispatchEvent(new pageWin.MouseEvent("click", { bubbles: true, detail: 1 }));
}

test("copy button: one per attributed group row, none on the unattributed row", async () => {
  await livePage;
  const payload = bashPayload({ groups: [groupOf("npm run gates"), groupOf("(wait, unattributed)")] });
  push(snapshotWith([sessionRow("sess-a", "Session A")], payload));
  const rows = doc().querySelectorAll<HTMLElement>("#bash .bash-group");
  assert.equal(rows.length, 2);
  assert.equal(rows[0]?.querySelectorAll("button.bash-copy").length, 1, "attributed group has the button");
  assert.equal(rows[0]?.querySelector("button.bash-copy")?.textContent, "Copy for investigation");
  assert.equal(rows[1]?.querySelectorAll("button.bash-copy").length, 0, "unattributed group has none");
});

test("copy click: the investigation text goes to navigator.clipboard and the button reads Copied across a re-render", async () => {
  await livePage;
  const writeText = mock.fn(async (_text: string) => {});
  stubClipboard(writeText);
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload()));
  clickEl(doc().querySelector("#bash button.bash-copy")!);
  assert.equal(writeText.mock.callCount(), 1, "one clipboard write");
  const text = writeText.mock.calls[0]?.arguments[0] ?? "";
  assert.ok(text.startsWith("Find out why `npm run gates` is slow. Last 24 h: 3 runs,"), text);
  assert.ok(text.includes("Working directory: /home/example/work/app (it may be a worktree"), text);
  assert.ok(text.includes("Transcript: /home/example/.claude/projects/-home-example-app/sess-a.jsonl (session sess-a, agent main)"), text);
  assert.ok(text.includes("```\nnpm run gates --verbose\n```"), text);
  await settle();
  assert.equal(doc().querySelector("#bash button.bash-copy")?.textContent, "Copied");
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload()));
  assert.equal(doc().querySelector("#bash button.bash-copy")?.textContent, "Copied", "a re-render keeps the label");
  assert.equal(doc().querySelector<HTMLElement>("#bashCopy")?.hidden, true, "no fallback box on success");
});

test("copy refused: the text shows in a selected read-only textarea, kept across a re-render", async () => {
  await livePage;
  stubClipboard(async () => {
    throw new Error("clipboard refused");
  });
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload()));
  clickEl(doc().querySelector("#bash button.bash-copy")!);
  await settle();
  const box = doc().querySelector<HTMLElement>("#bashCopy")!;
  assert.equal(box.hidden, false, "fallback box shown");
  const area = box.querySelector<HTMLTextAreaElement>("textarea");
  assert.ok(area, "a textarea holds the text");
  assert.equal(area.readOnly, true);
  assert.ok(area.value.startsWith("Find out why `npm run gates` is slow."), area.value);
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload()));
  assert.equal(box.querySelector("textarea")?.value, area.value, "the panel re-render leaves the box alone");
});

test("no clipboard API: the fallback textarea shows at once", async () => {
  await livePage;
  stubClipboard(undefined);
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload()));
  clickEl(doc().querySelector("#bash button.bash-copy")!);
  const box = doc().querySelector<HTMLElement>("#bashCopy")!;
  assert.equal(box.hidden, false);
  assert.equal(box.querySelector("textarea")?.readOnly, true);
});

test("the unattributed group renders after the script groups, with its wait total and an explanation only", async () => {
  await livePage;
  const unattributed = groupOf(UNATTRIBUTED, { count: 0, runMs: 0, waitMs: 600_000, totalMs: 600_000, p50: 0, p90: 0, max: 0, errors: 0 });
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload({ groups: [unattributed, groupOf("npm run gates")] })));
  const rows = doc().querySelectorAll<HTMLElement>("#bash .bash-group");
  assert.equal(rows.length, 2);
  assert.equal(rows[0]?.classList.contains("bash-unattributed"), false, "script first");
  const last = rows[1]!;
  assert.equal(last.classList.contains("bash-unattributed"), true, "unattributed last");
  assert.ok(last.textContent?.includes("waiting that couldn't be tied to a script"));
  assert.equal(last.textContent?.includes("runs"), false, "no run count");
  assert.equal(last.textContent?.includes("p50"), false, "no percentiles");
  assert.equal(last.querySelectorAll("button.bash-copy").length, 0);
});

test("bars scale to the largest script; the unattributed bar is clamped to full width", async () => {
  await livePage;
  // script max 180 s; unattributed 900 s would be 500% of that without the clamp
  const unattributed = groupOf(UNATTRIBUTED, { count: 0, runMs: 0, waitMs: 900_000, totalMs: 900_000, p50: 0, p90: 0, max: 0, errors: 0 });
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload({ groups: [groupOf("npm run gates"), unattributed] })));
  const rows = doc().querySelectorAll<HTMLElement>("#bash .bash-group");
  assert.equal(rows[0]?.querySelector("i.bash-seg-run")?.getAttribute("style"), "width:66.67%");
  assert.equal(rows[0]?.querySelector("i.bash-seg-wait")?.getAttribute("style"), "width:33.33%");
  assert.equal(rows[1]?.querySelector("i.bash-seg-wait")?.getAttribute("style"), "width:100.00%");
});

test("copy buttons still carry the snapshot index when the unattributed group is listed first", async () => {
  await livePage;
  const unattributed = groupOf(UNATTRIBUTED, { count: 0, runMs: 0, waitMs: 60_000, totalMs: 60_000 });
  push(snapshotWith([sessionRow("sess-a", "Session A")], bashPayload({ groups: [unattributed, groupOf("npm test")] })));
  assert.equal(doc().querySelector("#bash button.bash-copy")?.getAttribute("data-copy-group"), "1");
});
