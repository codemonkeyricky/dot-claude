import { test } from "node:test";
import assert from "node:assert/strict";
import { limitGroups, UNATTRIBUTED } from "../src/bashstats";
import type { BashGroup } from "../src/types";

// Only the fields limitGroups reads matter here.
function grp(key: string, totalMs: number): BashGroup {
  return { key, totalMs, waitMs: 0, runMs: totalMs, count: 1 } as BashGroup;
}

test("limitGroups keeps the top 12 script groups and the unattributed group does not take one of their slots", () => {
  const scripts = Array.from({ length: 13 }, (_, i) => grp(`script-${String(i + 1).padStart(2, "0")}`, (13 - i) * 1000));
  const out = limitGroups([grp(UNATTRIBUTED, 999_999), ...scripts]);
  assert.equal(out.length, 13, "12 scripts plus the unattributed group");
  assert.deepEqual(
    out.slice(0, 12).map((g) => g.key),
    scripts.slice(0, 12).map((g) => g.key),
    "the first 12 scripts by total, in order",
  );
  assert.equal(out[12]?.key, UNATTRIBUTED, "the unattributed group comes after every script");
  assert.equal(out.some((g) => g.key === "script-13"), false, "the 13th script is cut");
});

test("limitGroups keeps every group when there are few; unattributed is last even when it is the largest", () => {
  // aggregate() hands over groups sorted by totalMs desc; the unattributed group is the largest of all here.
  const out = limitGroups([grp(UNATTRIBUTED, 5_000_000), grp("npm run gates", 9000), grp("npm test", 2000)]);
  assert.deepEqual(
    out.map((g) => g.key),
    ["npm run gates", "npm test", UNATTRIBUTED],
  );
});

test("limitGroups with no unattributed group returns only the scripts", () => {
  const out = limitGroups([grp("a", 2), grp("b", 1)]);
  assert.deepEqual(out.map((g) => g.key), ["a", "b"]);
});
