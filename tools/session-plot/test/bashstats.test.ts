import { test } from "node:test";
import assert from "node:assert/strict";
import {
  aggregate,
  buildLiveBashStats,
  busyShare,
  createBashPairer,
  extractBashSpans,
  normalizeKey,
  type BashSpan,
} from "../src/bashstats";

const T0 = Date.parse("2026-11-30T10:00:00.000Z");
const MIN = 60_000;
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

function span(start: number, ms: number, over: Partial<BashSpan> = {}): BashSpan {
  return {
    sessionId: "sess-demo",
    agentId: null,
    sub: false,
    start,
    end: start + ms,
    ms,
    cmd: "x",
    cmdFull: "x",
    cmdTruncated: false,
    cwd: null,
    transcript: null,
    key: "x",
    isError: false,
    bg: false,
    gap: false,
    capped: false,
    kind: "run",
    waitsOn: null,
    ...over,
  };
}

// ---- normalizeKey ----

test("cd prefix and timeout wrapper are removed: npm run gates", () => {
  assert.equal(normalizeKey("cd /x && timeout 900 npm run gates -- d"), "npm run gates");
});

test("a for loop is classified by its body with a loop prefix", () => {
  assert.equal(normalizeKey("for i in 1 2; do node a/b.mjs; done"), "loop: node b.mjs");
});

test("export VAR=val && npx keeps the tool name", () => {
  assert.equal(normalizeKey("export PW_PATH=1 && npx playwright test"), "npx playwright");
});

test("npm flags before run are skipped; npm test stays npm test", () => {
  assert.equal(normalizeKey("npm -s run gates"), "npm run gates");
  assert.equal(normalizeKey("npm test"), "npm test");
  assert.equal(normalizeKey("npm run lint -s"), "npm run lint");
});

test("bash -lc and sh -c are unwrapped", () => {
  assert.equal(normalizeKey('bash -lc "cd /srv/demo && npm test"'), "npm test");
  assert.equal(normalizeKey("sh -c 'npx tsx path/f.ts'"), "tsx f.ts");
});

test("runner paths reduce to the basename, python -m keeps the module", () => {
  assert.equal(normalizeKey("python3 tools/sync/run.py --all"), "python3 run.py");
  assert.equal(normalizeKey("python3 -m pytest -q"), "python3 -m pytest");
  assert.equal(normalizeKey("node --test test/x.test.ts"), "node x.test.ts");
});

test("a $TSX variable that names a runner is read as tsx, and the basename is kept", () => {
  assert.equal(normalizeKey("$TSX path/f.mts"), "tsx f.mts");
  assert.equal(normalizeKey("$SOMETHING path/f.mts"), "$SOMETHING path/f.mts");
});

test("several script segments are joined with ' + ' (distinct, max 3)", () => {
  assert.equal(normalizeKey("npm run build && npm run lint && npm run test:unit && npm run e2e"), "npm run build + npm run lint + npm run test:unit");
});

test("a plain tail or cat falls back to its first two words", () => {
  assert.equal(normalizeKey("tail -n 5 /srv/demo/app.log"), "tail -n");
  assert.equal(normalizeKey("cat /srv/demo/notes.txt"), "cat /srv/demo/notes.txt");
});

test("normalizeKey never throws on odd input", () => {
  for (const s of ["", '"', "$(", "for", "\u0000", "bash -c", "timeout", "&&;|", "'unterminated"]) {
    assert.equal(typeof normalizeKey(s), "string");
  }
  assert.equal(typeof normalizeKey(undefined as unknown as string), "string");
});

test("commands are classified in full, but the span cmd is cut to 500 chars", () => {
  const long = `npm run gates ${"-x ".repeat(400)}`;
  const spans = extractBashSpans([call("L", long, T0), result("L", T0 + SEC)], META);
  assert.equal(spans.length, 1);
  assert.equal(spans[0]?.key, "npm run gates");
  assert.equal(spans[0]?.cmd.length, 500);
});

// ---- capped ----

test("timeout 180 node x.mjs lasting 180.4 s with a 600000 ms tool timeout is capped", () => {
  const spans = extractBashSpans(
    [call("c", "timeout 180 node x.mjs", T0, { timeout: 600_000 }), result("c", T0 + 180_400)],
    META,
  );
  assert.equal(spans.length, 1);
  assert.equal(spans[0]?.capped, true);
  assert.equal(spans[0]?.gap, false);
  assert.equal(spans[0]?.key, "node x.mjs");
});

test("a short run is not capped", () => {
  const spans = extractBashSpans([call("c", "node x.mjs", T0), result("c", T0 + 5 * SEC)], META);
  assert.equal(spans[0]?.capped, false);
});

test("a run at the default 120 s tool timeout is capped; result text 'exit code 124' caps it too", () => {
  const a = extractBashSpans([call("a", "node x.mjs", T0), result("a", T0 + 118 * SEC)], META);
  assert.equal(a[0]?.capped, true);
  const b = extractBashSpans([call("b", "node x.mjs", T0), result("b", T0 + 2 * SEC, "Exit code 124")], META);
  assert.equal(b[0]?.capped, true);
});

// ---- wait attribution ----

test("sleep and tail after a background launch are a wait charged to the launch's group", () => {
  const lines = [
    call("bg", "npm run gates > /tmp/log 2>&1 &", T0),
    result("bg", T0 + SEC),
    call("w", "sleep 170; tail -n 5 /tmp/log", T0 + 2 * SEC),
    result("w", T0 + 172 * SEC),
  ];
  const spans = extractBashSpans(lines, META);
  const wait = spans.find((s) => s.cmd.startsWith("sleep"));
  assert.equal(wait?.kind, "wait");
  assert.equal(wait?.waitsOn, "npm run gates");
  const groups = aggregate(spans);
  const g = groups.find((x) => x.key === "npm run gates");
  assert.ok(g);
  assert.equal(g.waitMs, 170 * SEC);
  assert.equal(g.count, 1); // the launch itself; the wait is not counted as a run
  assert.equal(g.runMs, SEC);
  assert.equal(g.totalMs, 171 * SEC);
});

test("a background run_in_background launch is also the wait target when the log path matches", () => {
  const lines = [
    call("a", "npm run build > /tmp/build.log 2>&1", T0, { run_in_background: true }),
    result("a", T0 + SEC),
    call("b", "npm run lint > /tmp/lint.log 2>&1 &", T0 + 2 * SEC),
    result("b", T0 + 3 * SEC),
    call("w", "tail -f /tmp/build.log", T0 + 4 * SEC),
    result("w", T0 + 14 * SEC),
  ];
  const spans = extractBashSpans(lines, META);
  const wait = spans.find((s) => s.cmd.startsWith("tail -f"));
  assert.equal(wait?.kind, "wait");
  assert.equal(wait?.waitsOn, "npm run build");
});

test("a wait with no background launch is charged to the unattributed group", () => {
  const spans = extractBashSpans(
    [call("w", "while [ -f /srv/demo/done.flag ]; do sleep 2; done", T0), result("w", T0 + 30 * SEC)],
    META,
  );
  assert.equal(spans[0]?.kind, "wait");
  assert.equal(spans[0]?.waitsOn, null);
  const g = aggregate(spans).find((x) => x.key === "(wait, unattributed)");
  assert.ok(g);
  assert.equal(g.waitMs, 30 * SEC);
});

test("a tail with no waiting construct is a run, not a wait", () => {
  const spans = extractBashSpans([call("t", "tail -n 5 /srv/demo/app.log", T0), result("t", T0 + SEC)], META);
  assert.equal(spans[0]?.kind, "run");
});

test("2>&1 and && are not background launches", () => {
  const lines = [
    call("b", "npm run build 2>&1 && npm run lint", T0),
    result("b", T0 + SEC),
    call("w", "sleep 5", T0 + 2 * SEC),
    result("w", T0 + 7 * SEC),
  ];
  const spans = extractBashSpans(lines, META);
  assert.equal(spans.find((s) => s.cmd.startsWith("sleep"))?.waitsOn, null);
});

// ---- poll loops, setup segments, heredocs (made-up paths) ----

test("a grep -q poll loop with break is a wait charged to the script its launch named", () => {
  const lines = [
    call("bg", "npx tsx tools/job-check.ts > /srv/demo/check.log 2>&1 &", T0),
    result("bg", T0 + SEC),
    call(
      "w",
      'for i in $(seq 1 20); do grep -q "^done" /srv/demo/check.log 2>/dev/null && break; sleep 5; done; tail -n 3 /srv/demo/check.log',
      T0 + 2 * SEC,
    ),
    result("w", T0 + 60 * SEC),
  ];
  const spans = extractBashSpans(lines, META);
  const wait = spans.find((s) => s.cmd.startsWith("for i"));
  assert.equal(wait?.kind, "wait");
  assert.equal(wait?.waitsOn, "tsx job-check.ts");
});

test("a pgrep poll is charged to the launch whose file it names; an unrelated poll stays unattributed", () => {
  const lines = [
    call("bg", "npx tsx tools/sync-check.ts &", T0),
    result("bg", T0 + SEC),
    call("w", 'while pgrep -f "tools/sync-check.ts" >/dev/null; do sleep 5; done; echo done', T0 + 2 * SEC),
    result("w", T0 + 40 * SEC),
    call("u", 'while pgrep -f "tools/other-thing.ts" >/dev/null; do sleep 5; done', T0 + 41 * SEC),
    result("u", T0 + 60 * SEC),
  ];
  const spans = extractBashSpans(lines, META);
  assert.equal(spans.find((s) => s.cmd.includes("sync-check") && s.kind === "wait")?.waitsOn, "tsx sync-check.ts");
  const other = spans.find((s) => s.cmd.includes("other-thing"));
  assert.equal(other?.kind, "wait");
  assert.equal(other?.waitsOn, null);
});

test("a call that launches a script with & and polls it is that script's run, not an unattributed wait", () => {
  const lines = [
    call(
      "c",
      "cd /srv/demo && npx tsx tools/job.ts > /srv/demo/job.log 2>&1 & for i in $(seq 1 30); do grep -q '^done' /srv/demo/job.log && break; sleep 2; done; tail -n 1 /srv/demo/job.log",
      T0,
    ),
    result("c", T0 + 70 * SEC),
  ];
  const spans = extractBashSpans(lines, META);
  assert.equal(spans[0]?.kind, "run");
  assert.equal(spans[0]?.key, "tsx job.ts");
  const g = aggregate(spans).find((x) => x.key === "tsx job.ts");
  assert.equal(g?.runMs, 70 * SEC);
  assert.equal(g?.waitMs, 0);
});

test("a heredoc body is not split into commands; python3 - <<EOF and node - <<EOF are keyed as heredoc runs", () => {
  assert.equal(normalizeKey("python3 - <<'EOF'\nimport json\nprint(json.dumps({'a': 1}))  # a && npm run gates\nEOF"), "python3 heredoc");
  assert.equal(normalizeKey("node - <<EOF && echo ok\nconsole.log(1)\nEOF"), "node heredoc");
  assert.equal(normalizeKey("cat > /srv/demo/notes.md <<'EOF'\nnpm run gates\nEOF"), "cat");
});

test("setup segments never win the key: mkdir, cp and a timed npm run ahead of the real work", () => {
  assert.equal(normalizeKey("mkdir -p /srv/demo/tmp && cd /srv/demo && timeout 580 npm run gates -- designs/x > /srv/demo/tmp/g.txt 2>&1; echo \"exit=$?\""), "npm run gates");
  assert.equal(normalizeKey("mkdir -p /srv/demo/tmp && cp /srv/demo/a.txt /srv/demo/tmp/ && tsx tools/build-report.ts"), "tsx build-report.ts");
  assert.equal(normalizeKey("git add -A && git status && npm test"), "npm test");
});

test("a pipe inside an unquoted $(...) does not split the poll: the [ test stays a wait", () => {
  const spans = extractBashSpans(
    [call("w", "while [ $(wc -l < /srv/demo/rows.txt | tr -d ' ') -lt 3 ]; do sleep 1; done", T0), result("w", T0 + 9 * SEC)],
    META,
  );
  assert.equal(spans[0]?.kind, "wait");
});

test("a poll with assignments, arithmetic, if/then/fi, plain grep and cut after the loop is a wait", () => {
  const cmd =
    'OUT=/srv/demo/out; i=0; while :; do i=$((i+1)); if [ -s "$OUT/result.txt" ]; then break; fi; (( i > 9 )) && break; sleep 3; done; grep -c "^PASS" "$OUT/result.txt" | cut -c1-40; ls -la "$OUT"';
  const spans = extractBashSpans([call("w", cmd, T0), result("w", T0 + 40 * SEC)], META);
  assert.equal(spans[0]?.kind, "wait");
  assert.equal(spans[0]?.waitsOn, null);
});

// ---- bg and gap ----

test("background calls are marked bg and left out of totals", () => {
  const lines = [call("d", "npm run dev", T0, { run_in_background: true }), result("d", T0 + 60 * SEC)];
  const spans = extractBashSpans(lines, META);
  assert.equal(spans.length, 1);
  assert.equal(spans[0]?.bg, true);
  assert.equal(aggregate(spans).length, 0);
});

test("a 28000 s foreground span with the default timeout is a gap, excluded from totals", () => {
  const lines = [call("g", "node slow.mjs", T0), result("g", T0 + 28_000 * SEC)];
  const spans = extractBashSpans(lines, META);
  assert.equal(spans[0]?.gap, true);
  assert.equal(spans[0]?.capped, false);
  assert.equal(aggregate(spans).length, 0);
  const stats = buildLiveBashStats(spans, T0, T0 + 60 * MIN);
  assert.equal(stats.stalled.length, 1);
  assert.equal(stats.slowest.length, 0);
  assert.equal(stats.totalMs, 0);
  assert.equal(stats.perSession["sess-demo"]?.busyPct, 0);
});

// ---- busyShare ----

test("two overlapping 10-minute spans (0-10, 5-15 min) in a 30-minute window give share 0.5", () => {
  const spans = [span(0, 10 * MIN), span(5 * MIN, 10 * MIN)];
  const b = busyShare(spans, 0, 30 * MIN);
  assert.equal(b.busyMs, 15 * MIN);
  assert.equal(b.share, 0.5);
});

test("busyShare ignores gap and bg spans, clips to the window, and is 0 for an empty window", () => {
  const spans = [span(0, 10 * MIN, { gap: true }), span(0, 10 * MIN, { bg: true }), span(20 * MIN, 20 * MIN)];
  const b = busyShare(spans, 0, 30 * MIN);
  assert.equal(b.busyMs, 10 * MIN);
  assert.equal(busyShare(spans, 5, 5).share, 0);
  assert.equal(busyShare(spans, 10, 5).busyMs, 0);
});

// ---- pairing ----

test("a duplicated tool_use keeps the first one", () => {
  const lines = [
    call("d", "npm test", T0),
    call("d", "npm run lint", T0),
    result("d", T0 + SEC),
  ];
  const spans = extractBashSpans(lines, META);
  assert.equal(spans.length, 1);
  assert.equal(spans[0]?.key, "npm test");
});

test("pending calls are capped at 200: the oldest is dropped", () => {
  const p = createBashPairer(META);
  for (let i = 0; i < 250; i++) p.push(call(`u${i}`, "node x.mjs", T0 + i));
  assert.deepEqual(p.push(result("u0", T0 + 1000)), []);
  assert.equal(p.push(result("u249", T0 + 5000)).length, 1);
});

test("push accepts JSON strings and ignores garbage without throwing", () => {
  const p = createBashPairer(META);
  assert.deepEqual(p.push(null), []);
  assert.deepEqual(p.push({}), []);
  assert.deepEqual(p.push("{bad json"), []);
  assert.deepEqual(p.push({ type: "user", timestamp: "not a date" }), []);
  assert.deepEqual(p.push({ type: "user", timestamp: at(T0), message: { content: "text" } }), []);
  p.push(JSON.stringify(call("j", "npm test", T0)));
  const out = p.push(JSON.stringify(result("j", T0 + SEC)));
  assert.equal(out.length, 1);
  assert.equal(out[0]?.key, "npm test");
});

test("a sub-agent span carries its agentId and sub flag", () => {
  const spans = extractBashSpans([call("s", "npm test", T0), result("s", T0 + SEC)], {
    sessionId: "sess-demo",
    agentId: "qorvax-tel",
  });
  assert.equal(spans[0]?.agentId, "qorvax-tel");
  assert.equal(spans[0]?.sub, true);
});

// ---- aggregate and payload ----

test("percentiles are nearest-rank over run calls; errors and capped are counted", () => {
  const spans = [
    span(0, 1000, { key: "k", cmd: "k a" }),
    span(0, 2000, { key: "k", isError: true }),
    span(0, 3000, { key: "k", capped: true }),
    span(0, 4000, { key: "k", cmd: "k slow" }),
  ];
  const g = aggregate(spans)[0];
  assert.ok(g);
  assert.equal(g.count, 4);
  assert.equal(g.p50, 2000);
  assert.equal(g.p90, 4000);
  assert.equal(g.max, 4000);
  assert.equal(g.errors, 1);
  assert.equal(g.capped, 1);
  assert.equal(g.sample, "k slow");
});

test("groups are sorted by totalMs descending", () => {
  const spans = [span(0, 1000, { key: "small" }), span(0, 9000, { key: "big" })];
  assert.deepEqual(
    aggregate(spans).map((g) => g.key),
    ["big", "small"],
  );
});

test("buildLiveBashStats reports per-session busy share and the call count", () => {
  const spans = [
    span(0, 10 * MIN, { sessionId: "a", key: "npm test", cmd: "npm test" }),
    span(0, 5 * MIN, { sessionId: "b", agentId: "qorvax-tel", key: "npm run gates", cmd: "npm run gates" }),
  ];
  // Session "a" is given the whole 20 min window as its extent, so its 10 min of Bash is 50%.
  const stats = buildLiveBashStats(spans, 0, 20 * MIN, { a: { start: 0, end: 20 * MIN } });
  assert.equal(stats.calls, 2);
  assert.equal(stats.totalMs, 15 * MIN);
  assert.equal(stats.perSession["a"]?.busyPct, 50);
  assert.equal(stats.perSession["b"]?.bashMs, 5 * MIN);
  assert.equal(stats.perSession["b"]?.calls, 1);
  assert.equal(stats.groups[0]?.key, "npm test");
  assert.equal(stats.slowest[0]?.key, "npm test");
});

test("a session id of __proto__ stays an ordinary key", () => {
  const stats = buildLiveBashStats([span(0, MIN, { sessionId: "__proto__" })], 0, 10 * MIN);
  assert.equal(Object.keys(stats.perSession).length, 1);
  assert.equal(stats.perSession["__proto__"]?.calls, 1);
});

// ---- busyPct uses the session's own extent ----

test("a 1 h session that is 100% in Bash shows about 100 in a 24 h window (given span)", () => {
  const H = 60 * MIN;
  const spans = [span(23 * H, H, { sessionId: "one-hour" })];
  const stats = buildLiveBashStats(spans, 0, 24 * H, { "one-hour": { start: 23 * H, end: 24 * H } });
  assert.equal(stats.perSession["one-hour"]?.busyPct, 100);
  assert.equal(stats.perSession["one-hour"]?.bashMs, H);
});

test("a 1 h session that is 100% in Bash shows about 100 without a given span (Bash extent)", () => {
  const H = 60 * MIN;
  const spans = [span(23 * H, H, { sessionId: "one-hour" })];
  const stats = buildLiveBashStats(spans, 0, 24 * H);
  assert.equal(stats.perSession["one-hour"]?.busyPct, 100);
});

test("busyPct stays within 0..100 when Bash spans run past the given session span", () => {
  const H = 60 * MIN;
  const spans = [span(22 * H, 2 * H, { sessionId: "s" })];
  const stats = buildLiveBashStats(spans, 0, 24 * H, { s: { start: 23 * H, end: 23.5 * H } });
  const pct = stats.perSession["s"]?.busyPct ?? -1;
  assert.ok(pct >= 0 && pct <= 100, `busyPct ${pct}`);
  assert.equal(pct, 100);
});

test("a detached launch (setsid/nohup, no &) is remembered past the recent-launch cap; a poll naming its only log is charged to it", () => {
  const lines = [
    call("d", "setsid nohup node tools/widget-maker.mjs > /srv/demo/widget.log 2>&1 < /dev/null", T0),
    result("d", T0 + SEC),
  ];
  for (let i = 0; i < 25; i++) {
    const id = `f${i}`;
    const t = T0 + (2 + 2 * i) * SEC;
    lines.push(call(id, `npx tsx tools/filler-${i}.ts > /srv/demo/filler-${i}.log 2>&1 &`, t), result(id, t + SEC));
  }
  lines.push(call("w", "sleep 3; tail -n 2 /srv/demo/widget.log", T0 + 60 * SEC), result("w", T0 + 70 * SEC));
  const spans = extractBashSpans(lines, META);
  const w = spans.find((s) => s.cmd.startsWith("sleep 3"));
  assert.equal(w?.kind, "wait");
  assert.equal(w?.waitsOn, "node widget-maker.mjs");
});

test("two detached launches that write the same log make a poll on it ambiguous: it stays unattributed", () => {
  const lines = [
    call("a", "nohup node tools/alpha-run.mjs > /srv/demo/shared.log 2>&1", T0),
    result("a", T0 + SEC),
    call("b", "setsid node tools/beta-run.mjs > /srv/demo/shared.log 2>&1 < /dev/null", T0 + 2 * SEC),
    result("b", T0 + 3 * SEC),
    call("w", "sleep 5; tail -n 1 /srv/demo/shared.log", T0 + 4 * SEC),
    result("w", T0 + 20 * SEC),
  ];
  const spans = extractBashSpans(lines, META);
  const w = spans.find((s) => s.cmd.startsWith("sleep 5"));
  assert.equal(w?.kind, "wait");
  assert.equal(w?.waitsOn, null);
});
