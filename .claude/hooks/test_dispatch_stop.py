"""Tests for dispatch-stop.py (Stop hook). Each test runs the hook as a subprocess.

Run: C:/Python312/python.exe -m pytest .claude/hooks/test_dispatch_stop.py -q
"""

import json
import os
import subprocess
import sys
import time

import pytest

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dispatch-stop.py")
SID = "sess-1"
CLEARED = ("CLAUDE_DISPATCH_STOP", "CLAUDE_REQUIRE_TASK", "CLAUDE_MAIN_WRITE", "HARNESS_ROLE",
           "TASK_GATE_POOL_SIZE", "TASK_GATE_RUNNING_STALE_SEC", "CLAUDE_HARNESS_CONFIG",
           "TASK_GATE_STATE_DIR", "DISPATCH_STOP_LOG", "CLAUDE_LOCAL", "LOCAL_DISPATCH")


def task(status="pending", owner=None, subject="subj", blockedBy=None, metadata=None, **extra):
    e = {"status": status, "owner": owner, "subject": subject,
         "blockedBy": blockedBy or [], "metadata": metadata or {}}
    e.update(extra)
    return e


class Env:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.state_dir = tmp_path / "state"
        self.state_dir.mkdir()
        self.config = tmp_path / "harness.json"
        self.log = tmp_path / "dispatch-stop.log"

    def write_state(self, tasks, sid=SID):
        (self.state_dir / (sid + ".json")).write_text(json.dumps(tasks), encoding="utf-8")

    def write_config(self, data):
        self.config.write_text(json.dumps(data), encoding="utf-8")

    def run(self, payload=None, raw=None, extra=None):
        env = {k: v for k, v in os.environ.items() if k not in CLEARED}
        env["TASK_GATE_STATE_DIR"] = str(self.state_dir)
        env["CLAUDE_HARNESS_CONFIG"] = str(self.config)
        env["DISPATCH_STOP_LOG"] = str(self.log)
        env.update(extra or {})
        if raw is None:
            body = {"session_id": SID, "stop_hook_active": False, "transcript_path": "x"}
            body.update(payload or {})
            raw = json.dumps(body).encode("utf-8")
        proc = subprocess.run([sys.executable, "-I", HOOK], input=raw, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, timeout=30)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        return proc.stdout.decode("utf-8")


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def fresh(sec_ago=10):
    return time.time() - sec_ago


def blocked(out):
    if not out.strip():
        return None
    return json.loads(out)


def test_blocks_when_ready_and_free_slots(env):
    env.write_state({"1": task(subject="first task"), "2": task(subject="second task")})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "#1 first task" in out["reason"]
    assert "#2 second task" in out["reason"]
    assert "2 free slot(s) (0/8 running)" in out["reason"]
    assert env.log.exists()


def test_no_block_when_pool_full(env):
    env.write_config({"pool_size": 2})
    env.write_state({
        "1": task("in_progress", "executor", dispatched_at=fresh()),
        "2": task("in_progress", "executor", dispatched_at=fresh()),
        "3": task(subject="waiting"),
    })
    assert env.run() == ""


def test_k_limited_by_pool_headroom(env):
    # replaces test_k_limited_by_free_executors: the executors name list is gone, so the cap is P - R
    env.write_config({"pool_size": 2})
    env.write_state({
        "1": task("in_progress", "executor", dispatched_at=fresh()),
        "2": task(subject="a"), "3": task(subject="b"), "4": task(subject="c"),
    })
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "1 free slot(s) (1/2 running)" in out["reason"]
    assert "#2 a" in out["reason"]
    assert "#3" not in out["reason"]


def test_reviewer_owned_task_does_not_use_executor_slot(env):
    env.write_config({"pool_size": 1})
    env.write_state({"1": task("in_progress", "reviewer", dispatched_at=fresh(60)),
                     "2": task(subject="waiting")})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "1 free slot(s) (0/1 running)" in out["reason"]
    assert "#2 waiting" in out["reason"]


def test_designer_owned_task_does_not_use_executor_slot(env):
    env.write_config({"pool_size": 1})
    env.write_state({"1": task("in_progress", "designer", dispatched_at=fresh(60)),
                     "2": task(subject="waiting")})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "1 free slot(s) (0/1 running)" in out["reason"]
    assert "#2 waiting" in out["reason"]


def test_reason_names_executor_subagent_type(env):
    env.write_state({"1": task(subject="ready")})
    out = blocked(env.run())
    assert "one Agent call per ready task" in out["reason"]
    assert 'subagent_type "executor"' in out["reason"]
    assert '"reviewer" for review tasks' in out["reason"]
    assert '"designer" for design or diagnose tasks' in out["reason"]
    assert "· #<id>" in out["reason"]
    assert "free:" not in out["reason"]


def test_stale_running_not_counted(env):
    env.write_config({"pool_size": 1})
    env.write_state({
        "1": task("in_progress", "executor", dispatched_at=fresh(7200)),
        "2": task(subject="waiting"),
    })
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "(0/1 running)" in out["reason"]


def test_fresh_running_counted(env):
    env.write_config({"pool_size": 1})
    env.write_state({
        "1": task("in_progress", "executor", dispatched_at=fresh(60)),
        "2": task(subject="waiting"),
    })
    assert env.run() == ""


def test_finished_running_not_counted(env):
    env.write_config({"pool_size": 1})
    env.write_state({
        "1": task("in_progress", "executor", dispatched_at=fresh(60), finished_at=fresh(5)),
        "2": task(subject="waiting"),
    })
    out = blocked(env.run())
    assert out["decision"] == "block"


def test_dispatch_pending_counted(env):
    env.write_config({"pool_size": 1})
    env.write_state({
        "1": task("in_progress", "executor", dispatch_pending_at=fresh(10)),
        "2": task(subject="waiting"),
    })
    assert env.run() == ""


def test_stale_dispatch_pending_not_counted(env):
    env.write_config({"pool_size": 1})
    env.write_state({
        "1": task("in_progress", "executor", dispatch_pending_at=fresh(600)),
        "2": task(subject="waiting"),
    })
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "(0/1 running)" in out["reason"]


def test_blocked_by_open_blocker_not_ready(env):
    env.write_state({"1": task(subject="root"), "2": task(subject="child", blockedBy=["1"])})
    out = blocked(env.run())
    assert "#1 root" in out["reason"]
    assert "#2" not in out["reason"]


def test_completed_blocker_makes_task_ready(env):
    env.write_state({"1": task("completed", subject="done"),
                     "2": task(subject="child", blockedBy=["1"])})
    out = blocked(env.run())
    assert "#2 child" in out["reason"]
    assert "#1" not in out["reason"]


def test_dispatch_false_ignored(env):
    env.write_state({"1": task(subject="not executor work", metadata={"dispatch": False})})
    assert env.run() == ""


def test_stop_hook_active_still_blocks(env):
    # was: stop_hook_active silenced the hook; now the repeat counter bounds it (see the repeat-limit tests)
    env.write_state({"1": task(subject="ready")})
    assert blocked(env.run({"stop_hook_active": True}))["decision"] == "block"


def test_subagent_payload_silent(env):
    env.write_state({"1": task(subject="ready")})
    assert env.run({"agent_id": "agent-7"}) == ""


@pytest.mark.parametrize("var,val", [
    ("CLAUDE_DISPATCH_STOP", "0"),
    ("CLAUDE_REQUIRE_TASK", "0"),
    ("CLAUDE_MAIN_WRITE", "1"),
])
def test_kill_switches_silent(env, var, val):
    env.write_state({"1": task(subject="ready")})
    assert env.run(extra={var: val}) == ""


@pytest.mark.parametrize("var", ["CLAUDE_LOCAL", "LOCAL_DISPATCH"])
def test_local_mode_silent(env, var):
    env.write_state({"1": task(subject="ready")})
    assert env.run(extra={var: "1"}) == ""


def test_local_mode_blocks_without_flag(env):
    env.write_state({"1": task(subject="ready")})
    assert blocked(env.run())["decision"] == "block"


def test_exempt_env_match_silent(env):
    env.write_config({"exempt_env": {"HARNESS_ROLE": ["bot-*"]}})
    env.write_state({"1": task(subject="ready")})
    assert env.run(extra={"HARNESS_ROLE": "bot-3"}) == ""
    out = blocked(env.run(extra={"HARNESS_ROLE": "human"}))
    assert out["decision"] == "block"


def test_missing_state_file_silent(env):
    assert env.run() == ""


def test_unparseable_stdin_silent(env):
    env.write_state({"1": task(subject="ready")})
    assert env.run(raw=b"this is not json {{{") == ""


def test_pool_size_from_config(env):
    env.write_config({"pool_size": 1})
    env.write_state({"1": task("in_progress", "executor", dispatched_at=fresh()),
                     "2": task(subject="waiting")})
    assert env.run() == ""
    env.write_config({"pool_size": 4})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "(1/4 running)" in out["reason"]


def test_pool_size_from_env_overrides_config(env):
    env.write_config({"pool_size": 1})
    env.write_state({"1": task("in_progress", "executor", dispatched_at=fresh()),
                     "2": task(subject="waiting")})
    out = blocked(env.run(extra={"TASK_GATE_POOL_SIZE": "4"}))
    assert "(1/4 running)" in out["reason"]


def test_stale_sec_from_env(env):
    env.write_state({"1": task("in_progress", "executor", dispatched_at=fresh(120)),
                     "2": task(subject="waiting")})
    env.write_config({"pool_size": 1})
    assert env.run(extra={"TASK_GATE_RUNNING_STALE_SEC": "60"}) != ""
    assert env.run(extra={"TASK_GATE_RUNNING_STALE_SEC": "600"}) == ""


def test_no_ready_tasks_silent(env):
    env.write_state({"1": task("completed", subject="done")})
    assert env.run() == ""


def test_subject_truncated_to_80(env):
    env.write_state({"1": task(subject="x" * 200)})
    out = blocked(env.run())
    assert "#1 " + "x" * 80 + ";" in out["reason"] or "#1 " + "x" * 80 + "." in out["reason"]
    assert "x" * 81 not in out["reason"]


def test_numeric_ids_sorted(env):
    env.write_state({"10": task(subject="ten"), "2": task(subject="two")})
    out = blocked(env.run())
    assert out["reason"].index("#2 two") < out["reason"].index("#10 ten")


def test_pool_size_zero_falls_back_to_default(env):
    env.write_config({"pool_size": 0})
    env.write_state({"1": task(subject="ready")})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "(0/8 running)" in out["reason"]


def test_executors_config_key_is_ignored(env):
    # replaces test_empty_executors_list_falls_back_to_defaults: the executors key no longer exists
    env.write_config({"executors": ["alpha", "beta"]})
    env.write_state({"1": task(subject="ready"), "2": task(subject="other")})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "2 free slot(s) (0/8 running)" in out["reason"]
    assert "(free:" not in out["reason"]


@pytest.mark.parametrize("cfg", [
    {"executors": ["alpha", 3]},
    {"executors": ["alpha", ""]},
    {"executors": "alpha"},
    {"pool_size": True},
    {"pool_size": 2.5},
    {"pool_size": -2},
    {"running_stale_sec": True},
    {"running_stale_sec": 0},
    {"running_stale_sec": -5},
])
def test_malformed_config_values_fall_back_like_task_gate(env, cfg):
    env.write_config(cfg)
    env.write_state({"1": task(subject="ready")})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "(0/8 running)" in out["reason"]
    assert "(free:" not in out["reason"]


def test_string_pool_size_from_config_is_read(env):
    env.write_config({"pool_size": "3"})
    env.write_state({"1": task(subject="ready")})
    out = blocked(env.run())
    assert "(0/3 running)" in out["reason"]


def test_foreground_finish_after_dispatch_not_running(env):
    # Pre -> SubagentStop -> PostToolUse: dispatched_at at the launch, finished_at after it
    env.write_config({"pool_size": 1})
    env.write_state({"1": task("in_progress", "executor", dispatched_at=fresh(30), finished_at=fresh(20)),
                     "2": task(subject="waiting")})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "(0/1 running)" in out["reason"]


def test_redispatch_pending_newer_than_old_finish_running(env):
    env.write_config({"pool_size": 1})
    env.write_state({"1": task("in_progress", "executor", dispatched_at=fresh(600), finished_at=fresh(500),
                               dispatch_pending_at=fresh(5)),
                     "2": task(subject="waiting")})
    assert env.run() == ""


def test_pending_newer_than_dispatch_uses_120_window(env):
    env.write_config({"pool_size": 1})
    env.write_state({"1": task("in_progress", "executor", dispatched_at=fresh(300), dispatch_pending_at=fresh(150)),
                     "2": task(subject="waiting")})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "(0/1 running)" in out["reason"]
    env.write_state({"1": task("in_progress", "executor", dispatched_at=fresh(300), dispatch_pending_at=fresh(60)),
                     "2": task(subject="waiting")})
    assert env.run() == ""


def test_pending_older_than_dispatch_uses_stale_window(env):
    env.write_config({"pool_size": 1})
    env.write_state({"1": task("in_progress", "executor", dispatched_at=fresh(300), dispatch_pending_at=fresh(400)),
                     "2": task(subject="waiting")})
    assert env.run() == ""


def counter_path(env):
    return env.state_dir / (SID + ".stop.json")


def test_repeat_limit_passes_fourth_stop_and_logs_ignored(env):
    env.write_state({"1": task(subject="ready")})
    for n in (1, 2, 3):
        assert "(block %d of 3" % n in blocked(env.run({"stop_hook_active": True}))["reason"]
    assert env.run({"stop_hook_active": True}) == ""
    assert "ignored" in env.log.read_text(encoding="utf-8")
    assert env.run() == ""  # the limit holds for later stops until the ready set or a dispatch changes


def test_stop_max_repeats_from_config(env):
    env.write_config({"stop_max_repeats": 1})
    env.write_state({"1": task(subject="ready")})
    assert blocked(env.run())["decision"] == "block"
    assert env.run() == ""


def test_changed_ready_set_resets_counter(env):
    env.write_state({"1": task(subject="ready")})
    for _ in range(3):
        blocked(env.run())
    assert env.run() == ""
    env.write_state({"1": task(subject="ready"), "2": task(subject="also ready")})
    assert "(block 1 of 3" in blocked(env.run())["reason"]


def test_dispatch_between_stops_resets_counter(env):
    env.write_config({"pool_size": 3})
    env.write_state({"1": task(subject="ready"),
                     "2": task("in_progress", "executor", subject="running", dispatched_at=fresh(300))})
    for _ in range(3):
        blocked(env.run())
    assert env.run() == ""
    env.write_state({"1": task(subject="ready"),
                     "2": task("in_progress", "executor", subject="running", dispatched_at=fresh(5))})
    assert "(block 1 of 3" in blocked(env.run())["reason"]


def test_held_task_is_not_ready_until_hold_removed(env):
    env.write_state({"1": task(subject="parked", metadata={"hold": "waits for design"})})
    assert env.run() == ""
    env.write_state({"1": task(subject="parked", metadata={})})
    assert blocked(env.run())["decision"] == "block"


def test_block_text_names_hold_and_executor_dispatch(env):
    env.write_state({"1": task(subject="ready")})
    reason = blocked(env.run())["reason"]
    assert "metadata.hold" in reason
    assert 'subagent_type \"executor\"' in reason
    assert "status=in_progress" not in reason


def test_broken_counter_falls_back_to_once_rule(env):
    env.write_state({"1": task(subject="ready")})
    counter_path(env).write_text("{not json", encoding="utf-8")
    assert env.run({"stop_hook_active": True}) == ""  # fallback: a continued stop passes
    assert blocked(env.run())["decision"] == "block"  # not continued: blocks and rewrites the counter
    assert json.loads(counter_path(env).read_text(encoding="utf-8"))["repeats"] == 1


def test_unwritable_counter_falls_back_to_once_rule(env):
    env.write_state({"1": task(subject="ready")})
    counter_path(env).mkdir()  # cannot be read as a counter or replaced by one
    assert env.run({"stop_hook_active": True}) == ""
    assert blocked(env.run())["decision"] == "block"


def test_never_writes_the_task_state_file(env):
    env.write_state({"1": task(subject="ready")})
    before = (env.state_dir / (SID + ".json")).read_text(encoding="utf-8")
    blocked(env.run())
    assert (env.state_dir / (SID + ".json")).read_text(encoding="utf-8") == before


def test_block_log_carries_ready_wait_sec(env):
    env.write_state({"1": task(subject="ready", ready_at=fresh(60))})
    blocked(env.run())
    rec = json.loads(env.log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["ready_wait_sec"]["1"] >= 59


def finished_task(owner="executor", subject="finished work", **extra):
    """An in_progress task whose agent finished after its launch (finished(e) is true)."""
    return task("in_progress", owner, subject=subject, dispatched_at=fresh(60), finished_at=fresh(5), **extra)


@pytest.mark.parametrize("owner", ["executor", "designer", "reviewer"])
def test_finished_in_progress_task_blocks_for_any_owner(env, owner):
    env.write_state({"1": finished_task(owner)})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "#1 finished work (owner %s)" % owner in out["reason"]
    assert "no further notification will come" in out["reason"]
    assert "metadata.hold" in out["reason"]
    assert "(block 1 of 3 for this unclosed set)" in out["reason"]
    assert "free slot" not in out["reason"]
    assert "Executor pool" not in out["reason"]


@pytest.mark.parametrize("owner", ["executor", "designer", "reviewer"])
def test_still_running_task_does_not_block(env, owner):
    env.write_state({"1": task("in_progress", owner, dispatched_at=fresh(10))})
    assert env.run() == ""
    # a re-dispatch after an older finish is running again, not unclosed
    env.write_state({"1": task("in_progress", owner, dispatched_at=fresh(5), finished_at=fresh(60))})
    assert env.run() == ""


@pytest.mark.parametrize("extra", [
    {"metadata": {"hold": "waiting on the user"}},
    {"metadata": {"dispatch": False}},
])
def test_held_or_not_dispatched_finished_task_exempt(env, extra):
    env.write_state({"1": finished_task(**extra)})
    assert env.run() == ""


@pytest.mark.parametrize("diag_value", ["1", 1])
def test_open_diagnosis_exempts_finished_task(env, diag_value):
    env.write_state({"1": finished_task(),
                     "2": task("in_progress", "designer", subject="diagnose",
                               dispatched_at=fresh(10), metadata={"diagnoses": diag_value})})
    assert env.run() == ""


def test_pending_diagnosis_exempts_finished_task_but_is_itself_ready(env):
    env.write_state({"1": finished_task(),
                     "2": task(subject="diagnose", metadata={"diagnoses": "1"})})
    out = blocked(env.run())
    assert "#2 diagnose" in out["reason"]
    assert "Unclosed" not in out["reason"]


def test_completed_diagnosis_does_not_exempt(env):
    env.write_state({"1": finished_task(),
                     "2": task("completed", "designer", subject="diagnose", metadata={"diagnoses": "1"})})
    out = blocked(env.run())
    assert "#1 finished work (owner executor)" in out["reason"]


def test_hybrid_mode_blocks_on_unclosed_not_on_ready(env):
    env.write_state({"1": finished_task(), "2": task(subject="ready next")})
    out = blocked(env.run(extra={"LOCAL_DISPATCH": "subagents"}))
    assert "#1 finished work (owner executor)" in out["reason"]
    assert "#2" not in out["reason"]
    assert "free slot" not in out["reason"]


def test_hybrid_mode_ready_only_stays_silent(env):
    env.write_state({"1": task(subject="ready")})
    assert env.run(extra={"LOCAL_DISPATCH": "subagents"}) == ""


def test_claude_local_silences_unclosed(env):
    env.write_state({"1": finished_task()})
    assert env.run(extra={"CLAUDE_LOCAL": "1"}) == ""


def test_combined_reason_names_unclosed_and_ready(env):
    env.write_state({"1": finished_task(), "2": task(subject="ready next")})
    reason = blocked(env.run())["reason"]
    assert "#1 finished work (owner executor)" in reason
    assert "#2 ready next" in reason
    assert "no further notification will come" in reason
    assert "1 free slot(s) (0/8 running)" in reason
    assert "(block 1 of 3 for this ready set)" in reason
    assert "metadata.hold" in reason


def test_unclosed_repeat_limit_and_reset_on_change(env):
    t = time.time()
    done = task("in_progress", "executor", subject="done one", dispatched_at=t - 60, finished_at=t - 5)
    env.write_state({"1": done})
    for n in (1, 2, 3):
        assert "(block %d of 3 for this unclosed set)" % n in blocked(env.run({"stop_hook_active": True}))["reason"]
    assert env.run({"stop_hook_active": True}) == ""
    rec = json.loads(env.log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["ignored"].startswith("repeat limit")
    assert rec["unclosed"] == ["1"]
    assert env.run() == ""
    # a second unclosed task (older start, so the last dispatch start is unchanged) resets the counter
    second = task("in_progress", "reviewer", subject="second", dispatched_at=t - 120, finished_at=t - 100)
    env.write_state({"1": done, "2": second})
    assert "(block 1 of 3" in blocked(env.run())["reason"]


def test_old_format_counter_without_unclosed_key_is_accepted(env):
    env.write_state({"1": task(subject="ready")})
    counter_path(env).write_text(json.dumps({"ready": ["1"], "last": None, "repeats": 1}), encoding="utf-8")
    # not broken: the count continues (block 2 of 3) even though stop_hook_active is true
    assert "(block 2 of 3" in blocked(env.run({"stop_hook_active": True}))["reason"]
    assert json.loads(counter_path(env).read_text(encoding="utf-8"))["unclosed"] == []


def test_unclosed_ids_logged_on_block(env):
    env.write_state({"1": finished_task()})
    blocked(env.run())
    rec = json.loads(env.log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["unclosed"] == ["1"]
    assert "ignored" not in rec


TASK_GATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "task-gate.py")
RUN_AID = "ad131687c5a508974"


def gate_run(env, body):
    """One task-gate.py invocation on env's state dir (same session, same state file as dispatch-stop)."""
    e = {k: v for k, v in os.environ.items() if k not in CLEARED}
    e["TASK_GATE_STATE_DIR"] = str(env.state_dir)
    e["CLAUDE_HARNESS_CONFIG"] = str(env.config)
    e["TASK_GATE_LOG"] = str(env.tmp / "task-gate.log")
    e["TASK_GATE_COMPLETION_LOG"] = str(env.tmp / "completed-work.jsonl")
    e["TASK_GATE_AGENTS_DIR"] = str(env.tmp / "agents")
    body = dict({"session_id": SID}, **body)
    proc = subprocess.run([sys.executable, "-I", TASK_GATE], input=json.dumps(body).encode("utf-8"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=e, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return proc.stdout.decode("utf-8")


def test_sendmessage_resumes_run_clock_end_to_end(env):
    """task-gate then dispatch-stop on one state dir: a finished in_progress task blocks the stop; a SendMessage
    resumes its run (the stop is silent while it runs); the resumed run's SubagentStop blocks again."""
    (env.tmp / "agents").mkdir()
    (env.tmp / "agents" / "executor.md").write_text("---\nname: executor\nmodel: haiku\n---\nbody\n", encoding="utf-8")
    ti = {"description": "d · #1", "prompt": "p", "subagent_type": "executor", "run_in_background": True}
    gate_run(env, {"hook_event_name": "PostToolUse", "tool_name": "TaskCreate", "tool_use_id": "t0",
                   "tool_input": {"subject": "probe", "description": "d"},
                   "tool_response": {"task": {"id": "1", "subject": "probe", "description": "d"}}})
    gate_run(env, {"hook_event_name": "PostToolUse", "tool_name": "TaskUpdate", "tool_use_id": "t1",
                   "tool_input": {"taskId": "1", "status": "in_progress", "owner": "executor"},
                   "tool_response": {"success": True, "taskId": "1", "updatedFields": ["status", "owner"],
                                     "statusChange": {}}})
    assert gate_run(env, {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_use_id": "a1",
                          "tool_input": ti}) == ""
    gate_run(env, {"hook_event_name": "PostToolUse", "tool_name": "Agent", "tool_use_id": "a1",
                   "tool_input": ti, "tool_response": {"isAsync": True, "agentId": RUN_AID}})
    gate_run(env, {"hook_event_name": "SubagentStop", "agent_type": "executor", "agent_id": RUN_AID})
    assert blocked(env.run())["decision"] == "block"  # the run ended and nothing closed the task
    gate_run(env, {"hook_event_name": "PostToolUse", "tool_name": "SendMessage", "tool_use_id": "s1",
                   "tool_input": {"to": RUN_AID, "message": "report please", "summary": "s"},
                   "tool_response": {"success": True}})
    assert env.run() == ""  # the resumed run is running: nothing to report, no duplicate dispatch
    gate_run(env, {"hook_event_name": "SubagentStop", "agent_type": "executor", "agent_id": RUN_AID})
    out = blocked(env.run())
    assert out["decision"] == "block"
    assert "#1" in out["reason"]
