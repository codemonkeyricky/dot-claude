// Node-only: live index over Claude Code transcripts and Codex rollouts.
// Each file is read once at start, then only the bytes appended since the last read.
// Claude Code changes come from fs.watch (or polling). Codex rollouts are polled every 2 s.
import { EventEmitter } from "node:events";
import {
  closeSync,
  existsSync,
  openSync,
  readdirSync,
  readSync,
  statSync,
  watch,
  type FSWatcher,
  type Stats,
} from "node:fs";
import { dirname, join, relative, sep } from "node:path";
import { CodexCatalog, CodexTranscript } from "./codex";
import { CodexActivity } from "./codexactivity";
import { turnCost } from "./cost";
import {
  buildLiveBashStats,
  createBashPairer,
  topCallsBySession,
  type BashCall,
  type BashPairer,
  type BashSpan,
  type SessionSpan,
} from "./bashstats";
import {
  agentTypeOf,
  num,
  parseLine,
  PROJECTS_DIR,
  readJsonFile,
  subagentLabel,
  titleOf,
  userText,
  type Obj,
} from "./parse";
import { buildLiveBranches, type BranchSource } from "./livebranches";
import type { LiveMinute, LiveModelShare, LiveSession, LiveSnapshot, LiveSubagent, LiveTask, LiveTokens, TokenSplit } from "./types";

const MINUTE = 60_000;
const HOUR = 3_600_000;
const DAY = 24 * HOUR;
// Per-message retention: records and transcript files are kept for 7 days, so the 7-day cost can
// be totalled. The session list is still limited to sessions active within DAY.
const RETAIN = 7 * DAY;
const ACTIVE_MS = 120_000;
const OUT_BUCKET_MS = 5 * MINUTE; // out/$ over time: bucket width (see outSeries)
const OUT_SERIES_WINDOW_MS = 8 * HOUR; // out/$ over time: the last 8 h before the latest message
const WINDOW_MIN = 60;
const DEBOUNCE_MS = 1000;
const POLL_MS = 2000;
// With no file change, the snapshot is still recomputed this often, so "last hour", the 60-minute
// axis and the 24 h and 7-day windows advance on an idle machine.
const IDLE_MS = 30_000;

// Per-message record, kept only while the message is inside the RETAIN (7-day) window.
interface Msg {
  t: number; // first-seen timestamp of this message id
  model: string;
  in: number;
  cw: number; // cache creation tokens (5m + 1h)
  cr: number;
  out: number;
  ctx: number; // in + cw + cr
  usd: number;
}

// All-time record per message id. Never pruned while the file's session is live, so turns,
// peak context and cost do not change when old messages leave the window.
interface Seen {
  t: number;
  model: string;
  usd: number;
  ctx: number;
  tok: TokenSplit;
}

function zeroTok(): TokenSplit {
  return { in: 0, cacheWrite: 0, cacheRead: 0, out: 0 };
}

function addTok(acc: TokenSplit, m: Msg): void {
  acc.in += m.in;
  acc.cacheWrite += m.cw;
  acc.cacheRead += m.cr;
  acc.out += m.out;
}

interface Last {
  t: number;
  model: string;
  ctx: number;
}

interface FileState extends Locator {
  path: string;
  codex?: CodexTranscript;
  codexActivity?: CodexActivity;
  dev: number; // device and inode at the last read: a different pair means the file was replaced
  ino: number;
  mtime: number; // epoch ms at the last read
  offset: number; // bytes consumed so far
  partial: Buffer; // trailing bytes without a newline yet
  msgs: Map<string, Msg>; // windowed per-message records (pruned to the RETAIN window)
  seen: Map<string, Seen>; // all-time per-message records (dedupe, turns, cost)
  totalUsd: number; // all-time cost of this file
  totalTok: TokenSplit; // all-time tokens of this file, same dedupe as totalUsd
  peakCtx: number; // all-time peak context
  last: Last | null; // newest non-synthetic assistant message
  lastActivity: number; // epoch ms, newest timestamp seen
  firstActivity: number; // epoch ms, oldest timestamp seen (0 when none)
  transcript: string; // absolute path of this JSONL file (a Bash example's transcript)
  bash: BashPairer; // pairs Bash tool calls with their results across reads; reset with the file
  bashSpans: BashSpan[]; // completed Bash spans of the last DAY (pruned in prune)
  anon: number;
  custom?: string; // last custom-title seen
  summary?: string;
  firstUser?: string;
  label: string;
  metaLoaded: boolean;
}

interface SessionRec {
  id: string;
  projectDir: string;
  source?: "codex";
  title?: string; // from Codex's session index
  main: FileState | null;
  subs: Map<string, FileState>;
}

export interface LiveUpdate {
  snapshot: LiveSnapshot;
  changed: string[]; // session ids whose files changed
}

interface Locator {
  projectDir: string;
  sessionId: string;
  agentId: string | null; // null for the main transcript
  source?: "codex";
  label?: string;
  agentType?: string;
}

function sessionKey(loc: Locator): string {
  return loc.source === "codex" ? `codex:${loc.sessionId}` : `${loc.projectDir}/${loc.sessionId}`;
}

// True when the error means the file or its directory is no longer there.
function isGoneError(err: unknown): boolean {
  const code = (err as { code?: unknown } | null)?.code;
  return code === "ENOENT" || code === "ENOTDIR";
}

function locate(root: string, path: string): Locator | null {
  const rel = relative(root, path).split(sep);
  if (rel.length === 2 && rel[1].endsWith(".jsonl")) {
    return { projectDir: rel[0], sessionId: rel[1].slice(0, -".jsonl".length), agentId: null };
  }
  if (rel.length === 4 && rel[2] === "subagents") {
    const m = /^agent-(.+)\.jsonl$/.exec(rel[3]);
    if (m) return { projectDir: rel[0], sessionId: rel[1], agentId: m[1] };
  }
  return null;
}

// Cheap prefilter for Bash lines: a Bash tool_use names "Bash" (transcripts are compact JSON).
const BASH_USE = '"name":"Bash"';

// True when the line has a tool_result whose tool_use is a Bash call still waiting for its result.
function awaitsBash(st: FileState, line: string): boolean {
  if (!line.includes('"tool_use_id"')) return false;
  for (const m of line.matchAll(/"tool_use_id":"([^"]+)"/g)) {
    if (st.bash.awaits(m[1] ?? "")) return true;
  }
  return false;
}

function sessionFiles(sess: SessionRec): FileState[] {
  const files: FileState[] = [];
  if (sess.main) files.push(sess.main);
  for (const f of sess.subs.values()) files.push(f);
  return files;
}

export class LiveIndex extends EventEmitter {
  readonly root: string;
  readonly firstSnapshotMs: number;
  private files = new Map<string, FileState>();
  private sessions = new Map<string, SessionRec>();
  // Paths already reported by warnOnce, so a persistent read error logs once.
  private warned = new Set<string>();
  private pending = new Set<string>();
  private timer: NodeJS.Timeout | null = null;
  private lastEmit = 0;
  private watcher: FSWatcher | null = null;
  private poller: NodeJS.Timeout | null = null;
  private readonly codexCatalog?: CodexCatalog;
  private readonly codexPoller?: NodeJS.Timeout;
  private idleTimer: NodeJS.Timeout | null = null;
  private latest: LiveSnapshot;
  // Per session, the longest Bash calls, from the same compute() pass as latest (never in the snapshot).
  private bashTopBySession = new Map<string, BashCall[]>();

  constructor(root: string = PROJECTS_DIR, codexHome?: string) {
    super();
    // One SSE subscriber per open tab; the default limit of 10 would warn with more tabs.
    this.setMaxListeners(0);
    this.root = root;
    if (codexHome) {
      this.codexCatalog = new CodexCatalog(codexHome);
      this.codexPoller = setInterval(() => this.noteChanged(this.walkCodex(Date.now() - RETAIN)), POLL_MS);
      this.codexPoller.unref();
    }
    const t0 = performance.now();
    // Start watching before the scan so nothing written during the scan is missed.
    this.startWatching();
    this.walk(Date.now() - RETAIN);
    this.prune();
    this.latest = this.compute();
    this.firstSnapshotMs = performance.now() - t0;
    this.idleTimer = setInterval(() => this.refreshIdle(), IDLE_MS);
    this.idleTimer.unref();
  }

  snapshot(): LiveSnapshot {
    return this.latest;
  }

  // The longest Bash calls of one session (at most 10) as of the latest recomputed snapshot; [] when none.
  bashTop(sessionId: string): BashCall[] {
    return [...(this.bashTopBySession.get(sessionId) ?? [])];
  }

  codexTasks(sessionId: string): LiveTask[] | undefined {
    const session = this.sessions.get(`codex:${sessionId}`);
    return session ? session.main?.codexActivity?.tasks ?? [] : undefined;
  }

  fileCount(): number {
    return this.files.size;
  }

  sessionCount(): number {
    return this.sessions.size;
  }

  // Re-scans the tree, prunes, and recomputes the snapshot now (no debounce, no event).
  refreshNow(): LiveSnapshot {
    this.walk(Date.now() - RETAIN);
    this.prune();
    this.latest = this.compute();
    return this.latest;
  }

  // Prunes and recomputes with no file change, then tells subscribers. Runs every IDLE_MS, so a
  // quiet machine still gets a snapshot whose clock and totals have moved on.
  private refreshIdle(): void {
    this.prune();
    this.latest = this.compute();
    const update: LiveUpdate = { snapshot: this.latest, changed: [] };
    this.emit("update", update);
  }

  close(): void {
    if (this.idleTimer) clearInterval(this.idleTimer);
    this.idleTimer = null;
    this.watcher?.close();
    this.watcher = null;
    if (this.poller) clearInterval(this.poller);
    if (this.codexPoller) clearInterval(this.codexPoller);
    this.poller = null;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
  }

  private startWatching(): void {
    if (!existsSync(this.root)) {
      this.fallbackToPolling();
      return;
    }
    try {
      this.watcher = watch(this.root, { recursive: true }, (_event, filename) => this.onWatch(filename));
      this.watcher.on("error", () => this.fallbackToPolling());
    } catch {
      this.fallbackToPolling();
    }
  }

  private fallbackToPolling(): void {
    if (this.poller) return;
    this.watcher?.close();
    this.watcher = null;
    this.poller = setInterval(() => this.noteChanged(this.walkClaude(Date.now() - RETAIN)), POLL_MS);
  }

  private onWatch(filename: string | Buffer | null): void {
    if (!filename) {
      this.noteChanged(this.walk(Date.now() - RETAIN));
      return;
    }
    const rel = filename.toString();
    if (rel.endsWith(".meta.json")) {
      // Subagent meta arrived or changed: refresh the label of its transcript.
      const path = join(this.root, `${rel.slice(0, -".meta.json".length)}.jsonl`);
      const st = this.files.get(path);
      if (st && st.agentId !== null) {
        this.loadMeta(st);
        this.noteChanged([st.sessionId]);
      }
      return;
    }
    if (!rel.endsWith(".jsonl")) return;
    const sid = this.ingestPath(join(this.root, rel));
    if (sid) this.noteChanged([sid]);
  }

  private noteChanged(ids: string[]): void {
    if (ids.length === 0) return;
    for (const id of ids) this.pending.add(id);
    this.scheduleFlush();
  }

  // At most one snapshot per DEBOUNCE_MS, with a trailing flush for the last change.
  private scheduleFlush(): void {
    if (this.timer) return;
    const wait = Math.max(0, DEBOUNCE_MS - (Date.now() - this.lastEmit));
    this.timer = setTimeout(() => this.flush(), wait);
  }

  private flush(): void {
    this.timer = null;
    this.lastEmit = Date.now();
    const changed = [...this.pending];
    this.pending.clear();
    if (changed.length === 0) return;
    this.prune();
    this.latest = this.compute();
    const update: LiveUpdate = { snapshot: this.latest, changed };
    this.emit("update", update);
  }

  // Only msgs (the per-message records behind the per-minute buckets and the 7-day totals) is bounded
  // to the RETAIN window: entries older than the cutoff are dropped. The seen map, totals, peak and
  // last message are all-time per live session and are not pruned while the session is live, so
  // their memory is bounded per session, not per window. A session is live while any of its files
  // was written inside the window, and all of its files are kept with it. A session whose files are
  // all older than the cutoff is dropped, and walk() does not re-add it because its files are out of
  // window and untracked.
  private prune(): void {
    const cutoff = Date.now() - RETAIN;
    const dayCutoff = Date.now() - DAY;
    for (const st of this.files.values()) {
      for (const [key, m] of st.msgs) if (m.t < cutoff) st.msgs.delete(key);
      if (st.bashSpans.length > 0) st.bashSpans = st.bashSpans.filter((s) => s.end >= dayCutoff);
    }
    for (const [key, sess] of this.sessions) {
      const files = sessionFiles(sess);
      if (files.some((f) => f.mtime >= cutoff)) continue;
      for (const f of files) this.files.delete(f.path);
      this.sessions.delete(key);
    }
  }

  // Drops the state of one file that was deleted or replaced under us, and its session once empty.
  private forget(st: FileState): void {
    this.files.delete(st.path);
    const key = sessionKey(st);
    const sess = this.sessions.get(key);
    if (!sess) return;
    if (st.agentId === null) {
      if (sess.main === st) sess.main = null;
    } else if (sess.subs.get(st.agentId) === st) {
      sess.subs.delete(st.agentId);
    }
    if (sess.main === null && sess.subs.size === 0) this.sessions.delete(key);
  }

  // Scans the projects tree. Files older than cutoff are skipped unless already tracked, or
  // unless the session has a recently changed subagent (then its main transcript is read too).
  // Returns the session ids whose state changed.
  private walk(cutoff: number): string[] {
    return [...this.walkClaude(cutoff), ...this.walkCodex(cutoff)];
  }

  private walkClaude(cutoff: number): string[] {
    const changed = new Set<string>();
    // Every transcript the scan lists. A tracked file that is not listed any more was deleted.
    const listed = new Set<string>();
    let dirs: string[] = [];
    try {
      dirs = readdirSync(this.root);
    } catch {
      // The Claude Code directory may not exist yet.
    }
    for (const projectDir of dirs) {
      const pdir = join(this.root, projectDir);
      let entries: string[];
      try {
        entries = readdirSync(pdir);
      } catch {
        continue; // not a directory, or removed during the scan
      }
      for (const name of entries) {
        if (!name.endsWith(".jsonl")) continue;
        const sid = name.slice(0, -".jsonl".length);
        let subRecent = false;
        const subDir = join(pdir, sid, "subagents");
        let subFiles: string[] = [];
        try {
          subFiles = readdirSync(subDir);
        } catch {
          // No subagents directory (or it went away during the scan).
        }
        for (const f of subFiles) {
          if (!/^agent-.+\.jsonl$/.test(f)) continue;
          const p = join(subDir, f);
          listed.add(p);
          const recent = this.mtimeOf(p) >= cutoff;
          if (recent) subRecent = true;
          if (recent || this.files.has(p)) {
            const got = this.ingestPath(p);
            if (got) changed.add(got);
          }
        }
        const mainPath = join(pdir, name);
        listed.add(mainPath);
        if (subRecent || this.mtimeOf(mainPath) >= cutoff || this.files.has(mainPath)) {
          const got = this.ingestPath(mainPath);
          if (got) changed.add(got);
        }
      }
    }
    // Forget tracked files the scan no longer lists (deleted, or their project directory went away).
    for (const [path, st] of [...this.files]) {
      if (st.codex || listed.has(path)) continue;
      this.forget(st);
      changed.add(st.sessionId);
    }
    return [...changed];
  }

  private walkCodex(cutoff: number): string[] {
    if (!this.codexCatalog) return [];
    const changed = new Set<string>();
    const listed = new Set<string>();
    for (const { main, subs, title } of this.codexCatalog.scan().values()) {
      const rollouts = [main, ...subs];
      if (!rollouts.some((r) => r.stat.mtimeMs >= cutoff || this.files.has(r.path))) continue;
      for (const rollout of rollouts) {
        listed.add(rollout.path);
        const loc: Locator = {
          source: "codex",
          projectDir: main.cwd,
          sessionId: main.id,
          agentId: rollout === main ? null : rollout.id,
          label: rollout === main ? undefined : rollout.label,
          agentType: rollout.agentType,
        };
        const previous = this.files.get(rollout.path);
        if (previous && (previous.sessionId !== loc.sessionId || previous.agentId !== loc.agentId)) {
          this.forget(previous);
          changed.add(previous.sessionId);
        }
        const id = this.ingestPath(rollout.path, loc, rollout.stat);
        if (id) changed.add(id);
        const file = this.files.get(rollout.path);
        if (file && loc.agentId && (file.label !== loc.label || file.agentType !== loc.agentType)) {
          file.label = rollout.label;
          file.agentType = rollout.agentType;
          changed.add(file.sessionId);
        }
      }
      const session = this.sessions.get(`codex:${main.id}`);
      if (session && (session.title !== title || session.projectDir !== main.cwd)) {
        session.title = title;
        session.projectDir = main.cwd;
        changed.add(main.id);
      }
    }
    for (const [path, st] of this.files) {
      if (!st.codex || listed.has(path)) continue;
      this.forget(st);
      changed.add(st.sessionId);
    }
    return [...changed];
  }

  private mtimeOf(path: string): number {
    try {
      return statSync(path).mtimeMs;
    } catch {
      return -Infinity;
    }
  }

  // Reads new bytes of one transcript. Returns its session id when state changed, else null.
  // A file that is gone (or changes shape under the read) has its state dropped, not an error.
  private ingestPath(path: string, loc = locate(this.root, path), knownStat?: Stats): string | null {
    if (!loc) return null;
    let stat: Stats;
    try {
      stat = knownStat ?? statSync(path);
    } catch (err) {
      if (!isGoneError(err)) return this.warnOnce(path, err);
      const gone = this.files.get(path);
      if (!gone) return null;
      this.forget(gone);
      return gone.sessionId;
    }
    let st = this.files.get(path);
    if (!st) st = this.newFile(path, loc, stat);
    try {
      const changed = this.readNew(st, stat);
      // A good read clears the warning state, so a later failure on this path warns again.
      this.warned.delete(path);
      return changed ? st.sessionId : null;
    } catch (err) {
      // The file is gone (ENOENT or ENOTDIR) between stat and read: forget it. A later walk or
      // watch event starts it over from the beginning if the file is back. Any other error keeps
      // the state and is reported once, so a transient read failure does not reset the file.
      if (!isGoneError(err)) return this.warnOnce(path, err);
      this.forget(st);
      return st.sessionId;
    }
  }

  // Logs a read failure for a path once per process and reports no state change.
  private warnOnce(path: string, err: unknown): null {
    if (!this.warned.has(path)) {
      this.warned.add(path);
      const msg = err instanceof Error ? err.message : String(err);
      console.warn(`session-plot: cannot read ${path}: ${msg}`);
    }
    return null;
  }

  private newFile(path: string, loc: Locator, stat: Stats): FileState {
    const meta = { sessionId: loc.sessionId, agentId: loc.agentId, transcript: path };
    const st: FileState = {
      path,
      ...loc,
      codex: loc.source === "codex" ? new CodexTranscript() : undefined,
      codexActivity: loc.source === "codex" ? new CodexActivity(meta) : undefined,
      dev: stat.dev,
      ino: stat.ino,
      mtime: stat.mtimeMs,
      offset: 0,
      partial: Buffer.alloc(0),
      msgs: new Map(),
      seen: new Map(),
      totalUsd: 0,
      totalTok: zeroTok(),
      peakCtx: 0,
      last: null,
      lastActivity: 0,
      firstActivity: 0,
      transcript: path,
      bash: createBashPairer(meta),
      bashSpans: [],
      anon: 0,
      label: loc.label ?? loc.agentId ?? "main",
      metaLoaded: loc.source === "codex" || loc.agentId === null,
    };
    this.files.set(path, st);
    const key = sessionKey(loc);
    let sess = this.sessions.get(key);
    if (!sess) {
      sess = { id: loc.sessionId, projectDir: loc.projectDir, source: loc.source, main: null, subs: new Map() };
      this.sessions.set(key, sess);
    }
    if (loc.agentId === null) sess.main = st;
    else sess.subs.set(loc.agentId, st);
    return st;
  }

  private readNew(st: FileState, stat: Stats): boolean {
    const size = stat.size;
    let changed = false;
    // A new inode (delete + recreate, or rename over) or a shorter file (truncate) means the
    // content we consumed is gone: drop what we derived from it and read from the start.
    const replaced = stat.ino !== st.ino || stat.dev !== st.dev;
    st.mtime = stat.mtimeMs;
    if (replaced || size < st.offset) {
      st.dev = stat.dev;
      st.ino = stat.ino;
      st.offset = 0;
      st.partial = Buffer.alloc(0);
      st.msgs.clear();
      st.seen.clear();
      st.totalUsd = 0;
      st.totalTok = zeroTok();
      st.peakCtx = 0;
      st.last = null;
      st.lastActivity = 0;
      st.firstActivity = 0;
      st.bash = createBashPairer(st);
      st.bashSpans = [];
      st.anon = 0;
      st.custom = undefined;
      st.summary = undefined;
      st.firstUser = undefined;
      if (st.codex) st.codex = new CodexTranscript();
      if (st.codexActivity) st.codexActivity = new CodexActivity(st);
      changed = true;
    }
    if (size === st.offset) return changed;

    const want = size - st.offset;
    const buf = Buffer.alloc(want);
    let got = 0;
    const fd = openSync(st.path, "r");
    try {
      while (got < want) {
        const n = readSync(fd, buf, got, want - got, st.offset + got);
        if (n === 0) break;
        got += n;
      }
    } finally {
      closeSync(fd);
    }
    st.offset += got;

    const data = st.partial.length > 0 ? Buffer.concat([st.partial, buf.subarray(0, got)]) : buf.subarray(0, got);
    const nl = data.lastIndexOf(10);
    if (nl < 0) {
      st.partial = Buffer.from(data);
      return changed;
    }
    st.partial = Buffer.from(data.subarray(nl + 1));
    const text = data.subarray(0, nl).toString("utf8");
    for (const line of text.split("\n")) this.absorb(st, line);
    if (!st.metaLoaded && st.agentId !== null) this.loadMeta(st);
    return true;
  }

  private absorb(st: FileState, line: string): void {
    if (line.length === 0) return;
    if (st.codex) {
      const o = parseLine(line);
      if (!o) return;
      const ts = typeof o.timestamp === "string" ? Date.parse(o.timestamp) : NaN;
      this.noteActivity(st, ts);
      const command = st.codexActivity?.push(o, ts);
      if (command) st.bashSpans.push(command);
      const sample = st.codex.push(o);
      if (sample && Number.isFinite(ts)) this.recordUsage(st, sample.id, ts, sample.model, sample.usage);
      return;
    }
    const assistant = line.includes('"type":"assistant"');
    const wantsTitle =
      (st.firstUser === undefined && line.includes('"type":"user"')) ||
      line.includes('"custom-title"') ||
      (st.summary === undefined && line.includes('"summary"'));

    // Bash lines go to the pairer: a Bash tool_use, or a tool_result for a Bash call still pending.
    const wantsBash = line.includes(BASH_USE) || awaitsBash(st, line);

    // Lines we parse take the top-level timestamp. Other lines fall back to a regex, which can
    // match a nested "timestamp" (e.g. inside tool_use input), so it is only used when unparsed.
    const o = assistant || wantsTitle || wantsBash ? parseLine(line) : null;
    let ts = NaN;
    if (o) {
      ts = typeof o.timestamp === "string" ? Date.parse(o.timestamp) : NaN;
    } else {
      const tsm = /"timestamp":"([^"]+)"/.exec(line);
      ts = tsm ? Date.parse(tsm[1]) : NaN;
    }
    this.noteActivity(st, ts);
    // The parsed object is reused; the pairer parses a string only when the line was not parsed above.
    if (wantsBash) for (const s of st.bash.push(o ?? line)) st.bashSpans.push(s);

    if (!assistant && !wantsTitle) return;
    if (!o) return;
    // The last custom-title record wins: a rename appends a new one.
    if (o.type === "custom-title" && typeof o.customTitle === "string" && o.customTitle.trim()) {
      st.custom = o.customTitle.trim();
    }
    if (o.type === "summary" && typeof o.summary === "string" && o.summary.trim() && st.summary === undefined) {
      st.summary = o.summary.trim();
    }
    if (st.firstUser === undefined && o.type === "user") {
      const t = userText(o);
      if (t) st.firstUser = t;
    }
    if (!assistant) return;

    const msg = o.message;
    if (!msg || typeof msg !== "object" || !Number.isFinite(ts)) return;
    const usage = msg.usage;
    if (!usage || typeof usage !== "object") return;

    // Same message id repeats on several lines: keep the last usage, the first timestamp.
    const key = typeof msg.id === "string" ? msg.id : typeof o.uuid === "string" ? o.uuid : `anon-${st.anon++}`;
    this.recordUsage(st, key, ts, msg.model, usage);
  }

  private noteActivity(st: FileState, ts: number): void {
    if (!Number.isFinite(ts)) return;
    if (ts > st.lastActivity) st.lastActivity = ts;
    if (st.firstActivity === 0 || ts < st.firstActivity) st.firstActivity = ts;
  }

  private recordUsage(st: FileState, key: string, ts: number, modelId: unknown, usage: Obj): void {
    const prev = st.seen.get(key);
    const model = typeof modelId === "string" && modelId ? modelId : (prev?.model ?? "");
    const t = prev?.t ?? ts;
    const input = num(usage.input_tokens);
    const cw = num(usage.cache_creation_input_tokens);
    const cr = num(usage.cache_read_input_tokens);
    const out = num(usage.output_tokens);
    const ctx = input + cw + cr;
    const usd = turnCost(model, usage).usd;

    // All-time summary: replaces this id's previous usage, so repeated lines count once.
    const tok: TokenSplit = { in: input, cacheWrite: cw, cacheRead: cr, out };
    const prevTok = prev?.tok ?? zeroTok();
    st.seen.set(key, { t, model, usd, ctx, tok });
    st.totalUsd += usd - (prev?.usd ?? 0);
    st.totalTok.in += tok.in - prevTok.in;
    st.totalTok.cacheWrite += tok.cacheWrite - prevTok.cacheWrite;
    st.totalTok.cacheRead += tok.cacheRead - prevTok.cacheRead;
    st.totalTok.out += tok.out - prevTok.out;
    if (ctx > st.peakCtx) st.peakCtx = ctx;
    // Synthetic placeholders (model "<...>") never become the session's latest message.
    if (!model.startsWith("<") && (st.last === null || t >= st.last.t)) st.last = { t, model, ctx };

    // Windowed record: only messages inside the 7-day retention window are kept per message.
    if (t >= Date.now() - RETAIN) st.msgs.set(key, { t, model, in: input, cw, cr, out, ctx, usd });
  }

  private loadMeta(st: FileState): void {
    if (st.agentId === null) return;
    const base = join(dirname(st.path), `agent-${st.agentId}`);
    const meta = readJsonFile(`${base}.meta.json`);
    const forkedExists = existsSync(`${base}.forked-skill.json`);
    const forked = forkedExists ? readJsonFile(`${base}.forked-skill.json`) : null;
    st.label = subagentLabel(st.agentId, meta, forked, forkedExists);
    st.agentType = agentTypeOf(meta);
    st.metaLoaded = meta !== null;
  }

  private compute(): LiveSnapshot {
    const now = Date.now();
    const d = new Date(now);
    const midnight = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    const hourAgo = now - HOUR;
    const dayAgo = now - DAY;
    const winStart = Math.floor(now / MINUTE) * MINUTE - (WINDOW_MIN - 1) * MINUTE;
    const perMinute: LiveMinute[] = Array.from({ length: WINDOW_MIN }, (_, i) => ({
      t: winStart + i * MINUTE,
      byModel: {},
    }));
    // Seven calendar days ending today, oldest first. Each start is a local midnight from the Date
    // constructor, so a DST change inside the week does not move a day boundary.
    const dayStarts = Array.from(
      { length: 7 },
      (_, i) => new Date(d.getFullYear(), d.getMonth(), d.getDate() - (6 - i)).getTime(),
    );
    const costByDay = dayStarts.map((day) => ({ day, cost: 0 }));
    // Index of the day that holds t: the last day start at or before t (times after today's
    // midnight, including any clock skew, fall in today). Only called for t >= dayStarts[0].
    const dayIndex = (t: number): number => {
      let i = dayStarts.length - 1;
      while (i > 0 && t < dayStarts[i]) i--;
      return i;
    };
    const totals: LiveSnapshot["totals"] = { costToday: 0, costLastHour: 0, outLastHour: 0, outToday: 0, cost7d: 0, costByDay };
    const sessions: LiveSession[] = [];
    const bashSpans: BashSpan[] = [];
    const bashSessionSpans = new Map<string, SessionSpan>();

    for (const sess of this.sessions.values()) {
      const files = sessionFiles(sess);
      let lastActivity = 0;
      for (const f of files) lastActivity = Math.max(lastActivity, f.lastActivity);

      // 7-day totals cover every retained session, including those too old for the 24 h list.
      // Today's bucket gets the same messages in the same order as costToday below, so the two match.
      for (const f of files) {
        for (const m of f.msgs.values()) {
          if (m.model.startsWith("<") || m.t < dayStarts[0]) continue; // synthetic, or before the week
          costByDay[dayIndex(m.t)].cost += m.usd;
        }
      }
      if (lastActivity < dayAgo) continue;

      // Bash spans of the window, and the session's own extent (first to last activity) for busyPct.
      let firstAct = 0;
      for (const f of files) {
        if (f.firstActivity > 0 && (firstAct === 0 || f.firstActivity < firstAct)) firstAct = f.firstActivity;
        for (const s of f.bashSpans) bashSpans.push(s);
      }
      if (firstAct > 0) {
        const prev = bashSessionSpans.get(sess.id);
        bashSessionSpans.set(
          sess.id,
          prev
            ? { start: Math.min(prev.start, firstAct), end: Math.max(prev.end, lastActivity) }
            : { start: firstAct, end: lastActivity },
        );
      }

      let costToday = 0;
      let costLastHour = 0;
      const tokToday = zeroTok();
      const tokLastHour = zeroTok();
      const hourBuckets = new Map<number, { out: number; usd: number }>(); // out/$ of the last hour, per minute
      const todayByModel = new Map<string, LiveModelShare>();
      for (const f of files) {
        for (const m of f.msgs.values()) {
          if (m.model.startsWith("<")) continue; // synthetic placeholders
          if (m.t >= midnight) {
            costToday += m.usd;
            totals.costToday += m.usd;
            totals.outToday += m.out;
            addTok(tokToday, m);
            let share = todayByModel.get(m.model);
            if (!share) {
              share = { model: m.model, cost: 0, tokens: zeroTok() };
              todayByModel.set(m.model, share);
            }
            share.cost += m.usd;
            addTok(share.tokens, m);
          }
          if (m.t >= hourAgo) {
            costLastHour += m.usd;
            totals.costLastHour += m.usd;
            totals.outLastHour += m.out;
            addTok(tokLastHour, m);
            const mt = Math.floor(m.t / MINUTE) * MINUTE;
            const hb = hourBuckets.get(mt) ?? { out: 0, usd: 0 };
            hb.out += m.out;
            hb.usd += m.usd;
            hourBuckets.set(mt, hb);
          }
          const idx = Math.floor((m.t - winStart) / MINUTE);
          if (idx >= 0 && idx < WINDOW_MIN) {
            const bucket = perMinute[idx].byModel;
            if (!Object.hasOwn(bucket, m.model)) {
              const value: LiveTokens = { cost: 0, out: 0, in: 0, cacheWrite: 0, cacheRead: 0 };
              Object.defineProperty(bucket, m.model, { value, enumerable: true });
            }
            const cur = bucket[m.model];
            cur.cost += m.usd;
            cur.out += m.out;
            cur.in += m.in;
            cur.cacheWrite += m.cw;
            cur.cacheRead += m.cr;
          }
        }
      }

      let mainModel: string | undefined;
      let mainCtx = 0;
      let mainPeakCtx = 0;
      let mainTurns = 0;
      if (sess.main) {
        mainTurns = sess.main.seen.size;
        mainPeakCtx = sess.main.peakCtx;
        if (sess.main.last) {
          mainCtx = sess.main.last.ctx;
          mainModel = sess.main.last.model || undefined;
        }
      }

      const activeSubagents: LiveSubagent[] = [];
      for (const f of sess.subs.values()) {
        if (f.lastActivity < now - ACTIVE_MS || f.agentId === null) continue;
        activeSubagents.push({
          id: f.agentId,
          label: f.label,
          agentType: f.agentType,
          model: f.last?.model || undefined,
          ctx: f.last?.ctx ?? 0,
          lastActivity: f.lastActivity,
          costUsd: f.totalUsd,
          tokens: { ...f.totalTok },
        });
      }
      activeSubagents.sort((a, b) => b.lastActivity - a.lastActivity);

      // Branch graph: message times (synthetic placeholders skipped) of the main session and of each subagent.
      const timesOf = (f: FileState): number[] => {
        const out: number[] = [];
        for (const m of f.msgs.values()) if (!m.model.startsWith("<")) out.push(m.t);
        return out;
      };
      const branchSubs: BranchSource[] = [];
      for (const f of sess.subs.values()) {
        if (f.agentId === null) continue;
        branchSubs.push({
          id: f.agentId,
          label: f.label,
          model: f.last?.model || undefined,
          agentType: f.agentType,
          times: timesOf(f),
        });
      }
      // Main messages with their model, for the trunk's model runs (same synthetic filter as timesOf).
      const mainMsgs: { t: number; model?: string }[] = [];
      if (sess.main) {
        for (const m of sess.main.msgs.values()) if (!m.model.startsWith("<")) mainMsgs.push({ t: m.t, model: m.model });
      }
      const branches = buildLiveBranches(sess.main ? timesOf(sess.main) : [], branchSubs, now, { mainMsgs });

      // out/$ over time: 5-minute epoch-aligned buckets over main and subagent messages (the same
      // inclusion as the row's out/$ figure), within the 8 h before the latest message.
      const outFrom = branches.end - OUT_SERIES_WINDOW_MS;
      const outBuckets = new Map<number, { out: number; usd: number }>();
      for (const f of files) {
        for (const m of f.msgs.values()) {
          if (m.model.startsWith("<") || m.t < outFrom) continue;
          const t = Math.floor(m.t / OUT_BUCKET_MS) * OUT_BUCKET_MS;
          const bucket = outBuckets.get(t) ?? { out: 0, usd: 0 };
          bucket.out += m.out;
          bucket.usd += m.usd;
          outBuckets.set(t, bucket);
        }
      }
      const outSeries = [...outBuckets.entries()]
        .sort((a, b) => a[0] - b[0])
        .map(([t, v]) => ({ t, out: v.out, usd: v.usd }));
      // Cumulative out/$ starts from everything outside the buckets: all-time totals (messages older than
      // the 7-day retention included) minus the bucket sums. Clamped at 0 against float residue.
      let allOut = 0;
      let allUsd = 0;
      for (const f of files) {
        allOut += f.totalTok.out;
        allUsd += f.totalUsd;
      }
      let bucketOut = 0;
      let bucketUsd = 0;
      for (const b of outSeries) {
        bucketOut += b.out;
        bucketUsd += b.usd;
      }
      const outBase = { out: Math.max(0, allOut - bucketOut), usd: Math.max(0, allUsd - bucketUsd) };
      // Past hour out/$: the same messages as costLastHour and totals.outLastHour, in 1-minute buckets.
      const outHour = [...hourBuckets.entries()]
        .sort((a, b) => a[0] - b[0])
        .map(([t, v]) => ({ t, out: v.out, usd: v.usd }));

      const titleSrc = sess.main;
      sessions.push({
        id: sess.id,
        ...(sess.source && { source: sess.source, mainContextWindow: titleSrc?.codex?.contextWindow }),
        projectDir: sess.projectDir,
        title: titleOf(sess.title ?? titleSrc?.codex?.title ?? titleSrc?.custom,
          titleSrc?.summary, titleSrc?.codex?.firstUser ?? titleSrc?.firstUser),
        lastActivity,
        mainModel,
        mainCtx,
        mainPeakCtx,
        mainTurns,
        costToday,
        costLastHour,
        tokToday,
        tokLastHour,
        byModel: [...todayByModel.values()].sort((a, b) => b.cost - a.cost),
        subagentCount: sess.subs.size,
        activeSubagents,
        branches,
        outSeries,
        outBase,
        outHour,
      });
    }

    sessions.sort((a, b) => b.lastActivity - a.lastActivity);
    // Summed from costByDay so cost7d equals the sum of the per-day figures exactly.
    totals.cost7d = costByDay.reduce((sum, b) => sum + b.cost, 0);
    const bash = buildLiveBashStats(bashSpans, dayAgo, now, bashSessionSpans);
    this.bashTopBySession = topCallsBySession(bashSpans);
    return { now, windowMin: WINDOW_MIN, totals, perMinute, sessions, bash };
  }
}
