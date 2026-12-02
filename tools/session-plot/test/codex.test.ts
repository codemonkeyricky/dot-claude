import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import { appendFileSync, mkdirSync, mkdtempSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";
import { CodexCatalog } from "../src/codex";
import { priceFor } from "../src/cost";
import { LiveIndex } from "../src/live";
import { parseSessionDetailed } from "../src/parse";

const MAIN = "01a234dc-aaaa-7000-8000-000000000001";
const CHILD = "01a234dc-aaaa-7000-8000-000000000002";
const RAW_USAGE = {
  input_tokens: 2000,
  cached_input_tokens: 1000,
  cache_write_input_tokens: 200,
  output_tokens: 100,
  reasoning_output_tokens: 60,
  total_tokens: 2100,
};
const MODEL = "gpt-6.2-sol";

function fixture(t: TestContext) {
  const home = mkdtempSync(join(tmpdir(), "sp-codex-"));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const now = Date.now() - 1000;
  const iso = (offset: number) => new Date(now + offset).toISOString();
  const line = (offset: number, type: string, payload: object = {}) =>
    JSON.stringify({ type, timestamp: iso(offset), payload }) + "\n";
  const event = (offset: number, type: string, payload: object = {}) => line(offset, "event_msg", { ...payload, type });
  const count = (offset: number, total: number, last: object = RAW_USAGE) => event(offset, "token_count", {
    info: { total_token_usage: { total_tokens: total }, last_token_usage: last, model_context_window: 475000 },
  });
  const response = (offset: number, id: string) => line(offset, "token_usage_record", { response_id: id, usage: RAW_USAGE });
  const main = join(home, "archived_sessions", `rollout-2026-12-01T10-00-00-${MAIN}.jsonl`);
  const child = join(home, "sessions", "2026", "12", "01", `rollout-2026-12-01T10-00-00-${CHILD}.jsonl`);
  mkdirSync(dirname(main), { recursive: true });
  mkdirSync(dirname(child), { recursive: true });
  return { home, main, child, line, event, count, response };
}

test("Codex plots attach child rollouts and count model requests once across rollout formats", (t) => {
  const { home, main, child, line, event, count, response } = fixture(t);
  writeFileSync(join(home, "session_index.jsonl"),
    JSON.stringify({ id: MAIN, thread_name: "Renamed Codex session" }) + "\n");
  writeFileSync(main,
    line(1, "session_meta", { id: MAIN, cwd: "/workspace" }) +
    line(2, "turn_context", { model: "gpt-5.3-codex" }) +
    count(3, 2100) + count(4, 2100) + // legacy usage and a rate-limit update
    count(5, 475000, { total_tokens: 472900 }) + // context-full display placeholder
    line(6, "turn_context", { model: MODEL }) +
    response(7, "resp_1") + count(8, 497100) +
    response(9, "resp_1") + // same response id
    response(10, "resp_2") + // written before its token_count event
    line(11, "compacted") + event(12, "context_compacted") + "{");
  writeFileSync(child,
    line(13, "session_meta", { id: CHILD, source: { subagent: { thread_spawn: {
      parent_thread_id: MAIN, agent_nickname: "Scout", agent_type: "explorer",
    } } } }) +
    line(14, "turn_context", { model: MODEL }) + count(15, 2100));

  const catalog = new CodexCatalog(home);
  const sessions = catalog.scan();
  assert.deepEqual([...sessions.keys()], [MAIN]);
  assert.equal(sessions.get(MAIN)?.main.cwd, "/workspace");
  const { data, stats } = parseSessionDetailed(MAIN, catalog);
  assert.equal(data.source, "codex");
  assert.equal(data.title, "Renamed Codex session");
  assert.equal(data.main.turns, 3);
  assert.equal(data.main.model, MODEL);
  assert.equal(data.main.peakCtx, 2000);
  assert.equal(data.main.outputTokens, 300);
  assert.equal(data.compactions.length, 1);
  assert.ok(Math.abs(stats.costByModel[MODEL] - 3 * 0.0032) < 1e-12);
  assert.deepEqual(data.subagents.map((s) => [s.id, s.label, s.agentType, s.turns]), [[CHILD, "Scout", "explorer", 1]]);
});

test("Codex live usage survives split writes, repeated counts and moving a rollout", (t) => {
  const { home, main, child, line, count, response } = fixture(t);
  writeFileSync(main,
    line(1, "session_meta", { id: MAIN }) +
    line(2, "response_item", { type: "message", role: "user", content: [
      { type: "input_text", text: "<environment_context>system metadata</environment_context>" },
      { type: "input_text", text: "Plot Codex with Unicode π" },
    ] }) +
    line(3, "turn_context", { model: MODEL }) + response(4, "resp_one"));
  const idx = new LiveIndex(join(home, "missing-claude-projects"), home);
  t.after(() => idx.close());

  const initial = idx.snapshot().sessions[0];
  assert.equal(initial?.mainTurns, 1);
  assert.equal(initial?.title, "Plot Codex with Unicode π");
  const mirror = count(5, 2100);
  appendFileSync(main, mirror.slice(0, -1));
  assert.equal(idx.refreshNow().sessions[0]?.mainTurns, 1);
  appendFileSync(main, "\n" + count(6, 2100) + count(7, 4200));
  const session = idx.refreshNow().sessions[0];
  assert.equal(session?.mainTurns, 2);
  assert.equal(session?.mainCtx, 2000);
  assert.equal(session?.mainContextWindow, 475000);
  const snap = idx.snapshot();
  assert.equal(snap.totals.outLastHour, 200);
  assert.ok(Math.abs(snap.totals.costLastHour - 0.0064) < 1e-12);
  assert.deepEqual(snap.perMinute.reduce((tokens, minute) => {
    const usage = minute.byModel[MODEL];
    if (usage) {
      tokens.in += usage.in;
      tokens.cacheRead += usage.cacheRead;
      tokens.cacheWrite += usage.cacheWrite;
    }
    return tokens;
  }, { in: 0, cacheRead: 0, cacheWrite: 0 }), { in: 1600, cacheRead: 2000, cacheWrite: 400 });

  renameSync(main, join(dirname(child), basename(main)));
  const moved = idx.refreshNow().sessions;
  assert.deepEqual(moved.map((s) => [s.id, s.mainTurns]), [[MAIN, 2]]);
  assert.equal(idx.fileCount(), 1);
});

test("Codex live rows use the latest checklist and timed commands from main and subagent rollouts", (t) => {
  const { home, main, child, line, event } = fixture(t);
  const functionCall = (offset: number, name: string, call_id: string, args: object) =>
    line(offset, "response_item", { type: "function_call", name, call_id, arguments: JSON.stringify(args) });
  const result = (offset: number, call_id: string, output: string) =>
    line(offset, "response_item", { type: "function_call_output", call_id, output });
  const command = (thread_id: string, id: string, cmd: string, secs: number, exit_code = 0) => ({
    thread_id, item: { type: "CommandExecution", id, command: ["/usr/bin/bash", "-lc", cmd],
      source: "unified_exec_startup", status: exit_code ? "failed" : "completed", exit_code, duration: { secs, nanos: 250000000 } },
  });
  const plan = [
    { step: "Prepare fixtures", status: "completed" },
    { step: "Verify the plot", status: "in_progress" },
  ];
  writeFileSync(main,
    line(-12000, "session_meta", { id: MAIN }) +
    event(1, "plan_update", { plan: [{ step: "Old step", status: "pending" }] }) +
    functionCall(2, "update_plan", "plan-one", { plan }) + result(3, "plan-one", "Plan updated") +
    functionCall(4, "update_plan", "plan-rejected", { plan: [] }) + result(5, "plan-rejected", "Tool rejected") +
    event(6, "item_completed", command(MAIN, "cmd-1", "npm test", 4)) +
    event(7, "exec_command_end", { call_id: "cmd-1", command: ["npm", "test"], duration: { secs: 4, nanos: 0 } }) +
    functionCall(8, "exec_command", "cmd-2", { cmd: "timeout 2s make check" }) +
    result(9, "cmd-2", "Chunk ID: exercise\nWall time: 2 seconds\nProcess exited with code 124\nOutput:\n"));
  writeFileSync(child,
    line(-5500, "session_meta", { id: CHILD, parent_thread_id: MAIN }) +
    event(10, "item_completed", command(CHILD, "cmd-3", "git status", 1, 2)));
  const idx = new LiveIndex(join(home, "missing-claude-projects"), home);
  t.after(() => idx.close());

  assert.deepEqual(idx.codexTasks(MAIN)?.map(({ subject, status }) => ({ step: subject, status })), plan);
  assert.deepEqual(idx.bashTop(MAIN).map(({ cmd, ms, agentId, isError, capped }) => [cmd, ms, agentId, isError, capped]), [
    ["npm test", 4250, null, false, false],
    ["timeout 2s make check", 2000, null, true, true],
    ["git status", 1250, CHILD, true, false],
  ]);
  assert.equal(idx.snapshot().bash?.perSession[MAIN]?.calls, 3);

  appendFileSync(main, event(11, "plan_update", { plan: [] }));
  idx.refreshNow();
  assert.deepEqual(idx.codexTasks(MAIN), []);
});

test("OpenAI pricing matches dated snapshots without inheriting rates for unknown variants", () => {
  assert.equal(priceFor("gpt-5.4-2026-03-05")?.in, 2.5);
  assert.equal(priceFor("gpt-5.3-codex-spark"), null);
});
