"""Tests for read-nudge.py (PreToolUse on Read, Grep, Glob, Bash, Agent, Task).

Each test runs the hook as a subprocess with READ_NUDGE_STATE_DIR pointed into a temp directory.

Run: python3 -m pytest -q .claude/hooks/test_read_nudge.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "read-nudge.py")


class ReadNudgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="read-nudge-test-")
        self.state_dir = os.path.join(self.tmp, "state")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_raw(self, stdin_bytes, extra_env=None):
        env = dict(os.environ)
        env["READ_NUDGE_STATE_DIR"] = self.state_dir
        env.pop("CLAUDE_READ_NUDGE", None)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, "-I", HOOK],
            input=stdin_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return proc

    def call(self, tool="Read", sid="sess-1", extra=None, extra_env=None):
        payload = {"session_id": sid, "hook_event_name": "PreToolUse", "tool_name": tool}
        if extra:
            payload.update(extra)
        return self.run_raw(json.dumps(payload).encode("utf-8"), extra_env)

    def state_file(self, sid="sess-1"):
        return os.path.join(self.state_dir, sid + ".json")

    def streak(self, sid="sess-1"):
        with open(self.state_file(sid), "r", encoding="utf-8") as fh:
            return json.load(fh)["streak"]

    def message(self, proc):
        out = json.loads(proc.stdout.decode("utf-8"))
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        return hso["additionalContext"]

    def assert_silent(self, proc):
        self.assertEqual(proc.stdout, b"")

    def test_a_nudge_cadence_every_third_read(self):
        self.assert_silent(self.call())
        self.assert_silent(self.call())
        self.assertIn("3 reads", self.message(self.call()))
        self.assert_silent(self.call())
        self.assert_silent(self.call())
        self.assertIn("6 reads", self.message(self.call()))

    def test_b_agent_resets_streak(self):
        self.call()
        self.call()
        self.assert_silent(self.call(tool="Agent"))
        self.assertEqual(self.streak(), 0)
        self.assert_silent(self.call())
        self.assert_silent(self.call())

    def test_c_task_resets_streak(self):
        self.call()
        self.call()
        self.assert_silent(self.call(tool="Task"))
        self.assertEqual(self.streak(), 0)

    def test_d_mixed_read_tools_count(self):
        self.assert_silent(self.call(tool="Grep"))
        self.assert_silent(self.call(tool="Glob"))
        self.assertIn("3 reads", self.message(self.call(tool="Bash")))
        self.assert_silent(self.call(tool="Read"))
        self.assertEqual(self.streak(), 4)

    def test_e_other_tools_do_not_change_streak(self):
        self.call()
        self.call()
        self.assert_silent(self.call(tool="Edit"))
        self.assertEqual(self.streak(), 2)
        self.assertIn("3 reads", self.message(self.call()))

    def test_f_subagent_payload_is_silent_and_untouched(self):
        self.assert_silent(self.call(extra={"agent_id": "a1"}))
        self.assert_silent(self.call(extra={"agent_type": "Explore"}))
        self.assertFalse(os.path.exists(self.state_file()))

    def test_g_kill_switch(self):
        for _ in range(4):
            self.assert_silent(self.call(extra_env={"CLAUDE_READ_NUDGE": "0"}))
        self.assertFalse(os.path.exists(self.state_file()))

    def test_h_garbage_stdin_fails_open(self):
        proc = self.run_raw(b"this is not json {{{")
        self.assert_silent(proc)

    def test_i_missing_session_id_ignored(self):
        proc = self.run_raw(json.dumps({"tool_name": "Read"}).encode("utf-8"))
        self.assert_silent(proc)

    def test_j_never_emits_permission_decision(self):
        outputs = []
        for _ in range(7):
            outputs.append(self.call().stdout.decode("utf-8"))
        joined = "".join(outputs)
        self.assertNotIn("permissionDecision", joined)
        self.assertIn("3 reads", joined)

    def test_k_sessions_are_independent(self):
        self.call(sid="sess-a")
        self.call(sid="sess-a")
        self.assert_silent(self.call(sid="sess-b"))
        self.assertIn("3 reads", self.message(self.call(sid="sess-a")))


if __name__ == "__main__":
    unittest.main()
