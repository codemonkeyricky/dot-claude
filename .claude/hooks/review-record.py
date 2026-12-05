#!/usr/bin/env python3
"""Review record: remember the PR review verdict a reviewer subagent prints.

SubagentStop hook. Only a subagent whose agent_type is "reviewer" is acted on, and only its
review runs: a diagnose run (is_diagnose_run: the first brief line is MODE: diagnose, or the
task-gate state holds a diagnose task for its agent_id, or the final text has a
DIAGNOSIS-VERDICT line and no REVIEW-VERDICT line) belongs to diagnose-record.py and is
ignored here. Every other payload is ignored.

The reviewer's final text is payload["last_assistant_message"] when that is a non-empty
string. Otherwise it is read from the JSONL at payload["agent_transcript_path"]: the last
entry with type "assistant" whose message.content has at least one {"type": "text"} block,
its text blocks joined with "\\n". A plain string message.content counts as its text.

The LAST line of that text (re.MULTILINE) matching either of these decides, whichever
kind appears last:
  ^REVIEW-VERDICT:\\s+(APPROVE|CHANGES)\\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\\d+)@([0-9a-fA-F]{40})\\s*$
  ^REVIEW-VERDICT:\\s+ABSTAIN\\b

  APPROVE / CHANGES  one JSON line is written to the PR reviews log:
                     {"ts": "<UTC %Y-%m-%dT%H:%M:%SZ>", "repo": "<owner/repo, lowercased>",
                      "pr": <int>, "sha": "<40 hex, lowercased>", "verdict": "APPROVE"|"CHANGES",
                      "agent_type": ..., "agent_id": ..., "session_id": ...}
                     One reviewer run is keyed by (agent_id, session_id, repo, pr, sha). A later
                     firing for the same run replaces that run's line (atomic rewrite, under the
                     <PR_REVIEWS>.lock file lock) only while the run's line is APPROVE. A replaced
                     APPROVE keeps its position when a CHANGES for the same head comes after it, so
                     it never moves past that CHANGES. A CHANGES line is never replaced: each CHANGES is a
                     review round that ready-gate counts toward the 3-round cap, and a resumed
                     reviewer can print a second CHANGES on the same head, which must still count.
                     Payloads with no agent_id are appended as before. Nothing is written to stdout.
  ABSTAIN            nothing is recorded and nothing is written to stdout.
  no verdict line    unless stop_hook_active is True, one JSON object is printed:
                     {"decision": "block", "reason": "..."}
                     so the reviewer ends its report with a verdict line. With
                     stop_hook_active True nothing is printed (no loop).

Diagnostics: every run appends one JSON line to the hook log: ts, hook_event_name,
agent_type, keys (sorted top-level key names of the payload, never values) and outcome:
  ignored    not a reviewer
  diagnose   a diagnose run: nothing recorded here, diagnose-record.py enforces it
  recorded   APPROVE or CHANGES written to the PR reviews log
  blocked    block decision printed
  abstain    ABSTAIN verdict, nothing recorded
  none       nothing done: no verdict with stop_hook_active, or a failure

Fails open: unparseable stdin or any exception gives exit 0 and no stdout. The exit code
is always 0.

Env overrides (tests): REVIEW_RECORD_LOG (hook log, default
~/.claude/hooks/review-record.log) and PR_REVIEWS_LOG (PR reviews log, default
~/.claude/hooks/state/pr-reviews.jsonl).
"""
import json, os, re, sys, time, uuid

# Locking backend is chosen at runtime: fcntl on POSIX, msvcrt on Windows. Neither import is
# allowed to fail the script, because only one of them exists on any given platform.
try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

# Longest a record waits for the PR reviews lock (<PR_REVIEWS>.lock). On timeout the record is
# appended as a plain line without a rewrite, so no line is ever lost to a rewrite race.
LOCK_TIMEOUT_SECONDS = 4.0

HOME = os.path.expanduser("~")
REVIEWER_TYPE = "reviewer"
LOG = (os.environ.get("REVIEW_RECORD_LOG")
       or os.path.join(HOME, ".claude", "hooks", "review-record.log"))
PR_REVIEWS = (os.environ.get("PR_REVIEWS_LOG")
              or os.path.join(HOME, ".claude", "hooks", "state", "pr-reviews.jsonl"))
TASK_GATE_STATE = (os.environ.get("TASK_GATE_STATE_DIR")
                   or os.path.join(HOME, ".claude", "hooks", "state", "task-gate"))
# The naming intro agent-names.py puts before a brief; skipped when reading the brief's first line.
NAMING_INTRO_RE = re.compile(r"\AYou are [^\n]*the engineer assigned to this task[^\n]*\n\n")
MODE_DIAGNOSE_RE = re.compile(r"MODE:\s*diagnose\b")
DIAGNOSE_VERDICT_RE = re.compile(r"^\s*DIAGNOSIS-VERDICT:", re.MULTILINE)
ANY_REVIEW_VERDICT_RE = re.compile(r"^\s*REVIEW-VERDICT:", re.MULTILINE)
VERDICT_RE = re.compile(
    r"^REVIEW-VERDICT:\s+(APPROVE|CHANGES)\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)@([0-9a-fA-F]{40})\s*$",
    re.MULTILINE)
ABSTAIN_RE = re.compile(r"^REVIEW-VERDICT:\s+ABSTAIN\b", re.MULTILINE)
BLOCK_REASON = ("End your report with the verdict line as its last line: REVIEW-VERDICT: "
                "APPROVE|CHANGES owner/repo#N@<40-char head sha>, or REVIEW-VERDICT: ABSTAIN "
                "<reason> if you could not review.")


def now_utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def short(v):
    return None if v is None else str(v)[:100]


def is_reviewer(agent_type):
    return agent_type == REVIEWER_TYPE


def user_text(entry):
    """The text of a user transcript entry ('' when it has none)."""
    msg = entry.get("message") if isinstance(entry, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content
                         if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def first_prompt(p):
    """Text of the first user entry in the agent transcript, or ''."""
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


def is_diagnose_prompt(text):
    """True when the brief's first line is MODE: diagnose (the naming intro is skipped)."""
    body = NAMING_INTRO_RE.sub("", text, count=1).lstrip()
    return MODE_DIAGNOSE_RE.match(body.split("\n", 1)[0].strip()) is not None


def task_gate_diagnose(p):
    """True when the task-gate state has a task whose agent_id is this run's and whose metadata.diagnoses is set."""
    agent_id = p.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        return False
    sid = p.get("session_id")
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", sid if isinstance(sid, str) else "") or "unknown"
    try:
        with open(os.path.join(TASK_GATE_STATE, safe + ".json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    for k, e in data.items():
        if k.startswith("_") or not isinstance(e, dict):
            continue
        md = e.get("metadata")
        if e.get("agent_id") == agent_id and isinstance(md, dict) and md.get("diagnoses"):
            return True
    return False


def is_diagnose_run(p, text):
    """True for a diagnosis run of a reviewer: by the task-gate diagnose task, by the first brief
    line MODE: diagnose, or by a DIAGNOSIS-VERDICT line in the final text with no REVIEW-VERDICT line."""
    if task_gate_diagnose(p) or is_diagnose_prompt(first_prompt(p)):
        return True
    return bool(DIAGNOSE_VERDICT_RE.search(text)) and not ANY_REVIEW_VERDICT_RE.search(text)


def text_of_entry(entry):
    """The text of an assistant transcript entry, or None when it has no text."""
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


def final_text(p):
    """last_assistant_message, else the last assistant text in the transcript, else ''."""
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


def find_verdict(text):
    """(kind, match) for the last verdict line: kind is APPROVE, CHANGES or ABSTAIN. None if none."""
    best = None
    for m in VERDICT_RE.finditer(text):
        best = (m.start(), m.group(1), m)
    for m in ABSTAIN_RE.finditer(text):
        if best is None or m.start() > best[0]:
            best = (m.start(), "ABSTAIN", m)
    if best is None:
        return None
    return best[1], best[2]


def run_key(rec):
    """(agent_id, session_id, repo, pr, sha) for one reviewer run on one head, or None when
    the record has no agent_id. Works on a record read back from the log too."""
    agent_id = rec.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        return None
    return (agent_id, rec.get("session_id"), rec.get("repo"), rec.get("pr"), rec.get("sha"))


def parse_line(line):
    """The JSON object on one log line, or {} when the line is not one."""
    try:
        o = json.loads(line)
    except ValueError:
        return {}
    return o if isinstance(o, dict) else {}


def acquire(fh):
    """True when the exclusive lock on the open lock file fh is held, False when it could not be
    taken within LOCK_TIMEOUT_SECONDS or no locking backend exists. Polled, so the deadline applies."""
    if fcntl is None and msvcrt is None:
        return False
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    while True:
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                # msvcrt locks the byte at the current position, so pin it to 0.
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)


def is_changes_for_head(o, head):
    """True when the log record o is a CHANGES verdict on head, a (repo, pr, sha) tuple."""
    return o.get("verdict") == "CHANGES" and (o.get("repo"), o.get("pr"), o.get("sha")) == head


def append_line(line):
    with open(PR_REVIEWS, "a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")


def rewrite_lines(lines):
    """Atomic whole-file rewrite through a tmp name unique to this process and call."""
    tmp = "%s.%d-%s.tmp" % (PR_REVIEWS, os.getpid(), uuid.uuid4().hex[:8])
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, PR_REVIEWS)


def write_locked(rec, line):
    """Append or same-run-replace one record. Caller holds the PR reviews lock."""
    key = run_key(rec)
    lines = []
    if os.path.exists(PR_REVIEWS):
        with open(PR_REVIEWS, encoding="utf-8", errors="replace") as f:
            lines = [x for x in f.read().split("\n") if x]
    pos = [i for i, x in enumerate(lines) if key is not None and run_key(parse_line(x)) == key]
    if not pos or any(parse_line(lines[i]).get("verdict") == "CHANGES" for i in pos):
        # New run, or a run that already printed CHANGES: every CHANGES round counts, so append.
        append_line(line)
        return
    # Same run fired again and its lines are APPROVE: replace them. Any CHANGES line of the run
    # is kept (it is never among pos here), so every CHANGES round still counts.
    head = (rec["repo"], rec["pr"], rec["sha"])
    later_changes = any(is_changes_for_head(parse_line(x), head) for x in lines[pos[0] + 1:])
    ps = set(pos)
    if later_changes:
        # A CHANGES on this head came after the APPROVE: keep the replacement in the APPROVE's
        # position, so the latest verdict is still the CHANGES, not an APPROVE moved past it.
        out = []
        for i, x in enumerate(lines):
            if i == pos[0]:
                out.append(line)
            elif i not in ps:
                out.append(x)
    else:
        out = [x for i, x in enumerate(lines) if i not in ps] + [line]
    rewrite_lines(out)


def record_verdict(p, verdict, m, agent_type):
    rec = {"ts": now_utc(), "repo": m.group(2).lower(), "pr": int(m.group(3)),
           "sha": m.group(4).lower(), "verdict": verdict, "agent_type": agent_type,
           "agent_id": p.get("agent_id"), "session_id": p.get("session_id")}
    os.makedirs(os.path.dirname(os.path.abspath(PR_REVIEWS)), exist_ok=True)
    line = json.dumps(rec, ensure_ascii=False)
    # The read-modify-write and the plain append both run under the lock, so concurrent records
    # cannot interleave with a rewrite. On timeout the record is appended without a rewrite.
    with open(PR_REVIEWS + ".lock", "a+", encoding="utf-8") as lk:
        if not acquire(lk):
            append_line(line)
            return
        write_locked(rec, line)


def handle(p):
    """(outcome, stdout object or None) for one payload."""
    agent_type = p.get("agent_type")
    agent_type = agent_type if isinstance(agent_type, str) else ""
    if not is_reviewer(agent_type):
        return "ignored", None
    text = final_text(p)
    if is_diagnose_run(p, text):
        return "diagnose", None
    found = find_verdict(text)
    if found is None:
        if p.get("stop_hook_active") is True:
            return "none", None
        return "blocked", {"decision": "block", "reason": BLOCK_REASON}
    kind, m = found
    if kind == "ABSTAIN":
        return "abstain", None
    record_verdict(p, kind, m, agent_type)
    return "recorded", None


def log_run(p, outcome):
    """Append one diagnostic line. Never raises."""
    try:
        d = p if isinstance(p, dict) else {}
        rec = {"ts": now_utc(), "hook_event_name": short(d.get("hook_event_name")),
               "agent_type": short(d.get("agent_type")), "keys": sorted(d), "outcome": outcome}
        os.makedirs(os.path.dirname(os.path.abspath(LOG)), exist_ok=True)
        with open(LOG, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def read_payload():
    try:
        p = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
    except Exception:
        return None
    return p if isinstance(p, dict) else None


def main():
    p = read_payload()
    outcome, out = "none", None
    if p is not None:
        try:
            outcome, out = handle(p)
        except Exception:
            outcome, out = "none", None
    log_run(p, outcome)
    if out is not None:
        print(json.dumps(out))


if __name__ == "__main__":
    main()
