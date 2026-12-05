#!/usr/bin/env python3
"""PreToolUse hook on Agent: give each dispatched subagent a team-member name.

Every dispatch gets a name from POOL, handed out round-robin per session (start offset
derived from the session id, counter kept under a file lock so parallel dispatches get
distinct names). The generic types are "executor", "reviewer" (review runs) and "designer"
(design and diagnose runs); any other subagent_type is named the same way.

Rewrites the Agent input via updatedInput:
  description -> "<Name> · <description>"   (what the UI shows)
  prompt      -> one-line intro + original prompt (subagent signs its report: a reviewer or
                 designer with its full name, anything else with its first name)
  effort      -> "high" for a reviewer or designer / "medium" for an executor, when the dispatch gives no
                 effort (absent, null or empty), and only while that pool actually runs on the
                 local model (local_active). An explicit effort is left as-is; so is the input
                 off-local or on a pool not routed local.
Skips inputs already carrying a name. Fails open. Disable naming: CLAUDE_AGENT_NAMES=0.
Disable the local-effort override: CLAUDE_LOCAL_EFFORT=0.
"""
import hashlib, json, os, sys, time

# Locking backend is chosen at runtime: fcntl on POSIX, msvcrt on Windows. Neither import
# is allowed to fail the script, because only one of them exists on any given platform.
try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

# Longest a dispatch waits for the counter lock. On timeout the lock raises, main() catches
# it and returns without output, so the Agent call proceeds unnamed instead of hanging.
# Kept below the hook's 10 s timeout so the wait can never run into the timeout kill.
LOCK_TIMEOUT_SECONDS = 8.0

HOME = os.path.expanduser("~")
AGENT_TOOLS = {"Agent", "Task"}
NAMES = [
    "Priya Sharma", "Arjun Iyer", "Ananya Reddy", "Rohan Mehta", "Kavya Nair",
    "Vikram Singh", "Sneha Patil", "Aditya Rao", "Meera Krishnan", "Rahul Gupta",
    "Divya Menon", "Karthik Subramanian", "Pooja Desai", "Siddharth Joshi",
    "Lakshmi Venkatesan", "Amit Banerjee", "Neha Kulkarni", "Suresh Pillai",
    "Ishita Chatterjee", "Manish Agarwal", "Deepika Hegde", "Harpreet Kaur",
    "Gaurav Saxena", "Anjali Bhatt", "Nikhil Shetty", "Shreya Ghosh",
    "Farhan Qureshi", "Joseph Mathew", "Tanvi Deshpande", "Varun Malhotra",
]
POOL = list(NAMES)
EXECUTOR_TYPE = "executor"
REVIEWER_TYPE = "reviewer"
DESIGNER_TYPE = "designer"
SEP = " · "


def state_dir():
    return os.environ.get("CLAUDE_AGENT_NAMES_STATE") or os.path.join(HOME, ".claude", "hooks", "state", "agent-names")


def _lock(fh):
    """Exclusive lock on the open counter file, waiting at most LOCK_TIMEOUT_SECONDS.

    flock on POSIX (polled with LOCK_NB so the deadline applies), msvcrt.locking on Windows.
    Raises OSError when the lock is still held at the deadline. The lock is released when the
    file is closed.
    """
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    if fcntl is not None:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    # msvcrt locks the byte at the current position, so pin it to 0 and poll for the lock.
    fh.seek(0)
    while True:
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def next_name(session_id):
    sid = session_id if session_id and "/" not in session_id and not session_id.startswith(".") else "nosession"
    d = state_dir()
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, sid + ".count"), "a+") as f:
        _lock(f)
        f.seek(0)
        raw = f.read().strip()
        n = int(raw) if raw.isdigit() else 0
        f.seek(0); f.truncate(); f.write(str(n + 1)); f.flush()
    offset = int(hashlib.sha1(sid.encode()).hexdigest(), 16) % len(POOL)
    return POOL[(offset + n) % len(POOL)]


def local_active():
    """(reviewer_local, executor_local): whether each pool runs on the local model.
    The reviewer flag also covers the designer pool (both are Opus).

    Mirrors local-mode.py: CLAUDE_LOCAL=1 (claude-local) and LOCAL_DISPATCH=all (claude-local-all)
    route every request, main and subagents, to the local model, so both pools are local.
    LOCAL_DISPATCH=1 or subagents routes only the Haiku executors local; the Opus reviewer still
    goes to Anthropic, so only the executor flag is set. Off-local is (False, False).
    """
    if os.environ.get("CLAUDE_LOCAL", "").strip() == "1":
        return True, True
    mode = os.environ.get("LOCAL_DISPATCH", "").strip().lower()
    if mode in ("1", "subagents"):
        return False, True
    if mode == "all":
        return True, True
    return False, False


def main():
    if os.environ.get("CLAUDE_AGENT_NAMES") == "0":
        return
    try:
        p = json.load(sys.stdin)
        tool = p.get("tool_name", "")
        ti = p.get("tool_input")
    except Exception:
        return
    if tool not in AGENT_TOOLS or not isinstance(ti, dict):
        return
    desc = str(ti.get("description") or "")
    if any(desc.startswith(n + SEP) for n in NAMES):
        return  # already named
    sub = ti.get("subagent_type")
    try:
        name = next_name(p.get("session_id"))
    except Exception:
        return
    # A reviewer or designer signs with its full name ("Priya Sharma here:"); anything else with
    # its first name ("Priya here:").
    sign = name if sub in (REVIEWER_TYPE, DESIGNER_TYPE) else name.split()[0]
    new = dict(ti)
    new["description"] = name + SEP + desc if desc else name
    new["prompt"] = ("You are %s, the engineer assigned to this task. Start your final report with \"%s here:\".\n\n"
                     % (name, sign)) + str(ti.get("prompt") or "")
    if os.environ.get("CLAUDE_LOCAL_EFFORT") != "0" and sub is not None and not ti.get("effort"):
        reviewer_local, executor_local = local_active()
        if sub in (REVIEWER_TYPE, DESIGNER_TYPE) and reviewer_local:
            new["effort"] = "high"
        elif sub == EXECUTOR_TYPE and executor_local:
            new["effort"] = "medium"
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow",
        "permissionDecisionReason": "assigned to " + name,
        "updatedInput": new}}))


if __name__ == "__main__":
    main()
