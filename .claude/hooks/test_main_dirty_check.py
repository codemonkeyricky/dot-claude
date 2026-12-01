"""Tests for main-dirty-check.py (PreToolUse and PostToolUse on Bash|PowerShell).

Each test builds a temp git repo and runs the hook as a subprocess, with the log, state and harness
config redirected into the temp directory.

Run: python3 -m pytest -q test_main_dirty_check.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main-dirty-check.py")


def git(repo, *args):
    subprocess.run(["git", "-C", repo, "-c", "user.name=test", "-c", "user.email=test@example.invalid"]
                   + list(args), check=True, capture_output=True)


class MainDirtyCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="main-dirty-check-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        self.outside = os.path.join(self.tmp, "outside")
        self.log = os.path.join(self.tmp, "log", "main-dirty-check.log")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.repo)
        os.makedirs(self.outside)
        git(self.repo, "init", "-q")
        self.write("a.txt", "one\n")
        self.write("b.txt", "bee\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        self.config = os.path.join(self.tmp, "harness.local.json")
        self.set_config({})

    def set_config(self, data):
        with open(self.config, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def write(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def run_hook(self, payload, extra_env=None):
        env = dict(os.environ)
        env.pop("CLAUDE_LOCAL", None)
        env["CLAUDE_HARNESS_CONFIG"] = self.config
        env["CLAUDE_HOOK_LOG_DIR"] = os.path.dirname(self.log)
        env["DIRTY_CHECK_STATE_DIR"] = self.state
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run([sys.executable, "-I", HOOK], input=json.dumps(payload).encode("utf-8"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return proc.stdout.decode("utf-8")

    def payload(self, event, cmd, cwd=None, tid="tool-1", **extra):
        data = {"session_id": "sess-1", "hook_event_name": event, "tool_name": "Bash",
                "tool_use_id": tid, "tool_input": {"command": cmd}, "cwd": cwd or self.repo}
        data.update(extra)
        return data

    def pre_post(self, cmd, cwd=None, pre_cmd=None, mutate=None, **extra_pre):
        """Run Pre, apply mutate(), then Post. Returns the Post stdout."""
        self.run_hook(self.payload("PreToolUse", pre_cmd or cmd, cwd, **extra_pre))
        if mutate:
            mutate()
        return self.run_hook(self.payload("PostToolUse", cmd, cwd, **extra_pre))

    def assert_blocked(self, out, rel):
        obj = json.loads(out)
        self.assertEqual(obj["decision"], "block")
        self.assertIn("files changed during this call in", obj["reason"])
        self.assertNotIn("main session", obj["reason"])
        self.assertIn(rel, obj["reason"])
        self.assertIn("Main must not edit code. Check who made the change first; revert only if unintended, "
                      "and delegate edits to an executor.", obj["reason"])
        return obj

    def read_log(self):
        with open(self.log, encoding="utf-8") as f:
            return f.read()

    def test_modified_tracked_file_blocks_and_logs(self):
        out = self.pre_post("npx prettier --write a.txt", mutate=lambda: self.write("a.txt", "changed\n"))
        self.assert_blocked(out, "a.txt")
        self.assertRegex(self.read_log(), r"FLAG session=sess-1 root=.*repo files=a\.txt")

    def test_snapshot_removed_after_post(self):
        # "echo hi" is read-only now (no snapshot), so use a command that may write.
        self.run_hook(self.payload("PreToolUse", "python gen.py"))
        self.assertEqual(os.listdir(self.state), ["dirty-sess-1-tool-1.json"])
        self.run_hook(self.payload("PostToolUse", "python gen.py"))
        self.assertEqual(os.listdir(self.state), [])

    def test_unchanged_is_silent(self):
        out = self.pre_post("git status")
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(self.log))

    def test_already_dirty_file_modified_again_blocks(self):
        self.write("a.txt", "dirty once\n")
        out = self.pre_post("sed -i s/x/y/ a.txt", mutate=lambda: self.write("a.txt", "dirty twice!!\n"))
        self.assert_blocked(out, "a.txt")

    def test_already_dirty_same_size_mtime_change_blocks(self):
        self.write("a.txt", "dirty 1\n")

        def touch_same_size():
            self.write("a.txt", "dirty 2\n")
            path = os.path.join(self.repo, "a.txt")
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

        out = self.pre_post("touch a.txt", mutate=touch_same_size)
        self.assert_blocked(out, "a.txt")

    def test_already_dirty_untouched_is_silent(self):
        self.write("a.txt", "dirty\n")
        self.assertEqual(self.pre_post("ls"), "")

    def test_subagent_payload_is_silent(self):
        out = self.pre_post("npx prettier --write a.txt", mutate=lambda: self.write("a.txt", "changed\n"),
                            agent_id="agent-1")
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(self.state))

    def test_dirty_check_false_is_silent(self):
        self.set_config({"dirty_check": False})
        out = self.pre_post("npx prettier --write a.txt", mutate=lambda: self.write("a.txt", "changed\n"))
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(self.state))

    def test_exempt_env_session_is_silent(self):
        self.set_config({"exempt_env": {"HOOK_TEST_ROLE": ["bot-*"]}})
        self.run_hook(self.payload("PreToolUse", "echo"), {"HOOK_TEST_ROLE": "bot-1"})
        self.write("a.txt", "changed\n")
        out = self.run_hook(self.payload("PostToolUse", "echo"), {"HOOK_TEST_ROLE": "bot-1"})
        self.assertEqual(out, "")

    def test_local_mode_is_silent(self):
        self.run_hook(self.payload("PreToolUse", "echo"), {"CLAUDE_LOCAL": "1"})
        self.assertFalse(os.path.exists(self.state))

    def test_cd_into_repo_from_outside_cwd_is_detected(self):
        cmd = 'cd "%s" && npx prettier --write a.txt' % self.repo
        out = self.pre_post(cmd, cwd=self.outside, mutate=lambda: self.write("a.txt", "changed\n"))
        self.assert_blocked(out, "a.txt")

    def test_git_dash_c_target_is_detected(self):
        cmd = "git -C %s checkout -- . ; python gen.py" % self.repo
        out = self.pre_post(cmd, cwd=self.outside, mutate=lambda: self.write("b.txt", "other\n"))
        self.assert_blocked(out, "b.txt")

    def test_missing_snapshot_on_post_is_silent(self):
        self.write("a.txt", "changed\n")
        out = self.run_hook(self.payload("PostToolUse", "npx prettier --write a.txt"))
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(self.log))

    def test_change_only_under_plans_is_ignored(self):
        # .claude may be tracked in a git repo; without a tracked file here the whole .claude/ dir would be an
        # untracked entry (default -unormal lists directories) and not match the .claude/plans/ prefix.
        self.write(".claude/keep.txt", "k\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "keep .claude")

        def make_plan():
            os.makedirs(os.path.join(self.repo, ".claude", "plans"), exist_ok=True)
            self.write(".claude/plans/p.md", "plan\n")

        out = self.pre_post("cp x .claude/plans/p.md", mutate=make_plan)
        self.assertEqual(out, "")

    def test_git_add_commit_call_is_silent(self):
        self.write("a.txt", "changed\n")

        def add_commit():
            git(self.repo, "add", "a.txt")
            git(self.repo, "commit", "-q", "-m", "y")

        out = self.pre_post("git add a.txt && git commit -m y", mutate=add_commit)
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(self.state))

    def test_git_add_in_mixed_call_is_silent(self):
        # Status code changes from " M" to "M " with the file untouched: not a change.
        self.write("a.txt", "changed\n")
        out = self.pre_post("git add a.txt && true", mutate=lambda: git(self.repo, "add", "a.txt"))
        self.assertEqual(out, "")

    def test_git_stash_call_is_silent(self):
        self.write("a.txt", "changed\n")
        out = self.pre_post("git stash push -q", mutate=lambda: git(self.repo, "stash", "push", "-q"))
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(self.state))

    def test_git_merge_conflict_call_is_silent(self):
        base = subprocess.run(["git", "-C", self.repo, "rev-parse", "--abbrev-ref", "HEAD"],
                              capture_output=True, check=True).stdout.decode("utf-8").strip()
        git(self.repo, "checkout", "-q", "-b", "other")
        self.write("a.txt", "theirs\n")
        git(self.repo, "commit", "-q", "-am", "theirs")
        git(self.repo, "checkout", "-q", base)
        self.write("a.txt", "ours\n")
        git(self.repo, "commit", "-q", "-am", "ours")

        def merge():
            proc = subprocess.run(["git", "-C", self.repo, "-c", "user.name=test",
                                   "-c", "user.email=test@example.invalid", "merge", "other"],
                                  capture_output=True)
            self.assertNotEqual(proc.returncode, 0, "merge should conflict")

        out = self.pre_post("git merge other", mutate=merge)
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(self.state))

    def test_echo_redirect_into_repo_still_blocks(self):
        out = self.pre_post("echo x > f.py", mutate=lambda: self.write("f.py", "x\n"))
        self.assert_blocked(out, "f.py")

    def test_py_script_writing_repo_file_still_blocks(self):
        out = self.pre_post("py -3 script.py", mutate=lambda: self.write("b.txt", "other\n"))
        self.assert_blocked(out, "b.txt")

    def test_new_untracked_directory_still_blocks(self):
        def make_dir():
            self.write("newdir/f.txt", "x\n")

        out = self.pre_post("mkdir -p newdir && py gen.py", mutate=make_dir)
        self.assert_blocked(out, "newdir/")

    def test_head_moved_by_mixed_call_blocks(self):
        def edit_and_commit():
            self.write("a.txt", "changed\n")
            git(self.repo, "commit", "-q", "-am", "y")

        out = self.pre_post("py fix.py && git commit -q -am y", mutate=edit_and_commit)
        obj = json.loads(out)
        self.assertEqual(obj["decision"], "block")
        self.assertIn("HEAD moved during this call in", obj["reason"])
        self.assertIn("(may be another session)", obj["reason"])
        self.assertNotIn("main session", obj["reason"])

    def test_git_calls_with_quoted_text_or_cd_are_git_only(self):
        heredoc_msg = ("git add -A && git commit -m \"$(cat <<'EOF'\nmsg line\n\nCo-Authored-By: X\nEOF\n)\"")
        cases = [
            heredoc_msg,
            'git commit -m "a -> b"',
            'git commit -m "fix a; b"',
            'git merge x -m "merge a && b"',
            "cd %s && git pull" % self.repo,
            "cd repo && git merge --no-ff fix/x",
            "git -C %s merge x" % self.repo,
            "git commit -F - <<'EOF'\nmsg line\nEOF\n",
            "git log > /dev/null",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                out = self.pre_post(cmd, mutate=lambda: git(self.repo, "commit", "-q", "--allow-empty", "-m", "moved"))
                self.assertEqual(out, "")

    def test_non_git_or_unreadable_calls_are_not_git_only(self):
        cases = [
            "git commit -m x && py fix.py",
            "git log > out.txt",
            'echo "$(rm x)"',
            "git commit -m $(date)",
            "git commit -m `date`",
            'git commit -m "oops',
            "git commit -m \"$(cat <<EOF\nmsg $(rm x)\nEOF\n)\"",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                out = self.pre_post(cmd, mutate=lambda: git(self.repo, "commit", "-q", "--allow-empty", "-m", "moved"))
                self.assertIn("HEAD moved", json.loads(out)["reason"])

    def test_read_only_call_skips_snapshot(self):
        for cmd in ["grep -r one .", "ls -la", "cat a.txt", "git log --oneline", "echo hi",
                    "find . -name '*.txt'", "gh pr list"]:
            self.run_hook(self.payload("PreToolUse", cmd))
        self.assertFalse(os.path.exists(self.state))

    def test_find_delete_is_not_read_only(self):
        self.run_hook(self.payload("PreToolUse", "find . -name a.txt -delete"))
        self.assertEqual(os.listdir(self.state), ["dirty-sess-1-tool-1.json"])

    def test_stale_snapshots_are_swept(self):
        os.makedirs(self.state)
        stale = os.path.join(self.state, "dirty-old-1.json")
        fresh = os.path.join(self.state, "dirty-other-1.json")
        for p in (stale, fresh):
            with open(p, "w", encoding="utf-8") as f:
                f.write("{}")
        two_hours_ago = time.time() - 7200
        os.utime(stale, (two_hours_ago, two_hours_ago))
        self.run_hook(self.payload("PreToolUse", "python gen.py", tid="tool-2"))
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(fresh))
        self.assertTrue(os.path.exists(os.path.join(self.state, "dirty-sess-1-tool-2.json")))

    def test_worktree_checkout_is_not_snapshotted(self):
        # An executor's checkout under .claude/worktrees/ is written by that executor, not main.
        wt = os.path.join(self.tmp, "proj", ".claude", "worktrees", "exec-1")
        os.makedirs(wt)
        git(wt, "init", "-q")
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("one\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "init")

        def mutate():
            with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
                f.write("changed\n")

        out = self.pre_post("npx prettier --write a.txt", cwd=wt, mutate=mutate)
        self.assertEqual(out, "")
        self.assertFalse(os.path.exists(self.log))

    def test_snapshot_stops_at_seven_second_budget(self):
        # Fake clock: each scan takes 3 s. Scans start at 0, 3 and 6 s; the third ends at 9 s,
        # past the 7 s budget, so it is dropped and the fourth root is never scanned.
        import importlib.util
        from unittest import mock
        spec = importlib.util.spec_from_file_location("main_dirty_check_budget", HOOK)
        md = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(md)
        clock = [0.0]
        roots = [os.path.join(self.tmp, "r%d" % i) for i in range(4)]

        def fake_scan(root):
            clock[0] += 3.0
            return {}

        with mock.patch.object(md, "find_roots", return_value=roots), \
                mock.patch.object(md, "scan", side_effect=fake_scan) as scan, \
                mock.patch.object(md, "head", return_value="h"), \
                mock.patch.object(md.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.dict(os.environ, {"DIRTY_CHECK_STATE_DIR": self.state}):
            md.pre(self.repo, "npx prettier --write a.txt", "sess-1", "tool-1")
        self.assertEqual(scan.call_count, 3)
        with open(os.path.join(self.state, "dirty-sess-1-tool-1.json"), encoding="utf-8") as f:
            self.assertEqual(sorted(json.load(f)["roots"]), sorted(roots[:2]))

    def test_garbage_stdin_fails_open(self):
        env = dict(os.environ)
        env["CLAUDE_HARNESS_CONFIG"] = self.config
        proc = subprocess.run([sys.executable, "-I", HOOK], input=b"not json {{{",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")


if __name__ == "__main__":
    unittest.main()
