import { test } from "node:test";
import assert from "node:assert/strict";
import { aggregate, extractBashSpans, UNATTRIBUTED } from "../src/bashstats";

const T0 = Date.parse("2026-11-30T10:00:00.000Z");
const SEC = 1000;
const META = { sessionId: "sess-demo", agentId: null };

const at = (t: number) => new Date(t).toISOString();

function call(id: string, command: string, t: number, input: Record<string, unknown> = {}) {
  return {
    type: "assistant",
    timestamp: at(t),
    message: { content: [{ type: "tool_use", name: "Bash", id, input: { command, ...input } }] },
  };
}

function result(id: string, t: number, text = "", isError = false) {
  return {
    type: "user",
    timestamp: at(t),
    message: { content: [{ type: "tool_result", tool_use_id: id, is_error: isError, content: text }] },
  };
}

// The shape seen in real transcripts: a for loop whose body is a timed read from /dev/zero (a sleep),
// guarded by a pgrep or grep check on a log the poll names.
const SLEEP_POLL =
  "cd /srv/demo/work && for i in $(seq 1 20); do if pgrep -f \"build-tool.ts out --write\" >/dev/null; then timeout 10 bash -c 'read -t 9 x < /dev/zero' 2>/dev/null; else break; fi; done; pgrep -f \"build-tool.ts out --write\" >/dev/null && echo RUNNING || echo DONE; tail -5 /srv/demo/work/build.log";

test("a for loop that polls with a timed read from /dev/zero is a wait, charged to the launch it names", () => {
  const lines = [
    call("bg", "npx tsx tools/build-tool.ts out --write > /srv/demo/work/build.log 2>&1 &", T0),
    result("bg", T0 + SEC),
    call("w", SLEEP_POLL, T0 + 2 * SEC),
    result("w", T0 + 120 * SEC),
  ];
  const spans = extractBashSpans(lines, META);
  const wait = spans.find((s) => s.cmd.startsWith("cd /srv/demo/work && for"));
  assert.equal(wait?.kind, "wait");
  assert.equal(wait?.waitsOn, "tsx build-tool.ts");
  const g = aggregate(spans).find((x) => x.key === "tsx build-tool.ts");
  assert.ok(g);
  assert.equal(g.waitMs, 118 * SEC);
});

test("the same poll with no launch it can be tied to is an unattributed wait, never a run", () => {
  const spans = extractBashSpans(
    [
      call(
        "w",
        "for i in $(seq 1 10); do timeout 10 bash -c 'read -t 9 x < /dev/zero' 2>/dev/null; grep -q DONE /srv/demo/other/status.log && break; done",
        T0,
      ),
      result("w", T0 + 90 * SEC),
    ],
    META,
  );
  assert.equal(spans[0]?.kind, "wait");
  assert.equal(spans[0]?.waitsOn, null);
  const groups = aggregate(spans);
  assert.equal(groups.find((x) => x.key === UNATTRIBUTED)?.waitMs, 90 * SEC);
  assert.equal(groups.find((x) => x.key.startsWith("loop: read -t")), undefined);
});

test("a while-read loop over a file is a run: read -r is input, not a sleep", () => {
  const spans = extractBashSpans(
    [
      call(
        "r",
        "while read -r line; do printf '%s\\n' \"$line\"; done < /srv/demo/input.txt",
        T0,
      ),
      result("r", T0 + 4 * SEC),
    ],
    META,
  );
  assert.equal(spans[0]?.kind, "run");
});

test("a timed read from a fifo or a file is not a sleep: the loop stays a run", () => {
  const spans = extractBashSpans(
    [
      call(
        "f",
        "for i in $(seq 1 5); do read -t 3 line < /srv/demo/feed.fifo; grep -q stop /srv/demo/feed.log && break; done",
        T0,
      ),
      result("f", T0 + 15 * SEC),
    ],
    META,
  );
  assert.equal(spans[0]?.kind, "run");
});

test("a /dev/zero sleep loop whose body runs a script is a run, not a wait", () => {
  const spans = extractBashSpans(
    [
      call(
        "s",
        "for i in $(seq 1 5); do timeout 10 bash -c 'read -t 9 x < /dev/zero' 2>/dev/null; node /srv/demo/tools/check.mjs; done",
        T0,
      ),
      result("s", T0 + 60 * SEC),
    ],
    META,
  );
  assert.equal(spans[0]?.kind, "run");
});

test("a bare timed read from /dev/zero is a sleep, so it is a wait like sleep N", () => {
  const spans = extractBashSpans(
    [call("z", "timeout 10 bash -c 'read -t 9 x < /dev/zero' 2>/dev/null", T0), result("z", T0 + 9 * SEC)],
    META,
  );
  assert.equal(spans[0]?.kind, "wait");
  assert.equal(spans[0]?.waitsOn, null);
});

test("an until loop in bash -c with read -t 5 -r _ from /dev/zero, then report lines, is a wait", () => {
  const spans = extractBashSpans(
    [
      call(
        "u",
        "timeout 500 bash -c 'until grep -q \"^EXIT\" /srv/demo/run/run2.txt; do read -t 5 -r _ < /dev/zero 2>/dev/null || true; done'; grep -n \"^EXIT\" /srv/demo/run/run2.txt | tr '\\n' ' '; uptime",
        T0,
      ),
      result("u", T0 + 40 * SEC),
    ],
    META,
  );
  assert.equal(spans[0]?.kind, "wait");
});

test("a read -t from /dev/zero followed by an input-processing command is still a run", () => {
  const spans = extractBashSpans(
    [
      call(
        "p",
        "for i in $(seq 1 3); do read -t 2 -r _ < /dev/zero; node /srv/demo/tools/ingest.mjs /srv/demo/in.json; done",
        T0,
      ),
      result("p", T0 + 30 * SEC),
    ],
    META,
  );
  assert.equal(spans[0]?.kind, "run");
});
