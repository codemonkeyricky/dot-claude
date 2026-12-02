// Shared (Node and browser): API-equivalent list-price cost of one assistant turn.
// Rates live in pricing.json at the repo root and are editable there.
import pricing from "../pricing.json" with { type: "json" };

interface Tier {
  in: number;
  out: number;
  cacheRead: number;
}

interface ModelPrice extends Tier {
  fast?: { in: number; out: number };
  longPrompt?: Tier & { over: number };
}

export interface TokenStats {
  in: number;
  cacheWrite: number;
  cacheRead: number;
  out: number;
  ctx: number;
  supported: boolean;
}

const CODEX_IDS = ["gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"] as const;

function codexId(model: string): string | null {
  const normalized = model.trim().toLowerCase();
  for (const id of CODEX_IDS) {
    if (normalized === id || normalized === `${id}[1m]`) return id;
  }
  return null;
}

interface Pricing {
  _source: string;
  models: Record<string, ModelPrice>;
  cacheWrite5mMult: number;
  cacheWrite1hMult: number;
}

const PRICING = pricing as Pricing;

export interface TurnCost {
  usd: number;
  unpriced: boolean; // model not in pricing.json
}

function num(v: unknown): number {
  return typeof v === "number" && Number.isFinite(v) ? v : 0;
}

function hasKey(obj: object, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

// Exact key, then the id without a trailing -YYYYMMDD date, then the longest key that prefixes the id.
export function priceFor(model: string): ModelPrice | null {
  const models = PRICING.models;
  const codex = codexId(model);
  if (codex) return models[codex];
  if (hasKey(models, model)) return models[model];
  const stripped = model.replace(/-\d{8}$/, "");
  if (stripped !== model && hasKey(models, stripped)) return models[stripped];
  let best: string | null = null;
  for (const key of Object.keys(models)) {
    if (model.startsWith(key) && (best === null || key.length > best.length)) best = key;
  }
  if (CODEX_IDS.some((id) => model.trim().toLowerCase().startsWith(id))) return null;
  return best === null ? null : models[best];
}

function tokenCount(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return null;
  return value;
}

// Shared decoding for live and static views. OpenAI totals include cached input, while Claude
// bridge counters split cache reads from uncached input. Unsupported or contradictory shapes stay
// unpriced rather than inventing token buckets.
export function tokenStats(model: string | undefined, usage: Record<string, unknown>): TokenStats {
  const id = model ? codexId(model) : null;
  if (!id) {
    const input = num(usage.input_tokens);
    const cacheWrite = num(usage.cache_creation_input_tokens);
    const cacheRead = num(usage.cache_read_input_tokens);
    const out = num(usage.output_tokens);
    return { in: input, cacheWrite, cacheRead, out, ctx: input + cacheWrite + cacheRead, supported: true };
  }

  const unsupported = (output = 0): TokenStats => ({
    in: 0, cacheWrite: 0, cacheRead: 0, out: output, ctx: 0, supported: false,
  });
  const outputRaw = usage.output_tokens ?? usage.completion_tokens;
  const out = tokenCount(outputRaw);
  if (out === null || !Number.isInteger(out)) return unsupported();

  // Codex exposes OpenAI-style totals as prompt_tokens/input_tokens (including cached input),
  // while the Claude bridge uses input_tokens for uncached input plus a separate cache-read count.
  // Cache writes are not priced on these models; reject either wire format when present and nonzero.
  const writeCounters = [usage.cache_creation_input_tokens, usage.cache_write_input_tokens];
  for (const value of writeCounters) {
    if (value !== undefined) {
      const count = tokenCount(value);
      if (count === null || !Number.isInteger(count) || count > 0) return unsupported(out);
    }
  }
  if (usage.cache_creation !== undefined) return unsupported(out);

  const inputs: number[] = [];
  for (const value of [usage.prompt_tokens, usage.input_tokens]) {
    if (value !== undefined) {
      const count = tokenCount(value);
      if (count === null || !Number.isInteger(count)) return unsupported(out);
      inputs.push(count);
    }
  }
  if (inputs.length === 0 || (inputs.length === 2 && inputs[0] !== inputs[1])) return unsupported(out);
  const inputCount = inputs[0];

  const bridgeRaw = usage.cache_read_input_tokens;
  const cachedValues: number[] = [];
  const detailsValues: unknown[] = [usage.prompt_tokens_details, usage.input_tokens_details];
  for (const raw of detailsValues) {
    if (raw !== undefined) {
      if (!raw || typeof raw !== "object" || Array.isArray(raw)) return unsupported(out);
      const value = (raw as Record<string, unknown>).cached_tokens;
      if (value !== undefined) cachedValues.push(value as number);
    }
  }
  for (const raw of [usage.cached_tokens, usage.cached_input_tokens]) {
    if (raw !== undefined) cachedValues.push(raw as number);
  }
  const cachedCounts = cachedValues.map(tokenCount);
  if (cachedCounts.some((value) => value === null || !Number.isInteger(value))) return unsupported(out);
  if (cachedCounts.length > 1 && cachedCounts.some((value) => value !== cachedCounts[0])) return unsupported(out);
  const cached = cachedCounts[0] ?? null;

  if (bridgeRaw !== undefined) {
    const bridgeRead = tokenCount(bridgeRaw);
    if (bridgeRead === null || !Number.isInteger(bridgeRead)) return unsupported(out);
    if (cached !== null && cached !== bridgeRead) return unsupported(out);
    if (cached !== null) {
      if (cached > inputCount) return unsupported(out);
      return { in: inputCount - cached, cacheWrite: 0, cacheRead: cached, out, ctx: inputCount, supported: true };
    }
    return { in: inputCount, cacheWrite: 0, cacheRead: bridgeRead, out, ctx: inputCount + bridgeRead, supported: true };
  }

  if (cached !== null) {
    if (cached > inputCount) return unsupported(out);
    return { in: inputCount - cached, cacheWrite: 0, cacheRead: cached, out, ctx: inputCount, supported: true };
  }
  return { in: inputCount, cacheWrite: 0, cacheRead: 0, out, ctx: inputCount, supported: true };
}

// 5m/1h cache-creation split from usage.cache_creation. Without it, all cache creation is 5m.
// The 1h part is taken as given; the 5m part is ephemeral_5m when present, else what is left of
// cache_creation_input_tokens after 1h. Any remainder not covered by the split is treated as 5m,
// so a split that only carries the 1h count never double-counts.
export function cacheSplit(usage: Record<string, unknown>): { w5: number; w1: number } {
  const cc = num(usage.cache_creation_input_tokens);
  const split = usage.cache_creation;
  const s = split && typeof split === "object" ? (split as Record<string, unknown>) : null;
  const w1 = s ? Math.max(0, num(s.ephemeral_1h_input_tokens)) : 0;
  let w5 = s && typeof s.ephemeral_5m_input_tokens === "number" ? num(s.ephemeral_5m_input_tokens) : Math.max(0, cc - w1);
  const rest = cc - w1 - w5;
  if (rest > 0) w5 += rest;
  return { w5, w1 };
}

export function turnCost(model: string | undefined, usage: Record<string, unknown>): TurnCost {
  // Synthetic placeholder messages are not billed and are not "unpriced".
  if (!model || model.startsWith("<")) return { usd: 0, unpriced: false };
  const stats = tokenStats(model, usage);
  if (!stats.supported) return { usd: 0, unpriced: true };
  const { in: input, cacheWrite: cc, cacheRead: cr, out } = stats;
  const p = priceFor(model);
  if (!p) return { usd: 0, unpriced: true };

  let rIn = p.in;
  let rOut = p.out;
  let rCr = p.cacheRead;
  if (usage.speed === "fast" && p.fast) {
    rIn = p.fast.in;
    rOut = p.fast.out;
    // Prompt-caching multipliers apply on top of fast pricing: cache read keeps the standard
    // cache-read/input ratio of the model, applied to the fast input rate. Cache writes already
    // use rIn (fast), so 5m = 1.25x and 1h = 2x fast input.
    rCr = p.in > 0 ? p.fast.in * (p.cacheRead / p.in) : 0;
  }
  if (p.longPrompt && input + cc + cr > p.longPrompt.over) {
    rIn = p.longPrompt.in;
    rOut = p.longPrompt.out;
    rCr = p.longPrompt.cacheRead;
  }

  const { w5, w1 } = codexId(model) ? { w5: 0, w1: 0 } : cacheSplit(usage);

  const usd =
    (input * rIn +
      w5 * rIn * PRICING.cacheWrite5mMult +
      w1 * rIn * PRICING.cacheWrite1hMult +
      cr * rCr +
      out * rOut) /
    1e6;
  return { usd, unpriced: false };
}

// Output tokens per API-list-price dollar. Null when the cost is zero/unknown or inputs are not finite.
export function outPerUsd(outTokens: number, usd: number): number | null {
  if (!Number.isFinite(outTokens) || !Number.isFinite(usd) || usd <= 0) return null;
  return outTokens / usd;
}

// Table/tooltip/status text: "—" for null, else thousands with one decimal and a "k" suffix (78912 -> "78.9k").
export function fmtOutPerUsd(v: number | null): string {
  if (v === null) return "—";
  return `${(v / 1000).toLocaleString("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 })}k`;
}
