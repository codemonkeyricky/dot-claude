import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { isValidSessionId, readGateClaims, readSessionTasks } from "../src/livetasks";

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

// Gate state lives in its own temp root; a session's gate file is <gateRoot>/<session>.json.
function gateFixture(): { gateRoot: string; cleanup: () => void } {
  const gateRoot = mkdtempSync(path.join(os.tmpdir(), "livegate-"));
  return { gateRoot, cleanup: () => rmSync(gateRoot, { recursive: true, force: true }) };
}

function writeGate(gateRoot: string, value: unknown, session = "sess-1"): void {
  writeFileSync(path.join(gateRoot, `${session}.json`), typeof value === "string" ? value : JSON.stringify(value));
}

test("gate promotes a pending task to in_progress and leaves other pending tasks alone", () => {
  const f = fixture();
  const g = gateFixture();
  try {
    writeFileSync(path.join(f.dir, "1.json"), task("1"));
    writeFileSync(path.join(f.dir, "2.json"), task("2"));
    writeGate(g.gateRoot, { "1": { status: "in_progress" }, "2": { status: "pending" } });
    const got = readSessionTasks("sess-1", f.root, g.gateRoot)?.map((t) => [t.id, t.status]);
    assert.deepEqual(got, [
      ["2", "pending"],
      ["1", "in_progress"],
    ]);
  } finally {
    f.cleanup();
    g.cleanup();
  }
});

test("gate never downgrades a completed or in_progress task", () => {
  const f = fixture();
  const g = gateFixture();
  try {
    writeFileSync(path.join(f.dir, "1.json"), task("1", { status: "completed" }));
    writeFileSync(path.join(f.dir, "2.json"), task("2", { status: "in_progress" }));
    writeFileSync(path.join(f.dir, "3.json"), task("3", { status: "pending" }));
    writeGate(g.gateRoot, {
      "1": { status: "in_progress" },
      "2": { status: "pending" },
      "3": { status: "completed" },
    });
    const got = readSessionTasks("sess-1", f.root, g.gateRoot)?.map((t) => [t.id, t.status]);
    assert.deepEqual(got, [
      ["3", "pending"],
      ["2", "in_progress"],
      ["1", "completed"],
    ]);
  } finally {
    f.cleanup();
    g.cleanup();
  }
});

test("gate keys starting with an underscore are skipped", () => {
  const g = gateFixture();
  try {
    writeGate(g.gateRoot, { _agents: { status: "in_progress" }, _diagnoses: { status: "in_progress" } });
    assert.deepEqual(readSessionTasks("sess-1", path.join(g.gateRoot, "no-tasks"), g.gateRoot), []);
    assert.deepEqual(readGateClaims("sess-1", g.gateRoot).claims.size, 0);
  } finally {
    g.cleanup();
  }
});

test("a malformed gate file gives the same output as no gate file", () => {
  const f = fixture();
  const g = gateFixture();
  try {
    writeFileSync(path.join(f.dir, "1.json"), task("1"));
    const none = readSessionTasks("sess-1", f.root, g.gateRoot);
    for (const bad of ["{ not json", "[1, 2]", "null", "42"]) {
      writeGate(g.gateRoot, bad);
      assert.deepEqual(readSessionTasks("sess-1", f.root, g.gateRoot), none);
    }
  } finally {
    f.cleanup();
    g.cleanup();
  }
});

test("gate-only claims are listed alongside a task dir, and without one", () => {
  const f = fixture();
  const g = gateFixture();
  try {
    writeFileSync(path.join(f.dir, "1.json"), task("1"));
    writeGate(g.gateRoot, {
      "7": { status: "in_progress", subject: "gate seven", owner: "qorvax-tel" },
      "1": { status: "in_progress" },
      "8": { status: "completed", subject: "done elsewhere" },
    });
    const got = readSessionTasks("sess-1", f.root, g.gateRoot);
    assert.deepEqual(
      got?.map((t) => [t.id, t.subject, t.status]),
      [
        ["7", "gate seven", "in_progress"],
        ["1", "task 1", "in_progress"],
      ],
    );
    assert.equal(got?.[0].owner, "qorvax-tel");

    writeGate(g.gateRoot, { "5": { status: "in_progress" } }, "sess-2");
    const bare = readSessionTasks("sess-2", f.root, g.gateRoot);
    assert.deepEqual(bare, [{ id: "5", subject: "#5", status: "in_progress", blockedBy: [], updatedMs: bare?.[0].updatedMs }]);
    assert.equal(typeof bare?.[0].updatedMs, "number");
  } finally {
    f.cleanup();
    g.cleanup();
  }
});

test("gate dispatched_at in seconds becomes updatedMs in milliseconds", () => {
  const g = gateFixture();
  try {
    writeGate(g.gateRoot, { "3": { status: "in_progress", dispatched_at: 1796167828.52 } });
    const [t] = readSessionTasks("sess-1", path.join(g.gateRoot, "no-tasks"), g.gateRoot) ?? [];
    assert.equal(t.updatedMs, 1796167828520);
  } finally {
    g.cleanup();
  }
});

test("gate-only claim without dispatched_at uses the gate file mtime", () => {
  const g = gateFixture();
  try {
    writeGate(g.gateRoot, { "3": { status: "in_progress" } });
    const [t] = readSessionTasks("sess-1", path.join(g.gateRoot, "no-tasks"), g.gateRoot) ?? [];
    assert.equal(t.updatedMs, Math.round(statSync(path.join(g.gateRoot, "sess-1.json")).mtimeMs));
  } finally {
    g.cleanup();
  }
});

test("null gate owner and missing or mixed blockedBy are handled", () => {
  const g = gateFixture();
  try {
    writeGate(g.gateRoot, {
      "4": { status: "in_progress", owner: null },
      "6": { status: "in_progress", owner: "qorvax-tel", blockedBy: ["1", 2] },
    });
    const got = readSessionTasks("sess-1", path.join(g.gateRoot, "no-tasks"), g.gateRoot);
    assert.deepEqual(
      got?.map((t) => [t.id, t.owner, t.blockedBy]),
      [
        ["6", "qorvax-tel", ["1"]],
        ["4", undefined, []],
      ],
    );
  } finally {
    g.cleanup();
  }
});

test("a claim with finished_at is still promoted to in_progress", () => {
  const f = fixture();
  const g = gateFixture();
  try {
    writeFileSync(path.join(f.dir, "1.json"), task("1"));
    writeGate(g.gateRoot, { "1": { status: "in_progress", dispatched_at: 1796167828.52, finished_at: 1796168000.1 } });
    const [t] = readSessionTasks("sess-1", f.root, g.gateRoot) ?? [];
    assert.equal(t.status, "in_progress");
  } finally {
    f.cleanup();
    g.cleanup();
  }
});

test("gate owner fills a missing task owner only", () => {
  const f = fixture();
  const g = gateFixture();
  try {
    writeFileSync(path.join(f.dir, "1.json"), task("1", { status: "in_progress" }));
    writeFileSync(path.join(f.dir, "2.json"), task("2", { status: "in_progress", owner: "zyrene-vosk" }));
    writeGate(g.gateRoot, {
      "1": { status: "in_progress", owner: "qorvax-tel" },
      "2": { status: "in_progress", owner: "qorvax-tel" },
    });
    const got = readSessionTasks("sess-1", f.root, g.gateRoot)?.map((t) => [t.id, t.owner]);
    assert.deepEqual(got, [
      ["2", "zyrene-vosk"],
      ["1", "qorvax-tel"],
    ]);
  } finally {
    f.cleanup();
    g.cleanup();
  }
});
