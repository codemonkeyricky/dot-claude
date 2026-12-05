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

die() { echo "FAIL: $*" >&2; exit 1; }
step() { printf '\n== %s\n' "$*"; }
usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$SELF"; }

# The body lives in main so that git pull, which may replace this file, cannot change the code
# that is already running. The last line of the file calls main and exits before bash reads further.
main() {
  local DRY=0 YES=0 arg answer branch body backup ok link template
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
  for c in git curl python3 systemctl sed; do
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
  4. replace $UNIT_FILE (old copy kept as .bak-<time>), then reload, enable and restart it
  5. check $HEALTH_URL reports routing "family"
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
  systemctl --user restart hybrid-proxy

  step "check router"
  ok=0
  for _ in $(seq 1 20); do
    body="$(curl -sf -m 2 "$HEALTH_URL" 2>/dev/null | tr -d ' \n' || true)"
    if [[ "$body" == *'"ok":true'* && "$body" == *'"routing":"family"'* ]]; then ok=1; break; fi
    sleep 0.5
  done
  ((ok)) || die "router did not report routing \"family\" at $HEALTH_URL. See: systemctl --user status hybrid-proxy; tail $STATE_DIR/hybrid-proxy.log"
  echo "ok: router is up with family routing"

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
  tail $STATE_DIR/hybrid-proxy.log      (shows backend= for each request)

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
