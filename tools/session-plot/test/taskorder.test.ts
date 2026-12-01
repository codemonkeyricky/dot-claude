import { test } from "node:test";
import assert from "node:assert/strict";
import { orderTasksForDisplay } from "../src/taskorder";
import type { LiveTask } from "../src/types";

function t(id: string, status: string, updatedMs: number): LiveTask {
  return { id, subject: `task ${id}`, status, blockedBy: [], updatedMs };
}

const ids = (list: LiveTask[]): string[] => list.map((x) => x.id);

test("unfinished tasks come above completed ones, even when the completed one has a higher id or a newer time", () => {
  const list = [
    t("9", "completed", 9_000), // higher id and the newest time
    t("3", "pending", 1_000),
    t("1", "completed", 5_000),
    t("2", "in_progress", 2_000),
  ];
  assert.deepEqual(ids(orderTasksForDisplay(list)), ["2", "3", "9", "1"]);
});

test("in_progress tasks come above pending ones, even when a pending task comes first in the input", () => {
  const list = [t("5", "pending", 9_000), t("4", "pending", 8_000), t("3", "in_progress", 1_000), t("2", "in_progress", 500)];
  assert.deepEqual(ids(orderTasksForDisplay(list)), ["3", "2", "5", "4"]);
});

test("in_progress and pending tasks each keep their input order, whatever their time", () => {
  const list = [
    t("8", "in_progress", 100),
    t("7", "pending", 9_000),
    t("6", "some_other_status", 50),
    t("5", "pending", 1),
  ];
  assert.deepEqual(ids(orderTasksForDisplay(list)), ["8", "7", "6", "5"]);
});

test("completed tasks come below both in_progress and pending tasks", () => {
  const list = [t("4", "completed", 9_000), t("3", "pending", 1), t("2", "completed", 8_000), t("1", "in_progress", 0)];
  assert.deepEqual(ids(orderTasksForDisplay(list)), ["1", "3", "4", "2"]);
});

test("completed tasks sort by updatedMs, most recent first", () => {
  const list = [t("1", "completed", 1_000), t("2", "completed", 3_000), t("3", "completed", 2_000)];
  assert.deepEqual(ids(orderTasksForDisplay(list)), ["2", "3", "1"]);
});

test("a tie in completion time keeps the input (id) order", () => {
  const list = [t("4", "completed", 7_000), t("2", "completed", 7_000), t("9", "completed", 7_000)];
  assert.deepEqual(ids(orderTasksForDisplay(list)), ["4", "2", "9"]);
});

test("deleted tasks go after the completed ones", () => {
  const list = [t("1", "deleted", 9_000), t("2", "completed", 1_000), t("3", "pending", 0)];
  assert.deepEqual(ids(orderTasksForDisplay(list)), ["3", "2", "1"]);
});

test("the input array and its objects are not mutated", () => {
  const list = [t("9", "completed", 9_000), t("3", "pending", 1_000), t("1", "completed", 5_000)];
  const before = JSON.stringify(list);
  const idsBefore = ids(list);
  const out = orderTasksForDisplay(list);
  assert.notEqual(out, list, "returns a new array");
  assert.equal(JSON.stringify(list), before, "input contents unchanged");
  assert.deepEqual(ids(list), idsBefore, "input order unchanged");
  assert.equal(out[0], list[1], "returned items are the same objects");
});

test("an empty list gives an empty list", () => {
  assert.deepEqual(orderTasksForDisplay([]), []);
});
