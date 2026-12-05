#!/usr/bin/env bash
# Start, stop or inspect hybrid-proxy.py (the Claude router with family routing by model name).
# Usage: hybrid-proxy.sh up|down|status [--quiet]
set -euo pipefail

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
# shellcheck source=config.sh
source "$DIR/config.sh"
PY="$DIR/hybrid-proxy.py"
ACTION="${1:-}"
QUIET=0
shift || true
while (($#)); do
  case "$1" in
    --quiet) QUIET=1 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done
PORT="$HYBRID_PORT"
BASE_URL="$HYBRID_URL"
PIDFILE="$LOCAL_LLM_STATE_DIR/hybrid-proxy.pid"
LOG="$LOCAL_LLM_STATE_DIR/hybrid-proxy.log"
UNIT="${HYBRID_UNIT-hybrid-proxy}"
say() { if [[ $QUIET -eq 0 ]]; then echo "$@"; fi; }

unit_installed() {
  [[ -n "$UNIT" && -f "$HOME/.config/systemd/user/$UNIT.service" ]] && command -v systemctl >/dev/null 2>&1
}
health() { curl -sf -m 2 "$BASE_URL/_hybrid/health"; }
answering() { health >/dev/null 2>&1; }
healthy() {
  local body
  body="$(health 2>/dev/null | tr -d ' \n')" || return 1
  [[ "$body" == *'"ok":true'* && "$body" == *'"routing":"family"'* ]]
}

is_proxy_pid() {
  [[ "$1" =~ ^[0-9]+$ ]] || return 1
  local -a argv=()
  mapfile -d '' -t argv <"/proc/$1/cmdline" 2>/dev/null || return 1
  [[ ${#argv[@]} -eq 3 && "${argv[0]##*/}" == python3* && "${argv[1]}" == "-I" && "${argv[2]}" == "$PY" ]]
}
read_pid() {
  if [[ -f "$PIDFILE" ]]; then cat "$PIDFILE" 2>/dev/null || true; fi
  return 0
}

up() {
  if answering; then
    if healthy; then say "hybrid proxy already answering on $BASE_URL"; return 0; fi
    echo "something on $BASE_URL answers but is not the family-routing hybrid proxy (an old header-mode router?)." >&2
    if unit_installed; then
      echo "Restart it with: systemctl --user restart $UNIT" >&2
    else
      echo "Stop that process (find it with: ss -ltnp | grep $PORT), then run up again." >&2
    fi
    exit 1
  fi
  if unit_installed; then
    if ! systemctl --user start "$UNIT"; then echo "systemctl --user start $UNIT failed" >&2; exit 1; fi
    for _ in $(seq 1 20); do
      if healthy; then say "hybrid proxy up on $BASE_URL (systemd unit $UNIT)"; return 0; fi
      sleep 0.5
    done
    echo "unit $UNIT started but $BASE_URL did not report routing family within 10 s. Log tail ($LOG):" >&2
    tail -n 30 "$LOG" >&2 || true
    exit 1
  fi
  [[ -f "$PY" ]] || { echo "missing $PY" >&2; exit 1; }
  local pid
  # HYBRID_GPT_URL is inherited from the environment when exported; no fallback is configured here.
  HYBRID_PORT="$PORT" setsid nohup python3 -I "$PY" >>"$LOG" 2>&1 </dev/null &
  pid=$!
  echo "$pid" >"$PIDFILE"
  for _ in $(seq 1 20); do
    if healthy; then say "hybrid proxy up on $BASE_URL (pid $pid)"; return 0; fi
    if ! kill -0 "$pid" 2>/dev/null; then break; fi
    sleep 0.5
  done
  echo "hybrid proxy did not report routing family on $BASE_URL within 10 s. Log tail ($LOG):" >&2
  tail -n 30 "$LOG" >&2 || true
  kill "$pid" 2>/dev/null || true
  rm -f "$PIDFILE"
  exit 1
}

down() {
  if unit_installed; then
    systemctl --user stop "$UNIT" || true
    say "hybrid proxy unit $UNIT stopped"
    return 0
  fi
  if [[ ! -f "$PIDFILE" ]]; then say "no pid file at $PIDFILE; nothing to stop"; return 0; fi
  local pid
  pid="$(read_pid)"
  if is_proxy_pid "$pid"; then
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 10); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    if kill -0 "$pid" 2>/dev/null; then kill -KILL "$pid" 2>/dev/null || true; fi
    rm -f "$PIDFILE"
    say "hybrid proxy stopped (pid $pid)"
  else
    rm -f "$PIDFILE"
    say "pid file was stale or belonged to another process (pid ${pid:-none}); removed"
  fi
}

status() {
  local pid state
  if unit_installed; then
    local active
    active="$(systemctl --user is-active "$UNIT" 2>/dev/null || true)"
    echo "hybrid proxy: unit $UNIT is $active"
    if answering; then health; echo; fi
    [[ "$active" == active ]] && return 0
    return 1
  fi
  pid="$(read_pid)"
  if is_proxy_pid "$pid"; then state="running (pid $pid)"
  elif answering && healthy; then state="running (pid unknown; family routing on $BASE_URL)"
  elif answering; then state="conflict (not family routing on $BASE_URL; restart or stop the old process)"
  else state="not running"
  fi
  echo "hybrid proxy: $state"
  if answering; then health; echo; fi
  [[ "$state" == "not running" || "$state" == conflict* ]] && return 1
  return 0
}

case "$ACTION" in
  up) up ;;
  down) down ;;
  status) status ;;
  *) echo "usage: hybrid-proxy.sh up|down|status [--quiet]" >&2; exit 2 ;;
esac
