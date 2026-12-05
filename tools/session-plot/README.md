# session-plot

Plots context size, subagent activity, and estimated API cost over time for Claude Code and
Codex sessions. It reads Claude Code transcripts from `~/.claude/projects/` and Codex rollouts
from `$CODEX_HOME/sessions/` and `$CODEX_HOME/archived_sessions/`. Codex home defaults to
`~/.codex`. The picker shows both sources. Each Codex point represents one model request,
and linked subagent rollouts appear on the parent session's timeline.

## Run the dev server

```sh
npm install
npm run dev
```

Then open http://127.0.0.1:4395/?session=<sessionId>. Without `?session=` the first
session in the list is shown, and the picker switches between sessions.

## Live monitor

http://127.0.0.1:4395/live shows usage as it happens:

- Totals: $ today, $ last hour, output tokens in the last hour, and out/$ today and last hour (output tokens per dollar).
- "Cost per minute (last 60 min)": stacked by model, hover or tap a bar for its breakdown.
- One card per session active in the last 24 h, most recent first. Sessions active in the
  last 2 minutes are marked live. Each card shows the main model, context use, $ today,
  $ last hour and out/$ today, and the active subagents. The gauge uses a 200k context window
  for Claude Code and the window reported in the rollout for Codex. Cards link to
  the session plot with live refresh. Cards keep their order across updates: new sessions
  appear on top, and a reload resets to most-recent-first.
- Each card's branch graph (last 8 h) draws the main trunk in model runs: each stretch of
  main-session messages on one model gets that model's colour, so a plan-model and a build-model
  stretch read as two colours along the trunk. Subagents fork off the trunk and merge back as before.
- Under the branch graph, a cumulative out/$ plot shows the session's output tokens over its list-price
  dollars, both counted from session start (main and subagents) through each moment, on the same 8 h
  window and time axis. The 8 h window only limits what is drawn: the running sums include everything
  before it. The 5-minute buckets are drawn as a smooth monotone curve: each bucket's value is reached
  at the end of its bucket, and the curve never overshoots a value. A gap with no bucket is drawn flat
  (no ramp across idle time), and the last value is held to the window's end. Its y scale is per row, set to that row's peak value, and the head gives the latest
  value (`cumulative out/$ · <value>`). Hovering a bucket shows its time, the cumulative out/$, and the
  cumulative output tokens and cost.

Under "Tokens per minute" an overlay chart, "cumulative out/$ over time (past hour)", draws the cumulative
out/$ over the past hour: the 60 minutes ending at the newest minute, on one linear time axis with HH:MM
labels every 10 minutes. The running sums start at zero at the window's start, from the per-session
1-minute `outHour` buckets of the API snapshot (the same messages as the "last hour" totals, main and
subagents). Each drawn line is a smooth curve for one of up to 6 recent sessions, starting at its first
bucket and held flat to the window's end. Sessions keep the order of the snapshot (newest activity first)
and must have out/$ in the hour. A heavier foreground line, "all sessions", sums the buckets of every session,
not only the drawn ones, and is drawn on top; the legend lists it first, then each drawn session with its
title and latest value. Each session keeps its colour (`var(--m1)`..`var(--m6)`) while it stays drawn.
Hovering a 1-minute column shows its time, the all-sessions cumulative out/$ with its output tokens and
cost, and each drawn session's cumulative out/$ as of that minute. The chart is redrawn on resize, and it
says "No out/$ data in the last hour." when no drawn session has data.

The session plot is live at `/?session=<id>&live=1`. It refetches the session (at most every
3 s) when the server reports that one of its transcripts changed.

Endpoints: `GET /api/live` (snapshot JSON), `GET /api/live/stream` (Server-Sent Events:
`snapshot` after each debounced change, `changed` with the session ids that changed,
`: ping` every 15 s). Each session's `outHour` field lists its past-hour out/$ as 1-minute buckets
(`{t, out, usd}`, `t` = minute start, ascending, non-empty only); summed over all sessions they equal
`totals.outLastHour` and `totals.costLastHour`. `outSeries` and `outBase` are the 8 h per-card plot's data.

Each session card on `/live` has two expand toggles under its title. `▸ tasks` shows the
session's task list. `▸ bash` shows its 10 longest Bash calls in the last 24 h, longest on top.
Each row has the duration (a floor with "hit time limit" for a capped call), the command key,
an error badge when the call failed, the command cut to 140 characters (the full text is in
the hover title), and whether main or a subagent ran it. The list comes from
`GET /api/live/bash?session=<id>`, which returns `{calls: BashCall[]}` already sorted longest
first, at most 10 (the page sorts and caps again). The page fetches it when the toggle opens,
on each snapshot and every 5 s while open, at most once per 3 s per session. The open state is
kept in localStorage under `session-plot.bashOpen`.

The `▸ tasks` list is drawn as a DAG (`layoutTaskDag` in `src/taskdag.ts`). A task that blocks
others sits in a column to the left of the tasks it blocks, and each blocker edge is dashed
when its blocker is completed. The card scrolls horizontally inside itself when the graph is
wider than the card. In-progress claims from task-gate (`~/.claude/hooks/state/task-gate/<session>.json`)
are overlaid on the list, so executor work that is running shows as in progress, including
ad-hoc executor work that has no task file. On Codex rows, `▸ tasks` shows the main thread's
latest recorded checklist and `▸ bash` shows completed shell commands with recorded durations
from the main thread and its subagents.

The live index reads recent transcripts at startup, then only the bytes appended since the
last read. It watches `~/.claude/projects` with recursive `fs.watch` and falls back to a 2 s
poll when watching is unavailable. It checks Codex rollout directories for updates every 2 s.
Snapshots are recomputed at most once per second.

## Cost

Each request is priced using the rates in `pricing.json`. Codex estimates use
[OpenAI Standard API rates](https://developers.openai.com/api/docs/models) and the 30-minute
rate for aggregate cache writes. Claude cache writes are priced at 1.25x input (5 min) or 2x
input (1 h), cache reads at the model's cache-read rate, and fast-mode turns use the fast
rates. In a fast-mode turn the cache read and write multipliers apply to the fast rates:
cache reads cost the fast input rate times the model's cache-read/input ratio, and cache
writes cost 1.25x (5 min) or 2x (1 h) the fast input rate. Haiku uses its long-prompt rates
above 100k prompt tokens.

The cost charts show what the recorded token usage would cost through the API.

Models with no entry in `pricing.json` are counted as $0 and listed as `unpricedModels`
(shown in the status line). Add an entry to `pricing.json` to price them. Edit the file and
reload; the dev server picks up the new rates on restart. Synthetic placeholder messages
(`<synthetic>`) cost nothing.

The session view shows the cost per series (table column, tooltip), the session total in
the status line, and a "Cumulative cost" panel with lines for main, all subagents, and the
total. The table, tooltip and status line also show output tokens per API-list-price dollar
(Out/$, in thousands, e.g. 78.9k); it is dominated by context re-reads (cache reads/writes), not output price, so it
mostly reflects context size and model mix.

## Export one session as a standalone HTML file

```sh
npm run export -- <sessionId> [outFile]
```

The default output is `out/<first 8 chars of id>.html`. The file has the session data
and client code inlined and makes no network requests when opened. The live monitor is
not included.

## Other scripts

- `npm run typecheck`: `tsc --noEmit` over `src/`, `server.ts`, `export.ts`, `scripts/`, `test/`.
- `npm run check -- <sessionId>`: prints summary numbers for the given session, cost
  totals per model, and a hand-computed cost for one turn.
- `npm test`: unit tests (`node:test`) for cost, live index, transcript assembly and the
  Host check. They use temp directories and make no changes under `~/.claude`.

The server listens on `127.0.0.1` at port 4395, or at `PORT` when set. It answers only
requests whose `Host` header is `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>`
(DNS-rebinding guard); other hosts get 403.

**LAN mode is opt-in.** Start the server with `--lan` (or `SESSION_PLOT_LAN=1`) to bind
`0.0.0.0` instead of loopback. In that mode it also accepts this machine's hostname and its
non-internal IPv4 addresses as `Host` values, bare or with the port (the `lanNames` function
in `src/host.ts`). These names are computed once at startup, so after a network change (a new
IP address) restart the server. The default stays loopback only.

> **Warning:** LAN mode exposes session data (prompts, transcripts and tasks) to everyone on
> the local network who can reach the port. Use it only on a network you trust, and do not
> port-forward it.

## Layout

- `src/parse.ts`: transcript parsing (Node only). Dedupes assistant turns by `message.id`,
  finds subagent spawn times via `tool_use` ids, merges compaction markers within 120 s,
  and prices each turn.
- `src/codex.ts` discovers Codex rollouts, groups subagent threads with their parents, and decodes request usage.
- `src/cost.ts`: turn pricing from `pricing.json` (Node and browser).
- `pricing.json`: USD per million tokens per model, cache multipliers, and pricing sources.
- `src/live.ts`: live index over the last 24 h of transcripts (Node only).
- `src/types.ts`: shared types.
- `src/main.ts`: browser client for the session view (context chart, forks, a Branches graph
  where main is the trunk and each subagent forks off and merges back, cumulative cost, table,
  hover, live refresh).
- `src/branches.ts`: pure lane layout for the Branches panel (`branchLanes`).
  The `/live` branch graph shows only the last 8 h; older activity is clipped at the left edge.
- `src/livepage.ts`: browser client for `/live`.
- `src/taskdag.ts`: pure layout for the `/live` task DAG (`layoutTaskDag`).
- `src/bundle.ts`: esbuild bundling of the browser clients.
- `server.ts`: HTTP server on port 4395 (`/api/sessions`, `/api/session/:id`,
  `/api/live`, `/api/live/stream`, `/api/live/bash`, `/`, `/main.js`, `/live`, `/live.js`).
- `export.ts`: single-file HTML export.
- `index.html`: session page shell and CSS (shared by the dev server and the export).
- `live.html`: live page shell and CSS.
