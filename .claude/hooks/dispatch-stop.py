#!/usr/bin/env python3
"""Dispatch stop: keep the main session from ending its turn while executor slots sit idle.

Stop hook. It reads the per-session task-gate state (written by task-gate.py; read only here) and
blocks the stop with a reason naming the ready tasks when the executor pool has free slots.

State: <STATE_DIR>/<safe session id>.json, where STATE_DIR is TASK_GATE_STATE_DIR or
~/.claude/hooks/state/task-gate. Keys starting with "_" are bookkeeping; every other key is a task
id mapping to {status, owner, subject, blockedBy, metadata, dispatch_pending_at?, dispatched_at?,
finished_at?, created_at?, ready_at?}. A missing or unreadable state file means nothing to do.

Block counter: <STATE_DIR>/<safe session id>.stop.json, written only by this hook (never the state
file): {"ready": [ids], "last": <latest task start or null>, "repeats": n, "unclosed": [ids]}. It counts
the blocks in a row for the same ready set and unclosed set with no dispatch in between; a changed ready
set, a changed unclosed set or a newer dispatch start resets it. A counter file without the "unclosed"
key (written before it existed) counts as an empty list.

Definitions:
  open blocker  an id in blockedBy whose entry exists in state and status != completed
  held          metadata.hold is a non-empty string (the task is parked on purpose)
  ready         status pending, owner falsy, no open blocker, metadata.dispatch is not False,
                not adhoc, not held
  start(e)      the later of dispatched_at and dispatch_pending_at among those set; None if neither
  finished(e)   finished_at set and finished_at >= start(e)
  unclosed      status in_progress, finished(e), not held, metadata.dispatch is not False, and no other
                task whose status is not completed has metadata.diagnoses equal to this id (compared as
                strings). Any owner: the agent has finished and nothing will report again, so the model
                must close the task, re-dispatch it or hold it.
  running(e)    status in_progress, owner "executor", start(e) set, not finished(e), and
                now - start(e) < window, where window is 120 when dispatch_pending_at is set and
                (dispatched_at unset or dispatch_pending_at > dispatched_at), else running_stale_sec
                (reviewer- and designer-owned tasks never count: they do not use an executor slot)
  R             number of running tasks
  P             pool size
  K             min(P, R + len(ready)) - R, floor 0 (never more than P - R)

Config: CLAUDE_HARNESS_CONFIG or ~/.claude/hooks/harness.local.json (missing or malformed means
defaults). Parsed exactly as task-gate.py parses it:
  pool_size          integer above zero (bool and float are not accepted); env TASK_GATE_POOL_SIZE,
                     else this key, else 8
  running_stale_sec  finite number above zero (bool not accepted); env TASK_GATE_RUNNING_STALE_SEC,
                     else this key, else 3600
  stop_max_repeats   integer above zero (bool and float not accepted); else 3. The number of blocks
                     allowed in a row for the same ready set.
A value that does not convert or is not usable is skipped and the next source applies.

Behaviour (Stop event): prints {"decision": "block", "reason": ...} and exits 0 when K > 0 or there are
unclosed tasks, and the block counter allows another block. The reason names the unclosed tasks, the
ready tasks, or both (one reason text). Silent (no output, exit 0) when: stdin is unparseable; any
exception; the payload has an agent_id (subagent); CLAUDE_DISPATCH_STOP=0, CLAUDE_REQUIRE_TASK=0 or
CLAUDE_MAIN_WRITE=1; env CLAUDE_LOCAL is non-empty; an exempt_env match in the harness config; nothing
to report (K == 0 and no unclosed task).
Hybrid mode (env LOCAL_DISPATCH non-empty, CLAUDE_LOCAL unset) turns off only the ready rule: K is taken
as 0 and the ready set is empty. Unclosed tasks still block there, since their agents have finished.
stop_hook_active does not silence the hook. The same ready and unclosed sets are blocked at most
stop_max_repeats times in a row; the next stop passes and logs an "ignored" line. The count resets when
the ready set or the unclosed set changes, or a task is dispatched after the last block. If the counter
file cannot be read or written, a stop with stop_hook_active true passes (the old once-only rule) and a
stop without it blocks.
Each block appends one line to DISPATCH_STOP_LOG (default ~/.claude/hooks/dispatch-stop.log), and so
does each ignored stop. A line carries "unclosed": [ids] when there are unclosed tasks.

Hooks run with python -I, so the helpers here are copies of task-gate.py's, not imports.
"""
import datetime
import json
import math
import os
import re
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _hooklib  # noqa: E402

HOME = os.path.expanduser("~")
STATE_DIR = (os.environ.get("TASK_GATE_STATE_DIR")
             or os.path.join(HOME, ".claude", "hooks", "state", "task-gate"))
LOG = (os.environ.get("DISPATCH_STOP_LOG")
       or os.path.join(HOME, ".claude", "hooks", "dispatch-stop.log"))
HARNESS_CONFIG = (os.environ.get("CLAUDE_HARNESS_CONFIG")
                  or os.path.join(HOME, ".claude", "hooks", "harness.local.json"))
DEFAULT_POOL = 8
DEFAULT_STALE = 3600.0
DEFAULT_STOP_MAX = 3
SUBJECT_MAX = 80


def load_config():
    """Harness config dict; {} when missing, unreadable or not an object."""
    return _hooklib.read_json_object(HARNESS_CONFIG)


load_exempt_env = _hooklib.load_exempt_env
env_exempt = _hooklib.env_exempt


def safe_id(sid):
    return re.sub(r"[^A-Za-z0-9_-]", "_", sid or "") or "unknown"


def session_path(sid):
    return os.path.join(STATE_DIR, safe_id(sid) + ".json")


def stop_path(sid):
    return os.path.join(STATE_DIR, safe_id(sid) + ".stop.json")


def str_list(v):
    if not isinstance(v, list):
        return []
    return list(dict.fromkeys(str(x) for x in v if x not in (None, "")))


def load_state(sid):
    """Task entries of the session, normalised; {} when the file is missing or unreadable."""
    try:
        with open(session_path(sid), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    tasks = {}
    for k, e in data.items():
        if k.startswith("_") or not isinstance(e, dict):
            continue
        e.setdefault("status", "pending")
        e.setdefault("owner", None)
        e.setdefault("subject", None)
        e["blockedBy"] = str_list(e.get("blockedBy"))
        md = e.get("metadata")
        e["metadata"] = md if isinstance(md, dict) else {}
        tasks[k] = e
    return tasks


# Readiness, running and pool counting live in _hooklib (shared with task-gate.py).
is_num = _hooklib.is_num
start_of = _hooklib.start_of
is_finished = _hooklib.is_finished


def diagnosis_open(state, tid):
    """True when another task whose status is not completed has metadata.diagnoses equal to tid (as strings)."""
    want = str(tid)
    for k, e in state.items():
        if k == tid or e.get("status") == "completed":
            continue
        d = e["metadata"].get("diagnoses")
        if d is not None and str(d) == want:
            return True
    return False


def is_unclosed(state, tid):
    """True for a finished in_progress task (any owner) that is not held, not dispatch false, and has no open
    diagnosis (see diagnosis_open): its agent is done and nothing will report, so the model must close it."""
    e = state[tid]
    return (e.get("status") == "in_progress" and is_finished(e) and not _hooklib.is_held(e)
            and e["metadata"].get("dispatch") is not False and not diagnosis_open(state, tid))


def unclosed_ids(state):
    """Sorted ids (_hooklib.task_key order) of the unclosed tasks."""
    return sorted((k for k in state if is_unclosed(state, k)), key=_hooklib.task_key)


def _as_int(x):
    if isinstance(x, (bool, float)):
        raise ValueError(x)
    return int(x)


def _as_float(x):
    if isinstance(x, bool):
        raise ValueError(x)
    return float(x)


def setting(env_name, key, default, conv, config):
    """First usable value of: env var env_name, config key, default. A value that does not convert,
    or is not a finite number above zero, is skipped (the next source applies). Same as task-gate.py."""
    for raw in (os.environ.get(env_name), config.get(key)):
        if raw in (None, ""):
            continue
        try:
            v = conv(raw)
        except (TypeError, ValueError):
            continue
        if v > 0 and math.isfinite(v):
            return v
    return default


def pool_size(config):
    return int(setting("TASK_GATE_POOL_SIZE", "pool_size", DEFAULT_POOL, _as_int, config))


def stale_sec(config):
    return setting("TASK_GATE_RUNNING_STALE_SEC", "running_stale_sec", DEFAULT_STALE, _as_float, config)


def stop_max(config):
    """stop_max_repeats: a positive integer (bool and float not accepted); else DEFAULT_STOP_MAX."""
    v = config.get("stop_max_repeats")
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        return DEFAULT_STOP_MAX
    return v


def compute(state, pool, stale, now):
    """(K, R, ready ids sorted): the shared pool rule in _hooklib.pool_slots."""
    return _hooklib.pool_slots(state, pool, stale, now)


def last_start(state):
    """Latest start(e) over the tasks, or None: a dispatch after the last block moves it."""
    starts = [s for s in (start_of(e) for e in state.values()) if s is not None]
    return max(starts) if starts else None


def read_counter(sid):
    """(counter dict or None when missing, broken flag). A file that is not a JSON object with a list ready, a
    non-negative integer repeats and, when present, a list unclosed is broken; an unreadable one too. A file
    without unclosed is an old-format counter: its unclosed set is empty."""
    try:
        with open(stop_path(sid), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None, False
    except Exception:
        return None, True
    reps = data.get("repeats") if isinstance(data, dict) else None
    unc = data.get("unclosed", []) if isinstance(data, dict) else None
    ok = (isinstance(data, dict) and isinstance(data.get("ready"), list)
          and isinstance(reps, int) and not isinstance(reps, bool) and reps >= 0 and isinstance(unc, list))
    return (data, False) if ok else (None, True)


def write_counter(sid, ready, last, repeats, unclosed):
    """Atomic write of the block counter. False when it cannot be written; never raises."""
    tmp = None
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".stop-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"ready": ready, "last": last, "repeats": repeats, "unclosed": unclosed}, f)
        os.replace(tmp, stop_path(sid))
        return True
    except Exception:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


def reason_text(state, k, running, pool, ready, repeats, limit):
    items = "; ".join("#%s %s" % (tid, (state[tid].get("subject") or "")[:SUBJECT_MAX])
                      for tid in ready[:k])
    return ("Executor pool has %d free slot(s) (%d/%d running) and ready tasks are waiting: %s. "
            "Dispatch them now in ONE message, one Agent call per ready task, "
            "subagent_type \"executor\" (\"reviewer\" for review tasks, \"designer\" for design or diagnose tasks), "
            "description naming · #<id>. "
            "To park a ready task, set metadata.hold: \"<reason>\" (TaskUpdate metadata {\"hold\": \"<reason>\"}); "
            "that is the only way to park one. If a task is not agent work, TaskUpdate it with metadata "
            "{\"dispatch\": false}. (block %d of %d for this ready set)"
            % (k, running, pool, items, repeats, limit))


def unclosed_text(state, ids):
    """The unclosed part of a reason (no counter): each task with its owner, what to do, and why."""
    items = "; ".join("#%s %s (owner %s)" % (tid, (state[tid].get("subject") or "")[:SUBJECT_MAX],
                                            state[tid].get("owner") or "none")
                      for tid in ids)
    return ("Unclosed task(s) still in_progress after their agent finished: %s. Each agent has finished, so "
            "nothing is running for them and no further notification will come. Check the result (a task "
            "notification or the agent output; it may have arrived while you were busy), then TaskUpdate the "
            "task to completed, or re-dispatch it, or, if it is deliberately waiting (on the user, or on a "
            "follow-up you sent the agent), set metadata.hold: \"<reason>\" (TaskUpdate metadata "
            "{\"hold\": \"<reason>\"})." % items)


def block_reason(state, k, running, pool, ready, repeats, limit, unclosed):
    """The one reason text for a block: the unclosed part, the ready part, or both (unclosed first). The
    ready-only text is reason_text, unchanged."""
    if not unclosed:
        return reason_text(state, k, running, pool, ready, repeats, limit)
    body = unclosed_text(state, unclosed)
    if k > 0:
        return body + " " + reason_text(state, k, running, pool, ready, repeats, limit)
    return body + " (block %d of %d for this unclosed set)." % (repeats, limit)


def ready_wait_map(state, ready, now):
    """{task id: seconds since ready_at} for the ready tasks whose ready_at is known; {} when none."""
    out = {}
    for tid in ready:
        ra = state[tid].get("ready_at")
        if is_num(ra) and now >= ra:
            out[tid] = round(now - ra, 3)
    return out


def log_stop(sid, k, running, pool, ready, repeats, ignored=None, waits=None, unclosed=None):
    """One line to DISPATCH_STOP_LOG: a block, or an ignored stop when ignored holds the reason. Never raises."""
    rec = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(), "session_id": sid,
           "k": k, "running": running, "pool": pool, "ready": ready[:k], "repeats": repeats}
    if ignored:
        rec["ignored"] = ignored
    if waits:
        rec["ready_wait_sec"] = waits
    if unclosed:
        rec["unclosed"] = unclosed
    try:
        os.makedirs(os.path.dirname(LOG) or ".", exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def main():
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception:
        return
    if not isinstance(payload, dict):
        return
    if payload.get("agent_id"):
        return
    if (os.environ.get("CLAUDE_DISPATCH_STOP") == "0" or os.environ.get("CLAUDE_REQUIRE_TASK") == "0"
            or os.environ.get("CLAUDE_MAIN_WRITE") == "1"):
        return
    if os.environ.get("CLAUDE_LOCAL"):
        return
    # Hybrid mode (LOCAL_DISPATCH, CLAUDE_LOCAL unset) runs one executor at a time: the ready rule is off.
    hybrid = bool(os.environ.get("LOCAL_DISPATCH"))
    config = load_config()
    if env_exempt(config):
        return
    sid = payload.get("session_id")
    sid = sid if isinstance(sid, str) else ""
    state = load_state(sid)
    if not state:
        return
    pool = pool_size(config)
    stale = stale_sec(config)
    now = time.time()
    k, running, ready = compute(state, pool, stale, now)
    if hybrid:
        k, ready = 0, []
    unclosed = unclosed_ids(state)
    if k <= 0 and not unclosed:
        return
    active = payload.get("stop_hook_active") is True
    limit = stop_max(config)
    last = last_start(state)
    cnt, broken = read_counter(sid)
    if broken:
        if active:  # old rule when the counter is unusable: a continued stop passes
            log_stop(sid, k, running, pool, ready, 0, ignored="counter unreadable", unclosed=unclosed)
            return
        reps = 0
    else:
        same = (cnt is not None and cnt["ready"] == ready and cnt.get("last") == last
                and cnt.get("unclosed", []) == unclosed)
        reps = cnt["repeats"] if same else 0
    if reps >= limit:
        log_stop(sid, k, running, pool, ready, reps, ignored="repeat limit %d reached" % limit,
                 unclosed=unclosed)
        return
    if not write_counter(sid, ready, last, reps + 1, unclosed) and active:
        log_stop(sid, k, running, pool, ready, reps, ignored="counter unwritable", unclosed=unclosed)
        return
    log_stop(sid, k, running, pool, ready, reps + 1, waits=ready_wait_map(state, ready[:k], now),
             unclosed=unclosed)
    print(json.dumps({"decision": "block",
                      "reason": block_reason(state, k, running, pool, ready, reps + 1, limit, unclosed)}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
