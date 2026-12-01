// Browser client for /live. No external libraries; the charts are hand-built SVG.
import { isTokenKind, minuteTokens, minuteTokenTotal, TOKEN_KIND_LABELS, tokensOf, type TokenKind } from "./tokens";
import type { BashCall, BashGroup, LiveBashStats, LiveBranches, LiveMinute, LiveSession, LiveSnapshot, LiveTask } from "./types";
import { fmtBashMs, investigationPrompt } from "./bashprompt";
import { UNATTRIBUTED } from "./bashstats";
import { AXIS_W, compressAxis } from "./livebranches";
import { fmtOutPerUsd, outPerUsd } from "./cost";
import { stableOrder } from "./order";
import { orderTasksForDisplay } from "./taskorder";

const CTX_LIMIT = 200_000;
const LIVE_SEC = 120;
// Fixed model-family colours: the first family whose key is a substring of the model name wins.
const FAMILIES: [string, string][] = [
  ["fable", "--model-fable"],
  ["opus", "--model-opus"],
  ["sonnet", "--model-sonnet"],
  ["haiku", "--model-haiku"],
];
const USD_STEPS = [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000];
const TOKEN_STEPS = [
  1e3, 2e3, 5e3, 1e4, 2e4, 5e4, 1e5, 2e5, 5e5, 1e6, 2e6, 5e6, 1e7, 2e7, 5e7, 1e8, 2e8, 5e8, 1e9, 2e9, 5e9, 1e10,
];
const KIND_KEY = "session-plot.tokenKind";
const ESC: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

let snap: LiveSnapshot | null = null;
let serverOffset = 0; // server clock minus local clock, ms
let selectedT: number | null = null; // minute (epoch ms) shown in the readouts of both charts
// Every model seen so far, in colour order. Append-only: a model keeps its colour for the page load.
let models: string[] = [];
let tokenKind: TokenKind = loadTokenKind();

// Sessions whose active-subagent list is expanded. Stored as a JSON array of session ids in localStorage.
const SUBS_KEY = "session-plot.subsOpen";
let subsOpen: Set<string> = loadSubsOpen();
// Sessions whose full task list is expanded. Stored as a JSON array of session ids in localStorage.
const TASKS_KEY = "session-plot.tasksOpen";
let tasksOpen: Set<string> = loadTasksOpen();
// Task lists from /api/live/tasks per session id, and the fetch state (see fetchTasks).
const tasksBySession = new Map<string, LiveTask[]>();
const tasksFailed = new Set<string>();
const tasksBusy = new Set<string>();
const tasksFetchedAt = new Map<string, number>();
const TASKS_GAP_MS = 3000;
// Sessions whose Bash list (their longest Bash calls, from /api/live/bash) is expanded. Stored as a
// JSON array of session ids in localStorage, like tasksOpen.
const BASH_ROW_KEY = "session-plot.bashOpen";
let bashRowOpen: Set<string> = loadBashRowOpen();
// Bash lists per session id, and the fetch state (see fetchBashTop). The rate limit is TASKS_GAP_MS.
const BASH_TOP_N = 10;
const bashBySession = new Map<string, BashCall[]>();
const bashFailed = new Set<string>();
const bashBusy = new Set<string>();
const bashFetchedAt = new Map<string, number>();
// Rendered card node and the HTML it was built from, per session id (see renderCards).
const cardEls = new Map<string, HTMLElement>();
const cardHtmls = new Map<string, string>();
// Session ids in on-screen order, kept across snapshots (see stableOrder in src/order.ts).
let cardOrder: string[] = [];
// The card under a press: from pointerdown on one of its toggle buttons until release. Its DOM is kept
// during the press, so the click that ends the press reaches the same button.
let held: { id: string; timer: ReturnType<typeof setTimeout> } | null = null;
const HOLD_MS = 2000;
// Commands panel (see renderBash). The stalled list's expansion is kept across snapshots, and the last
// panel HTML is kept so an unchanged panel is not rebuilt (its hover and focus survive a snapshot).
let stalledOpen = false;
let bashHtml = "";
// The snapshot's Bash stats, or undefined when the server sends none. The session chips read it.
let bashNow: LiveBashStats | undefined;

function $<T extends HTMLElement>(id: string): T {
  return document.getElementById(id) as T;
}

function esc(s: string): string {
  return s.replace(/[&<>"']/g, (c) => ESC[c] ?? c);
}

function pad(n: number): string {
  return String(n).padStart(2, "0");
}

function hhmm(t: number): string {
  const d = new Date(t);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function hhmmss(t: number): string {
  return `${hhmm(t)}:${pad(new Date(t).getSeconds())}`;
}

function usd(n: number): string {
  return `$${n.toFixed(2)}`;
}

const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

// "Sat 11-22" for the local calendar day that starts at t.
function dayLabel(t: number): string {
  const d = new Date(t);
  return `${WEEKDAYS[d.getDay()]} ${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function tokens(n: number): string {
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}k`;
  return String(Math.round(n));
}

// Axis label: short, in k or M, without trailing zeros (500k, 1.5M).
function tickTokens(v: number): string {
  const trim = (x: number): string => String(Number(x.toFixed(2)));
  if (v === 0) return "0";
  if (v >= 1e6) return `${trim(v / 1e6)}M`;
  if (v >= 1e3) return `${trim(v / 1e3)}k`;
  return String(Math.round(v));
}

function kTok(n: number): string {
  return `${Math.round(n / 1000)}k`;
}

function shorten(s: string, max: number): string {
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

function agoText(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  return `${Math.floor(m / 60)}h ${pad(m % 60)}m ago`;
}

function niceStep(span: number, maxTicks: number, steps: number[]): number {
  for (const s of steps) if (span / s <= maxTicks) return s;
  return steps[steps.length - 1];
}

function familyRank(model: string): number {
  const lower = model.toLowerCase();
  const i = FAMILIES.findIndex(([key]) => lower.includes(key));
  return i < 0 ? FAMILIES.length : i;
}

function colorOf(model: string): string {
  const hit = FAMILIES.find(([key]) => model.toLowerCase().includes(key));
  return `var(${hit ? hit[1] : "--model-other"})`;
}

function loadTokenKind(): TokenKind {
  try {
    const v = localStorage.getItem(KIND_KEY);
    return isTokenKind(v) ? v : "all";
  } catch {
    return "all"; // storage blocked or unavailable: use the default for this page only
  }
}

function saveTokenKind(k: TokenKind): void {
  try {
    localStorage.setItem(KIND_KEY, k);
  } catch {
    // Not persisted; the choice still applies until the page reloads.
  }
}

function loadSubsOpen(): Set<string> {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(SUBS_KEY) ?? "[]");
    return new Set(Array.isArray(raw) ? raw.filter((v): v is string => typeof v === "string") : []);
  } catch {
    return new Set();
  }
}

function saveSubsOpen(): void {
  try {
    localStorage.setItem(SUBS_KEY, JSON.stringify([...subsOpen]));
  } catch {
    // Not persisted; the expansion still applies until the page reloads.
  }
}

function loadTasksOpen(): Set<string> {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(TASKS_KEY) ?? "[]");
    return new Set(Array.isArray(raw) ? raw.filter((v): v is string => typeof v === "string") : []);
  } catch {
    return new Set();
  }
}

function saveTasksOpen(): void {
  try {
    localStorage.setItem(TASKS_KEY, JSON.stringify([...tasksOpen]));
  } catch {
    // Not persisted; the expansion still applies until the page reloads.
  }
}

function loadBashRowOpen(): Set<string> {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(BASH_ROW_KEY) ?? "[]");
    return new Set(Array.isArray(raw) ? raw.filter((v): v is string => typeof v === "string") : []);
  } catch {
    return new Set();
  }
}

function saveBashRowOpen(): void {
  try {
    localStorage.setItem(BASH_ROW_KEY, JSON.stringify([...bashRowOpen]));
  } catch {
    // Not persisted; the expansion still applies until the page reloads.
  }
}

// Compact token count for the cards: 12.3M, 950k, 412.
function tokShort(n: number): string {
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${Math.round(n / 1e3)}k`;
  return String(Math.round(n));
}

function costsOf(m: LiveMinute): Record<string, number> {
  return Object.fromEntries(Object.entries(m.byModel).map(([model, v]) => [model, v.cost]));
}

// Adds every model in the snapshot that has no colour yet. The last-hour models come first (sorted by
// name, as before), then models seen only in today's per-session totals and active subagents (sorted).
// Colours come from the model family (see colorOf), so the order only sets legend and stack order:
// families in FAMILIES order, unmatched models last, ties by name.
function registerModels(s: LiveSnapshot): void {
  const known = new Set(models);
  const add = (names: Iterable<string | undefined>): void => {
    const fresh = [...new Set(names)].filter((n): n is string => typeof n === "string" && !known.has(n)).sort();
    for (const n of fresh) {
      known.add(n);
      models.push(n);
    }
  };
  add(s.perMinute.flatMap((m) => Object.keys(m.byModel)));
  add(s.sessions.flatMap((x) => x.byModel.map((b) => b.model)));
  add(s.sessions.flatMap((x) => x.activeSubagents.map((a) => a.model)));
  add(s.sessions.flatMap((x) => (x.mainModel ? [x.mainModel] : [])));
  add(s.sessions.flatMap((x) => x.branches.branches.map((b) => b.model)));
  models.sort((a, b) => familyRank(a) - familyRank(b) || (a < b ? -1 : a > b ? 1 : 0));
}

// 7-day tile: the total, a hover listing of each day (oldest first, newest last) and one mini bar
// per day, scaled to the busiest day. Today's bar is the last one and gets the highlight class.
function renderWeek(s: LiveSnapshot): void {
  const days = s.totals.costByDay;
  const max = Math.max(0, ...days.map((x) => x.cost));
  const last = days.length - 1;
  const lines = days.map((x) => `${dayLabel(x.day)}  ${usd(x.cost)}`);
  $<HTMLElement>("t7d").textContent = usd(s.totals.cost7d);
  $<HTMLElement>("tWeek").title = lines.join("\n");
  $<HTMLElement>("tWeekBars").innerHTML = days
    .map((x, i) => {
      const pct = max > 0 ? (x.cost / max) * 100 : 0;
      const cls = i === last ? ' class="wk-today"' : "";
      return `<i${cls} style="height:${pct.toFixed(1)}%" title="${esc(lines[i])}"></i>`;
    })
    .join("");
}

function renderTotals(s: LiveSnapshot): void {
  renderWeek(s);
  $<HTMLElement>("tToday").textContent = usd(s.totals.costToday);
  $<HTMLElement>("tHour").textContent = usd(s.totals.costLastHour);
  $<HTMLElement>("tOut").textContent = tokens(s.totals.outLastHour);
  $<HTMLElement>("tOpdToday").textContent = fmtOutPerUsd(outPerUsd(s.totals.outToday, s.totals.costToday));
  $<HTMLElement>("tOpdHour").textContent = fmtOutPerUsd(outPerUsd(s.totals.outLastHour, s.totals.costLastHour));
  $<HTMLElement>("updated").textContent = `updated ${hhmmss(s.now)}`;
}

function renderLegend(): void {
  const html =
    models.length === 0
      ? `<span class="muted">no model activity in the last 24 h</span>`
      : models.map((m) => `<span><i class="sw" style="background:${colorOf(m)}"></i>${esc(m)}</span>`).join("");
  $<HTMLElement>("legend").innerHTML = html;
}

interface ChartSpec {
  box: HTMLElement;
  label: string; // aria label of the SVG
  values: (m: LiveMinute) => Record<string, number>; // per-model value of one minute
  steps: number[]; // allowed nice tick steps
  fmtTick: (v: number, step: number) => string;
  fmtValue: (v: number) => string; // hover tooltip text
}

// Stacked bars, one per minute, in the shared model order. Empty minutes and zero segments draw nothing.
function drawStacked(spec: ChartSpec, s: LiveSnapshot): void {
  const box = spec.box;
  const W = Math.max(280, Math.round(box.clientWidth || 343));
  const H = 220;
  const LEFT = 52;
  const RIGHT = 8;
  const TOP = 10;
  const BOTTOM = 24;
  const plotW = W - LEFT - RIGHT;
  const plotH = H - TOP - BOTTOM;
  const n = s.perMinute.length;
  const perMin = s.perMinute.map((m) => spec.values(m));
  let maxV = 0;
  for (const v of perMin) maxV = Math.max(maxV, Object.values(v).reduce((a, b) => a + b, 0));
  const step = niceStep(maxV * 1.1, 4, spec.steps);
  const yMax = Math.max(step, Math.ceil((maxV * 1.1) / step) * step);
  const Y = (v: number): number => TOP + plotH - (v / yMax) * plotH;
  const slot = plotW / n;
  const bw = Math.max(2, slot * 0.72);

  const out: string[] = [];
  out.push(`<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(spec.label)}">`);
  const nY = Math.round(yMax / step);
  for (let i = 0; i <= nY; i++) {
    const v = i * step;
    const y = Y(v).toFixed(1);
    out.push(`<line class="grid" x1="${LEFT}" x2="${W - RIGHT}" y1="${y}" y2="${y}"/>`);
    out.push(
      `<text class="tick" x="${LEFT - 6}" y="${(Y(v) + 4).toFixed(1)}" text-anchor="end">${esc(spec.fmtTick(v, step))}</text>`,
    );
  }

  s.perMinute.forEach((m, i) => {
    const x = LEFT + i * slot + (slot - bw) / 2;
    const vals = perMin[i];
    let acc = 0;
    for (const model of models) {
      const v = vals[model] ?? 0;
      if (v <= 0) continue;
      const y0 = Y(acc);
      acc += v;
      const y1 = Y(acc);
      out.push(
        `<rect class="seg" x="${x.toFixed(1)}" y="${y1.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(0.5, y0 - y1).toFixed(1)}" style="fill:${colorOf(model)}"><title>${esc(hhmm(m.t))} ${esc(model)} ${esc(spec.fmtValue(v))}</title></rect>`,
      );
    }
  });

  // Labels every 15 minutes, plus the newest minute. A 15-minute label that would sit within
  // 36 px of the newest label is skipped, so the two never overlap at the right edge.
  const endX = LEFT + (n - 1) * slot + slot / 2;
  s.perMinute.forEach((m, i) => {
    if (new Date(m.t).getMinutes() % 15 !== 0 && i !== n - 1) return;
    const x = LEFT + i * slot + slot / 2;
    if (i !== n - 1 && Math.abs(x - endX) < 36) return;
    out.push(`<text class="tick" x="${x.toFixed(1)}" y="${H - 6}" text-anchor="middle">${hhmm(m.t)}</text>`);
  });

  // Transparent full-height hit columns (hover or tap for the minute breakdown). The per-minute
  // summary sits on the column, because the bar titles above it are covered by these rects.
  s.perMinute.forEach((m, i) => {
    const sel = m.t === selectedT ? " sel" : "";
    const vals = perMin[i];
    const total = Object.values(vals).reduce((a, b) => a + b, 0);
    const lines = [`${hhmm(m.t)} total ${spec.fmtValue(total)}`];
    for (const model of models) {
      const v = vals[model] ?? 0;
      if (v > 0) lines.push(`${model} ${spec.fmtValue(v)}`);
    }
    out.push(
      `<rect class="col${sel}" data-t="${m.t}" x="${(LEFT + i * slot).toFixed(1)}" y="${TOP}" width="${slot.toFixed(1)}" height="${plotH}"><title>${esc(lines.join("\n"))}</title></rect>`,
    );
  });
  out.push("</svg>");
  box.innerHTML = out.join("");
}

const costSpec = (): ChartSpec => ({
  box: $<HTMLElement>("chart"),
  label: "Cost per minute, last 60 minutes, by model",
  values: costsOf,
  steps: USD_STEPS,
  fmtTick: (v, step) => `$${v.toFixed(Number.isInteger(step) ? 0 : 2)}`, // 0.5 steps need two decimals
  fmtValue: usd,
});

const tokenSpec = (): ChartSpec => ({
  box: $<HTMLElement>("tokChart"),
  label: `Tokens per minute (${TOKEN_KIND_LABELS[tokenKind].toLowerCase()}), last 60 minutes, by model`,
  values: (m) => minuteTokens(m, tokenKind),
  steps: TOKEN_STEPS,
  fmtTick: (v) => tickTokens(v),
  fmtValue: tokens,
});

function renderChart(s: LiveSnapshot): void {
  drawStacked(costSpec(), s);
}

function renderTokens(s: LiveSnapshot): void {
  drawStacked(tokenSpec(), s);
  renderTokReadout(s);
}

function renderReadout(s: LiveSnapshot): void {
  const el = $<HTMLElement>("readout");
  const m = s.perMinute.find((x) => x.t === selectedT);
  if (!m) {
    el.textContent = "";
    return;
  }
  const rows = Object.entries(m.byModel).sort((a, b) => b[1].cost - a[1].cost);
  if (rows.length === 0) {
    el.innerHTML = `<strong>${hhmm(m.t)}</strong> · no activity`;
    return;
  }
  const total = rows.reduce((acc, [, v]) => acc + v.cost, 0);
  const lines = rows.map(
    ([model, v]) =>
      `<span class="rrow"><i class="sw" style="background:${colorOf(model)}"></i>${esc(model)} ${usd(v.cost)}` +
      ` · out ${tokens(v.out)} · in ${tokens(v.in)} · cache write ${tokens(v.cacheWrite)} · read ${tokens(v.cacheRead)}</span>`,
  );
  el.innerHTML = `<strong>${hhmm(m.t)}</strong> · ${usd(total)}<br>${lines.join("<br>")}`;
}

// Per-model token counts for the selected minute and the selected kind.
function renderTokReadout(s: LiveSnapshot): void {
  const el = $<HTMLElement>("tokReadout");
  const m = s.perMinute.find((x) => x.t === selectedT);
  if (!m) {
    el.textContent = "";
    return;
  }
  const label = TOKEN_KIND_LABELS[tokenKind].toLowerCase();
  const rows = Object.entries(minuteTokens(m, tokenKind))
    .filter(([, v]) => v > 0)
    .sort((a, b) => b[1] - a[1]);
  if (rows.length === 0) {
    el.innerHTML = `<strong>${hhmm(m.t)}</strong> · no ${esc(label)} tokens`;
    return;
  }
  const total = minuteTokenTotal(m, tokenKind);
  const lines = rows.map(
    ([model, v]) =>
      `<span class="rrow"><i class="sw" style="background:${colorOf(model)}"></i>${esc(model)} ${tokens(v)}</span>`,
  );
  el.innerHTML = `<strong>${hhmm(m.t)}</strong> · ${tokens(total)} ${esc(label)} tokens<br>${lines.join("<br>")}`;
}

// ---- Commands panel: live Bash stats (snapshot.bash, see src/bashstats.ts) ----

type SnapWithBash = LiveSnapshot & { bash?: LiveBashStats };

// The Bash stats of a snapshot; undefined when the server sends none, and then nothing is drawn.
function bashOf(s: LiveSnapshot): LiveBashStats | undefined {
  return (s as SnapWithBash).bash ?? undefined;
}

// "Copy for investigation": the copied group key shows "Copied" for COPIED_MS. The state lives outside the
// panel HTML, so a re-render inside that window keeps the label.
const COPIED_MS = 2000;
let copiedKey: string | null = null;
let copiedTimer: ReturnType<typeof setTimeout> | undefined;

const BASH_CHIP_TITLE = "share of this session's active time with at least one Bash command running";
const BASH_STALLED_NOTE = "These ran past their timeout, probably machine sleep or a stall. They are left out of totals.";
const BASH_SLOWEST_SHOWN = 10;

// The session row's chip. Omitted when there is no entry for the session or its Bash time is zero.
function bashChip(id: string): string {
  const st = bashNow?.perSession[id];
  if (!st || !(st.bashMs > 0)) return "";
  return `<span class="bash-chip" title="${esc(BASH_CHIP_TITLE)}">bash ${Math.round(st.busyPct)}% · ${fmtBashMs(st.bashMs)}</span>`;
}

// Who ran a call: "main", or "executor <subagent type>" when the snapshot names that agent, else its short id.
function agentName(c: BashCall, s: LiveSnapshot): string {
  if (c.agentId === null) return "main";
  const x = s.sessions.find((y) => y.id === c.sessionId);
  const hit = x?.activeSubagents.find((a) => a.id === c.agentId) ?? x?.branches.branches.find((b) => b.id === c.agentId);
  return `executor ${hit?.agentType ?? c.agentId.slice(0, 8)}`;
}

// One call row. A capped call reads as a floor with the time-limit wording, never as an exact time.
// opts.noTitle leaves out the session title (the card's Bash list already sits under its title).
function callHtml(c: BashCall, s: LiveSnapshot, titles: Map<string, string>, opts: { noTitle?: boolean } = {}): string {
  const dur = c.capped ? `≥ ${fmtBashMs(c.ms)} (hit time limit)` : fmtBashMs(c.ms);
  const who = agentName(c, s);
  const where = opts.noTitle ? who : `${titles.get(c.sessionId) ?? c.sessionId.slice(0, 8)} · ${who}`;
  const wait = c.kind === "wait" ? ` · waiting on ${c.waitsOn ?? "an unattributed launch"}` : "";
  const err = c.isError ? ` <span class="bash-err">error</span>` : "";
  const oneLine = c.cmd.replace(/\s+/g, " ");
  return (
    `<li class="bash-call">` +
    `<div class="bash-call-top"><span class="mono bash-dur">${esc(dur)}</span>` +
    `<span class="bash-ckey">${esc(c.key)}</span>${err}</div>` +
    `<code class="bash-cmd" title="${esc(c.cmd)}">${esc(shorten(oneLine, 140))}</code>` +
    `<div class="muted small bash-where">${esc(where)}${esc(wait)}</div>` +
    `</li>`
  );
}

// One command key: a bar of run and wait time on the scale of the largest group, then the counts.
// index is the group's place in the snapshot: the copy button carries it, never the key or command text.
function groupHtml(g: BashGroup, max: number, index: number): string {
  const runW = max > 0 ? (g.runMs / max) * 100 : 0;
  const waitW = max > 0 ? (g.waitMs / max) * 100 : 0;
  const plural = (n: number, word: string): string => `${n} ${word}${n === 1 ? "" : "s"}`;
  const parts = [plural(g.count, "run"), `p50 ${fmtBashMs(g.p50)}`, `max ${fmtBashMs(g.max)}`, plural(g.errors, "error")];
  if (g.capped > 0) parts.push(`${g.capped} hit time limit`);
  const split = `running ${fmtBashMs(g.runMs)} · waiting on it ${fmtBashMs(g.waitMs)}`;
  const copy =
    g.key === UNATTRIBUTED
      ? ""
      : `<button type="button" class="bash-copy" data-copy-group="${index}">${
          copiedKey === g.key ? "Copied" : "Copy for investigation"
        }</button>`;
  return (
    `<div class="bash-group" title="${esc(g.sample)}">` +
    `<div class="bash-head"><span class="bash-key">${esc(g.key)}</span>` +
    `<span class="bash-total mono">${fmtBashMs(g.totalMs)}</span></div>` +
    `<div class="bash-bar" title="${esc(split)}"><i class="bash-seg-run" style="width:${runW.toFixed(2)}%"></i>` +
    `<i class="bash-seg-wait" style="width:${waitW.toFixed(2)}%"></i></div>` +
    `<div class="bash-foot"><div class="muted small bash-meta">${esc(parts.join(" · "))}</div>${copy}</div>` +
    `</div>`
  );
}

// The unattributed wait group: its total wait time and a plain explanation. No runs, no copy button, and its
// bar is clamped to the full width so a large value cannot squash the script bars.
function unattributedHtml(g: BashGroup, max: number): string {
  const note = "waiting that couldn't be tied to a script";
  const waitW = max > 0 ? Math.min(100, (g.waitMs / max) * 100) : 100;
  return (
    `<div class="bash-group bash-unattributed">` +
    `<div class="bash-head"><span class="bash-key">${esc(g.key)}</span>` +
    `<span class="bash-total mono">${fmtBashMs(g.waitMs)}</span></div>` +
    `<div class="bash-bar" title="${esc(note)}"><i class="bash-seg-wait" style="width:${waitW.toFixed(2)}%"></i></div>` +
    `<div class="bash-foot"><div class="muted small bash-meta">${esc(note)}</div></div>` +
    `</div>`
  );
}

// Script groups first, scaled to the largest of them; the unattributed group comes last. Each script row keeps
// its index in the snapshot's groups, which its copy button carries.
function groupsHtml(groups: BashGroup[]): string {
  if (groups.length === 0) return `<p class="muted">No Bash calls in the last 24 h.</p>`;
  const scripts = groups.map((g, i) => ({ g, i })).filter((x) => x.g.key !== UNATTRIBUTED);
  const unattributed = groups.find((g) => g.key === UNATTRIBUTED);
  const max = Math.max(0, ...scripts.map((x) => x.g.totalMs));
  const legend =
    `<div class="bash-legend small muted"><span><i class="sw bash-seg-run"></i>running</span>` +
    `<span><i class="sw bash-seg-wait"></i>waiting on it</span></div>`;
  const rows = scripts.map((x) => groupHtml(x.g, max, x.i)).join("");
  return legend + rows + (unattributed ? unattributedHtml(unattributed, max) : "");
}

// Fallback when the clipboard is unavailable or refuses: the text sits in a selected read-only textarea
// in a box outside the panel's HTML, so the panel's re-render does not remove it.
function showCopyFallback(text: string): void {
  const box = $<HTMLElement>("bashCopy");
  box.replaceChildren();
  const note = document.createElement("p");
  note.className = "muted small bash-note";
  note.textContent = "Copying is not available here. The text is selected below: copy it by hand.";
  const area = document.createElement("textarea");
  area.className = "bash-copy-text";
  area.readOnly = true;
  area.rows = 10;
  area.value = text;
  const hide = document.createElement("button");
  hide.type = "button";
  hide.className = "bash-copy-hide";
  hide.textContent = "Hide";
  hide.addEventListener("click", () => {
    box.hidden = true;
    box.replaceChildren();
  });
  box.append(note, area, hide);
  box.hidden = false;
  area.focus();
  area.select();
}

// Shows "Copied" for the group and re-renders; clears the label after COPIED_MS.
function markCopied(key: string): void {
  copiedKey = key;
  if (copiedTimer !== undefined) clearTimeout(copiedTimer);
  copiedTimer = setTimeout(() => {
    copiedKey = null;
    copiedTimer = undefined;
    if (snap) renderBash(snap);
  }, COPIED_MS);
  if (snap) renderBash(snap);
}

// Builds the prompt from the latest snapshot at click time and copies it.
function copyInvestigation(btn: HTMLElement): void {
  const g = snap ? bashOf(snap)?.groups[Number(btn.dataset.copyGroup)] : undefined;
  if (!g || g.key === UNATTRIBUTED) return;
  const text = investigationPrompt(g);
  const clip = typeof navigator !== "undefined" ? navigator.clipboard : undefined;
  if (!clip || typeof clip.writeText !== "function") {
    showCopyFallback(text);
    return;
  }
  let written: Promise<void>;
  try {
    written = clip.writeText(text);
  } catch {
    showCopyFallback(text);
    return;
  }
  written.then(
    () => {
      $<HTMLElement>("bashCopy").hidden = true;
      markCopied(g.key);
    },
    () => showCopyFallback(text),
  );
}

function slowestHtml(calls: BashCall[], s: LiveSnapshot, titles: Map<string, string>): string {
  if (calls.length === 0) return "";
  const rows = calls
    .slice(0, BASH_SLOWEST_SHOWN)
    .map((c) => callHtml(c, s, titles))
    .join("");
  return `<h3 class="bash-sub">Slowest calls</h3><ul class="bash-list">${rows}</ul>`;
}

// Collapsed to one line with a count; the note and the list show only while it is expanded.
function stalledHtml(calls: BashCall[], s: LiveSnapshot, titles: Map<string, string>): string {
  const n = calls.length;
  const label = `Stalled / clock gap · ${n} call${n === 1 ? "" : "s"}, left out of totals`;
  const head =
    `<button type="button" class="bash-toggle" aria-expanded="${String(stalledOpen)}">` +
    `${stalledOpen ? "▾" : "▸"} ${esc(label)}</button>`;
  if (!stalledOpen) return head;
  const rows = calls.map((c) => callHtml(c, s, titles)).join("");
  return `${head}<p class="muted small bash-note">${esc(BASH_STALLED_NOTE)}</p><ul class="bash-list">${rows}</ul>`;
}

function renderBash(s: LiveSnapshot): void {
  const st = bashOf(s);
  $<HTMLElement>("bashPanel").hidden = !st;
  if (!st) {
    bashHtml = "";
    $<HTMLElement>("bash").innerHTML = "";
    return;
  }
  const titles = new Map(s.sessions.map((x) => [x.id, x.title] as const));
  let html = groupsHtml(st.groups) + slowestHtml(st.slowest, s, titles);
  if (st.stalled.length > 0) html += stalledHtml(st.stalled, s, titles);
  // Rebuilt only when the HTML changed, so an unchanged panel keeps its hover and focus.
  if (html === bashHtml) return;
  bashHtml = html;
  $<HTMLElement>("bash").innerHTML = html;
}

function parseCard(html: string): HTMLElement {
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  return tpl.content.firstElementChild as HTMLElement;
}

// Only a card whose HTML changed is replaced, so a click or keyboard focus on an unchanged card
// survives the snapshot. A card under a press (see held) is not replaced until the press ends. Nodes are moved to match the snapshot order, and gone sessions are removed.
function renderCards(s: LiveSnapshot): void {
  const grid = $<HTMLElement>("cards");
  if (s.sessions.length === 0) {
    grid.innerHTML = `<p class="muted">No session activity in the last 24 h.</p>`;
    cardEls.clear();
    cardHtmls.clear();
    cardOrder = [];
    return;
  }
  const wanted = new Set(s.sessions.map((x) => x.id));
  for (const [id, el] of cardEls) {
    if (wanted.has(id)) continue;
    el.remove();
    cardEls.delete(id);
    cardHtmls.delete(id);
  }
  // A focused subagent toggle or title link is replaced with its card; focus goes back to the
  // matching element in the new card.
  let refocus: { id: string; sel: string } | null = null;
  // The order from the last snapshot is kept; sessions not seen before go on top (see stableOrder).
  cardOrder = stableOrder(cardOrder, s.sessions);
  const byId = new Map(s.sessions.map((x) => [x.id, x] as const));
  const ordered = cardOrder.map((id) => byId.get(id)!);
  // Scroll positions of each replaced task and Bash panel, put back after the cards are placed.
  const keepScroll = new Map<string, Map<string, number>>();
  ordered.forEach((x, idx) => {
    const html = cardHtml(x, s.now, s);
    let el = cardEls.get(x.id);
    if (!el) {
      el = parseCard(html);
      cardEls.set(x.id, el);
      cardHtmls.set(x.id, html);
    } else if (cardHtmls.get(x.id) !== html && held?.id !== x.id) {
      const active = document.activeElement as HTMLElement | null;
      const focusSel = active && el.contains(active) && (active.tagName === "BUTTON" || active.tagName === "A") ? focusSelectorOf(active) : null;
      if (focusSel) refocus = { id: x.id, sel: focusSel };
      const scrolls = new Map<string, number>();
      for (const sel of [".card-tasks", ".card-bash"]) {
        const panel = el.querySelector<HTMLElement>(sel);
        if (panel) scrolls.set(sel, panel.scrollTop);
      }
      keepScroll.set(x.id, scrolls);
      const fresh = parseCard(html);
      el.replaceWith(fresh);
      el = fresh;
      cardEls.set(x.id, el);
      // Recorded only for the DOM that was built: a held card keeps its old html here, so the
      // release re-render sees the difference.
      cardHtmls.set(x.id, html);
    }
    const at = grid.children[idx];
    if (at !== el) grid.insertBefore(el, at ?? null);
  });
  // Anything else in the grid (the empty-state message) goes after the cards.
  const current = new Set<Element>(cardEls.values());
  for (const child of [...grid.children]) if (!current.has(child)) child.remove();
  // Every card built here starts with an empty last-activity text. Fill it now, so a re-render
  // from the kind chart or a toggle does not leave it blank until the next one-second tick.
  for (const [id, scrolls] of keepScroll) {
    for (const [sel, top] of scrolls) {
      const panel = cardEls.get(id)?.querySelector<HTMLElement>(sel);
      if (panel) panel.scrollTop = top;
    }
  }
  tick();
  if (refocus) {
    const r: { id: string; sel: string } = refocus;
    cardEls.get(r.id)?.querySelector<HTMLElement>(r.sel)?.focus({ preventScroll: true });
  }
}

// The selector that finds the same control in a rebuilt card: the subagent toggle or the title link.
function focusSelectorOf(el: HTMLElement): string | null {
  if (el.classList.contains("subs-toggle")) return ".subs-toggle";
  if (el.classList.contains("card-link")) return ".card-link";
  if (el.classList.contains("tasks-toggle")) return ".tasks-toggle";
  if (el.classList.contains("bash-row-toggle")) return ".bash-row-toggle";
  return null;
}

// One stacked bar of a session's by-model split. Segments keep the server order (cost descending),
// widths are shares of the bar's total, and a zero total leaves an empty grey track.
function shareBar(kind: string, total: number, totalText: string, parts: { model: string; value: number; text: string }[]): string {
  const segs =
    total > 0
      ? parts
          .filter((p) => p.value > 0)
          .map((p) => {
            const pct = (p.value / total) * 100;
            const desc = `${p.model} ${p.text} (${pct < 1 ? "<1" : Math.round(pct)}%)`;
            return (
              `<span class="share-seg" role="img" aria-label="${esc(desc)}" title="${esc(desc)}" ` +
              `style="width:${pct.toFixed(2)}%;background:${colorOf(p.model)}"></span>`
            );
          })
          .join("")
      : "";
  return (
    `<div class="bar-row"><span class="bar-label muted small">${kind}</span>` +
    `<div class="share-track">${segs}</div><span class="bar-total mono">${esc(totalText)}</span></div>`
  );
}

// Branch graph for a session row. Built from the snapshot alone (its branches and the server clock
// rounded down to the minute, see branchesSvg), so it changes at most once a minute, never on the
// one-second tick.
const BR_W = 400; // viewBox width
const BR_PITCH = 6; // px between lanes
const BR_H = 2 * 3 * BR_PITCH + 8; // 44: three lanes each side, plus margin
const BR_CURVE = 6; // horizontal extent of the fork and merge curves
const BR_WINDOW_MS = 8 * 3_600_000; // the branch graph shows at most the last 8 h
const BR_BREAK_PX = 0.03 * AXIS_W; // width of a compressed idle gap, BREAK_FRAC in livebranches.ts

function durText(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${pad(s % 60)}s`;
  return `${Math.floor(m / 60)}h ${pad(m % 60)}m`;
}

// Turn-based share: main turns that ran while a subagent was working (agentic) and the rest (talk).
function branchShare(b: LiveBranches): { p: number; q: number } | null {
  if (b.mainTurns <= 0) return null;
  const p = Math.min(100, Math.round((b.agenticTurns / b.mainTurns) * 100));
  return { p, q: 100 - p };
}

// The model most subagents ran on (the first one to reach the top count); the agentic segment uses it.
function branchModel(b: LiveBranches): string | undefined {
  const count = new Map<string, number>();
  let best: string | undefined;
  let bestN = 0;
  for (const br of b.branches) {
    if (!br.model) continue;
    const n = (count.get(br.model) ?? 0) + 1;
    count.set(br.model, n);
    if (n > bestN) {
      best = br.model;
      bestN = n;
    }
  }
  return best;
}

// Visible header text, shown after the ratio bar. The full "Branches · …" wording is the tooltip.
function branchHeader(x: LiveSession): string {
  const b = x.branches;
  const n = b.branches.length;
  const share = branchShare(b);
  const mix = share ? `agentic ${share.p}% · talk ${share.q}%` : "agentic — · talk —";
  const folded = b.maxLane > 3 ? ` · +${b.maxLane - 3} lanes folded` : "";
  return `${n} sub${n === 1 ? "" : "s"} · ${mix}${folded}`;
}

// Two-segment ratio bar, 60x6 px: the agentic share in the subagents' model colour, the talk share
// in the main model's colour. Empty when there are no main turns.
function branchRatio(x: LiveSession): string {
  const b = x.branches;
  const share = branchShare(b);
  if (!share) return "";
  const agentic = branchModel(b);
  const agenticColor = agentic ? colorOf(agentic) : "var(--muted)";
  const talkColor = x.mainModel ? colorOf(x.mainModel) : "var(--grid)";
  const title = `${b.agenticTurns} of ${b.mainTurns} main turns ran while subagents were working`;
  return (
    `<span class="br-ratio" title="${esc(title)}"><i style="width:${share.p}%;background:${agenticColor}"></i>` +
    `<i style="width:${share.q}%;background:${talkColor}"></i></span>`
  );
}

function branchesSvg(x: LiveSession, now: number): string {
  const b = x.branches;
  const mid = BR_H / 2;
  // The clock is rounded down to the minute before it reaches the row HTML, so an unchanged session
  // rebuilds at most once a minute and keeps its focus and tooltips between snapshots.
  const axisNow = Math.floor(now / 60_000) * 60_000;
  // The axis runs to now while the session is recent, and to its last message once it is older.
  // The rounded clock can trail the last message by up to a minute, so the end never precedes it.
  const x1 = axisNow - b.end < 3_600_000 ? Math.max(axisNow, b.end) : b.end;
  // Only the last 8 h are drawn; an older start is clipped to the left edge (x0 > b.start).
  const x0 = Math.max(b.start, x1 - BR_WINDOW_MS);
  const clipped = x0 > b.start;
  // Long idle gaps are compressed to a fixed-width break; every x below goes through this mapper.
  const axis = compressAxis(b, x1, undefined, x0);
  const X = axis.x;
  const f = (n: number): string => n.toFixed(2);
  const trunkColor = x.mainModel ? colorOf(x.mainModel) : "var(--muted)";
  const out: string[] = [];
  out.push(
    `<line class="br-idle" x1="0" y1="${f(mid)}" x2="${BR_W}" y2="${f(mid)}" style="stroke:var(--grid)" ` +
      `stroke-width="1" vector-effect="non-scaling-stroke"/>`,
  );
  for (const bx of axis.breaks) {
    out.push(
      `<path class="br-break" d="M${f(bx - 3)} ${f(mid + 4)}L${f(bx - 1)} ${f(mid - 4)}M${f(bx + 1)} ${f(mid + 4)}L${f(bx + 3)} ${f(mid - 4)}" ` +
        `fill="none" stroke-width="1" style="stroke:var(--muted)" vector-effect="non-scaling-stroke"/>`,
    );
  }
  // A window that starts inside a long idle gap already has that gap's break at the left edge, centred
  // at BR_BREAK_PX / 2; the cut glyph would overlap it, so it is drawn only when no such break exists.
  const edgeBreak = axis.breaks.some((bx) => bx <= BR_BREAK_PX / 2 + 1e-6);
  if (clipped && !edgeBreak) {
    // Marks the cut at the left edge, in the same style as the idle breaks.
    out.push(
      `<path class="br-break" d="M1 ${f(mid + 4)}L3 ${f(mid - 4)}M5 ${f(mid + 4)}L7 ${f(mid - 4)}" ` +
        `fill="none" stroke-width="1" style="stroke:var(--muted)" vector-effect="non-scaling-stroke"/>`,
    );
  }
  for (const [a, c] of b.trunk) {
    if (c < x0) continue;
    let xa = X(a);
    let xc = X(c);
    if (xc - xa < 1.5) {
      xa = Math.min(xa, BR_W - 1.5);
      xc = xa + 1.5;
    }
    out.push(
      `<line class="br-trunk" x1="${f(xa)}" y1="${f(mid)}" x2="${f(xc)}" y2="${f(mid)}" ` +
        `style="stroke:${trunkColor}" stroke-width="2.5" vector-effect="non-scaling-stroke"/>`,
    );
  }
  for (const br of b.branches) {
    if (!br.active && br.merge < x0) continue;
    const fx = X(br.fork);
    const mx = X(br.merge);
    const ly = mid - br.lane * BR_PITCH;
    const color = br.model ? colorOf(br.model) : "var(--muted)";
    const w = mx - fx;
    let d: string;
    let end = "";
    if (w < 2 * BR_CURVE) {
      // Too short for the curves: a straight vertical tick at the middle of the branch.
      const cx = (fx + mx) / 2;
      d = `M${f(cx)} ${f(mid)}L${f(cx)} ${f(ly)}`;
      if (br.active) end = `<circle class="br-end" cx="${f(cx)}" cy="${f(ly)}" r="2" style="fill:${color}"/>`;
    } else if (br.active) {
      // Still running: leaves the trunk, runs flat, and ends at its lane.
      d =
        `M${f(fx)} ${f(mid)}C${f(fx + BR_CURVE / 2)} ${f(mid)} ${f(fx + BR_CURVE / 2)} ${f(ly)} ${f(fx + BR_CURVE)} ${f(ly)}` +
        `L${f(mx)} ${f(ly)}`;
      end = `<circle class="br-end" cx="${f(mx)}" cy="${f(ly)}" r="2" style="fill:${color}"/>`;
    } else {
      d =
        `M${f(fx)} ${f(mid)}C${f(fx + BR_CURVE / 2)} ${f(mid)} ${f(fx + BR_CURVE / 2)} ${f(ly)} ${f(fx + BR_CURVE)} ${f(ly)}` +
        `L${f(mx - BR_CURVE)} ${f(ly)}C${f(mx - BR_CURVE / 2)} ${f(ly)} ${f(mx - BR_CURVE / 2)} ${f(mid)} ${f(mx)} ${f(mid)}`;
    }
    const title = `${br.label} · ${br.model ?? "—"} · ${durText(br.merge - br.fork)}`;
    out.push(
      `<path class="br-branch" d="${d}" fill="none" stroke-width="1.5" style="stroke:${color}" ` +
        `vector-effect="non-scaling-stroke"><title>${esc(title)}</title></path>${end}`,
    );
  }
  const share = branchShare(b);
  const label =
    `Branches: ${b.branches.length} subagents, ${share ? `agentic ${share.p}%` : "no activity"}` +
    (clipped ? ", last 8 h" : "");
  return (
    `<svg class="branches" viewBox="0 0 ${BR_W} ${BR_H}" preserveAspectRatio="none" role="img" ` +
    `aria-label="${esc(label)}">${out.join("")}</svg>`
  );
}

function branchesBlock(x: LiveSession, now: number): string {
  const head = branchHeader(x);
  return (
    `<div class="card-branches"><div class="br-head muted small">${branchRatio(x)}` +
    `<span class="br-text" title="${esc(`Branches · ${head}`)}">${esc(head)}</span></div>` +
    `${branchesSvg(x, now)}</div>`
  );
}

const TASK_STATUS_LABEL: Record<LiveTask["status"], string> = {
  pending: "pending",
  in_progress: "in progress",
  completed: "done",
};

// The expanded task panel. It depends on the fetched data only (never on the snapshot time): the
// "updated" text is a span that tick() fills in.
function tasksBlock(id: string): string {
  const list = tasksBySession.get(id);
  if (!list) {
    const msg = tasksFailed.has(id) ? "Could not load tasks." : "Loading tasks…";
    return `<div class="card-tasks"><p class="muted small">${msg}</p></div>`;
  }
  if (list.length === 0) {
    return `<div class="card-tasks"><p class="muted small">No tasks recorded for this session.</p></div>`;
  }
  const count = (st: LiveTask["status"]): number => list.filter((t) => t.status === st).length;
  const byId = new Map(list.map((t) => [t.id, t] as const));
  // Unfinished tasks first, then completed (newest first); see src/taskorder.ts.
  const items = orderTasksForDisplay(list).map((t) => {
    // Blockers count only when they are in this list and not yet completed.
    const blockers = t.blockedBy.filter((b) => {
      const dep = byId.get(b);
      return dep !== undefined && dep.status !== "completed";
    });
    const meta = [
      t.owner ? `owner ${esc(t.owner)}` : "",
      blockers.length > 0 ? `blocked by ${blockers.map((b) => `#${esc(b)}`).join(", ")}` : "",
      `<span class="task-ago" data-updated="${t.updatedMs}"></span>`,
    ]
      .filter((s) => s !== "")
      .join(" · ");
    const desc = t.description ? ` title="${esc(t.description)}"` : "";
    return (
      `<li class="task task-${esc(t.status)}">` +
      `<span class="task-chip">${TASK_STATUS_LABEL[t.status]}</span> ` +
      `<span class="task-id">#${esc(t.id)}</span> ` +
      `<span class="task-subject"${desc}>${esc(t.subject)}</span> ` +
      `<span class="task-meta muted">${meta}</span></li>`
    );
  });
  const n = list.length;
  const head =
    `${n} task${n === 1 ? "" : "s"} · ${count("in_progress")} in progress · ` +
    `${count("pending")} pending · ${count("completed")} done`;
  return `<div class="card-tasks"><p class="tasks-head muted small">${head}</p><ul class="tasks">${items.join("")}</ul></div>`;
}

// The expanded Bash list: the session's longest Bash calls (at most BASH_TOP_N), longest first. Like
// tasksBlock it never depends on s.now, so an unchanged card is not rebuilt.
function bashRowBlock(id: string, s: LiveSnapshot): string {
  const list = bashBySession.get(id);
  if (!list) {
    const msg = bashFailed.has(id) ? "Could not load Bash calls." : "Loading Bash calls…";
    return `<div class="card-bash"><p class="muted small">${msg}</p></div>`;
  }
  if (list.length === 0) {
    return `<div class="card-bash"><p class="muted small">No Bash calls in the last 24 h.</p></div>`;
  }
  // The list is already sorted longest first and capped at BASH_TOP_N (see fetchBashTop).
  const n = list.length;
  const head = `${n} longest Bash call${n === 1 ? "" : "s"} in the last 24 h`;
  const rows = list.map((c) => callHtml(c, s, new Map(), { noTitle: true })).join("");
  return `<div class="card-bash"><p class="bash-top-head muted small">${head}</p><ol class="bash-top">${rows}</ol></div>`;
}

function cardHtml(x: LiveSession, now: number, s: LiveSnapshot): string {
  const hasMain = x.mainTurns > 0;
  const pct = Math.min(100, (x.mainCtx / CTX_LIMIT) * 100);
  const level = x.mainCtx > 185_000 ? " red" : x.mainCtx > 150_000 ? " amber" : "";
  // The gauge is filled with the main model's colour; without a main model it keeps the CSS default.
  const gaugeStyle = `width:${pct.toFixed(1)}%` + (x.mainModel ? `;background:${colorOf(x.mainModel)}` : "");
  const subs = x.activeSubagents
    .map(
      (a) =>
        `<li><span class="sub-label">${esc(shorten(a.label, 70))}</span> ` +
        `<span class="muted">${esc(a.model ?? "—")}</span> <span class="mono">${kTok(a.ctx)}</span> ` +
        `<span class="mono">${tokShort(tokensOf(a.tokens, tokenKind))} tok</span></li>`,
    )
    .join("");
  const counts = `${x.mainTurns} turns · ${x.subagentCount} subagents`;
  // Two stacked bars: cost and tokens (of the selected kind), each split by model with the
  // same colours as the per-minute charts. Their segment sums equal costToday and tokToday.
  const tokTotal = tokensOf(x.tokToday, tokenKind);
  const bars =
    shareBar(
      "cost",
      x.costToday,
      usd(x.costToday),
      x.byModel.map((b) => ({ model: b.model, value: b.cost, text: usd(b.cost) })),
    ) +
    shareBar(
      "tokens",
      tokTotal,
      `${tokShort(tokTotal)} tok`,
      x.byModel.map((b) => {
        const v = tokensOf(b.tokens, tokenKind);
        return { model: b.model, value: v, text: `${tokShort(v)} tok` };
      }),
    );
  const figures =
    `<div class="money"><span>today <b>${usd(x.costToday)}</b></span>` +
    `<span>last hour <b>${usd(x.costLastHour)}</b></span>` +
    `<span>out/$ <b>${fmtOutPerUsd(outPerUsd(x.tokToday.out, x.costToday))}</b></span>${bashChip(x.id)}</div>`;
  // Active subagents fold into one line; the list shows only while this session is expanded.
  const nSubs = x.activeSubagents.length;
  const subsOn = nSubs > 0 && subsOpen.has(x.id);
  // The toggle sits under the title line; the expanded list is a full-width row below the figures.
  const toggle =
    nSubs === 0
      ? ""
      : `<button type="button" class="subs-toggle" aria-expanded="${String(subsOn)}">` +
        `${subsOn ? "▾" : "▸"} ${nSubs} active subagent${nSubs === 1 ? "" : "s"}</button>`;
  const subsBlock = subsOn ? `<div class="card-subs"><ul class="subs">${subs}</ul></div>` : "";
  // The task toggle is always shown; the full task list is a full-width row under the card.
  const tasksOn = tasksOpen.has(x.id);
  const tasksToggle =
    `<button type="button" class="tasks-toggle" aria-expanded="${String(tasksOn)}">` +
    `${tasksOn ? "▾" : "▸"} tasks</button>`;
  const tasksPanel = tasksOn ? tasksBlock(x.id) : "";
  // The bash toggle is always shown, right after the tasks toggle; its list is a full-width row below the tasks.
  const bashRowOn = bashRowOpen.has(x.id);
  const bashToggle =
    `<button type="button" class="bash-row-toggle" aria-expanded="${String(bashRowOn)}">` +
    `${bashRowOn ? "▾" : "▸"} bash</button>`;
  const bashPanel = bashRowOn ? bashRowBlock(x.id, s) : "";
  const modelFull = x.mainModel ?? "main";
  const modelShort = modelFull.replace(/^claude-/, "");
  return (
    `<div class="card" data-id="${esc(x.id)}" data-last="${x.lastActivity}">` +
    `<span class="dot" aria-hidden="true"></span>` +
    `<div class="card-main">` +
    `<a class="card-link" href="/?session=${encodeURIComponent(x.id)}&amp;live=1"><span class="ctitle" title="${esc(x.title)}">${esc(x.title)}</span></a>` +
    `<div class="muted small card-meta">${esc(x.projectDir)} · <span class="ago"></span> · ${esc(counts)}</div>` +
    `<div class="card-toggles">${tasksToggle}${bashToggle}${toggle}</div>` +
    `</div>` +
    branchesBlock(x, now) +
    `<div class="card-ctx">` +
    `<div class="ctxrow"><span title="${esc(modelFull)}">${esc(modelShort)}</span>` +
    `<span class="mono${level}"${hasMain ? ` title="${kTok(x.mainCtx)} of 200k context used"` : ""}>${hasMain ? `${Math.round(pct)}%` : "—"}</span></div>` +
    `<div class="gauge"><i style="${gaugeStyle}"></i></div>` +
    `</div>` +
    `<div class="card-figs">${figures}<div class="card-bars">${bars}</div></div>` +
    subsBlock +
    tasksPanel +
    bashPanel +
    `</div>`
  );
}

// Keeps "last activity" text and the live marker current between snapshots.
function tick(): void {
  const now = Date.now() + serverOffset;
  document.querySelectorAll<HTMLElement>(".card[data-last]").forEach((el) => {
    const sec = (now - Number(el.dataset.last)) / 1000;
    el.classList.toggle("is-live", sec < LIVE_SEC);
    const ago = el.querySelector(".ago");
    if (ago) ago.textContent = `last activity ${agoText(sec)}`;
  });
  document.querySelectorAll<HTMLElement>(".task-ago[data-updated]").forEach((el) => {
    el.textContent = `updated ${agoText((now - Number(el.dataset.updated)) / 1000)}`;
  });
}

function setConn(ok: boolean): void {
  $<HTMLElement>("conn").className = `conn ${ok ? "ok" : "off"}`;
  $<HTMLElement>("connText").textContent = ok ? "connected" : "reconnecting…";
}

// Hovering or tapping a minute on either chart selects it on both.
function selectMinute(target: EventTarget | null): void {
  const el = (target as Element | null)?.closest?.("[data-t]");
  if (!el || !snap) return;
  const t = Number(el.getAttribute("data-t"));
  if (t === selectedT) return;
  selectedT = t;
  document.querySelectorAll<Element>(".chart .col").forEach((c) => {
    c.classList.toggle("sel", Number(c.getAttribute("data-t")) === selectedT);
  });
  renderReadout(snap);
  renderTokReadout(snap);
}

function updateKindButtons(): void {
  document.querySelectorAll<HTMLButtonElement>("#tokKind button[data-kind]").forEach((b) => {
    b.setAttribute("aria-pressed", String(b.dataset.kind === tokenKind));
  });
}

function render(s: LiveSnapshot): void {
  snap = s;
  bashNow = bashOf(s);
  registerModels(s);
  // The selected minute can leave the 60-minute window; then fall back to the newest minute.
  if (selectedT !== null && !s.perMinute.some((m) => m.t === selectedT)) selectedT = null;
  if (selectedT === null && s.perMinute.length > 0) selectedT = s.perMinute[s.perMinute.length - 1].t;
  renderTotals(s);
  renderLegend();
  renderChart(s);
  renderTokens(s);
  renderReadout(s);
  renderCards(s);
  renderBash(s);
  refreshOpenTasks(s);
  refreshOpenBash(s);
  tick();
}

function connect(): void {
  const es = new EventSource("/api/live/stream");
  es.addEventListener("snapshot", (ev) => {
    const s = JSON.parse((ev as MessageEvent<string>).data) as LiveSnapshot;
    serverOffset = s.now - Date.now();
    setConn(true);
    render(s);
  });
  es.onopen = () => setConn(true);
  // EventSource reconnects on its own; the dot goes grey until a snapshot arrives again.
  es.onerror = () => setConn(false);
}

const chartEl = $<HTMLElement>("chart");
const tokChartEl = $<HTMLElement>("tokChart");
for (const el of [chartEl, tokChartEl]) {
  el.addEventListener("pointerover", (e) => selectMinute(e.target));
  el.addEventListener("pointerdown", (e) => selectMinute(e.target));
}

$<HTMLElement>("tokKind").addEventListener("click", (e) => {
  const btn = (e.target as Element | null)?.closest?.("button[data-kind]") as HTMLButtonElement | null;
  const k = btn?.dataset.kind;
  if (!isTokenKind(k) || k === tokenKind) return;
  tokenKind = k;
  saveTokenKind(k);
  updateKindButtons();
  if (snap) {
    renderTokens(snap);
    renderCards(snap); // token-mode cards show the newly selected kind
  }
});
updateKindButtons();

let lastWidth = 0;
const redraw = (): void => {
  if (!snap || chartEl.clientWidth === lastWidth) return;
  lastWidth = chartEl.clientWidth;
  renderChart(snap);
  renderTokens(snap);
};
if (typeof ResizeObserver !== "undefined") {
  const ro = new ResizeObserver(redraw);
  ro.observe(chartEl);
  ro.observe(tokChartEl);
} else {
  window.addEventListener("resize", redraw);
}

function setSubsOpen(id: string, open: boolean, keyboard: boolean): void {
  if (subsOpen.has(id) === open) return;
  if (open) subsOpen.add(id);
  else subsOpen.delete(id);
  saveSubsOpen();
  if (snap) renderCards(snap);
  // A keyboard press replaces the subagent toggle it came from, so put focus back on the new one.
  if (keyboard) cardEls.get(id)?.querySelector<HTMLButtonElement>(".subs-toggle")?.focus();
}

// The session id of the card whose button (matched by selector) the event came from, or null.
function buttonCardId(e: Event, selector: string): string | null {
  const btn = (e.target as Element | null)?.closest?.(selector);
  const id = btn?.closest?.(".card")?.getAttribute("data-id");
  return btn && id ? id : null;
}

// Loads a session's task list. One request per session at a time, and a new one at most every
// TASKS_GAP_MS. A changed list re-renders the cards; a failed request keeps the last list.
async function fetchTasks(id: string): Promise<void> {
  const at = Date.now();
  if (tasksBusy.has(id) || at - (tasksFetchedAt.get(id) ?? 0) < TASKS_GAP_MS) return;
  tasksBusy.add(id);
  tasksFetchedAt.set(id, at);
  try {
    const res = await fetch(`/api/live/tasks?session=${encodeURIComponent(id)}`, { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const body = (await res.json()) as { tasks?: LiveTask[] };
    const next = Array.isArray(body.tasks) ? body.tasks : [];
    const prev = tasksBySession.get(id);
    const wasFailed = tasksFailed.delete(id);
    if (prev === undefined || wasFailed || JSON.stringify(prev) !== JSON.stringify(next)) {
      tasksBySession.set(id, next);
      if (snap) renderCards(snap);
    }
  } catch {
    // Keeps the last list. With none yet, the panel says it could not load.
    if (!tasksBySession.has(id) && !tasksFailed.has(id)) {
      tasksFailed.add(id);
      if (snap) renderCards(snap);
    }
  } finally {
    tasksBusy.delete(id);
  }
}

// Fetches the open task lists of the sessions in a snapshot (on each snapshot and on a timer).
function refreshOpenTasks(s: LiveSnapshot): void {
  const live = new Set(s.sessions.map((x) => x.id));
  for (const id of tasksOpen) if (live.has(id)) void fetchTasks(id);
}

function setTasksOpen(id: string, open: boolean, keyboard: boolean): void {
  if (tasksOpen.has(id) === open) return;
  if (open) tasksOpen.add(id);
  else tasksOpen.delete(id);
  saveTasksOpen();
  if (open) void fetchTasks(id);
  if (snap) renderCards(snap);
  // A keyboard press replaces the tasks toggle it came from, so put focus back on the new one.
  if (keyboard) cardEls.get(id)?.querySelector<HTMLButtonElement>(".tasks-toggle")?.focus();
}

// Loads a session's Bash list from /api/live/bash. Same rules as fetchTasks: one request per session
// at a time, one at most every TASKS_GAP_MS, a re-render only when the list changed, and a failed
// request keeps the last list.
async function fetchBashTop(id: string): Promise<void> {
  const at = Date.now();
  if (bashBusy.has(id) || at - (bashFetchedAt.get(id) ?? 0) < TASKS_GAP_MS) return;
  bashBusy.add(id);
  bashFetchedAt.set(id, at);
  try {
    const res = await fetch(`/api/live/bash?session=${encodeURIComponent(id)}`, { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const body = (await res.json()) as { calls?: BashCall[] };
    // The server sends them longest first already; sorting here too keeps the top ten right if it does not.
    const next = Array.isArray(body.calls) ? [...body.calls].sort((a, b) => b.ms - a.ms).slice(0, BASH_TOP_N) : [];
    const prev = bashBySession.get(id);
    const wasFailed = bashFailed.delete(id);
    if (prev === undefined || wasFailed || JSON.stringify(prev) !== JSON.stringify(next)) {
      bashBySession.set(id, next);
      if (snap) renderCards(snap);
    }
  } catch {
    // Keeps the last list. With none yet, the panel says it could not load.
    if (!bashBySession.has(id) && !bashFailed.has(id)) {
      bashFailed.add(id);
      if (snap) renderCards(snap);
    }
  } finally {
    bashBusy.delete(id);
  }
}

// Fetches the open Bash lists of the sessions in a snapshot (on each snapshot and on a timer).
function refreshOpenBash(s: LiveSnapshot): void {
  const live = new Set(s.sessions.map((x) => x.id));
  for (const id of bashRowOpen) if (live.has(id)) void fetchBashTop(id);
}

function setBashRowOpen(id: string, open: boolean, keyboard: boolean): void {
  if (bashRowOpen.has(id) === open) return;
  if (open) bashRowOpen.add(id);
  else bashRowOpen.delete(id);
  saveBashRowOpen();
  if (open) void fetchBashTop(id);
  if (snap) renderCards(snap);
  // A keyboard press replaces the bash toggle it came from, so put focus back on the new one.
  if (keyboard) cardEls.get(id)?.querySelector<HTMLButtonElement>(".bash-row-toggle")?.focus();
}

const cardsEl = $<HTMLElement>("cards");

// Ends the press: drops the hold and applies any newer HTML. The re-render runs as a macrotask so
// the click that follows pointerup is dispatched to the button before it is replaced.
function releaseHold(): void {
  if (!held) return;
  clearTimeout(held.timer);
  held = null;
  document.removeEventListener("pointerup", releaseHold);
  document.removeEventListener("pointercancel", releaseHold);
  document.removeEventListener("lostpointercapture", releaseHold);
  setTimeout(() => {
    if (snap) renderCards(snap);
  }, 0);
}

// A press on the subagent toggle holds its card. Touch scrolling starts a pointercancel, which ends the press
// with no click. Releasing outside the button also ends it, and the click then lands on the cards
// container, so no toggle happens. Nothing here calls preventDefault, so scrolling still works.
cardsEl.addEventListener("pointerdown", (e) => {
  if (e.pointerType === "mouse" && e.button !== 0) return;
  const id = buttonCardId(e, "button.subs-toggle") ?? buttonCardId(e, "button.tasks-toggle") ?? buttonCardId(e, "button.bash-row-toggle");
  if (!id) return;
  if (held) releaseHold();
  held = { id, timer: setTimeout(releaseHold, HOLD_MS) };
  document.addEventListener("pointerup", releaseHold);
  document.addEventListener("pointercancel", releaseHold);
  document.addEventListener("lostpointercapture", releaseHold);
});
// The only action. Mouse, touch tap, and keyboard Enter or Space all end in click. Keyboard
// activation has detail 0 and keeps the focus restore.
// A click on a card's row body (not a link, a button, or the open task panel, and not the end of a
// text selection) toggles its task list too.
cardsEl.addEventListener("click", (e) => {
  const subsId = buttonCardId(e, "button.subs-toggle");
  if (subsId) {
    setSubsOpen(subsId, !subsOpen.has(subsId), e.detail === 0);
    return;
  }
  const tasksId = buttonCardId(e, "button.tasks-toggle");
  if (tasksId) {
    setTasksOpen(tasksId, !tasksOpen.has(tasksId), e.detail === 0);
    return;
  }
  const bashRowId = buttonCardId(e, "button.bash-row-toggle");
  if (bashRowId) {
    setBashRowOpen(bashRowId, !bashRowOpen.has(bashRowId), e.detail === 0);
    return;
  }
  const target = e.target as Element | null;
  const id = target?.closest?.(".card")?.getAttribute("data-id");
  // A click inside the task or Bash list does nothing (neither list toggles from there).
  if (!id || target?.closest?.("a, button, .card-tasks, .card-bash")) return;
  if ((window.getSelection()?.toString() ?? "") !== "") return;
  setTasksOpen(id, !tasksOpen.has(id), false);
});

// The stalled list's toggle. A keyboard press rebuilds the panel, so focus goes back to the new toggle.
const bashEl = $<HTMLElement>("bash");
bashEl.addEventListener("click", (e) => {
  const copy = (e.target as Element | null)?.closest?.("button.bash-copy");
  if (copy) {
    copyInvestigation(copy as HTMLElement);
    return;
  }
  const btn = (e.target as Element | null)?.closest?.("button.bash-toggle");
  if (!btn) return;
  stalledOpen = !stalledOpen;
  if (snap) renderBash(snap);
  if (e.detail === 0) bashEl.querySelector<HTMLButtonElement>("button.bash-toggle")?.focus();
});

setInterval(tick, 1000);
// Open task and Bash panels refresh on their own too, so a change with no snapshot still shows.
setInterval(() => {
  if (snap) {
    refreshOpenTasks(snap);
    refreshOpenBash(snap);
  }
}, 5000);
connect();
