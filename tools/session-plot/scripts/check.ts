// Sanity check against one session (given as the first argument). Prints the numbers used for acceptance.
import { parseSessionDetailed } from "../src/parse";
import { cacheSplit, priceFor, turnCost } from "../src/cost";
import pricing from "../pricing.json" with { type: "json" };

const id = process.argv[2];
if (!id) {
  console.error("usage: npm run check -- <sessionId>");
  process.exit(1);
}
const { data, stats, sample: pick } = parseSessionDetailed(id);
const all = [data.main, ...data.subagents];
const first = Math.min(...all.map((s) => s.start));
const last = Math.max(...all.map((s) => s.end));
const r = (n: number): number => Math.round(n * 1e4) / 1e4;

const subCost = data.subagents.reduce((acc, s) => acc + s.costUsd, 0);
console.log(
  JSON.stringify(
    {
      mainTurns: data.main.turns,
      mainPeakCtx: data.main.peakCtx,
      subagents: data.subagents.length,
      spawnFromToolUse: stats.spawnFromToolUse,
      spawnFallback: stats.spawnFallback,
      kinds: stats.kinds,
      compactions: data.compactions.length,
      firstTs: new Date(first).toISOString(),
      lastTs: new Date(last).toISOString(),
      totalCostUsd: r(data.totalCostUsd),
      mainCostUsd: r(data.main.costUsd),
      subagentCostUsd: r(subCost),
      costByModel: Object.fromEntries(
        Object.entries(stats.costByModel)
          .sort((a, b) => b[1] - a[1])
          .map(([m, c]) => [m, r(c)]),
      ),
      unpricedModels: data.unpricedModels,
    },
    null,
    2,
  ),
);

// Hand-verify a priced request from the main transcript.
if (!pick) {
  if (data.source !== "codex") throw new Error("no priced assistant turn found");
  console.log("No priced request to verify.");
  process.exit(0);
}

const u = pick.usage;
const p = priceFor(pick.model);
if (!p) throw new Error(`no rates for ${pick.model}`);
const input = u.input_tokens ?? 0;
const cc = u.cache_creation_input_tokens ?? 0;
const cr = u.cache_read_input_tokens ?? 0;
const out = u.output_tokens ?? 0;
const { w5, w1 } = cacheSplit(u);
let rIn = p.in;
let rOut = p.out;
let rCr = p.cacheRead;
if (u.speed === "fast" && p.fast) {
  rIn = p.fast.in;
  rOut = p.fast.out;
  rCr = p.fast.in * (p.cacheRead / p.in); // cache read keeps the standard cache-read/input ratio
}
if (p.longPrompt && input + cc + cr > p.longPrompt.over) {
  rIn = p.longPrompt.in;
  rOut = p.longPrompt.out;
  rCr = p.longPrompt.cacheRead;
}
const terms = {
  input: (input * rIn) / 1e6,
  write5m: (w5 * rIn * pricing.cacheWrite5mMult) / 1e6,
  write1h: (w1 * rIn * pricing.cacheWrite1hMult) / 1e6,
  cacheRead: (cr * rCr) / 1e6,
  output: (out * rOut) / 1e6,
};
const handTotal = terms.input + terms.write5m + terms.write1h + terms.cacheRead + terms.output;
const computed = turnCost(pick.model, u).usd;

const codex = data.source === "codex";
console.log(`--- hand-verified ${codex ? "request" : "turn"} ---`);
console.log(`${codex ? "request" : "message"} id: ${pick.id}`);
console.log(`model: ${pick.model}`);
console.log(`usage: ${JSON.stringify(u)}`);
console.log(
  `rates per M: in ${rIn}, out ${rOut}, cacheRead ${rCr}; write5m x${pricing.cacheWrite5mMult}, write1h x${pricing.cacheWrite1hMult}`,
);
console.log(
  `arithmetic: ${input}*${rIn}/1e6 = ${terms.input.toExponential(4)}; ` +
    `${w5}*${rIn}*${pricing.cacheWrite5mMult}/1e6 = ${terms.write5m.toExponential(4)}; ` +
    `${w1}*${rIn}*${pricing.cacheWrite1hMult}/1e6 = ${terms.write1h.toExponential(4)}; ` +
    `${cr}*${rCr}/1e6 = ${terms.cacheRead.toExponential(4)}; ` +
    `${out}*${rOut}/1e6 = ${terms.output.toExponential(4)}`,
);
console.log(`hand total: $${handTotal.toExponential(6)}; turnCost: $${computed.toExponential(6)}; match: ${Math.abs(handTotal - computed) < 1e-12}`);
