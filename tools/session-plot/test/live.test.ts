import { test } from "node:test";
import assert from "node:assert/strict";
import {
  appendFileSync,
  closeSync,
  mkdirSync,
  mkdtempSync,
  openSync,
  rmSync,
  statSync,
  unlinkSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { LiveIndex } from "../src/live";
import { turnCost } from "../src/cost";

const SID = "aaaaaaaa-0000-0000-0000-000000000001";
const PROJ = "proj-a";
const DAY = 24 * 3_600_000;
const MODEL = "claude-opus-5-5";

function usageOf(input: number) {
  return { input_tokens: input, output_tokens: 10, cache_creation_input_tokens: 0, cache_read_input_tokens: 0 };
}

function usageLine(msgId: string, input: number, ts: string = new Date().toISOString()): string {
  return (
    JSON.stringify({
      type: "assistant",
      timestamp: ts,
      uuid: `uuid-${msgId}`,
      message: {
        id: msgId,
        model: MODEL,
        usage: usageOf(input),
      },
    }) + "\n"
  );
}

function userLine(text: string, ts: string = new Date().toISOString()): string {
  return JSON.stringify({ type: "user", timestamp: ts, message: { role: "user", content: text } }) + "\n";
}

function customTitleLine(title: string): string {
  return JSON.stringify({ type: "custom-title", customTitle: title, sessionId: SID }) + "\n";
}

// A temp projects root with one main transcript for SID. The caller removes `root` when done.
function fixture(): { root: string; file: string; dir: string } {
  const root = mkdtempSync(join(tmpdir(), "sp-live-"));
  const dir = join(root, PROJ);
  mkdirSync(dir, { recursive: true });
  return { root, dir, file: join(dir, `${SID}.jsonl`) };
}

function sessionOf(idx: LiveIndex) {
  const snap = idx.refreshNow();
  const s = snap.sessions.find((x) => x.id === SID);
  assert.ok(s, "session should be in the snapshot");
  return s;
}

test("a partial last line is not consumed until it is completed", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    const l1 = usageLine("m1", 100);
    const l2 = usageLine("m2", 200);
    writeFileSync(file, l1 + l2.slice(0, 25));
    assert.equal(sessionOf(idx).mainTurns, 1);

    appendFileSync(file, l2.slice(25));
    assert.equal(sessionOf(idx).mainTurns, 2);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("a duplicate message.id is counted once, with the last usage", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    writeFileSync(file, usageLine("dup", 100) + usageLine("dup", 300));
    const s = sessionOf(idx);
    assert.equal(s.mainTurns, 1);
    assert.equal(s.mainCtx, 300);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("truncation (size smaller than the consumed offset) resets the file", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    writeFileSync(file, usageLine("a", 100) + usageLine("b", 200));
    assert.equal(sessionOf(idx).mainTurns, 2);

    writeFileSync(file, usageLine("c", 50)); // same inode, shorter file
    const s = sessionOf(idx);
    assert.equal(s.mainTurns, 1);
    assert.equal(s.mainCtx, 50);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("rewrite by delete and recreate (new inode) at equal size drops stale messages", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  // Keeps the old inode allocated, so the recreated file gets a different inode number.
  let keep: number | null = null;
  try {
    writeFileSync(file, usageLine("old", 100));
    const before = sessionOf(idx);
    assert.equal(before.mainTurns, 1);
    const oldSize = statSync(file).size;
    const oldIno = statSync(file).ino;

    keep = openSync(file, "r");
    unlinkSync(file);
    writeFileSync(file, usageLine("new", 999)); // same length as the old line
    assert.equal(statSync(file).size, oldSize);
    assert.notEqual(statSync(file).ino, oldIno);

    const s = sessionOf(idx);
    assert.equal(s.mainTurns, 1, "the stale message must be gone");
    assert.equal(s.mainCtx, 999);
  } finally {
    if (keep !== null) closeSync(keep);
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("a later custom-title replaces the earlier one", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    writeFileSync(file, userLine("first prompt") + customTitleLine("First"));
    assert.equal(sessionOf(idx).title, "First");

    appendFileSync(file, customTitleLine("Second"));
    assert.equal(sessionOf(idx).title, "Second");
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("timestamp comes from the parsed line, not from a nested timestamp in tool input", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    const now = new Date().toISOString();
    // The nested "timestamp" appears first in the raw text; the top-level one is recent.
    const line =
      JSON.stringify({
        type: "assistant",
        message: {
          id: "nested",
          model: MODEL,
          content: [{ type: "tool_use", id: "tu", name: "Probe", input: { timestamp: "2001-01-01T00:00:00.000Z" } }],
          usage: usageOf(5),
        },
        timestamp: now,
      }) + "\n";
    writeFileSync(file, line);
    const s = sessionOf(idx);
    assert.equal(s.lastActivity, Date.parse(now));
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("pruning per-message records leaves the all-time turns, peak and subagent cost unchanged", () => {
  const { root, dir, file } = fixture();
  const subDir = join(dir, SID, "subagents");
  mkdirSync(subDir, { recursive: true });
  const subFile = join(subDir, "agent-sub2.jsonl");
  // Older than the 7-day retention window, so the per-message store drops it.
  const oldTs = new Date(Date.now() - 8 * DAY).toISOString();
  writeFileSync(file, usageLine("old-main", 1000, oldTs) + usageLine("new-main", 5000));
  writeFileSync(subFile, usageLine("old-sub", 300, oldTs) + usageLine("new-sub", 700));
  const idx = new LiveIndex(root);
  try {
    const expectedSub = turnCost(MODEL, usageOf(300)).usd + turnCost(MODEL, usageOf(700)).usd;

    const s1 = sessionOf(idx);
    assert.equal(s1.mainTurns, 2);
    assert.equal(s1.mainPeakCtx, 5000);
    assert.equal(s1.activeSubagents.length, 1);
    assert.ok(Math.abs(s1.activeSubagents[0].costUsd - expectedSub) < 1e-12);
    // The windowed store holds only the recent main message; the old one is still in the summary.
    assert.equal((idx as any).files.get(file).msgs.size, 1);

    appendFileSync(file, usageLine("later-main", 3000));
    const s2 = sessionOf(idx);
    assert.equal(s2.mainTurns, 3);
    assert.equal(s2.mainPeakCtx, 5000);
    assert.ok(Math.abs(s2.activeSubagents[0].costUsd - expectedSub) < 1e-12);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("an idle main transcript is kept while a subagent is active, and a poll does not re-read it", () => {
  const { root, dir, file } = fixture();
  const subDir = join(dir, SID, "subagents");
  mkdirSync(subDir, { recursive: true });
  const subFile = join(subDir, "agent-sub3.jsonl");
  const old = new Date(Date.now() - 2 * DAY);
  writeFileSync(file, customTitleLine("Idle main") + usageLine("main1", 4000, old.toISOString()));
  utimesSync(file, old, old);
  writeFileSync(subFile, usageLine("sub1", 700));
  const idx = new LiveIndex(root);
  try {
    const s1 = sessionOf(idx);
    assert.equal(s1.title, "Idle main");
    assert.equal(s1.mainTurns, 1);
    assert.equal(s1.mainCtx, 4000);
    assert.equal(s1.mainModel, MODEL);
    assert.equal(s1.activeSubagents.length, 1);

    const mainState = (idx as any).files.get(file);
    assert.ok(mainState, "the main transcript stays tracked while its session is live");
    const offset = mainState.offset;
    // A poll with nothing new reports no changed sessions and does not re-read the main file.
    assert.deepEqual((idx as any).walk(Date.now() - DAY), []);
    assert.equal(mainState.offset, offset);

    const s2 = sessionOf(idx);
    assert.equal(s2.title, "Idle main");
    assert.equal(s2.mainTurns, 1);
    assert.equal(s2.mainCtx, 4000);
    assert.equal(s2.mainModel, MODEL);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("a session whose files are all older than the 7-day retention window is dropped and not re-added by a poll", () => {
  const { root, file } = fixture();
  writeFileSync(file, usageLine("m1", 100));
  const idx = new LiveIndex(root);
  try {
    assert.equal(idx.sessionCount(), 1);
    const old = new Date(Date.now() - 8 * DAY);
    utimesSync(file, old, old);
    idx.refreshNow();
    assert.equal(idx.sessionCount(), 0);
    assert.equal(idx.fileCount(), 0);

    idx.refreshNow();
    assert.equal(idx.sessionCount(), 0);
    assert.equal(idx.fileCount(), 0);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("deleting a tracked transcript between polls does not throw and forgets it", () => {
  const { root, file } = fixture();
  writeFileSync(file, usageLine("m1", 100));
  const idx = new LiveIndex(root);
  try {
    assert.equal(idx.fileCount(), 1);
    unlinkSync(file);
    const snap = idx.refreshNow();
    assert.equal(idx.fileCount(), 0);
    assert.equal(idx.sessionCount(), 0);
    assert.equal(snap.sessions.length, 0);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("a synthetic <...> placeholder is not the session's latest model or context", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    const later = new Date(Date.now() + 1000).toISOString();
    const synthetic =
      JSON.stringify({
        type: "assistant",
        timestamp: later,
        uuid: "uuid-synth",
        message: { id: "synth", model: "<synthetic>", usage: usageOf(0) },
      }) + "\n";
    writeFileSync(file, usageLine("real", 1234) + synthetic);
    const s = sessionOf(idx);
    assert.equal(s.mainModel, MODEL);
    assert.equal(s.mainCtx, 1234);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("totals.outToday is the output tokens of today's messages, and not less than the last hour's", () => {
  const { root, file } = fixture();
  writeFileSync(file, usageLine("o1", 100) + usageLine("o2", 200));
  const idx = new LiveIndex(root);
  try {
    const snap = idx.refreshNow();
    const s = snap.sessions.find((x) => x.id === SID);
    assert.ok(s, "session should be in the snapshot");
    assert.equal(typeof snap.totals.outToday, "number");
    assert.equal(snap.totals.outToday, s.tokToday.out, "the same messages as the session's today output");
    assert.equal(snap.totals.outToday, 20, "two messages of 10 output tokens each");
    assert.ok(snap.totals.outToday >= snap.totals.outLastHour, "today includes the last hour");
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("a snapshot session carries a branches graph: main trunk and one branch per subagent", () => {
  const { root, dir, file } = fixture();
  const subDir = join(dir, SID, "subagents");
  mkdirSync(subDir, { recursive: true });
  writeFileSync(file, customTitleLine("Branches") + usageLine("main1", 1000));
  writeFileSync(join(subDir, "agent-sub4.jsonl"), usageLine("sub1", 300) + usageLine("sub2", 310));
  writeFileSync(join(subDir, "agent-sub5.jsonl"), usageLine("sub3", 320));
  const idx = new LiveIndex(root);
  try {
    const s = sessionOf(idx);
    assert.equal(s.branches.branches.length, 2, "one branch per subagent with messages");
    assert.equal(s.branches.trunk.length, 1, "the main session is one trunk segment");
    assert.ok(s.branches.agenticMs >= 0);
    assert.ok(s.branches.activeMs >= s.branches.agenticMs, "active time covers agentic time");
    assert.ok(s.branches.branches.every((b) => b.lane !== 0));
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

// One assistant message at time t with an explicit model (10 output tokens, as usageOf).
function lineAt(msgId: string, model: string, t: number): string {
  return (
    JSON.stringify({
      type: "assistant",
      timestamp: new Date(t).toISOString(),
      uuid: `uuid-${msgId}`,
      message: { id: msgId, model, usage: usageOf(0) },
    }) + "\n"
  );
}

test("outBase holds the output tokens and dollars before the outSeries window, main and subagents", () => {
  const { root, dir, file } = fixture();
  const subDir = join(dir, SID, "subagents");
  mkdirSync(subDir, { recursive: true });
  const M = 60_000;
  const B = Math.floor((Date.now() - 3_600_000) / 300_000) * 300_000; // a 5-minute-aligned bucket start
  const latest = B + 10 * M + 1;
  const old = latest - 9 * 3_600_000; // more than 8 h before the latest: outside the buckets
  writeFileSync(
    file,
    lineAt("b-old-main", MODEL, old) + // before the window: in outBase
      lineAt("b-main1", MODEL, B + 10_000) + // bucket B
      lineAt("b-main2", MODEL, latest), // bucket B+10m
  );
  writeFileSync(
    join(subDir, "agent-sub7.jsonl"),
    lineAt("b-old-sub", MODEL, old) + // subagent, before the window: in outBase
      lineAt("b-sub1", MODEL, B + M), // subagent, bucket B
  );
  const idx = new LiveIndex(root);
  try {
    const s = sessionOf(idx);
    const series = s.outSeries ?? [];
    const seriesOut = series.reduce((n, x) => n + x.out, 0);
    const seriesUsd = series.reduce((n, x) => n + x.usd, 0);
    assert.equal(seriesOut, 30, "three in-window messages of 10 output tokens");
    assert.equal(s.outBase?.out, 20, "the two older messages, main and subagent, are the base tokens");
    // Every message has the same usage, so each costs seriesUsd / 3: the base holds two of them.
    assert.ok(s.outBase && s.outBase.usd > 0, "the base carries the older dollars");
    assert.ok(Math.abs(s.outBase.usd - (seriesUsd * 2) / 3) < 1e-12, "base dollars are the two older messages' cost");
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("outSeries sums main and subagent output per 5-minute bucket, skips synthetic models, and drops messages more than 8 h before the latest", () => {
  const { root, dir, file } = fixture();
  const subDir = join(dir, SID, "subagents");
  mkdirSync(subDir, { recursive: true });
  const M = 60_000;
  const B = Math.floor((Date.now() - 3_600_000) / 300_000) * 300_000; // a 5-minute-aligned bucket start
  const latest = B + 10 * M + 1;
  writeFileSync(
    file,
    lineAt("o-main1", MODEL, B + 10_000) + // bucket B
      lineAt("o-main2", MODEL, B + 5 * M + 1) + // bucket B+5m
      lineAt("o-syn", "<synthetic>", B + 5 * M + 10_000) + // bucket B+5m, a synthetic placeholder: skipped
      lineAt("o-main3", MODEL, latest) + // bucket B+10m, the latest message
      lineAt("o-old", MODEL, latest - 9 * 3_600_000), // more than 8 h before the latest: dropped
  );
  writeFileSync(join(subDir, "agent-sub6.jsonl"), lineAt("o-sub1", MODEL, B + M)); // subagent, bucket B
  const idx = new LiveIndex(root);
  try {
    const s = sessionOf(idx);
    const series = s.outSeries ?? [];
    assert.deepEqual(
      series.map((x) => x.t),
      [B, B + 5 * M, B + 10 * M],
      "buckets ascending, each starting on a 5-minute boundary",
    );
    assert.ok(series.every((x) => x.t % (5 * M) === 0), "every bucket start is 5-minute aligned");
    assert.deepEqual(series.map((x) => x.out), [20, 10, 10], "main and subagent share bucket B; the synthetic is not counted");
    assert.ok(series.every((x) => x.usd > 0), "each bucket carries its list-price dollars");
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("outHour has per-minute buckets of the last hour; their sums equal totals.outLastHour and costLastHour, and a message just older than an hour is excluded", () => {
  const { root, dir, file } = fixture();
  const SID2 = "aaaaaaaa-0000-0000-0000-000000000002";
  const subDir = join(dir, SID, "subagents");
  mkdirSync(subDir, { recursive: true });
  const M = 60_000;
  const now = Date.now();
  writeFileSync(
    file,
    lineAt("h-main1", MODEL, now - 30 * M) + // in the hour
      lineAt("h-main2", MODEL, now - 5 * M + 1_000) + // in the hour
      lineAt("h-old", MODEL, now - 3_600_000 - 30_000), // half a minute more than an hour ago: excluded
  );
  writeFileSync(join(subDir, "agent-sub8.jsonl"), lineAt("h-sub1", MODEL, now - 59 * M)); // subagent, in the hour
  writeFileSync(join(dir, `${SID2}.jsonl`), lineAt("h-two1", MODEL, now - 2 * M)); // a second session, in the hour
  const idx = new LiveIndex(root);
  try {
    const snap = idx.refreshNow();
    assert.equal(snap.totals.outLastHour, 40, "four in-hour messages of 10 output tokens; the older one is excluded");
    let sumOut = 0;
    let sumUsd = 0;
    for (const s of snap.sessions) {
      const hour = s.outHour ?? [];
      assert.equal(
        hour.reduce((n, b) => n + b.out, 0),
        s.tokLastHour.out,
        `session ${s.id}: outHour out equals its last-hour output tokens`,
      );
      assert.ok(Math.abs(hour.reduce((n, b) => n + b.usd, 0) - s.costLastHour) < 1e-12, `session ${s.id}: outHour usd equals costLastHour`);
      assert.ok(hour.every((b) => b.t % M === 0 && b.out > 0 && b.usd > 0), "each bucket starts on a minute and has data");
      assert.ok(hour.every((b, i) => i === 0 || b.t > hour[i - 1].t), "buckets are ascending with no duplicates");
      assert.ok(hour.every((b) => b.t >= Math.floor((snap.now - 3_600_000) / M) * M), "no bucket starts before the hour");
      for (const b of hour) {
        sumOut += b.out;
        sumUsd += b.usd;
      }
    }
    assert.equal(sumOut, snap.totals.outLastHour, "the sum over all sessions' outHour equals totals.outLastHour");
    assert.ok(Math.abs(sumUsd - snap.totals.costLastHour) < 1e-12, "the sum over all sessions' outHour usd equals totals.costLastHour");
    const sess = snap.sessions.find((x) => x.id === SID);
    assert.equal(sess?.outHour?.length, 3, "the main session has three minutes with in-hour messages (30, 5 and 59 minutes ago)");
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});
