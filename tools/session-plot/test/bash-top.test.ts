import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync, appendFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { topCallsBySession, type BashSpan } from "../src/bashstats";
import { LiveIndex } from "../src/live";
import type { LiveBashStats, LiveSnapshot } from "../src/types";

// Made-up ids, paths and commands only.
const T0 = Date.parse("2026-11-30T10:00:00.000Z");
const SEC = 1000;
const MINUTE = 60_000;
const SID = "bbbbbbbb-0000-0000-0000-000000000002";
const SID2 = "cccccccc-0000-0000-0000-000000000003";
const PROJ = "proj-top";
const MODEL = "claude-opus-5-5";

function span(sessionId: string, start: number, ms: number, over: Partial<BashSpan> = {}): BashSpan {
  return {
    sessionId,
    agentId: null,
    sub: false,
    start,
    end: start + ms,
    ms,
    cmd: `cmd ${start}`,
    cmdFull: `cmd ${start}`,
    cmdTruncated: false,
    cwd: null,
    transcript: null,
    key: `key ${start}`,
    isError: false,
    bg: false,
    gap: false,
    capped: false,
    kind: "run",
    waitsOn: null,
    ...over,
  };
}

test("calls are split per session and each list holds only its own session", () => {
  const spans = [
    span("s-a", T0, 3 * SEC),
    span("s-b", T0 + 1, 9 * SEC),
    span("s-a", T0 + 2, 5 * SEC),
  ];
  const top = topCallsBySession(spans);
  assert.deepEqual([...top.keys()].sort(), ["s-a", "s-b"]);
  assert.deepEqual(
    top.get("s-a")?.map((c) => c.ms),
    [5 * SEC, 3 * SEC],
  );
  assert.deepEqual(
    top.get("s-b")?.map((c) => c.sessionId),
    ["s-b"],
  );
});

test("longest first, and a tie on ms goes to the earlier start", () => {
  const spans = [
    span("s-a", T0 + 2 * SEC, 5 * SEC),
    span("s-a", T0 + 3 * SEC, 9 * SEC),
    span("s-a", T0 + 1 * SEC, 5 * SEC),
  ];
  const starts = topCallsBySession(spans).get("s-a")?.map((c) => c.start);
  assert.deepEqual(starts, [T0 + 3 * SEC, T0 + 1 * SEC, T0 + 2 * SEC]);
});

test("at most 10 calls per session by default, and n overrides it", () => {
  const spans: BashSpan[] = [];
  for (let i = 0; i < 12; i++) spans.push(span("s-a", T0 + i * SEC, (i + 1) * SEC));
  spans.push(span("s-b", T0, SEC));
  const top = topCallsBySession(spans);
  const a = top.get("s-a") ?? [];
  assert.equal(a.length, 10);
  assert.equal(a[0]?.ms, 12 * SEC, "longest kept first");
  assert.equal(a[9]?.ms, 3 * SEC, "the two shortest are cut");
  assert.equal(top.get("s-b")?.length, 1);
  assert.equal(topCallsBySession(spans, 3).get("s-a")?.length, 3);
});

test("gap and background spans are excluded", () => {
  const spans = [
    span("s-a", T0, 60 * MINUTE, { gap: true }),
    span("s-a", T0 + 1, 50 * MINUTE, { bg: true }),
    span("s-a", T0 + 2, 2 * SEC),
    span("s-b", T0 + 3, 40 * MINUTE, { gap: true }),
  ];
  const top = topCallsBySession(spans);
  assert.deepEqual(
    top.get("s-a")?.map((c) => c.ms),
    [2 * SEC],
  );
  assert.equal(top.has("s-b"), false, "a session with only gap spans has no entry");
});

test("capped calls are kept with their capped flag", () => {
  const spans = [span("s-a", T0, 600 * SEC, { capped: true }), span("s-a", T0 + 1, SEC)];
  const top = topCallsBySession(spans).get("s-a") ?? [];
  assert.equal(top.length, 2);
  assert.equal(top[0]?.capped, true);
  assert.equal(top[0]?.ms, 600 * SEC);
});

test("the input array is not reordered", () => {
  const spans = [span("s-a", T0, SEC), span("s-a", T0 + 1, 9 * SEC), span("s-b", T0 + 2, 4 * SEC)];
  const before = spans.map((s) => s.start);
  topCallsBySession(spans);
  assert.deepEqual(
    spans.map((s) => s.start),
    before,
  );
});

// ---- LiveIndex.bashTop(), against a temp transcript root ----

function iso(t: number): string {
  return new Date(t).toISOString();
}

function bashUse(id: string, command: string, t: number, sid: string): string {
  return (
    JSON.stringify({
      type: "assistant",
      timestamp: iso(t),
      uuid: `u-${id}`,
      sessionId: sid,
      message: {
        id: `msg-${id}`,
        model: MODEL,
        content: [{ type: "tool_use", id, name: "Bash", input: { command } }],
      },
    }) + "\n"
  );
}

function bashResult(id: string, t: number): string {
  return (
    JSON.stringify({
      type: "user",
      timestamp: iso(t),
      message: { role: "user", content: [{ type: "tool_result", tool_use_id: id, is_error: false, content: "ok" }] },
    }) + "\n"
  );
}

function bashOf(snap: LiveSnapshot): LiveBashStats {
  assert.ok(snap.bash, "snapshot has bash");
  return snap.bash;
}

test("LiveIndex.bashTop returns the session's longest calls, [] for an unknown session, and tracks refreshes", () => {
  const root = mkdtempSync(join(tmpdir(), "sp-bashtop-"));
  const dir = join(root, PROJ);
  mkdirSync(dir, { recursive: true });
  const fileA = join(dir, `${SID}.jsonl`);
  const fileB = join(dir, `${SID2}.jsonl`);
  const idx = new LiveIndex(root);
  try {
    const now = Date.now();
    writeFileSync(fileA, bashUse("t1", "npm run gates", now - MINUTE, SID) + bashResult("t1", now - MINUTE + SEC));
    writeFileSync(fileB, bashUse("u1", "node other.mjs", now - MINUTE, SID2) + bashResult("u1", now - MINUTE + 3 * SEC));
    idx.refreshNow();

    const a = idx.bashTop(SID);
    assert.equal(a.length, 1);
    assert.equal(a[0]?.cmd, "npm run gates");
    assert.equal(a[0]?.ms, SEC);
    assert.equal(idx.bashTop(SID2)[0]?.cmd, "node other.mjs");
    assert.deepEqual(idx.bashTop("dddddddd-0000-0000-0000-000000000004"), []);

    // A longer call in the same session shows up after the next recomputed snapshot.
    appendFileSync(fileA, bashUse("t2", "npm test", now - 30 * SEC, SID) + bashResult("t2", now - 30 * SEC + 5 * SEC));
    const snap = idx.refreshNow();
    const a2 = idx.bashTop(SID);
    assert.deepEqual(
      a2.map((c) => c.cmd),
      ["npm test", "npm run gates"],
    );

    // The snapshot payload carries no per-session top list.
    assert.deepEqual(Object.keys(bashOf(snap)).sort(), ["calls", "groups", "perSession", "slowest", "stalled", "totalMs"]);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});
