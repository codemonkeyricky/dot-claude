#!/usr/bin/env python3
"""Tests for tools/local-llm/install.sh.

Run: python3 -I tools/local-llm/test_install.py

Each test builds a temp git repo on main with a local bare remote. The repo holds copies of the real install.sh and
hybrid-proxy.service, plus stub deploy.sh, setup.sh and claude-hybrid. Each run uses a fake HOME and XDG dirs, and
PATH stubs for systemctl and curl that append their argv to a per-test log. Nothing reaches real systemd, port 4000,
ollama or the real ~/.claude.
"""
import glob
import os
import shutil
import subprocess
import tempfile
import unittest

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
HEALTH_OK = '{"ok":true,"routing":"family","ollama":true,"gpt":false}'

SYSTEMCTL_STUB = '#!/bin/sh\necho "systemctl $*" >> "$STUB_LOG"\nexit 0\n'
CURL_STUB = '#!/bin/sh\necho "curl $*" >> "$STUB_LOG"\ncat "$STUB_HEALTH"\n'
DEPLOY_STUB = '#!/bin/sh\necho "deploy $*" >> "$STUB_LOG"\nexit 0\n'
SETUP_STUB = (
    '#!/bin/sh\n'
    'repo="$(cd "$(dirname "$0")/../.." && pwd)"\n'
    'echo "setup $repo" >> "$STUB_LOG"\n'
    'mkdir -p "$HOME/.local/bin"\n'
    'ln -sfn "$repo/tools/local-llm/claude-hybrid" "$HOME/.local/bin/claude-hybrid"\n'
    'exit 0\n'
)
LAUNCHER_STUB = '#!/bin/sh\necho "stub claude-hybrid"\n'
EXIT_BLOCK_LINE = "=" * 60
INSTRUCTIONS_HEADER = "claude-hybrid is installed. How to run it:"


class Run:
    def __init__(self, rc, out, err):
        self.rc, self.out, self.err = rc, out, err


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def write(path, body, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(path, mode)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="local-llm-install-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.tmp, "bin")
        self.log = os.path.join(self.tmp, "stub.log")
        self.health = os.path.join(self.tmp, "health.json")
        os.makedirs(self.home)
        os.makedirs(self.bin)
        write(self.health, HEALTH_OK)
        write(os.path.join(self.bin, "systemctl"), SYSTEMCTL_STUB, 0o755)
        write(os.path.join(self.bin, "curl"), CURL_STUB, 0o755)
        self.remote = os.path.join(self.tmp, "origin.git")
        self.repo = os.path.join(self.tmp, "checkout")
        self.make_repo()
        self.real_repo = os.path.realpath(self.repo)
        self.unit = os.path.join(self.home, ".config", "systemd", "user", "hybrid-proxy.service")
        self.link = os.path.join(self.home, ".local", "bin", "claude-hybrid")

    def env(self):
        return {
            "PATH": self.bin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.home,
            "XDG_CONFIG_HOME": os.path.join(self.home, ".config"),
            "XDG_STATE_HOME": os.path.join(self.home, ".local", "state"),
            "CLAUDE_DIR": os.path.join(self.home, ".claude"),
            "TMPDIR": self.tmp,
            "STUB_LOG": self.log,
            "STUB_HEALTH": self.health,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    def git(self, cwd, *args):
        proc = subprocess.run(["git", *args], cwd=cwd, env=self.env(), capture_output=True, text=True, check=True)
        return proc.stdout

    def make_repo(self):
        self.git(self.tmp, "init", "-q", "--bare", self.remote)
        self.git(self.tmp, "init", "-q", self.repo)
        self.git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        files = {
            "README.md": "temp checkout\n",
            "deploy.sh": DEPLOY_STUB,
            "tools/local-llm/install.sh": read(os.path.join(SRC_DIR, "install.sh")),
            "tools/local-llm/hybrid-proxy.service": read(os.path.join(SRC_DIR, "hybrid-proxy.service")),
            "tools/local-llm/setup.sh": SETUP_STUB,
            "tools/local-llm/claude-hybrid": LAUNCHER_STUB,
        }
        for rel, body in files.items():
            mode = 0o644 if rel.endswith((".md", ".service")) else 0o755
            write(os.path.join(self.repo, rel), body, mode)
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", "temp copies of the install inputs")
        self.git(self.repo, "remote", "add", "origin", self.remote)
        self.git(self.repo, "push", "-q", "-u", "origin", "main")

    def install(self, *args):
        script = os.path.join(self.repo, "tools", "local-llm", "install.sh")
        proc = subprocess.run([script, *args], env=self.env(), cwd=self.tmp, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)
        return Run(proc.returncode, proc.stdout, proc.stderr)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        return [line.strip() for line in read(self.log).splitlines() if line.strip()]

    def backups(self):
        return sorted(glob.glob(self.unit + ".bak-*"))

    def test_help_prints_usage(self):
        r = self.install("--help")
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn("Usage: tools/local-llm/install.sh [--yes|--dry-run]", r.out)
        self.assertIn("deploy.sh on an old branch would roll the installed harness back to that branch.", r.out)
        self.assertEqual(self.calls(), [])

    def test_dry_run_changes_nothing(self):
        r = self.install("--dry-run")
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn("dry run, nothing changed", r.out)
        self.assertEqual(self.calls(), [])
        self.assertFalse(os.path.exists(self.unit))
        self.assertFalse(os.path.lexists(self.link))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config", "systemd")))
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")

    def test_non_main_branch_refused(self):
        self.git(self.repo, "checkout", "-q", "-b", "claude-hybrid-mix")
        r = self.install("--yes")
        self.assertEqual(r.rc, 1, r.out + r.err)
        self.assertIn("not main", r.err)
        self.assertEqual(self.calls(), [])
        self.assertFalse(os.path.exists(self.unit))

    def test_dirty_checkout_refused(self):
        with open(os.path.join(self.repo, "README.md"), "a", encoding="utf-8") as fh:
            fh.write("local edit\n")
        r = self.install("--yes")
        self.assertEqual(r.rc, 1, r.out + r.err)
        self.assertIn("uncommitted changes", r.err)
        self.assertEqual(self.calls(), [])
        self.assertFalse(os.path.exists(self.unit))

    def test_non_tty_without_yes_refused(self):
        r = self.install()
        self.assertEqual(r.rc, 1, r.out + r.err)
        self.assertIn("not a terminal; re-run with --yes", r.err)
        self.assertEqual(self.calls(), [])
        self.assertFalse(os.path.exists(self.unit))

    def test_full_yes_install_backs_up_old_unit_and_ends_with_instructions(self):
        old_unit = "[Service]\nExecStart=/usr/bin/python3 -I /old/checkout/tools/local-llm/hybrid-proxy.py\n"
        write(self.unit, old_unit)
        write(os.path.join(self.home, ".bashrc"), 'claude() { claude-route "$@"; }\n')
        r = self.install("--yes")
        self.assertEqual(r.rc, 0, r.out + r.err)

        unit = read(self.unit)
        self.assertIn("ExecStart=/usr/bin/python3 -I %s/tools/local-llm/hybrid-proxy.py\n" % self.real_repo, unit)
        self.assertNotIn("/REPLACE/WITH/CHECKOUT", unit)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(read(self.backups()[0]), old_unit)

        calls = self.calls()
        self.assertIn("deploy", calls)
        self.assertTrue(any(c.startswith("setup ") for c in calls), calls)
        self.assertIn("systemctl --user daemon-reload", calls)
        self.assertIn("systemctl --user enable hybrid-proxy", calls)
        self.assertIn("systemctl --user restart hybrid-proxy", calls)
        self.assertTrue(any(c.startswith("curl ") and c.endswith("/_hybrid/health") for c in calls), calls)

        self.assertTrue(os.path.islink(self.link))
        self.assertEqual(os.path.realpath(self.link), os.path.realpath(os.path.join(self.repo, "tools/local-llm/claude-hybrid")))

        self.assertIn("ok: router is up with family routing", r.out)
        self.assertLess(r.out.index("Optional cleanup"), r.out.index(INSTRUCTIONS_HEADER))
        lines = [line for line in r.out.splitlines() if line.strip()]
        self.assertEqual(lines[-1], EXIT_BLOCK_LINE)
        self.assertEqual(r.out.count(INSTRUCTIONS_HEADER), 1)

    def test_second_run_makes_no_new_backup(self):
        write(self.unit, "[Service]\nExecStart=/usr/bin/python3 -I /old/checkout/hybrid-proxy.py\n")
        first = self.install("--yes")
        self.assertEqual(first.rc, 0, first.out + first.err)
        self.assertEqual(len(self.backups()), 1)
        second = self.install("--yes")
        self.assertEqual(second.rc, 0, second.out + second.err)
        self.assertEqual(len(self.backups()), 1)
        self.assertIn(INSTRUCTIONS_HEADER, second.out)

    def test_health_without_family_routing_fails_and_prints_no_instructions(self):
        write(self.health, '{"ok":true,"routing":"direct"}')
        r = self.install("--yes")
        self.assertNotEqual(r.rc, 0, r.out)
        self.assertIn('router did not report routing "family"', r.err)
        self.assertNotIn(INSTRUCTIONS_HEADER, r.out)
        self.assertNotIn("How to run it", r.out)


if __name__ == "__main__":
    unittest.main()
