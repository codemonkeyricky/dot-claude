# GPT backend for Claude Code (`claude-gpt`)

Run the Claude Code frontend (its tools, hooks, skills and subagents) on GPT models through the human's ChatGPT Plus/Pro subscription. No OpenAI API key is needed or used.

**Written for coding agents.** Follow it top to bottom. Each step has a command, the expected result, and what to do if the result differs. Stop and ask the human only at steps marked **HUMAN**.

**Where the files are.** The launcher, the unit template and this guide live in `tools/gpt-backend/`. `claude-gpt` reuses the shared `tools/local-llm/config.sh` and `tools/local-llm/claude-kill-bg.sh`, so keep both directories together in the checkout. `local-llm` is only the name of that shared-launcher directory: the GPT model itself is remote, not local.

## What it does

```
claude (frontend)  ->  http://127.0.0.1:18765  ->  ChatGPT Codex backend
                       claude-code-proxy           (OAuth from the proxy's own login)
                       Anthropic /v1/messages in, Responses API out
```

`claude-gpt` is a wrapper that starts the proxy on demand, points Claude Code at it and maps the model aliases to GPT models. Plain `claude` and `claude-anthropic` are not affected and stay on the Anthropic subscription.

## GPT with native Claude Haiku (opt-in hybrid)

Use `claude-gpt --hybrid` from this checkout to route the main session and Opus-role agents to GPT while sending Haiku-role executor calls directly to Anthropic's Claude Haiku subscription endpoint. It is opt-in: plain `claude-gpt` retains its existing all-GPT routing, and the existing Ollama-backed `claude-hybrid` mode is unchanged. The launcher writes a separate `claude-gpt-hybrid.settings.json`; it does not change global Claude settings. The dedicated router listens on `127.0.0.1:18766`, while the Codex proxy remains on `127.0.0.1:18765`; each has separate process identity and log files. Do not stop or kill either service or existing Claude sessions to start hybrid mode.

Authentication is two separate existing sign-ins, not API keys: Claude Code's saved subscription OAuth session authenticates native Haiku requests, and the Codex proxy's own saved login authenticates GPT requests. If Claude Code needs its subscription sign-in, run `claude-anthropic` and use `/login` there. Do not set Claude API keys or gateway credentials for hybrid mode. The router sends native Haiku requests to official Anthropic, forwarding the Claude bearer OAuth credential and OAuth beta header; it transforms GPT requests to the proxy's Messages API input and strips authorization credentials before forwarding. GPT gateway auth is sourced from the proxy's own Codex login, not Claude Code.

Role map: main session and Opus-role diagnoser/reviewer aliases use `gpt-6.2-sol[1m]` at high effort; Sonnet remains `gpt-6.1-terra[1m]`; Haiku executor alias is real `claude-haiku-5-5` with Claude Code's native Haiku effort setting; unrelated small-fast remains `gpt-6-luna[1m]`. The tracked systemd Codex proxy unit sets `CCP_CODEX_EFFORT=high`, selecting upstream Codex effort independently of Claude Code's generated `effortLevel`. A user-installed unit or environment may override that. Model compaction hints (`[1m]`) and the configured compaction threshold are separate settings; changing either does not change the upstream effort.

### Try hybrid mode

From the repository checkout, start a fresh session:

```
CLAUDE_LOCAL_KILL=no tools/gpt-backend/claude-gpt --hybrid
```

The flag is first so it is consumed by the launcher. `CLAUDE_LOCAL_KILL=no` avoids stale-daemon cleanup; do not kill existing sessions. For a smoke check, use a harmless request in a fresh main session, then, if desired, ask the harness to perform an ordinary small task with its Haiku executor role. Verify router status/logs with `tools/local-llm/hybrid-proxy.sh status --profile gpt` and `~/.local/state/claude-local/hybrid-proxy-gpt.log`; verify GPT requests separately with `claude-code-proxy monitor` or `~/.local/state/claude-code-proxy/proxy.log`. The router log identifies the selected backend/model; the proxy monitor's displayed effort is not guaranteed to represent the final effective upstream effort. This is a user-run live smoke test; it may consume subscription quota. No real credential or inference is needed to document or configure the mode.

Hybrid settings use `GPT_ROUTER_PORT` (default 18766) and `GPT_PROXY_PORT` (default 18765), which must differ and not collide with the existing Ollama hybrid port. Router profile controls: `tools/local-llm/hybrid-proxy.sh up|down|status --profile gpt`. The GPT profile has separate PID/log state from the Ollama profile. Do not run `down` against an active router if any session depends on it.

The proxy is the third-party project [raine/claude-code-proxy](https://github.com/raine/claude-code-proxy) (MIT, Rust). Its LLM-oriented docs are at <https://claude-code-proxy.raine.dev/llms.txt>. Tested here with v0.1.50.

## Facts

| Item | Value |
| --- | --- |
| Proxy URL | `http://127.0.0.1:18765` (loopback only; health check `GET /healthz` returns `{"ok":true}`, liveness only, not a credential check) |
| Proxy binary | `~/.local/bin/claude-code-proxy` |
| Proxy login (secret, never commit) | `~/.config/claude-code-proxy/codex/auth.json` |
| Proxy request log | `~/.local/state/claude-code-proxy/proxy.log` |
| systemd user unit | `~/.config/systemd/user/claude-code-proxy.service` (not enabled; `claude-gpt` starts it on demand) |
| Launcher | `claude-gpt` (this directory) |
| Generated Claude settings | `~/.local/state/claude-local/claude-gpt.settings.json` (rewritten on every launch) |
| Model map | main and opus alias: `gpt-6.2-sol[1m]`; sonnet alias: `gpt-6.1-terra[1m]`; haiku and small-fast aliases: `gpt-6-luna[1m]`; executor and review roles use Claude Code's `haiku` and `opus` aliases, respectively |
| Effort | launcher-generated Claude settings request `high`; the proxy service's `CCP_CODEX_EFFORT=high` selects upstream Codex effort (CLI effort and actual proxy effort are separate controls) |
| Compact window | 272000 tokens |

Run `claude-code-proxy models` for the models the logged-in account can use. If an ID above is missing, override it (see Knobs).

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

Do not run the login command yourself and do not read or print the auth file.

## Step 3: install the launcher and the service unit

Run from the root of this repo checkout:

```
install -d ~/.config/systemd/user ~/.local/bin
cp tools/gpt-backend/claude-code-proxy.service ~/.config/systemd/user/claude-code-proxy.service
systemctl --user daemon-reload
ln -sfn "$PWD/tools/gpt-backend/claude-gpt" ~/.local/bin/claude-gpt
ln -sfn "$PWD/tools/local-llm/claude-anthropic" ~/.local/bin/claude-anthropic
```

Expect no output. Do **not** `systemctl --user enable` the unit (it has no `[Install]` section on purpose); `claude-gpt` starts it when `/healthz` does not answer. The unit runs `%h/.local/bin/claude-code-proxy serve --no-monitor` with `CCP_BIND_ADDRESS=127.0.0.1` and `CCP_CODEX_EFFORT=high`, so step 1 must have used that path. The service environment sets the upstream Codex effort; it is independent of Claude Code's launcher `effortLevel` setting.

Replacing the unit does not change an already-running service. If the proxy is active, first verify that no session or request depends on it; only when safe, apply the new unit with `systemctl --user daemon-reload` and `systemctl --user restart claude-code-proxy.service`. Do not stop or restart a service blindly while it may be serving a session.

For an upgrade from an existing install, run from this checkout to replace the unit and refresh the launcher link:

```
cp tools/gpt-backend/claude-code-proxy.service ~/.config/systemd/user/claude-code-proxy.service
ln -sfn "$PWD/tools/gpt-backend/claude-gpt" ~/.local/bin/claude-gpt
systemctl --user daemon-reload
# Only after confirming the proxy is idle and safe to restart:
systemctl --user restart claude-code-proxy.service
# Then start a fresh session:
claude-gpt
```

Skip the restart command if it is not safe to interrupt the service; the new unit environment applies when it next starts.

`tools/local-llm/setup.sh` also creates the `claude-gpt` symlink, but it first requires Ollama and a pulled local model (it is written for `claude-local`). On a machine without Ollama, use the `ln` lines above.

## Step 4: verify end to end

Always set `CLAUDE_LOCAL_KILL=no` when you run `claude-gpt` non-interactively or from inside a Claude Code background job (see "Sticky daemon"):

```
CLAUDE_LOCAL_KILL=no claude-gpt -p "Reply with exactly the single word: pong"
```

Expect `pong`. A `claude-code:unrecognized_model` line and a "claude.ai connectors are disabled" warning on stderr are normal in this mode. Then confirm the request really went to a GPT model:

```
curl -s http://127.0.0.1:18765/healthz                    # {"ok":true}
ss -ltn | grep 18765                                      # listens on 127.0.0.1:18765, never 0.0.0.0 or [::]
grep '"msg":"request_completed"' ~/.local/state/claude-code-proxy/proxy.log | tail -1
# expect "provider":"codex", "model":"gpt-6.2-sol" and "status":200
```

The `pong` alone is not proof: check the log line. Also confirm plain `claude` is untouched: `env | grep ANTHROPIC_BASE_URL` in a normal shell prints nothing.

## Everyday use

```
claude-gpt                      # interactive session on GPT models
claude-gpt -p "..."            # one-shot prompt
claude-anthropic                # back to the Anthropic subscription
claude-code-proxy monitor       # live dashboard of proxy requests
systemctl --user stop claude-code-proxy.service    # stop the proxy
```

Start a **fresh Claude Code session** with `claude-gpt` after changing the launcher or unit; a session already running with another launcher keeps its existing settings. The proxy is used only by processes started through `claude-gpt` in GPT mode. Plain `claude` and `claude-anthropic` continue to use their existing backend; do not point global settings at the proxy.

Knobs (environment variables, all optional):

- `GPT_MODEL_MAIN`, `GPT_MODEL_SONNET`, `GPT_MODEL_SMALL`: override the model IDs. **Keep the `[1m]` suffix**: it is a Claude Code compaction hint (the proxy strips it before sending upstream). Without it Claude Code assumes a 200k context window for unknown model IDs and compacts too early.
- `GPT_COMPACT_WINDOW`: auto-compact threshold, default 272000.
- `GPT_PROXY_PORT`: default 18765. This moves only the **client side**: claude-gpt's health check and URL, and the `gpt` classification in `claude-kill-bg.sh`. It does not change where the proxy listens. `claude-code-proxy serve --help` has `--port <PORT>` (it shows no default; this guide's facts table gives 18765), and the unit from step 3 does not pass it. For another port, edit your copy in `~/.config/systemd/user/` so `ExecStart` ends with `serve --no-monitor --port <PORT>`, run `systemctl --user daemon-reload`, restart the proxy, and set `GPT_PROXY_PORT` to the same number. Keep `CCP_BIND_ADDRESS=127.0.0.1`.
- `CLAUDE_LOCAL_KILL=yes|no|ask`: what to do with stale background processes (below). Default `ask`, which refuses without a terminal.
The generated Claude settings request launcher effort `high`. Separately, the service exports `CCP_CODEX_EFFORT=high` to select upstream Codex effort; this proxy-side control is independent of Claude Code's CLI effort setting.

With normal harness rules enabled, Claude Code's `opus` and `haiku` aliases route review/diagnosis roles to Sol and executor roles to Luna via `ANTHROPIC_DEFAULT_OPUS_MODEL` and `ANTHROPIC_DEFAULT_HAIKU_MODEL`; sonnet stays Terra. Both `CLAUDE_CODE_SUBAGENT_MODEL` and `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` are deliberately empty in the launcher environment and generated settings, preventing the installed harness's fallback Haiku pin from overriding role aliases.

`CLAUDE_GPT_DIRECT=1` also exports `CLAUDE_LOCAL=1`, which tells the dot-claude harness to work directly (no executor/task rules, if the harness config exempts `CLAUDE_LOCAL`; see `exempt_env` in the repo README). Without it, the harness rules stay on.

## Sticky daemon (read before running `claude-gpt` from a session)

Claude Code background jobs inherit settings from the Claude Code daemon (`claude daemon run`). `claude-gpt` therefore checks whether the daemon tree runs in `gpt` mode, using `claude-kill-bg.sh --stale-for gpt` (a daemon's mode is read from `ANTHROPIC_BASE_URL` in `/proc/<pid>/environ`; `127.0.0.1:18765` is `gpt`). If the daemon is on Anthropic (usual case), it reports `found N stale daemon-tree Claude process(es)`.

**Killing the daemon tree ends every running background Claude job, including the session that is running you.** So:

- From a background job or any non-interactive run: always `CLAUDE_LOCAL_KILL=no`.
- Never run `claude-kill-bg.sh` without `--dry-run` or `--count` from inside a Claude Code session.
- Only the human decides to kill: `CLAUDE_LOCAL_KILL=yes claude-gpt` after they have confirmed nothing important is running. Mark a process to keep with `CLAUDE_LOCAL_KEEP=1`.

With `CLAUDE_LOCAL_KILL=no` a stale daemon keeps its old settings, so new background jobs may still start on Anthropic. The interactive `claude-gpt` session itself is unaffected.

## Rules for agents

- Do not edit `~/.claude/settings.json` to point at the proxy: that would move every plain `claude` session to GPT. Use `claude-gpt`.
- Do not set `ANTHROPIC_API_KEY` for this mode (the wrapper sets it empty), and never bind the proxy to anything but `127.0.0.1` (`CCP_BIND_ADDRESS`).
- Do not read, print, copy or commit `~/.config/claude-code-proxy/` (it holds the OAuth tokens). Everything in this repo uses `$HOME`, `~` and `%h`; keep personal paths and account details out of commits.
- Do not run the interactive login yourself (step 2).
- Do not dispatch `claude-gpt` sessions in a loop: each one spends the human's ChatGPT subscription quota.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `claude-code-proxy: command not found` | Step 1 not done, or `~/.local/bin` is not on PATH. |
| `claude-code-proxy is not logged in (missing ...)` from `claude-gpt` | Step 2. |
| `could not start claude-code-proxy.service` | Run `systemctl --user status claude-code-proxy.service`. Usual causes: unit not copied (step 3), binary not at `~/.local/bin/claude-code-proxy`, port 18765 already in use (`ss -ltnp \| grep 18765`). |
| `claude-code-proxy did not become healthy` | Same checks; read `journalctl --user -u claude-code-proxy.service -n 30` and the proxy log. |
| Request fails and the proxy log shows an upstream auth error | The login expired or was revoked. Ask the human to repeat step 2. |
| Session compacts far too early | A model ID lost its `[1m]` suffix (a `GPT_MODEL_*` override). |
| A subagent still shows a Claude model | The generated settings file is stale or `claude` was not started through `claude-gpt`. Start a fresh `claude-gpt` session and verify `jq '.env | {ANTHROPIC_DEFAULT_OPUS_MODEL, ANTHROPIC_DEFAULT_HAIKU_MODEL, CLAUDE_CODE_SUBAGENT_MODEL, CLAUDE_CODE_SUBAGENT_MODEL_FORCE}' ~/.local/state/claude-local/claude-gpt.settings.json`: expect Sol and Luna GPT IDs for the aliases and empty strings for both subagent pins. |
| `found N stale daemon-tree Claude process(es)` | See "Sticky daemon". |

## Other platforms

- macOS: `brew install raine/claude-code-proxy/claude-code-proxy`. There is no systemd, so start the proxy yourself first (`claude-code-proxy serve --no-monitor &`); `claude-gpt` only auto-starts it through `systemctl --user`. `CLAUDE_LOCAL_KILL=no` skips only the kill, not the daemon check: `claude-gpt` always runs `claude-kill-bg.sh --stale-for gpt --count`. That check reads `/proc`, which macOS does not have. With no `/proc` the process scan finds nothing, so `--count` prints `0` and `claude-gpt` continues without a warning. Expect `0`, or comment the check out of a local copy. The kill script also uses `declare -A` (bash 4 or newer), and macOS's default `/bin/bash` is 3.2, so put a newer bash first in `PATH` (this was read from the script, not run on macOS).
- Windows, or Linux on another CPU: use the matching release asset from <https://github.com/raine/claude-code-proxy/releases> and follow the upstream docs; the launcher is bash and Linux-oriented.

## Uninstall

```
systemctl --user stop claude-code-proxy.service
rm -f ~/.config/systemd/user/claude-code-proxy.service ~/.local/bin/claude-gpt ~/.local/bin/claude-code-proxy
systemctl --user daemon-reload
rm -rf ~/.config/claude-code-proxy ~/.local/state/claude-code-proxy     # deletes the proxy login and logs
rm -f ~/.local/state/claude-local/claude-gpt.settings.json
```

Ask the human before the `rm -rf` line: it deletes the proxy login, and they would have to repeat step 2.
