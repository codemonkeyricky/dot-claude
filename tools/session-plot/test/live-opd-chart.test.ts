import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";
import type { LiveSession, LiveSnapshot } from "../src/types";

// The out/$ overlay under "Tokens per minute" (renderOpdChart in src/livepage.ts). Same jsdom setup as
// live-page.test.ts: the page's markup, a fake EventSource that keeps the snapshot listener, and a mocked
// clock so the one-second tick does not keep the process alive.

const T0 = 1_800_000_000_000; // a whole minute and a whole 5-minute bucket boundary
const MIN = 60_000;
const BUCKET = 5 * MIN;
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

function sessionWith(id: string, title: string, outSeries?: { t: number; out: number; usd: number }[]): LiveSession {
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
    ...(outSeries ? { outSeries } : {}),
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

// The drawn step lines, in DOM order.
function seriesPaths(): { id: string; d: string; style: string }[] {
  return [...doc().querySelectorAll<SVGPathElement>("#opdChart path.opd-series")].map((p) => ({
    id: p.getAttribute("data-id") ?? "",
    d: p.getAttribute("d") ?? "",
    style: p.getAttribute("style") ?? "",
  }));
}

function legendSpans(): HTMLElement[] {
  return [...doc().querySelectorAll<HTMLElement>("#opdLegend span")];
}

test("the out/$ overlay draws one step line per session and a hit column per bucket", async () => {
  await livePage;
  push(
    snapshotWith([
      sessionWith("opd-a", "Alpha", [bucket(T0 - 3 * BUCKET), bucket(T0 - 2 * BUCKET)]),
      sessionWith("opd-b", "Beta", [bucket(T0 - BUCKET)]),
    ]),
  );
  assert.deepEqual(
    seriesPaths().map((p) => p.id),
    ["opd-a", "opd-b"],
  );
  const cols = [...doc().querySelectorAll<SVGRectElement>("#opdChart rect.col")];
  assert.equal(cols.length, 3, "one hit column per 5-minute bucket with data");
  for (const c of cols) {
    assert.equal(c.hasAttribute("data-t"), false, "hit columns carry no data-t, so they do not select a minute");
    assert.match(c.querySelector("title")?.textContent ?? "", /out\/\$ /);
  }
});

test("the out/$ overlay draws at most six sessions, the newest first, and skips sessions without out/$", async () => {
  await livePage;
  const noCost = sessionWith("cap-none", "No cost", [bucket(T0 - BUCKET, 1000, 0)]);
  const many = Array.from({ length: 8 }, (_, i) => sessionWith(`cap-${i + 1}`, `Cap ${i + 1}`, [bucket(T0 - BUCKET)]));
  push(snapshotWith([noCost, ...many]));
  assert.deepEqual(
    seriesPaths().map((p) => p.id),
    ["cap-1", "cap-2", "cap-3", "cap-4", "cap-5", "cap-6"],
  );
  assert.equal(legendSpans().length, 6);
});

test("the out/$ overlay legend lists each drawn session's short title, the full title in its title attribute, escaped", async () => {
  await livePage;
  const long = "A very long session title that keeps going well past forty characters";
  push(
    snapshotWith([
      sessionWith("leg-a", long, [bucket(T0 - BUCKET)]),
      sessionWith("leg-b", "Beta <b>x</b>", [bucket(T0 - BUCKET)]),
    ]),
  );
  const spans = legendSpans();
  assert.equal(spans.length, 2);
  assert.equal(spans[0].textContent, `${long.slice(0, 59)}…`);
  assert.equal(spans[0].getAttribute("title"), long);
  assert.equal(spans[1].textContent, "Beta <b>x</b>");
  assert.equal(spans[1].getAttribute("title"), "Beta <b>x</b>");
  assert.equal(doc().querySelector("#opdLegend b"), null, "markup in a title is shown as text");
  assert.equal(doc().querySelectorAll("#opdLegend .sw").length, 2, "one swatch per drawn session");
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
      sessionWith("dis-a", first, [bucket(T0 - BUCKET)]),
      sessionWith("dis-b", second, [bucket(T0 - BUCKET)]),
    ]),
  );
  const [a, b] = legendSpans().map((s) => s.textContent);
  assert.notEqual(a, b, "titles that differ after character 45 must not look identical in the legend");
  assert.equal(a, `${first.slice(0, 59)}…`);
});

test("the out/$ overlay axis tops out at 1250k for a 993k peak", async () => {
  await livePage;
  push(snapshotWith([sessionWith("top-a", "Top", [bucket(T0 - BUCKET, 993000, 1)])]));
  const yTicks = [...doc().querySelectorAll("#opdChart text.tick")]
    .filter((t) => t.getAttribute("text-anchor") === "end")
    .map((t) => t.textContent);
  assert.deepEqual(yTicks, ["0", "250k", "500k", "750k", "1000k", "1250k"]);
});

test("a session keeps its colour when the snapshot order changes, and a dropped session frees its colour", async () => {
  await livePage;
  const a = sessionWith("col-a", "Col A", [bucket(T0 - BUCKET)]);
  const b = sessionWith("col-b", "Col B", [bucket(T0 - BUCKET)]);
  const c = sessionWith("col-c", "Col C", [bucket(T0 - BUCKET)]);
  push(snapshotWith([a, b, c]));
  const first = Object.fromEntries(seriesPaths().map((p) => [p.id, p.style]));
  assert.notEqual(first["col-a"], first["col-b"]);
  assert.notEqual(first["col-b"], first["col-c"]);

  push(snapshotWith([c, a, b]));
  const reordered = Object.fromEntries(seriesPaths().map((p) => [p.id, p.style]));
  assert.deepEqual(reordered, first);

  push(snapshotWith([c, a]));
  push(snapshotWith([c, a, sessionWith("col-d", "Col D", [bucket(T0 - BUCKET)])]));
  const after = Object.fromEntries(seriesPaths().map((p) => [p.id, p.style]));
  assert.equal(after["col-a"], first["col-a"]);
  assert.equal(after["col-c"], first["col-c"]);
  assert.equal(after["col-d"], first["col-b"], "the new session takes the slot the dropped one freed");
});

test("a missing bucket breaks the step line into two M segments; adjacent buckets stay one", async () => {
  await livePage;
  const gapped = sessionWith("gap-a", "Gap", [
    bucket(T0 - 4 * BUCKET),
    bucket(T0 - 3 * BUCKET),
    bucket(T0 - BUCKET), // T0 - 2 * BUCKET is missing
  ]);
  push(snapshotWith([gapped]));
  const [line] = seriesPaths();
  assert.equal(line.id, "gap-a");
  assert.equal((line.d.match(/M/g) ?? []).length, 2);

  const solid = sessionWith("gap-b", "Solid", [bucket(T0 - 3 * BUCKET), bucket(T0 - 2 * BUCKET), bucket(T0 - BUCKET)]);
  push(snapshotWith([solid]));
  assert.equal((seriesPaths()[0].d.match(/M/g) ?? []).length, 1);
});

test("the out/$ overlay has an axis in k and the empty state when no drawn session has out/$ in the last 8 h", async () => {
  await livePage;
  push(snapshotWith([sessionWith("ax-a", "Axis", [bucket(T0 - BUCKET)])]));
  const yTicks = [...doc().querySelectorAll("#opdChart text.tick")]
    .filter((t) => t.getAttribute("text-anchor") === "end")
    .map((t) => t.textContent);
  assert.deepEqual(yTicks, ["0", "20k", "40k", "60k"]);

  // Empty: no outSeries, and a bucket older than the 8 h window.
  push(snapshotWith([sessionWith("ax-none", "None"), sessionWith("ax-old", "Old", [bucket(T0 - 9 * HOUR)])]));
  const box = doc().getElementById("opdChart");
  assert.equal(box?.textContent, "No out/$ data in the last 8 h.");
  assert.equal(doc().querySelectorAll("#opdChart path.opd-series").length, 0);
  assert.equal(doc().getElementById("opdLegend")?.innerHTML, "");
});
