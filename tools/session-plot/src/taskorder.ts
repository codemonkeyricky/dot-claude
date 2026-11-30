// Display order of a session's task list on /live. Pure and browser-safe (no Node imports).
// Unfinished tasks (pending, in_progress, any other status) come first, in their current order.
// Completed tasks come below them, most recently completed (updatedMs, the file mtime) on top.
// Deleted tasks come last, most recently changed first. Ties keep the input order (the server
// lists tasks by id).
import type { LiveTask } from "./types";

function rank(status: string): number {
  if (status === "completed") return 1;
  if (status === "deleted") return 2;
  return 0;
}

// Returns a new array; the input is not mutated.
export function orderTasksForDisplay(tasks: readonly LiveTask[]): LiveTask[] {
  return [...tasks].sort((a, b) => {
    const ra = rank(a.status);
    const rb = rank(b.status);
    if (ra !== rb) return ra - rb;
    // Array sort is stable, so equal keys keep the input order.
    return ra === 0 ? 0 : b.updatedMs - a.updatedMs;
  });
}
