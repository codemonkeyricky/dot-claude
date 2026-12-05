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

Shared helpers (payload, transcript, diagnose check, locking, JSON files, diagnostics log)
live in _hooklib.py next to this file.
"""
import json, os, re, sys, uuid

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _hooklib  # noqa: E402
# Re-exported for the tests, which read mod.fcntl to skip the flock case where fcntl is missing.
from _hooklib import fcntl  # noqa: E402,F401

# Longest a record waits for the PR reviews lock (<PR_REVIEWS>.lock). On timeout the record is
# appended as a plain line without a rewrite, so no line is ever lost to a rewrite race.
LOCK_TIMEOUT_SECONDS = 4.0

HOME = os.path.expanduser("~")
REVIEWER_TYPE = "reviewer"
LOG = _hooklib.env_value("REVIEW_RECORD_LOG", os.path.join(HOME, ".claude", "hooks", "review-record.log"))
PR_REVIEWS = _hooklib.env_value("PR_REVIEWS_LOG",
                                os.path.join(HOME, ".claude", "hooks", "state", "pr-reviews.jsonl"))
TASK_GATE_STATE = _hooklib.env_value("TASK_GATE_STATE_DIR",
                                     os.path.join(HOME, ".claude", "hooks", "state", "task-gate"))
VERDICT_RE = re.compile(
    r"^REVIEW-VERDICT:\s+(APPROVE|CHANGES)\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)@([0-9a-fA-F]{40})\s*$",
    re.MULTILINE)
ABSTAIN_RE = re.compile(r"^REVIEW-VERDICT:\s+ABSTAIN\b", re.MULTILINE)
BLOCK_REASON = ("End your report with the verdict line as its last line: REVIEW-VERDICT: "
                "APPROVE|CHANGES owner/repo#N@<40-char head sha>, or REVIEW-VERDICT: ABSTAIN "
                "<reason> if you could not review.")


def is_reviewer(agent_type):
    return agent_type == REVIEWER_TYPE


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


def is_changes_for_head(o, head):
    """True when the log record o is a CHANGES verdict on head, a (repo, pr, sha) tuple."""
    return o.get("verdict") == "CHANGES" and (o.get("repo"), o.get("pr"), o.get("sha")) == head


def rewrite_lines(lines):
    """Atomic whole-file rewrite through a tmp name unique to this process and call."""
    tmp = "%s.%d-%s.tmp" % (PR_REVIEWS, os.getpid(), uuid.uuid4().hex[:8])
    _hooklib.atomic_write_text(PR_REVIEWS, "\n".join(lines) + "\n", tmp)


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
        _hooklib.append_jsonl(PR_REVIEWS, [rec])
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
    rec = {"ts": _hooklib.now_utc(), "repo": m.group(2).lower(), "pr": int(m.group(3)),
           "sha": m.group(4).lower(), "verdict": verdict, "agent_type": agent_type,
           "agent_id": p.get("agent_id"), "session_id": p.get("session_id")}
    os.makedirs(os.path.dirname(os.path.abspath(PR_REVIEWS)), exist_ok=True)
    line = json.dumps(rec, ensure_ascii=False)
    # The read-modify-write and the plain append both run under the lock, so concurrent records
    # cannot interleave with a rewrite. On timeout the record is appended without a rewrite.
    with open(PR_REVIEWS + ".lock", "a+", encoding="utf-8") as lk:
        if not _hooklib.try_lock_exclusive(lk, LOCK_TIMEOUT_SECONDS):
            _hooklib.append_jsonl(PR_REVIEWS, [rec])
            return
        write_locked(rec, line)


def handle(p):
    """(outcome, stdout object or None) for one payload."""
    agent_type = p.get("agent_type")
    agent_type = agent_type if isinstance(agent_type, str) else ""
    if not is_reviewer(agent_type):
        return "ignored", None
    text = _hooklib.final_text(p)
    if _hooklib.is_diagnose_run(p, text, TASK_GATE_STATE):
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


def main():
    p = _hooklib.read_payload()
    outcome, out = "none", None
    if p is not None:
        try:
            outcome, out = handle(p)
        except Exception:
            outcome, out = "none", None
    _hooklib.log_run(LOG, p, outcome)
    if out is not None:
        _hooklib.emit_json(out)


if __name__ == "__main__":
    main()
