"""Tests for deploy.sh --prune and --prune --apply.

Every run sets CLAUDE_DIR and HOME to fresh temp directories, so the real ~/.claude is never read or
written. The old agent and script files are the newest committed versions found in this repo's own
history (no origin/main needed). The spaces, empty-subdirectory and git-failure cases use a
throwaway git repo built in a temp dir.

Run with: python3 -m pytest -q .claude/hooks
or:       python3 -I -m unittest discover -s .claude/hooks/tests -p 'test_deploy_prune.py' -v
"""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(TESTS, "..", "..", ".."))
DEPLOY = os.path.join(REPO, "deploy.sh")

# The 14 agent files removed from the repo (their newest committed versions are used).
OLD_AGENTS = [
    "diagnoser-1", "juun-ketrax", "kreeva-osh", "nyxa-prell", "oomrak-zhee", "plimm-oraxi",
    "pr-reviewer-1", "pr-reviewer-2", "pr-reviewer-3", "qorvax-tel", "thal-ummir", "vexlor-ain",
    "xilth-varo", "zyrene-vosk",
]
MODIFIED_AGENT = "qorvax-tel"  # preloaded with a local edit: must be kept
OLD_SCRIPT = "gen_executors.py"  # a script removed from the repo, preloaded at scripts/ top level

GIT_ENV = dict(
    os.environ,
    GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
    GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid",
)


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def block(out, header):
    """Indented items printed under the header line that starts with `header`."""
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(header))
    items = []
    for line in lines[start + 1:]:
        if not line.startswith("  "):
            break
        items.append(line.strip())
    return items


def snapshot(root):
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                snap[rel] = ("link", os.readlink(full))
            elif os.path.isdir(full):
                snap[rel] = ("dir", None)
            else:
                with open(full, "rb") as fh:
                    snap[rel] = ("file", fh.read())
    return snap


class PruneBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="deploy-prune-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.claude = os.path.join(self.tmp, "claude")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def run_deploy(self, *args, script=DEPLOY, claude=None, path=None):
        env = dict(os.environ, HOME=self.home, CLAUDE_DIR=claude or self.claude)
        if path is not None:
            env["PATH"] = path
        return subprocess.run(["bash", script, *args], env=env, capture_output=True,
                              text=True, timeout=300)

    def assert_no_install(self):
        self.assertFalse(os.path.exists(os.path.join(self.claude, "settings.json")))
        self.assertFalse(os.path.exists(os.path.join(self.claude, "CLAUDE.md")))
        self.assertEqual(os.listdir(self.home), [])


class PruneHistoryTests(PruneBase):
    """Old agents and scripts from this repo's real history, preloaded into a temp target."""

    def git_out(self, *args, text=False):
        return subprocess.run(["git", "-C", REPO, *args], capture_output=True, check=True,
                              text=text)

    def newest_version(self, rel):
        """Bytes of the newest commit (reachable from HEAD) in which rel existed, or skip."""
        try:
            revs = self.git_out("rev-list", "HEAD", "--", rel, text=True).stdout.split()
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("git history is not available")
        for commit in revs:
            probe = subprocess.run(["git", "-C", REPO, "cat-file", "-e", commit + ":" + rel])
            if probe.returncode == 0:
                return self.git_out("cat-file", "blob", commit + ":" + rel).stdout
        self.skipTest("no committed version of %s in history" % rel)

    def preload(self):
        agents = os.path.join(self.claude, "agents")
        self.old = {}
        for name in OLD_AGENTS:
            data = self.newest_version(".claude/agents/%s.md" % name)
            self.old[name] = data
            if name == MODIFIED_AGENT:
                data = data + b"# local edit, not in any commit\n"
            write(os.path.join(agents, name + ".md"), data)
        write(os.path.join(agents, "mine.md"), b"# my own agent\n")
        write(os.path.join(self.claude, "hooks", "state", "x.json"), b'{"state": 1}\n')
        outside = os.path.join(self.tmp, "outside.md")
        write(outside, self.old["zyrene-vosk"])
        os.symlink(outside, os.path.join(agents, "linked.md"))
        # Tracked now: kept whatever their content (read-nudge.py is preloaded with an old copy).
        with open(os.path.join(REPO, ".claude", "hooks", "main-readonly.py"), "rb") as fh:
            self.tracked_bytes = fh.read()
        write(os.path.join(self.claude, "hooks", "main-readonly.py"), self.tracked_bytes)
        write(os.path.join(self.claude, "hooks", "read-nudge.py"), b"# old copy\n")
        self.outside = outside

    def expected_removed(self):
        return sorted(name + ".md" for name in OLD_AGENTS if name != MODIFIED_AGENT)

    def test_preview_changes_nothing_and_lists_unmodified_old_agents(self):
        self.preload()
        before = snapshot(self.claude)
        result = self.run_deploy("--prune")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(snapshot(self.claude), before)
        self.assert_no_install()
        removable = sorted(block(result.stdout, "would remove ("))
        self.assertEqual(removable, sorted("agents/" + n for n in self.expected_removed()))
        self.assertEqual(len(removable), 13)
        kept = block(result.stdout, "kept, locally modified")
        self.assertEqual(kept, ["agents/" + MODIFIED_AGENT + ".md"])
        self.assertIn("kept, symbolic link", result.stdout)
        self.assertIn("agents/linked.md", block(result.stdout, "kept, symbolic link"))

    def test_apply_removes_exactly_the_unmodified_old_agents(self):
        self.preload()
        result = self.run_deploy("--prune", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        agents = os.path.join(self.claude, "agents")
        for name in OLD_AGENTS:
            present = os.path.exists(os.path.join(agents, name + ".md"))
            self.assertEqual(present, name == MODIFIED_AGENT, name)
        printed = sorted(line[len("removed "):] for line in result.stdout.splitlines()
                         if line.startswith("removed "))
        self.assertEqual(printed, sorted("agents/" + n for n in self.expected_removed()))
        # Modified copy, user file, runtime state, symlink and tracked files all survive.
        with open(os.path.join(agents, MODIFIED_AGENT + ".md"), "rb") as fh:
            self.assertEqual(fh.read(), self.old[MODIFIED_AGENT] + b"# local edit, not in any commit\n")
        self.assertTrue(os.path.exists(os.path.join(agents, "mine.md")))
        self.assertTrue(os.path.exists(os.path.join(self.claude, "hooks", "state", "x.json")))
        self.assertTrue(os.path.islink(os.path.join(agents, "linked.md")))
        self.assertTrue(os.path.exists(self.outside))
        with open(os.path.join(self.claude, "hooks", "main-readonly.py"), "rb") as fh:
            self.assertEqual(fh.read(), self.tracked_bytes)
        self.assertTrue(os.path.exists(os.path.join(self.claude, "hooks", "read-nudge.py")))
        self.assert_no_install()

    def test_old_script_removed_and_scripts_dir_kept(self):
        scripts = os.path.join(self.claude, "scripts")
        write(os.path.join(scripts, OLD_SCRIPT),
              self.newest_version(".claude/scripts/" + OLD_SCRIPT))
        write(os.path.join(scripts, "mine.sh"), b"echo mine\n")
        result = self.run_deploy("--prune", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(os.path.exists(os.path.join(scripts, OLD_SCRIPT)))
        self.assertTrue(os.path.exists(os.path.join(scripts, "mine.sh")))
        self.assertTrue(os.path.isdir(scripts))
        self.assert_no_install()

    def test_missing_target_exits_zero(self):
        missing = os.path.join(self.tmp, "does-not-exist")
        for args in (("--prune",), ("--prune", "--apply")):
            result = self.run_deploy(*args, claude=missing)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("nothing to prune", result.stdout)
        self.assertFalse(os.path.exists(missing))

    def test_usage_errors_exit_2(self):
        for args in (("--apply",), ("--prune", "--apply", "extra"), ("--dry-run", "extra"),
                     ("--prune", "--prune"), ("--bogus",)):
            result = self.run_deploy(*args)
            self.assertEqual(result.returncode, 2, args)
            self.assertIn("usage:", result.stderr)
            self.assertIn("--prune [--apply]", result.stderr)
        self.assert_no_install()


class PruneIsolatedRepoTests(PruneBase):
    """A throwaway repo with a path containing spaces, an emptied scripts subdirectory, and a
    history that a fake git can refuse."""

    def git(self, root, *args):
        subprocess.run(["git", "-C", root, "-c", "commit.gpgsign=false", *args],
                       env=GIT_ENV, check=True, capture_output=True)

    def make_repo(self):
        root = os.path.join(self.tmp, "repo")
        os.makedirs(root)
        shutil.copy2(DEPLOY, os.path.join(root, "deploy.sh"))
        self.git(root, "init", "-q")
        write(os.path.join(root, ".claude", "agents", "my old agent.md"), b"old agent\n")
        write(os.path.join(root, ".claude", "hooks", "keep.py"), b"print(1)\n")
        write(os.path.join(root, ".claude", "scripts", "tools", "helper.py"), b"helper\n")
        self.git(root, "add", ".claude")
        self.git(root, "commit", "-q", "-m", "add files")
        self.git(root, "rm", "-q", ".claude/agents/my old agent.md",
                 ".claude/scripts/tools/helper.py")
        self.git(root, "commit", "-q", "-m", "remove files")
        # Target: the removed files, a tracked file, and a user file in scripts/.
        write(os.path.join(self.claude, "agents", "my old agent.md"), b"old agent\n")
        write(os.path.join(self.claude, "hooks", "keep.py"), b"print(1)\n")
        write(os.path.join(self.claude, "scripts", "tools", "helper.py"), b"helper\n")
        write(os.path.join(self.claude, "scripts", "mine.sh"), b"echo mine\n")
        return os.path.join(root, "deploy.sh")

    def test_spaces_and_emptied_subdirectory(self):
        script = self.make_repo()
        preview = self.run_deploy("--prune", script=script)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(block(preview.stdout, "would remove ("),
                         ["agents/my old agent.md", "scripts/tools/helper.py"])
        self.assertEqual(block(preview.stdout, "would remove empty directory"), ["scripts/tools/"])
        self.assertTrue(os.path.exists(os.path.join(self.claude, "agents", "my old agent.md")))

        result = self.run_deploy("--prune", "--apply", script=script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.claude, "agents", "my old agent.md")))
        self.assertFalse(os.path.exists(os.path.join(self.claude, "scripts", "tools")))
        self.assertTrue(os.path.isdir(os.path.join(self.claude, "scripts")))
        self.assertTrue(os.path.exists(os.path.join(self.claude, "scripts", "mine.sh")))
        self.assertTrue(os.path.exists(os.path.join(self.claude, "hooks", "keep.py")))
        self.assert_no_install()

    def test_history_failure_deletes_nothing(self):
        script = self.make_repo()
        fake_bin = os.path.join(self.tmp, "bin")
        os.makedirs(fake_bin)
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        fake = os.path.join(fake_bin, "git")
        write(fake, ("#!/bin/sh\n"
                     "for a in \"$@\"; do\n"
                     "  if [ \"$a\" = log ]; then echo 'fake git: log refused' >&2; exit 1; fi\n"
                     "done\n"
                     "exec \"%s\" \"$@\"\n" % real_git).encode())
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        before = snapshot(self.claude)
        result = self.run_deploy("--prune", "--apply", script=script,
                                 path=fake_bin + os.pathsep + os.environ.get("PATH", ""))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nothing deleted", result.stderr)
        self.assertEqual(snapshot(self.claude), before)
        self.assert_no_install()


if __name__ == "__main__":
    unittest.main()
