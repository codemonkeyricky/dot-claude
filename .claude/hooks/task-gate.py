#!/usr/bin/env python3
"""Task gate: the main agent tracks its subagent dispatches as a dependency DAG of tasks.

PostToolUse TaskCreate / TaskUpdate keep a per-session record in
<state dir>/<session_id>.json, one entry per task id:
  status      pending | in_progress | completed   (a deleted task is dropped)
  owner       "executor", "reviewer", "designer" or null: the agent type family that runs the task (see Owners)
  subject     text
  blockedBy   ids this task waits on (addBlockedBy; addBlocks adds the reverse edge)
  metadata    dict from TaskCreate / TaskUpdate; a null value deletes the key
  dispatched  True once an Agent/Task call was allowed for the task
  rounds      [{model, effort, ts}] one per allowed executor dispatch that marked the task
  diagnoses_done  count of allowed diagnoses of the task (hook-owned; read by the diagnosis cap, never from TaskUpdate)
  dispatch_pending_at, dispatched_at, finished_at   optional epoch floats, present only when set (see Pool)
  pending_prompt  sha256 of the prompt of the launch being allowed, present only until its PostToolUse
  agent_id, agent_name  the launch's agentId and name (PostToolUse Agent), present once it has posted
Entries written before these keys existed load with the defaults (blockedBy [],
metadata {}, dispatched False, rounds []). Ids not in state (deleted, or never seen) count
as satisfied blockers. The running state is these time fields on each task
(state file <TASK_GATE_STATE_DIR or ~/.claude/hooks/state/task-gate>/<session_id>.json).

Owners: every executor task has owner "executor", every review task has owner "reviewer" and every design or
diagnosis task has owner "designer", however many tasks share an owner. Ownership is per task id, never per agent type: an Agent call claims
the task its description names ('· #<n>' or 'task #<n>', case-insensitive; the prompt is never read for
the name), and that task alone.

Definitions:
  open blocker  an id in blockedBy whose entry exists in state and is not completed
  ready         pending, no owner, no open blocker, metadata.dispatch is not False
  undispatched  in_progress, owner set, dispatched is not True
  diagnosis     a task whose metadata has the key diagnoses (its value names the failed task)

Gates (PreToolUse, main agent only):
  TaskUpdate    denied when the call's addBlockedBy / addBlocks edges would create a
                cycle (self-edges included; all edges of one call are checked in order);
                when status=in_progress is set on a task with open blockers.
  Agent|Task    from a subagent (agent_id present): always denied, whatever subagent_type or model, and
                whatever the kill switches say. Subagents report back to the main session instead.
                Exception: a designer (agent_type exactly "designer") may dispatch Explore with an explicit
                haiku-family model (designer_explore_ok).
  Agent|Task    (main agent) subagent_type must be "executor", "reviewer", "designer", an EXEMPT_TYPES entry or
                listed in model_gate.allow_types; anything else (general-purpose, fork, claude, a missing
                subagent_type, an unknown name) is denied. Logged as "model-gate=type".
  Agent|Task    reviewer and designer: model is omitted, "opus" or starts with "claude-opus"; effort is omitted or one of
                high, xhigh, max (low and medium are denied, as are other values). This runs before the
                ownership check, so a denied call marks nothing dispatched.
  Ownership     (Agent|Task, main agent) the description must name a task (or '· #new', below). Then:
                - an in_progress task owned by the call's owner, unblocked and not running, is dispatched;
                - a pending ready task with no owner is auto-claimed: status in_progress, owner=the call's
                  owner, dispatched, metadata.auto_claimed=true;
                - a task already running (its launch is pending or posted, and not finished) is denied: a
                  second dispatch for it must wait for its report;
                - any other state is denied with a sentence saying why (e.g. "#7 is blocked by #3").
                A stale auto-claim (auto_claim_pending still set, so its call never posted) is retaken by
                the same owner. On allow, dispatched=True on the task.
  Ad-hoc #new   (Agent|Task, main agent, executor only) a description naming '· #new' or 'task #new' (the same forms
                and case rules as '#<n>'; '#new' is never a number) creates a synthetic task adhoc-<n> (n one more than
                the highest adhoc number in state): subject = the description, status in_progress, owner "executor",
                dispatched=True, metadata {"adhoc": true}, no blockers. The later gates then run as they would for a
                claim (round cap, pool cap, background rule). The call's PostToolUse announces the id. When the
                executor's run ends (SubagentStop matched to the task) its adhoc task is marked completed and a
                completion log line is written. Adhoc tasks are never ready (task-gate and dispatch-stop), cannot be
                blocked or used as a blocker (TaskUpdate edges denied), are not plan entries, and count toward the
                pool while running. An adhoc task whose launch never posted (no dispatched_at once its pending window
                has passed) is dropped by the next executor dispatch. Under CLAUDE_REQUIRE_TASK=0 the ungated path
                creates nothing.
  Model gate    (Agent|Task, main agent) an executor-type call (subagent "executor", or a model_gate.allow_types
                entry) needs its agent file <agents dir>/executor.md with frontmatter model: haiku (agents dir
                ~/.claude/agents, or TASK_GATE_AGENTS_DIR). model omitted, empty, "haiku" or "claude-haiku*" is
                allowed (then the ownership gate runs). Any other model is the escalation ladder: Haiku only unless
                model_gate.sonnet_fallback is true (default false), and then Sonnet is the only non-Haiku model. It needs
                proof for the task the call names: (1) an earlier allowed Haiku round in rounds, and the task is not
                completed; (2) metadata.escalate_reason, a non-empty string; (3) metadata.escalate_class, exactly one of
                scale, verify, debug, coupled; (4) the model is in model_gate.escalate_to (default ["sonnet"]; a name
                also matches "claude-<name>*"; opus is dropped from any local list). Opus is never allowed for executors,
                whatever the class or rounds. A refused call claims and marks nothing, logged as "model-gate=escalation".
                An allowed non-Haiku call clears escalate_reason and escalate_class on that task under the same lock that
                appends the round, so each reason buys one round. Every allowed executor call appends {model, effort, ts}
                to rounds on the task it marks dispatched (model is "haiku" when omitted). Reviewer calls are not recorded.
  Round cap     an executor call (Haiku or not) is refused when its task already has len(rounds) >= model_gate.max_rounds
                (default 3; a non-int or value below 1 is ignored) + metadata.allow_extra_rounds (a non-negative int, else 0).
                The refusal says to stop and ask the user. Reviewer calls and exempt types are not capped.
  Diagnosis     (designer call naming a diagnosis task; a reviewer call naming one is denied with "dispatch designer
                with MODE: diagnose") the diagnosis rules: the diagnosis task names its target in
                metadata.diagnoses, which must exist (not be the diagnosis task itself), have a Haiku round,
                metadata.escalate_reason and a valid escalate_class, and not be completed. Caps from the config key
                diagnose_gate: max_per_task (default 2; the target's hook-owned diagnoses_done must be below it),
                max_per_session (default 4; the session's count of allowed diagnoses, state key _diagnoses) and one
                diagnosis running at once (no other diagnosis task running; the same task is refused too). A cap
                refusal says to stop and ask the user. On allow, under the same lock: the target's escalate_reason and
                escalate_class are cleared, its diagnoses_done (mirrored to metadata.diagnosis_count) and the session
                count go up, and the diagnosis task is marked launched as any other is. Diagnoses do not count toward
                the executor pool. Under CLAUDE_REQUIRE_TASK=0 (ungated mode) a diagnosis is denied: it has no proof to check.
  SendMessage   (PreToolUse, main agent) denied when `to` is the agentId or name of a diagnosis task's run: diagnosis runs
                are one-shot. The kill switches do not lift this.

Pool (executor runs in parallel, up to a cap):
  pool size     env TASK_GATE_POOL_SIZE, else config "pool_size", else 8
  reviewers     env TASK_GATE_REVIEWER_MAX_CONCURRENT, else config "reviewer_max_concurrent", else 3: at most that
                many reviewer-owned tasks (review) running at once
  designers     env TASK_GATE_DESIGNER_MAX_CONCURRENT, else config "designer_max_concurrent", else 3: at most that
                many designer-owned tasks (design and diagnosis) running at once; separate from the reviewer cap
  stale         env TASK_GATE_RUNNING_STALE_SEC, else config "running_stale_sec", else 3600 s.
                A malformed value (not a positive finite number) is skipped; the next source applies.
  require_background  config "require_background" (bool, default true). While on, an executor's Agent call
                is refused when run_in_background is an explicit false (false, 0, "false" or "0") and any task is
                ready (an omitted field counts as background). Env TASK_GATE_REQUIRE_BACKGROUND=0 turns it off, =1 on. It is always off
                when env LOCAL_DISPATCH is non-empty (hybrid mode dispatches one executor at a time).
  dispatch_pending_at  set on the task when its Agent call is allowed (PreToolUse); the call's PostToolUse
                turns it into dispatched_at and removes it
  dispatched_at set on the call's task by its PostToolUse Agent: the launch time (dispatch_pending_at when set,
                else now); finished_at is removed only when it is earlier than the launch (a SubagentStop that came first is kept).
                Also set by a successful SendMessage that resumes the run of an in_progress task (its run clock restarts)
  finished_at   set by SubagentStop on the task its run matched (see Reports) when it has a start and no finish
  start(e)      the later of dispatched_at and dispatch_pending_at among those set; None if neither
  finished(e)   finished_at set and at or after start(e)
  running       in_progress, owner the call's owner, start(e) set, not finished(e), and younger than its window:
                120 s when dispatch_pending_at is set and newer than dispatched_at (or dispatched_at unset),
                else running_stale_sec
  Pool cap      an executor's Agent call (after the ownership logic) is refused when the running executor tasks other
                than its own number at least the pool size ("Executor pool full"), or when the foreground rule above
                applies. A reviewer's call is refused when the running reviewer tasks other than its own number at least
                reviewer_max_concurrent (a designer's when the running designer tasks reach designer_max_concurrent).
                A refused call saves nothing. On allow, the task gets dispatch_pending_at = now.
                CLAUDE_REQUIRE_TASK=0 and CLAUDE_MAIN_WRITE=1 lift the pool caps (as they lift the DAG gates).
  deficit       min(pool, running + ready) - running, never negative

Nudges (PostToolUse, main agent only):
  TaskUpdate status=completed  additionalContext listing the ready tasks, newly
                               unblocked ones first (nothing if none are ready).
  Agent|Task                   additionalContext listing undispatched and ready tasks
                               (nothing if there are none). When this call auto-claimed a
                               task, first a sentence "Auto-claimed task #id for <type> ..."
                               (once, from the marker the PreToolUse claim left).
                               Both nudges end with the pool line "Pool: R/P executors running; N ready; dispatch
                               K now: #a, #b" when K > 0, else "Pool: R/P executors running; N ready."
  SubagentStop (any agent)     the matched task (see Reports) gets finished_at = now. No output; fails open.
  SendMessage (main agent)     the in_progress task whose run `to` names gets dispatched_at = now (the run clock restarts,
                               so it is running until its next SubagentStop); any other match changes nothing.

Reports: at SubagentStop, the run is matched to ONE task. By agent_id: the task whose launch recorded that agentId
(PostToolUse Agent stores it; a background run posts at once). A foreground run's SubagentStop can come before its
PostToolUse, so when no task has the agentId and the run is an executor, reviewer or designer run, the pending launches of its
owner are the candidates: one in_progress task of that owner with a start, not finished, and no agent_id yet is the
match; several are told apart by the run's prompt (the sha256 of the first user message of agent_transcript_path
against the candidate's pending_prompt). When no single match exists, nothing is recorded and a line is logged
(SUBAGENT-STOP-UNMATCHED). An executor's matched task gets last_report from the final REPORT ... END-REPORT block
(parse_report): {fail, failed_checks, scope, step}, where step is the next escalation rung (split; retry at effort high;
or a diagnosis from the second round), or a request for a missing block. The main session's next task-gate PostToolUse
hints once (last_report.hinted); a TaskUpdate completed on a failed task gets a warning. Never denies.

Payload shapes, probed on Claude Code 2.1.319:
  PreToolUse Agent:       tool_input {description, prompt, subagent_type, run_in_background}
  PostToolUse TaskCreate: tool_input {subject, description, metadata?};
                          tool_response {"task": {"id": "1", "subject": ..., "description": ...}}
  PostToolUse TaskUpdate: tool_input {taskId, status?, owner?, subject?, metadata?,
                          addBlockedBy?, addBlocks?};
                          tool_response {success, taskId, updatedFields, statusChange}
  Main agent == payload without `agent_id`; session_id is present on every event.
  PostToolUse context is emitted as {"hookSpecificOutput": {"hookEventName":
  "PostToolUse", "additionalContext": text}} on stdout with exit 0.

Exemptions: CLAUDE_MAIN_WRITE=1, and sessions matched by exempt_env in the machine-local
harness config (same file and rules as main-readonly.py: ~/.claude/hooks/harness.local.json,
or the path in CLAUDE_HARNESS_CONFIG; see README.md, "Local config"). CLAUDE_REQUIRE_TASK=0
is a kill switch for the task/DAG gates (ownership, round cap, escalation proof, pool caps). Under it Agent calls still
pass the type gate and the reviewer rule, and only Haiku executors run (Sonnet and Opus are denied), and diagnoses are denied.
Agent|Task calls whose subagent_type is in EXEMPT_TYPES (read-only helper agents: Explore, Plan, claude-code-guide,
web-fetch; the same set plan-gate.py uses) are allowed without a task, only with an explicit haiku-family model
(omitted or any other model is denied). They all apply to the gates only; recording always runs. Agent|Task from a
subagent (agent_id present) is always denied, except a designer subagent (agent_type exactly "designer") dispatching
Explore with an explicit haiku-family model, which is allowed; other subagent payloads are never gated. Fails open on any exception or
unparseable input.
Denials are logged to ~/.claude/hooks/task-gate.log (Agent denials tagged model-gate=type or
model-gate=escalation when the model gate refused them).

State writes are load-modify-save under <state dir>/<session>.lock: O_EXCL create,
retry every 50 ms up to 3 s, a lock older than 10 s is stale and removed. If the lock
cannot be taken the write proceeds unlocked (fail open).
TASK_GATE_STATE_DIR and TASK_GATE_LOG override the state dir and the log (tests).

Completion log: every real transition to completed (a task not yet in state counts as
one) appends one JSON line to ~/.claude/hooks/state/completed-work.jsonl with kind, ts
(UTC), session_id, cwd, task_id, subject, owner, metadata, agent_id, agent_type and rounds
([{model, effort}] copied from the task's rounds, ts omitted; [] if none). It
sits beside state/task-gate/, not inside it, so sweep() never deletes it and nothing in
this hook trims it; it is the permanent record. TASK_GATE_COMPLETION_LOG overrides the
path (tests). A failed write is ignored and the hook still fails open.

Escalation log: each allowed non-Haiku executor dispatch appends one line to the same file,
{kind "escalation", ts, session_id, task_id, subagent, model, effort, escalate_reason, class}, where
class is the escalate_class the round was bought with.
Diagnosis log: each allowed diagnosis claim appends one line to the same file, {kind "diagnosis", ts, session_id,
task_id (the diagnosis task), target, escalate_reason, class}.

Harness config: the model_gate key of the same local file holds allow_types (extra allowed
subagent types, default []), escalate_to (sonnet-family models an escalation may name, default ["sonnet"]; opus and others are refused)
and max_rounds (executor rounds per task before the cap, default 3). sonnet_fallback (default false) turns
Sonnet escalation on: while it is false, executors are Haiku-only and every non-Haiku model is denied, Opus always.
diagnose_gate holds max_per_task (default 2) and max_per_session (default 4), the diagnosis caps.
reviewer_max_concurrent and designer_max_concurrent (default 3 each) and pool_size (default 8) cap the running reviewer,
designer and executor tasks.
TASK_GATE_AGENTS_DIR overrides the agents dir (tests).
"""
import hashlib, json, math, os, re, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _hooklib  # noqa: E402

HOME = os.path.expanduser("~")
DISPATCH_TOOLS = {"Agent", "Task"}
GATED_TOOLS = DISPATCH_TOOLS | {"TaskUpdate"}
DEFAULT_SUBAGENT = "general-purpose"
EXECUTOR = "executor"
REVIEWER = "reviewer"
DESIGNER = _hooklib.DESIGNER_TYPE
# read-only helper agents, shared with plan-gate.py: exempt from the task gates (they need an explicit haiku model)
EXEMPT_TYPES = set(_hooklib.READ_ONLY_HELPER_TYPES)  # plan-gate.py adds "reviewer" and "designer" on top; task-gate does not
REVIEW_EFFORTS = ("", "high", "xhigh", "max")  # reviewer and designer effort: omitted (None or empty), or high and above
ESCALATE_DEFAULT = ["sonnet"]
OPUS_DENY_TEXT = ("opus is never allowed for executors (Haiku first, Sonnet is the only escalation; "
                  "Opus is for the main session, reviewers and designers)")
SUBAGENT_DENY = ("Subagents may not dispatch agents (prevents unreviewed Opus/Sonnet spend); "
                 "report back to the main session instead. Exception: a designer may dispatch Explore with an explicit model: haiku.")
ESCALATE_CLASSES = ("scale", "verify", "debug", "coupled")
MAX_ROUNDS_DEFAULT = 3
AGENT_NAME = re.compile(r"[A-Za-z0-9_-]+")
MAX_AGE = 14 * 86400
LOCK_WAIT = 3.0
LOCK_STALE = 10.0
LOCK_RETRY = 0.05
STATE_DIR = (os.environ.get("TASK_GATE_STATE_DIR")
             or os.path.join(HOME, ".claude", "hooks", "state", "task-gate"))
LOG = (os.environ.get("TASK_GATE_LOG")
       or os.path.join(HOME, ".claude", "hooks", "task-gate.log"))
COMPLETION_LOG = (os.environ.get("TASK_GATE_COMPLETION_LOG")
                  or os.path.join(HOME, ".claude", "hooks", "state", "completed-work.jsonl"))
HARNESS_CONFIG = (os.environ.get("CLAUDE_HARNESS_CONFIG")
                  or os.path.join(HOME, ".claude", "hooks", "harness.local.json"))

DEFAULT_POOL = 8
DEFAULT_REVIEWER_MAX = 3
DEFAULT_DESIGNER_MAX = 3
DEFAULT_STALE = 3600.0
PENDING_WINDOW = _hooklib.PENDING_WINDOW
TIME_FIELDS = ("dispatch_pending_at", "dispatched_at", "finished_at", "created_at", "ready_at")


def owner_of(subagent):
    """The owner a call's task carries: "reviewer" for reviewer calls, "designer" for designer calls, "executor"
    for every other gated type."""
    if subagent == REVIEWER:
        return REVIEWER
    if subagent == DESIGNER:
        return DESIGNER
    return EXECUTOR


def load_config():
    """The harness config as a dict. Never raises: a missing, unreadable or non-object file yields {}."""
    return _hooklib.read_json_object(HARNESS_CONFIG)


def _as_int(x):
    if isinstance(x, (bool, float)):
        raise ValueError(x)
    return int(x)


def _as_float(x):
    if isinstance(x, bool):
        raise ValueError(x)
    return float(x)


def setting(env_name, key, default, conv):
    """First usable value of: env var env_name, config key, default. A value that does not convert,
    or is not a finite number above zero, is skipped (the next source applies)."""
    for raw in (os.environ.get(env_name), load_config().get(key)):
        if raw in (None, ""):
            continue
        try:
            v = conv(raw)
        except (TypeError, ValueError):
            continue
        if v > 0 and math.isfinite(v):
            return v
    return default


def pool_size():
    return int(setting("TASK_GATE_POOL_SIZE", "pool_size", DEFAULT_POOL, _as_int))


def reviewer_max():
    return int(setting("TASK_GATE_REVIEWER_MAX_CONCURRENT", "reviewer_max_concurrent", DEFAULT_REVIEWER_MAX, _as_int))


def designer_max():
    return int(setting("TASK_GATE_DESIGNER_MAX_CONCURRENT", "designer_max_concurrent", DEFAULT_DESIGNER_MAX, _as_int))


def stale_sec():
    return setting("TASK_GATE_RUNNING_STALE_SEC", "running_stale_sec", DEFAULT_STALE, _as_float)


def run_in_background_explicit_false(v):
    """Whether an Agent call's run_in_background value is an explicit false: bool False, the number 0, or the string
    "false" or "0" in any case. A missing field, null or any other value is not false, so it counts as background
    (current Claude Code builds may not carry the field at all, since subagents always run async)."""
    if isinstance(v, bool):
        return v is False
    if isinstance(v, (int, float)):
        return v == 0
    if isinstance(v, str):
        return v.strip().lower() in ("false", "0")
    return False


def require_background():
    """Whether an executor's foreground Agent call is refused while tasks are ready. Off whenever env
    LOCAL_DISPATCH is non-empty; env TASK_GATE_REQUIRE_BACKGROUND "0" or "1" wins; else config
    require_background (a bool, default true)."""
    if os.environ.get("LOCAL_DISPATCH"):
        return False
    env = os.environ.get("TASK_GATE_REQUIRE_BACKGROUND")
    if env == "0":
        return False
    if env == "1":
        return True
    v = load_config().get("require_background")
    return v if isinstance(v, bool) else True


def load_exempt_env():
    """{var: [glob, ...]} from the exempt_env key of HARNESS_CONFIG (the shared loader in _hooklib)."""
    return _hooklib.load_exempt_env(load_config())


def env_exempt():
    """True when some exempt_env variable of HARNESS_CONFIG is non-empty and matches one of its globs."""
    return _hooklib.env_exempt(load_config())


def load_model_gate():
    """(allow_types, escalate_to) from the model_gate key of HARNESS_CONFIG. Never raises: a missing or
    malformed file gives ([], ["sonnet"]); a malformed entry inside a list is skipped."""
    allow, escalate = [], list(ESCALATE_DEFAULT)
    try:
        with open(HARNESS_CONFIG, encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("model_gate") if isinstance(data, dict) else None
        if isinstance(raw, dict):
            if isinstance(raw.get("allow_types"), list):
                allow = [x for x in raw["allow_types"] if isinstance(x, str) and x]
            if isinstance(raw.get("escalate_to"), list):
                escalate = [x for x in raw["escalate_to"]
                            if isinstance(x, str) and x and is_sonnet(x) and not is_opus(x)]
    except Exception:
        pass
    return allow, escalate


def load_max_rounds():
    """model_gate.max_rounds from HARNESS_CONFIG: the executor rounds a task may use before the cap (default 3).
    Never raises; a missing file, a non-int, a bool or a value below 1 gives the default."""
    try:
        with open(HARNESS_CONFIG, encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("model_gate") if isinstance(data, dict) else None
        v = raw.get("max_rounds") if isinstance(raw, dict) else None
    except Exception:
        return MAX_ROUNDS_DEFAULT
    if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
        return v
    return MAX_ROUNDS_DEFAULT


def load_sonnet_fallback():
    """model_gate.sonnet_fallback from HARNESS_CONFIG: only a JSON true turns Sonnet escalation on. Never raises."""
    raw = load_config().get("model_gate")
    return isinstance(raw, dict) and raw.get("sonnet_fallback") is True


DIAGNOSE_DEFAULT = {"max_per_task": 2, "max_per_session": 4}


def load_diagnose_gate():
    """(max_per_task, max_per_session) from diagnose_gate in HARNESS_CONFIG (defaults 2 and 4). A non-int, a bool
    or a value below 1 gives the default. Never raises."""
    raw = load_config().get("diagnose_gate")
    raw = raw if isinstance(raw, dict) else {}
    out = []
    for key in ("max_per_task", "max_per_session"):
        v = raw.get(key)
        out.append(v if isinstance(v, int) and not isinstance(v, bool) and v >= 1 else DIAGNOSE_DEFAULT[key])
    return out[0], out[1]


def agents_dir():
    return os.environ.get("TASK_GATE_AGENTS_DIR") or os.path.join(HOME, ".claude", "agents")


def agent_model(subagent):
    """The lowercased model: value in the frontmatter of <agents dir>/<subagent>.md, or None. Only a plain
    name is looked up, so no path outside the agents dir is read. Never raises."""
    if not isinstance(subagent, str) or not AGENT_NAME.fullmatch(subagent):
        return None
    try:
        with open(os.path.join(agents_dir(), subagent + ".md"), encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception:
        return None
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*?)\s*$", line)
        if m and m.group(1) == "model":
            return m.group(2).strip("\"'").lower() or None
    return None


def model_in(model, names):
    """True when model is one of names; a name also matches 'claude-<name>...' (case-insensitive)."""
    if not isinstance(model, str):
        return False
    m = model.lower()
    return any(m == n.lower() or m.startswith("claude-" + n.lower()) for n in names)


def is_haiku(model):
    return model_in(model, ["haiku"])


def designer_explore_ok(p, ti):
    """True only for a designer subagent (payload agent_type exactly "designer") dispatching Explore (subagent_type
    exactly "Explore") with an explicit haiku-family model. The only subagent Agent|Task call that is allowed."""
    return (p.get("agent_type") == "designer" and str(ti.get("subagent_type") or "") == "Explore"
            and is_haiku(ti.get("model")))


def allowed_type(subagent, allow_types):
    """The executor type (agent file executor.md with model: haiku) or an explicit model_gate.allow_types entry."""
    return (subagent == EXECUTOR and is_haiku(agent_model(subagent))) or subagent in allow_types


def exempt_decision(subagent, raw, ts, sid):
    """None to allow an EXEMPT_TYPES dispatch: its model must be an explicit haiku-family model (omitted inherits the parent, e.g. Opus). Else (reason, log_line)."""
    if is_haiku(raw):
        return None
    return (EXEMPT_DENY % subagent[:100],
            "%s DENY Agent session=%s subagent=%s model-gate=exempt model=%s" % (
                ts, sid[:36], subagent[:100], str(raw)[:100]))


def allow_types_decision(subagent, raw, ts, sid):
    """None when the model fits the type. An executor (agent file with model: haiku) passes as before; a type
    reached only through model_gate.allow_types needs an explicit haiku-family model. Else (reason, log_line)."""
    if is_haiku(agent_model(subagent)) or is_haiku(raw):
        return None
    return (ALLOW_TYPES_DENY % subagent[:100],
            "%s DENY Agent session=%s subagent=%s model-gate=type model=%s" % (
                ts, sid[:36], subagent[:100], str(raw)[:100]))


TYPE_DENY = ('Subagent type "%s" is not allowed from the main session. Dispatch the "executor" type (Haiku, with a '
             'task it owns), the "reviewer" type (Opus, review tasks) or the "designer" type (Opus, design and diagnosis '
             'tasks). general-purpose, fork, claude and other types are not dispatchable.')
EXEMPT_DENY = ('Exempt type %s must run on Haiku: pass an explicit model: "haiku" (omitted is not enough: '
               'it inherits the parent model, e.g. Opus).')
ALLOW_TYPES_DENY = ('Subagent type "%s" is listed in model_gate.allow_types, so it runs only with an explicit '
                    'model: haiku (omitted is not enough: it can inherit the parent model, e.g. Opus).')
ESCALATE_HINT = ('Next step after a Haiku round fails: split the task into smaller executor tasks; for verify-only '
                 'failures retry the executor at effort high; for coupled or debug failures TaskUpdate metadata '
                 '{escalate_reason, escalate_class: scale|verify|debug|coupled}, then dispatch designer with MODE: diagnose '
                 '(a task owned by "designer" with metadata {diagnoses: "<failed task id>"}, dispatched with a brief starting '
                 '"MODE: diagnose"), then re-dispatch the failed task to the executor with the spec. Opus is never used by executors.')
HAIKU_ONLY_TEXT = ('Executors are Haiku-only: model_gate.sonnet_fallback is not true in the local harness config, '
                   'so no Sonnet escalation')
DIAGNOSER_UNGATED = ('A diagnosis (dispatch designer with MODE: diagnose) needs the task gate for its proof, and '
                     'CLAUDE_REQUIRE_TASK=0 or CLAUDE_MAIN_WRITE=1 is set. Dispatch the diagnosis with the gate on.')
DIAGNOSIS_SEND = ('Diagnosis runs are one-shot: dispatch designer with MODE: diagnose on a new diagnosis task with the '
                  'prior spec and the new failing output.')
DIAGNOSE_NO_TARGET = ('Dispatch designer with MODE: diagnose on a task whose metadata.diagnoses names the failed task id '
                      '(TaskUpdate metadata {diagnoses: "<id>"}).')
REVIEWER_DIAGNOSIS_DENY = ('Task #%s is a diagnosis (its metadata.diagnoses names the failed task), and reviewers only '
                           'review: dispatch designer with MODE: diagnose for it instead.')
NAME_TASK_TEXT = ('the description names no task (add "· #<id>" for a task owned by "%s", or "· #new" for an ad-hoc run)')


def is_opus(model):
    return isinstance(model, str) and "opus" in model.lower()


def is_sonnet(model):
    return isinstance(model, str) and "sonnet" in model.lower()


def escalation_problem(state, subagent, ti, model):
    """(problem, task id, escalate_reason, escalate_class). problem is None when the non-Haiku dispatch is proven:
    the task the call names has an earlier allowed Haiku round and is not completed; metadata.escalate_reason is set;
    metadata.escalate_class is one of ESCALATE_CLASSES; model is in model_gate.escalate_to; and the model is
    never opus. Read-only."""
    _, escalate = load_model_gate()
    tgt = task_ref(ti)
    e = state.get(tgt) if tgt is not None else None
    if not isinstance(e, dict):
        return ("Model %r denied: the Agent call must name the task it escalates (add \"· #<id>\" to the description). %s"
                % (model, ESCALATE_HINT)), tgt, None, None
    rounds = [r for r in e.get("rounds") or [] if isinstance(r, dict)]
    md = e.get("metadata") or {}
    missing = []
    if e.get("status") == "completed":
        missing.append("#%s is already completed" % tgt)
    elif not any(is_haiku(r.get("model")) for r in rounds):
        missing.append("no earlier Haiku round on #%s (dispatch it with model omitted first)" % tgt)
    raw = md.get("escalate_reason")
    reason = raw.strip() if isinstance(raw, str) else ""
    if not reason:
        missing.append("no escalate_reason in #%s metadata" % tgt)
    cls = md.get("escalate_class")
    if not (isinstance(cls, str) and cls in ESCALATE_CLASSES):
        cls = None
        missing.append("no valid escalate_class in #%s metadata (one of %s)" % (tgt, ", ".join(ESCALATE_CLASSES)))
    if not model_in(model, escalate):
        missing.append("model %r is not in model_gate.escalate_to %s (local harness config)" % (model, escalate))
    if is_opus(model):
        missing.append(OPUS_DENY_TEXT)
    elif not is_sonnet(model):
        missing.append("model %r is not sonnet-family (an executor may escalate only to sonnet)" % model)
    if not load_sonnet_fallback():
        missing.insert(0, HAIKU_ONLY_TEXT)
    if missing:
        return ("Model %r denied for #%s: %s. %s" % (model, tgt, "; ".join(missing), ESCALATE_HINT)), tgt, None, None
    return None, tgt, reason, cls


def deny_reason(subagent, note=""):
    owner = owner_of(subagent)
    text = ('No task to run this "%s" dispatch on. Name one in the description ("· #<id>"): a task that is in_progress '
            'with owner "%s" (TaskUpdate status="in_progress", owner="%s") and not already running, or a pending '
            'ready task (auto-claimed). TaskCreate one first if none fits (load TaskCreate/TaskUpdate via ToolSearch '
            'if deferred), then retry the Agent call.' % (subagent, owner, owner))
    if note:
        text += " " + note[0].upper() + note[1:] if note[:1].islower() else " " + note
    return text


REVIEWER_DENY = ('Reviewer agents run on Opus at high effort, and so do designer agents: dispatch %s with model omitted '
                 'or "opus" and effort omitted or high, xhigh or max (got model=%r, effort=%r). Sonnet and Haiku are not '
                 'allowed for reviewers or designers; the haiku/medium default in CLAUDE.md is for executors only.')


def opus_ok(ti):
    """True when a reviewer or designer dispatch asks for Opus (or leaves the model unset) at effort omitted, high,
    xhigh or max."""
    model, effort = ti.get("model"), ti.get("effort")
    if model not in (None, ""):
        m = str(model).lower()
        if not (m == "opus" or m.startswith("claude-opus")):
            return False
    return ("" if effort is None else str(effort).lower()) in REVIEW_EFFORTS


def is_diagnose_entry(e):
    """True for a diagnosis task: a task whose metadata has the key diagnoses."""
    return isinstance(e, dict) and "diagnoses" in (e.get("metadata") or {})


def reviewer_diagnosis_denial(sid, ti):
    """The denial text when a reviewer call names a diagnosis task (its metadata.diagnoses set), else None. A
    diagnosis is a designer task, so the reviewer is refused before any claim. Read-only."""
    named = task_ref(ti)
    if named is not None and is_diagnose_entry(load(sid).get(named)):
        return REVIEWER_DIAGNOSIS_DENY % named
    return None


# ---- state helpers -------------------------------------------------------

def session_path(sid):
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", sid or "") or "unknown"
    return os.path.join(STATE_DIR, safe + ".json")


def str_list(v):
    """Non-empty string ids from a list, de-duplicated, order kept; anything else gives []."""
    if not isinstance(v, list):
        return []
    return list(dict.fromkeys(str(x) for x in v if x not in (None, "")))


is_num = _hooklib.is_num


def norm(e):
    """Fill the fields that entries written before the DAG fields lack."""
    e.setdefault("status", "pending")
    e.setdefault("owner", None)
    e.setdefault("subject", None)
    e["blockedBy"] = str_list(e.get("blockedBy"))
    md = e.get("metadata")
    e["metadata"] = md if isinstance(md, dict) else {}
    e["dispatched"] = e.get("dispatched") is True
    rs = e.get("rounds")
    e["rounds"] = [r for r in rs if isinstance(r, dict)] if isinstance(rs, list) else []
    e["diagnoses_done"] = count_of(e.get("diagnoses_done"))
    for k in TIME_FIELDS:  # optional epoch floats; absent stays absent
        if not is_num(e.get(k)):
            e.pop(k, None)
    return e


def new_entry(subject=None):
    return {"status": "pending", "owner": None, "subject": subject,
            "blockedBy": [], "metadata": {}, "dispatched": False, "rounds": [], "diagnoses_done": 0}


def clean_meta(v):
    return {k: x for k, x in v.items() if x is not None} if isinstance(v, dict) else {}


def entries(state):
    # keys starting with "_" hold bookkeeping (e.g. "_autoclaims", "_diagnoses"), never tasks
    return _hooklib.task_entries(state)


def load(sid):
    try:
        with open(session_path(sid), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    for _, e in entries(data):
        norm(e)
    return data


def save(sid, state):
    """Atomic write: temp file in the same directory, then os.replace."""
    os.makedirs(STATE_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, session_path(sid))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Lock(_hooklib.ExclusiveLockFile):
    """Best-effort per-session lock (the shared O_EXCL lock file, same lock path and timings as before).
    Never raises; proceeds unlocked if it cannot be taken."""

    def __init__(self, sid):
        super().__init__(session_path(sid)[:-len(".json")] + ".lock", wait=LOCK_WAIT, stale=LOCK_STALE,
                         retry=LOCK_RETRY)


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


def log_line(line):
    """Append one line to the task-gate log. Never raises."""
    try:
        with open(LOG, "a", encoding="utf-8", errors="replace") as f:
            f.write(line + "\n")
    except Exception:
        pass


def task_id_from(resp):
    """Structured tool_response.task.id first, else the first '#<digits>' in the response text."""
    if isinstance(resp, dict):
        task = resp.get("task")
        if isinstance(task, dict) and task.get("id") not in (None, ""):
            return str(task["id"])
    text = resp if isinstance(resp, str) else json.dumps(resp, default=str)
    m = re.search(r"#(\d+)", text or "")
    return m.group(1) if m else None


tkey = _hooklib.task_key


# ---- graph helpers -------------------------------------------------------
# Readiness and pool counting live in _hooklib (shared with dispatch-stop.py); these names are its
# task-gate spellings. An explicit dispatch of a held task still works (claim_problem does not look at hold).

open_among = _hooklib.open_among
is_held = _hooklib.is_held
is_ready = _hooklib.is_ready


def stamp_ready(state, now):
    """ready_at: the first time a ready task is seen ready (set only when absent). Never raises."""
    for k, e in entries(state):
        if not is_num(e.get("ready_at")) and is_ready(state, k):
            e["ready_at"] = now


def ready_wait(e):
    """Seconds from ready_at to the dispatch time (start_of), rounded; None when either is unknown or negative."""
    s = start_of(e)
    if s is None or not is_num(e.get("ready_at")) or s < e["ready_at"]:
        return None
    return round(s - e["ready_at"], 3)


ready_ids = _hooklib.ready_ids


def undispatched_ids(state):
    return sorted((k for k, e in entries(state)
                   if e.get("status") == "in_progress" and e.get("owner") and e.get("dispatched") is not True),
                  key=tkey)


start_of = _hooklib.start_of
is_finished = _hooklib.is_finished


def is_running(e, now, owner=EXECUTOR, stale=None):
    """The shared rule (_hooklib.is_running) with this session's stale window: stale_sec() unless given."""
    return _hooklib.is_running(e, now, stale_sec() if stale is None else stale, owner, PENDING_WINDOW)


def running_ids(state, now, owner=EXECUTOR, exclude=None):
    """Sorted ids of the running tasks of owner, leaving out the task exclude."""
    return _hooklib.running_ids(state, now, stale_sec(), owner, exclude)


def deficit(state, now=None):
    """How many more executors to dispatch now: min(pool, running + ready) - running, never negative."""
    now = time.time() if now is None else now
    return _hooklib.pool_slots(state, pool_size(), stale_sec(), now)[0]


def pool_line(state, now=None):
    """Pool status for nudges: running/pool, ready count, and when deficit > 0 the first K ready ids."""
    now = time.time() if now is None else now
    rdy = ready_ids(state)
    head = "Pool: %d/%d executors running; %d ready" % (len(running_ids(state, now)), pool_size(), len(rdy))
    k = deficit(state, now)
    if k > 0:
        return "%s; dispatch %d now: %s" % (head, k, ", ".join("#" + t for t in rdy[:k]))
    return head + "."


def fmt(state, tid, extra=""):
    return '#%s "%s"%s' % (tid, state[tid].get("subject") or "", extra)


def find_path(graph, start, goal):
    """BFS along blockedBy edges from start; the path [start, ..., goal] or None."""
    prev = {start: None}
    queue = [start]
    while queue:
        n = queue.pop(0)
        if n == goal:
            path = []
            while n is not None:
                path.append(n)
                n = prev[n]
            return list(reversed(path))
        for m in graph.get(n, []):
            if m not in prev:
                prev[m] = n
                queue.append(m)
    return None


def apply_edges(state, edges):
    """Apply (t, b) meaning 't blockedBy b' to a copy in order. Returns (error, graph)."""
    work = {k: list(e.get("blockedBy") or []) for k, e in entries(state)}
    for t, b in edges:
        path = find_path(work, b, t)
        if path is not None:
            cycle = " -> ".join("#" + n for n in [t] + path)
            return ("Edge #%s blockedBy #%s would create a cycle %s; the task list must stay a DAG."
                    % (t, b, cycle), None)
        lst = work.setdefault(t, [])
        if b not in lst:
            lst.append(b)
    return None, work


# ---- PreToolUse gates ----------------------------------------------------

def check_task_update(sid, ti):
    """Reason string to deny the TaskUpdate, or None. Read-only."""
    raw = ti.get("taskId")
    if raw in (None, ""):
        return None
    tid = str(raw)
    state = load(sid)
    cur = state.get(tid)
    cur_status = cur.get("status") if isinstance(cur, dict) else None
    status = ti.get("status")
    edges = ([(tid, b) for b in str_list(ti.get("addBlockedBy"))]
             + [(x, tid) for x in str_list(ti.get("addBlocks"))])
    for a, b in edges:
        for x in (a, b):
            if is_adhoc(state.get(x)):
                return ("Ad-hoc task #%s cannot be blocked or used as a blocker (only a #new Agent call creates one)."
                        % x)
    err, work = apply_edges(state, edges)
    if err:
        return err
    if status == "in_progress":
        opn = open_among(state, work.get(tid, []))
        if opn:
            return ("Task #%s is blocked by open task(s) %s; finish those first (or remove the edge)."
                    % (tid, ", ".join("#" + b for b in opn)))
    return None


# Only these forms name a task, and only in the description: '· #<n>' (middle dot, optional spaces)
# or 'task #<n>' (case-insensitive). A '#<n>' elsewhere (e.g. "review PR #5") names nothing.
TASK_REF = re.compile(r"(?:·\s*|\btask )#(\d+)\b", re.IGNORECASE)
# '#new' in the same forms: an ad-hoc dispatch that gets a synthetic adhoc-<n> task (see the docstring)
ADHOC_REF = re.compile(r"(?:·\s*|\btask )#new\b", re.IGNORECASE)
ADHOC_PREFIX = "adhoc-"


def task_ref(ti):
    """Id named by an Agent call's description, or None. The prompt is never read for the name."""
    v = ti.get("description")
    m = TASK_REF.search(v) if isinstance(v, str) else None
    return m.group(1) if m else None


def is_adhoc_request(ti):
    """True when the Agent call's description names '· #new' or 'task #new' (the prompt is never read)."""
    v = ti.get("description")
    return isinstance(v, str) and ADHOC_REF.search(v) is not None


def is_adhoc(e):
    """True for a synthetic ad-hoc task (metadata.adhoc is true)."""
    return isinstance(e, dict) and (e.get("metadata") or {}).get("adhoc") is True


def next_adhoc_id(state):
    nums = [int(k[len(ADHOC_PREFIX):]) for k, _ in entries(state)
            if k.startswith(ADHOC_PREFIX) and k[len(ADHOC_PREFIX):].isdigit()]
    return "%s%d" % (ADHOC_PREFIX, max(nums, default=0) + 1)


def adhoc_entry(subject):
    """A new ad-hoc task, already claimed by the executor (in_progress, dispatched, no blockers)."""
    e = new_entry(subject if isinstance(subject, str) else None)
    e.update(status="in_progress", owner=EXECUTOR, dispatched=True, metadata={"adhoc": True})
    return e


def prune_orphan_adhoc(state, now):
    """Drop executor ad-hoc tasks whose Agent call never posted: no dispatched_at, and either no dispatch_pending_at
    or its pending window has passed. A launch that posted keeps its task, so a live background run is never pruned.
    The pruned task's auto-claim records are dropped with it."""
    for k, e in entries(state):
        if (is_adhoc(e) and e.get("status") == "in_progress" and not is_num(e.get("dispatched_at"))
                and (not is_num(e.get("dispatch_pending_at")) or now - e["dispatch_pending_at"] >= PENDING_WINDOW)):
            state.pop(k)
            drop_autoclaim_records(state, k)


def is_stale_claim(e):
    """True for an in_progress auto-claim whose call never reached PostToolUse (still has its marker)."""
    return e.get("status") == "in_progress" and bool((e.get("metadata") or {}).get("auto_claim_pending"))


STUCK_HINT = ('; if that claim is stuck (its call was denied), reset it with TaskUpdate status pending, '
              'owner ""')


def claim_problem(state, tid):
    """Why #tid cannot be auto-claimed, or None when it is ready (the is_ready rules). An in_progress task
    is never taken here: a stale auto-claim (auto_claim_pending still set) is retaken only by its own
    owner, in dispatch_gate. Any other caller is told how to reset it."""
    e = state.get(tid)
    if not isinstance(e, dict):
        return "#%s is not in the task list" % tid
    if e.get("status") != "pending":
        hint = STUCK_HINT if e.get("status") == "in_progress" else ""
        return "#%s is %s%s" % (tid, e.get("status") or "unknown", hint)
    if e.get("owner"):
        return "#%s is owned by %s" % (tid, e["owner"])
    opn = open_among(state, e.get("blockedBy") or [])
    if opn:
        return "#%s is blocked by %s" % (tid, ", ".join("#" + b for b in opn))
    if (e.get("metadata") or {}).get("dispatch") is False:
        return "#%s has metadata dispatch false" % tid
    return None


def claim(state, tid, owner, tool_use_id):
    """Auto-claim #tid for owner (in memory; the caller saves). Leaves a pending marker
    (metadata.auto_claim_pending) keyed by the call's tool_use_id; PostToolUse clears it. Without a
    tool_use_id nothing can be correlated, so no marker is stored (no shared key)."""
    e = state[tid]
    e["status"] = "in_progress"
    e["owner"] = owner
    e["dispatched"] = True
    e["metadata"]["auto_claimed"] = True
    e["metadata"].pop("auto_claim_pending", None)
    drop_autoclaim_records(state, tid)  # a retaken claim replaces its earlier call's record
    if tool_use_id:
        e["metadata"]["auto_claim_pending"] = tool_use_id


def drop_autoclaim_records(state, tid):
    """Forget every pending call record for #tid (its call's PostToolUse must not announce it)."""
    claims = state.get("_autoclaims")
    if not isinstance(claims, dict):
        return
    for k in [k for k, v in claims.items() if isinstance(v, dict) and v.get("task") == tid]:
        claims.pop(k)
    if not claims:
        state.pop("_autoclaims", None)


utc_now = _hooklib.now_utc


def allow_extra_rounds(md):
    """metadata.allow_extra_rounds as a non-negative int; anything else (non-int, bool, negative) is 0."""
    v = md.get("allow_extra_rounds")
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def cap_problem(state, tid, max_rounds):
    """None, or the refusal when task tid already has max_rounds + allow_extra_rounds executor rounds."""
    e = state.get(tid)
    if not isinstance(e, dict):
        return None
    rounds = e.get("rounds")
    k = len(rounds) if isinstance(rounds, list) else 0
    cap = max_rounds + allow_extra_rounds(e.get("metadata") or {})
    if k < cap:
        return None
    return ("Task #%s already used %d rounds (cap %d). Stop and ask the user; after their OK set "
            "metadata.allow_extra_rounds." % (tid, k, cap))


def clear_escalation(state, tid):
    """Drop escalate_reason and escalate_class from task tid's metadata: one reason buys one round."""
    e = state.get(tid) if tid is not None else None
    if isinstance(e, dict):
        md = dict(e.get("metadata") or {})
        md.pop("escalate_reason", None)
        md.pop("escalate_class", None)
        e["metadata"] = md


def capacity_problem(state, subagent, ti, now, tid):
    """Why a dispatch of task tid is refused for capacity, or (executors only) for an explicit foreground call
    (run_in_background false) while other tasks are ready (require_background); None when it may proceed. A
    reviewer call is held to reviewer_max_concurrent running reviewer tasks, a designer call to
    designer_max_concurrent running designer tasks (separate caps); an executor call to the pool size. Read-only."""
    kind = owner_of(subagent)
    if kind in (REVIEWER, DESIGNER):
        cap = reviewer_max() if kind == REVIEWER else designer_max()
        others = running_ids(state, now, kind, exclude=tid)
        if len(others) >= cap:
            return ("%s concurrency full: %d of %d %s tasks running (%s). Wait for a report, mark it "
                    "completed, then dispatch." % (kind.capitalize(), len(others), cap, kind,
                                                  ", ".join("#" + k for k in others)))
        return None
    pool = pool_size()
    others = running_ids(state, now, EXECUTOR, exclude=tid)
    if len(others) >= pool:
        return ("Executor pool full: %d of %d running (%s). Wait for a report, mark it completed, then dispatch."
                % (len(others), pool, ", ".join("#" + k for k in others)))
    if require_background() and run_in_background_explicit_false(ti.get("run_in_background")):
        rdy = ready_ids(state)
        if rdy:
            return ("Dispatch executors with run_in_background: true while other tasks are ready: %s."
                    % ", ".join("#" + k for k in rdy))
    return None


def count_of(v):
    """v as a non-negative int; anything else (a bool included) is 0."""
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def diagnosis_problem(state, sid, marked, now):
    """(problem, record) for a designer claim on the marked tasks that is a diagnosis. problem is None when the
    diagnosis is proven and within its caps; record is then the completion-log line. The diagnosis task is the first
    marked task whose metadata has diagnoses, and that names the target. The target must exist (and not be the
    diagnosis task) and have a Haiku round, metadata.escalate_reason and a valid escalate_class. Caps: the target's
    hook-owned diagnoses_done against max_per_task, the session's _diagnoses against max_per_session, no other
    diagnosis still running, and the diagnosis task itself not running again. A completed target is denied. Read-only."""
    dtid = next((k for k in marked if is_diagnose_entry(state.get(k))), None)
    if dtid is None:
        return DIAGNOSE_NO_TARGET, None
    raw = state[dtid]["metadata"]["diagnoses"]
    tgt = str(raw).strip() if isinstance(raw, (str, int)) and not isinstance(raw, bool) else ""
    target = dict(entries(state)).get(tgt) if tgt != dtid else None
    if not isinstance(target, dict):
        return ("Diagnose task #%s: metadata.diagnoses %r names no existing task other than itself."
                % (dtid, raw)), None
    if target.get("status") == "completed":
        return ("Diagnosis of #%s denied: target already completed; nothing to diagnose." % tgt), None
    md = target.get("metadata") or {}
    missing = []
    if not any(is_haiku(r.get("model")) for r in rounds_of(target) if isinstance(r, dict)):
        missing.append("#%s has no Haiku round (a diagnosis follows a failed Haiku round)" % tgt)
    reason = md.get("escalate_reason")
    reason = reason.strip() if isinstance(reason, str) else ""
    if not reason:
        missing.append("#%s has no escalate_reason (set it with TaskUpdate metadata first)" % tgt)
    cls = md.get("escalate_class")
    if not (isinstance(cls, str) and cls in ESCALATE_CLASSES):
        cls = None
        missing.append("#%s has no valid escalate_class (one of %s)" % (tgt, ", ".join(ESCALATE_CLASSES)))
    if missing:
        return "Diagnosis of #%s denied: %s." % (tgt, "; ".join(missing)), None
    per_task, per_session = load_diagnose_gate()
    done_task, done_session = count_of(target.get("diagnoses_done")), count_of(state.get("_diagnoses"))
    if done_task >= per_task:
        return ("#%s already had %d diagnoses (cap %d). Stop and ask the user before another diagnosis."
                % (tgt, done_task, per_task)), None
    if done_session >= per_session:
        return ("This session already ran %d diagnoses (cap %d). Stop and ask the user before another diagnosis."
                % (done_session, per_session)), None
    running = sorted((k for k, x in entries(state) if is_diagnose_entry(x) and is_running(x, now, DESIGNER)),
                     key=tkey)
    busy = [k for k in running if k != dtid]
    if busy:
        return ("Another diagnosis is still running on %s. One at a time: wait for its report."
                % ", ".join("#" + k for k in busy)), None
    if dtid in running:
        return ("Diagnose task #%s is already running. Wait for its report; "
                "no second run of the same task." % dtid), None
    return None, {"kind": "diagnosis", "ts": utc_now(), "session_id": sid, "task_id": dtid, "target": tgt,
                  "escalate_reason": reason, "class": cls}


def apply_diagnosis(state, rec):
    """Under the lock, for an allowed diagnosis: the target's escalation is spent (one reason buys one diagnosis),
    its diagnoses_done goes up (metadata.diagnosis_count mirrors it), and so does the session's _diagnoses count."""
    tgt = rec["target"]
    clear_escalation(state, tgt)
    e = state[tgt]
    e["diagnoses_done"] = count_of(e.get("diagnoses_done")) + 1
    md = e["metadata"]
    md["diagnosis_count"] = e["diagnoses_done"]  # informational mirror; the cap reads diagnoses_done
    state["_diagnoses"] = count_of(state.get("_diagnoses")) + 1


def prompt_key_of(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def prompt_key(ti):
    """sha256 of an Agent call's prompt (its launch is correlated by it), or None when there is no prompt."""
    prompt = ti.get("prompt")
    return prompt_key_of(prompt) if isinstance(prompt, str) and prompt.strip() else None


def dispatch_gate(sid, subagent, ti=None, tool_use_id=None, model=None, round_rec=None):
    """Dict {ok, note, cap, pool, model_problem, escalation, diagnosis, diag_problem, adhoc_problem}. cap is the
    round-cap refusal text (None otherwise); pool is the capacity refusal text. model is the call's non-Haiku model
    (None when omitted or Haiku). It is checked first, under the lock, by escalation_problem, so a refused call claims
    and marks nothing. round_rec ({model, effort, ts}) is appended to the task an allowed executor call marks dispatched
    (None for reviewers). escalation is the completion-log record of an allowed non-Haiku call. The task is the one the
    description names: an in_progress task of this call's owner (not running) is dispatched; a pending ready task is
    auto-claimed; anything else is refused with note saying why. A diagnosis (designer call on a task with
    metadata.diagnoses) also runs the diagnosis caps. On allow, the task is marked dispatched and its launch recorded
    for PostToolUse (pending_prompt, dispatch_pending_at, and an _autoclaims record keyed by tool_use_id)."""
    ti = ti or {}
    out = {"ok": False, "note": "", "cap": None, "pool": None, "model_problem": None, "escalation": None,
           "diagnosis": None, "diag_problem": None, "adhoc_problem": None}
    owner = owner_of(subagent)
    max_rounds = load_max_rounds()
    now = time.time()
    with Lock(sid):
        state = load(sid)
        tgt, reason, cls = None, None, None
        if model is not None:
            out["model_problem"], tgt, reason, cls = escalation_problem(state, subagent, ti, model)
            if out["model_problem"]:
                return out
        if owner == EXECUTOR:
            prune_orphan_adhoc(state, now)
        adhoc = owner == EXECUTOR and is_adhoc_request(ti)
        tid = None if adhoc else task_ref(ti)
        claimed, adhoc_id, ok, note = None, None, False, ""
        if adhoc:
            # '#new': a synthetic in_progress task for this executor run (its pool cap applies below)
            adhoc_id = next_adhoc_id(state)
            state[adhoc_id] = adhoc_entry(ti.get("description"))
            claimed, ok = adhoc_id, True
        elif tid is None:
            note = "Add \"· #<id>\" to the description: %s" % NAME_TASK_TEXT % owner
        else:
            own = state.get(tid)
            if not isinstance(own, dict):
                note = "#%s is not in the task list" % tid
            elif (tool_use_id and is_stale_claim(own) and own.get("owner") == owner
                  and not open_among(state, own.get("blockedBy") or [])):
                # the same owner re-dispatching its own stuck auto-claim (its earlier call was denied or never ran)
                claim(state, tid, owner, tool_use_id)
                claimed, ok = tid, True
            elif own.get("status") == "in_progress" and own.get("owner") == owner:
                opn = open_among(state, own.get("blockedBy") or [])
                if opn:
                    note = ("Task #%s is blocked by open task(s) %s; finish those first (or remove the edge)."
                            % (tid, ", ".join("#" + b for b in opn)))
                elif is_running(own, now, owner):
                    note = ("#%s already has a running %s whose report is pending; wait for it before dispatching "
                            "the task again." % (tid, owner))
                else:
                    ok = True
            else:
                why = claim_problem(state, tid)
                if why is None:
                    claim(state, tid, owner, tool_use_id)
                    claimed, ok = tid, True
                else:
                    note = "Auto-claim of #%s failed: %s." % (tid, why)
        if ok:
            target = claimed or tid
            capped = None
            if round_rec:
                capped = cap_problem(state, target, max_rounds)
            pool_why = capacity_problem(state, subagent, ti, now, target) if not capped else None
            diag_why, diag = (None, None)
            if owner == DESIGNER and is_diagnose_entry(state.get(target)):
                diag_why, diag = diagnosis_problem(state, sid, [target], now)
            if capped:
                ok, note = False, capped
                out["cap"] = capped
            elif pool_why:
                ok, note = False, pool_why
                out["pool"] = pool_why
            elif diag_why:
                ok, note = False, diag_why
                out["diag_problem"] = diag_why
            else:
                e = state[target]
                e["dispatched"] = True
                e["dispatch_pending_at"] = now
                e.pop("agent_id", None)
                e.pop("agent_name", None)
                e["pending_prompt"] = prompt_key(ti)
                if round_rec:
                    e.setdefault("rounds", []).append(dict(round_rec))
                if tool_use_id:
                    state.setdefault("_autoclaims", {})[tool_use_id] = {
                        "task": target, "subagent": subagent, "claimed": claimed is not None}
                if model is not None and round_rec:
                    # built before clear_escalation: the log keeps the reason and class this round was bought with
                    out["escalation"] = {"kind": "escalation", "ts": round_rec.get("ts"), "session_id": sid,
                                         "task_id": tgt, "subagent": subagent, "model": round_rec.get("model"),
                                         "effort": round_rec.get("effort"), "escalate_reason": reason,
                                         "class": cls}
                    clear_escalation(state, tgt)
                if diag:
                    out["diagnosis"] = diag
                    apply_diagnosis(state, diag)
                save(sid, state)
        if adhoc_id is not None and not ok:
            state.pop(adhoc_id, None)  # refused: nothing was saved, and the in-memory ad-hoc task is dropped
    out["ok"], out["note"] = ok, note
    return out


def launch_post(sid, ti, tool_use_id, resp, now, subagent):
    """PostToolUse for an executor-type, reviewer or designer call. The call's task is its _autoclaims record's task, else the
    task its description names; it must be owned by owner_of(subagent). That task gets its agentId and name from the
    launch response, and when it is in_progress dispatched_at (its dispatch_pending_at when set, else now); the
    dispatch_pending_at and pending_prompt go, and a finished_at earlier than the launch is removed. Returns the
    record when the call auto-claimed its task and still holds it (for the nudge), else None."""
    owner = owner_of(subagent)
    aid = agent_id_from(resp)
    name = ti.get("name")
    name = name if isinstance(name, str) and name else None
    with Lock(sid):
        state = load(sid)
        claims = state.get("_autoclaims")
        rec = None
        if isinstance(claims, dict) and tool_use_id:
            rec = claims.pop(tool_use_id, None)
            if not claims:
                state.pop("_autoclaims", None)
        tid = rec.get("task") if isinstance(rec, dict) else task_ref(ti)
        e = state.get(tid) if tid is not None else None
        held = isinstance(e, dict) and e.get("owner") == owner
        changed = rec is not None
        if held:
            meta = e.get("metadata") or {}
            if meta.get("auto_claim_pending") == tool_use_id:
                meta.pop("auto_claim_pending", None)
            if e.get("status") == "in_progress":
                launch = e["dispatch_pending_at"] if is_num(e.get("dispatch_pending_at")) else now
                e["dispatched_at"] = launch
                e.pop("dispatch_pending_at", None)
                e.pop("pending_prompt", None)
                if is_num(e.get("finished_at")) and e["finished_at"] < launch:
                    e.pop("finished_at", None)
            if aid:
                e["agent_id"] = aid
            if name:
                e["agent_name"] = name
            changed = True
        if changed:
            save(sid, state)
    return rec if isinstance(rec, dict) and rec.get("claimed") and held else None


REPORT_NEXT_SPLIT = "split: create 2-3 smaller tasks"
REPORT_NEXT_RETRY = "retry the same executor at effort high with FAILING-OUTPUT pasted"
REPORT_NEXT_DIAGNOSE = "set metadata escalate_reason + escalate_class and dispatch designer with MODE: diagnose"
REPORT_NEXT_NONE = "no REPORT block: ask the executor for it via SendMessage"


def _none_or(v):
    v = (v or "").strip()
    return None if v.lower() in ("", "none") else v


CHECK_VALUE = re.compile(r":[\s*_`]*(PASS|FAIL)\b", re.IGNORECASE)


def _undecorate(ln):
    """A REPORT line without markdown decoration: surrounding whitespace, a leading '- ' or '* ' bullet, and
    surrounding '**', '__' or backticks (so '**REPORT**', '`END-REPORT`', '- CHECK a: PASS' all read plainly)."""
    s = re.sub(r"^[-*]\s+", "", ln.strip())
    for _ in range(3):
        m = re.match(r"^(\*\*|__|`)(.*)\1$", s)
        if not m:
            break
        s = m.group(2).strip()
    return s.strip().strip("*_`").strip()


def parse_report(text):
    """The LAST executor REPORT block in text (its REPORT line through the nearest END-REPORT line), as
    {checks: [(name, "PASS"|"FAIL")], scope, failing_output, blocker}; None when there is no block. A CHECK's
    result is the first ':' followed by PASS or FAIL (whole word, case-insensitive) on its line; no match
    counts as FAIL. Markdown decoration is tolerated (see _undecorate). Pure and tolerant: never raises."""
    try:
        if not isinstance(text, str):
            return None
        lines = [_undecorate(ln) for ln in text.splitlines()]
        end = next((i for i in range(len(lines) - 1, -1, -1) if lines[i] == "END-REPORT"), None)
        if end is None:
            return None
        start = next((i for i in range(end - 1, -1, -1) if lines[i] == "REPORT"), None)
        if start is None:
            return None
        checks, scope, fo, blocker, key = [], None, None, None, None
        for ln in lines[start + 1:end]:
            if ln.startswith("CHECK "):
                body = ln[len("CHECK "):]
                m = CHECK_VALUE.search(body)
                head, value = (body[:m.start()], m.group(1).upper()) if m else (body.split(":", 1)[0], "FAIL")
                checks.append((head.strip().strip("*_`").strip() or "(unnamed)", value))
                key = None
                continue
            m = re.match(r"^([A-Z][A-Z-]*)[*_`]*:(.*)$", ln)
            if m:
                key, v = m.group(1), m.group(2).strip().strip("*_`").strip()
                if key == "SCOPE":
                    scope = v
                elif key == "FAILING-OUTPUT":
                    fo = v
                elif key == "BLOCKER":
                    blocker = v
                continue
            if key == "FAILING-OUTPUT" and ln:
                fo = (fo + "\n" + ln) if fo else ln
        scope = _none_or(scope)
        return {"checks": checks, "scope": scope.lower() if scope else None,
                "failing_output": _none_or(fo), "blocker": _none_or(blocker)}
    except Exception:
        return None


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


def executor_final_text(p):
    """The subagent's final text: last_assistant_message, else the last assistant text in its transcript
    (agent_transcript_path), else ''. Same method as review-record.py. Never raises."""
    try:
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
                t = text_of_entry(entry)
                if t is not None:
                    last = t
        return last
    except Exception:
        return ""


def first_prompt_key(path):
    """prompt_key_of the first user message of an agent transcript (the run's prompt), or None. Never raises."""
    try:
        if not isinstance(path, str) or not path:
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "user":
                    continue
                msg = entry.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, list):
                    content = "\n".join(b["text"] for b in content
                                        if isinstance(b, dict) and b.get("type") == "text"
                                        and isinstance(b.get("text"), str))
                if isinstance(content, str) and content.strip():
                    return prompt_key_of(content)
        return None
    except Exception:
        return None


def report_what(lr):
    checks = ", ".join(lr.get("failed_checks") or [])
    if checks:
        return checks
    return ("scope " + lr["scope"]) if lr.get("scope") else "no REPORT block"


def last_report_of(text, rounds):
    """The last_report dict for an executor's run: {"fail": False} when it passed, else fail true with
    failed_checks, scope and the next ladder step. rounds = the task's executor rounds so far."""
    rep = parse_report(text)
    if rep is None:
        return {"fail": True, "failed_checks": [], "scope": None, "step": REPORT_NEXT_NONE}
    failed = [n for n, v in rep["checks"] if v == "FAIL"]
    scope = rep["scope"]
    if scope == "no-edits" or (scope == "partial" and not failed):
        step = REPORT_NEXT_SPLIT
    elif failed:
        step = REPORT_NEXT_DIAGNOSE if rounds >= 2 else REPORT_NEXT_RETRY
    else:
        return {"fail": False}
    return {"fail": True, "failed_checks": failed, "scope": scope, "step": step}


def match_run_task(state, agent_type, p):
    """(task id, None) for the one task a finished run belongs to, else (None, reason to log or None).
    By agent_id: the task whose launch recorded it. Else, for an executor, reviewer or designer run, the pending launches of
    its owner (in_progress, a start, not finished, no agent_id yet): the only one, or the one whose pending_prompt is
    the run's prompt when several are pending. Ambiguity records nothing."""
    aid = p.get("agent_id")
    aid = aid if isinstance(aid, str) and aid else None
    if aid:
        hits = [k for k, e in entries(state) if e.get("agent_id") == aid]
        if len(hits) == 1:
            return hits[0], None
        if len(hits) > 1:
            return None, "agent_id %s recorded on several tasks (%s)" % (aid, ", ".join("#" + h for h in hits))
    if agent_type not in (EXECUTOR, REVIEWER, DESIGNER):
        return None, None
    owner = owner_of(agent_type)
    cands = sorted((k for k, e in entries(state)
                    if e.get("status") == "in_progress" and e.get("owner") == owner
                    and start_of(e) is not None and not is_finished(e) and not e.get("agent_id")), key=tkey)
    if len(cands) == 1:
        return cands[0], None
    if not cands:
        return None, "no pending %s launch" % owner
    key = first_prompt_key(p.get("agent_transcript_path"))
    hits = [k for k in cands if key and state[k].get("pending_prompt") == key]
    if len(hits) == 1:
        return hits[0], None
    return None, "ambiguous: %d pending %s launches (%s), prompt matches %d" % (
        len(cands), owner, ", ".join("#" + c for c in cands), len(hits))


def report_passed(text):
    """True when the last REPORT block has at least one CHECK, every CHECK is PASS and SCOPE is done."""
    rep = parse_report(text)
    return bool(rep and rep["checks"] and all(v == "PASS" for _, v in rep["checks"]) and rep["scope"] == "done")


def preview_line(state, tid):
    """Passing-report preview for #tid: the pending, unheld, dispatchable tasks whose ONLY open blocker is #tid, in
    one line. None when there are none."""
    deps = sorted((k for k, e in entries(state)
                   if k != tid and e.get("status") == "pending" and not e.get("owner")
                   and (e.get("metadata") or {}).get("dispatch") is not False
                   and not is_adhoc(e) and not is_held(e)
                   and open_among(state, e.get("blockedBy") or []) == [tid]), key=tkey)
    if not deps:
        return None
    return ("#%s passed; once it is marked completed %s %s ready — verify, mark it, then dispatch them in one message."
            % (tid, ", ".join("#" + d for d in deps), "becomes" if len(deps) == 1 else "become"))


def report_preview(sid):
    """Main session, after a PostToolUse of a HINT_TOOLS tool: the queued passing-report previews (state key
    _previews, written by finish_agent), delivered once, the same channel as report_hint."""
    with Lock(sid):
        state = load(sid)
        lines = state.get("_previews")
        if not isinstance(lines, list) or not lines:
            return None
        state.pop("_previews", None)
        save(sid, state)
    return " ".join(str(x) for x in lines) or None


def finish_agent(sid, agent_type, now, p=None):
    """SubagentStop: the run's task (match_run_task) gets finished_at = now when it has a start and no finish. An
    executor's task also gets last_report from its final REPORT block. An ad-hoc task ends with its run (completed,
    completion log line). Nothing is recorded when the run matches no single task; the reason is logged."""
    p = p if isinstance(p, dict) else {}
    done = []
    with Lock(sid):
        state = load(sid)
        tid, why = match_run_task(state, agent_type, p)
        if tid is None:
            if why:
                log_line("%s SUBAGENT-STOP-UNMATCHED session=%s agent_type=%s agent_id=%s reason=%s" % (
                    utc_now(), sid[:36], str(agent_type)[:100], str(p.get("agent_id"))[:100], why[:300]))
            return
        e = state[tid]
        changed = False
        if e.get("owner") == EXECUTOR and e.get("status") == "in_progress":
            final = executor_final_text(p)
            e["last_report"] = last_report_of(final, len(rounds_of(e)))
            changed = True
            line = preview_line(state, tid) if report_passed(final) else None
            if line:
                pv = state.get("_previews")
                if not isinstance(pv, list):
                    pv = state["_previews"] = []
                pv.append(line)
        if e.get("status") == "in_progress" and start_of(e) is not None and not is_finished(e):
            e["finished_at"] = now
            changed = True
            if is_adhoc(e):
                e["status"] = "completed"  # an ad-hoc task ends with its executor's run
                done.append(completion_record(sid, tid, e, {"agent_type": agent_type}))
        if changed:
            save(sid, state)
    for rec in done:
        log_completion(rec)


# ---- PostToolUse recording and nudges -----------------------------------

def post_create(sid, ti, resp):
    tid = task_id_from(resp)
    if not tid:
        return
    subject = ti.get("subject")
    if isinstance(resp, dict) and isinstance(resp.get("task"), dict):
        subject = resp["task"].get("subject") or subject
    with Lock(sid):
        state = load(sid)
        prev = state.get(tid)
        now = time.time()
        e = new_entry(subject)
        e["metadata"] = clean_meta(ti.get("metadata"))
        e["created_at"] = now
        if isinstance(prev, dict):
            e["blockedBy"] = str_list(prev.get("blockedBy"))
        state[tid] = e
        stamp_ready(state, now)
        save(sid, state)


def completion_text(state, done):
    ready = ready_ids(state)
    if not ready:
        return None
    newly = [t for t in ready if done in state[t].get("blockedBy", [])]
    order = newly + [t for t in ready if t not in newly]
    return ('Task #%s completed. Ready to dispatch now (no open blockers): %s. Dispatch ALL of them in ONE message: '
            'one Agent call per task, subagent_type "executor" (subagent_type "reviewer" for review tasks, "designer" '
            'for design and diagnosis tasks), each '
            'description naming its task as "· #<id>". '
            'Mark a task metadata {"dispatch": false} if it is yours or the user\'s, not an agent\'s.'
            % (done, ", ".join(fmt(state, t) for t in order))) + " " + pool_line(state)


def completion_record(sid, tid, e, p):
    """One line of the completion log, built from the entry after the update."""
    p = p if isinstance(p, dict) else {}
    rec = {"kind": "task",
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "session_id": sid,
            "cwd": p.get("cwd") or None,
            "task_id": tid,
            "subject": e.get("subject"),
            "owner": e.get("owner"),
            "metadata": e.get("metadata") or {},
            "agent_id": p.get("agent_id") or None,
            "agent_type": p.get("agent_type") or None,
            "rounds": [{"model": r.get("model"), "effort": r.get("effort")} for r in rounds_of(e)
                       if isinstance(r, dict)]}
    w = ready_wait(e)
    if w is not None:
        rec["ready_wait_sec"] = w  # dispatch time minus ready_at; absent when either is unknown
    return rec


def rounds_of(e):
    rounds = e.get("rounds")
    return rounds if isinstance(rounds, list) else []


def log_completion(rec):
    """Append one record to the completion log. Never raises: a failed write must not break the hook."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(COMPLETION_LOG)), exist_ok=True)
        with open(COMPLETION_LOG, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def post_update(sid, ti, main_agent, p=None):
    raw = ti.get("taskId")
    if raw in (None, ""):
        return None
    tid = str(raw)
    if tid.startswith("_"):
        return None  # hook bookkeeping (_autoclaims, _diagnoses), never a task
    status = ti.get("status")
    text = None
    record = None
    with Lock(sid):
        state = load(sid)
        if status == "deleted":
            state.pop(tid, None)
        else:
            e = state.get(tid)
            was_known = isinstance(e, dict)
            if not was_known:
                e = new_entry()
            old_status, old_owner = e.get("status"), e.get("owner")
            was_held = is_held(e)
            if status:
                e["status"] = str(status)
            if "owner" in ti:
                e["owner"] = ti["owner"] or None
            if ti.get("subject"):
                e["subject"] = str(ti["subject"])
            if ((status == "in_progress" and old_status != "in_progress")
                    or ("owner" in ti and e["owner"] != old_owner)):
                e["dispatched"] = False
            md = ti.get("metadata")
            if isinstance(md, dict):
                cur = dict(e.get("metadata") or {})
                for k, v in md.items():
                    if v is None:
                        cur.pop(k, None)
                    else:
                        cur[k] = v
                e["metadata"] = cur
            if was_held and not is_held(e):
                e.pop("ready_at", None)  # hold removed: ready again from now (stamp_ready below)
            if str_list(ti.get("addBlockedBy")):
                e.pop("ready_at", None)  # a new blocker: not ready until it clears (ready_at starts over)
            e["blockedBy"] = str_list((e.get("blockedBy") or []) + str_list(ti.get("addBlockedBy")))
            state[tid] = e
            if status == "completed" and (not was_known or old_status != "completed"):
                record = completion_record(sid, tid, e, p)
            for x in str_list(ti.get("addBlocks")):
                other = state.get(x)
                if not isinstance(other, dict):
                    other = new_entry()
                    state[x] = other
                other.pop("ready_at", None)  # a new blocker on it: ready_at starts over
                other["blockedBy"] = str_list((other.get("blockedBy") or []) + [tid])
        if main_agent and status == "completed":
            lr = state[tid].get("last_report")
            warn = None
            if isinstance(lr, dict) and lr.get("fail") is True:
                lr["hinted"] = True
                warn = ("Task #%s was marked completed but its last executor REPORT failed (%s); next ladder "
                        "step: %s. Reopen it if the failure was real." % (tid, report_what(lr), lr.get("step")))
            text = " ".join(x for x in (warn, completion_text(state, tid)) if x) or None
        stamp_ready(state, time.time())
        save(sid, state)
        if record:
            log_completion(record)
    return text


HINT_TOOLS = {"TaskUpdate", "TaskCreate", "Agent", "Task", "SendMessage"}


def report_hint(sid):
    """Main session, after a failing executor REPORT: one hint per failed run (last_report.hinted)."""
    with Lock(sid):
        state = load(sid)
        lines, changed = [], False
        for k, e in entries(state):
            lr = e.get("last_report")
            if isinstance(lr, dict) and lr.get("fail") is True and not lr.get("hinted"):
                lr["hinted"] = True
                changed = True
                lines.append("Executor REPORT for #%s failed: %s; next: %s." % (k, report_what(lr), lr.get("step")))
        if changed:
            save(sid, state)
    return " ".join(lines) or None


def dispatch_nudge(sid):
    state = load(sid)
    und = undispatched_ids(state)
    rdy = ready_ids(state)
    if not und and not rdy:
        return None
    parts = []
    if und:
        parts.append("Still not dispatched: " + ", ".join(
            fmt(state, t, " (in_progress, owner %s, no Agent call yet)" % state[t].get("owner")) for t in und))
    if rdy:
        parts.append("ready: " + ", ".join(fmt(state, t) for t in rdy))
    return "; ".join(parts) + ". Dispatch them now in one message, one Agent call each. " + pool_line(state)


AUTOCLAIM_TEXT = ("Auto-claimed task #%s for %s (gate state only; the TaskList UI still shows it pending "
                  "— no TaskUpdate needed until completion).")


def dispatch_post(sid, claim_rec):
    """PostToolUse Agent|Task: the auto-claim note for this call (claim_rec from launch_post), then the
    undispatched/ready nudge."""
    parts = []
    if claim_rec:
        parts.append(AUTOCLAIM_TEXT % (claim_rec.get("task"), claim_rec.get("subagent")))
    nudge = dispatch_nudge(sid)
    if nudge:
        parts.append(nudge)
    return " ".join(parts) or None


def agent_id_from(resp):
    """agentId of an Agent/Task launch: tool_response dict key 'agentId' (also nested), else the
    'agentId: <hex>' line of the launch text (string, or content blocks with a text field)."""
    if isinstance(resp, dict):
        v = resp.get("agentId")
        if isinstance(v, str) and v:
            return v
        for x in resp.values():
            if isinstance(x, (dict, list)):
                r = agent_id_from(x)
                if r:
                    return r
        text = resp.get("text") if isinstance(resp.get("text"), str) else None
    elif isinstance(resp, list):
        for x in resp:
            r = agent_id_from(x)
            if r:
                return r
        return None
    else:
        text = resp if isinstance(resp, str) else None
    if text:
        m = re.search(r"agentId:\s*([A-Za-z0-9_-]+)", text)
        if m:
            return m.group(1)
    return None


def task_for_agent(state, to):
    """The one task whose launch recorded agent_id or agent_name equal to `to`, else None."""
    hits = [k for k, e in entries(state) if to in (e.get("agent_id"), e.get("agent_name"))]
    return hits[0] if len(hits) == 1 else None


def post_sendmessage(sid, ti):
    """SendMessage resumes an existing run. `to` is an agentId or a name recorded at launch; an unknown `to`, or a
    task that is not in_progress, changes nothing. For the in_progress task the resumed run belongs to: it is marked
    dispatched and its run clock restarts (dispatched_at = now). The old finished_at is then earlier than the start,
    so the task is running again; the resumed run's SubagentStop sets finished_at again (finish_agent). PostToolUse
    runs only for a SendMessage that succeeded, so a failed send changes nothing."""
    to = ti.get("to")
    if not isinstance(to, str) or not to:
        return
    with Lock(sid):
        state = load(sid)
        k = task_for_agent(state, to)
        e = state.get(k) if k is not None else None
        if isinstance(e, dict) and e.get("status") == "in_progress":
            e["dispatched"] = True
            e["dispatched_at"] = time.time()
            save(sid, state)


def post(sid, tool, ti, resp, main_agent, p=None):
    if tool == "SendMessage":
        if main_agent:
            post_sendmessage(sid, ti)
        return None
    if tool == "TaskCreate":
        post_create(sid, ti, resp)
        return None
    if tool == "TaskUpdate":
        return post_update(sid, ti, main_agent, p)
    if tool in DISPATCH_TOOLS and main_agent:
        sub = str(ti.get("subagent_type") or DEFAULT_SUBAGENT)
        claim_rec = None
        if sub not in EXEMPT_TYPES and (sub in (EXECUTOR, REVIEWER, DESIGNER) or sub in load_model_gate()[0]):
            claim_rec = launch_post(sid, ti, (p or {}).get("tool_use_id"), resp, time.time(), sub)
        return dispatch_post(sid, claim_rec)
    return None


def agent_gate(sid, ti, tool_use_id, ts):
    """Main-session Agent|Task decision: None to allow, else (reason, log_line). Order: exempt types; reviewers and
    designers (model/effort rule, then a reviewer's diagnosis denial, then ownership and the diagnosis caps); otherwise
    the type gate, the model gate, then ownership. A refused call marks nothing."""
    subagent = str(ti.get("subagent_type") or DEFAULT_SUBAGENT)
    if subagent in EXEMPT_TYPES:
        return exempt_decision(subagent, ti.get("model"), ts, sid)
    if subagent in (REVIEWER, DESIGNER):
        if not opus_ok(ti):
            model, effort = ti.get("model"), ti.get("effort")
            return (REVIEWER_DENY % (subagent, model, effort),
                    "%s DENY Agent session=%s subagent=%s reviewer-model=%s effort=%s" % (
                        ts, sid[:36], subagent[:100], model, effort))
        denial = reviewer_diagnosis_denial(sid, ti) if subagent == REVIEWER else None
        if denial:
            return (denial, "%s DENY Agent session=%s subagent=%s diagnosis-reviewer" % (
                ts, sid[:36], subagent[:100]))
        res = dispatch_gate(sid, subagent, ti, tool_use_id)
        if res["diag_problem"]:
            return (res["diag_problem"], "%s DENY Agent session=%s subagent=%s diagnosis" % (
                ts, sid[:36], subagent[:100]))
        if res["diagnosis"]:
            log_completion(res["diagnosis"])
    else:
        allow_types, _ = load_model_gate()
        if not allowed_type(subagent, allow_types):
            return (TYPE_DENY % subagent[:100],
                    "%s DENY Agent session=%s subagent=%s model-gate=type" % (ts, sid[:36], subagent[:100]))
        bad = allow_types_decision(subagent, ti.get("model"), ts, sid)
        if bad:
            return bad
        raw = ti.get("model")
        omitted = raw in (None, "")
        resolved = "haiku" if omitted else str(raw).lower()
        requested = None if omitted or is_haiku(resolved) else resolved
        rnd = {"model": resolved, "effort": ti.get("effort") or None, "ts": utc_now()}
        res = dispatch_gate(sid, subagent, ti, tool_use_id, requested, rnd)
        if res["model_problem"]:
            return (res["model_problem"],
                    "%s DENY Agent session=%s subagent=%s model-gate=escalation model=%s" % (
                        ts, sid[:36], subagent[:100], resolved[:100]))
        if res["escalation"]:
            log_completion(res["escalation"])
    if res["ok"]:
        return None
    if res["pool"]:
        # the capacity refusal stands alone too: no ownership prefix, no blocker suffix
        return (res["pool"], "%s DENY Agent session=%s subagent=%s capacity=%s" % (
            ts, sid[:36], subagent[:100], res["pool"][:200]))
    if res["cap"]:
        # the cap refusal stands alone: no ownership prefix, no blocker suffix
        return (res["cap"], "%s DENY Agent session=%s subagent=%s" % (ts, sid[:36], subagent[:100]))
    return (deny_reason(subagent, res["note"]),
            "%s DENY Agent session=%s subagent=%s" % (ts, sid[:36], subagent[:100]))


def emit_deny(reason, log_line_text):
    log_line(log_line_text)
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason}}))


def ungated_agent_decision(sid, ti, ts):
    """CLAUDE_REQUIRE_TASK=0 path for Agent calls from the main session: no DAG ownership gate, round cap or
    task-based escalation proof. The type gate and the reviewer rule still apply, and only Haiku executors run
    (Sonnet and Opus are denied). A diagnosis is denied: it has no proof to check. None to allow, else (reason, log_line)."""
    subagent = str(ti.get("subagent_type") or DEFAULT_SUBAGENT)
    if subagent in EXEMPT_TYPES:
        return exempt_decision(subagent, ti.get("model"), ts, sid)
    if subagent in (REVIEWER, DESIGNER):
        if not opus_ok(ti):
            model, effort = ti.get("model"), ti.get("effort")
            return (REVIEWER_DENY % (subagent, model, effort),
                    "%s DENY Agent session=%s subagent=%s reviewer-model=%s effort=%s" % (
                        ts, sid[:36], subagent[:100], model, effort))
        denial = reviewer_diagnosis_denial(sid, ti) if subagent == REVIEWER else None
        if denial:
            return (denial, "%s DENY Agent session=%s subagent=%s diagnosis-reviewer" % (
                ts, sid[:36], subagent[:100]))
        named = task_ref(ti)
        if named is not None and is_diagnose_entry(load(sid).get(named)):
            return (DIAGNOSER_UNGATED, "%s DENY Agent session=%s subagent=%s diagnosis-ungated" % (
                ts, sid[:36], subagent[:100]))
        return None
    allow_types, _ = load_model_gate()
    if not allowed_type(subagent, allow_types):
        return (TYPE_DENY % subagent[:100],
                "%s DENY Agent session=%s subagent=%s model-gate=type" % (ts, sid[:36], subagent[:100]))
    bad = allow_types_decision(subagent, ti.get("model"), ts, sid)
    if bad:
        return bad
    raw = ti.get("model")
    if raw in (None, "") or is_haiku(raw):
        return None
    why = OPUS_DENY_TEXT if is_opus(raw) else "without the task gate only Haiku executors run"
    return ("Model %r denied with CLAUDE_REQUIRE_TASK=0: %s." % (raw, why),
            "%s DENY Agent session=%s subagent=%s model-gate=escalation model=%s" % (
                ts, sid[:36], subagent[:100], str(raw)[:100]))


def sendmessage_decision(sid, ti, ts):
    """PreToolUse SendMessage from the main session: None to allow, else (reason, log_line). `to` is denied when it
    is the agentId or name of a diagnosis task's run."""
    to = ti.get("to")
    if not isinstance(to, str) or not to:
        return None
    state = load(sid)
    k = task_for_agent(state, to)
    if k is not None and is_diagnose_entry(state.get(k)):
        return (DIAGNOSIS_SEND, "%s DENY SendMessage session=%s to=%s model-gate=diagnosis" % (
            ts, sid[:36], to[:100]))
    return None


def main():
    try:
        p = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        if not isinstance(p, dict):
            return
        event = p.get("hook_event_name", "")
        tool = p.get("tool_name", "")
        ti = p.get("tool_input") if isinstance(p.get("tool_input"), dict) else {}
        sid = p.get("session_id") or ""
        main_agent = not p.get("agent_id")
        if event == "PostToolUse":
            text = post(sid, tool, ti, p.get("tool_response"), main_agent, p)
            if main_agent and tool in HINT_TOOLS:
                text = " ".join(x for x in (text, report_hint(sid), report_preview(sid)) if x) or None
            sweep()
            if text:
                print(json.dumps({"hookSpecificOutput": {
                    "hookEventName": "PostToolUse", "additionalContext": text}}))
            return
        if event == "SubagentStop":
            agent_type = p.get("agent_type")
            finish_agent(sid, agent_type if isinstance(agent_type, str) else "", time.time(), p)
            return
        if event != "PreToolUse" or (tool not in GATED_TOOLS and tool != "SendMessage"):
            return
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        if tool == "SendMessage":
            # a diagnosis run is one-shot whatever the kill switches or exempt_env say; subagent messages are not gated
            decision = sendmessage_decision(sid, ti, ts) if main_agent else None
            if decision:
                emit_deny(decision[0], decision[1])
            return
        if tool in DISPATCH_TOOLS and not main_agent:
            if designer_explore_ok(p, ti):
                return  # a designer's Explore dispatch on Haiku: allowed, nothing claimed or recorded
            # exempt nothing: neither a kill switch nor an exempt_env session lets a subagent dispatch
            sub = str(ti.get("subagent_type") or DEFAULT_SUBAGENT)
            emit_deny(SUBAGENT_DENY, "%s DENY Agent session=%s subagent=%s subagent-dispatch" % (
                ts, sid[:36], sub[:100]))
            return
        if env_exempt():
            return  # session matched by exempt_env in the local harness config: exempt (local models, no gate)
        if not main_agent:
            return  # subagent TaskUpdate: unrestricted
        # CLAUDE_MAIN_WRITE lifts only the DAG gate (like the kill switch); the type and model gates still run
        main_write = os.environ.get("CLAUDE_MAIN_WRITE") == "1"
        killed = os.environ.get("CLAUDE_REQUIRE_TASK") == "0"
        if tool == "TaskUpdate":
            if killed or main_write:
                return  # kill switch or CLAUDE_MAIN_WRITE: the DAG ownership gate is off
            reason = check_task_update(sid, ti)
            if reason is None:
                return
            log_text = "%s DENY TaskUpdate session=%s reason=%s" % (ts, sid[:36], reason[:200])
        else:
            decision = ungated_agent_decision(sid, ti, ts) if (killed or main_write) else agent_gate(
                sid, ti, p.get("tool_use_id"), ts)
            if decision is None:
                return
            reason, log_text = decision
    except Exception:
        return  # fail open
    emit_deny(reason, log_text)


if __name__ == "__main__":
    main()
