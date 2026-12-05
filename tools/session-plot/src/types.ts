export type Kind = "main" | "executor" | "reviewer" | "skill-fork" | "other";

export interface Point {
  t: number; // epoch ms
  ctx: number; // context tokens (input + cache creation + cache read)
  out: number; // output tokens
  cost: number; // API-equivalent list-price cost of this turn, USD
}

export interface Series {
  id: string;
  label: string;
  kind: Kind;
  agentType?: string;
  model?: string;
  spawn?: number; // epoch ms
  start: number; // epoch ms
  end: number; // epoch ms
  points: Point[];
  peakCtx: number;
  turns: number;
  outputTokens: number;
  costUsd: number;
}

export interface SessionData {
  id: string;
  source?: "codex"; // omitted for Claude Code
  title: string;
  main: Series;
  subagents: Series[]; // sorted by spawn
  compactions: number[]; // epoch ms, merged within 120 s
  totalCostUsd: number; // main + all subagents
  unpricedModels: string[]; // model ids with no entry in pricing.json
}

export interface SessionSummary {
  id: string;
  source?: "codex";
  projectDir: string;
  title: string;
  mtime: number;
  sizeBytes: number;
  subagentCount: number;
}

// ---- live monitor ----

export interface LiveTokens {
  cost: number;
  out: number;
  in: number;
  cacheWrite: number;
  cacheRead: number;
}

export interface LiveMinute {
  t: number; // epoch ms, start of the minute
  byModel: Record<string, LiveTokens>;
}

// Token counts split by kind, summed over messages (one count per message id).
export interface TokenSplit {
  in: number;
  cacheWrite: number;
  cacheRead: number;
  out: number;
}

export interface LiveSubagent {
  id: string;
  label: string;
  agentType?: string;
  model?: string;
  ctx: number; // latest turn context
  lastActivity: number; // epoch ms
  costUsd: number; // all turns so far
  tokens: TokenSplit; // all turns so far
}

// One model's share of a session's today totals. Same window and inclusion (main and subagents)
// as costToday and tokToday, so the cost and token sums over byModel equal those totals.
export interface LiveModelShare {
  model: string;
  cost: number;
  tokens: TokenSplit;
}

export interface LiveSession {
  id: string;
  source?: "codex";
  projectDir: string;
  title: string;
  lastActivity: number; // epoch ms
  mainModel?: string;
  mainCtx: number; // latest main turn context (0 when no main turns)
  mainContextWindow?: number; // reported by Codex
  mainPeakCtx: number;
  mainTurns: number;
  costToday: number;
  costLastHour: number;
  tokToday: TokenSplit; // main and subagents, same boundaries as costToday
  tokLastHour: TokenSplit; // main and subagents, same boundaries as costLastHour
  byModel: LiveModelShare[]; // today, sorted by cost descending
  subagentCount: number;
  activeSubagents: LiveSubagent[];
  branches: LiveBranches; // main session as trunk, each subagent as a branch (see livebranches.ts)
  // out/$ over time: 5-minute buckets (epoch-aligned, t = bucket start) of output tokens and list-price
  // dollars over main and subagent messages, non-empty buckets only, within the 8 h before branches.end.
  outSeries?: { t: number; out: number; usd: number }[];
  // Output tokens and dollars of the session (main and subagents, since session start) that come before
  // or outside the outSeries buckets. The cumulative out/$ plots start their running sums from this.
  outBase?: { out: number; usd: number };
  // out/$ over the past hour: 1-minute buckets (epoch-aligned, t = minute start) of output tokens and list-price
  // dollars over exactly the messages counted in totals.outLastHour and costLastHour (main and subagents, t >= now - 1 h),
  // non-empty buckets only, ascending. Summed over all sessions they equal the totals.
  outHour?: { t: number; out: number; usd: number }[];
}

// One subagent drawn as a branch: it forks off the trunk at `fork` and merges back at `merge`.
export interface LiveBranch {
  id: string;
  label: string;
  model?: string;
  agentType?: string;
  fork: number; // epoch ms, first message
  merge: number; // epoch ms, last message (never before fork)
  lane: number; // 0 is the trunk; positive lanes are drawn above it
  active: boolean; // still running: drawn open-ended, not merged back
}

export interface LiveBranches {
  start: number; // epoch ms of the earliest message in the session, 0 when none
  end: number; // epoch ms of the latest message, 0 when none
  trunk: [number, number][]; // main-session activity segments, [first, last] epoch ms
  branches: LiveBranch[]; // sorted by fork, then id
  agenticMs: number; // union of all subagent [fork, merge] intervals
  activeMs: number; // union of trunk segments and subagent intervals
  maxLane: number; // largest |lane| before clamping
  mainTurns: number; // main-session messages (the trunk's turns)
  agenticTurns: number; // main turns that ran while at least one subagent was working
  // Model runs along the trunk (see trunkRunsOf in livebranches.ts). Absent when no main messages were given.
  trunkRuns?: { from: number; to: number; model?: string }[];
}

export interface LiveSnapshot {
  now: number; // epoch ms, server clock
  windowMin: number;
  totals: {
    costToday: number;
    costLastHour: number;
    outLastHour: number;
    outToday: number;
    cost7d: number; // sum of costByDay: 7 calendar days including today, API list price
    costByDay: { day: number; cost: number }[]; // exactly 7, oldest first; day = local midnight (epoch ms)
  };
  perMinute: LiveMinute[]; // oldest first, windowMin entries
  sessions: LiveSession[]; // most recent activity first, active within 24 h (totals cover 7 days)
  bash?: LiveBashStats; // Bash tool calls of the last 24 h, main and subagent transcripts (see bashstats.ts)
}

// ---- live bash (see bashstats.ts) ----

// "run": the command did work. "wait": the command only polled or slept (see waitsOn).
export type BashKind = "run" | "wait";

// One Bash tool call as the live payload carries it.
export interface BashCall {
  sessionId: string;
  agentId: string | null; // null = main session
  start: number; // epoch ms, tool_use line
  ms: number; // duration (0 for background launches excluded from totals)
  key: string; // normalized command key, e.g. "npm run gates" or "loop: node b.mjs"
  cmd: string; // first 500 chars of the command
  isError: boolean;
  capped: boolean; // duration is at a timeout limit: real runtime unknown
  kind: BashKind;
  waitsOn: string | null; // key of the background launch being waited on
}

// One command key (or "(wait, unattributed)") aggregated over a window.
export interface BashGroup {
  key: string;
  count: number; // run calls only (wait time does not add to count or percentiles)
  runMs: number;
  waitMs: number; // wait spans charged to this key via waitsOn
  totalMs: number; // runMs + waitMs
  p50: number; // over run calls
  p90: number;
  max: number; // longest run call
  errors: number; // run calls with is_error
  capped: number; // run calls flagged capped
  sample: string; // cmd of the slowest call in the group (500 chars)
  example: BashExample; // the slowest run, or the longest wait charged to the group when it has no run
}

// The example call of a group: where it ran, so an investigation prompt can point at it.
export interface BashExample {
  cwd: string | null; // top-level "cwd" of the transcript line that carries the Bash tool_use
  transcript: string | null; // absolute path of the JSONL file the call came from (the subagent file for subagents)
  sessionId: string;
  agentId: string | null; // null = main session
  start: number; // epoch ms, tool_use line
  ms: number;
  capped: boolean; // at a time limit: ms is a floor
  kind: BashKind; // "wait" when the group has no run and this is its longest wait
  cmd: string; // up to 2000 chars (the 500-char limit of BashCall does not apply here)
  cmdTruncated: boolean; // cmd was cut at 2000 chars
}

export interface BashSessionStats {
  busyPct: number; // 0-100, union of non-gap, non-bg Bash time over the window
  bashMs: number; // that union, in ms
  calls: number; // Bash calls in the window, background launches included
}

export interface LiveBashStats {
  groups: BashGroup[]; // top 12 by totalMs
  slowest: BashCall[]; // top 20 non-gap, non-bg by ms
  stalled: BashCall[]; // gap spans, longest first, max 20
  perSession: Record<string, BashSessionStats>;
  calls: number; // all Bash calls passed in
  totalMs: number; // sum of groups totalMs
}

// A Claude Code task or Codex checklist step served by /api/live/tasks.
export interface LiveTask {
  id: string;
  subject: string;
  description?: string;
  status: string;
  owner?: string;
  blockedBy: string[];
  updatedMs: number; // epoch ms
}
