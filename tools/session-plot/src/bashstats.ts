// Pure module (no fs, no DOM): Bash tool calls from Claude Code transcripts are paired into timed
// spans, keyed by command, classified as run or wait, and aggregated. Safe to bundle for the browser.
import type { BashCall, BashExample, BashGroup, BashKind, BashSessionStats, LiveBashStats } from "./types";

export type { BashCall, BashExample, BashGroup, BashKind, BashSessionStats, LiveBashStats } from "./types";

export interface BashSpan {
  sessionId: string;
  agentId: string | null; // null = main session
  sub: boolean; // true when agentId is set
  start: number; // epoch ms, tool_use line
  end: number; // epoch ms, tool_result line
  ms: number;
  cmd: string; // first 500 chars of the command (classification used the full command)
  cmdFull: string; // first EXAMPLE_CMD_MAX chars, kept for a group's example (see exampleOf)
  cmdTruncated: boolean; // the command was longer than cmdFull
  cwd: string | null; // top-level "cwd" of the transcript line that carries the tool_use
  transcript: string | null; // absolute path of the JSONL file (BashPairMeta.transcript)
  key: string;
  isError: boolean;
  bg: boolean; // run_in_background: excluded from all duration totals
  gap: boolean; // stalled: excluded from all totals
  capped: boolean; // real runtime unknown (at a timeout limit, or the output says so)
  kind: BashKind;
  waitsOn: string | null;
}

export interface BashPairMeta {
  sessionId: string;
  agentId: string | null; // null = main session
  transcript?: string | null; // absolute path of the JSONL file being paired
}

export interface BashPairer {
  // Feed one parsed JSONL line (a JSON string is also accepted). Returns spans completed by this line.
  push(line: unknown): BashSpan[];
  // True when a Bash tool call with this id is still waiting for its result.
  awaits(id: string): boolean;
}

// A session's own extent in epoch ms (first to last activity over its transcripts).
export interface SessionSpan {
  start: number;
  end: number;
}

const DEFAULT_TOOL_TIMEOUT_MS = 120_000;
const GAP_SLACK_MS = 60_000;
const CAP_FRACTION = 0.95;
const CMD_MAX = 500;
// Longest command kept for a group's example (re-runnable text). Spans keep this much each; see the memory note in the report.
export const EXAMPLE_CMD_MAX = 2000;
const KEY_MAX = 160;
const PENDING_CAP = 200;
const LAUNCH_CAP = 20;
const HISTORY_CAP = 200;
const SEEN_CAP = 1000;
const TEXT_SCAN_MAX = 20_000;
export const UNATTRIBUTED = "(wait, unattributed)";
const STALLED_MAX = 20;
const SLOWEST_MAX = 20;
const GROUPS_MAX = 12;

const UNIT_MS: Record<string, number> = { "": 1000, s: 1000, m: 60_000, h: 3_600_000, d: 86_400_000 };
const RUNNERS = new Set(["node", "tsx", "ts-node", "python3", "python", "bash", "sh", "deno", "bun"]);
// Commands that only set up the shell: skipped when picking a fallback key.
const TRIVIAL = new Set(["cd", "export", "set", "unset", "source", "echo", "printf", "true", "false", ":", "exit", "[", "test", "time", "nohup", "timeout"]);
// Setup and scratch commands that never win a fallback key when a later segment does the real work.
const SETUP = new Set([
  ...TRIVIAL, "mkdir", "rm", "cp", "mv", "ls", "touch", "chmod", "ln", "tee", "cat", "head", "tail", "wc", "sleep",
  "grep", "cut", "sort", "uniq", "date", "ps", "pgrep", "printf", "wait",
  "break", "continue", "[[", "((", "if", "then", "else", "fi", "do", "done", "while", "until", "for", "return",
]);
const GIT_SETUP = new Set(["add", "status", "log", "diff", "show", "rev-parse", "fetch", "checkout", "branch"]);
// Commands that only poll, wait, test or read output (a segment that is not one of these makes the call a
// run). Shell control words (break, [[, ((, ...) count too. A waiting construct is still required.
const WAIT_PROGS = new Set([
  "sleep", "tail", "pgrep", "ps", "cat", "echo", "printf", "head", "wc", "cut", "sort", "uniq", "ls", "date",
  "grep", "[", "[[", "((", "test", "wait", "break", "continue", "true", "false", ":", "exit", "return",
  "tr", "diff", "uptime", // read output only (report lines after a poll)
]);
// Shell-state commands ignored when deciding run vs wait.
const NEUTRAL = new Set(["cd", "export", "set", "unset", "source"]);
// Heredoc operator <<WORD, <<-WORD, <<'WORD' (here-strings "<<<" excluded). The body is not a command.
const HEREDOC_OP = /(?<!<)<<-?(['"]?)([A-Za-z_]\w*)\1/g;
const HEREDOC_MARK = /(?<!<)<<-?['"]?[A-Za-z_]/;
// `read -t N name < /dev/zero`: /dev/zero never ends the read, so the timeout N is the only exit. Used as a
// sleep substitute in poll loops. A timed read from a pipe or a file is not this shape and stays a run.
const TIMED_SLEEP = /(?:^|[\s'"(;&|])read\b[^'"\n;&|]*?-t\s*\d+(?:\.\d+)?[^'"\n;&|]*?<\s*\/dev\/zero(?![\w/.-])/;

// ---- text helpers ----

interface Seg {
  text: string;
  sep: string; // separator that follows this segment: "&&", "||", ";", "|", "&", "\n" or ""
}

// Splits on top-level separators (not inside quotes). `&` alone splits only when it is a
// background operator: not part of `&&`, `2>&1`, `&>` or `>&`.
function splitTop(s: string): Seg[] {
  const out: Seg[] = [];
  let cur = "";
  let quote: string | null = null;
  let depth = 0; // inside $( ... ): separators are part of the substitution
  for (let i = 0; i < s.length; i++) {
    const c = s[i] ?? "";
    if (quote) {
      cur += c;
      if (c === "\\" && quote === '"' && i + 1 < s.length) {
        i++;
        cur += s[i] ?? "";
      } else if (c === quote) {
        quote = null;
      }
      continue;
    }
    if (c === "\\" && i + 1 < s.length) {
      cur += c + (s[i + 1] ?? "");
      i++;
      continue;
    }
    if (c === '"' || c === "'") {
      quote = c;
      cur += c;
      continue;
    }
    const next = s[i + 1] ?? "";
    const prev = s[i - 1] ?? "";
    if (c === "$" && next === "(") {
      depth++;
      cur += "$(";
      i++;
      continue;
    }
    if (depth > 0) {
      if (c === "(") depth++;
      else if (c === ")") depth--;
      cur += c;
      continue;
    }
    let sep = "";
    if (c === "&" && next === "&") sep = "&&";
    else if (c === "|" && next === "|") sep = "||";
    else if (c === "|") sep = "|";
    else if (c === ";") sep = ";";
    else if (c === "\n") sep = "\n";
    else if (c === "&" && prev !== ">" && prev !== "<" && next !== ">") sep = "&";
    if (sep) {
      out.push({ text: cur.trim(), sep });
      cur = "";
      i += sep.length - 1;
      continue;
    }
    cur += c;
  }
  out.push({ text: cur.trim(), sep: "" });
  return out.filter((seg) => seg.text.length > 0);
}

function unquote(t: string): string {
  if (t.length >= 2 && (t.startsWith('"') || t.startsWith("'")) && t.endsWith(t.charAt(0))) return t.slice(1, -1);
  return t;
}

// Words of one segment with redirections removed.
function argvOf(text: string): string[] {
  const toks = text.match(/"[^"]*"|'[^']*'|\S+/g) ?? [];
  const out: string[] = [];
  for (let i = 0; i < toks.length; i++) {
    const t = toks[i] ?? "";
    if (/^(?:\d*|&)>&\d+$/.test(t)) continue; // 2>&1
    if (/^(?:\d*|&)(?:>>?|<)$/.test(t)) {
      i++; // redirect with the target as the next word
      continue;
    }
    if (/^(?:\d*|&)(?:>>?|<)/.test(t)) continue; // inline target, e.g. >/dev/null
    out.push(unquote(t));
  }
  return out;
}

function nextToken(s: string, from: number): { text: string; end: number } | null {
  const re = /\s*(\S+)/y;
  re.lastIndex = from;
  const m = re.exec(s);
  if (!m) return null;
  return { text: m[1] ?? "", end: re.lastIndex };
}

// `timeout [-flags [arg]] N[smh]` at the start of s: the wrapper limit in ms and the rest of s.
function consumeTimeout(s: string): { ms: number; rest: string } | null {
  const head = /^timeout\s+/.exec(s);
  if (!head) return null;
  let i = head[0].length;
  for (let guard = 0; guard < 20; guard++) {
    const tk = nextToken(s, i);
    if (!tk) return null;
    i = tk.end;
    if (tk.text.startsWith("-")) {
      if (tk.text === "-k" || tk.text === "-s" || tk.text === "--kill-after" || tk.text === "--signal") {
        const arg = nextToken(s, i);
        if (!arg) return null;
        i = arg.end;
      }
      continue;
    }
    const d = /^(\d+(?:\.\d+)?)([smhd]?)$/.exec(tk.text);
    if (!d) return null;
    return { ms: Number(d[1]) * (UNIT_MS[d[2] ?? ""] ?? 1000), rest: s.slice(i).trimStart() };
  }
  return null;
}

// The quoted (or bare) argument of `bash -c`, without its quotes.
function unwrapQuoted(rest: string): string {
  const q = rest.charAt(0);
  if (q === "'" || q === '"') {
    for (let j = 1; j < rest.length; j++) {
      const c = rest.charAt(j);
      if (q === '"' && c === "\\") {
        j++;
        continue;
      }
      if (c === q) return rest.slice(1, j);
    }
    return rest.slice(1);
  }
  return /^\S+/.exec(rest)?.[0] ?? "";
}

// Removes leading wrappers (cd, VAR=val, export, timeout, time, nohup, set, source, bash -c) until
// none is left. Wrapper timeouts are pushed into `timeouts` in ms.
function stripLeading(input: string, timeouts: number[]): string {
  let s = input.trim();
  for (let guard = 0; guard < 50; guard++) {
    const before = s;
    s = s.replace(/^\s*(?:&&|\|\||;|\n)\s*/, "");
    s = s.replace(/^cd\s+(?:"[^"]*"|'[^']*'|[^\s;&|\n]+)[ \t]*(?:&&|;|\n)\s*/, "");
    s = s.replace(/^set\s+-[^\n;&|]*?(?:;|\n|&&)\s*/, "");
    s = s.replace(/^source\s+[^\s;&|]+[ \t]*(?:&&|;|\n)\s*/, "");
    s = s.replace(/^export\s+(?=[A-Za-z_])/, "");
    s = s.replace(/^[A-Za-z_]\w*=(?:"[^"]*"|'[^']*'|[^\s;&|]*)[ \t]*/, "");
    const t = consumeTimeout(s);
    if (t) {
      timeouts.push(t.ms);
      s = t.rest;
    }
    s = s.replace(/^time\s+(?:-p\s+)?/, "");
    s = s.replace(/^nohup\s+/, "");
    s = s.replace(/^(?:setsid|nice(?:\s+-n\s*-?\d+)?)\s+/, "");
    s = s.replace(/^env\s+(?:[A-Za-z_]\w*=\S*\s+)*/, "");
    const bc = /^(?:bash|sh)\s+-l?c\s+/.exec(s);
    if (bc) s = unwrapQuoted(s.slice(bc[0].length));
    s = s.trimStart();
    if (s === before) break;
  }
  return s;
}

// ---- classification ----

// `$TSX` -> "tsx" when the variable names a runner; otherwise the word unchanged.
function progName(a: string): string {
  const m = /^\$\{?([A-Za-z_]\w*)\}?$/.exec(a);
  if (m) {
    const lower = (m[1] ?? "").toLowerCase();
    if (RUNNERS.has(lower)) return lower;
  }
  return a;
}

// The key of a segment that runs a script or tool, or null when it is not one.
function scriptKey(argv: string[], heredoc = false): string | null {
  const p = progName(argv[0] ?? "");
  if (p === "npm") {
    let i = 1;
    while (i < argv.length && (argv[i] ?? "").startsWith("-")) i++;
    const sub = argv[i];
    if (sub === "run" || sub === "run-script") {
      const name = argv.slice(i + 1).find((a) => !a.startsWith("-"));
      return name ? `npm run ${name}` : null;
    }
    if (sub === "test" || sub === "t") return "npm test";
    return null;
  }
  if (p === "npx") {
    let i = 1;
    while (i < argv.length && (argv[i] ?? "").startsWith("-")) i++;
    const tool = argv[i];
    if (!tool) return null;
    if (RUNNERS.has(progName(tool))) return scriptKey(argv.slice(i));
    return `npx ${tool}`;
  }
  if (RUNNERS.has(p)) {
    if (/^python3?$/.test(p) && argv[1] === "-m" && argv[2]) return `${p} -m ${argv[2]}`;
    if (argv.some((a, i) => i > 0 && (a === "-e" || a === "-c" || a === "-p" || a === "--eval" || a === "--print"))) {
      return null;
    }
    const file = argv
      .slice(1)
      .find((a) => !a.startsWith("-") && (a.includes("/") || /\.[A-Za-z0-9]+$/.test(a)));
    // A runner fed by a heredoc (python3 - <<EOF) is keyed by the runner, not by a file.
    if (!file) return heredoc ? `${p} heredoc` : null;
    return `${p} ${file.split("/").pop() ?? file}`;
  }
  return null;
}

function isWaitArgv(a: string[]): boolean {
  const p = a[0] ?? "";
  if (WAIT_PROGS.has(p)) return true;
  if (p === "kill") return a.includes("-0");
  return false;
}

function hasWaitConstruct(a: string[]): boolean {
  const p = a[0] ?? "";
  if (p === "sleep" || p === "pgrep" || p === "wait") return true;
  if (p === "tail") return a.slice(1).some((x) => /^-[A-Za-z]*[fF]/.test(x) || x === "--follow");
  if (p === "kill") return a.includes("-0");
  return false;
}

function isSetup(a: string[]): boolean {
  const p = progName(a[0] ?? "");
  if (p === "git") return GIT_SETUP.has(a[1] ?? "");
  return SETUP.has(p);
}

// A word that names a file or folder (a slash or an extension): a later poll that repeats it is a wait on it.
function isPathLike(a: string): boolean {
  return a.length >= 4 && (a.includes("/") || /\.[A-Za-z0-9]+$/.test(a));
}

// Heredoc bodies are dropped (their lines are data, not commands); the "<<WORD" operator stays.
function stripHeredocs(cmd: string): string {
  if (!cmd.includes("<<")) return cmd;
  const out: string[] = [];
  const open: string[] = [];
  for (const line of cmd.split("\n")) {
    if (open.length > 0) {
      if (line.trim() === open[0]) open.shift();
      continue;
    }
    out.push(line);
    for (const m of line.matchAll(HEREDOC_OP)) open.push(m[2] ?? "");
  }
  return out.join("\n");
}

// The words of one segment after leading keywords (if, then, do, while, ...), subshell/negation marks
// and wrappers. `loop` is set by a for/while/until header; a for header is only a word list.
function segmentWords(text: string): { argv: string[]; loop: string } {
  let s = text.trim();
  let loop = "";
  for (let guard = 0; guard < 20; guard++) {
    const before = s;
    const kw = /^(if|then|else|elif|do|while|until|for)(?![\w./-])\s*/.exec(s);
    if (kw) {
      const word = kw[1] ?? "";
      if (word === "while" || word === "until" || word === "for") loop = word;
      s = s.slice(kw[0].length);
    }
    s = s.replace(/^(?:\{|!|\((?!\())\s*/, "");
    if (/^(?:fi|done|esac|\}|\))$/.test(s)) s = "";
    s = stripLeading(s, []).trim();
    if (s === before) break;
  }
  return loop === "for" ? { argv: [], loop } : { argv: argvOf(s), loop };
}

function fallbackKey(argvs: string[][], raw: string): string {
  const first = argvs.find((a) => !isSetup(a)) ?? argvs[0];
  if (first && first.length > 0) return first.slice(0, 2).join(" ");
  return raw.trim().split(/\s+/).slice(0, 2).join(" ") || "(empty)";
}

interface Analysis {
  key: string;
  kind: BashKind;
  launchKey: string | null; // the script this call runs with "&"
  launchNames: string[]; // file-like words of the "&" segments
  allNames: string[]; // file-like words of every non-shell-state segment
  construct: boolean; // a loop, sleep, pgrep, wait, tail -f or kill -0 is present
}

function analyze(cmd: string): Analysis {
  try {
    const rest = stripLeading(stripHeredocs(cmd), []);
    let loop = false;
    let whileUntil = false;
    const parts: { argv: string[]; heredoc: boolean; sep: string; sleep: boolean }[] = [];
    for (const seg of splitTop(rest)) {
      const w = segmentWords(seg.text);
      if (w.loop) {
        loop = true;
        if (w.loop !== "for") whileUntil = true;
      }
      if (w.argv.length > 0) {
        parts.push({ argv: w.argv, heredoc: HEREDOC_MARK.test(seg.text), sep: seg.sep, sleep: TIMED_SLEEP.test(seg.text) });
      }
    }
    const argvs = parts.map((p) => p.argv);
    const scripts: string[] = [];
    for (const p of parts) {
      const k = scriptKey(p.argv, p.heredoc);
      if (k && !scripts.includes(k)) scripts.push(k);
    }
    let key = scripts.length > 0 ? scripts.slice(0, 3).join(" + ") : fallbackKey(argvs, rest);
    if (loop) key = `loop: ${key}`;
    key = key.slice(0, KEY_MAX);
    const active = parts.filter((p) => !NEUTRAL.has(progName(p.argv[0] ?? "")));
    const construct = whileUntil || parts.some((p) => p.sleep || hasWaitConstruct(p.argv));
    const kind: BashKind =
      active.length > 0 && active.every((p) => p.sleep || isWaitArgv(p.argv)) && construct ? "wait" : "run";
    let launchKey: string | null = null;
    const launchNames: string[] = [];
    const allNames: string[] = [];
    for (const p of parts) {
      if (NEUTRAL.has(progName(p.argv[0] ?? ""))) continue;
      const names = p.argv.filter(isPathLike);
      allNames.push(...names);
      if (p.sep !== "&") continue;
      launchNames.push(...names);
      if (launchKey === null) launchKey = scriptKey(p.argv, p.heredoc);
    }
    return { key, kind, launchKey, launchNames, allNames, construct };
  } catch {
    return { key: "(unknown)", kind: "run", launchKey: null, launchNames: [], allNames: [], construct: false };
  }
}

// Key of a command: the script or tool it runs, with wrappers removed.
export function normalizeKey(cmd: string): string {
  return analyze(String(cmd ?? "")).key;
}

export function loggedShellSpan(
  meta: BashPairMeta,
  call: { cmd: string; cwd: string | null; end: number; ms: number; isError: boolean; capped: boolean },
): BashSpan {
  const { cmd, cwd, end, ms, isError, capped } = call;
  return {
    sessionId: meta.sessionId,
    agentId: meta.agentId,
    sub: meta.agentId !== null,
    transcript: meta.transcript ?? null,
    start: end - ms,
    end,
    ms,
    cmd: cmd.slice(0, CMD_MAX),
    cmdFull: cmd.slice(0, EXAMPLE_CMD_MAX),
    cmdTruncated: cmd.length > EXAMPLE_CMD_MAX,
    cwd,
    key: normalizeKey(cmd),
    isError,
    capped,
    bg: false,
    gap: false,
    kind: "run",
    waitsOn: null,
  };
}

// Wrapper `timeout N` limits (ms) found anywhere in the command.
function wrapperTimeoutsMs(cmd: string): number[] {
  try {
    const out: number[] = [];
    stripLeading(cmd, out);
    for (const seg of splitTop(cmd)) stripLeading(seg.text.replace(/^do\b\s*/, ""), out);
    return out.filter((ms) => ms > 0);
  } catch {
    return [];
  }
}

// A command backgrounds work when it has a run_in_background flag or a single `&` separator.
function isBackgroundLaunch(cmd: string, bgFlag: boolean): boolean {
  if (bgFlag) return true;
  return splitTop(cmd).some((s) => s.sep === "&");
}

// Output paths of redirections (`> file`, `>> file`); /dev/null and fd duplications are skipped.
function redirectTargets(cmd: string): string[] {
  const out: string[] = [];
  for (const m of cmd.matchAll(/>>?\s*("[^"]*"|'[^']*'|[^\s;&|<>]+)/g)) {
    const t = unquote(m[1] ?? "");
    if (t && !t.startsWith("&") && t !== "/dev/null") out.push(t);
  }
  return out;
}

interface Launch {
  key: string;
  paths: string[]; // redirect targets (output files)
  names: string[]; // file arguments of the launched command
}

// The latest launch whose output file or file argument appears in the wait command. A wait that names
// nothing a launch touched stays unattributed: it is never charged to a guess.
function pickLaunch(launches: readonly Launch[], cmd: string): string | null {
  for (let i = launches.length - 1; i >= 0; i--) {
    const l = launches[i];
    if (l && (l.paths.some((p) => cmd.includes(p)) || l.names.some((n) => cmd.includes(n)))) return l.key;
  }
  return null;
}

// Fallback for a wait that no recent launch explains: the single earlier launch (any age, up to HISTORY_CAP)
// whose output file or file argument the poll names. Two or more matches are ambiguous: stays unattributed.
function pickUniqueLaunch(history: readonly Launch[], cmd: string): string | null {
  let hit: Launch | null = null;
  let count = 0;
  for (const l of history) {
    if (l.paths.some((p) => cmd.includes(p)) || l.names.some((n) => cmd.includes(n))) {
      hit = l;
      count++;
    }
  }
  return count === 1 && hit ? hit.key : null;
}

// A segment that starts with setsid or nohup detaches its command and returns: a launch even without "&".
const DETACH_RE = /^(?:setsid|nohup)\s/;
function isDetachedLaunch(cmd: string): boolean {
  return splitTop(cmd).some((s) => DETACH_RE.test(s.text));
}
function detachedNames(cmd: string): string[] {
  return splitTop(cmd)
    .filter((s) => DETACH_RE.test(s.text))
    .flatMap((s) => argvOf(s.text).filter(isPathLike));
}

// ---- pairing ----

function asRecord(v: unknown): Record<string, unknown> | null {
  return v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function resultText(c: unknown): string {
  if (typeof c === "string") return c.slice(0, TEXT_SCAN_MAX);
  if (Array.isArray(c)) {
    const parts: string[] = [];
    for (const x of c) {
      const r = asRecord(x);
      if (r && typeof r.text === "string") parts.push(r.text);
    }
    return parts.join("\n").slice(0, TEXT_SCAN_MAX);
  }
  return "";
}

interface Pending {
  start: number;
  cwd: string | null;
  cmd: string;
  key: string;
  kind: BashKind;
  waitsOn: string | null;
  bg: boolean;
  timeoutMs: number;
  wrapperMs: number[];
}

// Incremental pairer: feed one line at a time (live tailing) or a whole file via extractBashSpans.
// Memory is bounded: pending calls (200), remembered background launches (20), launch history (200) and seen tool ids (1000).
export function createBashPairer(meta: BashPairMeta): BashPairer {
  const pending = new Map<string, Pending>();
  const seen = new Set<string>();
  const launches: Launch[] = [];
  const history: Launch[] = [];
  const transcript = meta.transcript ?? null;
  // One string per distinct cwd, so spans share it instead of each keeping a copy.
  const cwds = new Map<string, string>();
  const internCwd = (c: string | null): string | null => {
    if (c === null) return null;
    const hit = cwds.get(c);
    if (hit !== undefined) return hit;
    if (cwds.size >= 64) cwds.clear();
    cwds.set(c, c);
    return c;
  };

  const remember = (id: string): void => {
    seen.add(id);
    if (seen.size > SEEN_CAP) {
      const first = seen.values().next();
      if (!first.done) seen.delete(first.value);
    }
  };

  const startCall = (id: string, input: Record<string, unknown>, ts: number, cwd: string | null): void => {
    if (seen.has(id) || pending.has(id)) return; // streamed duplicates: keep the first tool_use
    remember(id);
    const cmd = typeof input.command === "string" ? input.command : "";
    const bg = input.run_in_background === true;
    const t = input.timeout;
    const timeoutMs = typeof t === "number" && Number.isFinite(t) && t > 0 ? t : DEFAULT_TOOL_TIMEOUT_MS;
    const clean = stripHeredocs(cmd);
    const info = analyze(cmd);
    // A call that launches a script with "&" and polls it in the same call spends its time in that
    // script: it is keyed by the launch and runs (it is not an unattributed wait).
    const launchKey = info.construct ? info.launchKey : null;
    const key = launchKey ?? info.key;
    const kind: BashKind = launchKey !== null ? "run" : info.kind;
    // Waits are attributed to launches that started before this call.
    const waitsOn = kind === "wait" ? (pickLaunch(launches, cmd) ?? pickUniqueLaunch(history, cmd)) : null;
    const paths = redirectTargets(clean);
    if (isBackgroundLaunch(clean, bg)) {
      const launch: Launch = { key, paths, names: bg ? info.allNames : info.launchNames };
      launches.push(launch);
      if (launches.length > LAUNCH_CAP) launches.shift();
      history.push(launch);
    } else if (isDetachedLaunch(clean)) {
      history.push({ key: info.key, paths, names: detachedNames(clean) });
    }
    if (history.length > HISTORY_CAP) history.shift();
    pending.set(id, { start: ts, cwd: internCwd(cwd), cmd, key, kind, waitsOn, bg, timeoutMs, wrapperMs: wrapperTimeoutsMs(cmd) });
    if (pending.size > PENDING_CAP) {
      const first = pending.keys().next();
      if (!first.done) pending.delete(first.value);
    }
  };

  const finish = (p: Pending, end: number, item: Record<string, unknown>): BashSpan => {
    const text = resultText(item.content);
    const ms = Math.max(0, end - p.start);
    const gap = !p.bg && ms > p.timeoutMs + GAP_SLACK_MS;
    const limits = [...p.wrapperMs, p.timeoutMs];
    const durationCapped = !p.bg && !gap && limits.some((L) => ms >= L * CAP_FRACTION);
    const textCapped = !p.bg && (/exit code 124\b/i.test(text) || /Command timed out/i.test(text));
    return {
      sessionId: meta.sessionId,
      agentId: meta.agentId,
      sub: meta.agentId !== null,
      start: p.start,
      end,
      ms,
      cmd: p.cmd.slice(0, CMD_MAX),
      cmdFull: p.cmd.slice(0, EXAMPLE_CMD_MAX),
      cmdTruncated: p.cmd.length > EXAMPLE_CMD_MAX,
      cwd: p.cwd,
      transcript,
      key: p.key,
      isError: item.is_error === true,
      bg: p.bg,
      gap,
      capped: durationCapped || textCapped,
      kind: p.kind,
      waitsOn: p.waitsOn,
    };
  };

  return {
    push(line: unknown): BashSpan[] {
      const out: BashSpan[] = [];
      try {
        let parsed: unknown = line;
        if (typeof line === "string") parsed = JSON.parse(line);
        const rec = asRecord(parsed);
        if (!rec) return out;
        const ts = typeof rec.timestamp === "string" ? Date.parse(rec.timestamp) : Number.NaN;
        if (!Number.isFinite(ts)) return out;
        const msg = asRecord(rec.message);
        if (!msg || !Array.isArray(msg.content)) return out;
        for (const raw of msg.content) {
          const item = asRecord(raw);
          if (!item) continue;
          if (rec.type === "assistant") {
            if (item.type !== "tool_use" || item.name !== "Bash" || typeof item.id !== "string") continue;
            startCall(item.id, asRecord(item.input) ?? {}, ts, typeof rec.cwd === "string" ? rec.cwd : null);
          } else if (rec.type === "user") {
            if (item.type !== "tool_result" || typeof item.tool_use_id !== "string") continue;
            const p = pending.get(item.tool_use_id);
            if (!p) continue;
            pending.delete(item.tool_use_id);
            out.push(finish(p, ts, item));
          }
        }
      } catch {
        // odd input never throws; the line is skipped
      }
      return out;
    },
    awaits(id: string): boolean {
      return pending.has(id);
    },
  };
}

// Spans for a whole list of lines (parsed objects or JSON strings), in completion order.
export function extractBashSpans(lines: readonly unknown[], meta: BashPairMeta): BashSpan[] {
  const pairer = createBashPairer(meta);
  const out: BashSpan[] = [];
  for (const line of lines) {
    for (const s of pairer.push(line)) out.push(s);
  }
  return out;
}

// ---- aggregation ----

function percentile(sorted: readonly number[], p: number): number {
  if (sorted.length === 0) return 0;
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil(p * sorted.length) - 1));
  return sorted[idx] ?? 0;
}

// The example of a group: where the span ran, with its command up to EXAMPLE_CMD_MAX chars.
function exampleOf(s: BashSpan): BashExample {
  return {
    cwd: s.cwd,
    transcript: s.transcript,
    sessionId: s.sessionId,
    agentId: s.agentId,
    start: s.start,
    ms: s.ms,
    capped: s.capped,
    kind: s.kind,
    cmd: s.cmdFull,
    cmdTruncated: s.cmdTruncated,
  };
}

// Groups by key, sorted by totalMs desc. Background and gap spans are left out. A wait span with
// waitsOn is charged to that key's waitMs; a wait span without one goes to UNATTRIBUTED.
export function aggregate(spans: readonly BashSpan[]): BashGroup[] {
  const map = new Map<string, { runs: BashSpan[]; waits: BashSpan[] }>();
  const slot = (k: string) => {
    let g = map.get(k);
    if (!g) {
      g = { runs: [], waits: [] };
      map.set(k, g);
    }
    return g;
  };
  for (const s of spans) {
    if (s.bg || s.gap) continue;
    if (s.kind === "wait") slot(s.waitsOn ?? UNATTRIBUTED).waits.push(s);
    else slot(s.key).runs.push(s);
  }
  const groups: BashGroup[] = [];
  map.forEach((g, key) => {
    const runMs = g.runs.map((s) => s.ms).sort((a, b) => a - b);
    let run = 0;
    for (const v of runMs) run += v;
    let wait = 0;
    let slowest: BashSpan | null = null;
    for (const s of g.waits) wait += s.ms;
    for (const s of g.runs) if (!slowest || s.ms > slowest.ms) slowest = s;
    if (!slowest) for (const s of g.waits) if (!slowest || s.ms > slowest.ms) slowest = s;
    if (!slowest) return; // a group always holds at least one span
    groups.push({
      key,
      count: g.runs.length,
      runMs: run,
      waitMs: wait,
      totalMs: run + wait,
      p50: percentile(runMs, 0.5),
      p90: percentile(runMs, 0.9),
      max: runMs.length > 0 ? (runMs[runMs.length - 1] ?? 0) : 0,
      errors: g.runs.filter((s) => s.isError).length,
      capped: g.runs.filter((s) => s.capped).length,
      sample: slowest.cmd,
      example: exampleOf(slowest),
    });
  });
  groups.sort((a, b) => b.totalMs - a.totalMs || (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
  return groups;
}

// The groups sent to the page: the top GROUPS_MAX script groups by total time, then the unattributed wait
// group (if any) after them. It never takes a script's slot, and it is not cut by the limit.
export function limitGroups(groups: readonly BashGroup[]): BashGroup[] {
  const scripts = groups.filter((g) => g.key !== UNATTRIBUTED).slice(0, GROUPS_MAX);
  const unattributed = groups.filter((g) => g.key === UNATTRIBUTED);
  return [...scripts, ...unattributed];
}

// Union of [start, start+ms] over non-gap, non-bg spans, clipped to the window, as a share of it.
export function busyShare(
  spans: readonly BashSpan[],
  windowStart: number,
  windowEnd: number,
): { busyMs: number; share: number } {
  const len = windowEnd - windowStart;
  if (!(len > 0)) return { busyMs: 0, share: 0 };
  const iv: [number, number][] = [];
  for (const s of spans) {
    if (s.gap || s.bg) continue;
    const a = Math.max(s.start, windowStart);
    const b = Math.min(s.start + s.ms, windowEnd);
    if (b > a) iv.push([a, b]);
  }
  iv.sort((x, y) => x[0] - y[0]);
  let busy = 0;
  let cs = Number.NaN;
  let ce = Number.NaN;
  for (const [a, b] of iv) {
    if (!(a <= ce)) {
      if (Number.isFinite(ce)) busy += ce - cs;
      cs = a;
      ce = b;
    } else if (b > ce) {
      ce = b;
    }
  }
  if (Number.isFinite(ce)) busy += ce - cs;
  return { busyMs: busy, share: Math.min(1, Math.max(0, busy / len)) };
}

function toCall(s: BashSpan): BashCall {
  return {
    sessionId: s.sessionId,
    agentId: s.agentId,
    start: s.start,
    ms: s.ms,
    key: s.key,
    cmd: s.cmd,
    isError: s.isError,
    capped: s.capped,
    kind: s.kind,
    waitsOn: s.waitsOn,
  };
}

// The /live payload for the spans of one window. busyPct divides by the session's own extent clipped
// to the window: the union of its sessionSpans entry (when given) and its Bash spans. Without an
// entry, the extent is the min start to max end of its Bash spans.
export function buildLiveBashStats(
  spans: readonly BashSpan[],
  windowStart: number,
  windowEnd: number,
  sessionSpans?: Map<string, SessionSpan> | Record<string, SessionSpan>,
): LiveBashStats {
  const spanOf = (id: string): SessionSpan | undefined => {
    if (!sessionSpans) return undefined;
    if (sessionSpans instanceof Map) return sessionSpans.get(id);
    return Object.prototype.hasOwnProperty.call(sessionSpans, id) ? sessionSpans[id] : undefined;
  };
  const groups = aggregate(spans);
  let totalMs = 0;
  for (const g of groups) totalMs += g.totalMs;
  const timed = spans.filter((s) => !s.gap && !s.bg).sort((a, b) => b.ms - a.ms || a.start - b.start);
  const stalled = spans.filter((s) => s.gap).sort((a, b) => b.ms - a.ms || a.start - b.start);
  const bySession = new Map<string, BashSpan[]>();
  for (const s of spans) {
    const list = bySession.get(s.sessionId);
    if (list) list.push(s);
    else bySession.set(s.sessionId, [s]);
  }
  const perSession: Record<string, BashSessionStats> = {};
  bySession.forEach((list, id) => {
    const given = spanOf(id);
    let lo = given ? given.start : Number.POSITIVE_INFINITY;
    let hi = given ? given.end : Number.NEGATIVE_INFINITY;
    for (const s of list) {
      if (s.start < lo) lo = s.start;
      if (s.start + s.ms > hi) hi = s.start + s.ms;
    }
    const a = Math.max(lo, windowStart);
    const z = Math.min(hi, windowEnd);
    const b = z > a ? busyShare(list, a, z) : { busyMs: 0, share: 0 };
    // defineProperty keeps an id such as "__proto__" as an ordinary key.
    Object.defineProperty(perSession, id, {
      value: { busyPct: b.share * 100, bashMs: b.busyMs, calls: list.length },
      enumerable: true,
      writable: true,
      configurable: true,
    });
  });
  return {
    groups: limitGroups(groups),
    slowest: timed.slice(0, SLOWEST_MAX).map(toCall),
    stalled: stalled.slice(0, STALLED_MAX).map(toCall),
    perSession,
    calls: spans.length,
    totalMs,
  };
}

// Per session, the n longest Bash calls: the same filter and order as the slowest list (no gap, no bg;
// ms descending, then earlier start). Capped calls are kept. Pure: the input array is not reordered.
export function topCallsBySession(spans: readonly BashSpan[], n = 10): Map<string, BashCall[]> {
  const bySession = new Map<string, BashSpan[]>();
  for (const s of spans) {
    if (s.gap || s.bg) continue;
    const list = bySession.get(s.sessionId);
    if (list) list.push(s);
    else bySession.set(s.sessionId, [s]);
  }
  const out = new Map<string, BashCall[]>();
  bySession.forEach((list, id) => {
    list.sort((a, b) => b.ms - a.ms || a.start - b.start);
    out.set(id, list.slice(0, Math.max(0, n)).map(toCall));
  });
  return out;
}
