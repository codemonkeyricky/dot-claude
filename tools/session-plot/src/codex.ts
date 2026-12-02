// Node-only: discover Codex rollouts and decode their request usage as they grow.
import { readdirSync, readFileSync, statSync, type Stats } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { num, parseLine, readHeadLines, type Obj } from "./jsonl";

export const CODEX_DIR = resolve(process.env.CODEX_HOME || join(homedir(), ".codex"));

function nonempty(value: unknown): string | undefined {
  return typeof value === "string" ? value.trim() || undefined : undefined;
}

function sessionId(value: unknown): string | undefined {
  return typeof value === "string" && /^[A-Za-z0-9-]+$/.test(value) ? value : undefined;
}

interface RolloutMeta {
  id: string;
  parentId?: string;
  cwd: string;
  label: string;
  agentType?: string;
}

function rolloutMeta(o: Obj | null): RolloutMeta | undefined {
  if (o?.type !== "session_meta") return;
  const p = o.payload;
  const id = sessionId(p?.id);
  if (!id) return;
  const spawn = p.source?.subagent?.thread_spawn;
  const agentType = nonempty(p.agent_role ?? p.agent_type) ?? nonempty(spawn?.agent_role ?? spawn?.agent_type);
  return {
    id,
    parentId: sessionId(p.parent_thread_id ?? spawn?.parent_thread_id),
    cwd: nonempty(p.cwd) ?? "",
    label: nonempty(p.agent_nickname) ?? nonempty(spawn?.agent_nickname) ?? agentType ?? id.slice(0, 8),
    agentType,
  };
}

interface Rollout extends RolloutMeta {
  path: string;
  stat: Stats;
}

export interface CodexSession {
  main: Rollout;
  subs: Rollout[];
  title?: string;
}

function* rolloutPaths(dir: string): Generator<string> {
  let entries;
  try {
    entries = readdirSync(dir, { withFileTypes: true });
  } catch {
    return;
  }
  for (const entry of entries) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) yield* rolloutPaths(path);
    else if (entry.isFile() && /^rollout-.+\.jsonl$/.test(entry.name)) yield path;
  }
}

export class CodexCatalog {
  private meta = new Map<string, { dev: number; ino: number; size: number; value: RolloutMeta }>();
  private titles = new Map<string, string>();
  private indexVersion = "";

  constructor(private readonly home: string) {}

  scan(): Map<string, CodexSession> {
    this.readIndex();
    const present = new Set<string>();
    const byId = new Map<string, Rollout>();
    // Prefer the newest rollout for a thread. An active path wins a tie with an archived copy.
    for (const dir of ["sessions", "archived_sessions"]) {
      for (const path of rolloutPaths(join(this.home, dir))) {
        present.add(path);
        try {
          const stat = statSync(path);
          let cached = this.meta.get(path);
          if (!cached || cached.dev !== stat.dev || cached.ino !== stat.ino || stat.size < cached.size) {
            const value = rolloutMeta(parseLine(readHeadLines(path, 1)[0] ?? ""));
            if (!value) continue; // An active rollout may still be writing its first line.
            cached = { dev: stat.dev, ino: stat.ino, size: stat.size, value };
            this.meta.set(path, cached);
          }
          cached.size = stat.size;
          const previous = byId.get(cached.value.id);
          if (!previous || stat.mtimeMs > previous.stat.mtimeMs) byId.set(cached.value.id, { ...cached.value, path, stat });
        } catch {
          // The file may have moved during discovery.
        }
      }
    }
    for (const path of this.meta.keys()) if (!present.has(path)) this.meta.delete(path);

    const sessions = new Map<string, CodexSession>();
    for (const rollout of byId.values()) {
      let main = rollout;
      const visited = new Set([main.id]);
      while (main.parentId) {
        const parent = byId.get(main.parentId);
        if (!parent || visited.has(parent.id)) break;
        main = parent;
        visited.add(main.id);
      }
      // A child remains selectable if its parent's transcript is unavailable.
      let session = sessions.get(main.id);
      if (!session) {
        session = { main, subs: [], title: this.titles.get(main.id) };
        sessions.set(main.id, session);
      }
      if (rollout !== main) session.subs.push(rollout);
    }
    return sessions;
  }

  private readIndex(): void {
    const path = join(this.home, "session_index.jsonl");
    try {
      const stat = statSync(path);
      const version = `${stat.ino}:${stat.size}:${stat.mtimeMs}`;
      if (version === this.indexVersion) return;
      const titles = new Map<string, string>();
      for (const line of readFileSync(path, "utf8").split("\n")) {
        const o = parseLine(line);
        const id = sessionId(o?.id);
        const title = nonempty(o?.thread_name);
        if (id && title) titles.set(id, title);
      }
      this.titles = titles;
      this.indexVersion = version;
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code === "ENOENT") {
        this.titles.clear();
        this.indexVersion = "";
      }
    }
  }
}

export function codexUserText(o: Obj): string | undefined {
  const p = o.payload;
  if (o.type === "event_msg" && p?.type === "user_message") return nonempty(p.message);
  if (o.type !== "response_item" || p?.type !== "message" || p.role !== "user" || !Array.isArray(p.content)) return;
  for (const item of p.content) {
    const text = item?.type === "input_text" ? nonempty(item.text) : undefined;
    if (text && !/^<(environment_context|user_instructions|permissions instructions|skills_instructions|system-reminder)(?:[\s>])/.test(text)) return text;
  }
}

export function codexFirstPrompt(path: string): string | undefined {
  for (const line of readHeadLines(path, 200)) {
    const o = parseLine(line);
    const prompt = o && codexUserText(o);
    if (prompt) return prompt;
  }
}

export interface CodexUsage {
  id: string;
  model?: string;
  usage: {
    input_tokens: number;
    cache_read_input_tokens: number;
    cache_creation_input_tokens: number;
    output_tokens: number;
  };
}

function normalizeUsage(raw: Obj): CodexUsage["usage"] {
  // Codex's input already includes cached input and cache writes. Its output includes reasoning.
  const input = Math.max(0, num(raw.input_tokens));
  const read = Math.max(0, Math.min(input, num(raw.cached_input_tokens)));
  const write = Math.max(0, Math.min(input - read, num(raw.cache_write_input_tokens)));
  return {
    input_tokens: input - read - write,
    cache_read_input_tokens: read,
    cache_creation_input_tokens: write,
    output_tokens: Math.max(0, num(raw.output_tokens)),
  };
}

function tokenTotal(usage: Obj | undefined): number {
  return num(usage?.total_tokens) || num(usage?.input_tokens) + num(usage?.output_tokens);
}

function hasUsage(usage: CodexUsage["usage"]): boolean {
  return Object.values(usage).some((n) => n > 0);
}

function sameUsage(a: CodexUsage["usage"], b: CodexUsage["usage"]): boolean {
  return a.input_tokens === b.input_tokens && a.cache_read_input_tokens === b.cache_read_input_tokens &&
    a.cache_creation_input_tokens === b.cache_creation_input_tokens && a.output_tokens === b.output_tokens;
}

export class CodexTranscript {
  model?: string;
  contextWindow?: number;
  title?: string;
  firstUser?: string;
  compacted = false;
  private threadId?: string;
  private lastTotal?: number;
  private precedingRecord?: { usage: CodexUsage["usage"]; total: number };
  private nextId = 0;

  push(o: Obj): CodexUsage | undefined {
    const p = o.payload;
    this.compacted = o.type === "compacted" || (o.type === "event_msg" && p?.type === "context_compacted");
    this.firstUser ??= codexUserText(o);
    if (!p || typeof p !== "object") return;
    if (o.type === "session_meta") {
      this.threadId = sessionId(p.id);
      this.model = nonempty(p.model) ?? this.model;
      return;
    }
    if (o.type === "turn_context") {
      this.model = nonempty(p.model) ?? this.model;
      this.precedingRecord = undefined;
      return;
    }
    if (o.type === "token_usage_record") {
      if (!p.usage || (this.threadId && p.thread_id && p.thread_id !== this.threadId)) return;
      const usage = normalizeUsage(p.usage);
      if (!hasUsage(usage)) return;
      this.precedingRecord = { usage, total: tokenTotal(p.thread_token_usage) };
      return { id: nonempty(p.response_id) ?? `request-${this.nextId++}`, model: nonempty(p.model) ?? this.model, usage };
    }
    if (o.type !== "event_msg") return;
    if (p.type === "thread_name_updated") this.title = nonempty(p.thread_name) ?? this.title;
    if (p.type === "model_reroute") this.model = nonempty(p.to_model) ?? this.model;
    if (p.type === "task_started" || p.type === "turn_started") this.setContextWindow(p.model_context_window);
    if (p.type !== "token_count" || !p.info?.last_token_usage) return;

    this.setContextWindow(p.info.model_context_window);
    const usage = normalizeUsage(p.info.last_token_usage);
    if (!hasUsage(usage)) return;
    const total = tokenTotal(p.info.total_token_usage);
    if (total > 0 && total === this.lastTotal) return;
    if (total > 0) this.lastTotal = total;
    // Newer rollouts write a response record followed by a token_count for that response.
    // Older rollouts have only token_count, which may repeat when rate limits are refreshed.
    const record = this.precedingRecord;
    const mirror = record && ((total > 0 && total === record.total) || sameUsage(record.usage, usage));
    this.precedingRecord = undefined;
    if (mirror) return;
    return { id: `request-${this.nextId++}`, model: this.model, usage };
  }

  private setContextWindow(value: unknown): void {
    const window = num(value);
    if (window > 0) this.contextWindow = window;
  }
}
