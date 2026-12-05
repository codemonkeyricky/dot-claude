import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";
import type { LiveSession, LiveSnapshot } from "../src/types";

// The out/$ overlay under "Tokens per minute" (renderOpdChart in src/livepage.ts): the past hour, from the
// 1-minute outHour buckets. Same jsdom setup as live-page.test.ts: the page's markup, a fake EventSource that keeps
// the snapshot listener, and a mocked clock so the one-second tick does not keep the process alive.

const T0 = 1_800_000_000_000; // a whole minute and a whole 10-minute boundary (in UTC)
const MIN = 60_000;
const HOUR = 60 * MIN;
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

const fakeFetch = async (_url: string): Promise<{ ok: boolean; status: number; json: () => Promise<unknown> }> => ({
  ok: true,
  status: 200,
  json: async () => ({ tasks: [], calls: [] }),
});

const pageDom = new JSDOM(`<!doctype html><html><body>${liveBody}</body></html>`, { url: "http://127.0.0.1/live" });
const pageWin = pageDom.window;
for (const [k, v] of Object.entries({ window: pageWin, document: pageWin.document, localStorage: pageWin.localStorage, EventSource: FakeEventSource, fetch: fakeFetch })) {
  Object.defineProperty(globalThis, k, { value: v, configurable: true, writable: true });
}
mock.timers.enable({ apis: ["Date", "setInterval"], now: T0 });
const livePage = import("../src/livepage");

function bucket(t: number, out = 1000, usd = 0.02): { t: number; out: number; usd: number } {
  return { t, out, usd };
}

function sessionWith(
  id: string,
  title: string,
  outHour?: { t: number; out: number; usd: number }[],
  outSeries?: { t: number; out: number; usd: number }[],
  outBase?: { out: number; usd: number },
): LiveSession {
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
    ...(outHour ? { outHour } : {}),
    ...(outSeries ? { outSeries } : {}),
    ...(outBase ? { outBase } : {}),
  };
}

function snapshotWith(sessions: LiveSession[]): LiveSnapshot {
  const costByDay = [0, 0, 0, 0, 0, 0, 1].map((cost) => ({ day: 0, cost }));
  const totals = { costToday: 1, costLastHour: 0.5, outLastHour: 2, outToday: 3, cost7d: 1, costByDay };
  return { now: T0, windowMin: 60, totals, perMinute: [{ t: T0 - 60_000, byModel: {} }], sessions };
}

function push(s: LiveSnapshot): void {
  if (!snapshotListener) throw new Error("livepage did not subscribe to snapshots");
  snapshotListener({ data: JSON.stringify(s) });
}

function doc(): Document {
  return pageWin.document;
}

// The drawn session lines, in DOM order (the all-sessions line is not one of them).
function seriesPaths(): { id: string; d: string; style: string }[] {
  return [...doc().querySelectorAll<SVGPathElement>("#opdChart path.opd-series:not(.opd-all)")].map((p) => ({
    id: p.getAttribute("data-id") ?? "",
    d: p.getAttribute("d") ?? "",
    style: p.getAttribute("style") ?? "",
  }));
}

// The all-sessions line, if drawn.
function allPath(): SVGPathElement | null {
  return doc().querySelector<SVGPathElement>("#opdChart path.opd-series.opd-all");
}

function legendSpans(): HTMLElement[] {
  return [...doc().querySelectorAll<HTMLElement>("#opdLegend span")];
}

function columnTitles(): string[] {
  return [...doc().querySelectorAll("#opdChart rect.col > title")].map((t) => t.textContent ?? "");
}

// One cubic segment of a path: its start point (the M or the previous C's end), two control points and its end.
interface Cubic {
  start: number[];
  c1: number[];
  c2: number[];
  end: number[];
}
function cubics(d: string): Cubic[] {
  const out: Cubic[] = [];
  let at: number[] = [];
  for (const cmd of d.match(/[MC][^MC]*/g) ?? []) {
    const n = (cmd.slice(1).match(/-?\d+(?:\.\d+)?/g) ?? []).map(Number);
    if (cmd[0] === "M") {
      at = n.slice(0, 2);
    } else {
      out.push({ start: at, c1: n.slice(0, 2), c2: n.slice(2, 4), end: n.slice(4, 6) });
      at = n.slice(4, 6);
    }
  }
  return out;
}

// A segment is flat when its endpoints and control points share one y, to the path's rounding.
function isFlat(c: Cubic): boolean {
  const ys = [c.start[1], c.c1[1], c.c2[1], c.end[1]];
  return Math.max(...ys) - Math.min(...ys) < 0.1;
}

// Rises from 10k to 20k across the bucket at -3 minutes, then falls to 7.5k; a bucket is missing at -2 minutes.
function riseFallGap(id: string): LiveSession {
  return sessionWith(id, "Smooth", [
    bucket(T0 - 4 * MIN, 1000, 0.1),
    bucket(T0 - 3 * MIN, 3000, 0.1),
    bucket(T0 - MIN, 500, 0.4),
  ]);
}

test("the cumulative overlay is drawn as smooth C segments, one M across a gap, with no NaN or Infinity", async () => {
  await livePage;
  push(snapshotWith([riseFallGap("smooth-a")]));
  const [line] = seriesPaths();
  assert.ok(cubics(line.d).length > 0, "the line is made of C segments");
  assert.equal((line.d.match(/M/g) ?? []).length, 1, "one M across the gap");
  assert.doesNotMatch(line.d, /NaN|Infinity/);
});

test("the cumulative overlay never overshoots: each C's control points lie between its end points", async () => {
  await livePage;
  push(snapshotWith([riseFallGap("smooth-b")]));
  const cs = cubics(seriesPaths()[0].d);
  assert.ok(cs.length >= 3, "rise and fall give several segments");
  for (const c of cs) {
    const lo = Math.min(c.start[1], c.end[1]) - 0.1;
    const hi = Math.max(c.start[1], c.end[1]) + 0.1;
    for (const y of [c.c1[1], c.c2[1]]) {
      assert.ok(y >= lo && y <= hi, `control y ${y} lies outside the segment ${c.start[1]}..${c.end[1]}`);
    }
  }
});

test("a gap between buckets stays flat: its segment's end points and control points share one y", async () => {
  await livePage;
  push(snapshotWith([riseFallGap("smooth-c")]));
  const cs = cubics(seriesPaths()[0].d);
  assert.ok(
    cs.some((c, i) => i > 0 && i < cs.length - 1 && isFlat(c) && !isFlat(cs[i - 1]) && !isFlat(cs[i + 1])),
    "a flat segment sits between two rising or falling segments",
  );
});

test("a single bucket with no earlier value still draws a visible segment", async () => {
  await livePage;
  push(snapshotWith([sessionWith("one-a", "One", [bucket(T0 - MIN, 1000, 0.02)])]));
  const paths = seriesPaths();
  assert.equal(paths.length, 1);
  assert.doesNotMatch(paths[0].d, /NaN|Infinity/);
  const cs = cubics(paths[0].d);
  assert.equal(cs.length, 1, "the first bucket is one flat segment");
  assert.ok(cs[0].end[0] - cs[0].start[0] > 1, "the segment is wider than a pixel");
});

test("the out/$ overlay draws one step line per session, an all-sessions line, and a hit column per minute with data", async () => {
  await livePage;
  push(
    snapshotWith([
      sessionWith("opd-a", "Alpha", [bucket(T0 - 3 * MIN), bucket(T0 - 2 * MIN)]),
      sessionWith("opd-b", "Beta", [bucket(T0 - MIN)]),
    ]),
  );
  assert.deepEqual(
    seriesPaths().map((p) => p.id),
    ["opd-a", "opd-b"],
  );
  assert.ok(allPath()?.getAttribute("d"), "the all-sessions line is drawn");
  const cols = [...doc().querySelectorAll<SVGRectElement>("#opdChart rect.col")];
  assert.equal(cols.length, 3, "one hit column per 1-minute bucket with data");
  for (const c of cols) {
    assert.equal(c.hasAttribute("data-t"), false, "hit columns carry no data-t, so they do not select a minute");
    assert.match(c.querySelector("title")?.textContent ?? "", /out\/\$ /);
  }
});

test("the out/$ overlay draws at most six sessions, the newest first, and skips sessions without out/$", async () => {
  await livePage;
  const noCost = sessionWith("cap-none", "No cost", [bucket(T0 - MIN, 1000, 0)]);
  const many = Array.from({ length: 8 }, (_, i) => sessionWith(`cap-${i + 1}`, `Cap ${i + 1}`, [bucket(T0 - MIN)]));
  push(snapshotWith([noCost, ...many]));
  assert.deepEqual(
    seriesPaths().map((p) => p.id),
    ["cap-1", "cap-2", "cap-3", "cap-4", "cap-5", "cap-6"],
  );
  assert.equal(legendSpans().length, 7, "the all-sessions entry plus the six drawn sessions");
});

test("the out/$ overlay legend lists the all-sessions line first, then each drawn session's short title with its latest value, escaped", async () => {
  await livePage;
  const long = "A very long session title that keeps going well past forty characters";
  push(
    snapshotWith([
      sessionWith("leg-a", long, [bucket(T0 - MIN)]),
      sessionWith("leg-b", "Beta <b>x</b>", [bucket(T0 - MIN)]),
    ]),
  );
  const spans = legendSpans();
  assert.equal(spans.length, 3);
  assert.equal(spans[0].textContent, "all sessions · 50.0k", "two sessions of 1000 out over 0.02 each: 2000 / 0.04");
  assert.equal(spans[0].getAttribute("title"), "all sessions");
  assert.equal(doc().querySelector("#opdLegend .sw")?.getAttribute("style"), "background:var(--fg)", "all-sessions swatch uses the foreground colour");
  assert.equal(spans[1].textContent, `${long.slice(0, 59)}… · 50.0k`);
  assert.equal(spans[1].getAttribute("title"), long);
  assert.equal(spans[2].textContent, "Beta <b>x</b> · 50.0k");
  assert.equal(spans[2].getAttribute("title"), "Beta <b>x</b>");
  assert.equal(doc().querySelector("#opdLegend b"), null, "markup in a title is shown as text");
  assert.equal(doc().querySelectorAll("#opdLegend .sw").length, 3, "one swatch for all sessions and one per drawn session");
});

test("the out/$ overlay legend keeps titles that differ only after character 45 distinguishable", async () => {
  await livePage;
  const shared = "[dot-claude] cd ~/deploy/dot-claude review claude-gpt";
  const first = `${shared} and code`;
  const second = `${shared} and tests`;
  assert.equal(first.slice(0, 45), second.slice(0, 45), "fixture: titles share their first 45 characters");
  assert.notEqual(first.slice(0, 60), second.slice(0, 60), "fixture: titles differ within the 60-character limit");
  push(
    snapshotWith([
      sessionWith("dis-a", first, [bucket(T0 - MIN)]),
      sessionWith("dis-b", second, [bucket(T0 - MIN)]),
    ]),
  );
  const [, a, b] = legendSpans().map((s) => s.textContent);
  assert.notEqual(a, b, "titles that differ after character 45 must not look identical in the legend");
  assert.equal(a, `${first.slice(0, 59)}… · 50.0k`);
});

test("the out/$ overlay axis tops out at 1250k for a 993k peak", async () => {
  await livePage;
  push(snapshotWith([sessionWith("top-a", "Top", [bucket(T0 - MIN, 993000, 1)])]));
  const yTicks = [...doc().querySelectorAll("#opdChart text.tick")]
    .filter((t) => t.getAttribute("text-anchor") === "end")
    .map((t) => t.textContent);
  assert.deepEqual(yTicks, ["0", "250k", "500k", "750k", "1000k", "1250k"]);
});

test("a session keeps its colour when the snapshot order changes, and a dropped session frees its colour", async () => {
  await livePage;
  const a = sessionWith("col-a", "Col A", [bucket(T0 - MIN)]);
  const b = sessionWith("col-b", "Col B", [bucket(T0 - MIN)]);
  const c = sessionWith("col-c", "Col C", [bucket(T0 - MIN)]);
  push(snapshotWith([a, b, c]));
  const first = Object.fromEntries(seriesPaths().map((p) => [p.id, p.style]));
  assert.notEqual(first["col-a"], first["col-b"]);
  assert.notEqual(first["col-b"], first["col-c"]);

  push(snapshotWith([c, a, b]));
  const reordered = Object.fromEntries(seriesPaths().map((p) => [p.id, p.style]));
  assert.deepEqual(reordered, first);

  push(snapshotWith([c, a]));
  push(snapshotWith([c, a, sessionWith("col-d", "Col D", [bucket(T0 - MIN)])]));
  const after = Object.fromEntries(seriesPaths().map((p) => [p.id, p.style]));
  assert.equal(after["col-a"], first["col-a"]);
  assert.equal(after["col-c"], first["col-c"]);
  assert.equal(after["col-d"], first["col-b"], "the new session takes the slot the dropped one freed");
});

test("a missing minute does not break the cumulative line: the value is held, so the line is one M segment", async () => {
  await livePage;
  const gapped = sessionWith("gap-a", "Gap", [
    bucket(T0 - 4 * MIN),
    bucket(T0 - 3 * MIN),
    bucket(T0 - MIN), // T0 - 2 * MIN is missing
  ]);
  push(snapshotWith([gapped]));
  const [line] = seriesPaths();
  assert.equal(line.id, "gap-a");
  assert.equal((line.d.match(/M/g) ?? []).length, 1, "the held value bridges the gap");
  assert.ok(line.d.includes("C"), "the curve joins the buckets on either side");

  const solid = sessionWith("gap-b", "Solid", [bucket(T0 - 3 * MIN), bucket(T0 - 2 * MIN), bucket(T0 - MIN)]);
  push(snapshotWith([solid]));
  assert.equal((seriesPaths()[0].d.match(/M/g) ?? []).length, 1);
});

test("the overlay sums start at zero: outBase and older out/$ outside the past hour are ignored", async () => {
  await livePage;
  // The hour's buckets alone: 1000/0.1 = 10.0k, then (1000 + 500) / (0.1 + 0.4) = 3.0k. outBase (3000/0.1) and the
  // 8 h-old outSeries bucket would have made them 40.0k and 15.0k.
  push(
    snapshotWith([
      sessionWith(
        "cum-a",
        "Cum",
        [bucket(T0 - 2 * MIN, 1000, 0.1), bucket(T0 - MIN, 500, 0.4)],
        [bucket(T0 - 3 * HOUR, 9000, 0.1)],
        { out: 3000, usd: 0.1 },
      ),
    ]),
  );
  const titles = columnTitles();
  assert.equal(titles.length, 2);
  assert.ok(titles[0].includes("Cum · cumulative out/$ 10.0k"), titles[0]);
  assert.ok(titles[1].includes("Cum · cumulative out/$ 3.0k"), titles[1]);
  assert.ok(titles[0].includes("all sessions · cumulative out/$ 10.0k · 1k out"), `all-sessions tooltip: ${titles[0]}`);
  assert.ok(titles[1].includes("all sessions · cumulative out/$ 3.0k · 2k out"), `all-sessions tooltip: ${titles[1]}`);
});

test("a bucket starting at the window start is drawn from x0; one that ended at x0 is outside the past hour", async () => {
  await livePage;
  // At x0 (one hour before the minute): 1000/0.02 = 50.0k. The in-window minute then makes 2000/0.08 = 25.0k.
  push(snapshotWith([sessionWith("old-a", "Old", [bucket(T0 - HOUR, 1000, 0.02), bucket(T0 - MIN, 1000, 0.06)])]));
  const [line] = seriesPaths();
  assert.ok(line.d.startsWith("M52.0 "), `the line starts at the window's left edge (x0): ${line.d}`);
  assert.equal((line.d.match(/M/g) ?? []).length, 1);
  const titles = columnTitles();
  assert.equal(titles.length, 2, "one column per minute with data, including the one at x0");
  assert.ok(titles[1].includes("Old · cumulative out/$ 25.0k"), `the running sum counts the bucket at x0: ${titles[1]}`);

  // A bucket that ended at x0 is outside the window: it is ignored, so the sums start at zero for the rest.
  push(snapshotWith([sessionWith("ended-a", "Ended", [bucket(T0 - HOUR - MIN, 1000, 0.02), bucket(T0 - MIN, 1000, 0.06)])]));
  const [ended] = seriesPaths();
  assert.ok(!ended.d.startsWith("M52.0 "), "no line at x0 when the only earlier bucket has ended");
  const endedTitles = columnTitles();
  assert.equal(endedTitles.length, 1, "only the in-window minute has a column");
  assert.ok(endedTitles[0].includes("Ended · cumulative out/$ 16.7k"), `1000 / 0.06 from zero: ${endedTitles[0]}`);
});

test("no line is drawn before the first bucket: the curve starts at that minute", async () => {
  await livePage;
  push(snapshotWith([sessionWith("late-a", "Late", [bucket(T0 - 10 * MIN, 1000, 0.02)])]));
  const [line] = seriesPaths();
  assert.ok(!line.d.startsWith("M52.0 "), "nothing at the window's left edge");
  const x = Number(/^M(-?\d+(?:\.\d+)?)/.exec(line.d)?.[1]);
  // The minute 50 min into the 60-min window: 52 + 283 * 50 / 60 = 287.8 on a 343 px wide chart.
  assert.ok(x > 280 && x < 295, `the first M is at the first bucket (x ${x})`);
});

test("the all-sessions line sums every session's past hour, including one that is not drawn", async () => {
  await livePage;
  // Seven sessions, session i with i * 1000 out and 0.02 $ in the last minute. Only the first six are drawn.
  const sessions = Array.from({ length: 7 }, (_, i) =>
    sessionWith(`all-${i + 1}`, `All ${i + 1}`, [bucket(T0 - MIN, (i + 1) * 1000, 0.02)]),
  );
  push(snapshotWith(sessions));
  assert.deepEqual(
    seriesPaths().map((p) => p.id),
    ["all-1", "all-2", "all-3", "all-4", "all-5", "all-6"],
    "the seventh session is not drawn on its own",
  );
  const line = allPath();
  assert.ok(line, "the all-sessions line is drawn");
  assert.equal(line?.getAttribute("stroke-width"), "3");
  assert.equal(line?.getAttribute("style"), "stroke:var(--fg)");
  const children = [...doc().querySelectorAll("#opdChart > svg > *")];
  const sessionIdx = children.flatMap((el, i) => (el.hasAttribute("data-id") ? [i] : []));
  assert.equal(sessionIdx.length, 6, "six session lines carry a data-id");
  assert.ok(children.indexOf(line as Element) > Math.max(...sessionIdx), "the all-sessions line is drawn on top of the session lines");
  // (1 + 2 + ... + 7) * 1000 = 28000 out over 7 * 0.02 = 0.14 $: 200.0k. Six sessions alone would give 175.0k.
  assert.equal(legendSpans()[0].textContent, "all sessions · 200.0k");
  const titles = columnTitles();
  assert.equal(titles.length, 1);
  assert.ok(titles[0].includes("all sessions · cumulative out/$ 200.0k · 28k out"), titles[0]);
});

test("the out/$ overlay has an axis in k and the empty state when no session has out/$ in the past hour", async () => {
  await livePage;
  push(snapshotWith([sessionWith("ax-a", "Axis", [bucket(T0 - MIN)])]));
  const yTicks = [...doc().querySelectorAll("#opdChart text.tick")]
    .filter((t) => t.getAttribute("text-anchor") === "end")
    .map((t) => t.textContent);
  assert.deepEqual(yTicks, ["0", "20k", "40k", "60k"]);

  // Empty: no outHour, and a bucket that ended at the window's start.
  push(snapshotWith([sessionWith("ax-none", "None"), sessionWith("ax-old", "Old", [bucket(T0 - HOUR - MIN)])]));
  const box = doc().getElementById("opdChart");
  assert.equal(box?.textContent, "No out/$ data in the last hour.");
  assert.equal(doc().querySelectorAll("#opdChart path.opd-series").length, 0);
  assert.equal(doc().getElementById("opdLegend")?.innerHTML, "");
});

test("the overlay's time labels are at local whole 10-minute marks inside the hour", async () => {
  await livePage;
  push(snapshotWith([sessionWith("tk-a", "Ticks", [bucket(T0 - MIN)])]));
  const labels = [...doc().querySelectorAll("#opdChart text.tick")]
    .filter((t) => t.getAttribute("text-anchor") === "middle")
    .map((t) => t.textContent ?? "");
  const hm = (t: number): string => {
    const d = new Date(t);
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  };
  // 343 px wide: 10-minute spacing is 47 px, so every mark is kept. The window's two ends are inside the edge margin.
  assert.deepEqual(labels, [50, 40, 30, 20, 10].map((m) => hm(T0 - m * MIN)), "oldest first");
});
