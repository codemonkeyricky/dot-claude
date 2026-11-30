import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// The chart's SVG classes. A CSS rule that targets one of them outside ".chart" would restyle
// the chart (for example ".seg" width collapses the bars).
const CHART_CLASSES = ["grid", "tick", "seg", "col", "sel"];
// Class names used by the session cards. None may be a chart class.
const CARD_CLASSES = [
  "card", "card-main", "card-meta", "card-ctx", "card-figs", "card-subs", "card-link", "ctitle", "dot", "ago",
  "card-tasks", "card-toggles", "tasks", "task-chip",
];

function liveCss(): string {
  const here = dirname(fileURLToPath(import.meta.url));
  return readFileSync(join(here, "..", "live.html"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
}

// Selector text of every rule (the part before each "{").
function selectors(css: string): string[] {
  return [...css.matchAll(/([^{}]+)\{/g)].map((m) => m[1].trim());
}

// The bar rects carry class "seg" (src/livepage.ts). A CSS rule for ".seg" would restyle them.
test("live.html has no CSS selector .seg, which the chart bars use", () => {
  assert.doesNotMatch(liveCss(), /\.seg(?![\w-])/);
});

test("every CSS selector that names a chart class is scoped under .chart", () => {
  const offenders = selectors(liveCss()).filter((sel) => {
    const usesChartClass = CHART_CLASSES.some((c) => new RegExp(`\\.${c}(?![\\w-])`).test(sel));
    return usesChartClass && !sel.split(",").every((part) => part.trim().startsWith(".chart"));
  });
  assert.deepEqual(offenders, []);
});

test("the session card class names do not collide with chart SVG classes", () => {
  const clash = CARD_CLASSES.filter((c) => CHART_CLASSES.includes(c));
  assert.deepEqual(clash, []);
});

// The row has no Cost/Tokens figures toggle any more, and the page no longer reads or writes the
// old per-card mode key or its classes.
test("the live page has no figures toggle and no card-mode storage", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const src = readFileSync(join(here, "..", "src", "livepage.ts"), "utf8");
  const page = readFileSync(join(here, "..", "live.html"), "utf8");
  for (const text of [src, page]) {
    assert.doesNotMatch(text, /mode-toggle|mode-btn|session-plot\.cardMode|cardMode/);
  }
});

// Session titles are shown in full (the title is clamped by CSS, not cut in the script).
test("the card title is not shortened in the script", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const src = readFileSync(join(here, "..", "src", "livepage.ts"), "utf8");
  assert.doesNotMatch(src, /shorten\(x\.title/);
});

// The title wraps to two lines; the card-meta rule may not force nowrap onto the title.
test("the card title clamps to two lines and is not forced onto one line", () => {
  const css = liveCss();
  assert.match(css, /\.ctitle \{[^}]*-webkit-line-clamp: 2/);
  assert.doesNotMatch(css, /\.card-meta, \.ctitle/);
});

// The title link no longer stretches over the whole row: a click on the row body toggles the task list.
test("the title link has no full-row overlay", () => {
  assert.doesNotMatch(liveCss(), /\.card-link::after/);
});

// The task list is a full-width row under the card, and it has its own page-level styles.
test("live.html styles the full-width task panel", () => {
  const css = liveCss();
  assert.match(css, /\.card-tasks \{[^}]*grid-column: 1 \/ -1/);
  assert.match(css, /\.card-tasks \{[^}]*max-height: 60vh/);
  assert.match(css, /\.tasks-toggle \{/);
});

// The open state is stored under its own key, and the tasks come from the server's task endpoint.
test("livepage.ts stores the open task lists and fetches them from /api/live/tasks", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const src = readFileSync(join(here, "..", "src", "livepage.ts"), "utf8");
  assert.match(src, /"session-plot\.tasksOpen"/);
  assert.match(src, /\/api\/live\/tasks\?session=/);
});
