import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { isValidSessionId, readSessionTasks } from "../src/livetasks";

function fixture(): { root: string; dir: string; cleanup: () => void } {
  const root = mkdtempSync(path.join(os.tmpdir(), "livetasks-"));
  const dir = path.join(root, "sess-1");
  mkdirSync(dir);
  return { root, dir, cleanup: () => rmSync(root, { recursive: true, force: true }) };
}

function task(id: string, extra: Record<string, unknown> = {}): string {
  return JSON.stringify({ id, subject: `task ${id}`, status: "pending", blocks: [], blockedBy: [], metadata: {}, ...extra });
}

test("isValidSessionId accepts ids of the allowed shape only", () => {
  assert.equal(isValidSessionId("3fa9ba96-34da-43c2-85f3-8266e467af88"), true);
  assert.equal(isValidSessionId("abc_DEF-1"), true);
  assert.equal(isValidSessionId("../x"), false);
  assert.equal(isValidSessionId(""), false);
  assert.equal(isValidSessionId("a".repeat(81)), false);
  assert.equal(isValidSessionId("a/b"), false);
});

test("invalid session id is rejected with null", () => {
  const f = fixture();
  try {
    assert.equal(readSessionTasks("../x", f.root), null);
  } finally {
    f.cleanup();
  }
});

test("missing session directory gives an empty list", () => {
  const f = fixture();
  try {
    assert.deepEqual(readSessionTasks("no-such-session", f.root), []);
  } finally {
    f.cleanup();
  }
});

test("tasks sort by numeric id descending, non-numeric ids last", () => {
  const f = fixture();
  try {
    writeFileSync(path.join(f.dir, "2.json"), task("2"));
    writeFileSync(path.join(f.dir, "10.json"), task("10"));
    writeFileSync(path.join(f.dir, "9.json"), task("9"));
    writeFileSync(path.join(f.dir, "x.json"), task("alpha"));
    const ids = readSessionTasks("sess-1", f.root)?.map((t) => t.id);
    assert.deepEqual(ids, ["10", "9", "2", "alpha"]);
  } finally {
    f.cleanup();
  }
});

test("dotfiles, lock and highwatermark files are skipped", () => {
  const f = fixture();
  try {
    writeFileSync(path.join(f.dir, "1.json"), task("1"));
    writeFileSync(path.join(f.dir, ".2.json"), task("2"));
    writeFileSync(path.join(f.dir, ".lock"), "");
    writeFileSync(path.join(f.dir, ".highwatermark"), "5");
    const ids = readSessionTasks("sess-1", f.root)?.map((t) => t.id);
    assert.deepEqual(ids, ["1"]);
  } finally {
    f.cleanup();
  }
});

test("bad JSON and entries without a string id or subject are skipped", () => {
  const f = fixture();
  try {
    writeFileSync(path.join(f.dir, "1.json"), task("1"));
    writeFileSync(path.join(f.dir, "2.json"), "{ not json");
    writeFileSync(path.join(f.dir, "3.json"), JSON.stringify({ id: 3, subject: "numeric id" }));
    writeFileSync(path.join(f.dir, "4.json"), JSON.stringify({ id: "4" }));
    const ids = readSessionTasks("sess-1", f.root)?.map((t) => t.id);
    assert.deepEqual(ids, ["1"]);
  } finally {
    f.cleanup();
  }
});

test("optional fields default and non-string owner is ignored", () => {
  const f = fixture();
  try {
    writeFileSync(
      path.join(f.dir, "5.json"),
      JSON.stringify({ id: "5", subject: "s", status: "in_progress", owner: 7, blockedBy: ["1", 2], description: "d" }),
    );
    const [t] = readSessionTasks("sess-1", f.root) ?? [];
    assert.equal(t.status, "in_progress");
    assert.equal(t.owner, undefined);
    assert.deepEqual(t.blockedBy, ["1"]);
    assert.equal(t.description, "d");
    assert.equal(typeof t.updatedMs, "number");
  } finally {
    f.cleanup();
  }
});
