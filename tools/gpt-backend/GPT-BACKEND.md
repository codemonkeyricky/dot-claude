# GPT backend for Claude Code (`claude-hybrid gpt`)

Run the Claude Code frontend (its tools, hooks, skills and subagents) on GPT models through the human's ChatGPT Plus/Pro subscription. No OpenAI API key is needed or used.

**Written for coding agents.** Follow it top to bottom. Each step has a command, the expected result, and what to do if the result differs. Stop and ask the human only at steps marked **HUMAN**.

**Where the files are.** The GPT proxy unit template and this guide live in `tools/gpt-backend/`. The launcher is `tools/local-llm/claude-hybrid`, which also reads the shared `tools/local-llm/config.sh`, `tools/local-llm/hybrid-models.conf` and `tools/local-llm/claude-kill-bg.sh`. Keep both directories together in the checkout. `local-llm` is only the name of that shared directory: the GPT model itself is remote, not local.

## What it does

```
claude (frontend)  ->  http://127.0.0.1:4000  ->  http://127.0.0.1:18765  ->  ChatGPT Codex backend
                       router (hybrid-proxy.py)   claude-code-proxy           (OAuth from the proxy's own login)
                       gpt-* models only           Anthropic /v1/messages in, Responses API out
```

`claude-hybrid gpt` starts the proxy on demand if it is not answering, starts the router on `127.0.0.1:4000` (`HYBRID_PORT`), and points Claude Code at the router. The router sends GPT requests to the proxy and sends Anthropic requests to Anthropic. Plain `claude` is not affected and stays on the Anthropic subscription.

## Presets

| Preset | Main / plan / executors | Use |
| --- | --- | --- |
| `claude-hybrid gpt` | `sol` / `sol` / `luna` | all GPT |
| `claude-hybrid gpt-haiku` | `sol` / `sol` / `haiku` | GPT main and plan, real Claude Haiku for executors |

## GPT with native Claude Haiku (`gpt-haiku`)

`claude-hybrid gpt-haiku` keeps the main session and plan mode on GPT and sends executor calls to Anthropic's Claude Haiku subscription endpoint. It is a separate preset, not a change to `claude-hybrid gpt`. The launcher writes a settings file for that configuration under `$LOCAL_LLM_STATE_DIR` and does not change global Claude settings. The router serves port 4000 (`HYBRID_PORT`); the Codex proxy stays on `127.0.0.1:18765`. Do not stop or kill either service or existing Claude sessions to start this mode.

Authentication is two separate existing sign-ins, not API keys: Claude Code's saved subscription OAuth session authenticates native Haiku requests, and the Codex proxy's own saved login authenticates GPT requests. If Claude Code needs its subscription sign-in, run stock `claude` and use `/login` there. Do not set Claude API keys or gateway credentials for this mode. The router sends `claude-*` requests to official Anthropic with their headers and body unchanged, and sends GPT requests to the proxy without an `Authorization` header. GPT gateway auth comes from the proxy's own Codex login, not from Claude Code.

Role map: the main session and the plan (`opus` alias) slot use `gpt-6.2-sol[1m]` at high effort. The executor (`haiku` alias) slot is `claude-haiku-5-5` in `gpt-haiku` and `gpt-6-luna[1m]` in `gpt`. The `sonnet` alias is not used by these presets. The tracked systemd Codex proxy unit sets `CCP_CODEX_EFFORT=high`, which selects upstream Codex effort independently of the effort written into the generated settings. A user-installed unit or environment may override that. Model compaction hints (`[1m]`) and the compact window are separate settings; changing either does not change the upstream effort.

### Try GPT mode

From the repository checkout, start a fresh session:

```
CLAUDE_LOCAL_KILL=no tools/local-llm/claude-hybrid gpt-haiku
```

`CLAUDE_LOCAL_KILL=no` skips the stale-daemon cleanup; do not kill existing sessions. For a smoke check, send a harmless request in the fresh main session, then, if desired, ask the harness to perform an ordinary small task with its executor role. Check the router:

```
tools/local-llm/hybrid-proxy.sh status
curl -s http://127.0.0.1:4000/_hybrid/health            # expect "ok":true and "routing":"family"
```

The router's stderr log lines show the model and the backend chosen for each request. Verify the GPT requests separately in the proxy log (see Facts). This is a user-run live smoke test; it may consume subscription quota. No real credential or inference is needed to document or configure the mode.

The GPT port (`GPT_PROXY_PORT`, default 18765) and the router port (`HYBRID_PORT`, default 4000) must differ and must not collide with other services.

The proxy is the third-party project [raine/claude-code-proxy](https://github.com/raine/claude-code-proxy) (MIT, Rust). Its LLM-oriented docs are at <https://claude-code-proxy.raine.dev/llms.txt>. Tested here with v0.1.50.

## Facts

| Item | Value |
| --- | --- |
| Proxy URL | `http://127.0.0.1:18765` (loopback only; health check `GET /healthz` returns `{"ok":true}`, liveness only, not a credential check) |
| Router URL | `http://127.0.0.1:4000` (loopback only; `GET /_hybrid/health`) |
| Proxy binary | `~/.local/bin/claude-code-proxy` |
| Proxy login (secret, never commit) | `~/.config/claude-code-proxy/codex/auth.json` |
| Proxy request log | `~/.local/state/claude-code-proxy/proxy.log` |
| systemd user unit | `~/.config/systemd/user/claude-code-proxy.service` (not enabled; the launcher starts it on demand) |
| Launcher | `tools/local-llm/claude-hybrid` |
| Generated Claude settings | `~/.local/state/claude-local/claude-hybrid.<checksum>.settings.json` (one per distinct configuration) |
| Model map (`gpt`) | main and plan: `gpt-6.2-sol[1m]`; executors (`haiku` alias): `gpt-6-luna[1m]` |
| Model map (`gpt-haiku`) | main and plan: `gpt-6.2-sol[1m]`; executors: `claude-haiku-5-5` (Anthropic) |
| Effort | the launcher writes `effortLevel` `high` for GPT model ids; the proxy service's `CCP_CODEX_EFFORT=high` selects upstream Codex effort (CLI effort and actual proxy effort are separate controls) |
| Compact window | 272000 tokens (`GPT_COMPACT_WINDOW`) |

Run `claude-code-proxy models` for the models the logged-in account can use. If a model id above is missing, override the alias (see Knobs).

## Tell the human before you start

- This uses an unofficial client of an undocumented ChatGPT backend. The proxy's own README warns of account risk, and OpenAI can change the backend at any time.
- The proxy accepts requests without checking any auth header. Anything that can reach port 18765 can spend the subscription, so it must stay on loopback.
- Claude-only features do not carry over: prompt caching, extended-thinking blocks and server-side web search.

## Step 0: check preconditions

```
uname -sm                                   # expect: Linux x86_64
command -v claude curl gh sha256sum tar systemctl
systemctl --user show-environment >/dev/null && echo systemd-user-ok
case ":$PATH:" in *":$HOME/.local/bin:"*) echo path-ok ;; *) echo "add ~/.local/bin to PATH" ;; esac
```

Expect every command found, `systemd-user-ok` and `path-ok`. For macOS, Windows or no systemd, see "Other platforms". `gh` must be logged in (`gh auth status`) or the release download in step 1 fails.

## Step 1: install the proxy binary (checksum is mandatory)

This is one self-contained block (run it with `bash -s`, so its variables and `set -e` live in its own shell). It downloads, checks the checksum, checks the archive entries, extracts and installs. Any failure exits non-zero and removes its temp dir:

```
bash -s <<'EOF'
set -euo pipefail
tmp="$(mktemp -d)"
fail() { echo "$1" >&2; rm -rf "$tmp"; exit 1; }
gh release download --repo raine/claude-code-proxy --dir "$tmp" \
  --pattern 'claude-code-proxy-linux-amd64.tar.gz' \
  --pattern 'claude-code-proxy-linux-amd64.sha256' || fail "download failed"
want="$(awk 'NR==1 {print $1}' "$tmp/claude-code-proxy-linux-amd64.sha256")"
got="$(sha256sum "$tmp/claude-code-proxy-linux-amd64.tar.gz" | awk '{print $1}')"
if [ -z "$want" ] || [ "$want" != "$got" ]; then fail "CHECKSUM-MISMATCH expected=$want got=$got nothing installed"; fi
echo checksum-ok
entries="$(tar -tzf "$tmp/claude-code-proxy-linux-amd64.tar.gz")"
if [ "$entries" != "claude-code-proxy" ]; then
  fail "UNEXPECTED-ARCHIVE: expected exactly one entry named claude-code-proxy (no absolute path, no ..), got: $(printf '%s' "$entries" | tr '\n' ' ')"
fi
mkdir "$tmp/x"
tar -xzf "$tmp/claude-code-proxy-linux-amd64.tar.gz" -C "$tmp/x"
install -d ~/.local/bin
install -m 0755 "$tmp/x/claude-code-proxy" ~/.local/bin/claude-code-proxy
rm -rf "$tmp"
~/.local/bin/claude-code-proxy --version                 # expect: claude-code-proxy 0.1.x
EOF
```

If the block prints `CHECKSUM-MISMATCH` or `UNEXPECTED-ARCHIVE`, **stop**: it has already deleted its temp dir and installed nothing. Report the printed hashes or archive listing to the human. Any other failure: read the message, fix that cause, and rerun the whole block.

Do not use the upstream `curl ... | bash` installer: it skips the checksum.

## Step 2 (HUMAN): log the proxy in

The proxy has its **own** login. It does not read the Codex CLI login (`~/.codex/auth.json`), so `codex login` does not help. The login is an interactive browser flow that an agent cannot complete. Ask the human to run, in their own terminal (in a Claude Code prompt: prefix with `!`):

```
claude-code-proxy codex auth login
```

Sign in with the ChatGPT Plus or Pro account, not an OpenAI API account. When the human says it is done, verify:

```
test -s ~/.config/claude-code-proxy/codex/auth.json && echo login-ok
claude-code-proxy models | head -3        # first line starts with "codex:" and lists gpt-* models
```

Do not run the login command yourself and do not read or print the auth file. The launcher refuses to start a GPT preset while this file is missing or empty.

## Step 3: install the service unit

Run from the root of this repo checkout:

```
install -d ~/.config/systemd/user ~/.local/bin
cp tools/gpt-backend/claude-code-proxy.service ~/.config/systemd/user/claude-code-proxy.service
systemctl --user daemon-reload
ln -sfn "$PWD/tools/local-llm/claude-hybrid" ~/.local/bin/claude-hybrid
```

Expect no output. The last line is optional: it puts the launcher on the PATH. Do **not** `systemctl --user enable` the unit (it has no `[Install]` section on purpose); `claude-hybrid gpt` starts it when `/healthz` does not answer. The unit runs `%h/.local/bin/claude-code-proxy serve --no-monitor` with `CCP_BIND_ADDRESS=127.0.0.1` and `CCP_CODEX_EFFORT=high`, so step 1 must have used that path. The service environment sets the upstream Codex effort; it is independent of the launcher's `effortLevel` setting.

Replacing the unit does not change an already-running service. If the proxy is active, first verify that no session or request depends on it; only when safe, apply the new unit with `systemctl --user daemon-reload` and `systemctl --user restart claude-code-proxy.service`. Do not stop or restart a service blindly while it may be serving a session.

For an upgrade from an existing install, run from this checkout to replace the unit and refresh the launcher link:

```
cp tools/gpt-backend/claude-code-proxy.service ~/.config/systemd/user/claude-code-proxy.service
ln -sfn "$PWD/tools/local-llm/claude-hybrid" ~/.local/bin/claude-hybrid
systemctl --user daemon-reload
# Only after confirming the proxy is idle and safe to restart:
systemctl --user restart claude-code-proxy.service
# Then start a fresh session:
tools/local-llm/claude-hybrid gpt
```

Skip the restart command if it is not safe to interrupt the service; the new unit environment applies when it next starts. The router is restarted separately (`tools/local-llm/hybrid-proxy.sh down` then `up`, or `systemctl --user restart hybrid-proxy` if that unit is installed) when it is an older build; `up` reports a router that does not answer with family routing.

## Step 4: verify end to end

Always set `CLAUDE_LOCAL_KILL=no` when you run the launcher non-interactively or from inside a Claude Code background job (see "Sticky daemon"):

```
CLAUDE_LOCAL_KILL=no tools/local-llm/claude-hybrid gpt -p "Reply with exactly the single word: pong"
```

Expect `pong`. A `claude-code:unrecognized_model` line and a "claude.ai connectors are disabled" warning on stderr are normal in this mode. Then confirm the request really went to a GPT model:

```
curl -s http://127.0.0.1:18765/healthz                    # {"ok":true}
curl -s http://127.0.0.1:4000/_hybrid/health              # "ok":true and "routing":"family"
ss -ltn | grep -E '18765|:4000'                           # both on 127.0.0.1, never 0.0.0.0 or [::]
grep '"msg":"request_completed"' ~/.local/state/claude-code-proxy/proxy.log | tail -1
# expect "provider":"codex", "model":"gpt-6.2-sol" and "status":200
```

The `pong` alone is not proof: check the log line. The router's stderr also prints `backend=gpt` for GPT requests. Also confirm plain `claude` is untouched: `env | grep ANTHROPIC_BASE_URL` in a normal shell prints nothing.

## Everyday use

```
tools/local-llm/claude-hybrid gpt              # interactive session on GPT models
tools/local-llm/claude-hybrid gpt -p "..."     # one-shot prompt
tools/local-llm/claude-hybrid gpt-haiku        # GPT main, real Haiku executors
claude                                         # stock Claude, back to the Anthropic subscription
claude-code-proxy monitor                      # live dashboard of proxy requests
systemctl --user stop claude-code-proxy.service    # stop the proxy
tools/local-llm/hybrid-proxy.sh down           # stop the router
```

Start a **fresh Claude Code session** with `claude-hybrid` after changing the launcher or unit; a session already running keeps its existing settings. The proxy is used only by processes started through `claude-hybrid` with a GPT slot. Plain `claude` continues to use the Anthropic backend; do not point global settings at the proxy.

Knobs (environment variables, all optional):

- Model ids: the GPT aliases `sol`, `terra` and `luna` are in `tools/local-llm/hybrid-models.conf`. Override one in `${XDG_CONFIG_HOME:-$HOME/.config}/claude-hybrid/models.conf`, for example `HYBRID_ALIASES[sol]='gpt-6.2-sol[1m]'`. **Keep the `[1m]` suffix**: it is a Claude Code compaction hint (the proxy strips it before sending upstream). Without it Claude Code assumes a 200k context window for unknown model IDs and compacts too early.
- `GPT_COMPACT_WINDOW`: auto-compact threshold for a GPT main slot, default 272000.
- `GPT_PROXY_PORT`: default 18765. This moves only the **client side**: the launcher's health check and URL, and the `gpt` classification in `claude-kill-bg.sh`. It does not change where the proxy listens. `claude-code-proxy serve --help` has `--port <PORT>`; the unit from step 3 does not pass it. For another port, edit your copy in `~/.config/systemd/user/` so `ExecStart` ends with `serve --no-monitor --port <PORT>`, run `systemctl --user daemon-reload`, restart the proxy, and set `GPT_PROXY_PORT` to the same number. Keep `CCP_BIND_ADDRESS=127.0.0.1`.
- `HYBRID_PORT`: router port, default 4000.
- `CLAUDE_LOCAL_KILL=yes|no|ask`: what to do with stale background processes (below). Default `ask`, which does not kill without a terminal and the launch continues.
- `--direct` (`claude-hybrid --direct gpt`): also exports `CLAUDE_LOCAL=1`, which tells the dot-claude harness to work directly (no executor/task rules, if the harness config exempts `CLAUDE_LOCAL`; see `exempt_env` in the repo README). Without it, the harness rules stay on.

The generated settings request effort `high` for GPT model ids. Separately, the service exports `CCP_CODEX_EFFORT=high` to select upstream Codex effort; this proxy-side control is independent of Claude Code's CLI effort setting.

With the harness rules enabled, Claude Code's `opus` and `haiku` aliases resolve through the generated settings to the slot ids (`ANTHROPIC_DEFAULT_OPUS_MODEL` and `ANTHROPIC_DEFAULT_HAIKU_MODEL`). `CLAUDE_CODE_SUBAGENT_MODEL` and `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` are set to empty strings in the generated settings, so the installed harness's fallback Haiku pin does not override the slot aliases.

## Sticky daemon (read before running `claude-hybrid` from a session)

Claude Code background jobs inherit settings from the Claude Code daemon (`claude daemon run`). `claude-hybrid` therefore checks the daemon tree before it starts, using `claude-kill-bg.sh --stale-for hybrid` (a daemon's mode is read from `ANTHROPIC_BASE_URL` in `/proc/<pid>/environ`; `127.0.0.1:18765` is `gpt`, the router port is `hybrid`). If the daemon is on Anthropic (usual case), it reports `found N stale daemon-tree Claude process(es)`. Stock `claude` does not run this check.

**Killing the daemon tree ends every running background Claude job, including the session that is running you.** So:

- From a background job or any non-interactive run: always `CLAUDE_LOCAL_KILL=no`.
- Never run `claude-kill-bg.sh` without `--dry-run` or `--count` from inside a Claude Code session.
- Only the human decides to kill: `CLAUDE_LOCAL_KILL=yes tools/local-llm/claude-hybrid gpt` after they have confirmed nothing important is running. Mark a process to keep with `CLAUDE_LOCAL_KEEP=1`.

With `CLAUDE_LOCAL_KILL=no` a stale daemon keeps its old settings, so new background jobs may still start on Anthropic. The interactive session itself is unaffected.

## Rules for agents

- Do not edit `~/.claude/settings.json` to point at the proxy or the router: that would move every plain `claude` session to GPT. Use `claude-hybrid`.
- Do not set `ANTHROPIC_API_KEY` for this mode (the launcher sets it empty), and never bind the proxy to anything but `127.0.0.1` (`CCP_BIND_ADDRESS`).
- Do not read, print, copy or commit `~/.config/claude-code-proxy/` (it holds the OAuth tokens). Everything in this repo uses `$HOME`, `~` and `%h`; keep personal paths and account details out of commits.
- Do not run the interactive login yourself (step 2).
- Do not dispatch GPT sessions in a loop: each one spends the human's ChatGPT subscription quota.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `claude-code-proxy: command not found` | Step 1 not done, or `~/.local/bin` is not on PATH. |
| `claude-code-proxy is not logged in (missing ...)` from `claude-hybrid` | Step 2. |
| `could not start claude-code-proxy.service` | Run `systemctl --user status claude-code-proxy.service`. Usual causes: unit not copied (step 3), binary not at `~/.local/bin/claude-code-proxy`, port 18765 already in use (`ss -ltnp \| grep 18765`). |
| `claude-code-proxy did not become healthy` | Same checks; read `journalctl --user -u claude-code-proxy.service -n 30` and the proxy log. |
| `something on ... answers but is not the family-routing hybrid proxy` | An old router holds the port. Restart it: `systemctl --user restart hybrid-proxy`, or stop the process found with `ss -ltnp \| grep 4000` and run `tools/local-llm/hybrid-proxy.sh up`. |
| `502` with `hybrid-proxy: gpt unreachable` | The proxy is not answering on `GPT_PROXY_PORT`. Check `curl -s http://127.0.0.1:18765/healthz` and the unit status. The router does not fall back to Anthropic. |
| Request fails and the proxy log shows an upstream auth error | The login expired or was revoked. Ask the human to repeat step 2. |
| Session compacts far too early | A model ID lost its `[1m]` suffix (an alias override in `models.conf`). |
| A subagent still shows a Claude model | The generated settings file is stale or the session was not started through `claude-hybrid`. Start a fresh session with `claude-hybrid gpt` and check the newest generated file: `jq '.env \| {ANTHROPIC_DEFAULT_OPUS_MODEL, ANTHROPIC_DEFAULT_HAIKU_MODEL, CLAUDE_CODE_SUBAGENT_MODEL, CLAUDE_CODE_SUBAGENT_MODEL_FORCE}' "$(ls -t ~/.local/state/claude-local/claude-hybrid.*.settings.json \| head -1)"`. Expect `gpt-6.2-sol[1m]` for opus, `gpt-6-luna[1m]` for haiku with `gpt`, and empty strings for both subagent pins. |
| `found N stale daemon-tree Claude process(es)` | See "Sticky daemon". |

## Other platforms

- macOS: `brew install raine/claude-code-proxy/claude-code-proxy`. There is no systemd, so start the proxy yourself first (`claude-code-proxy serve --no-monitor &`); the launcher only auto-starts it through `systemctl --user`. `CLAUDE_LOCAL_KILL=no` skips only the kill, not the daemon check: `claude-hybrid` always runs `claude-kill-bg.sh --stale-for <mode> --count`. That check reads `/proc`, which macOS does not have. With no `/proc` the process scan finds nothing, so `--count` prints `0` and the launcher continues without a warning. Expect `0`, or comment the check out of a local copy. The kill script also uses `declare -A` (bash 4 or newer), and macOS's default `/bin/bash` is 3.2, so put a newer bash first in `PATH` (this was read from the script, not run on macOS).
- Windows, or Linux on another CPU: use the matching release asset from <https://github.com/raine/claude-code-proxy/releases> and follow the upstream docs; the launcher is bash and Linux-oriented.

## Uninstall

```
systemctl --user stop claude-code-proxy.service
rm -f ~/.config/systemd/user/claude-code-proxy.service ~/.local/bin/claude-hybrid ~/.local/bin/claude-code-proxy
systemctl --user daemon-reload
rm -rf ~/.config/claude-code-proxy ~/.local/state/claude-code-proxy     # deletes the proxy login and logs
rm -f ~/.local/state/claude-local/claude-hybrid.*.settings.json
```

Ask the human before the `rm -rf` line: it deletes the proxy login, and they would have to repeat step 2.
