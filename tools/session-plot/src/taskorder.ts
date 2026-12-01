// Display order of a session's task list on /live. Pure and browser-safe (no Node imports).
// In-progress tasks come first, then pending tasks (and any other unknown status), each group
// in its current input order (the server lists tasks by id).
// Completed tasks come below them, most recently completed (updatedMs, the file mtime) on top.
// Deleted tasks come last, most recently changed first. Ties keep the input order.
import type { LiveTask } from "./types";

function rank(status: string): number {
  if (status === "in_progress") return 0;
  if (status === "completed") return 2;
  if (status === "deleted") return 3;
  return 1; // pending and any other unknown status
}

// Returns a new array; the input is not mutated.
export function orderTasksForDisplay(tasks: readonly LiveTask[]): LiveTask[] {
  return [...tasks].sort((a, b) => {
    const ra = rank(a.status);
    const rb = rank(b.status);
    if (ra !== rb) return ra - rb;
    // Array sort is stable, so equal keys keep the input order.
    return ra <= 1 ? 0 : b.updatedMs - a.updatedMs;
  });
}
