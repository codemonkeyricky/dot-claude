#!/usr/bin/env python3
"""Tests for tools/local-llm/claude-kill-bg.sh --match-config. Read-only: every run uses --dry-run.

Run: python3 -I tools/local-llm/test_claude_kill_bg.py

Each test copies bash to $HOME/.local/share/claude/versions/test-claude and starts it as "test-claude daemon" in a
temp working directory that holds a script named "daemon" which sleeps. The script therefore classifies these
processes as Claude daemon roots. HOME is a temp dir and a stub claude comes first on PATH, so real Claude processes
on this machine are not part of the classification. The tests assert only on their own fake daemons' pids. tearDown
kills the process groups the tests started, and nothing else.
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
KILL = os.path.join(SRC_DIR, "claude-kill-bg.sh")
HYBRID_PORT = "4000"
HYBRID_URL = "http://127.0.0.1:%s" % HYBRID_PORT
STOCK = "main=claude-sonnet-5-5 plan=claude-opus-5-5 exec=claude-haiku-5-5"
MAP_GPT = "main=gpt-6.2-sol[1m] plan=gpt-6.2-sol[1m] exec=claude-haiku-5-5"
MAP_GLOB = "main=gpt-6.2-sol1 plan=gpt-6.2-sol1 exec=claude-haiku-5-5"  # matches MAP_GPT as a glob, not literally


class KillBgMatchConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kill-bg-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.procs = []
        self.addCleanup(self.stop_daemons)
        self.home = os.path.join(self.tmp, "home")
        self.work = os.path.join(self.tmp, "work")
        self.bin = os.path.join(self.tmp, "bin")
        self.state = os.path.join(self.tmp, "state")
        for d in (self.home, self.work, self.bin, self.state):
            os.makedirs(d)
        versions = os.path.join(self.home, ".local", "share", "claude", "versions")
        os.makedirs(versions)
        self.claude_bin = os.path.join(versions, "test-claude")
        shutil.copy2(os.path.realpath(shutil.which("bash") or "/bin/bash"), self.claude_bin)
        os.chmod(self.claude_bin, 0o755)
        with open(os.path.join(self.work, "daemon"), "w", encoding="utf-8") as fh:
            fh.write("sleep 300\necho done\n")  # two commands, so bash does not exec sleep in place
        with open(os.path.join(self.bin, "claude"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(self.bin, "claude"), 0o755)

    def stop_daemons(self):
        for proc in self.procs:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=10)

    def start_daemon(self, env_extra):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.home}
        env.update(env_extra)
        proc = subprocess.Popen([self.claude_bin, "daemon"], cwd=self.work, env=env, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        for _ in range(200):  # wait until the child has exec'd the copy
            try:
                exe = os.readlink("/proc/%d/exe" % proc.pid)
                with open("/proc/%d/cmdline" % proc.pid, "rb") as fh:
                    argv = fh.read().split(b"\0")
                if exe == self.claude_bin and argv[1:2] == [b"daemon"]:
                    return proc.pid
            except OSError:
                pass
            time.sleep(0.05)
        self.fail("fake daemon did not start as expected")

    def run_kill(self, mode, own_env=None, match=True):
        args = [KILL, "--stale-for", mode]
        if match:
            args.append("--match-config")
        args.append("--dry-run")  # never --yes: the tests must not kill anything
        env = {
            "PATH": self.bin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.home,
            "XDG_STATE_HOME": self.state,
            "HYBRID_PORT": HYBRID_PORT,
            "GPT_PROXY_PORT": "18765",
            "GPT_ROUTER_PORT": "18766",
        }
        env.update(own_env or {})
        proc = subprocess.run(args, env=env, cwd=self.tmp, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        return proc.stdout

    @staticmethod
    def listed(out, pid):
        """The daemon listing line for pid (its text after the colon), or None when the daemon is current."""
        m = re.search(r"^  daemon pid %d: (.*)$" % pid, out, re.MULTILINE)
        return m.group(1) if m else None

    def hybrid_env(self, hybrid_map=None, local=None):
        env = {"ANTHROPIC_BASE_URL": HYBRID_URL}
        if hybrid_map is not None:
            env["CLAUDE_HYBRID"] = hybrid_map
        if local is not None:
            env["CLAUDE_LOCAL"] = local
        return env

    def test_same_mode_same_map_is_current(self):
        pid = self.start_daemon(self.hybrid_env(MAP_GPT))
        out = self.run_kill("hybrid", {"CLAUDE_HYBRID": MAP_GPT})
        self.assertIsNone(self.listed(out, pid), out)
        out = self.run_kill("hybrid", {"CLAUDE_HYBRID": MAP_GPT}, match=False)  # without --match-config: mode only
        self.assertIsNone(self.listed(out, pid), out)

    def test_same_mode_different_map_is_listed(self):
        pid = self.start_daemon(self.hybrid_env(MAP_GPT))
        out = self.run_kill("hybrid", {"CLAUDE_HYBRID": STOCK})
        line = self.listed(out, pid)
        self.assertIsNotNone(line, out)
        self.assertIn("mode hybrid", line)
        self.assertIn("configuration differs", line)
        out = self.run_kill("hybrid", {"CLAUDE_HYBRID": STOCK}, match=False)
        self.assertIsNone(self.listed(out, pid), out)

    def test_wrong_mode_line_does_not_claim_configuration(self):
        pid = self.start_daemon({})  # anthropic daemon
        out = self.run_kill("hybrid", {"CLAUDE_HYBRID": MAP_GPT})
        line = self.listed(out, pid)
        self.assertIsNotNone(line, out)
        self.assertEqual(line, "mode anthropic")

    def test_differing_claude_local_is_listed(self):
        pid = self.start_daemon(self.hybrid_env(MAP_GPT, local="1"))
        out = self.run_kill("hybrid", {"CLAUDE_HYBRID": MAP_GPT})
        self.assertIn("configuration differs", self.listed(out, pid) or "", out)
        pid2 = self.start_daemon(self.hybrid_env(MAP_GPT))
        out = self.run_kill("hybrid", {"CLAUDE_HYBRID": MAP_GPT, "CLAUDE_LOCAL": "1"})
        self.assertIn("configuration differs", self.listed(out, pid2) or "", out)
        # Only the value "1" counts as set: CLAUDE_LOCAL=0 on the daemon matches an unset launcher.
        pid3 = self.start_daemon(self.hybrid_env(MAP_GPT, local="0"))
        out = self.run_kill("hybrid", {"CLAUDE_HYBRID": MAP_GPT})
        self.assertIsNone(self.listed(out, pid3), out)

    def test_plain_daemon_is_current_for_stock_map_in_anthropic_mode(self):
        pid = self.start_daemon({})
        out = self.run_kill("anthropic")
        self.assertIsNone(self.listed(out, pid), out)
        out = self.run_kill("anthropic", {"CLAUDE_HYBRID": STOCK})
        self.assertIsNone(self.listed(out, pid), out)
        out = self.run_kill("anthropic", {"CLAUDE_HYBRID": ""})
        self.assertIsNone(self.listed(out, pid), out)
        # A non-stock all-Anthropic spec is a different configuration, so the plain daemon is stale for it.
        out = self.run_kill("anthropic", {"CLAUDE_HYBRID": "main=claude-fable-5-2 plan=claude-opus-5-5 exec=claude-haiku-5-5"})
        self.assertIsNotNone(self.listed(out, pid), out)

    def test_anthropic_daemon_with_other_map_is_listed(self):
        pid = self.start_daemon({"CLAUDE_HYBRID": "main=claude-fable-5-2 plan=claude-opus-5-5 exec=claude-haiku-5-5"})
        out = self.run_kill("anthropic", {"CLAUDE_HYBRID": STOCK})
        self.assertIn("configuration differs", self.listed(out, pid) or "", out)
        out = self.run_kill("anthropic", {"CLAUDE_HYBRID": "main=claude-fable-5-2 plan=claude-opus-5-5 exec=claude-haiku-5-5"})
        self.assertIsNone(self.listed(out, pid), out)

    def test_bracketed_ids_compare_literally(self):
        same = self.start_daemon(self.hybrid_env(MAP_GPT))
        glob = self.start_daemon(self.hybrid_env(MAP_GLOB))
        out = self.run_kill("hybrid", {"CLAUDE_HYBRID": MAP_GPT})
        self.assertIsNone(self.listed(out, same), out)
        self.assertIn("configuration differs", self.listed(out, glob) or "", out)

    def test_match_config_requires_stale_for(self):
        proc = subprocess.run([KILL, "--match-config", "--dry-run"], capture_output=True, text=True, timeout=60,
                              check=False, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.home,
                                                "XDG_STATE_HOME": self.state})
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("--match-config needs --stale-for", proc.stderr)


if __name__ == "__main__":
    unittest.main()
