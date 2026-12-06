import json, os, shutil, subprocess, sys, tempfile, time, unittest

HOME = os.path.expanduser("~")
HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "task-gate.py")
DAY = 86400


def decision(r):
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else "allow"


class T(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.state = os.path.join(self.root, "state")
        self.log = os.path.join(self.root, "task-gate.log")
        self.clog = os.path.join(self.root, "completed-work.jsonl")
        self.agents = os.path.join(self.root, "agents")
        os.makedirs(self.agents)
        for name, model in [("executor", "haiku"), ("reviewer", "opus"), ("opus-custom", "opus")]:
            with open(os.path.join(self.agents, name + ".md"), "w", encoding="utf-8") as f:
                f.write("---\nname: %s\nmodel: %s\n---\nbody\n" % (name, model))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _run(self, raw, env=None):
        e = dict(os.environ)
        e.pop("CLAUDE_MAIN_WRITE", None)
        e.pop("HARNESS_TEST_ROLE", None)
        for var in ("TASK_GATE_POOL_SIZE", "TASK_GATE_RUNNING_STALE_SEC", "TASK_GATE_REQUIRE_BACKGROUND",
                    "LOCAL_DISPATCH"):
            e.pop(var, None)
        e["CLAUDE_HARNESS_CONFIG"] = os.path.join(self.root, "no-harness.json")  # never created: isolate from live config
        e["TASK_GATE_STATE_DIR"] = self.state
        e["TASK_GATE_LOG"] = self.log
        e["TASK_GATE_COMPLETION_LOG"] = self.clog
        e["TASK_GATE_AGENTS_DIR"] = self.agents
        e.update(env or {})
        r = subprocess.run([sys.executable, "-I", HOOK], input=raw, capture_output=True, text=True, env=e)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def pre(self, subagent="executor", sid="sA", tool="Agent", agent_id=None, env=None, omit_subagent=False, ti_extra=None, tuid="toolu_x", omit_bg=False, tid=1, agent_type=None):
        ti = {"description": "d · #%s" % tid, "prompt": "p", "run_in_background": False}
        if not omit_subagent:
            ti["subagent_type"] = subagent
        ti.update(ti_extra or {})
        if omit_bg:  # the run_in_background key left out entirely (counts as foreground)
            ti.pop("run_in_background", None)
        p = {"session_id": sid, "hook_event_name": "PreToolUse", "tool_name": tool,
             "tool_input": ti, "tool_use_id": tuid, "cwd": self.root}
        if agent_id:
            p["agent_id"] = agent_id
        if agent_type:
            p["agent_type"] = agent_type
        return self._run(json.dumps(p), env)

    def post(self, tool, ti, resp, sid="sA", env=None, extra=None):
        p = {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": tool,
             "tool_input": ti, "tool_response": resp, "tool_use_id": "toolu_y", "cwd": self.root}
        p.update(extra or {})
        return self._run(json.dumps(p), env)

    def create(self, tid, sid="sA"):
        return self.post("TaskCreate", {"subject": "probe", "description": "d"},
                         {"task": {"id": str(tid), "subject": "probe", "description": "d"}}, sid)

    def update(self, tid, sid="sA", **fields):
        ti = {"taskId": str(tid)}
        ti.update(fields)
        return self.post("TaskUpdate", ti, {"success": True, "taskId": str(tid),
                                            "updatedFields": list(fields), "statusChange": {}}, sid)

    def clog_lines(self):
        if not os.path.exists(self.clog):
            return []
        with open(self.clog, encoding="utf-8") as f:
            return [json.loads(x) for x in f.read().splitlines()]

    def log_text(self):
        if not os.path.exists(self.log):
            return ""
        with open(self.log, encoding="utf-8") as f:
            return f.read()

    # 1
    def test_01_no_tasks_denied_with_shape_and_log(self):
        r = self.pre("executor")
        out = json.loads(r.stdout)
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertIn('No task to run this "executor" dispatch on', hso["permissionDecisionReason"])
        self.assertIn("DENY", self.log_text())
        self.assertIn("subagent=executor", self.log_text())

    # 2
    def test_02_unnamed_executor_dispatch_denied(self):
        # an executor dispatch must name its task with "· #<id>"; an unnamed one is denied even with a pending task
        self.create(1)
        r = self.pre("executor", ti_extra={"description": "d"})
        self.assertEqual(decision(r), "deny")
        self.assertIn('· #<id>', json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    # 3
    def test_03_in_progress_task_allowed_once_then_running(self):
        # ownership is per task id: the claimed task dispatches once; a second dispatch naming it waits for its report
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor").stdout, "")
        self.assertEqual(decision(self.pre("executor")), "deny")

    # 4
    def test_04_completed_owner_denied(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.update(1, status="completed")
        self.assertEqual(decision(self.pre("executor")), "deny")

    # 5
    def test_05_deleted_owner_denied(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.update(1, status="deleted")
        self.assertEqual(decision(self.pre("executor")), "deny")

    # 6
    def test_06_unknown_taskid_update_allowed(self):
        self.update(9, status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre("executor", tid=9)), "allow")

    # 7
    def test_07_missing_subagent_type_defaults_to_general_purpose(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        r = self.pre(omit_subagent=True)
        self.assertEqual(decision(r), "deny")
        self.assertIn("is not allowed from the main session", json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_07b_missing_subagent_type_denied_for_other_owner(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre(omit_subagent=True)), "deny")

    # 8
    def test_08_sessions_are_isolated(self):
        self.create(1, sid="sA")
        self.update(1, sid="sA", status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre("executor", sid="sA")), "allow")
        self.assertEqual(decision(self.pre("executor", sid="sB")), "deny")

    # 9
    def test_09_subagent_agent_dispatch_denied(self):
        self.assertEqual(decision(self.pre("executor", agent_id="agent-123")), "deny")

    # 10
    def _exempt_cfg(self):
        path = os.path.join(self.root, "exempt.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"exempt_env": {"HARNESS_TEST_ROLE": ["bot", "bot-*"]}}, f)
        return {"CLAUDE_HARNESS_CONFIG": path}

    def test_10_exempt_env_roles_exempt(self):
        cfg = self._exempt_cfg()
        for role in ["bot", "bot-worker"]:
            self.assertEqual(decision(self.pre("executor", env=dict(cfg, HARNESS_TEST_ROLE=role))), "allow", role)

    def test_10b_other_roles_denied(self):
        cfg = self._exempt_cfg()
        for role in ["Bot-worker", "xbot-worker", "bots", ""]:
            self.assertEqual(decision(self.pre("executor", env=dict(cfg, HARNESS_TEST_ROLE=role))), "deny", repr(role))
        self.assertEqual(decision(self.pre("executor", env=cfg)), "deny", "unset")

    def test_10c_no_config_no_exemption(self):
        self.assertEqual(decision(self.pre("executor", env={"HARNESS_TEST_ROLE": "bot"})), "deny")

    # 11
    def test_11_main_write_exempt(self):
        # CLAUDE_MAIN_WRITE lifts the DAG gate only: a haiku executor passes, the type gate still denies general-purpose
        mw = {"CLAUDE_MAIN_WRITE": "1"}
        self.assertEqual(decision(self.pre("executor", env=mw)), "allow")
        self.assertEqual(decision(self.pre("executor", env=mw, ti_extra={"model": "haiku"})), "allow")
        self.assertEqual(decision(self.pre("executor", env=mw, ti_extra={"model": "opus"})), "deny")
        r = self.pre("general-purpose", env=mw)
        self.assertEqual(decision(r), "deny")
        self.assertIn("is not allowed from the main session", json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    # 11b
    def test_11b_main_write_opus_and_sonnet_executor_denied(self):
        mw = {"CLAUDE_MAIN_WRITE": "1"}
        for model in ["opus", "opus[1m]", "us.anthropic.claude-opus-5-5", "sonnet"]:
            self.assertEqual(decision(self.pre("executor", env=mw, ti_extra={"model": model})), "deny", model)
        self.assertIn("model-gate=escalation", self.log_text())

    # 12
    def test_12_garbage_and_empty_stdin_fail_open(self):
        for raw in ["not json", ""]:
            r = self._run(raw)
            self.assertEqual(r.stdout, "", repr(raw))

    # 13
    def test_13_text_fallback_task_id(self):
        self.post("TaskCreate", {"subject": "probe", "description": "d"}, "Task #3 created successfully")
        self.update(3, status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre("executor", tid=3)), "allow")

    # 14
    def test_14_task_tool_gated(self):
        self.assertEqual(decision(self.pre("executor", tool="Task")), "deny")

    # 15
    def test_15_stale_state_removed_fresh_kept(self):
        os.makedirs(self.state, exist_ok=True)
        stale = os.path.join(self.state, "stale.json")
        with open(stale, "w", encoding="utf-8") as f:
            json.dump({"1": {"status": "pending", "owner": None, "subject": "old"}}, f)
        old = time.time() - 20 * DAY
        os.utime(stale, (old, old))
        self.create(1, sid="fresh")
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(os.path.join(self.state, "fresh.json")))

    # 16
    def test_16_no_tmp_leftovers(self):
        self.create(1)
        for i in range(2, 8):
            self.update(1, status="in_progress", owner="X%d" % i)
        leftovers = [n for n in os.listdir(self.state) if n.startswith(".tmp-")]
        self.assertEqual(leftovers, [])
        self.assertTrue(os.path.exists(os.path.join(self.state, "sA.json")))

    # ---- DAG helpers ----
    def pre_update(self, tid, sid="sA", agent_id=None, env=None, **fields):
        ti = {"taskId": str(tid)}
        ti.update(fields)
        p = {"session_id": sid, "hook_event_name": "PreToolUse", "tool_name": "TaskUpdate",
             "tool_input": ti, "tool_use_id": "toolu_w", "cwd": self.root}
        if agent_id:
            p["agent_id"] = agent_id
        return self._run(json.dumps(p), env)

    def post_agent(self, subagent="executor", sid="sA"):
        return self.post("Agent", {"description": "d", "prompt": "p", "subagent_type": subagent},
                         {}, sid)

    def ctx(self, r):
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def sA_state(self, sid="sA"):
        with open(os.path.join(self.state, sid + ".json"), encoding="utf-8") as f:
            return json.load(f)

    # 17
    def test_17_cycle_edges_denied_and_addblocks_direction_checked(self):
        self.create(1)
        self.create(2)
        self.assertEqual(decision(self.pre_update(2, addBlockedBy=["1"])), "allow")
        self.update(2, addBlockedBy=["1"])
        self.assertEqual(self.sA_state()["2"]["blockedBy"], ["1"])
        r = self.pre_update(1, addBlockedBy=["2"])
        self.assertEqual(decision(r), "deny")
        self.assertIn("Edge #1 blockedBy #2 would create a cycle #1 -> #2 -> #1", json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(decision(self.pre_update(1, addBlockedBy=["1"])), "deny")
        # addBlocks on 2 means "1 blockedBy 2": a cycle
        self.assertEqual(decision(self.pre_update(2, addBlocks=["1"])), "deny")
        # addBlocks on 1 means "2 blockedBy 1": already the case, no cycle
        self.assertEqual(decision(self.pre_update(1, addBlocks=["2"])), "allow")
        # subagent payloads are never gated
        self.assertEqual(decision(self.pre_update(1, agent_id="agent-9", addBlockedBy=["2"])), "allow")
        # a denied call is not recorded
        self.assertEqual(self.sA_state().get("1", {}).get("blockedBy", []), [])

    # 18
    def test_18_in_progress_on_blocked_task_denied_until_blocker_completed(self):
        self.create(1)
        self.create(2)
        self.update(2, addBlockedBy=["1"])
        r = self.pre_update(2, status="in_progress", owner="executor")
        self.assertEqual(decision(r), "deny")
        self.assertIn("Task #2 is blocked by open task(s) #1", json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        self.update(1, status="completed")
        self.assertEqual(decision(self.pre_update(2, status="in_progress", owner="executor")), "allow")

    # 19
    def test_19_completion_nudge_lists_newly_unblocked_and_skips_dispatch_false(self):
        for i in (1, 2, 3):
            self.create(i)
        self.update(2, addBlockedBy=["1"])
        self.update(3, addBlockedBy=["1"])
        text = self.ctx(self.update(1, status="completed"))
        self.assertIn("Task #1 completed", text)
        self.assertIn('#2 "probe"', text)
        self.assertIn('#3 "probe"', text)
        # second session: task 3 opts out of dispatch
        self.create(1, sid="sD")
        self.create(2, sid="sD")
        self.create(3, sid="sD")
        self.update(2, sid="sD", addBlockedBy=["1"])
        self.update(3, sid="sD", addBlockedBy=["1"])
        self.update(3, sid="sD", metadata={"dispatch": False})
        text = self.ctx(self.update(1, sid="sD", status="completed"))
        self.assertIn('#2 "probe"', text)
        self.assertNotIn('#3 "probe"', text)

    # 20
    def test_20_two_executor_tasks_run_concurrently(self):
        # ownership is per task id, not per agent type: two in_progress executor tasks dispatch side by side
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        self.update(2, status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre("executor", tid=1)), "allow")
        self.assertEqual(decision(self.pre("executor", tid=2)), "allow")
        self.assertEqual(decision(self.pre("executor", tid=2)), "deny")  # #2 is running: its report is pending

    # 21
    def test_21_agent_nudge_lists_undispatched_and_ready_then_goes_quiet(self):
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        text = self.ctx(self.post_agent("executor"))
        self.assertIn('Still not dispatched: #1 "probe" (in_progress, owner executor, no Agent call yet)', text)
        self.assertIn("ready: #2", text)
        self.update(2, metadata={"dispatch": False})
        self.assertEqual(decision(self.pre("executor")), "allow")
        self.assertEqual(self.post_agent("executor").stdout, "")

    # 22
    def test_22_malformed_payloads_fail_open(self):
        for raw in ["[1,2]", "null", '{"hook_event_name":"PreToolUse","tool_name":"TaskUpdate","tool_input":"oops","session_id":"sA"}']:
            r = self._run(raw)
            self.assertEqual(r.stdout, "", raw)

    # 23
    def test_23_old_format_state_still_works(self):
        os.makedirs(self.state, exist_ok=True)
        old = {"1": {"status": "pending", "owner": None, "subject": "a"},
               "2": {"status": "in_progress", "owner": "executor", "subject": "b"}}
        with open(os.path.join(self.state, "sA.json"), "w", encoding="utf-8") as f:
            json.dump(old, f)
        self.assertEqual(decision(self.pre("executor", tid=2, ti_extra={"run_in_background": True})), "allow")
        self.assertIs(self.sA_state()["2"]["dispatched"], True)
        self.assertEqual(decision(self.pre_update(1, addBlockedBy=["2"])), "allow")
        self.update(1, addBlockedBy=["2"])
        self.assertEqual(self.sA_state()["1"]["blockedBy"], ["2"])
        self.assertIn("#1", self.ctx(self.update(2, status="completed")))

    # 24
    def test_24_stale_lock_removed_and_no_lock_left_behind(self):
        os.makedirs(self.state, exist_ok=True)
        lock = os.path.join(self.state, "sA.lock")
        open(lock, "w").close()
        old = time.time() - 30
        os.utime(lock, (old, old))
        self.create(1)
        self.assertEqual(self.sA_state()["1"]["status"], "pending")
        self.assertFalse(os.path.exists(lock))

    # 25
    def test_25_exempt_subagent_types_allowed_without_task(self):
        for sub in ["web-fetch", "Explore"]:
            r = self.pre(sub, ti_extra={"model": "haiku"})
            self.assertEqual(decision(r), "allow", sub)
            self.assertEqual(r.stdout, "", sub)

    def test_25b_exempt_type_omitted_model_denied(self):
        for sub in ["web-fetch", "Explore"]:
            r = self.pre(sub)
            self.assertEqual(decision(r), "deny", sub)
            self.assertIn('model: "haiku"', json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"], sub)

    # 26
    def test_26_require_task_kill_switch_allows_agent(self):
        self.assertEqual(self.pre("executor", env={"CLAUDE_REQUIRE_TASK": "0"}).stdout, "")

    # 27
    def test_27_require_task_kill_switch_still_records(self):
        self.post("TaskCreate", {"subject": "probe", "description": "d"},
                  {"task": {"id": "1", "subject": "probe", "description": "d"}},
                  env={"CLAUDE_REQUIRE_TASK": "0"})
        self.assertEqual(self.sA_state()["1"]["status"], "pending")
        self.assertEqual(self.sA_state()["1"]["subject"], "probe")


    # ---- completion log ----
    def test_28_completion_log_one_line_per_real_transition(self):
        self.post("TaskCreate", {"subject": "Do X", "description": "d"},
                  {"task": {"id": "1", "subject": "Do X", "description": "d"}})
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.clog_lines(), [])
        self.update(1, status="completed")
        lines = self.clog_lines()
        self.assertEqual(len(lines), 1)
        rec = lines[0]
        self.assertEqual(set(rec), {"kind", "ts", "session_id", "cwd", "task_id", "subject",
                                    "owner", "metadata", "agent_id", "agent_type", "rounds"})
        self.assertEqual(rec["rounds"], [])
        self.assertEqual(rec["kind"], "task")
        self.assertRegex(rec["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(rec["session_id"], "sA")
        self.assertEqual(rec["cwd"], self.root)
        self.assertEqual(rec["task_id"], "1")
        self.assertEqual(rec["subject"], "Do X")
        self.assertEqual(rec["owner"], "executor")
        self.assertEqual(rec["metadata"], {})
        self.assertIsNone(rec["agent_id"])
        self.assertIsNone(rec["agent_type"])
        # already completed: no new line
        self.update(1, status="completed")
        self.assertEqual(len(self.clog_lines()), 1)
        # the raw file is newline-terminated utf-8 JSON lines
        with open(self.clog, "rb") as f:
            raw = f.read()
        self.assertTrue(raw.endswith(b"\n") and not raw.endswith(b"\r\n"))

    def test_29_untracked_task_completed_counts_as_transition(self):
        self.update(7, status="completed")
        lines = self.clog_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["task_id"], "7")
        self.assertIsNone(lines[0]["subject"])
        self.assertIsNone(lines[0]["owner"])

    def test_30_subagent_completion_records_agent_fields(self):
        self.create(1)
        self.post("TaskUpdate", {"taskId": "1", "status": "completed"},
                  {"success": True, "taskId": "1", "updatedFields": ["status"], "statusChange": {}},
                  extra={"agent_id": "a1", "agent_type": "x"})
        lines = self.clog_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["agent_id"], "a1")
        self.assertEqual(lines[0]["agent_type"], "x")

    def test_31_unwritable_completion_log_fails_open_state_still_updates(self):
        blocker = os.path.join(self.root, "blocker")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("I am a file")
        bad = os.path.join(blocker, "completed-work.jsonl")
        self.create(1)
        r = self.post("TaskUpdate", {"taskId": "1", "status": "completed"},
                      {"success": True, "taskId": "1", "updatedFields": ["status"], "statusChange": {}},
                      env={"TASK_GATE_COMPLETION_LOG": bad})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.sA_state()["1"]["status"], "completed")
        self.assertFalse(os.path.exists(self.clog))

    def test_32_completion_nudge_still_printed_with_log_enabled(self):
        self.create(1)
        self.create(2)
        text = self.ctx(self.update(1, status="completed"))
        self.assertIn("Task #1 completed", text)
        self.assertIn('#2 "probe"', text)
        self.assertEqual(len(self.clog_lines()), 1)




class SendMessageTracking(T):
    AID = "ad131687c5a508974"

    def launch(self, sub="executor", name=None, resp=None, tid=1):
        ti = {"description": "d · #%d" % tid, "prompt": "p", "subagent_type": sub}
        if name:
            ti["name"] = name
        resp = resp if resp is not None else {"isAsync": True, "status": "async_launched", "agentId": self.AID}
        return self.post("Agent", ti, resp)

    def send(self, to, sid="sA"):
        return self.post("SendMessage", {"to": to, "message": "m", "summary": "s"}, {"success": True}, sid)

    def state_of(self, sid="sA"):
        with open(os.path.join(self.state, sid + ".json"), encoding="utf-8") as f:
            return json.load(f)

    def setup_undispatched(self):
        """Task 1 in progress, launched as run AID; its owner set to reviewer and back clears dispatched -> nag."""
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.pre("executor")
        self.launch()
        self.update(1, owner="reviewer")
        self.update(1, owner="executor")

    def test_agent_dispatch_recorded(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.pre("executor")
        self.launch(name="nm")
        st = self.state_of()["1"]
        self.assertEqual((st["agent_id"], st["agent_name"]), (self.AID, "nm"))

    def test_agent_id_in_text_response(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.pre("executor")
        self.launch(resp=[{"type": "text", "text": "Async agent launched.\nagentId: %s (internal)" % self.AID}])
        self.assertEqual(self.state_of()["1"]["agent_id"], self.AID)

    def test_sendmessage_marks_dispatched_and_nag_disappears(self):
        self.setup_undispatched()
        self.assertIn("Still not dispatched: #1", self.launch().stdout)
        self.send(self.AID)
        self.assertTrue(self.state_of()["1"]["dispatched"])
        self.assertNotIn("Still not dispatched", self.launch().stdout)

    def test_sendmessage_by_name(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.launch(name="nm")
        self.update(1, status="in_progress", owner="executor")  # no reset: same status
        self.update(1, owner="reviewer")  # an owner change clears dispatched
        self.update(1, owner="executor")
        self.assertFalse(self.state_of()["1"]["dispatched"])
        self.send("nm")
        self.assertTrue(self.state_of()["1"]["dispatched"])

    def test_sendmessage_by_type_name_changes_nothing(self):
        # only the agentId or name a launch recorded identifies a run; the subagent type name does not
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.send("executor")
        self.assertFalse(self.state_of()["1"]["dispatched"])

    def stop_run(self, sid="sA"):
        """SubagentStop of the run AID (the executor's run ended)."""
        return self._run(json.dumps({"session_id": sid, "hook_event_name": "SubagentStop",
                                     "agent_type": "executor", "agent_id": self.AID}))

    def is_finished_1(self, sid="sA"):
        """_hooklib.is_finished (dispatch-stop's rule) for task 1."""
        if os.path.dirname(HOOK) not in sys.path:
            sys.path.insert(0, os.path.dirname(HOOK))
        import _hooklib
        return _hooklib.is_finished(self.state_of(sid)["1"])

    def test_sendmessage_restarts_run_clock_of_finished_task(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.pre("executor")
        self.launch()
        self.stop_run()
        self.assertTrue(self.is_finished_1())
        self.send(self.AID)  # the resumed run is running again
        self.assertFalse(self.is_finished_1())
        st = self.state_of()["1"]
        self.assertGreater(st["dispatched_at"], st["finished_at"])
        self.stop_run()  # the resumed run's SubagentStop sets finished_at again
        self.assertTrue(self.is_finished_1())
        st = self.state_of()["1"]
        self.assertGreater(st["finished_at"], st["dispatched_at"])

    def test_sendmessage_to_completed_or_unmatched_run_changes_no_timestamps(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.pre("executor")
        self.launch()
        self.stop_run()
        self.update(1, status="completed")
        before = self.state_of()
        self.send(self.AID)  # matched, but its task is completed
        self.send("no-such-run")  # matches no task
        self.assertEqual(self.state_of(), before)

    def test_sendmessage_unknown_target_changes_nothing(self):
        self.setup_undispatched()
        before = self.state_of()
        self.send("zzz-unknown")
        self.assertEqual(self.state_of(), before)
        self.assertFalse(self.state_of()["1"]["dispatched"])

    def test_sendmessage_other_executor_untouched(self):
        self.setup_undispatched()
        self.create(3)
        self.update(3, status="in_progress", owner="executor")
        self.send(self.AID)
        st = self.state_of()
        self.assertTrue(st["1"]["dispatched"])
        self.assertFalse(st["3"]["dispatched"])


    # ---- reviewer model/effort gate ----
    def reviewer_setup(self, owner="reviewer", sid="sA", tid=1):
        self.create(tid, sid=sid)
        self.update(tid, sid=sid, status="in_progress", owner=owner)

    def test_30_reviewer_non_opus_model_denied_and_not_marked_dispatched(self):
        self.reviewer_setup()
        r = self.pre("reviewer", ti_extra={"model": "haiku"})
        self.assertEqual(decision(r), "deny")
        reason = json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("Opus", reason)
        self.assertIn("got model='haiku'", reason)
        self.assertIn("DENY Agent", self.log_text())
        self.assertIn("subagent=reviewer reviewer-model=haiku effort=None", self.log_text())
        # the denial marked nothing dispatched, so the owner is still listed as undispatched
        self.assertIs(self.sA_state()["1"]["dispatched"], False)
        self.assertIn("Still not dispatched: #1", self.ctx(self.post_agent("reviewer")))

    def test_31_reviewer_model_rules(self):
        # each case runs in its own session: allowed reviewers stay running until their report, and at most 3 may run
        n = 0
        for model in [None, "", "opus", "Opus", "claude-opus-5-5"]:
            n += 1
            sid = "r%d" % n
            self.reviewer_setup(sid=sid)
            extra = {} if model is None else {"model": model}
            self.assertEqual(decision(self.pre("reviewer", sid=sid, ti_extra=extra)), "allow", repr(model))
        for model in ["sonnet", "Sonnet", "claude-sonnet-5", "haiku", "claude-haiku-5-5", "opus-4"]:
            n += 1
            sid = "r%d" % n
            self.reviewer_setup(sid=sid)
            r = self.pre("reviewer", sid=sid, ti_extra={"model": model})
            self.assertEqual(decision(r), "deny", model)
            self.assertIn("Opus", json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_32_reviewer_effort_rules(self):
        n = 0
        for effort in ["medium", "low", "Low"]:
            n += 1
            sid = "e%d" % n
            self.reviewer_setup(sid=sid)
            self.assertEqual(decision(self.pre("reviewer", sid=sid, ti_extra={"effort": effort})), "deny", effort)
        for effort in ["high", "xhigh", "max"]:
            n += 1
            sid = "e%d" % n
            self.reviewer_setup(sid=sid)
            self.assertEqual(decision(self.pre("reviewer", sid=sid, ti_extra={"effort": effort})), "allow", effort)
        n += 1
        self.reviewer_setup(sid="e%d" % n)
        self.assertEqual(decision(self.pre("reviewer", sid="e%d" % n)), "allow")

    def test_33_opus_reviewer_with_haiku_denied(self):
        self.reviewer_setup(owner="reviewer")
        self.assertEqual(decision(self.pre("reviewer", ti_extra={"model": "haiku"})), "deny")
        self.assertEqual(decision(self.pre("reviewer", ti_extra={"model": "opus"})), "allow")

    def test_34_executor_haiku_medium_unchanged(self):
        self.reviewer_setup(owner="executor")
        self.assertEqual(decision(self.pre("executor", ti_extra={"model": "haiku", "effort": "medium"})), "allow")
        self.reviewer_setup(owner="executor", tid=2)
        self.assertEqual(decision(self.pre("executor", tid=2, ti_extra={"model": "haiku"})), "allow")

    def test_35_reviewer_dispatch_from_subagent_denied(self):
        self.reviewer_setup()
        r = self.pre("reviewer", agent_id="agent-7", ti_extra={"model": "haiku", "effort": "low"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Subagents may not dispatch agents",
                      json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_36_reviewer_rule_runs_only_after_ownership_gate_passes_otherwise(self):
        # no task named in progress: the "No task to run this" denial still applies to an allowed model
        r = self.pre("reviewer")
        self.assertIn('No task to run this "reviewer" dispatch on',
                      json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])

    # ---- auto-claim: one Agent call claims the ready task it names ----
    def agent_post(self, ti, tool_use_id, sid="sA"):
        return self.post("Agent", dict({"prompt": "p", "subagent_type": "executor"}, **ti), {}, sid,
                         extra={"tool_use_id": tool_use_id})

    def test_40_autoclaim_from_description(self):
        self.create(3)
        self.assertEqual(self.pre("executor", ti_extra={"description": "Qorvax · #3 fix"}).stdout, "")
        e = self.sA_state()["3"]
        self.assertEqual((e["status"], e["owner"], e["dispatched"]), ("in_progress", "executor", True))
        self.assertIs(e["metadata"]["auto_claimed"], True)

    def test_41_prompt_is_never_read_for_the_task_ref(self):
        self.create(7)
        r = self.pre("executor", ti_extra={"description": "no ref", "prompt": "work on task #7 now"})
        self.assertEqual(decision(r), "deny")
        self.assertEqual(self.sA_state()["7"]["status"], "pending")

    def test_41b_only_middle_dot_or_task_forms_claim(self):
        self.create(5)
        self.create(10)
        self.assertEqual(decision(self.pre("executor", ti_extra={"description": "review PR #5"})), "deny")
        self.assertEqual(self.sA_state()["5"]["status"], "pending")
        self.assertEqual(self.pre("executor", ti_extra={"description": "Qorvax Tel \u00b7 #10 fixes",
                                                        "run_in_background": True}).stdout, "")
        self.assertEqual(self.sA_state()["10"]["owner"], "executor")

    def test_41c_task_form_is_case_insensitive(self):
        self.create(10)
        self.assertEqual(self.pre("executor", ti_extra={"description": "Task #10 fixes",
                                                        "run_in_background": True}).stdout, "")
        self.assertEqual(self.sA_state()["10"]["owner"], "executor")

    def test_42_autoclaim_denied_with_reason_when_blocked(self):
        self.create(1)
        self.create(2)
        self.create(3)
        self.update(3, addBlockedBy=["1", "2"])
        r = self.pre("executor", ti_extra={"description": "task #3"})
        self.assertEqual(decision(r), "deny")
        reason = json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("Auto-claim of #3 failed: #3 is blocked by #1, #2.", reason)
        e = self.sA_state()["3"]
        self.assertEqual((e["status"], e["owner"]), ("pending", None))

    def test_43_autoclaim_denied_when_owned_by_someone_else(self):
        self.create(1)
        self.update(1, owner="reviewer")
        r = self.pre("executor", ti_extra={"description": "task #1"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Auto-claim of #1 failed: #1 is owned by reviewer.",
                      json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(self.sA_state()["1"]["owner"], "reviewer")

    def test_44_autoclaim_denied_when_dispatch_false(self):
        self.create(1)
        self.update(1, metadata={"dispatch": False})
        r = self.pre("executor", ti_extra={"description": "task #1"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Auto-claim of #1 failed: #1 has metadata dispatch false.",
                      json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(self.sA_state()["1"]["status"], "pending")

    def test_45_claim_is_per_task_while_another_executor_task_runs(self):
        # ownership is per task id: an executor already on #1 does not block the auto-claim of #2
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", ti_extra={"description": "task #2"}).stdout, "")
        self.assertEqual((self.sA_state()["2"]["status"], self.sA_state()["2"]["owner"]), ("in_progress", "executor"))
        self.assertEqual((self.sA_state()["1"]["status"], self.sA_state()["1"]["owner"]), ("in_progress", "executor"))
        self.assertNotIn("auto_claimed", self.sA_state()["1"]["metadata"])

    def test_46_exempt_type_unaffected_by_autoclaim(self):
        self.create(3)
        r = self.pre("Explore", ti_extra={"description": "task #3", "model": "haiku"})
        self.assertEqual(r.stdout, "")
        self.assertEqual(self.sA_state()["3"]["status"], "pending")

    def test_47_completion_after_autoclaim_logs_and_nudges(self):
        self.create(1)
        self.create(3)
        self.assertEqual(self.pre("executor", ti_extra={"description": "task #1",
                                                        "run_in_background": True}).stdout, "")
        text = self.ctx(self.agent_post({"description": "task #1"}, "toolu_x"))
        self.assertIn("Auto-claimed task #1 for executor (gate state only; the TaskList UI still shows it pending "
                      "— no TaskUpdate needed until completion).", text)
        self.assertIn("ready: #3", text)
        self.assertNotIn("_autoclaims", self.sA_state())
        # the marker is used once: the same call id again announces nothing
        self.assertNotIn("Auto-claimed", self.ctx(self.agent_post({"description": "task #1"}, "toolu_x")))
        text = self.ctx(self.update(1, status="completed"))
        self.assertIn("Task #1 completed", text)
        self.assertIn('#3 "probe"', text)
        lines = self.clog_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["task_id"], lines[0]["owner"]), ("1", "executor"))
        self.assertEqual(self.sA_state()["1"]["status"], "completed")
        self.assertIs(self.sA_state()["1"]["metadata"]["auto_claimed"], True)
        # a repeat completion is not a transition: no second completion-log line
        self.update(1, status="completed")
        self.assertEqual(len(self.clog_lines()), 1)

    # ---- stale auto-claims: only the same executor may retake one ----
    def test_48_live_claim_not_taken_over_by_other_owner(self):
        # the claim belongs to the executor type: a reviewer call naming the same task is denied
        self.create(3)
        self.assertEqual(self.pre("executor", ti_extra={"description": "Qorvax · #3 fix"},
                                  tuid="toolu_A").stdout, "")
        r = self.pre("reviewer", ti_extra={"description": "Review · #3 fix", "model": "opus"}, tuid="toolu_B")
        self.assertEqual(decision(r), "deny")
        self.assertIn("TaskUpdate", json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        e = self.sA_state()["3"]
        self.assertEqual((e["status"], e["owner"]), ("in_progress", "executor"))
        self.assertEqual(e["metadata"]["auto_claim_pending"], "toolu_A")

    def test_49_stale_claim_retaken_by_same_executor_and_marker_replaced(self):
        self.create(3)
        self.assertEqual(self.pre("executor", ti_extra={"description": "task #3"}, tuid="toolu_A").stdout, "")
        self.assertEqual(self.pre("executor", ti_extra={"description": "task #3"}, tuid="toolu_B").stdout, "")
        state = self.sA_state()
        self.assertEqual((state["3"]["status"], state["3"]["owner"]), ("in_progress", "executor"))
        self.assertEqual(state["3"]["metadata"]["auto_claim_pending"], "toolu_B")
        self.assertEqual(list(state["_autoclaims"]), ["toolu_B"])
        self.agent_post({"description": "task #3"}, "toolu_B")
        self.assertNotIn("auto_claim_pending", self.sA_state()["3"]["metadata"])
        self.assertNotIn("_autoclaims", self.sA_state())

    def test_50_after_post_other_executor_still_denied(self):
        self.create(3)
        self.pre("executor", ti_extra={"description": "task #3"}, tuid="toolu_A")
        self.agent_post({"description": "task #3"}, "toolu_A")
        self.assertNotIn("auto_claim_pending", self.sA_state()["3"]["metadata"])
        r = self.pre("executor", ti_extra={"description": "task #3"}, tuid="toolu_B")
        self.assertEqual(decision(r), "deny")
        self.assertEqual(self.sA_state()["3"]["owner"], "executor")


class ModelGate(unittest.TestCase):
    """Model gate for Agent|Task from the main session: executors run on Haiku; a non-Haiku model needs
    proven escalation (a prior Haiku round, metadata.escalate_reason, and a model in model_gate.escalate_to).
    Borrows T's harness helpers without inheriting its test methods (no duplicate runs)."""
    setUp = T.setUp
    tearDown = T.tearDown
    _run = T._run
    pre = T.pre
    post = T.post
    create = T.create
    update = T.update
    clog_lines = T.clog_lines
    log_text = T.log_text
    sA_state = T.sA_state

    def write_cfg(self, obj, name="harness.json"):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return {"CLAUDE_HARNESS_CONFIG": path}

    def sf(self):
        """Harness config that turns Sonnet escalation on (model_gate.sonnet_fallback)."""
        return self.write_cfg({"model_gate": {"sonnet_fallback": True}}, name="sonnet.json")

    def mg(self, model=None, sub="executor", task=1, sid="sA", effort=None, env=None):
        ti = {"description": "task #%d" % task} if task else {}
        if model is not None:
            ti["model"] = model
        if effort is not None:
            ti["effort"] = effort
        return self.pre(sub, sid=sid, ti_extra=ti, env=env)

    def reason(self, r):
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]

    def finish_run(self, tid="1", sid="sA"):
        """SubagentStop for the task's run (its report is in), so the task may be dispatched again."""
        path = os.path.join(self.state, sid + ".json")
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        st[tid]["finished_at"] = time.time()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(st, f)

    def rounds(self, tid="1", sid="sA"):
        return self.sA_state(sid)[tid]["rounds"]

    def test_mg01_executor_model_omitted_allowed_and_round_recorded(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        st = self.sA_state()["1"]
        self.assertEqual(st["owner"], "executor")
        self.assertTrue(st["dispatched"])
        self.assertEqual([r["model"] for r in st["rounds"]], ["haiku"])
        self.assertIsNone(st["rounds"][0]["effort"])
        self.assertTrue(st["rounds"][0]["ts"].endswith("Z"))

    def test_mg02_executor_haiku_models_allowed(self):
        self.create(1)
        self.assertEqual(decision(self.mg(model="haiku")), "allow")
        self.create(1, sid="sB")
        self.assertEqual(decision(self.mg(model="claude-haiku-5-5", sid="sB")), "allow")
        self.assertEqual(self.rounds("1")[0]["model"], "haiku")
        self.assertEqual(self.rounds("1", sid="sB")[0]["model"], "claude-haiku-5-5")

    def test_mg03_opus_first_round_denied_and_nothing_claimed(self):
        self.create(1)
        r = self.mg(model="opus")
        self.assertEqual(decision(r), "deny")
        self.assertIn("no earlier Haiku round", self.reason(r))
        self.assertIn("opus is never allowed for executors", self.reason(r))
        self.assertIn("model-gate=escalation", self.log_text())
        st = self.sA_state()["1"]
        self.assertEqual(st["status"], "pending")
        self.assertFalse(st["dispatched"])
        self.assertEqual(st["rounds"], [])
        self.assertEqual(self.clog_lines(), [])

    def test_mg04_opus_with_prior_round_but_no_reason_denied(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        r = self.mg(model="opus")
        self.assertEqual(decision(r), "deny")
        self.assertIn("no escalate_reason", self.reason(r))
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual(self.clog_lines(), [])

    def test_mg05_escalation_with_prior_round_and_reason_allowed_and_logged(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "acceptance check 3 failed: tests red", "escalate_class": "coupled"})
        self.assertEqual(decision(self.mg(model="sonnet", env=self.sf(), effort="high")), "allow")
        self.assertEqual([r["model"] for r in self.rounds()], ["haiku", "sonnet"])
        self.assertEqual(self.rounds()[1]["effort"], "high")
        lines = self.clog_lines()
        self.assertEqual(len(lines), 1)
        rec = lines[0]
        self.assertEqual(rec["kind"], "escalation")
        self.assertEqual(rec["task_id"], "1")
        self.assertEqual(rec["subagent"], "executor")
        self.assertEqual(rec["model"], "sonnet")
        self.assertEqual(rec["effort"], "high")
        self.assertEqual(rec["escalate_reason"], "acceptance check 3 failed: tests red")
        self.assertEqual(rec["class"], "coupled")
        self.assertEqual(rec["session_id"], "sA")

    def test_mg06_escalate_to_default_is_sonnet_and_opus(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "check failed", "escalate_class": "scale"})
        cfg = self.write_cfg({"model_gate": {"escalate_to": ["opus"], "sonnet_fallback": True}})
        r = self.mg(model="sonnet", env=cfg)
        self.assertEqual(decision(r), "deny")
        self.assertIn("not in model_gate.escalate_to", self.reason(r))
        self.assertEqual(self.clog_lines(), [])
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual(decision(self.mg(model="sonnet", env=self.sf())), "allow")
        self.assertEqual([r["model"] for r in self.rounds()], ["haiku", "sonnet"])

    def test_mg07_non_executor_types_denied_from_main(self):
        self.create(1)
        for sub in ["general-purpose", "fork", "claude", "statusline-setup", "no-such-agent"]:
            r = self.pre(sub, ti_extra={"description": "task #1"})
            self.assertEqual(decision(r), "deny", sub)
            self.assertIn("is not allowed from the main session", self.reason(r), sub)
        # Plan is an exempt read-only type: it needs an explicit haiku model, else denied as exempt
        r = self.pre("Plan", ti_extra={"description": "task #1"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Exempt type Plan must run on Haiku", self.reason(r))
        r = self.pre(omit_subagent=True)
        self.assertEqual(decision(r), "deny")
        self.assertIn("is not allowed", self.reason(r))
        self.assertIn("model-gate=type", self.log_text())
        self.assertEqual(self.sA_state()["1"]["status"], "pending")

    def test_mg08_explore_and_helper_types_still_exempt(self):
        for sub in ["Explore", "web-fetch", "claude-code-guide"]:
            self.assertEqual(decision(self.pre(sub, ti_extra={"model": "haiku"})), "allow", sub)
            self.assertEqual(decision(self.pre(sub)), "deny", sub)  # omitted model inherits Opus

    def test_mg09_custom_agent_needs_allow_types(self):
        self.create(1)
        r = self.mg(sub="opus-custom")
        self.assertEqual(decision(r), "deny")
        self.assertIn("is not allowed from the main session", self.reason(r))
        cfg = self.write_cfg({"model_gate": {"allow_types": ["opus-custom"]}})
        self.assertEqual(decision(self.mg(sub="opus-custom", env=cfg)), "deny")  # omitted is not enough
        self.assertEqual(decision(self.mg(model="haiku", sub="opus-custom", env=cfg)), "allow")
        self.assertEqual(self.rounds()[0]["model"], "haiku")

    def test_mg10_unsafe_names_never_read(self):
        with open(os.path.join(self.root, "evil.md"), "w", encoding="utf-8") as f:
            f.write("---\nmodel: haiku\n---\n")
        self.create(1)
        for sub in ["../evil", "a/b", ".hidden"]:
            r = self.pre(sub, ti_extra={"description": "task #1"})
            self.assertEqual(decision(r), "deny", sub)
            self.assertIn("is not allowed", self.reason(r), sub)

    def test_mg11_old_state_without_rounds_loads(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "sA.json"), "w", encoding="utf-8") as f:
            json.dump({"1": {"subject": "old", "status": "in_progress", "owner": "executor"}}, f)
        self.assertEqual(decision(self.mg(task=None)), "allow")
        self.assertEqual([r["model"] for r in self.rounds()], ["haiku"])

    def test_mg12_completed_task_cannot_be_escalated(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, status="completed")
        self.update(1, metadata={"escalate_reason": "late"})
        r = self.mg(model="opus")
        self.assertEqual(decision(r), "deny")
        self.assertIn("already completed", self.reason(r))

    def test_mg13_sonnet_escalation_allowed_with_reason_and_class(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "check 2 failed: pixdiff", "escalate_class": "verify"})
        self.assertEqual(decision(self.mg(model="sonnet", env=self.sf())), "allow")
        self.assertEqual([r["model"] for r in self.rounds()], ["haiku", "sonnet"])
        self.assertEqual(self.clog_lines()[0]["kind"], "escalation")

    def test_mg14_escalation_without_class_denied(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "check failed"})
        r = self.mg(model="sonnet", env=self.sf())
        self.assertEqual(decision(r), "deny")
        self.assertIn("no valid escalate_class", self.reason(r))
        self.assertIn("scale, verify, debug, coupled", self.reason(r))
        self.assertIn("model-gate=escalation", self.log_text())
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual(self.clog_lines(), [])

    def test_mg15_escalation_with_invalid_class_denied_case_sensitive(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        for bad in ["Debug", "urgent", ""]:
            self.update(1, metadata={"escalate_reason": "check failed", "escalate_class": bad})
            r = self.mg(model="sonnet", env=self.sf())
            self.assertEqual(decision(r), "deny", bad)
            self.assertIn("no valid escalate_class", self.reason(r), bad)
        self.assertEqual(len(self.rounds()), 1)

    def test_mg16_opus_denied_with_debug_class_and_no_sonnet_round(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "check failed", "escalate_class": "debug"})
        r = self.mg(model="opus")
        self.assertEqual(decision(r), "deny")
        self.assertIn("opus is never allowed for executors", self.reason(r))
        self.assertIn("Sonnet is the only escalation", self.reason(r))
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual(self.clog_lines(), [])

    def test_mg17_opus_denied_even_with_coupled_and_prior_haiku_and_sonnet_rounds(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "check 3 failed", "escalate_class": "scale"})
        self.assertEqual(decision(self.mg(model="sonnet", env=self.sf())), "allow")
        self.update(1, metadata={"escalate_reason": "hinge clash in cover geometry", "escalate_class": "coupled"})
        for model in ["opus", "claude-opus-5-5", "Opus"]:
            r = self.mg(model=model)
            self.assertEqual(decision(r), "deny", model)
            self.assertIn("opus is never allowed for executors", self.reason(r))
        self.assertEqual([r["model"] for r in self.rounds()], ["haiku", "sonnet"])
        self.assertEqual(self.sA_state()["1"]["metadata"]["escalate_class"], "coupled")
        self.assertEqual(len(self.clog_lines()), 1)

    def test_mg18_opus_denied_after_sonnet_round_with_class_debug(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "check 3 failed", "escalate_class": "scale"})
        self.assertEqual(decision(self.mg(model="sonnet", env=self.sf())), "allow")
        self.update(1, metadata={"escalate_reason": "still red after sonnet", "escalate_class": "debug"})
        r = self.mg(model="opus")
        self.assertEqual(decision(r), "deny")
        self.assertIn("opus is never allowed for executors", self.reason(r))
        self.assertEqual([r["model"] for r in self.rounds()], ["haiku", "sonnet"])

    def test_mg19_reason_and_class_cleared_after_allowed_round(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "check 3 failed", "escalate_class": "verify"})
        self.assertEqual(decision(self.mg(model="sonnet", env=self.sf())), "allow")
        md = self.sA_state()["1"]["metadata"]
        self.assertNotIn("escalate_reason", md)
        self.assertNotIn("escalate_class", md)
        r = self.mg(model="sonnet", env=self.sf())
        self.assertEqual(decision(r), "deny")
        self.assertIn("no escalate_reason", self.reason(r))
        self.assertIn("no valid escalate_class", self.reason(r))
        self.assertEqual(len(self.rounds()), 2)
        self.update(1, metadata={"escalate_reason": "fresh reason", "escalate_class": "debug"})
        self.assertEqual(decision(self.mg(model="sonnet", env=self.sf())), "allow")
        self.assertEqual(len(self.rounds()), 3)

    def test_mg20_round_cap_denies_fourth_round_until_allow_extra_rounds(self):
        self.create(1)
        for _ in range(3):
            self.assertEqual(decision(self.mg()), "allow")
        self.assertEqual(len(self.rounds()), 3)
        r = self.mg()
        self.assertEqual(decision(r), "deny")
        self.assertIn("Task #1 already used 3 rounds (cap 3)", self.reason(r))
        self.assertIn("after their OK set metadata.allow_extra_rounds", self.reason(r))
        self.assertEqual(len(self.rounds()), 3)
        self.update(1, metadata={"allow_extra_rounds": "1"})
        self.assertEqual(decision(self.mg()), "deny")
        self.update(1, metadata={"allow_extra_rounds": 1})
        self.assertEqual(decision(self.mg()), "allow")
        self.assertEqual(len(self.rounds()), 4)

    def test_mg21_reviewer_dispatch_unaffected_by_round_cap(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        for _ in range(3):
            self.assertEqual(decision(self.mg()), "allow")
            self.finish_run()
        self.assertEqual(decision(self.mg()), "deny")
        self.create(2)
        self.update(2, status="in_progress", owner="reviewer")
        self.assertEqual(decision(self.pre("reviewer", tid=2, ti_extra={"model": "opus"})), "allow")
        self.assertEqual(len(self.rounds()), 3)

    def test_mg26_opus_denied_even_when_local_config_lists_opus(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "hinge clash", "escalate_class": "coupled"})
        cfg = self.write_cfg({"model_gate": {"escalate_to": ["opus", "sonnet"], "sonnet_fallback": True}})
        r = self.mg(model="opus", env=cfg)
        self.assertEqual(decision(r), "deny")
        self.assertIn("opus is never allowed for executors", self.reason(r))
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual(self.clog_lines(), [])
        self.assertEqual(decision(self.mg(model="sonnet", env=cfg)), "allow")
        self.assertEqual([r["model"] for r in self.rounds()], ["haiku", "sonnet"])

    def test_mg27_reviewer_sonnet_denied_omitted_and_opus_allowed(self):
        self.create(1)
        self.update(1, status="in_progress", owner="reviewer")
        self.assertEqual(decision(self.pre("reviewer", ti_extra={"model": "sonnet"})), "deny")
        self.assertEqual(decision(self.pre("reviewer")), "allow")
        self.create(2)
        self.update(2, status="in_progress", owner="reviewer")
        self.assertEqual(decision(self.pre("reviewer", tid=2, ti_extra={"model": "opus"})), "allow")

    def test_mg28_subagent_agent_dispatch_denied_with_and_without_model(self):
        for sub in ["executor", "reviewer", "reviewer", "general-purpose"]:
            for ti_extra in [{}, {"model": "haiku"}, {"model": "sonnet"}, {"model": "opus"}]:
                r = self.pre(sub, agent_id="agent-9", ti_extra=ti_extra)
                self.assertEqual(decision(r), "deny", (sub, ti_extra))
                self.assertIn("Subagents may not dispatch agents", self.reason(r))
        self.assertIn("subagent-dispatch", self.log_text())

    def test_mg29_subagent_dispatch_denied_under_kill_switches(self):
        for env in [{"CLAUDE_REQUIRE_TASK": "0"}, {"CLAUDE_MAIN_WRITE": "1"}]:
            r = self.pre("executor", agent_id="agent-9", ti_extra={"model": "haiku"}, env=env)
            self.assertEqual(decision(r), "deny", env)
            self.assertIn("Subagents may not dispatch agents", self.reason(r))

    def test_mg31_designer_explore_on_haiku_allowed_from_subagent(self):
        for model in ["haiku", "claude-haiku-5-5"]:
            r = self.pre("Explore", agent_id="agent-d", agent_type="designer", ti_extra={"model": model})
            self.assertEqual(decision(r), "allow", model)
        self.assertNotIn("DENY", self.log_text())

    def test_mg32_designer_explore_without_haiku_model_denied(self):
        for ti_extra in [{}, {"model": "opus"}, {"model": "sonnet"}]:
            r = self.pre("Explore", agent_id="agent-d", agent_type="designer", ti_extra=ti_extra)
            self.assertEqual(decision(r), "deny", ti_extra)
            self.assertIn("Subagents may not dispatch agents", self.reason(r))
            self.assertIn("Exception: a designer may dispatch Explore with an explicit model: haiku.", self.reason(r))

    def test_mg33_only_designer_explore_on_haiku_is_excepted_from_subagent_deny(self):
        cases = [("executor", "designer", {"model": "haiku"}),
                 ("general-purpose", "designer", {"model": "haiku"}),
                 ("designer", "designer", {"model": "opus"}),
                 ("Explore", "reviewer", {"model": "haiku"}),
                 ("Explore", "executor", {"model": "haiku"}),
                 ("Explore", None, {"model": "haiku"})]
        for sub, agent_type, ti_extra in cases:
            r = self.pre(sub, agent_id="agent-d", agent_type=agent_type, ti_extra=ti_extra)
            self.assertEqual(decision(r), "deny", (sub, agent_type, ti_extra))
            self.assertIn("Subagents may not dispatch agents", self.reason(r))

    def test_mg34_designer_explore_exception_ignores_kill_switch(self):
        off = {"CLAUDE_REQUIRE_TASK": "0"}
        r = self.pre("Explore", agent_id="agent-d", agent_type="designer", ti_extra={"model": "haiku"}, env=off)
        self.assertEqual(decision(r), "allow")
        r = self.pre("executor", agent_id="agent-d", agent_type="designer", ti_extra={"model": "haiku"}, env=off)
        self.assertEqual(decision(r), "deny")
        self.assertIn("Subagents may not dispatch agents", self.reason(r))

    def test_mg30_opus_executor_denied_with_require_task_off(self):
        off = {"CLAUDE_REQUIRE_TASK": "0"}
        for model in ["opus", "claude-opus-5-5", "Opus"]:
            r = self.pre("executor", ti_extra={"model": model}, env=off)
            self.assertEqual(decision(r), "deny", model)
            self.assertIn("opus is never allowed for executors", self.reason(r))
        self.assertIn("model-gate=escalation", self.log_text())

    def test_mg31_haiku_executor_allowed_with_require_task_off(self):
        off = {"CLAUDE_REQUIRE_TASK": "0"}
        for ti_extra in [{}, {"model": "haiku"}, {"model": "claude-haiku-5-5"}]:
            r = self.pre("executor", ti_extra=ti_extra, env=off)
            self.assertEqual(decision(r), "allow", ti_extra)
            self.assertEqual(r.stdout, "")
        self.assertEqual(decision(self.pre("executor", ti_extra={"model": "sonnet"}, env=off)), "deny")

    def test_mg25_cap_refusal_denies_with_cap_text_only(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        for _ in range(3):
            self.assertEqual(decision(self.mg()), "allow")
            self.finish_run()
        r = self.mg()
        self.assertEqual(decision(r), "deny")
        reason = self.reason(r)
        self.assertIn("Task #1 already used 3 rounds (cap 3). Stop and ask the user", reason)
        self.assertNotIn("No in_progress task owned", reason)
        self.assertNotIn("open blockers", reason)
        # guard against over-fixing: an ordinary no-owned-task denial keeps its ownership prefix
        r2 = self.pre("executor", ti_extra={"description": "no task named"})
        self.assertEqual(decision(r2), "deny")
        self.assertIn('No task to run this "executor" dispatch on', self.reason(r2))

    def test_mg22_escalation_log_record_carries_class(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "check 2 failed", "escalate_class": "scale"})
        self.assertEqual(decision(self.mg(model="sonnet", env=self.sf(), effort="medium")), "allow")
        lines = self.clog_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["kind"], "escalation")
        self.assertEqual(lines[0]["class"], "scale")
        self.assertEqual(lines[0]["escalate_reason"], "check 2 failed")
        self.assertEqual(lines[0]["model"], "sonnet")

    def test_mg23_task_completion_log_line_carries_rounds(self):
        self.create(1)
        self.assertEqual(decision(self.mg(effort="medium")), "allow")
        self.update(1, metadata={"escalate_reason": "check 2 failed", "escalate_class": "verify"})
        self.assertEqual(decision(self.mg(model="sonnet", env=self.sf(), effort="high")), "allow")
        self.update(1, status="completed")
        task_lines = [x for x in self.clog_lines() if x["kind"] == "task"]
        self.assertEqual(len(task_lines), 1)
        self.assertEqual(task_lines[0]["rounds"], [{"model": "haiku", "effort": "medium"},
                                                   {"model": "sonnet", "effort": "high"}])
        self.assertNotIn("ts", task_lines[0]["rounds"][0])

    def test_mg24_max_rounds_from_config_and_invalid_values_default_to_three(self):
        cfg = self.write_cfg({"model_gate": {"max_rounds": 2}})
        self.create(1)
        self.assertEqual(decision(self.mg(env=cfg)), "allow")
        self.assertEqual(decision(self.mg(env=cfg)), "allow")
        r = self.mg(env=cfg)
        self.assertEqual(decision(r), "deny")
        self.assertIn("(cap 2)", self.reason(r))
        cfg0 = self.write_cfg({"model_gate": {"max_rounds": 0}}, name="zero.json")
        self.create(2, sid="sB")
        for _ in range(3):
            self.assertEqual(decision(self.mg(task=2, sid="sB", env=cfg0)), "allow")
        r = self.mg(task=2, sid="sB", env=cfg0)
        self.assertEqual(decision(r), "deny")
        self.assertIn("(cap 3)", self.reason(r))


    def test_mg32_exempt_types_explicit_haiku_only(self):
        self.assertEqual(decision(self.pre("Explore")), "deny")
        r = self.pre("Explore")
        self.assertIn('Exempt type Explore must run on Haiku: pass an explicit model: "haiku"', self.reason(r))
        self.assertEqual(decision(self.pre("Explore", ti_extra={"model": "haiku"})), "allow")
        r = self.pre("Explore", ti_extra={"model": "opus"})
        self.assertEqual(decision(r), "deny")
        self.assertIn('model: "haiku"', self.reason(r))
        self.assertEqual(decision(self.pre("web-fetch", ti_extra={"model": "sonnet"})), "deny")
        self.assertEqual(decision(self.pre("claude-code-guide", ti_extra={"model": "opus[1m]"})), "deny")
        self.assertIn("model-gate=exempt", self.log_text())

    def test_mg33_escalation_opus_variants_denied_even_if_local_config_lists_them(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "hinge clash", "escalate_class": "coupled"})
        cfg = self.write_cfg({"model_gate": {"escalate_to": ["opus[1m]", "us.anthropic.claude-opus-5-5", "sonnet"]}})
        for model in ["opus[1m]", "us.anthropic.claude-opus-5-5", "Opus"]:
            r = self.mg(model=model, env=cfg)
            self.assertEqual(decision(r), "deny", model)
            self.assertIn("opus is never allowed for executors", self.reason(r), model)
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual(self.clog_lines(), [])

    def test_mg34_escalation_fable_and_other_non_sonnet_models_denied(self):
        self.create(1)
        self.assertEqual(decision(self.mg()), "allow")
        self.update(1, metadata={"escalate_reason": "check failed", "escalate_class": "debug"})
        for model in ["fable", "fable-5", "some-unknown-model"]:
            r = self.mg(model=model)
            self.assertEqual(decision(r), "deny", model)
            self.assertIn("not sonnet-family", self.reason(r), model)
        cfg = self.write_cfg({"model_gate": {"escalate_to": ["fable"]}})
        r = self.mg(model="fable", env=cfg)
        self.assertEqual(decision(r), "deny")
        self.assertIn("not sonnet-family", self.reason(r))
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual(self.clog_lines(), [])

    def test_mg35_allow_types_need_explicit_haiku(self):
        cfg = self.write_cfg({"model_gate": {"allow_types": ["opus-custom"]}})
        r = self.mg(sub="opus-custom", env=cfg)  # model omitted: an allow_types agent inherits the parent model (Opus)
        self.assertEqual(decision(r), "deny")
        self.assertIn("model_gate.allow_types", self.reason(r))
        self.assertIn("model-gate=type", self.log_text())
        self.create(1)
        self.assertEqual(decision(self.mg(model="sonnet", sub="Plan", env=cfg)), "deny")
        self.assertEqual(decision(self.mg(model="haiku", sub="Plan", env=cfg)), "allow")
        self.assertEqual(self.rounds(), [])  # an exempt type is not a task round


class Pool(unittest.TestCase):
    """Executor pool (ported from the gist fork): cap, running tracking, foreground refusal, timestamps,
    SubagentStop, pool line, config and env settings, and the switchable background rule. Borrows T's
    harness helpers without inheriting T's tests."""
    setUp = T.setUp
    tearDown = T.tearDown
    _run = T._run
    post = T.post
    create = T.create
    update = T.update
    log_text = T.log_text

    def pre(self, subagent="executor", sid="sA", env=None, ti_extra=None, omit_bg=False, **kw):
        """Agent PreToolUse; run_in_background is true unless the test sets it (executors run in the background)."""
        extra = dict(ti_extra or {})
        if not omit_bg:
            extra.setdefault("run_in_background", True)
        return T.pre(self, subagent, sid=sid, env=env, ti_extra=extra, omit_bg=omit_bg, **kw)

    def ctx(self, r):
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def sA_state(self, sid="sA"):
        with open(os.path.join(self.state, sid + ".json"), encoding="utf-8") as f:
            return json.load(f)

    def reason(self, r):
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]

    def pool(self, n):
        return {"TASK_GATE_POOL_SIZE": str(n)}

    def write_cfg(self, name, data):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return {"CLAUDE_HARNESS_CONFIG": path}

    def launch(self, owner, env=None, tid=1):
        """The Agent PostToolUse of the call that named task #tid."""
        return self.post("Agent", {"description": "d · #%s" % tid, "prompt": "p", "subagent_type": owner}, {}, env=env)

    def start(self, tid, owner, env=None):
        """Owner claims #tid (TaskUpdate), its Agent call is allowed (PreToolUse) and the call posts."""
        self.update(tid, status="in_progress", owner=owner)
        self.assertEqual(self.pre(owner, env=env, tid=tid).stdout, "")
        self.launch(owner, env, tid=tid)

    def complete(self, tid, env=None):
        return self.post("TaskUpdate", {"taskId": str(tid), "status": "completed"},
                         {"success": True, "taskId": str(tid), "updatedFields": ["status"], "statusChange": {}},
                         env=env)

    def stop(self, agent_type, sid="sA"):
        return self._run(json.dumps({"session_id": sid, "hook_event_name": "SubagentStop",
                                     "agent_type": agent_type, "agent_id": "a1"}))

    def edit(self, fn, sid="sA"):
        path = os.path.join(self.state, sid + ".json")
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        fn(st)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(st, f)

    def raw_state(self):
        with open(os.path.join(self.state, "sA.json"), "rb") as f:
            return f.read()

    def test_pool_full_denied_without_touching_state(self):
        env = self.pool(2)
        for i in (1, 2, 3):
            self.create(i)
        self.start(1, "executor", env)
        self.start(2, "executor", env)
        self.update(3, status="in_progress", owner="executor")
        before = self.raw_state()
        r = self.pre("executor", env=env, tid=3)
        self.assertEqual(decision(r), "deny")
        self.assertIn("Executor pool full: 2 of 2 running (#1, #2). Wait for a report, mark it completed, "
                      "then dispatch.", self.reason(r))
        self.assertIn("capacity=Executor pool full", self.log_text())
        self.assertEqual(self.raw_state(), before)
        # completing #1 frees a slot
        self.complete(1)
        self.assertEqual(self.pre("executor", env=env, tid=3).stdout, "")

    def test_stale_running_not_counted(self):
        env = self.pool(1)
        self.create(1)
        self.create(2)
        self.start(1, "executor", env)
        self.update(2, status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre("executor", env=env, tid=2)), "deny")  # pool of 1 is full: #1 running
        self.edit(lambda st: st["1"].update(dispatched_at=time.time() - 7200))  # past the 3600 s default
        self.assertEqual(self.pre("executor", env=env, tid=2).stdout, "")

    def test_pending_counted_within_120s_only(self):
        env = self.pool(1)
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", env=env).stdout, "")  # allowed; no PostToolUse yet
        self.update(2, status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre("executor", env=env, tid=2)), "deny")
        self.edit(lambda st: st["1"].update(dispatch_pending_at=time.time() - 200))
        self.assertEqual(self.pre("executor", env=env, tid=2).stdout, "")

    def test_designers_not_counted_in_executor_pool(self):
        env = self.pool(1)
        for i in (1, 2, 3):
            self.create(i)
        self.start(1, "executor", env)  # pool of 1 is full for executors
        self.update(2, status="in_progress", owner="designer")
        # #3 is ready, so a foreground executor call would be refused; a designer is not counted against the pool
        self.assertEqual(self.pre("designer", env=env, tid=2, ti_extra={"run_in_background": False}).stdout, "")
        self.assertIsInstance(self.sA_state()["2"]["dispatch_pending_at"], float)

    def test_reviewers_not_counted_or_capped(self):
        env = self.pool(1)
        for i in (1, 2, 3):
            self.create(i)
        self.start(1, "executor", env)  # pool of 1 is full for executors
        self.update(2, status="in_progress", owner="reviewer")
        # #3 is ready, so a foreground executor call would be refused; a reviewer is not capped
        self.assertEqual(self.pre("reviewer", env=env, tid=2, ti_extra={"run_in_background": False}).stdout, "")
        # the reviewer launch is timed like an executor one, but it never counted against the executor pool
        self.assertIsInstance(self.sA_state()["2"]["dispatch_pending_at"], float)

    def test_foreground_refused_only_while_other_tasks_ready(self):
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        before = self.raw_state()
        fg = {"run_in_background": False}
        r = self.pre("executor", ti_extra=fg)
        self.assertEqual(decision(r), "deny")
        self.assertIn("Dispatch executors with run_in_background: true while other tasks are ready: #2.",
                      self.reason(r))
        self.assertEqual(self.raw_state(), before)
        self.create(3)
        self.update(3, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", tid=3, ti_extra={"run_in_background": True}).stdout, "")
        # the key omitted counts as background: allowed while #2 is ready
        self.create(4)
        self.update(4, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", tid=4, omit_bg=True).stdout, "")
        # every explicit false spelling is refused while #2 is ready
        for n, v in enumerate((False, 0, "false", "0"), start=5):
            self.create(n)
            self.update(n, status="in_progress", owner="executor")
            r = self.pre("executor", tid=n, ti_extra={"run_in_background": v})
            self.assertEqual(decision(r), "deny", v)
        self.update(2, metadata={"dispatch": False})  # no task is ready any more
        self.assertEqual(self.pre("executor", ti_extra=fg).stdout, "")

    def test_omitted_background_allowed_without_ready_tasks(self):
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", omit_bg=True).stdout, "")  # omitted and no ready task: allowed

    def test_post_sets_dispatched_at_and_clears_finished_and_pending(self):
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        self.update(2, status="in_progress", owner="reviewer")
        self.assertEqual(self.pre("executor").stdout, "")
        self.edit(lambda st: st["1"].update(finished_at=1.0))
        self.launch("executor")
        e = self.sA_state()["1"]
        self.assertIsInstance(e["dispatched_at"], float)
        self.assertNotIn("finished_at", e)
        self.assertNotIn("dispatch_pending_at", e)
        self.launch("reviewer", tid=2)  # a reviewer launch is timed too (reviewer cap), not the executor pool
        self.assertIsInstance(self.sA_state()["2"]["dispatched_at"], float)

    def test_subagent_stop_sets_finished_at_for_owner_only_once(self):
        self.create(1)
        self.create(2)
        self.start(1, "executor")
        self.assertEqual(self.stop("executor").stdout, "")
        st = self.sA_state()
        self.assertIsInstance(st["1"]["finished_at"], float)
        self.assertNotIn("finished_at", st["2"])
        first = st["1"]["finished_at"]
        self.stop("executor")  # nothing running now: no entry matches, so task 1 keeps its finish
        self.assertEqual(self.sA_state()["1"]["finished_at"], first)
        self.assertEqual(self.stop("nobody").stdout, "")  # no matching entries: nothing, no error

    def test_subagent_stop_frees_slot(self):
        env = self.pool(1)
        self.create(1)
        self.create(2)
        self.start(1, "executor", env)
        self.update(2, status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre("executor", env=env, tid=2)), "deny")  # the one slot is running
        self.stop("executor")
        self.assertEqual(self.pre("executor", env=env, tid=2).stdout, "")  # SubagentStop freed it

    def test_foreground_order_leaves_task_not_running(self):
        # Pre (allowed, foreground) -> SubagentStop -> PostToolUse Agent: the finished run is not running
        env = self.pool(1)
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", env=env, ti_extra={"run_in_background": False}).stdout, "")
        self.stop("executor")
        self.launch("executor", env)
        e = self.sA_state()["1"]
        self.assertIsInstance(e["dispatched_at"], float)
        self.assertIsInstance(e["finished_at"], float)  # kept: SubagentStop came before the Post
        self.assertGreaterEqual(e["finished_at"], e["dispatched_at"])
        self.assertNotIn("dispatch_pending_at", e)
        # pool of 1 has a free slot: #1 is not running (#2 is created only now, so the foreground call was allowed)
        self.create(2)
        self.update(2, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", env=env).stdout, "")

    def test_background_order_running_until_stop(self):
        # Pre -> PostToolUse Agent -> SubagentStop: running until the stop, not after
        env = self.pool(1)
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", env=env).stdout, "")
        self.launch("executor", env)
        self.update(2, status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre("executor", env=env)), "deny")  # running before the stop
        self.stop("executor")
        self.assertEqual(self.pre("executor", env=env).stdout, "")  # not running after the stop

    def test_redispatch_after_finish_counts_running_at_once(self):
        env = self.pool(1)
        self.create(1)
        self.create(2)
        self.start(1, "executor", env)
        self.stop("executor")  # first run finished
        self.update(2, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", env=env).stdout, "")  # re-dispatch of #1 is allowed
        st = self.sA_state()["1"]
        self.assertIsInstance(st["finished_at"], float)  # old finish still stored
        self.assertIsInstance(st["dispatch_pending_at"], float)
        # the new pending launch is newer than the old finish: #1 counts as running right after Pre
        self.assertEqual(decision(self.pre("executor", env=env)), "deny")

    def test_window_120_for_pending_newer_than_dispatch_else_stale(self):
        env = self.pool(1)
        self.create(1)
        self.create(2)
        self.start(1, "executor", env)
        self.update(2, status="in_progress", owner="executor")
        now = time.time()
        # re-dispatch pending 60 s old, newer than dispatched_at 300 s old: inside the 120 s window
        self.edit(lambda st: st["1"].update(dispatched_at=now - 300, dispatch_pending_at=now - 60))
        self.assertEqual(decision(self.pre("executor", env=env)), "deny")
        # pending 150 s old: past the 120 s window, not running
        self.edit(lambda st: st["1"].update(dispatch_pending_at=now - 150))
        self.assertEqual(self.pre("executor", env=env).stdout, "")
        # pending older than dispatched_at: the window is running_stale_sec (default 3600 s)
        self.edit(lambda st: st["1"].update(dispatched_at=now - 300, dispatch_pending_at=now - 400))
        self.assertEqual(decision(self.pre("executor", env=env)), "deny")

    def test_pool_line_names_deficit_and_free_executors(self):
        env = self.pool(3)
        for i in (1, 2, 3, 4):
            self.create(i)
        self.start(1, "executor", env)
        # R=1, N=3, P=3: K = min(3, 1 + 3) - 1 = 2; free are the executors other than qorvax-tel
        text = self.ctx(self.launch("executor", env))
        self.assertIn("Pool: 1/3 executors running; 3 ready; dispatch 2 now: #2, #3", text)
        # completing #1: R=0, K = 3 with the first three executors free
        text = self.ctx(self.complete(1, env))
        self.assertIn("Pool: 0/3 executors running; 3 ready; dispatch 3 now: #2, #3, #4", text)

    def test_pool_line_without_deficit(self):
        env = self.pool(1)
        self.create(1)
        self.create(2)
        self.start(1, "executor", env)
        self.assertIn("Pool: 1/1 executors running; 1 ready.", self.ctx(self.launch("executor", env)))

    def test_executors_and_pool_size_read_from_config(self):
        cenv = self.write_cfg("pool.json", {"pool_size": 1})
        self.create(1)
        self.create(2)
        self.create(3)
        self.start(1, "executor", cenv)
        self.update(2, status="in_progress", owner="executor")
        r = self.pre("executor", env=cenv, tid=2)
        self.assertEqual(decision(r), "deny")
        self.assertIn("Executor pool full: 1 of 1 running (#1).", self.reason(r))
        # the executors list is gone: every executor task counts against pool_size, whatever its name
        self.update(3, status="in_progress", owner="executor")
        self.assertEqual(decision(self.pre("executor", env=cenv, tid=3)), "deny")

    def test_malformed_settings_fall_back(self):
        bad = self.write_cfg("bad.json", {"executors": "nope", "pool_size": "lots", "running_stale_sec": -5})
        self.create(1)
        self.create(2)
        self.start(1, "executor", bad)
        # defaults: pool 8, executors include qorvax-tel, stale 3600; K = min(8, 2) - 1 = 1
        self.assertIn("Pool: 1/8 executors running; 1 ready; dispatch 1 now: #2",
                      self.ctx(self.launch("executor", bad)))
        # a malformed env value is skipped and the config value applies
        mid = self.write_cfg("mid.json", {"pool_size": 3})
        self.assertIn("Pool: 1/3 executors running; 1 ready; dispatch 1 now: #2",
                      self.ctx(self.launch("executor", dict(mid, TASK_GATE_POOL_SIZE="x"))))

    def test_require_background_false_in_config_allows_foreground(self):
        cfg = self.write_cfg("nobg.json", {"require_background": False})
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", env=cfg, ti_extra={"run_in_background": False}).stdout, "")

    def test_require_background_true_in_config_refuses_foreground(self):
        cfg = self.write_cfg("bg.json", {"require_background": True})
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        r = self.pre("executor", env=cfg, ti_extra={"run_in_background": False})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Dispatch executors with run_in_background: true while other tasks are ready: #2.",
                      self.reason(r))

    def test_env_require_background_zero_allows_foreground(self):
        env = {"TASK_GATE_REQUIRE_BACKGROUND": "0"}
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", env=env, ti_extra={"run_in_background": False}).stdout, "")
        self.assertEqual(self.pre("executor", tid=2, env=env, omit_bg=True).stdout, "")

    def test_local_dispatch_allows_foreground_while_ready(self):
        env = dict(self.write_cfg("lbg.json", {"require_background": True}), LOCAL_DISPATCH="1")
        self.create(1)
        self.create(2)
        self.update(1, status="in_progress", owner="executor")
        self.assertEqual(self.pre("executor", env=env, ti_extra={"run_in_background": False}).stdout, "")
        self.assertEqual(self.pre("executor", tid=2, env=env, omit_bg=True).stdout, "")

    def test_local_dispatch_still_enforces_pool_cap(self):
        env = dict(self.pool(1), LOCAL_DISPATCH="1")
        self.create(1)
        self.create(2)
        self.start(1, "executor", env)
        self.update(2, status="in_progress", owner="executor")
        r = self.pre("executor", env=env, tid=2, ti_extra={"run_in_background": False})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Executor pool full: 1 of 1 running (#1).", self.reason(r))

    def test_ninth_executor_denied_at_eight_running_and_freed_by_completion(self):
        env = self.pool(8)
        for i in range(1, 10):
            self.create(i)
        for i in range(1, 9):
            self.start(i, "executor", env)
        r = self.pre("executor", env=env, tid=9)
        self.assertEqual(decision(r), "deny")
        self.assertIn("Executor pool full: 8 of 8 running", self.reason(r))
        self.complete(1, env)
        self.assertEqual(self.pre("executor", env=env, tid=9).stdout, "")

    def test_three_reviewers_allowed_fourth_denied(self):
        for i in range(1, 5):
            self.create(i)
            self.update(i, status="in_progress", owner="reviewer")
        for i in (1, 2, 3):
            self.assertEqual(decision(self.pre("reviewer", tid=i, ti_extra={"model": "opus"})), "allow", i)
        r = self.pre("reviewer", tid=4, ti_extra={"model": "opus"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Reviewer concurrency full: 3 of 3 reviewer tasks running", self.reason(r))

    def test_exempt_set_is_exactly_four_types(self):
        for sub in ("Explore", "Plan", "claude-code-guide", "web-fetch"):
            self.assertEqual(self.pre(sub, ti_extra={"model": "haiku"}).stdout, "", sub)
        self.assertEqual(decision(self.pre("general-purpose", ti_extra={"model": "haiku"})), "deny")


class DiagnoserGate(unittest.TestCase):
    """Diagnoser gate (Agent from the main session, subagent_type designer, MODE: diagnose): an Opus diagnosis of a task whose
    Haiku round failed. Proven by a Haiku round, metadata.escalate_reason and escalate_class on the target, and a
    diagnose task whose metadata.diagnoses names the target. Caps and one-at-a-time run under the lock.
    Borrows T's harness helpers without inheriting its test methods (no duplicate runs)."""
    setUp = T.setUp
    tearDown = T.tearDown
    _run = T._run
    pre = T.pre
    post = T.post
    create = T.create
    update = T.update
    clog_lines = T.clog_lines
    log_text = T.log_text
    sA_state = T.sA_state

    def write_cfg(self, obj, name="harness.json"):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return {"CLAUDE_HARNESS_CONFIG": path}

    def sf(self):
        return self.write_cfg({"model_gate": {"sonnet_fallback": True}}, name="sonnet.json")

    def reason(self, r):
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]

    def target(self, tid=1, sid="sA", haiku=True, reason="check failed", cls="scale", ex="executor"):
        """Task tid, with a Haiku executor round (when haiku) and the given escalation metadata."""
        self.create(tid, sid=sid)
        if haiku:
            r = self.pre(ex, sid=sid, ti_extra={"description": "task #%d" % tid, "run_in_background": True})
            self.assertEqual(decision(r), "allow", r.stdout)
        md = {}
        if reason is not None:
            md["escalate_reason"] = reason
        if cls is not None:
            md["escalate_class"] = cls
        if md:
            self.update(tid, sid=sid, metadata=md)

    def escalate(self, tid=1, reason="again", cls="debug", sid="sA"):
        self.update(tid, sid=sid, metadata={"escalate_reason": reason, "escalate_class": cls})

    def make_diag(self, tid=2, target=1, sid="sA", md=None):
        self.create(tid, sid=sid)
        self.update(tid, sid=sid, metadata=({"diagnoses": str(target)} if md is None else md))

    def dispatch_diag(self, sub="designer", tid=2, model="opus", effort="high", sid="sA", env=None):
        ti = {"description": "task #%d" % tid, "run_in_background": True}
        if model is not None:
            ti["model"] = model
        if effort is not None:
            ti["effort"] = effort
        return self.pre(sub, sid=sid, ti_extra=ti, env=env)

    def complete(self, tid, sid="sA"):
        self.update(tid, sid=sid, status="completed")

    def test_dg01_allowed_with_proof_clears_escalation_and_logs(self):
        self.target(1)
        self.make_diag(2, 1)
        r = self.dispatch_diag()
        self.assertEqual(decision(r), "allow", r.stdout)
        st = self.sA_state()
        self.assertEqual(st["2"]["owner"], "designer")
        self.assertTrue(st["2"]["dispatched"])
        self.assertFalse(st["1"]["metadata"].get("escalate_reason"))
        self.assertFalse(st["1"]["metadata"].get("escalate_class"))
        self.assertEqual(st["1"]["metadata"]["diagnosis_count"], 1)
        self.assertEqual(st["_diagnoses"], 1)
        lines = [x for x in self.clog_lines() if x.get("kind") == "diagnosis"]
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["task_id"], lines[0]["target"], lines[0]["class"]), ("2", "1", "scale"))

    def test_dg02_denied_without_haiku_round(self):
        self.target(1, haiku=False)
        self.make_diag(2, 1)
        r = self.dispatch_diag()
        self.assertEqual(decision(r), "deny")
        self.assertIn("no Haiku round", self.reason(r))

    def test_dg03_denied_without_escalate_reason(self):
        self.target(1, reason=None)
        self.make_diag(2, 1)
        r = self.dispatch_diag()
        self.assertEqual(decision(r), "deny")
        self.assertIn("no escalate_reason", self.reason(r))

    def test_dg04_denied_with_bad_escalate_class(self):
        self.target(1, cls="bogus")
        self.make_diag(2, 1)
        r = self.dispatch_diag()
        self.assertEqual(decision(r), "deny")
        self.assertIn("no valid escalate_class", self.reason(r))

    def test_dg05_denied_when_diagnoses_names_no_task(self):
        self.target(1)
        self.make_diag(2, 9)  # #9 does not exist
        r = self.dispatch_diag()
        self.assertEqual(decision(r), "deny")
        self.assertIn("metadata.diagnoses", self.reason(r))

    def test_dg06_denied_sonnet_model(self):
        self.target(1)
        self.make_diag(2, 1)
        r = self.dispatch_diag(model="sonnet")
        self.assertEqual(decision(r), "deny")
        self.assertIn("Reviewer agents run on Opus", self.reason(r))

    def test_dg07_denied_effort_low(self):
        self.target(1)
        self.make_diag(2, 1)
        r = self.dispatch_diag(effort="low")
        self.assertEqual(decision(r), "deny")
        self.assertIn("Reviewer agents run on Opus", self.reason(r))

    def test_dg08_model_omitted_at_high_effort_allowed(self):
        self.target(1)
        self.make_diag(2, 1)
        self.assertEqual(decision(self.dispatch_diag(model=None)), "allow")

    def test_dg09_per_task_cap_is_two(self):
        self.target(1)
        self.make_diag(2, 1)
        self.assertEqual(decision(self.dispatch_diag(tid=2)), "allow")
        self.complete(2)
        self.escalate(1)
        self.make_diag(3, 1)
        self.assertEqual(decision(self.dispatch_diag(tid=3)), "allow")
        self.complete(3)
        self.escalate(1)
        self.make_diag(4, 1)
        r = self.dispatch_diag(tid=4)
        self.assertEqual(decision(r), "deny")
        self.assertIn("already had 2 diagnoses (cap 2)", self.reason(r))

    def test_dg10_per_session_cap_from_config(self):
        cfg = self.write_cfg({"diagnose_gate": {"max_per_session": 1}})
        self.target(1)
        self.make_diag(2, 1)
        self.assertEqual(decision(self.dispatch_diag(tid=2, env=cfg)), "allow")
        self.complete(2)
        self.escalate(1)
        self.make_diag(3, 1)
        r = self.dispatch_diag(tid=3, env=cfg)
        self.assertEqual(decision(r), "deny")
        self.assertIn("cap 1", self.reason(r))

    def test_dg11_second_diagnoser_denied_while_one_runs(self):
        self.target(1)
        self.target(3, ex="executor")
        self.make_diag(2, 1)
        self.assertEqual(decision(self.dispatch_diag(sub="designer", tid=2)), "allow")
        self.make_diag(4, 3)
        r = self.dispatch_diag(sub="designer", tid=4)
        self.assertEqual(decision(r), "deny")
        self.assertIn("Another diagnosis is still running", self.reason(r))

    def test_dg12_ungated_mode_denies_diagnoser(self):
        self.target(1)
        self.make_diag(2, 1)
        r = self.pre("designer", tid=2, ti_extra={"model": "opus", "effort": "high"},
                     env={"CLAUDE_REQUIRE_TASK": "0"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("CLAUDE_REQUIRE_TASK=0", self.reason(r))

    def test_dg13_sendmessage_to_diagnoser_denied(self):
        self.target(1)
        self.make_diag(2, 1)
        self.assertEqual(decision(self.dispatch_diag(tid=2)), "allow")
        self.post("Agent", {"description": "task #2", "prompt": "p", "subagent_type": "designer"},
                  {"agentId": "dg-run-1"})  # the diagnosis run's agentId, recorded on #2 at launch
        r = self.pre(tool="SendMessage", omit_subagent=True, ti_extra={"to": "dg-run-1", "message": "more"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("one-shot", self.reason(r))

    def test_dg14_sendmessage_to_executor_allowed(self):
        r = self.pre(tool="SendMessage", omit_subagent=True, ti_extra={"to": "qorvax-tel", "message": "hi"})
        self.assertEqual(decision(r), "allow")

    def test_dg15_sonnet_denied_by_default(self):
        self.target(1)
        r = self.pre("executor", ti_extra={"description": "task #1", "model": "sonnet", "effort": "medium",
                                             "run_in_background": True})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Haiku-only", self.reason(r))

    def test_dg16_sonnet_allowed_with_fallback_and_proof(self):
        self.target(1)
        self.escalate(1)
        r = self.pre("executor", env=self.sf(), ti_extra={"description": "task #1", "model": "sonnet",
                                                             "effort": "medium", "run_in_background": True})
        self.assertEqual(decision(r), "allow", r.stdout)

    def test_dg17_opus_denied_with_fallback(self):
        self.target(1)
        r = self.pre("executor", env=self.sf(), ti_extra={"description": "task #1", "model": "opus",
                                                             "effort": "medium", "run_in_background": True})
        self.assertEqual(decision(r), "deny")


    def test_dg18_hook_owned_cap_ignores_metadata_reset(self):
        self.target(1)
        self.make_diag(2, 1)
        self.assertEqual(decision(self.dispatch_diag(tid=2)), "allow")
        self.complete(2)
        self.escalate(1)
        self.make_diag(3, 1)
        self.assertEqual(decision(self.dispatch_diag(tid=3)), "allow")
        self.complete(3)
        self.assertEqual(self.sA_state()["1"]["diagnoses_done"], 2)
        self.update(1, metadata={"diagnosis_count": None, "escalate_reason": "again", "escalate_class": "debug"})
        self.make_diag(4, 1)
        r = self.dispatch_diag(tid=4)
        self.assertEqual(decision(r), "deny")
        self.assertIn("already had 2 diagnoses (cap 2)", self.reason(r))

    def test_dg19_same_task_second_dispatch_denied_while_running(self):
        self.target(1)
        self.make_diag(2, 1)
        self.assertEqual(decision(self.dispatch_diag(tid=2)), "allow")
        self.escalate(1)
        r = self.dispatch_diag(tid=2)
        self.assertEqual(decision(r), "deny")
        self.assertIn("is already running", self.reason(r))

    def test_dg20_completed_target_denied(self):
        self.target(1)
        self.complete(1)
        self.make_diag(2, 1)
        r = self.dispatch_diag()
        self.assertEqual(decision(r), "deny")
        self.assertIn("already completed", self.reason(r))

    def test_dg21_underscore_task_update_leaves_session_counter(self):
        self.target(1)
        self.make_diag(2, 1)
        self.assertEqual(decision(self.dispatch_diag()), "allow")
        self.update("_diagnoses", metadata={"x": "y"})
        self.update("_diagnoses", status="completed")
        self.assertEqual(self.sA_state()["_diagnoses"], 1)

    def test_dg22_default_session_cap_is_four(self):
        # no diagnose_gate config: 2 per task, 4 per session; the fifth diagnosis of the session is denied
        for k in range(1, 6):
            self.target(k * 10)
            self.make_diag(k * 10 + 1, k * 10)
            r = self.dispatch_diag(tid=k * 10 + 1)
            if k < 5:
                self.assertEqual(decision(r), "allow", r.stdout)
                self.complete(k * 10 + 1)
            else:
                self.assertEqual(decision(r), "deny")
                self.assertIn("This session already ran 4 diagnoses (cap 4)", self.reason(r))

    def test_dg23_designer_diagnosis_without_haiku_round_denied(self):
        self.target(1, haiku=False)
        self.make_diag(2, 1)
        r = self.dispatch_diag(sub="designer", tid=2)
        self.assertEqual(decision(r), "deny")
        self.assertIn("no Haiku round", self.reason(r))

    def test_dg24_reviewer_claiming_diagnosis_denied(self):
        self.target(1)
        self.make_diag(2, 1)
        r = self.dispatch_diag(sub="reviewer", tid=2)
        self.assertEqual(decision(r), "deny")
        self.assertIn("dispatch designer with MODE: diagnose", self.reason(r))
        self.assertFalse(self.sA_state()["2"].get("owner"))
        self.assertFalse(self.sA_state()["2"].get("dispatched"))

    def test_dg25_designer_effort_medium_denied(self):
        self.target(1)
        self.make_diag(2, 1)
        r = self.dispatch_diag(sub="designer", tid=2, effort="medium")
        self.assertEqual(decision(r), "deny")
        self.assertIn("Reviewer agents run on Opus", self.reason(r))

    def test_dg26_sendmessage_to_design_run_allowed(self):
        self.create(1)
        self.assertEqual(decision(self.pre("designer", tid=1)), "allow")
        self.post("Agent", {"description": "task #1", "prompt": "p", "subagent_type": "designer"},
                  {"agentId": "dz-run-1"})  # the design run's agentId, recorded on #1 at launch
        r = self.pre(tool="SendMessage", omit_subagent=True, ti_extra={"to": "dz-run-1", "message": "more"})
        self.assertEqual(decision(r), "allow")

    def test_dg27_design_run_needs_no_prior_round(self):
        self.create(1)
        r = self.pre("designer", tid=1)
        self.assertEqual(decision(r), "allow", r.stdout)
        self.assertEqual(self.sA_state()["1"]["owner"], "designer")
        self.assertTrue(self.sA_state()["1"]["dispatched"])

    def test_dg28_designer_concurrency_capped_apart_from_reviewers(self):
        for i in range(1, 5):
            self.create(i)
            self.update(i, status="in_progress", owner="designer")
        for i in (1, 2, 3):
            self.assertEqual(decision(self.pre("designer", tid=i, ti_extra={"model": "opus"})), "allow", i)
        r = self.pre("designer", tid=4, ti_extra={"model": "opus"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Designer concurrency full: 3 of 3 designer tasks running", self.reason(r))
        # the reviewer cap is separate: a reviewer is still allowed while three designers run
        self.create(5)
        self.update(5, status="in_progress", owner="reviewer")
        self.assertEqual(decision(self.pre("reviewer", tid=5, ti_extra={"model": "opus"})), "allow")

    def test_dg29_designer_cap_from_env(self):
        env = {"TASK_GATE_DESIGNER_MAX_CONCURRENT": "1"}
        for i in (1, 2):
            self.create(i)
            self.update(i, status="in_progress", owner="designer")
        self.assertEqual(decision(self.pre("designer", tid=1, env=env, ti_extra={"model": "opus"})), "allow")
        r = self.pre("designer", tid=2, env=env, ti_extra={"model": "opus"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Designer concurrency full: 1 of 1 designer tasks running", self.reason(r))


class AdHoc(unittest.TestCase):
    """'#new' ad-hoc dispatch (synthetic adhoc-<n> tasks): creation, refusals, completion, readiness, edges and
    orphaned launches. Borrows T's harness helpers without inheriting T's tests."""
    setUp = T.setUp
    tearDown = T.tearDown
    _run = T._run
    post = T.post
    create = T.create
    update = T.update

    def pre(self, subagent="executor", sid="sA", env=None, ti_extra=None, omit_bg=False, agent_id=None):
        """Agent PreToolUse; run_in_background is true unless the test sets it."""
        extra = dict(ti_extra or {})
        if not omit_bg:
            extra.setdefault("run_in_background", True)
        return T.pre(self, subagent, sid=sid, env=env, ti_extra=extra, omit_bg=omit_bg, agent_id=agent_id)

    def sA_state(self, sid="sA"):
        with open(os.path.join(self.state, sid + ".json"), encoding="utf-8") as f:
            return json.load(f)

    def reason(self, r):
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]

    def ctx(self, r):
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def pool(self, n):
        return {"TASK_GATE_POOL_SIZE": str(n)}

    def launch(self, owner, env=None):
        """The executor's Agent PostToolUse (the launch posted)."""
        return self.post("Agent", {"description": "d", "prompt": "p", "subagent_type": owner}, {}, env=env)

    def stop(self, agent_type, sid="sA"):
        """SubagentStop: the executor's run ended."""
        return self._run(json.dumps({"session_id": sid, "hook_event_name": "SubagentStop",
                                     "agent_type": agent_type, "agent_id": "a1"}))

    def edit(self, fn, sid="sA"):
        path = os.path.join(self.state, sid + ".json")
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        fn(st)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(st, f)

    def test_adhoc_01_middle_dot_new_creates_adhoc_1(self):
        r = self.pre("executor", ti_extra={"description": "Qorvax Tel · #new fix the parser"})
        self.assertEqual(r.stdout, "")
        e = self.sA_state()["adhoc-1"]
        self.assertEqual((e["status"], e["owner"], e["dispatched"]), ("in_progress", "executor", True))
        self.assertEqual(e["metadata"], {"adhoc": True})
        self.assertEqual(e["subject"], "Qorvax Tel · #new fix the parser")
        self.assertEqual(e["blockedBy"], [])

    def test_adhoc_02_second_executor_gets_adhoc_2_and_task_form_is_case_insensitive(self):
        self.assertEqual(self.pre("executor", ti_extra={"description": "TASK #NEW one"}).stdout, "")
        self.assertEqual(self.pre("executor", ti_extra={"description": "task #new two"}).stdout, "")
        st = self.sA_state()
        self.assertEqual((st["adhoc-1"]["owner"], st["adhoc-2"]["owner"]), ("executor", "executor"))

    def test_adhoc_03_executor_owning_in_progress_task_can_still_run_adhoc(self):
        # ownership is per task id: an in_progress executor task does not block an ad-hoc run (replaces the old
        # one-in-progress-per-type refusal)
        self.create(1)
        self.update(1, status="in_progress", owner="executor")
        r = self.pre("executor", ti_extra={"description": "· #new", "run_in_background": True})
        self.assertEqual(decision(r), "allow")
        self.assertEqual(self.sA_state()["adhoc-1"]["owner"], "executor")

    def test_adhoc_04_completion_marks_completed_and_frees_pool_slot(self):
        env = self.pool(1)
        self.assertEqual(self.pre("executor", env=env, ti_extra={"description": "· #new"}).stdout, "")
        self.launch("executor", env)
        r = self.pre("executor", env=env, ti_extra={"description": "· #new"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Executor pool full: 1 of 1 running (#adhoc-1)", self.reason(r))
        self.assertNotIn("adhoc-2", self.sA_state())
        self.assertEqual(self.stop("executor").stdout, "")
        self.assertEqual(self.sA_state()["adhoc-1"]["status"], "completed")
        self.assertEqual(self.pre("executor", env=env, ti_extra={"description": "· #new"}).stdout, "")
        self.assertEqual(self.sA_state()["adhoc-2"]["owner"], "executor")
        with open(self.clog, encoding="utf-8") as f:
            recs = [json.loads(x) for x in f if x.strip()]
        self.assertIn(("adhoc-1", "executor"), [(x["task_id"], x["owner"]) for x in recs])

    def test_adhoc_05_never_ready_even_when_reset_to_pending(self):
        self.create(1)
        self.create(2)
        self.assertEqual(self.pre("executor", ti_extra={"description": "· #new"}).stdout, "")
        self.update("adhoc-1", status="pending", owner="")
        self.assertEqual(self.sA_state()["adhoc-1"]["status"], "pending")
        text = self.ctx(self.update(1, status="completed"))
        self.assertIn("#2", text)
        self.assertNotIn("adhoc-1", text)

    def test_adhoc_06_later_gate_refusal_leaves_no_adhoc_task(self):
        self.create(1)  # a ready task: a foreground #new is refused while it waits
        r = self.pre("executor", ti_extra={"description": "· #new", "run_in_background": False})
        self.assertEqual(decision(r), "deny")
        self.assertIn("run_in_background: true", self.reason(r))
        self.assertNotIn("adhoc-1", self.sA_state())
        r = self.pre("executor", ti_extra={"description": "· #new", "model": "sonnet"})
        self.assertEqual(decision(r), "deny")
        self.assertNotIn("adhoc-1", self.sA_state())
        self.assertEqual(self.sA_state()["1"]["status"], "pending")

    def test_adhoc_07_subagent_payload_denied(self):
        r = self.pre("executor", agent_id="a1", ti_extra={"description": "· #new"})
        self.assertEqual(decision(r), "deny")
        self.assertIn("Subagents may not dispatch agents", self.reason(r))
        self.assertFalse(os.path.exists(os.path.join(self.state, "sA.json")))

    def test_adhoc_08_adhoc_id_cannot_be_blocked_or_a_blocker(self):
        self.create(1)
        self.assertEqual(self.pre("executor", ti_extra={"description": "· #new"}).stdout, "")
        for ti in ({"taskId": "1", "addBlockedBy": ["adhoc-1"]}, {"taskId": "adhoc-1", "addBlockedBy": ["1"]}):
            r = self._run(json.dumps({"session_id": "sA", "hook_event_name": "PreToolUse",
                                      "tool_name": "TaskUpdate", "tool_input": ti, "cwd": self.root}))
            self.assertEqual(decision(r), "deny")
            self.assertIn("cannot be blocked or used as a blocker", self.reason(r))

    def test_adhoc_09_stuck_launch_is_dropped_by_the_next_new(self):
        self.assertEqual(self.pre("executor", ti_extra={"description": "· #new"}).stdout, "")
        self.edit(lambda st: st["adhoc-1"].update(dispatch_pending_at=time.time() - 200))  # no launch ever posted
        self.assertEqual(self.pre("executor", ti_extra={"description": "· #new"}).stdout, "")
        e = self.sA_state()["adhoc-1"]
        self.assertEqual(e["owner"], "executor")
        self.assertGreater(e["dispatch_pending_at"], time.time() - 100)

    def test_adhoc_10_orphan_new_is_pruned_by_the_next_numbered_dispatch(self):
        self.create(5)
        self.assertEqual(self.pre("executor", ti_extra={"description": "· #new"}).stdout, "")  # no PostToolUse
        self.edit(lambda st: st["adhoc-1"].update(dispatch_pending_at=time.time() - 200))  # its pending window passed
        self.assertEqual(self.pre("executor", ti_extra={"description": "qorvax-tel · #5"}).stdout, "")
        st = self.sA_state()
        self.assertNotIn("adhoc-1", st)
        self.assertEqual((st["5"]["status"], st["5"]["owner"]), ("in_progress", "executor"))
        self.assertEqual(len(st["5"]["rounds"]), 1)

    def test_adhoc_11_live_adhoc_run_refuses_a_numbered_dispatch(self):
        self.create(5)
        self.assertEqual(self.pre("executor", ti_extra={"description": "· #new"}).stdout, "")
        self.launch("executor")  # the launch posted: the ad-hoc run is live
        before = self.sA_state()["adhoc-1"]
        # ownership is per task id: a live ad-hoc run does not block a numbered dispatch (replaces the old refusal)
        r = self.pre("executor", ti_extra={"description": "· #5", "run_in_background": True})
        self.assertEqual(decision(r), "allow")
        st = self.sA_state()
        self.assertEqual(st["adhoc-1"], before)
        self.assertEqual((st["5"]["status"], st["5"]["owner"]), ("in_progress", "executor"))


def hook_module():
    """task-gate.py loaded as a module (for the pure parse_report); the hook runs as a subprocess elsewhere."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("task_gate_under_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def report_block(checks, scope="done", fo="none", blocker="none"):
    lines = ["REPORT"] + ["CHECK %s: %s" % (n, v) for n, v in checks] + [
        "FILES: none", "COMMIT: none", "SCOPE: " + scope, "FAILING-OUTPUT: " + fo, "BLOCKER: " + blocker,
        "END-REPORT"]
    return "\n".join(lines)


class ReportGate(unittest.TestCase):
    """Executor REPORT: parse_report, SubagentStop's last_report, the once-only ladder hint on the main session's
    next PostToolUse, and the completion warning. Borrows T's harness helpers without inheriting T's tests."""
    setUp = T.setUp
    tearDown = T.tearDown
    _run = T._run
    post = T.post
    create = T.create
    update = T.update

    def pre(self, subagent="executor", ti_extra=None):
        extra = {"run_in_background": True}
        extra.update(ti_extra or {})
        return T.pre(self, subagent, ti_extra=extra)

    def dispatch(self, tid=1, sub="executor"):
        self.create(tid)
        self.update(tid, status="in_progress", owner=sub)
        self.assertEqual(self.pre(sub, ti_extra={"description": "task #%d" % tid}).stdout, "")

    def stop(self, text, agent_type="executor", sid="sA"):
        """SubagentStop carrying the executor's final message."""
        return self._run(json.dumps({"session_id": sid, "hook_event_name": "SubagentStop",
                                     "agent_type": agent_type, "agent_id": "a1",
                                     "last_assistant_message": text}))

    def sA_state(self, sid="sA"):
        with open(os.path.join(self.state, sid + ".json"), encoding="utf-8") as f:
            return json.load(f)

    def ctx(self, r):
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""

    def test_parse_all_pass(self):
        r = hook_module().parse_report(report_block([("unit", "PASS"), ("lint", "PASS (0 errors)")]))
        self.assertEqual(r["checks"], [("unit", "PASS"), ("lint", "PASS")])
        self.assertEqual((r["scope"], r["failing_output"], r["blocker"]), ("done", None, None))

    def test_parse_one_fail(self):
        r = hook_module().parse_report(report_block([("unit", "PASS"), ("lint", "failed")],
                                                    scope="partial", fo="E501 too long"))
        self.assertEqual(r["checks"], [("unit", "PASS"), ("lint", "FAIL")])
        self.assertEqual((r["scope"], r["failing_output"]), ("partial", "E501 too long"))

    def test_parse_missing_block_is_none(self):
        m = hook_module()
        self.assertIsNone(m.parse_report("I finished the work."))
        self.assertIsNone(m.parse_report("CHECK a: PASS\nEND-REPORT"))  # no REPORT line
        self.assertIsNone(m.parse_report("REPORT\nCHECK a: PASS"))  # no END-REPORT line
        self.assertIsNone(m.parse_report(None))
        self.assertIsNone(m.parse_report(42))

    def test_parse_two_blocks_last_wins(self):
        text = report_block([("x", "FAIL")]) + "\nchatter\n" + report_block([("y", "PASS")])
        self.assertEqual(hook_module().parse_report(text)["checks"], [("y", "PASS")])

    def test_parse_garbage_never_raises(self):
        m = hook_module()
        self.assertIsNone(m.parse_report("\x00\xff REPORT END-REPORT random\n:::"))
        self.assertIsInstance(m.parse_report("REPORT\n\x00CHECK:::\nEND-REPORT"), dict)

    def test_parse_check_result_is_first_colon_pass_or_fail(self):
        m = hook_module()
        r = m.parse_report("REPORT\nCHECK pytest: PASS: 42 passed\nCHECK t: PASS (3:12)\n"
                           "CHECK u: FAIL (3:12)\nCHECK v: fail\nEND-REPORT")
        self.assertEqual(r["checks"], [("pytest", "PASS"), ("t", "PASS"), ("u", "FAIL"), ("v", "FAIL")])

    def test_parse_check_without_pass_or_fail_is_fail(self):
        r = hook_module().parse_report("REPORT\nCHECK a: maybe 3 of 4\nCHECK b\nEND-REPORT")
        self.assertEqual(r["checks"], [("a", "FAIL"), ("b", "FAIL")])

    def test_parse_markdown_decorated_report_lines(self):
        m = hook_module()
        text = "**REPORT**\n- CHECK a: PASS\n* CHECK b: FAIL\n**CHECK c:** PASS\n`CHECK d: PASS`\n" \
               "**SCOPE:** done\n**FAILING-OUTPUT:** none\n**BLOCKER**: none\n`END-REPORT`"
        r = m.parse_report(text)
        self.assertEqual(r["checks"], [("a", "PASS"), ("b", "FAIL"), ("c", "PASS"), ("d", "PASS")])
        self.assertEqual((r["scope"], r["failing_output"], r["blocker"]), ("done", None, None))

    def test_parse_decorated_end_report_only_block(self):
        r = hook_module().parse_report("__REPORT__\n- CHECK x: PASS\n**END-REPORT**")
        self.assertEqual(r["checks"], [("x", "PASS")])

    def test_passing_report_stores_no_fail_and_no_hint(self):
        self.dispatch(1)
        self.assertEqual(self.stop(report_block([("unit", "PASS")])).stdout, "")
        self.assertEqual(self.sA_state()["1"]["last_report"], {"fail": False})
        self.assertEqual(self.create(9).stdout, "")

    def test_missing_block_stores_fail_asking_for_it(self):
        self.dispatch(1)
        self.stop("I did the work.")
        lr = self.sA_state()["1"]["last_report"]
        self.assertTrue(lr["fail"])
        self.assertIn("no REPORT block", lr["step"])

    def test_round1_fail_hints_once_with_effort_high(self):
        self.dispatch(1)
        self.stop(report_block([("lint", "FAIL")], scope="partial", fo="E501"))
        lr = self.sA_state()["1"]["last_report"]
        self.assertEqual((lr["fail"], lr["failed_checks"]), (True, ["lint"]))
        ctx = self.ctx(self.create(9))
        self.assertIn("Executor REPORT for #1 failed: lint; next: retry the same executor at effort high", ctx)
        self.assertEqual(self.create(10).stdout, "")  # once only
        self.assertTrue(self.sA_state()["1"]["last_report"]["hinted"])

    def test_round2_fail_hint_names_diagnoser(self):
        self.dispatch(1)
        self.stop(report_block([("lint", "FAIL")]))
        self.assertEqual(self.pre("executor", ti_extra={"description": "task #1"}).stdout, "")  # round 2
        self.stop(report_block([("lint", "FAIL")]))
        self.assertIn("designer", self.ctx(self.create(9)))

    def test_no_edits_scope_says_split(self):
        self.dispatch(1)
        self.stop(report_block([], scope="no-edits", blocker="could not find the module"))
        lr = self.sA_state()["1"]["last_report"]
        self.assertTrue(lr["fail"])
        self.assertIn("split", lr["step"])

    def test_completed_failed_task_warns_and_is_not_denied(self):
        self.dispatch(1)
        self.stop(report_block([("lint", "FAIL")]))
        r = self.update(1, status="completed")
        hso = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", hso)
        ctx = hso["additionalContext"]
        self.assertIn("Task #1 was marked completed but its last executor REPORT failed (lint)", ctx)
        self.assertIn("next ladder step: retry the same executor at effort high", ctx)
        self.assertIn("Reopen it if the failure was real.", ctx)
        self.assertEqual(self.create(9).stdout, "")  # the warning already gave the hint

    def test_adhoc_run_gets_last_report_and_hint(self):
        r = self.pre("executor", ti_extra={"description": "Qorvax Tel · #new fix the parser"})
        self.assertEqual(r.stdout, "")
        self.stop(report_block([("lint", "FAIL")]))
        self.assertTrue(self.sA_state()["adhoc-1"]["last_report"]["fail"])
        self.assertIn("Executor REPORT for #adhoc-1 failed", self.ctx(self.create(9)))

    def test_non_executor_stop_leaves_tasks_alone(self):
        self.dispatch(1)
        self.stop(report_block([("lint", "FAIL")]), agent_type="reviewer")
        self.assertNotIn("last_report", self.sA_state()["1"])


class ParallelGate(unittest.TestCase):
    """Parallel dispatch: completion text, the passing-report preview, ready_at and ready_wait_sec, and hold.
    Borrows T's and ReportGate's harness helpers without inheriting their tests."""
    setUp = T.setUp
    tearDown = T.tearDown
    _run = T._run
    post = T.post
    create = T.create
    update = T.update
    clog_lines = T.clog_lines
    pre = ReportGate.pre
    dispatch = ReportGate.dispatch
    stop = ReportGate.stop
    sA_state = ReportGate.sA_state
    ctx = ReportGate.ctx

    def test_completion_text_dispatches_in_one_message_without_taskupdate(self):
        for i in (1, 2, 3):
            self.create(i)
        self.update(2, addBlockedBy=["1"])
        self.update(3, addBlockedBy=["1"])
        text = self.ctx(self.update(1, status="completed"))
        self.assertIn("ONE message", text)
        self.assertIn('subagent_type "executor"', text)
        self.assertIn("· #<id>", text)
        self.assertNotIn("TaskUpdate", text)
        self.assertNotIn('owner="executor"', text)

    def test_passing_report_names_the_dependents_it_unblocks(self):
        self.dispatch(1)
        self.create(2)
        self.create(3)
        self.update(2, addBlockedBy=["1"])
        self.update(3, addBlockedBy=["1"])
        self.assertEqual(self.stop(report_block([("unit", "PASS")], scope="done")).stdout, "")
        self.assertEqual(self.ctx(self.create(9)),
                         "#1 passed; once it is marked completed #2, #3 become ready — verify, mark it, "
                         "then dispatch them in one message.")
        self.assertEqual(self.create(10).stdout, "")  # once only

    def test_failing_report_names_no_dependents(self):
        self.dispatch(1)
        self.create(2)
        self.update(2, addBlockedBy=["1"])
        self.stop(report_block([("unit", "FAIL")], scope="partial", fo="E1"))
        self.assertNotIn("passed; once", self.ctx(self.create(9)))

    def test_passing_report_without_dependents_emits_nothing(self):
        self.dispatch(1)
        self.stop(report_block([("unit", "PASS")], scope="done"))
        self.assertEqual(self.create(9).stdout, "")

    def test_ready_at_set_on_create_and_when_last_blocker_completes(self):
        self.create(1)
        self.create(2)
        self.update(2, addBlockedBy=["1"])
        self.assertIsInstance(self.sA_state()["1"]["ready_at"], float)
        self.assertIsInstance(self.sA_state()["1"]["created_at"], float)
        self.assertNotIn("ready_at", self.sA_state()["2"])
        self.update(1, status="completed")
        self.assertIsInstance(self.sA_state()["2"]["ready_at"], float)

    def test_completion_log_carries_ready_wait_sec(self):
        self.dispatch(1)
        self.update(1, status="completed")
        recs = [r for r in self.clog_lines() if r.get("kind") == "task" and r.get("task_id") == "1"]
        self.assertEqual(len(recs), 1)
        self.assertGreaterEqual(recs[0]["ready_wait_sec"], 0)

    def test_held_task_is_skipped_by_completion_text(self):
        for i in (1, 2, 3):
            self.create(i)
        self.update(2, addBlockedBy=["1"])
        self.update(3, addBlockedBy=["1"])
        self.update(2, metadata={"hold": "waits for review"})
        text = self.ctx(self.update(1, status="completed"))
        self.assertIn('#3 "probe"', text)
        self.assertNotIn('#2 "probe"', text)

    def test_hold_removed_makes_task_ready_again(self):
        self.create(4)
        self.create(6)
        self.update(6, addBlockedBy=["4"])
        self.update(6, metadata={"hold": "later"})
        self.update(6, metadata={"hold": None})
        text = self.ctx(self.update(4, status="completed"))
        self.assertIn('#6 "probe"', text)
        self.assertIsInstance(self.sA_state()["6"]["ready_at"], float)

    def test_held_task_can_still_be_dispatched_explicitly(self):
        self.create(7)
        self.update(7, metadata={"hold": "parked"})
        self.assertEqual(self.pre("executor", ti_extra={"description": "task #7"}).stdout, "")


if __name__ == "__main__":
    unittest.main()
