import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";
import type { LiveSession, LiveSnapshot } from "../src/types";

// Drives the real browser client (src/livepage.ts) in jsdom. The module starts itself on import,
// so the DOM, EventSource and timers are set up before the import. The EventSource stub keeps the
// last "snapshot" listener, and each test pushes snapshots through it.
const T0 = 1_800_000_000_000;
const here = dirname(fileURLToPath(import.meta.url));
const html = readFileSync(join(here, "..", "live.html"), "utf8");
const body = html.slice(html.indexOf("<body"), html.indexOf("</body>")).replace(/^<body[^>]*>/, "");

let snapshotListener: ((ev: { data: string }) => void) | undefined;
class FakeEventSource {
  onopen: unknown = null;
  onerror: unknown = null;
  constructor(_url: string) {}
  addEventListener(type: string, fn: (ev: { data: string }) => void): void {
    if (type === "snapshot") snapshotListener = fn;
  }
}

const dom = new JSDOM(`<!doctype html><html><body>${body}</body></html>`, { url: "http://127.0.0.1/live" });
const w = dom.window;
for (const [k, v] of Object.entries({ window: w, document: w.document, localStorage: w.localStorage, EventSource: FakeEventSource })) {
  Object.defineProperty(globalThis, k, { value: v, configurable: true, writable: true });
}

// Fake clock: Date and setInterval (livepage's one-second tick) advance only when told to.
mock.timers.enable({ apis: ["Date", "setInterval"], now: T0 });

function session(id: string, ago: number, costToday = 1): LiveSession {
  return {
    id,
    projectDir: `-home-example-${id}`,
    title: `session ${id}`,
    lastActivity: T0 - ago,
    mainModel: "model-a",
    mainCtx: 1000,
    mainPeakCtx: 1000,
    mainTurns: 2,
    costToday,
    costLastHour: 0.5,
    tokToday: { in: 10, cacheWrite: 0, cacheRead: 0, out: 5 },
    tokLastHour: { in: 4, cacheWrite: 0, cacheRead: 0, out: 2 },
    byModel: [],
    subagentCount: 0,
    activeSubagents: [],
    branches: { start: 0, end: 0, trunk: [], branches: [], agenticMs: 0, activeMs: 0, maxLane: 0, mainTurns: 0, agenticTurns: 0 },
  };
}

function subagent(id: string, ago: number): LiveSession["activeSubagents"][number] {
  return {
    id,
    label: `sub ${id}`,
    model: "model-a",
    ctx: 100,
    lastActivity: T0 - ago,
    costUsd: 0.1,
    tokens: { in: 1, cacheWrite: 0, cacheRead: 0, out: 1 },
  };
}

function snapshot(sessions: LiveSession[]): LiveSnapshot {
  const costByDay = [0, 0, 0, 0, 0, 0, 1].map((cost) => ({ day: 0, cost }));
  const totals = { costToday: 1, costLastHour: 0.5, outLastHour: 2, outToday: 3, cost7d: 1, costByDay };
  return { now: Date.now(), windowMin: 60, totals, perMinute: [], sessions };
}

function push(s: LiveSnapshot): void {
  if (!snapshotListener) throw new Error("livepage did not subscribe to snapshots");
  snapshotListener({ data: JSON.stringify(s) });
}

function metaTexts(): Array<{ id: string; ago: string }> {
  return [...w.document.querySelectorAll<HTMLElement>(".card")].map((c) => ({
    id: c.dataset.id ?? "",
    ago: c.querySelector(".ago")?.textContent ?? "",
  }));
}

function kindButton(kind: string): HTMLButtonElement {
  const btn = w.document.querySelector<HTMLButtonElement>(`#tokKind button[data-kind="${kind}"]`);
  if (!btn) throw new Error(`no token kind button ${kind}`);
  return btn;
}

// A mouse click as a browser dispatches it: detail 1 for a pointer press, 0 for keyboard activation.
function clickButton(btn: Element, detail = 1): void {
  btn.dispatchEvent(new w.MouseEvent("click", { bubbles: true, detail }));
}

// Pointer release and cancel reach the document, as they do in a browser.
function releaseOn(type: "pointerup" | "pointercancel", target: Element): void {
  target.dispatchEvent(new w.MouseEvent(type, { bubbles: true }));
}

// The subagent toggle's aria-expanded value ("true" or "false"), or undefined without a toggle.
function openOf(id: string): string | null | undefined {
  return subsToggle(id)?.getAttribute("aria-expanded");
}

function flipped(v: string | null | undefined): string {
  return v === "true" ? "false" : "true";
}

// A session with one active subagent, so its card has the subagent toggle.
function withSub(s: LiveSession): LiveSession {
  return { ...s, activeSubagents: [subagent(`${s.id}-s`, 1_000)], subagentCount: 1 };
}

function subsButton(id: string): HTMLButtonElement {
  const btn = subsToggle(id);
  if (!btn) throw new Error(`no subagent toggle for ${id}`);
  return btn;
}

function cardText(id: string): string {
  return w.document.querySelector<HTMLElement>(`.card[data-id="${id}"]`)?.textContent ?? "";
}

// Lets the post-release macrotask run.
function flush(): Promise<void> {
  return new Promise((r) => setTimeout(r, 5));
}

function pointerPress(btn: HTMLButtonElement): void {
  btn.dispatchEvent(new w.MouseEvent("pointerdown", { bubbles: true, button: 0 }));
}

function keyboardActivate(btn: HTMLButtonElement): void {
  // A keyboard activation dispatches click with detail 0.
  btn.dispatchEvent(new w.MouseEvent("click", { bubbles: true, detail: 0 }));
}

// Loaded once, after the DOM and fake clock exist.
const loaded = import("../src/livepage");

function subsToggle(id: string): HTMLButtonElement | null {
  return w.document.querySelector<HTMLButtonElement>(`.card[data-id="${id}"] .subs-toggle`);
}

test("active subagents fold into one toggle line: none, singular, plural", async () => {
  await loaded;
  push(snapshot([session("f0", 5_000)]));
  assert.equal(subsToggle("f0"), null, "zero subagents render no line");

  const one = { ...session("f1", 5_000), activeSubagents: [subagent("x1", 1_000)], subagentCount: 1 };
  push(snapshot([one]));
  assert.equal(subsToggle("f1")?.textContent, "▸ 1 active subagent");
  assert.equal(subsToggle("f1")?.getAttribute("aria-expanded"), "false");
  assert.equal(w.document.querySelector(`.card[data-id="f1"] ul.subs`), null, "list hidden while collapsed");

  const two = { ...session("f2", 5_000), activeSubagents: [subagent("y1", 1_000), subagent("y2", 2_000)], subagentCount: 2 };
  push(snapshot([two]));
  assert.equal(subsToggle("f2")?.textContent, "▸ 2 active subagents");
});

test("expanding a subagent line shows its list, survives snapshots, and collapses again", async () => {
  await loaded;
  const two = { ...session("g1", 5_000), activeSubagents: [subagent("z1", 1_000), subagent("z2", 2_000)], subagentCount: 2 };
  push(snapshot([two]));
  clickButton(subsToggle("g1")!);
  assert.equal(subsToggle("g1")?.getAttribute("aria-expanded"), "true");
  assert.equal(subsToggle("g1")?.textContent, "▾ 2 active subagents");
  assert.equal(w.document.querySelectorAll(`.card[data-id="g1"] ul.subs li`).length, 2);

  push(snapshot([{ ...two, costToday: 9 }]));
  assert.equal(subsToggle("g1")?.getAttribute("aria-expanded"), "true", "expansion kept across a re-render");

  clickButton(subsToggle("g1")!);
  assert.equal(subsToggle("g1")?.getAttribute("aria-expanded"), "false");
  assert.equal(w.document.querySelector(`.card[data-id="g1"] ul.subs`), null);
});

test("keyboard activation of the subagent toggle keeps focus on the rebuilt toggle", async () => {
  await loaded;
  const two = { ...session("g2", 5_000), activeSubagents: [subagent("q1", 1_000), subagent("q2", 2_000)], subagentCount: 2 };
  push(snapshot([two]));
  const btn = subsToggle("g2")!;
  btn.focus();
  keyboardActivate(btn);
  const now = subsToggle("g2");
  assert.equal(now?.getAttribute("aria-expanded"), "true");
  assert.equal(w.document.activeElement, now, "focus is on the new toggle");
});

test("by-model bars split cost and tokens by model, sum to the totals, and render an empty track at zero", async () => {
  await loaded;
  const base = session("h1", 5_000, 3);
  const withShares: LiveSession = {
    ...base,
    byModel: [
      { model: "model-a", cost: 2, tokens: { in: 6, cacheWrite: 0, cacheRead: 0, out: 4 } },
      { model: "model-b", cost: 1, tokens: { in: 4, cacheWrite: 0, cacheRead: 0, out: 1 } },
    ],
  };
  push(snapshot([withShares]));
  const segs = [...w.document.querySelectorAll<HTMLElement>(`.card[data-id="h1"] .share-seg`)];
  assert.equal(segs.length, 4, "two models in the cost bar and two in the tokens bar");
  const costSegs = segs.slice(0, 2);
  assert.equal(costSegs[0].style.width, "66.67%");
  assert.equal(costSegs[0].getAttribute("aria-label")?.startsWith("model-a"), true);
  assert.match(costSegs[0].getAttribute("aria-label") ?? "", /\(67%\)$/);
  assert.equal(costSegs[0].getAttribute("title"), costSegs[0].getAttribute("aria-label"));
  const totals = [...w.document.querySelectorAll<HTMLElement>(`.card[data-id="h1"] .bar-total`)].map((t) => t.textContent);
  assert.equal(totals[0], "$3.00");
  assert.equal(totals[1], "15 tok");

  push(snapshot([{ ...session("h2", 5_000, 0), byModel: [] }]));
  const empty = w.document.querySelector<HTMLElement>(`.card[data-id="h2"] .share-track`);
  assert.equal(empty?.querySelectorAll(".share-seg").length, 0, "zero total leaves an empty track");
});

test("every card keeps its last-activity text across toggles, kind changes and unchanged snapshots", async () => {
  await loaded;
  push(snapshot([withSub(session("aaa", 5_000)), withSub(session("bbb", 40_000)), session("ccc", 90_000)]));
  for (const c of metaTexts()) assert.match(c.ago, /^last activity /, `initial ${c.id}`);

  // Pointer toggle on the first card, keyboard toggle on the second.
  clickButton(subsButton("aaa"));
  keyboardActivate(subsButton("bbb"));
  for (const c of metaTexts()) assert.match(c.ago, /^last activity /, `after toggles ${c.id}`);

  // Changing the token kind rebuilds the cards. The text must be there before any tick.
  kindButton("output").dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  for (const c of metaTexts()) assert.match(c.ago, /^last activity /, `after kind change ${c.id}`);

  // Same snapshot again: nothing is rebuilt, and the text is still there.
  push(snapshot([withSub(session("aaa", 5_000)), withSub(session("bbb", 40_000)), session("ccc", 90_000)]));
  for (const c of metaTexts()) assert.match(c.ago, /^last activity /, `after unchanged snapshot ${c.id}`);
});

test("the relative time keeps advancing on a card whose HTML did not change", async () => {
  await loaded;
  const before = metaTexts().find((c) => c.id === "ccc")?.ago;
  mock.timers.tick(30_000);
  const after = metaTexts().find((c) => c.id === "ccc")?.ago;
  assert.notEqual(after, before);
  assert.match(after ?? "", /^last activity /);
});

test("keyboard focus stays on the subagent toggle when its card is rebuilt", async () => {
  await loaded;
  const btn = subsButton("bbb");
  btn.focus();
  assert.equal(w.document.activeElement, btn);
  // A kind change rebuilds the card, including the focused toggle (its subagent line shows the
  // token count of the selected kind, so the card's HTML changes).
  const other = kindButton("cacheRead").getAttribute("aria-pressed") === "true" ? "output" : "cacheRead";
  kindButton(other).dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  assert.equal(btn.isConnected, false, "the card was rebuilt");
  const focused = w.document.activeElement as HTMLElement | null;
  assert.equal(focused?.classList.contains("subs-toggle"), true);
  assert.equal(focused?.closest(".card")?.getAttribute("data-id"), "bbb");
  assert.equal(focused?.isConnected, true);
});

const SESSIONS = (costAaa = 1) => [withSub(session("aaa", 5_000, costAaa)), withSub(session("bbb", 40_000)), withSub(session("ccc", 90_000))];

test("a press cancelled by the browser (touch scroll) does not toggle", async () => {
  await loaded;
  push(snapshot(SESSIONS()));
  const before = openOf("ccc");
  pointerPress(subsButton("ccc"));
  releaseOn("pointercancel", w.document.body);
  await flush();
  assert.equal(openOf("ccc"), before);
});

test("a snapshot during a press keeps the button; the click after release toggles once and shows the newest numbers", async () => {
  await loaded;
  push(snapshot(SESSIONS()));
  const before = openOf("aaa");
  const btn = subsButton("aaa");
  let clicks = 0;
  btn.addEventListener("click", () => clicks++);
  pointerPress(btn);
  push(snapshot(SESSIONS(123.45)));
  assert.equal(btn.isConnected, true, "the held card's button was not replaced");
  assert.equal(openOf("aaa"), before, "the snapshot did not toggle the card");
  releaseOn("pointerup", btn);
  clickButton(btn);
  assert.equal(clicks, 1, "the click reached the same button node");
  assert.equal(openOf("aaa"), flipped(before), "toggled exactly once");
  await flush();
  assert.match(cardText("aaa"), /\$123\.45/, "the card shows the newest snapshot after release");
});

test("keyboard Enter (click with detail 0) toggles once and keeps focus on the new button", async () => {
  await loaded;
  push(snapshot(SESSIONS()));
  const before = openOf("bbb");
  clickButton(subsButton("bbb"), 0);
  assert.equal(openOf("bbb"), flipped(before));
  assert.equal(w.document.activeElement, subsButton("bbb"));
});

test("a click with no preceding pointerdown (synthetic) toggles once", async () => {
  await loaded;
  push(snapshot(SESSIONS()));
  const before = openOf("ccc");
  clickButton(subsButton("ccc"), 1);
  assert.equal(openOf("ccc"), flipped(before));
});

test("a mouse press dragged off the button and released elsewhere does not toggle", async () => {
  await loaded;
  push(snapshot(SESSIONS()));
  const before = openOf("bbb");
  pointerPress(subsButton("bbb"));
  releaseOn("pointerup", w.document.getElementById("cards") as Element);
  // A click on the common ancestor (the cards container), as the browser dispatches it.
  clickButton(w.document.getElementById("cards") as Element);
  await flush();
  assert.equal(openOf("bbb"), before);
});

test("the hold ends after 2 s without a release, so a held card catches up", async () => {
  await loaded;
  push(snapshot(SESSIONS()));
  const btn = subsButton("aaa");
  pointerPress(btn);
  push(snapshot(SESSIONS(77.5)));
  assert.equal(btn.isConnected, true);
  await new Promise((r) => setTimeout(r, 2_100));
  await flush();
  assert.equal(btn.isConnected, false, "the safety release re-rendered the card");
  assert.match(cardText("aaa"), /\$77\.50/);
});

test("a card has no Cost/Tokens figures toggle and no 'tokens:' label; figures are always cost", async () => {
  await loaded;
  push(snapshot([withSub(session("tg1", 5_000))]));
  const card = w.document.querySelector<HTMLElement>(`.card[data-id="tg1"]`);
  assert.ok(card);
  assert.equal(card.querySelector(".mode-toggle, .mode-btn, [data-mode]"), null, "no figures toggle");
  assert.doesNotMatch(card.textContent ?? "", /tokens:/);
  assert.match(card.textContent ?? "", /today \$1\.00/);
  assert.match(card.textContent ?? "", /last hour \$0\.50/);
});

test("the expanded subagent list shows each subagent's token count", async () => {
  await loaded;
  push(snapshot([{ ...session("tk1", 5_000), activeSubagents: [subagent("t1", 1_000)], subagentCount: 1 }]));
  if (openOf("tk1") !== "true") clickButton(subsButton("tk1"));
  const li = w.document.querySelector<HTMLElement>(`.card[data-id="tk1"] ul.subs li`);
  assert.ok(li);
  assert.match(li.textContent ?? "", / \d+ tok$/, "token count shown in cost mode too");
});

// Legend swatch colour per model name, read from the rendered legend.
function legendColours(): Map<string, string> {
  const out = new Map<string, string>();
  for (const span of w.document.querySelectorAll<HTMLElement>("#legend > span")) {
    out.set(span.textContent?.trim() ?? "", span.querySelector("i")?.getAttribute("style") ?? "");
  }
  return out;
}

test("a model seen only today gets its own colour; existing colours stay; the legend lists every model", async () => {
  await loaded;
  const tok = (cost: number) => ({ cost, out: 1, in: 1, cacheWrite: 0, cacheRead: 0 });
  // Legacy Claude names retain their mapped price-tier colour (fixed per model, not per order).
  const lastHour = { ...snapshot([]), perMinute: [{ t: T0 - 60_000, byModel: { "claude-opus-lh": tok(0.5) } }] };
  const today = { ...withSub(session("cl1", 5_000)), byModel: [{ model: "claude-haiku-today", cost: 1, tokens: tok(1) }] };
  push({ ...lastHour, sessions: [today] });
  const first = legendColours();
  const lhColour = first.get("claude-opus-lh");
  const todayColour = first.get("claude-haiku-today");
  assert.ok(lhColour && todayColour, "both models are in the legend");
  assert.equal(lhColour, "background:var(--model-anthropic-warm)", "legacy Opus warm-tier colour");
  assert.equal(todayColour, "background:var(--model-anthropic-cool)", "legacy Haiku cool-tier colour");
  assert.notEqual(todayColour, lhColour, "different tiers have different colours");

  // The today-only model's bar segment uses the legend colour.
  const seg = w.document.querySelector<HTMLElement>(`.card[data-id="cl1"] .share-seg`);
  assert.equal(seg?.getAttribute("style")?.includes(todayColour.replace(/^background:/, "")), true, "bar matches legend");

  // Next snapshot without the today-only session: colours are unchanged, and the model stays listed.
  push({ ...lastHour, sessions: [] });
  const second = legendColours();
  assert.equal(second.get("claude-opus-lh"), lhColour, "last-hour colour unchanged");
  assert.equal(second.get("claude-haiku-today"), todayColour, "today-only colour kept");
});

test("provider-tier colors cover mixed real models across legend, marks, cards, and theme tokens", async () => {
  await loaded;
  const models = ["gpt-6.2-sol[1m]", "gpt-6.1-terra", "gpt-6-luna", "gpt-6.2-astra", "gpt-6-astra", "prefix-gpt-6.2-sol-suffix", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"];
  const tokens = { cost: 1, out: 1, in: 1, cacheWrite: 0, cacheRead: 0 };
  const byModel = Object.fromEntries(models.map((model) => [model, tokens]));
  const parts = models.map((model) => ({ model, cost: 1, tokens: { in: 1, cacheWrite: 0, cacheRead: 0, out: 1 } }));
  const liveSession = { ...session("codex-colors", 5_000), byModel: parts };
  push({ ...snapshot([liveSession]), perMinute: [{ t: T0 - 60_000, byModel }] });

  const expected = new Map([
    ["gpt-6.2-sol[1m]", "--model-openai-mid"], ["gpt-6.1-terra", "--model-openai-low-mid"],
    ["gpt-6-luna", "--model-openai-cool"], ["gpt-6.2-astra", "--model-openai-hottest"],
    ["gpt-6-astra", "--model-openai-hottest"], ["prefix-gpt-6.2-sol-suffix", "--model-other"],
    ["claude-sonnet-5-5", "--model-anthropic-mid"], ["claude-haiku-5-5", "--model-anthropic-cool"],
    ["claude-fable-5-2", "--model-anthropic-hottest"],
  ]);
  const legend = legendColours();
  for (const [model, colorToken] of expected) {
    assert.equal(legend.get(model), `background:var(${colorToken})`, `${model} legend swatch`);
    const seg = [...w.document.querySelectorAll<SVGElement>(".chart .seg")]
      .find((mark) => mark.querySelector("title")?.textContent?.includes(` ${model} `));
    assert.equal(seg?.getAttribute("style"), `fill:var(${colorToken})`, `${model} chart mark`);
    const cardSeg = [...w.document.querySelectorAll<HTMLElement>(`.card[data-id="codex-colors"] .share-seg`)]
      .find((mark) => mark.getAttribute("aria-label")?.startsWith(model));
    assert.ok(cardSeg?.getAttribute("style")?.includes(`background:var(${colorToken})`), `${model} card mark`);
  }

  const block = (selector: string): string => {
    const start = html.indexOf(selector);
    assert.notEqual(start, -1, `${selector} CSS selector exists`);
    const open = html.indexOf("{", start);
    return html.slice(open + 1, html.indexOf("}", open));
  };
  const token = (css: string, name: string): string => {
    const value = css.split(`--${name}:`)[1]?.match(/hsl\([^)]*\)/i)?.[0];
    assert.ok(value, `--${name} is defined as HSL`);
    return value;
  };
  const tiers = ["cool", "low-mid", "mid", "warm", "hottest"] as const;
  const themes = [block(":root {"), block(':root:not([data-theme="light"])'), block(':root[data-theme="dark"]')];
  const parsed = (value: string) => {
    const match = value.match(/hsl\((\d+)\s+(\d+)%\s+(\d+)%\)/);
    assert.ok(match, `valid HSL ${value}`);
    return { hue: Number(match[1]), saturation: Number(match[2]), lightness: Number(match[3]) };
  };
  const values = themes.map((css) => new Map(tiers.flatMap((tier) => ["anthropic", "openai"].map((provider) => {
    const name = `model-${provider}-${tier}`;
    return [name, parsed(token(css, name))] as const;
  }))));
  for (const theme of values) {
    for (const tier of tiers) {
      const a = theme.get(`model-anthropic-${tier}`)!;
      const o = theme.get(`model-openai-${tier}`)!;
      assert.equal(a.hue, o.hue, `${tier} provider hue matches`);
      assert.equal(a.saturation, o.saturation, `${tier} provider saturation matches`);
      assert.ok(a.lightness < o.lightness, `${tier} Anthropic shade is darker`);
    }
    for (let i = 1; i < tiers.length; i++) {
      assert.notEqual(theme.get(`model-anthropic-${tiers[i - 1]}`)?.hue, theme.get(`model-anthropic-${tiers[i]}`)?.hue, "adjacent tier roles have distinct hues");
    }
  }
  assert.deepEqual(values[1], values[2], "system dark and manual dark palettes match");
  assert.equal(legend.get("claude-opus-lh"), "background:var(--model-anthropic-warm)", "existing Claude Opus warm-tier color stays");
  assert.equal(legend.get("claude-haiku-today"), "background:var(--model-anthropic-cool)", "Haiku cool-tier color stays distinct");
});

test("a row with branches renders the branch graph, one path per branch, and the agentic share", async () => {
  await loaded;
  const branches: LiveSession["branches"] = {
    start: T0 - 3_600_000,
    end: T0 - 1_000,
    trunk: [[T0 - 3_600_000, T0 - 1_000]],
    branches: [
      { id: "b1", label: "exec one", model: "model-a", fork: T0 - 1_800_000, merge: T0 - 1_200_000, lane: 1, active: false },
      { id: "b2", label: "exec two", model: "model-b", fork: T0 - 600_000, merge: T0 - 1_000, lane: -1, active: true },
    ],
    agenticMs: 1_200_000,
    activeMs: 2_400_000,
    maxLane: 1,
    mainTurns: 4,
    agenticTurns: 2,
  };
  push(snapshot([{ ...session("k1", 1_000), branches }]));
  const card = w.document.querySelector<HTMLElement>(`.card[data-id="k1"]`);
  assert.ok(card, "row rendered");
  assert.ok(card.querySelector("svg.branches"), "row has the branch svg");
  assert.equal(card.querySelectorAll(".br-branch").length, 2, "one path per branch");
  assert.match(card.querySelector(".br-head")?.textContent ?? "", /agentic 50% · talk 50%/);
  assert.ok(card.querySelector(".br-head .br-ratio"), "row has the ratio bar");
  assert.equal(card.querySelector(".br-ratio")?.getAttribute("title"), "2 of 4 main turns ran while subagents were working");
});

// A recent session's branch data, relative to the clock t (the axis end follows the snapshot clock).
function recentBranches(t: number): LiveSession["branches"] {
  return {
    start: t - 3_600_000,
    end: t - 1_000,
    trunk: [[t - 3_600_000, t - 1_000]],
    branches: [{ id: "m-b1", label: "exec", model: "model-a", fork: t - 600_000, merge: t - 300_000, lane: 1, active: false }],
    agenticMs: 300_000,
    activeMs: 3_600_000,
    maxLane: 1,
    mainTurns: 4,
    agenticTurns: 1,
  };
}

test("an unchanged row keeps its DOM node and focused title link across snapshots in the same minute", async () => {
  await loaded;
  // Move the fake clock to one second into a fresh minute, so both snapshots share one rounded clock.
  mock.timers.tick(Math.floor(Date.now() / 60_000) * 60_000 + 61_000 - Date.now());
  const s = { ...session("m1", 1_000), branches: recentBranches(Date.now()) };
  push(snapshot([s]));
  const card = w.document.querySelector<HTMLElement>(`.card[data-id="m1"]`)!;
  const link = card.querySelector<HTMLElement>(".card-link")!;
  link.focus();
  mock.timers.tick(2_000);
  push(snapshot([s]));
  assert.equal(w.document.querySelector<HTMLElement>(`.card[data-id="m1"]`), card, "the card node is kept");
  assert.equal(link.isConnected, true, "the link was not replaced");
  assert.equal(w.document.activeElement, link, "focus stays on the title link");
});

test("a focused title link is restored when its card is rebuilt", async () => {
  await loaded;
  const s = { ...session("m2", 1_000), branches: recentBranches(Date.now()) };
  push(snapshot([s]));
  const link = w.document.querySelector<HTMLElement>(`.card[data-id="m2"] .card-link`)!;
  link.focus();
  push(snapshot([{ ...s, title: "renamed session m2" }]));
  assert.equal(link.isConnected, false, "the card was rebuilt");
  const focused = w.document.activeElement as HTMLElement | null;
  assert.equal(focused?.classList.contains("card-link"), true, "focus is on the new title link");
  assert.equal(focused?.closest(".card")?.getAttribute("data-id"), "m2");
  assert.equal(focused?.isConnected, true);
});

test("a long session title renders in full, and the full title is the tooltip", async () => {
  await loaded;
  const long = `${"long-title-segment ".repeat(8)}END-OF-TITLE`;
  push(snapshot([{ ...session("t1", 5_000), title: long }]));
  const t = w.document.querySelector<HTMLElement>(`.card[data-id="t1"] .ctitle`)!;
  assert.equal(t.textContent, long);
  assert.equal(t.getAttribute("title"), long);
});

test("the context column shows main context as a percentage, with the token count as a tooltip", async () => {
  await loaded;
  push(snapshot([{ ...session("t2", 5_000), mainCtx: 130000 }]));
  const ctx = w.document.querySelector<HTMLElement>(`.card[data-id="t2"] .ctxrow .mono`)!;
  assert.equal(ctx.textContent, "65%");
  assert.equal(ctx.getAttribute("title"), "130k of 200k context used");
});

test("a Codex card uses its reported context window and offers tasks and Bash", async () => {
  await loaded;
  const codex: LiveSession = { ...session("codex-card", 1_000), source: "codex",
    mainModel: "gpt-6.2-sol", mainCtx: 240000, mainContextWindow: 480000 };
  push(snapshot([codex]));
  const card = w.document.querySelector<HTMLElement>('.card[data-id="codex-card"]')!;
  assert.match(card.querySelector(".card-meta")?.textContent ?? "", /Codex · .*2 requests/);
  assert.equal(card.querySelector(".ctxrow .mono")?.textContent, "50%");
  assert.equal(card.querySelector(".ctxrow .mono")?.getAttribute("title"), "240k of 480k context used");
  assert.equal(card.querySelector(".card-link")?.getAttribute("href"), "/?session=codex-card&live=1");
  assert.ok(card.querySelector(".tasks-toggle"));
  assert.ok(card.querySelector(".bash-row-toggle"));
});

test("turn and subagent counts sit in the meta line, not the context column", async () => {
  await loaded;
  push(snapshot([{ ...session("t3", 5_000), mainTurns: 7, subagentCount: 3 }]));
  const card = w.document.querySelector<HTMLElement>(`.card[data-id="t3"]`)!;
  const meta = card.querySelector(".card-meta")?.textContent ?? "";
  assert.match(meta, /7 turns · /);
  assert.match(meta, /subagents/);
  assert.doesNotMatch(card.querySelector(".card-ctx")?.textContent ?? "", /subagents/);
});

// Branch graph window (last 8 h). The axis end A is minute-aligned, so the graph's end is exactly A.
const MIN = 60_000;
function minutesBefore(a: number, m: number): number {
  return a - m * MIN;
}
function windowCard(id: string, branches: LiveSession["branches"]): HTMLElement {
  push(snapshot([{ ...session(id, 1_000), branches }]));
  return w.document.querySelector<HTMLElement>(`.card[data-id="${id}"]`)!;
}
// The x values of a break or cut glyph path: its d holds x,y pairs, so the x values are the even numbers.
function glyphXs(el: Element): number[] {
  const nums = (el.getAttribute("d") ?? "").match(/-?\d+(?:\.\d+)?/g)?.map(Number) ?? [];
  return nums.filter((_, i) => i % 2 === 0);
}

test("a session longer than 8 h draws only its last 8 h, with a cut glyph at the left edge", async () => {
  await loaded;
  const A = Math.floor(Date.now() / MIN) * MIN;
  const ago = (m: number): number => minutesBefore(A, m);
  const card = windowCard("w1", {
    start: ago(540),
    end: A,
    // The first trunk segment ends before the window (8 h = 480 min back); the second runs through it.
    trunk: [
      [ago(540), ago(510)],
      [ago(504), A],
    ],
    branches: [
      // Merged before the window: not drawn.
      { id: "w1-old", label: "old exec", model: "model-a", fork: ago(510), merge: ago(492), lane: 1, active: false },
      // Straddles the window edge: drawn, starting at the left edge.
      { id: "w1-edge", label: "edge exec", model: "model-a", fork: ago(486), merge: ago(450), lane: 1, active: false },
      // Inside the window: drawn.
      { id: "w1-in", label: "inside exec", model: "model-b", fork: ago(180), merge: ago(120), lane: -1, active: false },
    ],
    agenticMs: 0,
    activeMs: 0,
    maxLane: 1,
    mainTurns: 4,
    agenticTurns: 1,
  });
  const svg = card.querySelector<SVGElement>("svg.branches")!;
  assert.match(svg.getAttribute("aria-label") ?? "", /, last 8 h$/, "aria-label names the window");
  assert.equal(card.querySelectorAll(".br-trunk").length, 1, "the trunk segment wholly before the window is not drawn");
  const paths = [...card.querySelectorAll<SVGPathElement>(".br-branch")];
  assert.equal(paths.length, 2, "the branch merged before the window is not drawn");
  const titles = paths.map((p) => p.querySelector("title")?.textContent ?? "");
  assert.ok(!titles.some((t) => t.startsWith("old exec")), "no path for the branch merged before the window");
  const edge = paths.find((p) => p.querySelector("title")?.textContent?.startsWith("edge exec"));
  assert.ok(edge, "the straddling branch is drawn");
  assert.match(edge.getAttribute("d") ?? "", /^M0\.00 /, "the straddling branch starts at the left edge");
  assert.ok(titles.some((t) => t.startsWith("inside exec")), "the branch inside the window is drawn");
  const breaks = card.querySelectorAll(".br-break");
  assert.equal(breaks.length, 1, "exactly one break mark: the cut glyph");
  assert.ok(glyphXs(breaks[0]).every((x) => x < 12), "the cut glyph sits at the left edge");
});

test("a window that starts inside an idle gap longer than 10 min keeps exactly one break, at the left edge", async () => {
  await loaded;
  const A = Math.floor(Date.now() / MIN) * MIN;
  const ago = (m: number): number => minutesBefore(A, m);
  // The window starts at ago(480), inside the idle gap between ago(510) and ago(468) (42 min).
  const card = windowCard("w2", {
    start: ago(540),
    end: A,
    trunk: [
      [ago(540), ago(510)],
      [ago(468), A],
    ],
    branches: [],
    agenticMs: 0,
    activeMs: 0,
    maxLane: 0,
    mainTurns: 4,
    agenticTurns: 0,
  });
  const svg = card.querySelector<SVGElement>("svg.branches")!;
  assert.match(svg.getAttribute("aria-label") ?? "", /, last 8 h$/, "aria-label names the window");
  const breaks = card.querySelectorAll(".br-break");
  assert.equal(breaks.length, 1, "one break mark, the gap's own break, with no cut glyph on top of it");
  assert.ok(glyphXs(breaks[0]).every((x) => x < 12), "the break sits at the left edge");
});

test("a session shorter than 8 h has no cut glyph and no window suffix", async () => {
  await loaded;
  const A = Math.floor(Date.now() / MIN) * MIN;
  const ago = (m: number): number => minutesBefore(A, m);
  const card = windowCard("w3", {
    start: ago(180),
    end: A,
    trunk: [[ago(180), A]],
    branches: [{ id: "w3-b", label: "short exec", model: "model-a", fork: ago(120), merge: ago(60), lane: 1, active: false }],
    agenticMs: 0,
    activeMs: 0,
    maxLane: 1,
    mainTurns: 4,
    agenticTurns: 1,
  });
  const svg = card.querySelector<SVGElement>("svg.branches")!;
  assert.doesNotMatch(svg.getAttribute("aria-label") ?? "", /last 8 h/, "no window suffix");
  assert.equal(card.querySelectorAll(".br-break").length, 0, "no cut glyph");
  assert.equal(card.querySelectorAll(".br-branch").length, 1, "the branch is drawn");
});

test("trunk runs of two models draw two trunk lines, each in its model's colour, titled with the model", async () => {
  await loaded;
  const A = Math.floor(Date.now() / MIN) * MIN;
  const ago = (m: number): number => minutesBefore(A, m);
  const card = windowCard("t1", {
    start: ago(60),
    end: A,
    trunk: [[ago(60), A]],
    branches: [],
    trunkRuns: [
      { from: ago(60), to: ago(30), model: "claude-opus-5-5" },
      { from: ago(30), to: A, model: "claude-sonnet-5-5" },
    ],
    agenticMs: 0,
    activeMs: 0,
    maxLane: 0,
    mainTurns: 2,
    agenticTurns: 0,
  });
  const lines = [...card.querySelectorAll<SVGLineElement>("svg.branches line.br-trunk")];
  assert.equal(lines.length, 2, "one trunk line per model run");
  const strokes = lines.map((l) => l.getAttribute("style") ?? "");
  assert.ok(strokes.every((s) => /stroke:var\(--/.test(s)), "each run has a model colour");
  assert.notEqual(strokes[0], strokes[1], "the two models have different stroke colours");
  assert.deepEqual(
    lines.map((l) => l.querySelector("title")?.textContent),
    ["main · claude-opus-5-5", "main · claude-sonnet-5-5"],
    "each run is titled with its model",
  );
});

test("the out/$ over time plot draws a smooth line and one hover title per bucket", async () => {
  await loaded;
  const A = Math.floor(Date.now() / MIN) * MIN;
  const ago = (m: number): number => minutesBefore(A, m);
  const b0 = Math.floor(ago(40) / (5 * MIN)) * (5 * MIN); // a 5-minute-aligned bucket start
  const branches: LiveSession["branches"] = {
    start: ago(60),
    end: A,
    trunk: [[ago(60), A]],
    branches: [],
    agenticMs: 0,
    activeMs: 0,
    maxLane: 0,
    mainTurns: 2,
    agenticTurns: 0,
  };
  const outSeries = [
    { t: b0, out: 1000, usd: 0.1 }, // 10.0k out per $
    { t: b0 + 5 * MIN, out: 3000, usd: 0.1 }, // 30.0k out per $, the peak
    { t: b0 + 10 * MIN, out: 500, usd: 0.5 }, // 1.0k out per $
  ];
  push(snapshot([{ ...session("t2", 1_000), branches, outSeries }]));
  const card = w.document.querySelector<HTMLElement>(`.card[data-id="t2"]`)!;
  const opd = card.querySelector<SVGElement>("svg.opd");
  assert.ok(opd, "row has the out/$ plot");
  assert.ok(opd.querySelector("path.opd-line"), "the smooth line is drawn");
  assert.equal(opd.querySelectorAll("rect > title").length, 3, "one hover title per bucket");
  assert.ok(
    [...opd.querySelectorAll("rect > title")].every((t) => /out\/\$ /.test(t.textContent ?? "")),
    "each bucket title gives its out/$ figure",
  );
  // Cumulative from session start: 1000/0.1 = 10.0k, then 4000/0.2 = 20.0k, then 4500/0.7 = 6.4k (the latest).
  assert.equal(card.querySelector(".opd-head")?.textContent, "cumulative out/$ · 6.4k", "head gives the latest value");
  assert.equal(opd.getAttribute("aria-label"), "cumulative out/$ · 6.4k", "aria-label matches the head");
  const tips = [...opd.querySelectorAll("rect > title")].map((t) => t.textContent ?? "");
  assert.match(tips[0], /cumulative out\/\$ 10\.0k · 1k out · \$0\.10$/);
  assert.match(tips[1], /cumulative out\/\$ 20\.0k · 4k out · \$0\.20$/);
  assert.match(tips[2], /cumulative out\/\$ 6\.4k · 5k out · \$0\.70$/);
});

test("the cumulative out/$ row plot starts its sums at outBase and keeps the running totals across buckets", async () => {
  await loaded;
  const A = Math.floor(Date.now() / MIN) * MIN;
  const b0 = Math.floor(minutesBefore(A, 40) / (5 * MIN)) * (5 * MIN);
  const branches: LiveSession["branches"] = {
    start: minutesBefore(A, 60),
    end: A,
    trunk: [[minutesBefore(A, 60), A]],
    branches: [],
    agenticMs: 0,
    activeMs: 0,
    maxLane: 0,
    mainTurns: 2,
    agenticTurns: 0,
  };
  // Base 3000/0.1 = 30.0k. Buckets: 4000/0.2 = 20.0k, then 5000/0.6 = 8.3k (per-bucket would be 10.0k and 2.5k).
  const outSeries = [
    { t: b0, out: 1000, usd: 0.1 },
    { t: b0 + 5 * MIN, out: 1000, usd: 0.4 },
  ];
  push(snapshot([{ ...session("t4", 1_000), branches, outSeries, outBase: { out: 3000, usd: 0.1 } }]));
  const card = w.document.querySelector<HTMLElement>(`.card[data-id="t4"]`)!;
  const opd = card.querySelector<SVGElement>("svg.opd")!;
  assert.equal(card.querySelector(".opd-head")?.textContent, "cumulative out/$ · 8.3k", "head gives the latest value");
  const tips = [...opd.querySelectorAll("rect > title")].map((t) => t.textContent ?? "");
  assert.equal(tips.length, 2);
  assert.match(tips[0], /cumulative out\/\$ 20\.0k · 4k out · \$0\.20$/);
  assert.match(tips[1], /cumulative out\/\$ 8\.3k · 5k out · \$0\.60$/);
});

test("a row without outSeries shows 'out/$ over time · —'", async () => {
  await loaded;
  const card = windowCard("t3", {
    start: minutesBefore(Math.floor(Date.now() / MIN) * MIN, 60),
    end: Math.floor(Date.now() / MIN) * MIN,
    trunk: [[minutesBefore(Math.floor(Date.now() / MIN) * MIN, 60), Math.floor(Date.now() / MIN) * MIN]],
    branches: [],
    agenticMs: 0,
    activeMs: 0,
    maxLane: 0,
    mainTurns: 2,
    agenticTurns: 0,
  });
  assert.equal(card.querySelector(".opd-head")?.textContent, "cumulative out/$ · —", "no data shows the dash");
  assert.equal(card.querySelector("path.opd-line"), null, "no line without data");
});

// The cubic segments of a path: each C with the point it starts from (the M or the previous C's end).
interface RowCubic {
  start: number[];
  c1: number[];
  c2: number[];
  end: number[];
}
function rowCubics(d: string): RowCubic[] {
  const out: RowCubic[] = [];
  let at: number[] = [];
  for (const cmd of d.match(/[MC][^MC]*/g) ?? []) {
    const n = (cmd.slice(1).match(/-?\d+(?:\.\d+)?/g) ?? []).map(Number);
    if (cmd[0] === "M") {
      at = n.slice(0, 2);
    } else {
      out.push({ start: at, c1: n.slice(0, 2), c2: n.slice(2, 4), end: n.slice(4, 6) });
      at = n.slice(4, 6);
    }
  }
  return out;
}

// Draws the row's out/$ line for the given buckets and returns its path data ("" when none is drawn).
function opdRowPath(id: string, outSeries: { t: number; out: number; usd: number }[]): string {
  const A = Math.floor(Date.now() / MIN) * MIN;
  const branches: LiveSession["branches"] = {
    start: minutesBefore(A, 60),
    end: A,
    trunk: [[minutesBefore(A, 60), A]],
    branches: [],
    agenticMs: 0,
    activeMs: 0,
    maxLane: 0,
    mainTurns: 2,
    agenticTurns: 0,
  };
  push(snapshot([{ ...session(id, 1_000), branches, outSeries }]));
  const line = w.document.querySelector<SVGElement>(`.card[data-id="${id}"] svg.opd path.opd-line`);
  return line?.getAttribute("d") ?? "";
}

test("the out/$ row plot is a smooth curve: C segments, one M across a gap, no NaN or Infinity", async () => {
  await loaded;
  const A = Math.floor(Date.now() / MIN) * MIN;
  const b0 = Math.floor(minutesBefore(A, 40) / (5 * MIN)) * (5 * MIN);
  // Rises to 20k, then falls to 7.5k; the bucket at b0 + 10 min is missing.
  const d = opdRowPath("sm-row", [
    { t: b0, out: 1000, usd: 0.1 },
    { t: b0 + 5 * MIN, out: 3000, usd: 0.1 },
    { t: b0 + 15 * MIN, out: 500, usd: 0.4 },
  ]);
  assert.ok(rowCubics(d).length > 0, "the line is made of C segments");
  assert.equal((d.match(/M/g) ?? []).length, 1, "one M across the gap");
  assert.doesNotMatch(d, /NaN|Infinity/);
});

test("the out/$ row plot never overshoots, and its gap is a flat segment", async () => {
  await loaded;
  const A = Math.floor(Date.now() / MIN) * MIN;
  const b0 = Math.floor(minutesBefore(A, 40) / (5 * MIN)) * (5 * MIN);
  const d = opdRowPath("ov-row", [
    { t: b0, out: 1000, usd: 0.1 },
    { t: b0 + 5 * MIN, out: 3000, usd: 0.1 },
    { t: b0 + 15 * MIN, out: 500, usd: 0.4 },
  ]);
  const cs = rowCubics(d);
  const flat = (c: RowCubic): boolean => Math.max(c.start[1], c.c1[1], c.c2[1], c.end[1]) - Math.min(c.start[1], c.c1[1], c.c2[1], c.end[1]) < 0.1;
  for (const c of cs) {
    const lo = Math.min(c.start[1], c.end[1]) - 0.1;
    const hi = Math.max(c.start[1], c.end[1]) + 0.1;
    for (const y of [c.c1[1], c.c2[1]]) assert.ok(y >= lo && y <= hi, `control y ${y} outside ${c.start[1]}..${c.end[1]}`);
  }
  assert.ok(
    cs.some((c, i) => i > 0 && i < cs.length - 1 && flat(c) && !flat(cs[i - 1]) && !flat(cs[i + 1])),
    "the gap is a flat segment between two sloped segments",
  );
});

test("a single out/$ bucket with no outBase still draws a visible row segment", async () => {
  await loaded;
  const A = Math.floor(Date.now() / MIN) * MIN;
  const b0 = Math.floor(minutesBefore(A, 40) / (5 * MIN)) * (5 * MIN);
  const d = opdRowPath("one-row", [{ t: b0, out: 1000, usd: 0.02 }]);
  const cs = rowCubics(d);
  assert.ok(cs.length >= 1, "the bucket draws a segment");
  assert.ok(cs[0].end[0] - cs[0].start[0] > 0, "the first segment (the bucket) has width");
  assert.equal(cs[0].start[1], cs[0].end[1], "the first bucket is a flat segment at its value");
  assert.ok(cs.every((c) => c.end[1] === cs[0].end[1]), "the value is held flat to the window's end");
  assert.doesNotMatch(d, /NaN|Infinity/);
});
