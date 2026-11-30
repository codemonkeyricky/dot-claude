import { test } from "node:test";
import assert from "node:assert/strict";
import { appendFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { LiveIndex } from "../src/live";
import type { LiveBashStats, LiveSnapshot } from "../src/types";

// Made-up ids, paths and commands only.
const SID = "bbbbbbbb-0000-0000-0000-000000000002";
const AGENT = "a1b2c3d4e5f60718";
const PROJ = "proj-b";
const MODEL = "claude-opus-5-5";
const MINUTE = 60_000;
const HOUR = 60 * MINUTE;

function iso(t: number): string {
  return new Date(t).toISOString();
}

// A Bash tool_use line (assistant) and its tool_result line (user), compact JSON like transcripts.
function bashUse(id: string, command: string, t: number): string {
  return (
    JSON.stringify({
      type: "assistant",
      timestamp: iso(t),
      uuid: `u-${id}`,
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

// A temp projects root with a main transcript for SID. The caller removes `root` when done.
function fixture(): { root: string; dir: string; file: string } {
  const root = mkdtempSync(join(tmpdir(), "sp-livebash-"));
  const dir = join(root, PROJ);
  mkdirSync(dir, { recursive: true });
  return { root, dir, file: join(dir, `${SID}.jsonl`) };
}

// The snapshot's bash section; the field is optional in the type, always set by compute().
function bashOf(snap: LiveSnapshot): LiveBashStats {
  assert.ok(snap.bash, "snapshot has bash");
  return snap.bash;
}

test("a Bash call and its result in two incremental reads pair into one span", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    const now = Date.now();
    writeFileSync(file, bashUse("t1", "npm run gates", now - MINUTE));
    let snap = idx.refreshNow();
    assert.equal(bashOf(snap).calls, 0, "no span until the result is read");

    appendFileSync(file, bashResult("t1", now - MINUTE + 1000));
    snap = idx.refreshNow();
    assert.equal(bashOf(snap).calls, 1);
    assert.equal(bashOf(snap).groups[0]?.key, "npm run gates");
    assert.equal(bashOf(snap).groups[0]?.count, 1);
    assert.equal(bashOf(snap).groups[0]?.totalMs, 1000);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("a subagent file's spans are attributed to the parent session with agentId set", () => {
  const { root, dir, file } = fixture();
  const subDir = join(dir, SID, "subagents");
  mkdirSync(subDir, { recursive: true });
  // walk() finds sessions through their main transcript, so an (empty) main file sits beside the subagents.
  writeFileSync(file, "");
  const idx = new LiveIndex(root);
  try {
    const now = Date.now();
    writeFileSync(
      join(subDir, `agent-${AGENT}.jsonl`),
      bashUse("s1", "node build.mjs", now - 30_000) + bashResult("s1", now - 20_000),
    );
    const bash = bashOf(idx.refreshNow());
    assert.equal(bash.calls, 1);
    const call = bash.slowest[0];
    assert.ok(call, "the subagent call is listed");
    assert.equal(call.sessionId, SID);
    assert.equal(call.agentId, AGENT);
    assert.equal(call.key, "node build.mjs");
    assert.equal(bash.perSession[SID]?.calls, 1);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("spans older than 24 h are pruned from the snapshot", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    const now = Date.now();
    writeFileSync(
      file,
      bashUse("old", "npm test", now - 25 * HOUR) +
        bashResult("old", now - 25 * HOUR + 1000) +
        bashUse("new", "npm run lint", now - MINUTE) +
        bashResult("new", now - MINUTE + 1000),
    );
    const snap = idx.refreshNow();
    assert.equal(bashOf(snap).calls, 1, "only the span inside the last 24 h remains");
    assert.equal(bashOf(snap).groups.length, 1);
    assert.equal(bashOf(snap).groups[0]?.key, "npm run lint");
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("truncation or rewrite of a transcript does not double count Bash spans", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    const now = Date.now();
    const long =
      bashUse("r1", "npm test", now - 2 * MINUTE) +
      bashResult("r1", now - 2 * MINUTE + 1000) +
      bashUse("r2", "npm run gates -- a-longer-argument-so-this-file-is-bigger", now - MINUTE);
    writeFileSync(file, long);
    let snap = idx.refreshNow();
    assert.equal(bashOf(snap).calls, 1);

    // Shorter rewrite with the same first call: its span must be counted once, not twice.
    writeFileSync(file, bashUse("r1", "npm test", now - 2 * MINUTE) + bashResult("r1", now - 2 * MINUTE + 1000));
    snap = idx.refreshNow();
    assert.equal(bashOf(snap).calls, 1);
    assert.equal(bashOf(snap).groups[0]?.count, 1);

    // The pending call r2 was dropped with the old content, so its result pairs with nothing.
    appendFileSync(file, bashResult("r2", now - 30_000));
    snap = idx.refreshNow();
    assert.equal(bashOf(snap).calls, 1);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("the snapshot carries bash.groups and bash.perSession for the session", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    const now = Date.now();
    writeFileSync(file, bashUse("g1", "npm run gates", now - MINUTE) + bashResult("g1", now));
    const snap = idx.refreshNow();
    assert.equal(bashOf(snap).groups[0]?.key, "npm run gates");
    assert.equal(bashOf(snap).totalMs, MINUTE);
    const per = bashOf(snap).perSession[SID];
    assert.ok(per, "perSession has the session");
    assert.equal(per.calls, 1);
    assert.equal(per.bashMs, MINUTE);
    // The session's own extent is its one minute of activity, so it is 100% busy in Bash.
    assert.equal(per.busyPct, 100);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("a group's example carries the cwd and the subagent transcript path of its slowest call", () => {
  const { root, dir, file } = fixture();
  const subDir = join(dir, SID, "subagents");
  mkdirSync(subDir, { recursive: true });
  // walk() finds sessions through their main transcript, so an (empty) main file sits beside the subagents.
  writeFileSync(file, "");
  const subFile = join(subDir, `agent-${AGENT}.jsonl`);
  const idx = new LiveIndex(root);
  try {
    const now = Date.now();
    // The tool_use line carries the top-level cwd field, as transcript lines do.
    const use =
      JSON.stringify({
        type: "assistant",
        timestamp: iso(now - 30_000),
        cwd: "/home/example/work/app",
        uuid: "u-s2",
        message: { id: "msg-s2", model: MODEL, content: [{ type: "tool_use", id: "s2", name: "Bash", input: { command: "node build.mjs" } }] },
      }) + "\n";
    writeFileSync(subFile, use + bashResult("s2", now - 20_000));
    const ex = bashOf(idx.refreshNow()).groups[0]?.example;
    assert.ok(ex, "the group has an example");
    assert.equal(ex.cwd, "/home/example/work/app");
    assert.equal(ex.transcript, subFile);
    assert.equal(ex.sessionId, SID);
    assert.equal(ex.agentId, AGENT);
    assert.equal(ex.kind, "run");
    assert.equal(ex.cmd, "node build.mjs");
    assert.equal(ex.cmdTruncated, false);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("a group's example keeps up to 2000 characters of its command and marks a longer one as truncated", () => {
  const { root, file } = fixture();
  const idx = new LiveIndex(root);
  try {
    const now = Date.now();
    const long = "echo " + "y".repeat(2500);
    writeFileSync(file, bashUse("l1", long, now - MINUTE) + bashResult("l1", now - MINUTE + 1000));
    const ex = bashOf(idx.refreshNow()).groups[0]?.example;
    assert.ok(ex, "the group has an example");
    assert.equal(ex.cmd.length, 2000);
    assert.equal(ex.cmd, long.slice(0, 2000));
    assert.equal(ex.cmdTruncated, true);
    // The 500-char sample is unchanged.
    assert.equal(bashOf(idx.refreshNow()).groups[0]?.sample.length, 500);
  } finally {
    idx.close();
    rmSync(root, { recursive: true, force: true });
  }
});
