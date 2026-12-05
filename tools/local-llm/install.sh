#!/usr/bin/env bash
# Install or update claude-hybrid from a checkout of main, then restart the router on 127.0.0.1:4000.
# Safe to re-run. It never merges or edits git history; it only pulls main with --ff-only.
#
# Usage: tools/local-llm/install.sh [--yes|--dry-run]
#
#   tools/local-llm/install.sh               install (asks once before changing anything)
#   tools/local-llm/install.sh --yes         install without asking
#   tools/local-llm/install.sh --dry-run     print the steps, change nothing
#
# The checkout is the git repo that contains this script. The claude-hybrid link and the router
# service point into it, so keep that checkout on main and do not move it. Run this only from main:
# deploy.sh on an old branch would roll the installed harness back to that branch.
set -euo pipefail

SELF="$(readlink -f "${BASH_SOURCE[0]}")"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_FILE="$UNIT_DIR/hybrid-proxy.service"
STATE_DIR="${LOCAL_LLM_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/claude-local}"
HEALTH_URL="http://127.0.0.1:4000/_hybrid/health"
# The unit writes here (see hybrid-proxy.service), whatever XDG_STATE_HOME or LOCAL_LLM_STATE_DIR say.
LOG_FILE="$HOME/.local/state/claude-local/hybrid-proxy.log"

die() { echo "FAIL: $*" >&2; exit 1; }
step() { printf '\n== %s\n' "$*"; }
usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$SELF"; }
# Listeners on the router port: ss lines whose local address is 127.0.0.1:4000, 0.0.0.0:4000 or *:4000.
port_listeners() {
  ss -ltnpH 'sport = :4000' 2>/dev/null | awk '$4 == "127.0.0.1:4000" || $4 == "0.0.0.0:4000" || $4 == "*:4000"' || true
}

# The body lives in main so that git pull, which may replace this file, cannot change the code
# that is already running. The last line of the file calls main and exits before bash reads further.
main() {
  local DRY=0 YES=0 arg answer branch body backup ok link template fail active main_pid listeners
  for arg in "$@"; do
    case "$arg" in
      --dry-run) DRY=1 ;;
      --yes|-y) YES=1 ;;
      -h|--help) usage; return 0 ;;
      *) echo "unknown argument: $arg (try --help)" >&2; return 2 ;;
    esac
  done

  step "preflight"
  local c
  for c in git curl python3 systemctl sed ss; do
    command -v "$c" >/dev/null 2>&1 || die "$c is not on PATH"
  done
  local REPO
  REPO="$(git -C "$(dirname "$SELF")" rev-parse --show-toplevel 2>/dev/null)" \
    || die "$SELF is not inside a git checkout"
  [[ "$REPO" != *[[:space:]\|\&\\]* ]] || die "checkout path must not contain spaces, |, & or \\: $REPO"
  branch="$(git -C "$REPO" symbolic-ref --short -q HEAD || true)"
  [[ "$branch" == main ]] || die "$REPO is on '${branch:-a detached HEAD}', not main. Check out main in this checkout and run again. Running from another branch would roll the installed harness back to that branch."
  [[ -z "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]] \
    || die "$REPO has uncommitted changes; commit or stash them first"
  echo "ok: installing from $REPO"

  if ((DRY)); then
    cat <<EOF

dry run, nothing changed. A real run would:
  1. git -C $REPO pull --ff-only origin main
  2. $REPO/deploy.sh                      (installs the harness and hooks into ~/.claude)
  3. $REPO/tools/local-llm/setup.sh       (starts ollama, warms the local model, links claude-hybrid,
                                           removes the old launcher links)
  4. replace $UNIT_FILE (old copy kept as .bak-<time>), then reload and enable it
  5. stop the hybrid-proxy unit, then stop any router that hybrid-proxy.sh up started (pid file)
  6. check port 4000 is free (ss); if another process holds it, stop and name it (never killed here)
  7. clear any start-limit failure, then start the unit
  8. check $HEALTH_URL reports routing "family", the unit is active, and the port 4000 listener is its MainPID
  router log: $LOG_FILE
EOF
    return 0
  fi

  if ((!YES)); then
    [[ -t 0 ]] || die "not a terminal; re-run with --yes"
    echo
    echo "This updates ~/.claude, replaces the launcher links and restarts the router on 127.0.0.1:4000."
    echo "Exit any running claude-hybrid, claude-local-all or claude-route sessions first."
    read -r -p "Continue? [y/N] " answer
    [[ "$answer" == [yY] || "$answer" == [yY][eE][sS] ]] || die "cancelled, nothing changed"
  fi

  step "update main"
  git -C "$REPO" pull --ff-only origin main

  step "install harness and hooks (deploy.sh)"
  "$REPO/deploy.sh"

  step "launcher setup (tools/local-llm/setup.sh)"
  echo "note: ignore its router restart hint, the next step does that."
  "$REPO/tools/local-llm/setup.sh"

  step "router service"
  mkdir -p "$UNIT_DIR" "$STATE_DIR"
  template="$REPO/tools/local-llm/hybrid-proxy.service"
  [[ -f "$template" ]] || die "missing $template"
  new_unit="$(mktemp)"
  trap 'rm -f "$new_unit"' EXIT
  sed "s|/REPLACE/WITH/CHECKOUT|$REPO|g" "$template" >"$new_unit"
  grep -q "^ExecStart=.* $REPO/tools/local-llm/hybrid-proxy.py\$" "$new_unit" \
    || die "could not point the service template at $REPO; $UNIT_FILE left unchanged"
  if [[ -f "$UNIT_FILE" ]] && ! cmp -s "$new_unit" "$UNIT_FILE"; then
    backup="$UNIT_FILE.bak-$(date +%Y%m%d-%H%M%S)"
    cp -p "$UNIT_FILE" "$backup"
    echo "ok: old service file saved as $backup"
  fi
  install -m 644 "$new_unit" "$UNIT_FILE"
  systemctl --user daemon-reload
  systemctl --user enable hybrid-proxy

  step "free port 4000"
  systemctl --user stop hybrid-proxy || die "could not stop hybrid-proxy; see: systemctl --user status hybrid-proxy"
  HYBRID_UNIT= "$REPO/tools/local-llm/hybrid-proxy.sh" down \
    || die "could not stop the router started by hybrid-proxy.sh up; see: $REPO/tools/local-llm/hybrid-proxy.sh status"
  listeners="$(port_listeners)"
  if [[ -n "$listeners" ]]; then
    die "port 4000 is still held by another process, so the hybrid-proxy service cannot start. Listener:
$listeners
Stop that process yourself, then re-run this script. The hybrid-proxy service is currently stopped."
  fi
  echo "ok: port 4000 is free"

  step "start router"
  systemctl --user reset-failed hybrid-proxy 2>/dev/null || true
  systemctl --user start hybrid-proxy \
    || die "systemctl --user start hybrid-proxy failed. See: systemctl --user status hybrid-proxy; tail $LOG_FILE"

  step "check router"
  mkdir -p "$(dirname "$LOG_FILE")"
  ok=0
  for _ in $(seq 1 20); do
    body="$(curl -sf -m 2 "$HEALTH_URL" 2>/dev/null | tr -d ' \n' || true)"
    fail="router did not report routing \"family\" at $HEALTH_URL"
    if [[ "$body" == *'"ok":true'* && "$body" == *'"routing":"family"'* ]]; then
      active="$(systemctl --user is-active hybrid-proxy 2>/dev/null || true)"
      main_pid="$(systemctl --user show -p MainPID --value hybrid-proxy 2>/dev/null || true)"
      listeners="$(port_listeners)"
      if [[ "$active" != active ]]; then
        fail="unit hybrid-proxy is not active (systemctl --user is-active says: ${active:-nothing})"
      elif [[ ! "$main_pid" =~ ^[1-9][0-9]*$ ]]; then
        fail="unit hybrid-proxy has no main process (MainPID is '${main_pid:-empty}')"
      elif [[ "$listeners" == *"pid=${main_pid},"* ]]; then
        ok=1
        break
      else
        fail="the listener on 127.0.0.1:4000 is not the hybrid-proxy process (MainPID $main_pid); listener: ${listeners:-none}"
      fi
    fi
    sleep 0.5
  done
  ((ok)) || die "$fail. How to look: systemctl --user status hybrid-proxy; tail $LOG_FILE; ss -ltnp"
  echo "ok: router is up with family routing (unit active, pid $main_pid holds 127.0.0.1:4000)"

  step "check command"
  link="$HOME/.local/bin/claude-hybrid"
  [[ "$(readlink -f "$link" 2>/dev/null)" == "$(readlink -f "$REPO/tools/local-llm/claude-hybrid")" ]] \
    || die "$link does not point into $REPO"
  echo "ok: $link"

  if grep -q 'claude-route' "$HOME/.bashrc" 2>/dev/null; then
    echo "Optional cleanup: ~/.bashrc still defines a claude() function that calls claude-route. You can delete it."
  fi

  cat <<EOF

============================================================
claude-hybrid is installed. How to run it:

  claude-hybrid [MAIN/PLAN/EXEC | preset] [claude args]

  MAIN  everyday work
  PLAN  plan mode, design and review
  EXEC  executors and small background calls

  claude-hybrid                    sonnet / opus / haiku
  claude-hybrid gpt                sol / sol / luna
  claude-hybrid gpt-haiku          sol / sol / haiku
  claude-hybrid exec-local         sonnet / opus / qwen
  claude-hybrid local              qwen / qwen / qwen
  claude-hybrid qwen/sol/haiku     any mix you like
  claude-hybrid --direct local     all local, no executor/task rules
  claude                           stock Claude Code, unchanged

  Aliases: sonnet opus haiku fable sol terra luna qwen qwen4moe
  Pass arguments to claude after the spec:  claude-hybrid gpt --resume
  Put -- before a prompt that contains "/":  claude-hybrid gpt -- "fix a/b"

First check:
  claude-hybrid sol/sol/haiku -p hi
  claude-hybrid qwen/sol/haiku -p hi
  tail $LOG_FILE      (shows backend= for each request)

If needed:
  GPT login (once):  claude-code-proxy codex auth login
  Qwen4 MoE (untested here; your ollama may be too old):
                     ollama pull hf.co/unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_XL
                     claude-hybrid qwen4moe/sol/haiku
  Your own alias:    add HYBRID_ALIASES[name]='model-id' to ~/.config/claude-hybrid/models.conf
  Router:            systemctl --user status hybrid-proxy
============================================================
EOF
}

main "$@"; exit
