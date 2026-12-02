import { test } from "node:test";
import assert from "node:assert/strict";
import { layoutTaskDag } from "../src/taskdag";
import type { LiveTask } from "../src/types";

function t(id: string, status: string, blockedBy: string[] = [], updatedMs = 0): LiveTask {
  return { id, subject: `task ${id}`, status, blockedBy, updatedMs };
}

const ids = (list: LiveTask[]): string[] => list.map((x) => x.id);
const colIds = (columns: LiveTask[][]): string[][] => columns.map(ids);
const allIds = (columns: LiveTask[][]): string[] => columns.flat().map((x) => x.id).sort();

test("an empty list gives no columns and no edges", () => {
  assert.deepEqual(layoutTaskDag([]), { columns: [], edges: [] });
});

test("a single task sits alone in column 0 with no edges", () => {
  const out = layoutTaskDag([t("1", "pending")]);
  assert.deepEqual(colIds(out.columns), [["1"]]);
  assert.deepEqual(out.edges, []);
});

test("a chain A <- B <- C (B blocked by A, C blocked by B) gives three columns in order", () => {
  const list = [t("3", "pending", ["2"]), t("2", "pending", ["1"]), t("1", "pending")];
  const out = layoutTaskDag(list);
  assert.deepEqual(colIds(out.columns), [["1"], ["2"], ["3"]]);
  assert.deepEqual(out.edges, [
    { from: "1", to: "2", dashed: false },
    { from: "2", to: "3", dashed: false },
  ]);
});

test("in a diamond the longest chain of blockers sets the column", () => {
  // A is a root. B is blocked by A. C is blocked by A and B, so it sits after B.
  // D is blocked by A and C: the longest chain (A -> B -> C -> D) puts D in column 3, not 1.
  const list = [
    t("D", "pending", ["A", "C"]),
    t("C", "pending", ["A", "B"]),
    t("B", "pending", ["A"]),
    t("A", "pending"),
  ];
  const out = layoutTaskDag(list);
  assert.deepEqual(colIds(out.columns), [["A"], ["B"], ["C"], ["D"]]);
});

test("inside a column, in_progress comes before pending, which comes before completed", () => {
  const list = [t("Y", "completed", [], 5), t("Z", "pending"), t("X", "in_progress")];
  const out = layoutTaskDag(list);
  assert.deepEqual(colIds(out.columns), [["X", "Z", "Y"]]);
});

test("an unknown status is kept and ordered like pending, in input order", () => {
  const list = [t("U", "weird"), t("P", "pending"), t("I", "in_progress")];
  const out = layoutTaskDag(list);
  assert.deepEqual(colIds(out.columns), [["I", "U", "P"]]);
  assert.equal(out.columns[0].find((x) => x.id === "U")?.status, "weird");
});

test("a blocker id that is not in the list is ignored: no node, no edge, no throw", () => {
  const out = layoutTaskDag([t("B", "pending", ["ghost"])]);
  assert.deepEqual(colIds(out.columns), [["B"]]);
  assert.deepEqual(out.edges, []);
});

test("a 2-cycle does not throw, every task appears once, and one edge is dropped", () => {
  const out = layoutTaskDag([t("A", "pending", ["B"]), t("B", "pending", ["A"])]);
  assert.deepEqual(allIds(out.columns), ["A", "B"]);
  assert.equal(out.edges.length, 1);
});

test("a 3-cycle does not throw and every task appears once", () => {
  const out = layoutTaskDag([t("A", "pending", ["C"]), t("B", "pending", ["A"]), t("C", "pending", ["B"])]);
  assert.deepEqual(allIds(out.columns), ["A", "B", "C"]);
  assert.equal(out.edges.length, 2);
});

test("a self-block does not throw, leaves the task in one column and adds no edge", () => {
  const out = layoutTaskDag([t("A", "pending", ["A"])]);
  assert.deepEqual(colIds(out.columns), [["A"]]);
  assert.deepEqual(out.edges, []);
});

test("an edge is dashed only when its blocker is completed", () => {
  const list = [
    t("C", "completed"),
    t("P", "pending"),
    t("X", "pending", ["C", "P"]),
    t("Y", "pending", ["P"]),
  ];
  const out = layoutTaskDag(list);
  const edge = (from: string, to: string) => out.edges.find((e) => e.from === from && e.to === to);
  assert.equal(edge("C", "X")?.dashed, true);
  assert.equal(edge("P", "X")?.dashed, false);
  assert.equal(edge("P", "Y")?.dashed, false);
});

test("the input array and its objects are not mutated", () => {
  const list = [t("3", "pending", ["2"]), t("2", "completed", ["1"], 4), t("1", "in_progress", [], 1)];
  const before = JSON.stringify(list);
  const idsBefore = ids(list);
  layoutTaskDag(list);
  assert.equal(JSON.stringify(list), before);
  assert.deepEqual(ids(list), idsBefore);
});
