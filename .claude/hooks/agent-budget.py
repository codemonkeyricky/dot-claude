#!/usr/bin/env python3
"""Agent budget: caps how many tool calls one subagent makes, so a runaway executor stops itself.

PreToolUse, matcher "*". Only subagent payloads (agent_id present) are counted; the main
session (no agent_id) is ignored. Each subagent call increments its count in
<state dir>/<session_id>.json, a dict keyed by agent_id:
  {"<agent_id>": {"agent_type": str, "count": int, "first_ts": float, "last_ts": float,
                  "last_tool": str, "warned": bool}}
Each call reads this file back, so keep its shape stable.

Limits per agent_type (soft and hard), resolved in this order, later layers winning:
  1. built-in: 150/200; reviewer (review runs) 80/110; designer (design and diagnose runs) 80/110
  2. harness config key agent_budget (CLAUDE_HARNESS_CONFIG, default
     ~/.claude/hooks/harness.local.json): {"default": {"soft": N, "hard": M},
     "types": {"<glob>": {"soft": N, "hard": M}}}. The first matching glob in "types" wins,
     else "default" if present. A missing or invalid key keeps the value from layer 1.
  3. env AGENT_BUDGET_SOFT / AGENT_BUDGET_HARD, which override everything.

Decisions, with count = this call included:
  count > hard                    deny: "Tool-call budget exhausted (HARD calls)..."
  count >= soft and not warned    deny this call once: wrap-up message, warned=True;
                                  calls after that are allowed until hard
  otherwise                       allow, no output
The soft test is ">= soft" rather than "== soft" so a limit lowered mid-run still warns once.

Denials print {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
"permissionDecisionReason": ...}} on stdout with exit 0, and append one line to AGENT_BUDGET_LOG
(default ~/.claude/hooks/agent-budget.log).

Kill switch: CLAUDE_AGENT_BUDGET=0 does nothing at all. Any exception exits 0 silently (fail open).
State writes are load-modify-save under <session>.lock: O_EXCL create, retry every 50 ms up to
3 s, a lock older than 10 s is stale and removed. If the lock cannot be taken the write proceeds
unlocked (fail open, as task-gate does). State files untouched for 14 days are swept.
AGENT_BUDGET_STATE_DIR overrides the state dir (tests).
"""
import fnmatch, os, sys, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _hooklib  # noqa: E402

HOME = os.path.expanduser("~")
MAX_AGE = 14 * 86400
LOCK_WAIT = 3.0
LOCK_STALE = 10.0
LOCK_RETRY = 0.05
BUILTIN_DEFAULT = (150, 200)
BUILTIN_REVIEWER = (80, 110)
REVIEWER_TYPE = "reviewer"
DESIGNER_TYPE = "designer"
STATE_DIR = (os.environ.get("AGENT_BUDGET_STATE_DIR")
             or os.path.join(HOME, ".claude", "hooks", "state", "agent-budget"))
LOG = (os.environ.get("AGENT_BUDGET_LOG")
       or os.path.join(HOME, ".claude", "hooks", "agent-budget.log"))
HARNESS_CONFIG = (os.environ.get("CLAUDE_HARNESS_CONFIG")
                  or os.path.join(HOME, ".claude", "hooks", "harness.local.json"))


# ---- limits --------------------------------------------------------------

def as_limit(v):
    """Positive int from a config or env value, else None."""
    if isinstance(v, bool):
        return None
    try:
        n = int(v.strip()) if isinstance(v, str) else int(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


def load_budget_cfg():
    """The agent_budget dict from HARNESS_CONFIG. Never raises: anything unreadable gives {}."""
    data = _hooklib.read_json_object(HARNESS_CONFIG)
    raw = data.get("agent_budget")
    return raw if isinstance(raw, dict) else {}


def pick(block, base):
    """(soft, hard) from a config block; a missing or invalid key keeps the base value."""
    soft, hard = base
    if isinstance(block, dict):
        soft = as_limit(block.get("soft")) or soft
        hard = as_limit(block.get("hard")) or hard
    return soft, hard


def limits(agent_type):
    """(soft, hard) for an agent type, through the three layers described in the docstring."""
    base = BUILTIN_REVIEWER if agent_type in (REVIEWER_TYPE, DESIGNER_TYPE) else BUILTIN_DEFAULT
    cfg = load_budget_cfg()
    types = cfg.get("types") if isinstance(cfg.get("types"), dict) else {}
    block = None
    for glob, b in types.items():
        if fnmatch.fnmatchcase(agent_type, glob):
            block = b
            break
    else:
        block = cfg.get("default")
    soft, hard = pick(block, base)
    soft = as_limit(os.environ.get("AGENT_BUDGET_SOFT")) or soft
    hard = as_limit(os.environ.get("AGENT_BUDGET_HARD")) or hard
    return soft, hard


# ---- state helpers -------------------------------------------------------

def session_path(sid):
    return os.path.join(STATE_DIR, _hooklib.safe_sid(sid, "unknown") + ".json")


def load(sid):
    data = _hooklib.load_json(session_path(sid), None)
    return data if isinstance(data, dict) else {}


def save(sid, state):
    """Atomic write through _hooklib.atomic_write_json (0600 temp file, then os.replace)."""
    _hooklib.atomic_write_json(session_path(sid), state)


def session_lock(sid):
    """Best-effort per-session lock: _hooklib.ExclusiveLockFile on the session .lock file."""
    return _hooklib.ExclusiveLockFile(session_path(sid)[:-len(".json")] + ".lock",
                                      wait=LOCK_WAIT, stale=LOCK_STALE, retry=LOCK_RETRY)


def sweep():
    """Delete state files untouched for MAX_AGE. Opportunistic; never raises."""
    try:
        now = time.time()
        for name in os.listdir(STATE_DIR):
            path = os.path.join(STATE_DIR, name)
            if name.endswith(".json") and now - os.path.getmtime(path) > MAX_AGE:
                os.unlink(path)
    except OSError:
        pass


def num(v, default):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def bump(sid, agent_id, agent_type, tool, soft, hard, now):
    """Increment this agent's count under the lock and save. Returns (decision, count), where
    decision is None, "soft" or "hard"."""
    with session_lock(sid):
        state = load(sid)
        prev = state.get(agent_id) if isinstance(state.get(agent_id), dict) else {}
        count = int(num(prev.get("count"), 0)) + 1
        warned = prev.get("warned") is True
        if count > hard:
            decision = "hard"
        elif count >= soft and not warned:
            decision = "soft"
            warned = True
        else:
            decision = None
        state[agent_id] = {"agent_type": agent_type, "count": count,
                           "first_ts": num(prev.get("first_ts"), now), "last_ts": now,
                           "last_tool": tool, "warned": warned}
        save(sid, state)
    return decision, count


def reason_for(decision, count, hard):
    if decision == "soft":
        return ("Tool-call budget: %d of %d calls used. Wrap up now: commit what works, then send your "
                "final report (what is done, what is not, blockers). Further calls are allowed until %d."
                % (count, hard, hard))
    return ("Tool-call budget exhausted (%d calls). Stop and send your final report now; do not call "
            "more tools." % hard)


def emit_deny(reason, log_line):
    try:
        with open(LOG, "a", encoding="utf-8", errors="replace") as f:
            f.write(log_line + "\n")
    except Exception:
        pass
    _hooklib.emit_json({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason}})


def main():
    try:
        if _hooklib.env_switch_off("CLAUDE_AGENT_BUDGET"):
            return  # kill switch
        p = _hooklib.read_payload()
        if not isinstance(p, dict):
            return
        if p.get("hook_event_name", "PreToolUse") != "PreToolUse":
            return
        agent_id = p.get("agent_id")
        if not agent_id:
            return  # main session: not budgeted
        agent_id = str(agent_id)
        sid = str(p.get("session_id") or "")
        tool = str(p.get("tool_name") or "")
        agent_type = str(p.get("agent_type") or "unknown")
        soft, hard = limits(agent_type)
        decision, count = bump(sid, agent_id, agent_type, tool, soft, hard, time.time())
        sweep()
        if decision is None:
            return
        reason = reason_for(decision, count, hard)
        log_line = "%s DENY %s session=%s agent=%s type=%s count=%d soft=%d hard=%d tool=%s" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), decision, sid[:36], agent_id[:100],
            agent_type[:100], count, soft, hard, tool[:100])
    except Exception:
        return  # fail open
    emit_deny(reason, log_line)


if __name__ == "__main__":
    main()
