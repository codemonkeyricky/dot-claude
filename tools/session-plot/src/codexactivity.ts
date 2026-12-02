// Node-only: latest Codex checklist and completed shell calls from a rollout.
import { loggedShellSpan, type BashPairMeta, type BashSpan } from "./bashstats";
import { num, parseLine, type Obj } from "./jsonl";
import type { LiveTask } from "./types";

const TASK_STATUSES = new Set(["pending", "in_progress", "completed"]);
const SHELL_TOOLS = new Set(["exec_command", "shell_command", "shell"]);
const RECENT_CALLS = 200;
const SEEN_COMMANDS = 1000;

interface ShellCall {
  cmd: string;
  cwd: string | null;
}

type PendingCall = { plan: LiveTask[] } | ShellCall;

function remember<T>(map: Map<string, T>, id: string, value: T, limit: number): void {
  map.set(id, value);
  if (map.size > limit) map.delete(map.keys().next().value!);
}

function parsePlan(value: unknown, when: number): LiveTask[] | undefined {
  if (!Array.isArray(value)) return;
  const tasks: LiveTask[] = [];
  for (const entry of value) {
    const subject = typeof entry?.step === "string" ? entry.step.trim() : "";
    if (!subject || !TASK_STATUSES.has(entry?.status)) return;
    tasks.push({ id: String(tasks.length + 1), subject, status: entry.status, blockedBy: [], updatedMs: when });
  }
  return tasks;
}

function commandText(value: unknown): string {
  if (typeof value === "string") return value;
  if (!Array.isArray(value) || !value.every((arg): arg is string => typeof arg === "string")) return "";
  const [exe, flags, script] = value;
  if (exe && /(?:^|\/)(?:bash|sh|dash|zsh|ksh|fish)$/.test(exe) && /^-[a-z]*c[a-z]*$/.test(flags ?? "") &&
      value.length === 3) return script;
  return value.map((arg) => /^[\w./:=@+-]+$/.test(arg) ? arg : "'" + arg.replaceAll("'", "'\\''") + "'").join(" ");
}

function resultText(output: unknown): string {
  if (typeof output === "string") return output;
  if (!Array.isArray(output)) return "";
  return output.filter((x) => (x?.type === "input_text" || x?.type === "text") && typeof x.text === "string")
    .map((x) => x.text).join("\n");
}

export class CodexActivity {
  tasks: LiveTask[] = [];
  private readonly pending = new Map<string, PendingCall>();
  private readonly commands = new Map<string, true>();

  constructor(private readonly meta: BashPairMeta) {}

  push(o: Obj, when: number): BashSpan | undefined {
    const p = o.payload;
    if (!p || !Number.isFinite(when)) return;
    if (p.thread_id && p.thread_id !== (this.meta.agentId ?? this.meta.sessionId)) return;

    if (o.type === "event_msg") {
      if (p.type === "plan_update") {
        this.updatePlan(parsePlan(p.plan, when));
      } else if (p.type === "exec_command_end") {
        return this.recordCommand(p.call_id, p, p.completed_at_ms, p.started_at_ms, when);
      } else if (p.type === "item_completed" && p.item?.type === "CommandExecution") {
        return this.recordCommand(p.item.id, p.item, p.completed_at_ms, p.started_at_ms, when);
      }
    }
    if (o.type !== "response_item" || typeof p.call_id !== "string") return;
    if (p.type === "function_call" && (p.name === "update_plan" || SHELL_TOOLS.has(p.name))) {
      const args = typeof p.arguments === "string" ? parseLine(p.arguments) : p.arguments;
      if (!args) return;
      if (p.name === "update_plan") {
        const plan = parsePlan(args.plan, when);
        if (plan) remember(this.pending, p.call_id, { plan }, RECENT_CALLS);
      } else {
        const cmd = commandText(args.cmd ?? args.command);
        const cwd = args.workdir ?? args.cwd;
        if (cmd.trim()) remember(this.pending, p.call_id, { cmd, cwd: typeof cwd === "string" ? cwd : null }, RECENT_CALLS);
      }
    }
    if (p.type !== "function_call_output") return;
    const call = this.pending.get(p.call_id);
    if (!call) return;
    this.pending.delete(p.call_id);
    const output = resultText(p.output);
    if ("plan" in call) {
      if (output.trim() === "Plan updated") this.updatePlan(call.plan);
      return;
    }

    // Legacy transcripts may only have the tool's timed result header. A yielded process has no exit status yet.
    const timing = /^(?:Chunk ID:[^\r\n]*\r?\n)?Wall time: ([\d.]+) seconds?\r?\nProcess exited with code (-?\d+)(?:\r?\n|$)/.exec(output);
    if (!timing) return;
    const ms = Number(timing[1]) * 1000;
    if (!Number.isFinite(ms)) return;
    const exitCode = Number(timing[2]);
    return this.complete(p.call_id, { ...call, end: when, ms, isError: exitCode !== 0, capped: exitCode === 124 });
  }

  private updatePlan(tasks: LiveTask[] | undefined): void {
    if (!tasks) return;
    const previous = new Map(this.tasks.map((task) => [task.id, task]));
    this.tasks = tasks.map((task) => {
      const old = previous.get(task.id);
      return old?.subject === task.subject && old.status === task.status ? old : task;
    });
  }

  private recordCommand(id: unknown, p: Obj, endMs: unknown, startMs: unknown, when: number): BashSpan | undefined {
    if (typeof id !== "string" || p.source === "unified_exec_interaction" || p.source === "user_shell" ||
        p.status === "declined" || p.status === "in_progress") return;
    const cmd = commandText(p.command);
    if (!cmd.trim()) return;
    const end = num(endMs) || when;
    const ms = p.duration && typeof p.duration.secs === "number"
      ? num(p.duration.secs) * 1000 + num(p.duration.nanos) / 1e6
      : num(startMs) > 0 ? end - num(startMs) : NaN;
    if (!Number.isFinite(ms) || ms < 0) return;
    const capped = p.exit_code === 124 || p.status === "timed_out";
    const isError = capped || p.status === "failed" || (typeof p.exit_code === "number" && p.exit_code !== 0);
    return this.complete(id, { cmd, cwd: typeof p.cwd === "string" ? p.cwd : null, end, ms, isError, capped });
  }

  private complete(id: string, call: Parameters<typeof loggedShellSpan>[1]): BashSpan | undefined {
    if (this.commands.has(id)) return;
    remember(this.commands, id, true, SEEN_COMMANDS);
    return loggedShellSpan(this.meta, call);
  }
}
