"""SessionStart hook (matcher "compact"): nudge after repeated or rapid compactions.

Two signals, both counted per session:

- Count: each compaction loses detail and later turns re-read a large context. From
  the Nth compaction (env ``HANDOFF_NUDGE_AFTER``, default 3) the model is told to
  write a handoff and continue in a fresh session.
- Rapid: if the previous compaction was less than ``HANDOFF_NUDGE_RAPID_MIN`` minutes
  ago (default 20; 0 disables), main is probably pulling large tool output (files,
  logs, test output, sweeps) into its own context. From the 2nd compaction on the
  model is told to send big reads to Explore or an executor.

Input (stdin JSON): ``session_id``, ``hook_event_name``, ``source``. Only
``source == "compact"`` is counted; other sources exit silently.

State: ``<HANDOFF_NUDGE_STATE_DIR or ~/.claude/hooks/state/handoff-nudge>/<safe sid>.json``
holding ``{"compactions": N, "last_ts": float}``. The previous ``last_ts`` is read
before it is overwritten, to decide the rapid signal. State files older than 14 days
are pruned opportunistically.

Output: a ``hookSpecificOutput.additionalContext`` message when the count threshold is
reached or the rapid signal fires with count >= 2. Otherwise nothing is printed.
Bad or empty env values fall back to the defaults.

Stop mode (``hook_event_name == "Stop"``): once the count reaches ``HANDOFF_BLOCK_AFTER``
(default 4) the stop is blocked with a reason asking for a handoff. It fires once per
compaction count: the state file records ``blocked_at`` = the count it blocked at, so a
repeat Stop at the same count is silent and the next compaction (count + 1) blocks again.
Subagent payloads (``agent_id`` or ``agent_type``) and ``stop_hook_active`` are skipped.

Kill switch: ``CLAUDE_HANDOFF_NUDGE=0``. Fails open: any error or bad JSON exits 0
silently.
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _hooklib  # noqa: E402

DEFAULT_STATE_DIR = os.path.expanduser("~/.claude/hooks/state/handoff-nudge")
DEFAULT_AFTER = 3
DEFAULT_RAPID_MIN = 20
DEFAULT_BLOCK_AFTER = 4
STATE_TTL_SECONDS = 14 * 24 * 3600


def _blocked_at(path):
    """The compaction count the Stop hook last blocked at, or None."""
    data = _hooklib.load_json(path, None)
    v = data.get("blocked_at") if isinstance(data, dict) else None
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    return None


def _load_state(path):
    """Return ``(count, last_ts)``; ``last_ts`` is a float or None. Fails safe to (0, None)."""
    data = _hooklib.load_json(path, None)
    if isinstance(data, dict) and isinstance(data.get("compactions"), int):
        last = data.get("last_ts")
        last_ts = None
        if isinstance(last, (int, float)) and not isinstance(last, bool):
            last_ts = float(last)
        return data["compactions"], last_ts
    return 0, None


def _stop(payload, state_dir, sid):
    """Stop mode: block once per compaction count at or above HANDOFF_BLOCK_AFTER."""
    if payload.get("agent_id") or payload.get("agent_type"):
        return
    if payload.get("stop_hook_active") is True:
        return
    state_path = os.path.join(state_dir, _hooklib.safe_sid(sid) + ".json")
    count, last_ts = _load_state(state_path)
    if count < 1 or count < _hooklib.env_number("HANDOFF_BLOCK_AFTER", DEFAULT_BLOCK_AFTER) \
            or _blocked_at(state_path) == count:
        return
    _hooklib.atomic_write_text(
        state_path, json.dumps({"compactions": count, "last_ts": last_ts, "blocked_at": count}))
    reason = (f"This session has compacted {count} times. Write a handoff now (current state, "
              "branch/worktree, PR, next step) to the repo's .claude/plan/ dir or "
              "$CLAUDE_JOB_DIR/tmp, then tell the user to continue in a fresh session.")
    _hooklib.emit_json({"decision": "block", "reason": reason})


def main():
    if _hooklib.env_switch_off("CLAUDE_HANDOFF_NUDGE"):
        return
    payload = _hooklib.read_payload()
    if payload is None:
        return
    sid = payload.get("session_id")
    if not isinstance(sid, str) or not sid:
        return
    state_dir = _hooklib.env_value("HANDOFF_NUDGE_STATE_DIR", DEFAULT_STATE_DIR)
    if payload.get("hook_event_name") == "Stop":
        _stop(payload, state_dir, sid)
        return
    if payload.get("source") != "compact":
        return

    os.makedirs(state_dir, exist_ok=True)
    _hooklib.prune_json(state_dir, STATE_TTL_SECONDS)

    state_path = os.path.join(state_dir, _hooklib.safe_sid(sid) + ".json")
    prev_count, last_ts = _load_state(state_path)
    count = prev_count + 1
    now = time.time()
    rapid_min = _hooklib.env_number("HANDOFF_NUDGE_RAPID_MIN", DEFAULT_RAPID_MIN, float)
    rapid = last_ts is not None and rapid_min > 0 and (now - last_ts) < rapid_min * 60

    _hooklib.atomic_write_text(state_path, json.dumps({"compactions": count, "last_ts": now}))

    threshold = _hooklib.env_number("HANDOFF_NUDGE_AFTER", DEFAULT_AFTER)
    if not (count >= threshold or (rapid and count >= 2)):
        return

    parts = [f"This session has been compacted {count} times."]
    if rapid:
        minutes = max(1, int((now - last_ts) // 60))
        parts.append(
            f"The last compaction was {minutes} min ago: main is likely pulling large tool "
            "output (files, logs, test output, sweeps) into its own context. Dispatch big "
            "reads to Explore or an executor and keep only the findings here."
        )
    if count >= threshold:
        parts.append(
            "Each compaction loses detail and later turns re-read a large context. At the "
            "next natural break, write a handoff (state, branch/PR, next steps) to memory or "
            "a HANDOFF file and suggest the user continue in a fresh session."
        )
    text = " ".join(parts)
    out = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
    _hooklib.emit_json(out)


if __name__ == "__main__":
    _hooklib.run_fail_open(main)
    sys.exit(0)
