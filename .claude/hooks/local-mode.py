#!/usr/bin/env python3
"""SessionStart hook: tells the model how this session is routed.

- CLAUDE_LOCAL=1 (local mode, started by `claude-hybrid --direct local`) wins: the session works directly, without
  executors. Nothing else is checked.
- CLAUDE_HYBRID="main=<id> plan=<id> exec=<id>" is set by the launcher claude-hybrid for every session it starts.
  The hook reports the slot map. When every id starts with `claude-`, no router is used: only the slot map is
  reported, with no health check and no warning. When any id is not a claude- model, the session goes through the
  router on 127.0.0.1:$HYBRID_PORT (default 4000): the hook checks its /_hybrid/health (2 s timeout, proxy
  environment ignored) and requires routing == "family".
- LOCAL_DISPATCH=subagents (executors run on the local model) or all (plan/review agents and executors run on the
  local model) is reported when the router is healthy. 1 is the alias of subagents. Other values count as off.
  LOCAL_DISPATCH set without CLAUDE_HYBRID warns that the session was not started by claude-hybrid.
- A router that is down, is an old router (routing is not family), or an ANTHROPIC_BASE_URL that does not point at
  it, gives WARNING text in the context and a systemMessage.
- With CLAUDE_LOCAL, CLAUDE_HYBRID and LOCAL_DISPATCH all unset, empty or 0, prints nothing. Always exits 0.
"""
import json
import os
import sys
import urllib.parse
import urllib.request

HEALTH_TIMEOUT = 2
DEFAULT_PORT = "4000"
SLOTS = ("main", "plan", "exec")
DISPATCH_MODES = {"1": "subagents", "subagents": "subagents", "all": "all"}
# The router listens on loopback. Proxy variables such as HTTP_PROXY must not send the health check elsewhere.
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))

LOCAL_TEXT = ("CLAUDE_LOCAL=1: local mode. Work directly in this session. Do not dispatch executors or Agent "
              "subagents for implementation; the executor, task and review rules do not apply.")
HAIKU_TEXT = "Haiku executors run on the local model: dispatch them one at a time."
ALL_TEXT = ("LOCAL_DISPATCH=all: plan/review agents and executors run on the local model with no Anthropic "
            "fallback. Expect slower, weaker output; dispatch executors one at a time.")
NOT_HYBRID_TEXT = ("LOCAL_DISPATCH={raw} but CLAUDE_HYBRID is unset: this session was not started by claude-hybrid, "
                   "so agents are not routed to the local model. Start the session with claude-hybrid.")
BAD_SLOTS_TEXT = ("CLAUDE_HYBRID={raw} is not \"main=<id> plan=<id> exec=<id>\", so the slot map is unknown.")
OLD_ROUTER_TEXT = ("Claude router on :{port} reports routing {routing}, not family: it is an old router. Restart it: "
                   "hybrid-proxy.sh up, or restart the hybrid-proxy unit.")
DOWN_TEXT = ("Claude router on :{port} is down (health check on 127.0.0.1:{port}: {reason}); API calls will fail. "
             "Start it with hybrid-proxy.sh up, or restart the hybrid-proxy unit. To work without the router, unset "
             "CLAUDE_HYBRID and LOCAL_DISPATCH.")


def flag(name):
    return os.environ.get(name, "").strip() == "1"


def hybrid_raw():
    """The CLAUDE_HYBRID value, or "" when it is unset, empty or 0."""
    raw = os.environ.get("CLAUDE_HYBRID", "").strip()
    return "" if raw == "0" else raw


def parse_slots(raw):
    """{slot: id} when raw is "main=<id> plan=<id> exec=<id>" (any order), else None."""
    slots = {}
    for token in raw.split():
        key, sep, value = token.partition("=")
        if not sep or not value or key not in SLOTS or key in slots:
            return None
        slots[key] = value
    return slots if set(slots) == set(SLOTS) else None


def hybrid_port():
    raw = os.environ.get("HYBRID_PORT", "").strip() or DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def base_points_at_router(base, port):
    try:
        parts = urllib.parse.urlsplit(base)
        host, got = parts.hostname, parts.port
    except ValueError:
        return False
    return (parts.scheme == "http" and host in ("127.0.0.1", "localhost")
            and got == port and parts.path in ("", "/"))


def dispatch_mode():
    """The mode ("subagents" or "all") when LOCAL_DISPATCH is on; None when it is off, unset or unknown."""
    return DISPATCH_MODES.get(os.environ.get("LOCAL_DISPATCH", "").strip().lower())


def health(base):
    """(health dict, "") when the router answers ok; (None, reason) otherwise."""
    try:
        with DIRECT.open(base.rstrip("/") + "/_hybrid/health", timeout=HEALTH_TIMEOUT) as resp:
            data = json.loads(resp.read(65536).decode("utf-8", "replace"))
    except (OSError, ValueError) as exc:
        return None, str(getattr(exc, "reason", exc))
    if not isinstance(data, dict) or data.get("ok") is not True:
        return None, "health reply is not {ok: true}"
    return data, ""


def router_findings(port):
    """(warnings, info, healthy) for the router side of the session."""
    if port is None:
        return ["HYBRID_PORT is not a port number (1-65535)."], [], False
    base = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
    if not base:
        return [f"ANTHROPIC_BASE_URL is unset; it should be http://127.0.0.1:{port}."], [], False
    if not base_points_at_router(base, port):
        return [f"ANTHROPIC_BASE_URL does not point at the Claude router on :{port}."], [], False
    data, reason = health(base)
    if data is None:
        return [DOWN_TEXT.format(port=port, reason=reason)], [], False
    routing = str(data.get("routing", "unset"))
    if routing != "family":
        return [OLD_ROUTER_TEXT.format(port=port, routing=routing)], [], False
    ollama = str(data.get("ollama", "unknown"))
    return [], [f"Claude router OK on :{port} (routing family, ollama {ollama})."], True


def emit(context, system_message=None):
    out = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}
    if system_message:
        out["systemMessage"] = system_message
    sys.stdout.write(json.dumps(out))


def warn(text):
    emit(f"WARNING: {text}", f"WARNING: {text}")


def main():
    try:
        sys.stdin.read()  # the SessionStart payload is not needed; any content is tolerated
    except (OSError, ValueError):
        pass
    if flag("CLAUDE_LOCAL"):
        emit(LOCAL_TEXT)
        return
    mode = dispatch_mode()
    raw = hybrid_raw()
    if not raw:
        if mode is not None:
            warn(NOT_HYBRID_TEXT.format(raw=os.environ.get("LOCAL_DISPATCH", "").strip()))
        return
    slots = parse_slots(raw)
    if slots is None:
        warn(BAD_SLOTS_TEXT.format(raw=raw))
        return
    slot_line = "Hybrid slots: " + " ".join(f"{key}={slots[key]}" for key in SLOTS) + "."
    if all(value.startswith("claude-") for value in slots.values()):
        emit(slot_line)
        return
    warnings, info, healthy = router_findings(hybrid_port())
    info = [slot_line] + info
    if healthy and mode is not None:
        info.append(ALL_TEXT if mode == "all" else HAIKU_TEXT)
    if warnings:
        lines = [f"WARNING: {w}" for w in warnings]
        emit("\n".join(lines + info), "\n".join(lines))
    else:
        emit("\n".join(info))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # the hook must never block a session
        sys.stderr.write(f"local-mode hook error: {type(exc).__name__}\n")
    sys.exit(0)
