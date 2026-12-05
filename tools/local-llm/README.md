# local-llm

Runs this harness (Claude Code with the dot-claude config) on local Ollama models, on GPT models through claude-code-proxy, or on a mix of Anthropic, GPT and local role slots. Everything goes through one launcher, `claude-hybrid`. Stock `claude` is not changed and stays on the Anthropic subscription.

## Requirements

- Ollama 0.14 or newer, serving the Anthropic-compatible `/v1/messages` API, for any local slot.
- A GPU with enough VRAM for the default model (`qwen3.8:27b`) at its 160k context with a q8 KV cache. A smaller GPU can run a smaller model through `LOCAL_LLM_MODEL` with a smaller `LOCAL_LLM_CTX`.
- `claude` (Claude Code) on the PATH, plus `bash`, `curl`, `setsid`, `python3` and `awk`. GPT slots also need `systemctl --user` and the proxy (see [GPT backend](../gpt-backend/GPT-BACKEND.md)).

## Files

- `claude-hybrid`: the launcher. Role slots, aliases and presets, generated settings, router start, stale-daemon check.
- `hybrid-models.conf`: model aliases, presets and per-family effort. Sourced by the launcher.
- `config.sh`: shared defaults (model, context, host, compact windows, ports, state dir). Each value can be overridden from the environment.
- `hybrid-proxy.py`: the router, a stdlib loopback proxy (see Router).
- `hybrid-proxy.sh`: starts, stops and inspects the router (`up`, `down`, `status`).
- `hybrid-proxy.service`: optional systemd user unit template for the router.
- `claude-kill-bg.sh`: lists and stops stale Claude Code daemon processes.
- `ollama-up.sh`, `ollama-down.sh`: start and stop `ollama serve` with the local settings.
- `setup.sh`: one-time Ollama setup.
- `install.sh`: one-shot install or update from a checkout of main (harness, launcher, router service). See Install.
- `test_claude_hybrid.py`, `test_hybrid_proxy.py`, `test_install.py`: unit tests for the launcher, the router and the installer.
- [`../gpt-backend/claude-code-proxy.service`](../gpt-backend/claude-code-proxy.service): optional systemd user unit template for the GPT proxy. The launcher starts it on demand.
- [`../gpt-backend/GPT-BACKEND.md`](../gpt-backend/GPT-BACKEND.md): agent-followable setup guide for the GPT backend.

## Install

```
tools/local-llm/setup.sh
```

Run it from the repo checkout. It checks Ollama, starts the server, verifies that the default model is pulled, and warms it. It never pulls a model. If `qwen3-coder:30b` is named by an older config but only `qwen3-coder:latest` is pulled, setup creates the 30b tag from it with `ollama cp`. Otherwise it prints the `ollama pull` command and exits 1. Re-running setup is safe.

`setup.sh` links `claude-hybrid` into `~/.local/bin` and removes the symlinks of the retired launchers (`claude-gpt`, `claude-local`, `claude-local-all`, `claude-route`, `claude-anthropic`). To link it by hand instead, run from the checkout root:

```
mkdir -p ~/.local/bin
ln -sfn "$PWD/tools/local-llm/claude-hybrid" ~/.local/bin/claude-hybrid
```

Make sure `~/.local/bin` is on your PATH.

To install or update everything in one step (harness via `deploy.sh`, launcher via `setup.sh`, and the router's systemd user unit), keep a checkout of `main` and run this from it:

```
tools/local-llm/install.sh            # asks once, then installs
tools/local-llm/install.sh --dry-run  # print the steps, change nothing
```

Run it only from `main`: it pulls `main` with `--ff-only`, and running it from another branch would roll the installed harness back to that branch. It refuses a checkout with uncommitted tracked changes. The script is safe to re-run; an old service file is kept as `hybrid-proxy.service.bak-<time>` when it differs. If another process holds port 4000, the script stops and names it; it never kills that process.

## claude-hybrid

`claude-hybrid` is the only launcher for non-stock sessions. Stock `claude` is the only other command.

### Usage

```
claude-hybrid                       # preset from $CLAUDE_HYBRID_SPEC, else "default"
claude-hybrid gpt                   # preset: sol / sol / luna
claude-hybrid sonnet/opus/haiku     # explicit MAIN/PLAN/EXEC triple
claude-hybrid exec-local -p "..."   # one-shot prompt with a preset
claude-hybrid --direct local        # local model, direct session (no harness rules)
claude-hybrid --exec qwen4moe       # default preset with the Haiku slot replaced
claude-hybrid --help
```

```
claude-hybrid [SPEC] [--direct] [--main X] [--plan Y] [--exec Z] [--] [claude args...]
```

- `SPEC`: a preset name, or a `MAIN/PLAN/EXEC` triple with three non-empty parts. A word that contains `/` is always read as a triple, so an id that contains `/` (for example `hf.co/...`) must be given with `--main`, `--plan` or `--exec`. Without `SPEC`, `$CLAUDE_HYBRID_SPEC` is used, else `default`. `SPEC` may also follow the options, as in `claude-hybrid --direct local`: the first preset or triple word is `SPEC`, while any other word, and anything after `--`, goes to claude (`claude-hybrid --direct -- local` passes `local` as a prompt).
- `--main`, `--plan`, `--exec`: replace one slot. The `--main=X` form also works.
- `--direct`: also exports `CLAUDE_LOCAL=1`, so the session works directly without the harness rules. It works with any spec.
- `--`: ends the launcher's options. The first unknown argument and everything after it go to `claude`.
- `-h`, `--help`: usage.

Each slot id is an alias, a `claude-*` id (Anthropic), a `gpt-*` id (GPT through claude-code-proxy) or an Ollama tag. An id may not contain quotes, backslashes or whitespace.

### Role slots

| Slot | Claude Code setting | Used by |
| --- | --- | --- |
| MAIN | Sonnet slot: `ANTHROPIC_DEFAULT_SONNET_MODEL` | the main session (`sonnet` alias) |
| PLAN | Opus slot: `ANTHROPIC_DEFAULT_OPUS_MODEL`; `ANTHROPIC_MODEL=opusplan` | plan mode and the `opus` alias: reviewers and diagnosers |
| EXEC | Haiku slot: `ANTHROPIC_DEFAULT_HAIKU_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL` | executors and background calls (`haiku` alias) |

For a non-stock spec the launcher also sets `CLAUDE_CODE_SUBAGENT_MODEL` and `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` to empty strings, so the Haiku slot decides the subagent model.

### Aliases

| Alias | Model id |
| --- | --- |
| `sonnet` | `claude-sonnet-5-5` |
| `opus` | `claude-opus-5-5` |
| `haiku` | `claude-haiku-5-5` |
| `fable` | `claude-fable-5-2` |
| `sol` | `gpt-6.2-sol[1m]` |
| `terra` | `gpt-6.1-terra[1m]` |
| `luna` | `gpt-6-luna[1m]` |
| `qwen` | `$LOCAL_LLM_MODEL` (default `qwen3.8:27b`) |
| `qwen4moe` | `hf.co/unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_XL` |

The `[1m]` suffix on GPT ids is a Claude Code compaction hint. Keep it.

### Presets

| Preset | MAIN / PLAN / EXEC | What runs where |
| --- | --- | --- |
| `default` | `sonnet / opus / haiku` | all Anthropic, no router, the stock triple |
| `gpt` | `sol / sol / luna` | main and plan on GPT, executors on GPT (luna) |
| `gpt-haiku` | `sol / sol / haiku` | main and plan on GPT, executors on real Claude Haiku |
| `exec-local` | `sonnet / opus / qwen` | Anthropic main and plan, executors on the local model |
| `local` | `qwen / qwen / qwen` | everything on the local model |

With the `default` triple (the stock ids) the launcher writes no settings file and sets no pins, so the session matches stock `claude`, apart from the stale-daemon check.

### Unverified alias: qwen4moe

Unsloth is not a runtime. It publishes GGUF quants on Hugging Face, which Ollama pulls by its `hf.co/` name:

```
ollama pull hf.co/unsloth/<repo>-GGUF:<quant>
```

The `qwen4moe` alias in `hybrid-models.conf` has **not been verified** to pull or run with the installed Ollama. Treat it as unverified until you have pulled it and run a short session. To use another Unsloth quant, add an alias in your user `models.conf` (below) with the same `hf.co/...:<quant>` form.

### User overrides

Personal aliases, presets and effort values go in `${XDG_CONFIG_HOME:-$HOME/.config}/claude-hybrid/models.conf`. The launcher sources it as shell after `hybrid-models.conf`, so it is code, not data. Add entries; do not redeclare the arrays:

```
HYBRID_ALIASES[qwen4moe]='hf.co/unsloth/<repo>-GGUF:<quant>'
HYBRID_PRESETS[mine]='sonnet/opus/qwen'
```

`HYBRID_EFFORT` is keyed by family (`local`, `gpt`, `anthropic`). The defaults are `high` for local and GPT and empty for Anthropic. Override one in `models.conf` with `HYBRID_EFFORT[gpt]='...'`.

### Family rules

The family of an id decides where its requests go:

- `claude-*`: Anthropic. Subscription OAuth.
- `gpt-*` with no `:` and no `/`, and not `gpt-oss*`: GPT, through claude-code-proxy.
- Anything else, such as `gpt-oss:20b`, `qwen3.8:27b` or `hf.co/...`: a local Ollama tag.

Any GPT or local slot starts the router. Any local slot makes the launcher run `ollama-up.sh` and warn if the tag is not pulled. A GPT slot needs a proxy login (see GPT backend).

### Generated settings

For a non-stock spec the launcher writes a settings file to `$LOCAL_LLM_STATE_DIR/claude-hybrid.<checksum>.settings.json`, with one file per distinct configuration and the checksum taken from its content. It contains the env block (slot ids and pins), `"model": "opusplan"`, `autoCompactWindow` when the main slot is GPT or local, and a `modelSettings` entry per slot id whose family has an effort. The launcher passes it with `--settings`. Do not edit these files; do not put the launcher variables in a settings file.

### Harness signals

The launcher sets these in its own process; it clears any inherited values first:

- `CLAUDE_HYBRID="main=<id> plan=<id> exec=<id>"`, on every launch.
- `LOCAL_DISPATCH=subagents` when the EXEC slot is local and the PLAN slot is not. `LOCAL_DISPATCH=all` when both EXEC and PLAN are local. Unset otherwise.
- `CLAUDE_LOCAL=1` with `--direct`.

The SessionStart hook `.claude/hooks/local-mode.py` reads them. `CLAUDE_LOCAL=1` wins and nothing else is checked. A `CLAUDE_HYBRID` with only `claude-*` slots reports the slot map and does not check the router. Otherwise the hook checks the router's health and warns if it is down, is not family routing, or is not the `ANTHROPIC_BASE_URL`. A healthy router with `LOCAL_DISPATCH` set is reported, with `subagents` meaning executors run locally and `all` meaning plan, review and executor agents run locally.

## Router (hybrid-proxy.py)

The router listens on `127.0.0.1:$HYBRID_PORT` (default 4000). It is started by `claude-hybrid` when a slot is GPT or local, or by `hybrid-proxy.sh up`. It chooses the backend from the `model` in each request body. No request header selects a backend.

- **GPT** (`gpt-*`, as above): sent to `HYBRID_GPT_URL`, which `claude-hybrid` sets to `http://127.0.0.1:$GPT_PROXY_PORT` (default 18765). Only `POST /v1/messages` and `POST /v1/messages/count_tokens` are served; other routes get 404. A malformed GPT model name gets 400. The `metadata` field is dropped. The model string keeps any `[1m]` suffix. For `-sol` models on `/v1/messages`, `output_config.effort` is set to `high`. Only the `accept`, `content-type`, `anthropic-version`, `anthropic-beta` and `x-claude-code-session-id` headers are forwarded. The `x-claude-code-session-id` value is the Claude Code session id; the GPT proxy receives it and uses it for prompt caching. No `Authorization` header is sent.
- **Anthropic** (`claude-*`, or a request with no string model such as a GET): sent to `HYBRID_ANTHROPIC_URL` (default `https://api.anthropic.com`) with the headers and body unchanged, so the subscription OAuth passes through. The router does not check these credentials. The Anthropic-only OAuth check of the old GPT hybrid router is gone.
- **Ollama** (any other string model, such as `qwen3.8:27b`, `gpt-oss:20b` or `hf.co/...`): sent to `OLLAMA_HOST` with a trailing `[1m]` removed from the model name. Caller credentials are dropped and `Authorization: Bearer ollama` is sent.

Rules for all three:

- **No fallback.** If the backend cannot be reached, the client gets a 502 that names the backend. A failing GPT or Ollama backend never sends the request to Anthropic.
- Upstream redirects are refused with a 502 and never followed. Backend HTTP error statuses are relayed as they are.
- One log line per request: time, method, path, model, backend, status, duration, and an error reason if there is one. Headers and bodies are never logged.
- `GET /_hybrid/health` returns `{"ok":true,"routing":"family","ollama":...,"gpt":...}`. A router that answers without `routing` set to `family` is an old router. Restart it.

The router does no alias mapping. The launcher writes the slot ids into the settings env, so the `sonnet`, `opus` and `haiku` aliases already resolve to the chosen ids when a request reaches the router.

## Environment knobs

| Variable | Default | Read by | Meaning |
| --- | --- | --- | --- |
| `CLAUDE_HYBRID_SPEC` | `default` | launcher | Spec used when none is given on the command line. |
| `LOCAL_LLM_MODEL` | `qwen3.8:27b` | config.sh | Model tag served by Ollama and used by the `qwen` alias. Must already be pulled. |
| `LOCAL_LLM_CTX` | `163840` | config.sh | Ollama context length, written as `CLAUDE_CODE_MAX_CONTEXT_TOKENS` for a local main slot. |
| `LOCAL_LLM_COMPACT_WINDOW` | `130000` | config.sh | Auto-compact window for a local main slot. |
| `GPT_COMPACT_WINDOW` | `272000` | config.sh | Auto-compact window for a GPT main slot. |
| `GPT_PROXY_PORT` | `18765` | config.sh, launcher | Port of claude-code-proxy on 127.0.0.1. The router sends GPT requests here. |
| `HYBRID_PORT` | `4000` | config.sh, router, hook | Loopback port of the router. Must be 1 to 65535. |
| `HYBRID_ANTHROPIC_URL` | `https://api.anthropic.com` | router | Upstream for Anthropic requests. |
| `HYBRID_GPT_URL` | `http://127.0.0.1:18765` | router | Upstream for GPT requests. The launcher exports it from `GPT_PROXY_PORT`. |
| `OLLAMA_HOST` | `127.0.0.1:11434` | config.sh, router | Address of the Ollama server. |
| `OLLAMA_BIN` | `ollama` on PATH | setup.sh, launcher | Ollama binary used for the model check. |
| `HYBRID_UNIT` | `hybrid-proxy` | hybrid-proxy.sh | systemd user unit name for the router. Set it empty to ignore systemd and run the proxy detached. |
| `LOCAL_LLM_STATE_DIR` | `${XDG_STATE_HOME:-$HOME/.local/state}/claude-local` | config.sh | Where runtime state and generated settings are written. |
| `CLAUDE_LOCAL_KILL` | unset (ask) | launcher, claude-kill-bg.sh | `yes` stops stale daemon processes without asking, `no` skips the cleanup. Unset asks, and without a terminal it does not kill and the launch continues. |
| `CLAUDE_LOCAL_KEEP` | unset | claude-kill-bg.sh | Set it in a process's environment or arguments to keep that process and its subtree out of the cleanup. |
| `XDG_CONFIG_HOME` | `$HOME/.config` | launcher | Location of `claude-hybrid/models.conf` and the proxy login. |

## Router start and stop

```
tools/local-llm/hybrid-proxy.sh up        # start, unless the router already answers
tools/local-llm/hybrid-proxy.sh status    # running or not, plus health JSON
tools/local-llm/hybrid-proxy.sh down      # stop the process named in the pid file
```

`up` waits for `/_hybrid/health` to report `ok` with `routing` set to `family`. If another process answers on the port without family routing, `up` fails and says to restart the unit (`systemctl --user restart hybrid-proxy`) or stop the process. `down` signals only a process whose argv is exactly `python3 -I <this checkout>/hybrid-proxy.py`. `--quiet` suppresses normal output.

With the systemd user unit installed, `up`, `down` and `status` defer to it. To install it, run `mkdir -p ~/.config/systemd/user ~/.local/state/claude-local`, copy `tools/local-llm/hybrid-proxy.service` to `~/.config/systemd/user/`, replace the `ExecStart` path with this checkout's absolute path, then run `systemctl --user daemon-reload && systemctl --user enable --now hybrid-proxy`. The unit uses `Restart=always`.

## State

Runtime state goes to `LOCAL_LLM_STATE_DIR`, never into the script directory: `ollama.log`, `ollama.pid`, `hybrid-proxy.log`, `hybrid-proxy.pid`, `.mode` (an informational marker written by the launcher), and the generated `claude-hybrid.<checksum>.settings.json` files.

## Sticky daemon and background jobs

Claude Code background jobs keep the settings they started with, and those settings come from the Claude Code daemon (`claude daemon run`). Stock `claude` does not check the daemon. `claude-hybrid` does: before it starts, it runs `claude-kill-bg.sh --stale-for hybrid --match-config` (or `anthropic` for an all-Anthropic spec). If a daemon tree runs in another mode, or was started with another configuration, it reports how many processes are stale and applies `CLAUDE_LOCAL_KILL`. Running `claude-hybrid` therefore cleans up stale daemons from another mode; running stock `claude` does not.

- A daemon's mode is read from `ANTHROPIC_BASE_URL` in `/proc/<pid>/environ`: `hybrid` when it points at the router (`127.0.0.1:$HYBRID_PORT`, or `localhost` on that port, with no path), `gpt` when it points at the GPT proxy (`127.0.0.1:$GPT_PROXY_PORT`), `local` when it points at the Ollama host, otherwise `anthropic`. An unreadable environment counts as stale.
- With `--match-config` (which `claude-hybrid` always passes together with `--stale-for`) a daemon is current only if its mode matches and its configuration matches this launch: the same `CLAUDE_HYBRID` map (compared literally, with an unset value meaning the stock map) and the same `CLAUDE_LOCAL` flag (`1` or not). So a daemon started by `claude-hybrid gpt` is stale for `claude-hybrid local`, and a daemon started with `--direct` is stale for a launch without it. The listing says `configuration differs` for such daemons. Without `--match-config` only the mode is compared.
- The target set is the daemon plus all of its descendants. Interactive sessions, the chrome native host and other processes outside the daemon tree are not touched.
- The cleanup script, its ancestors and anything marked with `CLAUDE_LOCAL_KEEP` are always excluded.

**Warning: killing the daemon tree ends any running background Claude jobs**, including the daemon and its sessions. Keep a process with `CLAUDE_LOCAL_KEEP=1` in its environment, or stop it yourself first.

Check what would be stopped without stopping anything:

```
tools/local-llm/claude-kill-bg.sh --dry-run
tools/local-llm/claude-kill-bg.sh --dry-run --stale-for local
tools/local-llm/claude-kill-bg.sh --dry-run --all
```

The script's options are `--dry-run` (list only), `--yes` (no prompt), `--count` (print the number), `--all` (every claude process, not just the daemon tree) and `--stale-for local|hybrid|anthropic|gpt|gpt-hybrid` and `--match-config` (valid only with `--stale-for`; also compares the daemon's `CLAUDE_HYBRID` and `CLAUDE_LOCAL` with the script's own environment). `gpt-hybrid` matches the legacy port 18766; no router listens there now.

## Migration

| Old command | New command |
| --- | --- |
| `claude-gpt` | `claude-hybrid gpt` |
| `claude-gpt --hybrid` | `claude-hybrid gpt-haiku` |
| `claude-hybrid` (old, `LOCAL_DISPATCH=1`: Haiku local) | `claude-hybrid exec-local` |
| `claude-local-all` | `claude-hybrid local` |
| `claude-local` | `claude-hybrid --direct local` |
| `claude-anthropic` | `claude-hybrid` (all Anthropic) or stock `claude` |
| `claude-route`, `CLAUDE_ROUTER`, `CLAUDE_ROUTE_ACTIVE`, `x-local-dispatch` header | Retired. Use `claude-hybrid` with a spec. The launcher drops any old `x-local-dispatch` line from `ANTHROPIC_CUSTOM_HEADERS`. |

Notes for the change:

- The `gpt` preset puts `sol` on main and plan and `luna` on executors. The old `claude-gpt` mapped the sonnet alias to `terra`; the new preset does not use `terra`.
- The shell `claude` shim is retired. Plain `claude` no longer goes through a router.
- Stock `claude` does not clean up stale background daemons from another mode. `claude-hybrid` does.
- If a shell startup file (e.g. ~/.bashrc) defines a `claude()` function that calls claude-route, delete that function. `setup.sh` does not edit shell files.

## Caveats

- Subagents and executors share one GPU. With `OLLAMA_NUM_PARALLEL=1` they queue, so parallel dispatch is slower than on the hosted API.
- A local model is weaker than the hosted Claude models on long agentic tasks. Expect more mistakes and shorter reliable runs.
- Model aliases resolve through the generated settings env, not the router. Opus and Sonnet calls stay on Anthropic unless their slot is set to another family.
- The router's Ollama requests carry a dummy bearer token, and caller credentials are dropped. The router does not log credentials.
- A GPT or local main slot changes the context window and auto-compact settings for that session. Other slots do not.
