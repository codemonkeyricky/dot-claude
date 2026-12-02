// Layout of a session's task list as a DAG for /live. Pure and browser-safe (no Node imports).
// Each task is a node; an edge runs from a blocker to the task it blocks. A task's column is the
// longest chain of known blockers behind it, so a blocker always sits strictly left of the task it
// blocks. Blocker ids that are not in the list are ignored. Cycles are broken deterministically:
// a depth-first walk in id order drops the edge that would close a loop (and a self-block).
// Inside each column the tasks are ordered by orderTasksForDisplay.
import type { LiveTask } from "./types";
import { orderTasksForDisplay } from "./taskorder";

export interface TaskDagEdge {
  from: string; // blocker id
  to: string; // blocked task id
  dashed: boolean; // true when the blocker is completed
}

export interface TaskDagLayout {
  columns: LiveTask[][];
  edges: TaskDagEdge[];
}

// Returns new arrays; the input is not mutated.
export function layoutTaskDag(tasks: LiveTask[]): TaskDagLayout {
  const n = tasks.length;
  if (n === 0) return { columns: [], edges: [] };

  // Work with input positions so every task is placed exactly once, even if ids repeat.
  const idxById = new Map<string, number>();
  tasks.forEach((t, i) => {
    if (!idxById.has(t.id)) idxById.set(t.id, i);
  });
  const byIdThenPos = (a: number, b: number): number => {
    const ia = tasks[a].id;
    const ib = tasks[b].id;
    if (ia !== ib) return ia < ib ? -1 : 1;
    return a - b;
  };

  // Known, de-duplicated blockers of each task, in id order.
  const blockers: number[][] = tasks.map((t) => {
    const found = new Set<number>();
    for (const bid of t.blockedBy) {
      const idx = idxById.get(bid);
      if (idx !== undefined) found.add(idx);
    }
    return [...found].sort(byIdThenPos);
  });

  // Iterative DFS. state: 0 unvisited, 1 on the stack, 2 finished.
  // A blocker that is still on the stack closes a cycle (or is a self-block): that edge is dropped.
  const state = new Uint8Array(n);
  const col = new Array<number>(n).fill(0);
  const kept: number[][] = tasks.map(() => []);
  const edges: TaskDagEdge[] = [];
  const roots = Array.from({ length: n }, (_, i) => i).sort(byIdThenPos);

  for (const root of roots) {
    if (state[root] !== 0) continue;
    state[root] = 1;
    const stack: { node: number; pos: number }[] = [{ node: root, pos: 0 }];
    while (stack.length > 0) {
      const top = stack[stack.length - 1];
      const list = blockers[top.node];
      if (top.pos < list.length) {
        const b = list[top.pos++];
        if (state[b] === 1) continue; // closes a cycle: drop this edge
        kept[top.node].push(b);
        edges.push({ from: tasks[b].id, to: tasks[top.node].id, dashed: tasks[b].status === "completed" });
        if (state[b] === 0) {
          state[b] = 1;
          stack.push({ node: b, pos: 0 });
        }
      } else {
        // All kept blockers are finished by now, so their columns are final.
        let c = 0;
        for (const b of kept[top.node]) c = Math.max(c, col[b] + 1);
        col[top.node] = c;
        state[top.node] = 2;
        stack.pop();
      }
    }
  }

  // Every column up to the deepest one is non-empty: a task in column k > 0 has a kept blocker in k - 1.
  let maxCol = 0;
  for (const c of col) maxCol = Math.max(maxCol, c);
  const buckets: LiveTask[][] = Array.from({ length: maxCol + 1 }, () => []);
  for (let i = 0; i < n; i++) buckets[col[i]].push(tasks[i]);

  return { columns: buckets.map((column) => orderTasksForDisplay(column)), edges };
}
