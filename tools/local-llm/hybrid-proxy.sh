#!/usr/bin/env bash
# Start, stop or inspect a profile of hybrid-proxy.py.
# Usage: hybrid-proxy.sh up|down|status [--quiet] [--profile gpt]
set -euo pipefail

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
# shellcheck source=config.sh
source "$DIR/config.sh"
PY="$DIR/hybrid-proxy.py"
ACTION="${1:-}"
PROFILE="ollama"
QUIET=0
shift || true
while (($#)); do
  case "$1" in
    --quiet) QUIET=1 ;;
    --profile)
      shift
      (($#)) || { echo "--profile requires a value" >&2; exit 2; }
      PROFILE="$1"
      ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done
case "$PROFILE" in
  ollama)
    PORT="$HYBRID_PORT"
    BASE_URL="$HYBRID_URL"
    PIDFILE="$LOCAL_LLM_STATE_DIR/hybrid-proxy.pid"
    LOG="$LOCAL_LLM_STATE_DIR/hybrid-proxy.log"
    UNIT="${HYBRID_UNIT-hybrid-proxy}"
    ;;
  gpt)
    PORT="${GPT_ROUTER_PORT:-18766}"
    GPT_PORT="${GPT_PROXY_PORT:-18765}"
    [[ "$PORT" =~ ^[1-9][0-9]{0,4}$ ]] && (( PORT <= 65535 )) || { echo "GPT_ROUTER_PORT must be an integer from 1 to 65535" >&2; exit 2; }
    [[ "$GPT_PORT" =~ ^[1-9][0-9]{0,4}$ ]] && (( GPT_PORT <= 65535 )) || { echo "GPT_PROXY_PORT must be an integer from 1 to 65535" >&2; exit 2; }
    (( PORT != GPT_PORT )) || { echo "GPT_ROUTER_PORT and GPT_PROXY_PORT must differ" >&2; exit 2; }
    BASE_URL="http://127.0.0.1:$PORT"
    PIDFILE="$LOCAL_LLM_STATE_DIR/hybrid-proxy-gpt.pid"
    LOG="$LOCAL_LLM_STATE_DIR/hybrid-proxy-gpt.log"
    UNIT=""
    ;;
  *) echo "profile must be ollama or gpt" >&2; exit 2 ;;
esac
say() { if [[ $QUIET -eq 0 ]]; then echo "$@"; fi; }

unit_installed() {
  [[ -n "$UNIT" && -f "$HOME/.config/systemd/user/$UNIT.service" ]] && command -v systemctl >/dev/null 2>&1
}
health() { curl -sf -m 2 "$BASE_URL/_hybrid/health"; }
answering() { health >/dev/null 2>&1; }
healthy() {
  local body
  body="$(health 2>/dev/null | tr -d ' \n')" || return 1
  if [[ "$PROFILE" == gpt ]]; then
    [[ "$body" == *'"ok":true'* && "$body" == *'"profile":"gpt"'* && "$body" == *"\"gpt_proxy_port\":$GPT_PORT,"* ]]
  else
    [[ "$body" == *'"ok":true'* && "$body" == *"\"local_model\":\"$LOCAL_LLM_MODEL\""* ]]
  fi
}

is_proxy_pid() {
  [[ "$1" =~ ^[0-9]+$ ]] || return 1
  local -a argv=()
  mapfile -d '' -t argv <"/proc/$1/cmdline" 2>/dev/null || return 1
  [[ ${#argv[@]} -eq 3 && "${argv[0]##*/}" == python3* && "${argv[1]}" == "-I" && "${argv[2]}" == "$PY" ]] || return 1
  if [[ "$PROFILE" == gpt ]]; then
    tr '\0' '\n' <"/proc/$1/environ" 2>/dev/null | grep -Fxq 'HYBRID_PROFILE=gpt'
  else
    local env_profile
    env_profile="$(tr '\0' '\n' <"/proc/$1/environ" 2>/dev/null | grep '^HYBRID_PROFILE=' | head -n1 || true)"
    [[ -z "$env_profile" || "$env_profile" == HYBRID_PROFILE=ollama ]]
  fi
}
read_pid() {
  if [[ -f "$PIDFILE" ]]; then cat "$PIDFILE" 2>/dev/null || true; fi
  return 0
}

up() {
  if answering; then
    if healthy; then say "$PROFILE proxy already answering on $BASE_URL"; return 0; fi
    echo "something on $BASE_URL answers but does not match profile $PROFILE configuration. Stop it or choose another port." >&2
    exit 1
  fi
  if unit_installed; then
    if ! systemctl --user start "$UNIT"; then echo "systemctl --user start $UNIT failed" >&2; exit 1; fi
    for _ in $(seq 1 20); do
      if healthy; then say "hybrid proxy up on $BASE_URL (systemd unit $UNIT)"; return 0; fi
      sleep 0.5
    done
    echo "unit $UNIT started but $BASE_URL did not report local_model $LOCAL_LLM_MODEL within 10 s. Log tail ($LOG):" >&2
    tail -n 30 "$LOG" >&2 || true
    exit 1
  fi
  [[ -f "$PY" ]] || { echo "missing $PY" >&2; exit 1; }
  local pid
  if [[ "$PROFILE" == gpt ]]; then
    HYBRID_PROFILE=gpt GPT_ROUTER_PORT="$PORT" GPT_PROXY_PORT="$GPT_PORT" setsid nohup python3 -I "$PY" >>"$LOG" 2>&1 </dev/null &
  else
    HYBRID_PROFILE=ollama setsid nohup python3 -I "$PY" >>"$LOG" 2>&1 </dev/null &
  fi
  pid=$!
  echo "$pid" >"$PIDFILE"
  for _ in $(seq 1 20); do
    if healthy; then say "$PROFILE proxy up on $BASE_URL (pid $pid)"; return 0; fi
    if ! kill -0 "$pid" 2>/dev/null; then break; fi
    sleep 0.5
  done
  echo "$PROFILE proxy did not report its expected health on $BASE_URL within 10 s. Log tail ($LOG):" >&2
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
    say "$PROFILE proxy stopped (pid $pid)"
  else
    rm -f "$PIDFILE"
    say "pid file was stale or belonged to another profile (pid ${pid:-none}); removed"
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
  elif answering && healthy; then state="running (pid unknown; matching health on $BASE_URL)"
  elif answering; then state="conflict (unexpected health on $BASE_URL)"
  else state="not running"
  fi
  echo "$PROFILE proxy: $state"
  if answering; then health; echo; fi
  [[ "$state" == "not running" || "$state" == conflict* ]] && return 1
  return 0
}

case "$ACTION" in
  up) up ;;
  down) down ;;
  status) status ;;
  *) echo "usage: hybrid-proxy.sh up|down|status [--quiet] [--profile gpt]" >&2; exit 2 ;;
esac
