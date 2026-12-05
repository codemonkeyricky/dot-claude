#!/usr/bin/env python3
"""Diagnose record: enforce the output format of a diagnoser subagent and log its spec.

SubagentStop hook. Only a subagent whose agent_type is exactly "designer" and whose run is a
diagnose run is acted on; every other payload is ignored (exit 0, no output). That covers
reviewer runs (review-record.py owns them) and designer design runs (not diagnoses, so not
recorded here either). A diagnose run is one where the first brief line is MODE: diagnose,
or the task-gate state holds a diagnose task (metadata.diagnoses) for the run's agent_id, or
the final text has a DIAGNOSIS-VERDICT line and no REVIEW-VERDICT line.

The diagnoser's final text is payload["last_assistant_message"] when that is a non-empty
string. Otherwise it is read from the JSONL at payload["agent_transcript_path"]: the last
entry with type "assistant" whose message.content has at least one {"type": "text"} block,
its text blocks joined with "\\n". A plain string message.content counts as its text.

The text must satisfy every rule:
  headings   each of "## Root cause", "## Fix spec", "## Checks" is on a line of its own
  verdict    the last non-empty line is exactly DIAGNOSIS-VERDICT: SPEC or
             DIAGNOSIS-VERDICT: NEEDS-USER
  length     at most 8000 characters
  code       no fenced code block (``` ... ```) longer than 20 lines

  all rules pass   one JSON line is appended to the diagnoses log:
                   {"kind": "diagnosis-spec", "ts": "<UTC %Y-%m-%dT%H:%M:%SZ>",
                    "session_id": ..., "agent_id": ..., "agent_type": ...,
                    "verdict": "SPEC"|"NEEDS-USER", "chars": <int>}
                   Nothing is written to stdout.
  any rule fails   unless stop_hook_active is True, one JSON object is printed:
                   {"decision": "block", "reason": "..."}
                   whose reason lists every failed rule and restates the required format,
                   so the diagnoser rewrites its report. With stop_hook_active True
                   nothing is printed: the stop is allowed (no loop).

Diagnostics: every run appends one JSON line to the hook log: ts, hook_event_name,
agent_type, keys (sorted top-level key names of the payload, never values) and outcome:
  ignored    not a designer diagnose run (another agent type, a reviewer run, or a designer
             design run)
  recorded  every rule passed; the spec line was written to the diagnoses log
  blocked    block decision printed
  allowed    a rule failed but stop_hook_active is True, so the stop is let through
             (the failed rule names are logged under "failed")
  none       nothing done: a failure with stop_hook_active, or an error

Fails open: unparseable stdin or any exception gives exit 0 and no stdout. The exit code
is always 0.

Env overrides (tests): DIAGNOSE_RECORD_LOG (hook log, default
~/.claude/hooks/diagnose-record.log) and DIAGNOSES_LOG (diagnoses log, default
~/.claude/hooks/state/diagnoses.jsonl).

Shared helpers (payload, transcript, diagnose check, diagnostics log) live in _hooklib.py
next to this file.
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _hooklib  # noqa: E402

HOME = os.path.expanduser("~")
DESIGNER_TYPE = _hooklib.DESIGNER_TYPE
LOG = _hooklib.env_value("DIAGNOSE_RECORD_LOG", os.path.join(HOME, ".claude", "hooks", "diagnose-record.log"))
DIAGNOSES = _hooklib.env_value("DIAGNOSES_LOG", os.path.join(HOME, ".claude", "hooks", "state", "diagnoses.jsonl"))
TASK_GATE_STATE = _hooklib.env_value("TASK_GATE_STATE_DIR",
                                     os.path.join(HOME, ".claude", "hooks", "state", "task-gate"))
HEADINGS = ("## Root cause", "## Fix spec", "## Checks")
VERDICTS = ("DIAGNOSIS-VERDICT: SPEC", "DIAGNOSIS-VERDICT: NEEDS-USER")
MAX_CHARS = 8000
MAX_CODE_LINES = 20
FORMAT_TEXT = ("Required format: the headings '## Root cause', '## Fix spec' and '## Checks', each "
               "on its own line; total length at most 8000 characters; no fenced code block longer "
               "than 20 lines; and the last line exactly 'DIAGNOSIS-VERDICT: SPEC' or "
               "'DIAGNOSIS-VERDICT: NEEDS-USER'.")


def longest_code_block(lines):
    """Length in lines of the longest fenced code block (body lines only; unclosed counts to the end)."""
    longest = 0
    in_fence = False
    count = 0
    for line in lines:
        s = line.strip()
        if not in_fence:
            if s.startswith("```"):
                in_fence, count = True, 0
        elif s == "```":
            longest = max(longest, count)
            in_fence = False
        else:
            count += 1
    if in_fence:
        longest = max(longest, count)
    return longest


def check_rules(text):
    """List of failed rule descriptions. Empty when every rule passes."""
    failed = []
    lines = text.splitlines()
    stripped = [ln.strip() for ln in lines]
    for heading in HEADINGS:
        if heading not in stripped:
            failed.append("missing heading line '%s'" % heading)
    nonempty = [ln for ln in stripped if ln]
    if not nonempty or nonempty[-1] not in VERDICTS:
        last = nonempty[-1] if nonempty else ""
        failed.append("last non-empty line must be exactly 'DIAGNOSIS-VERDICT: SPEC' or "
                      "'DIAGNOSIS-VERDICT: NEEDS-USER' (got '%s')" % last[:100])
    if len(text) > MAX_CHARS:
        failed.append("text is %d characters, over the %d limit" % (len(text), MAX_CHARS))
    longest = longest_code_block(lines)
    if longest > MAX_CODE_LINES:
        failed.append("a fenced code block is %d lines, over the %d-line limit"
                      % (longest, MAX_CODE_LINES))
    return failed


def verdict_of(text):
    nonempty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return nonempty[-1].split(":", 1)[1].strip()


def record_spec(p, verdict, chars):
    rec = {"kind": "diagnosis-spec", "ts": _hooklib.now_utc(), "session_id": p.get("session_id"),
           "agent_id": p.get("agent_id"), "agent_type": p.get("agent_type"),
           "verdict": verdict, "chars": chars}
    _hooklib.append_jsonl(DIAGNOSES, [rec])


def block_reason(failed):
    return ("Your diagnosis report breaks the format. Failed rules: " + "; ".join(failed)
            + ". " + FORMAT_TEXT)


def handle(p):
    """(outcome, extra, stdout object or None) for one payload."""
    agent_type = p.get("agent_type")
    agent_type = agent_type if isinstance(agent_type, str) else ""
    if agent_type != DESIGNER_TYPE:
        return "ignored", None, None
    text = _hooklib.final_text(p)
    if not _hooklib.is_diagnose_run(p, text, TASK_GATE_STATE):
        return "ignored", None, None
    failed = check_rules(text)
    if failed:
        if p.get("stop_hook_active") is True:
            return "allowed", failed, None
        return "blocked", failed, {"decision": "block", "reason": block_reason(failed)}
    record_spec(p, verdict_of(text), len(text))
    return "recorded", None, None


def main():
    p = _hooklib.read_payload()
    outcome, extra, out = "none", None, None
    if p is not None:
        try:
            outcome, extra, out = handle(p)
        except Exception:
            outcome, extra, out = "none", None, None
    _hooklib.log_run(LOG, p, outcome, extra)
    if out is not None:
        _hooklib.emit_json(out)


if __name__ == "__main__":
    main()
