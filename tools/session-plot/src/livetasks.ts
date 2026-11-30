// Reads a Claude Code session's task list from ~/.claude/tasks/<sessionId>/<n>.json.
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

// Returns null for an invalid session id; [] when the session has no task directory.
export function readSessionTasks(
  sessionId: string,
  root: string = path.join(os.homedir(), ".claude", "tasks"),
): LiveTask[] | null {
  if (!isValidSessionId(sessionId)) return null;
  const dir = path.join(root, sessionId);
  let names: string[];
  try {
    names = readdirSync(dir);
  } catch {
    return [];
  }
  const tasks: LiveTask[] = [];
  for (const name of names) {
    if (!name.endsWith(".json") || name.startsWith(".")) continue;
    const task = parseTask(path.join(dir, name));
    if (task) tasks.push(task);
  }
  tasks.sort((a, b) => compareIds(a.id, b.id));
  return tasks;
}
