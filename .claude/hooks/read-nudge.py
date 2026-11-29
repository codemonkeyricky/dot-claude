"""PreToolUse hook (Read, Grep, Glob, Bash, Agent, Task): nudge main to delegate reading.

Counts consecutive read calls made by the main session. A read is a call to Read, Grep,
Glob or Bash. An Agent or Task call (a subagent dispatch) resets the streak. Every third
read in a row (3, 6, 9, ...) adds an ``additionalContext`` reminder to send the rest of the
investigation to Explore or an executor and keep only its findings in main.

The hook never blocks: it never prints a ``permissionDecision``, so every call proceeds.
Subagent payloads (``agent_id`` or ``agent_type``) are skipped entirely, and they do not
touch the state.

Input (stdin JSON): ``session_id``, ``hook_event_name``, ``tool_name``. Any other tool
leaves the streak unchanged and prints nothing.

State: ``<READ_NUDGE_STATE_DIR or ~/.claude/hooks/state/read-nudge>/<safe sid>.json``
holding ``{"streak": n}``. It is written atomically (tmp file, then ``os.replace``).

Kill switch: ``CLAUDE_READ_NUDGE=0``. Fails open: any error or bad JSON exits 0 silently.
"""

import json
import os
import re
import sys

DEFAULT_STATE_DIR = os.path.expanduser("~/.claude/hooks/state/read-nudge")
READ_TOOLS = {"Read", "Grep", "Glob", "Bash"}
DISPATCH_TOOLS = {"Agent", "Task"}
NUDGE_EVERY = 3


def _safe_sid(sid):
    return re.sub(r"[^A-Za-z0-9_-]", "_", sid)


def _load_streak(path):
    """Return the stored streak, or 0 when the file is missing or malformed."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        v = data.get("streak") if isinstance(data, dict) else None
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    except Exception:
        pass
    return 0


def _save_streak(state_dir, path, streak):
    os.makedirs(state_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"streak": streak}, fh)
    os.replace(tmp, path)


def main():
    if os.environ.get("CLAUDE_READ_NUDGE") == "0":
        return
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
    if not isinstance(payload, dict):
        return
    if payload.get("agent_id") or payload.get("agent_type"):
        return
    sid = payload.get("session_id")
    if not isinstance(sid, str) or not sid:
        return
    tool = payload.get("tool_name")
    if tool not in READ_TOOLS and tool not in DISPATCH_TOOLS:
        return

    state_dir = os.environ.get("READ_NUDGE_STATE_DIR") or DEFAULT_STATE_DIR
    state_path = os.path.join(state_dir, _safe_sid(sid) + ".json")

    if tool in DISPATCH_TOOLS:
        _save_streak(state_dir, state_path, 0)
        return

    streak = _load_streak(state_path) + 1
    _save_streak(state_dir, state_path, streak)
    if streak < NUDGE_EVERY or streak % NUDGE_EVERY != 0:
        return
    msg = (f"Read-nudge: {streak} reads in a row in the main session. Send the rest of this "
           "investigation to Explore (model: \"haiku\") or an executor brief, and keep only its "
           "findings here.")
    out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": msg}}
    sys.stdout.write(json.dumps(out) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
