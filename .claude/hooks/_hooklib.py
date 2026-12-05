"""Shared helpers for the Claude Code hooks in this directory.

Hooks run as ``python3 -I <path>``, which keeps the script's directory off sys.path, so each hook
puts its own directory on sys.path before importing this module::

    import os, sys
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import _hooklib

Rules: standard library only; no side effects at import (only the imports below); every helper
takes its paths and settings as arguments, so a hook keeps its own module-level constants and env
overrides, and tests can patch them. Where the copies the hooks used to carry differed in behaviour,
the difference is kept as a separate function or a parameter and the docstring says which variant
it is. Nothing is unified silently.
"""

import fnmatch
import json
import os
import re
import sys
import tempfile
import time

# Locking backend is chosen at runtime: fcntl on POSIX, msvcrt on Windows. Neither import may fail
# the importing hook, because only one of them exists on any given platform.
try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

LOCK_POLL_SECONDS = 0.02
DEFAULT_HARNESS_CONFIG = os.path.join("~", ".claude", "hooks", "harness.local.json")
NAMING_INTRO_RE = re.compile(r"\AYou are [^\n]*the engineer assigned to this task[^\n]*\n\n")
MODE_DIAGNOSE_RE = re.compile(r"MODE:\s*diagnose\b")
DIAGNOSE_VERDICT_RE = re.compile(r"^\s*DIAGNOSIS-VERDICT:", re.MULTILINE)
ANY_REVIEW_VERDICT_RE = re.compile(r"^\s*REVIEW-VERDICT:", re.MULTILINE)


# ---- environment and config ----------------------------------------------

def env_value(name, default):
    """The environment variable's value when it is non-empty, else default."""
    return os.environ.get(name) or default


def env_switch_off(name):
    """True when the kill switch variable is exactly "0"."""
    return os.environ.get(name) == "0"


def env_number(name, default, conv=int):
    """conv(value) of the environment variable; default when it is unset, empty or not convertible."""
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return conv(raw)
    except (TypeError, ValueError):
        return default


def harness_config_path(default=None):
    """CLAUDE_HARNESS_CONFIG when set, else default, else ~/.claude/hooks/harness.local.json."""
    return (os.environ.get("CLAUDE_HARNESS_CONFIG")
            or default
            or os.path.expanduser(DEFAULT_HARNESS_CONFIG))


def read_json_object(path):
    """The JSON object in path, or {} when the file is missing, unreadable, not JSON or not an object."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def load_exempt_env(config):
    """{var: [glob, ...]} from config["exempt_env"]. Strict: an entry is skipped whole when its name is
    not a non-empty string, its patterns are not a list, or any pattern is not a string."""
    raw = config.get("exempt_env", {}) if isinstance(config, dict) else {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for var, pats in raw.items():
        if isinstance(var, str) and var and isinstance(pats, list) and all(isinstance(p, str) for p in pats):
            out[var] = pats
    return out


def env_exempt(config):
    """True when an exempt_env variable is non-empty and its value matches one of its globs (strict loader)."""
    for var, pats in load_exempt_env(config).items():
        val = os.environ.get(var, "")
        if val and any(fnmatch.fnmatchcase(val, p) for p in pats):
            return True
    return False


def env_exempt_lenient(config):
    """Variant used by main-dirty-check: a var is skipped only when its name is not a non-empty string or
    its patterns are not a list; non-string patterns are ignored and the string ones still match. This
    differs from env_exempt, which skips the whole entry when any pattern is not a string."""
    raw = config.get("exempt_env", {}) if isinstance(config, dict) else {}
    if not isinstance(raw, dict):
        return False
    for var, pats in raw.items():
        if not (isinstance(var, str) and var and isinstance(pats, list)):
            continue
        val = os.environ.get(var, "")
        if val and any(isinstance(p, str) and fnmatch.fnmatchcase(val, p) for p in pats):
            return True
    return False


# ---- session ids and payloads --------------------------------------------

def safe_sid(sid, fallback=None):
    """sid with every character outside [A-Za-z0-9_-] replaced by "_". A non-string sid counts as empty;
    fallback is returned when the result is empty."""
    text = sid if isinstance(sid, str) else ""
    return re.sub(r"[^A-Za-z0-9_-]", "_", text) or fallback


def read_payload():
    """The hook payload: the JSON object on stdin (UTF-8, a BOM is allowed). None when stdin is not valid
    JSON or the value is not an object."""
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def emit_json(obj):
    """Write one JSON object and a newline to stdout (the hook's decision output)."""
    sys.stdout.write(json.dumps(obj) + "\n")


def run_fail_open(main):
    """Call main(); swallow any exception so the hook still exits 0. The hook calls sys.exit(0) itself."""
    try:
        main()
    except Exception:
        pass


# ---- JSON files ----------------------------------------------------------

def load_json(path, default=None):
    """Parsed JSON from path, or default when the file is missing, unreadable or not valid JSON."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def append_jsonl(path, records):
    """Append each dict in records as one JSON line (UTF-8, LF, non-ASCII kept). Creates the parent
    directory first. Lines are written with the caller's open mode "a": no locking here."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def atomic_write_text(path, text, tmp_path=None):
    """Write text (UTF-8, LF) to tmp_path, default path + ".tmp", then rename it over path. The caller
    creates the directory. The temp file keeps the umask mode, unlike atomic_write_json."""
    tmp = tmp_path or path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def atomic_write_json(path, payload, prefix=".tmp-", ensure_ascii=True):
    """Atomic JSON write: a mkstemp file in path's directory (created if missing), then os.replace. The
    temp file is mode 0600, as the agent-budget, plan-gate and task-gate state files have always been.
    On any error the temp file is removed and the error re-raised."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=prefix, suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=ensure_ascii)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def prune_json(state_dir, max_age_seconds):
    """Delete *.json files in state_dir not modified for more than max_age_seconds. A file that cannot be
    stat'd or removed is skipped, and a missing directory is ignored. Never raises. (agent-budget and
    task-gate sweep differently: they stop at the first error. They keep their own sweep.)"""
    cutoff = time.time() - max_age_seconds
    try:
        for name in os.listdir(state_dir):
            p = os.path.join(state_dir, name)
            try:
                if name.endswith(".json") and os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except Exception:
                pass
    except Exception:
        pass


# ---- locking -------------------------------------------------------------

def lock_exclusive(fh, timeout):
    """Take an exclusive lock on the open file fh, waiting at most timeout seconds. flock on POSIX
    (polled with LOCK_NB so the deadline applies), msvcrt.locking on Windows. Raises OSError when the
    lock is still held at the deadline, or when there is no locking backend. The lock is released by
    unlock_fh or when fh is closed."""
    if fcntl is None and msvcrt is None:
        raise OSError("no file locking backend on this platform")
    deadline = time.monotonic() + timeout
    if fcntl is not None:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(LOCK_POLL_SECONDS)
    # msvcrt locks the byte at the current position, so pin it to 0 first.
    fh.seek(0)
    while True:
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(LOCK_POLL_SECONDS)


def try_lock_exclusive(fh, timeout):
    """lock_exclusive, returning False instead of raising. True when the lock is held."""
    try:
        lock_exclusive(fh, timeout)
    except OSError:
        return False
    return True


def unlock_fh(fh):
    """Release a lock taken by lock_exclusive or try_lock_exclusive."""
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return
    fh.seek(0)
    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


class ExclusiveLockFile:
    """Best-effort lock by O_EXCL create of path, as a context manager that never raises.

    It polls every retry seconds for up to wait seconds. A lock file older than stale seconds is removed
    as stale. If the lock cannot be taken the block still runs, with self.held False. On exit the lock
    file is removed when it was taken. (This is the agent-budget Lock, with the path as an argument.)
    """

    def __init__(self, path, wait=3.0, stale=10.0, retry=0.05):
        self.path = path
        self.wait = wait
        self.stale = stale
        self.retry = retry
        self.held = False

    def __enter__(self):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            deadline = time.time() + self.wait
            while not self.held:
                try:
                    os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                    self.held = True
                except FileExistsError:
                    if time.time() >= deadline:
                        break
                    if not self._stale():
                        time.sleep(self.retry)
        except OSError:
            pass
        return self

    def _stale(self):
        try:
            if time.time() - os.path.getmtime(self.path) > self.stale:
                os.unlink(self.path)
                return True
        except OSError:
            pass
        return False

    def __exit__(self, *exc):
        if self.held:
            try:
                os.unlink(self.path)
            except OSError:
                pass
        return False


# ---- diagnostics log -----------------------------------------------------

def now_utc():
    """Current UTC time as YYYY-MM-DDTHH:MM:SSZ."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def short(v):
    """None for None, else str(v) cut to 100 characters."""
    return None if v is None else str(v)[:100]


def log_run(path, payload, outcome, extra=None):
    """Append one diagnostic line {ts, hook_event_name, agent_type, keys, outcome} to path. keys are the
    payload's top-level key names (never values). extra, when truthy, adds a "failed" key. Never raises."""
    try:
        d = payload if isinstance(payload, dict) else {}
        rec = {"ts": now_utc(), "hook_event_name": short(d.get("hook_event_name")),
               "agent_type": short(d.get("agent_type")), "keys": sorted(d), "outcome": outcome}
        if extra:
            rec["failed"] = extra
        append_jsonl(path, [rec])
    except Exception:
        pass


# ---- transcripts ---------------------------------------------------------

def _join_text_blocks(content):
    return "\n".join(b["text"] for b in content
                     if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))


def text_blocks(entry):
    """Text of a transcript entry's message.content: its text blocks joined with newlines. '' when the
    content is not a list, so a plain-string content is NOT counted (result-capture's rule)."""
    msg = entry.get("message") if isinstance(entry, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    return _join_text_blocks(content) if isinstance(content, list) else ""


def user_text(entry):
    """Text of a user transcript entry: a plain-string content as is, a list content as its text blocks
    joined with newlines, else ''."""
    msg = entry.get("message") if isinstance(entry, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return _join_text_blocks(content)
    return ""


def text_of_entry(entry):
    """Text of an assistant transcript entry, or None when it has none. A plain-string content counts as
    its text, a list counts its text blocks joined with newlines (review-record and diagnose-record rule)."""
    if not isinstance(entry, dict) or entry.get("type") != "assistant":
        return None
    msg = entry.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return content or None
    if isinstance(content, list):
        texts = [b["text"] for b in content
                 if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
        if texts:
            return "\n".join(texts)
    return None


def first_prompt(p):
    """Text of the first user entry in the payload's agent_transcript_path, or '' when there is none,
    the path is missing or unreadable."""
    path = p.get("agent_transcript_path")
    if not isinstance(path, str) or not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("type") == "user":
                    return user_text(entry)
    except OSError:
        return ""
    return ""


def final_text(p):
    """The subagent's final text: payload last_assistant_message when it is a non-empty string, else the
    last assistant text in agent_transcript_path, else ''. An unreadable transcript raises OSError."""
    lam = p.get("last_assistant_message")
    if isinstance(lam, str) and lam:
        return lam
    path = p.get("agent_transcript_path")
    if not isinstance(path, str) or not path:
        return ""
    last = ""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            text = text_of_entry(entry)
            if text is not None:
                last = text
    return last


# ---- diagnose runs ---------------------------------------------------------

def is_diagnose_prompt(text):
    """True when the brief's first line is MODE: diagnose (the naming intro agent-names.py adds is skipped)."""
    body = NAMING_INTRO_RE.sub("", text, count=1).lstrip()
    return MODE_DIAGNOSE_RE.match(body.split("\n", 1)[0].strip()) is not None


def task_gate_diagnose(p, state_dir):
    """True when the task-gate state file for the payload's session (in state_dir) holds a task whose
    agent_id is this run's and whose metadata.diagnoses is set (a designer diagnosis run, any agent type)."""
    agent_id = p.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        return False
    data = load_json(os.path.join(state_dir, safe_sid(p.get("session_id"), "unknown") + ".json"), None)
    if not isinstance(data, dict):
        return False
    for k, e in data.items():
        if k.startswith("_") or not isinstance(e, dict):
            continue
        md = e.get("metadata")
        if e.get("agent_id") == agent_id and isinstance(md, dict) and md.get("diagnoses"):
            return True
    return False


def is_diagnose_run(p, text, state_dir):
    """True for a diagnosis run: the task-gate state holds a diagnose task for this agent_id, or the first
    brief line is MODE: diagnose, or the final text has a DIAGNOSIS-VERDICT line and no REVIEW-VERDICT line.
    The check order is the same as the copies it replaces."""
    if task_gate_diagnose(p, state_dir) or is_diagnose_prompt(first_prompt(p)):
        return True
    return bool(DIAGNOSE_VERDICT_RE.search(text)) and not ANY_REVIEW_VERDICT_RE.search(text)


# ---- task graph and executor pool ----------------------------------------
# Shared by task-gate.py and dispatch-stop.py. The state is the session's task map (task id -> entry
# dict, plus "_"-prefixed bookkeeping keys that are never tasks). Entries are expected normalised (a
# dict "metadata" and a list "blockedBy"); both callers normalise before they call in here.

EXECUTOR_OWNER = "executor"
# Seconds a dispatch may stay pending (dispatch_pending_at newer than dispatched_at) before it stops
# counting as running. task-gate and dispatch-stop both use 120.
PENDING_WINDOW = 120.0
# Read-only helper agent types, exempt from the task gates (they need an explicit haiku model there).
# task-gate.py uses this set as is; plan-gate.py adds "reviewer" and "designer" on top of it.
READ_ONLY_HELPER_TYPES = frozenset({"web-fetch", "claude-code-guide", "Explore", "Plan"})
# The designer agent type: Opus design and diagnosis runs. Its diagnosis runs are the ones marked by a task whose
# metadata has diagnoses (task_gate_diagnose matches on that, whatever the agent type), so it needs no type filter.
DESIGNER_TYPE = "designer"


def is_num(v):
    """True for an int or float that is not a bool."""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def task_key(t):
    """Sort key for task ids: numeric ids first, in numeric order, then any other id as text."""
    return (0, int(t), "") if t.isdigit() else (1, 0, t)


def task_entries(state):
    """(id, entry) pairs of the state's task entries: dict values whose key does not start with "_"."""
    return [(k, v) for k, v in state.items() if isinstance(v, dict) and not k.startswith("_")]


def open_among(state, ids):
    """The ids, in order, whose entry is in state and not completed (the blockers still open)."""
    out = []
    for b in ids:
        e = state.get(b)
        if isinstance(e, dict) and e.get("status") != "completed":
            out.append(b)
    return out


def is_held(e):
    """True when metadata.hold is a non-empty string: the task is parked, so it is not ready."""
    h = (e.get("metadata") or {}).get("hold")
    return isinstance(h, str) and h.strip() != ""


def is_ready(state, tid):
    """True for a pending, unowned task whose blockers are all completed, with metadata.dispatch not
    false, metadata.adhoc not true, and no hold. Ad-hoc tasks are never ready (they are claimed, not
    dispatched from the queue)."""
    e = state[tid]
    meta = e.get("metadata") or {}
    return (e.get("status") == "pending" and not e.get("owner")
            and not open_among(state, e.get("blockedBy") or [])
            and meta.get("dispatch") is not False and meta.get("adhoc") is not True and not is_held(e))


def ready_ids(state):
    """Sorted ids (task_key order) of the ready tasks in state."""
    return sorted((k for k, _ in task_entries(state) if is_ready(state, k)), key=task_key)


def start_of(e):
    """start(e): the later of dispatched_at and dispatch_pending_at among those set; None if neither."""
    vals = [e[k] for k in ("dispatched_at", "dispatch_pending_at") if is_num(e.get(k))]
    return max(vals) if vals else None


def is_finished(e):
    """finished(e): finished_at set and at or after start(e)."""
    s = start_of(e)
    return s is not None and is_num(e.get("finished_at")) and e["finished_at"] >= s


def is_running(e, now, stale, owner=EXECUTOR_OWNER, pending_window=PENDING_WINDOW):
    """True for an in_progress task owned by owner whose start is not finished and is younger than its
    window: pending_window when dispatch_pending_at is set and (dispatched_at unset or dispatch_pending_at
    > dispatched_at), else stale. Both windows are in seconds."""
    if e.get("status") != "in_progress" or e.get("owner") != owner:
        return False
    s = start_of(e)
    if s is None or is_finished(e):
        return False
    d, p = e.get("dispatched_at"), e.get("dispatch_pending_at")
    pending_newer = is_num(p) and (not is_num(d) or p > d)
    return now - s < (pending_window if pending_newer else stale)


def running_ids(state, now, stale, owner=EXECUTOR_OWNER, exclude=None):
    """Sorted ids (task_key order) of the running tasks of owner, leaving out the task exclude."""
    return sorted((k for k, e in task_entries(state)
                   if k != exclude and is_running(e, now, stale, owner)), key=task_key)


def pool_slots(state, pool, stale, now, owner=EXECUTOR_OWNER):
    """(k, running, ready): running is the number of running tasks of owner, ready the sorted ready ids,
    and k the executors to dispatch now: min(pool, running + ready) - running, never negative."""
    ready = ready_ids(state)
    running = len(running_ids(state, now, stale, owner))
    return max(0, min(pool, running + len(ready)) - running), running, ready
