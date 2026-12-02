// Reads a Claude Code session's task list from ~/.claude/tasks/<sessionId>/<n>.json,
// overlaid with the task-gate's in-progress claims from ~/.claude/hooks/state/task-gate/<sessionId>.json.
import { readdirSync, readFileSync, statSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import type { LiveTask } from "./types";

const SESSION_ID_RE = /^[A-Za-z0-9_-]{1,80}$/;
const DIGITS_RE = /^\d+$/;

export function isValidSessionId(id: string): boolean {
  return SESSION_ID_RE.test(id);
}

// Numeric ids first, largest first ("10" before "2"); non-numeric ids last, by string compare.
function compareIds(a: string, b: string): number {
  const aNum = DIGITS_RE.test(a);
  const bNum = DIGITS_RE.test(b);
  if (aNum && bNum) {
    // Compare digit strings without parsing, so huge ids keep their order.
    const na = a.replace(/^0+(?=\d)/, "");
    const nb = b.replace(/^0+(?=\d)/, "");
    if (na.length !== nb.length) return nb.length - na.length;
    return na < nb ? 1 : na > nb ? -1 : 0;
  }
  if (aNum !== bNum) return aNum ? -1 : 1;
  return a < b ? -1 : a > b ? 1 : 0;
}

function parseTask(file: string): LiveTask | null {
  try {
    const raw: unknown = JSON.parse(readFileSync(file, "utf8"));
    if (typeof raw !== "object" || raw === null) return null;
    const o = raw as Record<string, unknown>;
    if (typeof o.id !== "string" || typeof o.subject !== "string") return null;
    const task: LiveTask = {
      id: o.id,
      subject: o.subject,
      status: typeof o.status === "string" ? o.status : "pending",
      blockedBy: Array.isArray(o.blockedBy) ? o.blockedBy.filter((x): x is string => typeof x === "string") : [],
      updatedMs: Math.round(statSync(file).mtimeMs),
    };
    if (typeof o.description === "string") task.description = o.description;
    if (typeof o.owner === "string") task.owner = o.owner;
    return task;
  } catch {
    return null; // unreadable or unparsable file
  }
}

export interface GateClaims {
  claims: Map<string, Record<string, unknown>>; // task id -> task-gate state entry
  mtimeMs: number; // gate file mtime, epoch ms (0 when there is no usable file)
}

const DEFAULT_GATE_ROOT = path.join(os.homedir(), ".claude", "hooks", "state", "task-gate");

// Reads the task-gate per-session state. Missing or unparsable files give no claims.
// Keys starting with "_" are hook-private and skipped, as are values that are not plain objects.
export function readGateClaims(sessionId: string, gateRoot: string = DEFAULT_GATE_ROOT): GateClaims {
  const empty: GateClaims = { claims: new Map(), mtimeMs: 0 };
  if (!isValidSessionId(sessionId)) return empty;
  const file = path.join(gateRoot, `${sessionId}.json`);
  let raw: unknown;
  let mtimeMs: number;
  try {
    mtimeMs = Math.round(statSync(file).mtimeMs);
    raw = JSON.parse(readFileSync(file, "utf8"));
  } catch {
    return empty;
  }
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return empty;
  const claims = new Map<string, Record<string, unknown>>();
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    if (key.startsWith("_")) continue;
    if (typeof value !== "object" || value === null || Array.isArray(value)) continue;
    claims.set(key, value as Record<string, unknown>);
  }
  return { claims, mtimeMs };
}

// Returns null for an invalid session id; [] when the session has no task directory and no gate claims.
// Task-gate in-progress claims are overlaid: they promote a "pending" task file to in_progress, fill in a
// missing owner, and add in_progress tasks that have no task file yet. A status is never downgraded.
export function readSessionTasks(
  sessionId: string,
  root: string = path.join(os.homedir(), ".claude", "tasks"),
  gateRoot: string = DEFAULT_GATE_ROOT,
): LiveTask[] | null {
  if (!isValidSessionId(sessionId)) return null;
  const dir = path.join(root, sessionId);
  let names: string[];
  try {
    names = readdirSync(dir);
  } catch {
    names = [];
  }
  const tasks: LiveTask[] = [];
  for (const name of names) {
    if (!name.endsWith(".json") || name.startsWith(".")) continue;
    const task = parseTask(path.join(dir, name));
    if (task) tasks.push(task);
  }
  const gate = readGateClaims(sessionId, gateRoot);
  const byId = new Map(tasks.map((t) => [t.id, t]));
  for (const [id, entry] of gate.claims) {
    const existing = byId.get(id);
    if (existing) {
      if (existing.status === "pending" && entry.status === "in_progress") existing.status = "in_progress";
      if (existing.owner === undefined && typeof entry.owner === "string") existing.owner = entry.owner;
      continue;
    }
    if (entry.status !== "in_progress") continue;
    const task: LiveTask = {
      id,
      subject: typeof entry.subject === "string" ? entry.subject : `#${id}`,
      status: "in_progress",
      blockedBy: Array.isArray(entry.blockedBy) ? entry.blockedBy.filter((x): x is string => typeof x === "string") : [],
      updatedMs:
        typeof entry.dispatched_at === "number" && Number.isFinite(entry.dispatched_at)
          ? Math.round(entry.dispatched_at * 1000)
          : gate.mtimeMs,
    };
    if (typeof entry.owner === "string") task.owner = entry.owner;
    tasks.push(task);
    byId.set(id, task);
  }
  tasks.sort((a, b) => compareIds(a.id, b.id));
  return tasks;
}
