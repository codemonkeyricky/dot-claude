import atexit, json, os, re, shutil, subprocess, sys, tempfile, unittest
HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main-readonly.py")
HOME = os.path.expanduser("~")
# Drive prefix for the POSIX-style fixture paths (/home/test/...). realpath() adds the drive on
# Windows, so the fixture must carry it there to round-trip; on POSIX it is empty.
DRIVE = os.path.splitdrive(os.getcwd())[0] if os.name == "nt" else ""
def _fx(s):
    return s.replace("/home/test/", DRIVE + "/home/test/")
# Hook subprocesses get a throwaway HOME and USERPROFILE, so deny-log lines never reach the real ~/.claude.
FAKE_HOME = tempfile.mkdtemp(prefix="mr-home-")
atexit.register(shutil.rmtree, FAKE_HOME, True)
os.makedirs(os.path.join(FAKE_HOME, ".claude", "hooks"), exist_ok=True)

# Machine-local config fixtures. The hook reads CLAUDE_HARNESS_CONFIG at import time.
_CFG_DIR = tempfile.mkdtemp(prefix="mr-cfg-")
atexit.register(shutil.rmtree, _CFG_DIR, True)
CFG = os.path.join(_CFG_DIR, "harness.local.json")
with open(CFG, "w", encoding="utf-8") as _f:
    json.dump({"readonly_scripts": [{"pattern": _fx(r"^/home/test/proj/(?:\.claude/worktrees/[^/]+/)?scripts/status\.sh$"),
                                     "flags": ["--json", "--expected"]}]}, _f)
EXEMPT_CFG = os.path.join(_CFG_DIR, "exempt.json")
with open(EXEMPT_CFG, "w", encoding="utf-8") as _f:
    json.dump({"exempt_env": {"HARNESS_TEST_ROLE": ["bot", "bot-*"]}}, _f)
NO_CFG = os.path.join(_CFG_DIR, "missing.json")  # never created
BAD_CFG = os.path.join(_CFG_DIR, "bad.json")
with open(BAD_CFG, "w", encoding="utf-8") as _f:
    _f.write("{not json")

def _env(env):
    e = dict(os.environ); e.pop("CLAUDE_MAIN_WRITE", None); e.pop("CLAUDE_JOB_DIR", None); e.pop("HARNESS_TEST_ROLE", None)
    e["CLAUDE_HARNESS_CONFIG"] = NO_CFG  # isolate from any live local config
    e["HOME"] = e["USERPROFILE"] = FAKE_HOME
    e.update(env or {})
    return e

def run(payload, env=None):
    r = subprocess.run([sys.executable, HOOK], input=payload if isinstance(payload, str) else json.dumps(payload),
                       capture_output=True, text=True, env=_env(env))
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else "allow"

def reason(payload):
    r = subprocess.run([sys.executable, HOOK], input=json.dumps(payload),
                       capture_output=True, text=True, env=_env(None))
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]

def _git_repo(path):
    """Makes path a git work tree (git init) and returns it, for tests that need code on disk."""
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init", "-q", path], check=True, capture_output=True)
    return path

class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.outside = tempfile.mkdtemp()  # symlink target, outside any allowed root
        os.makedirs(self.d + "/.claude/plans")
        self.link = self.d + "/.claude/plans/evil"
        os.symlink(self.outside, self.link)
    def tearDown(self):
        try:
            os.unlink(self.link)
        except OSError:
            pass
        shutil.rmtree(self.d, ignore_errors=True)
        shutil.rmtree(self.outside, ignore_errors=True)
    def p(self, tool, **ti): return {"tool_name": tool, "tool_input": ti, "cwd": self.d}
    def test_reads_allowed(self):
        for t in ["Read", "Grep", "Glob", "Agent", "WebFetch", "TaskCreate", "mcp__x__y", "EnterWorktree"]:
            self.assertEqual(run(self.p(t, file_path="/etc/passwd")), "allow", t)
    def test_plan_write_allowed(self):
        self.assertEqual(run(self.p("Write", file_path=self.d + "/.claude/plans/x.md")), "allow")
        self.assertEqual(run(self.p("Write", file_path=HOME + "/.claude/plans/x.md")), "allow")
        self.assertEqual(run(self.p("Edit", file_path=".claude/plans/x.md")), "allow")
    def test_other_allowed_paths(self):
        self.assertEqual(run(self.p("Write", file_path=HOME + "/.claude/projects/-home-test/memory/a.md")), "allow")
        self.assertEqual(run(self.p("Write", file_path="/j/tmp/a"), {"CLAUDE_JOB_DIR": "/j"}), "allow")
    @unittest.skipUnless(hasattr(os, "getuid"), "os.getuid is absent on this platform")
    def test_tmp_claude_uid_allowed(self):
        self.assertEqual(run(self.p("Write", file_path="/tmp/claude-%d/s/a.html" % os.getuid())), "allow")
    def test_code_write_denied_non_code_allowed(self):
        # policy: main may write anything that is not inside a git work tree. Each write tool is checked.
        repo = _git_repo(self.d + "/repo")
        for t, k in [("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")]:
            self.assertEqual(run(self.p(t, **{k: repo + "/src/a.ts"})), "deny", t)
            self.assertEqual(run(self.p(t, **{k: self.d + "/src/a.ts"})), "allow", t)
    def test_escapes_denied(self):
        # an escape from the plans root into a repo is code and denied; a plain escape to a non-code path is allowed
        repo = _git_repo(self.d + "/repo")
        os.symlink(repo, self.d + "/.claude/plans/to_repo")
        self.assertEqual(run(self.p("Write", file_path=self.d + "/.claude/plans/../../repo/f.py")), "deny")
        self.assertEqual(run(self.p("Write", file_path=self.d + "/.claude/plans/to_repo/f.py")), "deny")
        self.assertEqual(run(self.p("Write", file_path=self.d + "/.claude/plans/../../a")), "allow")
        self.assertEqual(run(self.p("Write", file_path=self.d + "/.claude/plans/evil/passwd")), "allow")
        self.assertEqual(run(self.p("Write", file_path=self.d + "/.claude/plansX/a")), "allow")
        self.assertEqual(run(self.p("Write", file_path=HOME + "/.claude/projects/x/notmemory/a")), "allow")
        self.assertEqual(run(self.p("Write", file_path="")), "deny")
    def test_bash_denied(self):
        # the shell policy denies a mutation only when its target is code: rm of a plain path is allowed for main
        repo = _git_repo(self.d + "/repo")
        for t in ["Bash", "PowerShell"]:
            self.assertEqual(run(self.p(t, command="rm x")), "allow", t)
            self.assertEqual(run(dict(self.p(t, command="rm x"), cwd=repo)), "deny", t)
    def test_subagent_allowed(self):
        for t, ti in [("Bash", {"command": "rm x"}), ("Write", {"file_path": "/x/a"})]:
            pl = self.p(t, **ti); pl["agent_id"] = "abc"; pl["agent_type"] = "general-purpose"
            self.assertEqual(run(pl), "allow")
    def test_exempt_env_roles(self):
        # exempt_env globs: "bot" exactly, and "bot-*" with a suffix, are exempt; near misses are not.
        ex = {"CLAUDE_HARNESS_CONFIG": EXEMPT_CFG}
        repo = _git_repo(self.d + "/repo")
        outside = repo + "/src/a.ts"  # code: denied for a non-exempt role
        code_rm = dict(self.p("Bash", command="rm x"), cwd=repo)  # a code-path mutation
        for role in ["bot", "bot-worker"]:
            env = dict(ex, HARNESS_TEST_ROLE=role)
            self.assertEqual(run(code_rm, env), "allow", role)
            self.assertEqual(run(self.p("Write", file_path=outside), env), "allow", role)
        for role in ["Bot-worker", "xbot-worker", "bots", ""]:
            env = dict(ex, HARNESS_TEST_ROLE=role)
            self.assertEqual(run(code_rm, env), "deny", repr(role))
            self.assertEqual(run(self.p("Write", file_path=outside), env), "deny", repr(role))
        self.assertEqual(run(code_rm, ex), "deny", "unset")
    def test_no_config_no_exemption(self):
        # With no config file (or a malformed one) nothing is exempt, even a matching value.
        code_rm = dict(self.p("Bash", command="rm x"), cwd=_git_repo(self.d + "/repo"))
        self.assertEqual(run(code_rm, {"HARNESS_TEST_ROLE": "bot"}), "deny")
        self.assertEqual(run(code_rm, {"CLAUDE_HARNESS_CONFIG": BAD_CFG, "HARNESS_TEST_ROLE": "bot"}), "deny")
    def test_failopen_and_killswitch(self):
        self.assertEqual(run("not json"), "allow")
        self.assertEqual(run(""), "allow")
        self.assertEqual(run(self.p("Bash", command="rm x"), {"CLAUDE_MAIN_WRITE": "1"}), "allow")
    def test_deny_reason_names_executor(self):
        old_names = ["qorvax-tel", "zyrene-vosk", "thal-ummir", "kreeva-osh", "vexlor-ain",
                     "nyxa-prell", "oomrak-zhee", "xilth-varo", "juun-ketrax", "plimm-oraxi"]
        repo = _git_repo(self.d + "/repo")
        for pl in [dict(self.p("Bash", command="rm x"), cwd=repo), self.p("Write", file_path=repo + "/src/a.ts")]:
            msg = reason(pl)
            self.assertIn('subagent_type="executor"', msg)
            for old in old_names:
                self.assertNotIn(old, msg)  # retired executor names


# Import the hook in-process with the test config active; the module reads it at import time.
import importlib.util
_prev_cfg = os.environ.get("CLAUDE_HARNESS_CONFIG")
os.environ["CLAUDE_HARNESS_CONFIG"] = CFG
try:
    _spec = importlib.util.spec_from_file_location("main_readonly", HOOK)
    mr = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(mr)
finally:
    if _prev_cfg is None:
        os.environ.pop("CLAUDE_HARNESS_CONFIG", None)
    else:
        os.environ["CLAUDE_HARNESS_CONFIG"] = _prev_cfg

ALLOWED = [
    "git -C /home/test/proj log --oneline -5",
    "git fetch origin",
    "git merge-base --is-ancestor a b",
    "curl -s https://example.com | grep -o 'assets/index-[^\"]*\\.js'",
    "cat /home/test/x.txt | head -40",
    "ss -ltnp",
    "git worktree list",
    "git branch -r --no-merged origin/master",
    "bash /home/test/proj/scripts/status.sh --json",
    "sed -n 1,20p file",
    "GIT_PAGER=cat git log -3",
    "/home/test/proj/.claude/worktrees/foo/scripts/status.sh --expected",
    "bash /home/test/proj/.claude/worktrees/foo/scripts/status.sh --json --expected",
    "git stash list", "git remote -v", "git branch --list 'feat*'", "git diff --stat HEAD~1",
    "curl -sSL --max-time 5 https://a.b/c", "find . -name '*.ts' | wc -l", "git status | head",
]
REJECTED = [
    "git push origin HEAD:master", "git branch -D x", "git worktree remove x", "git diff --output=/tmp/x",
    "curl -s -o x https://a", "curl -X POST https://a", "cat x > y", "ls; rm -rf /", "ls && rm x",
    "echo $(rm x)", "find . -delete", "sed -i s/a/b/ f", "rm x", "git log | xargs rm", "FOO=1 git log",
    "npx tsx a.ts", "npm publish", "tail -f log", "bash /tmp/evil.sh",
    "ls || rm x", "sleep 1 & rm x", "cat `rm x`", "ls\nrm x", "cat < x", "ls | tee f", "eval ls", "sudo ls",
    "git log --ext-diff", "git diff --output x", "git diff --out=x", "git fetch --upload-pack=evil o",
    "git fetch ext::sh", "git branch newname", "git branch -m a b", "git stash drop", "git remote add a b",
    "git reflog expire --all", "git config user.x y", "git -c core.pager=sh log", "curl https://a https://b",
    "curl -s file:///etc/passwd", "curl --config c https://a", "find . -exec rm {} +", "find . -fprint x",
    "sed -n 1w/tmp/x p", "sed -n '1e id' f", "sed 1p f", "bash status.sh", "bash -c ls",
    "bash /home/test/proj/scripts/status.sh --evil", "sort -o x y", "rg --pre sh x", "node a.js",
    "python3 a.py", "npm test", "date -s x", "uniq a b", "tail -F x", "", "ls |", "cat 'unterminated",
    "bash /home/test/proj/scripts/../../evil/scripts/status.sh",
]

# Read-only shapes added with awk, gh and cd (main session and reviewers share is_readonly_command).
NEW_ALLOWED = [
    "awk '{print}' f", "awk -F: '{print $1}' /etc/passwd", "awk -F : 'NR<=3' f", "awk -vn=3 'NR<=n' f",
    "awk -- 'BEGIN{x=1} END{print x}' f", "awk 'BEGIN{print ENVIRON[\"HOME\"]}'", "cat f | awk '{print NF}'",
    "gh pr view 12", "gh pr view 12 --json number,title", "gh pr list --state open --limit 5",
    "gh pr checks 12", "gh pr diff 12 --patch", "gh pr status", "gh run view 123 --log", "gh run list -L 5",
    "gh issue view 5", "gh issue list", "gh repo view", "gh api repos/o/r/pulls", "gh api -H 'Accept: application/json' repos/o/r",
    "gh api --paginate repos/o/r/issues?per_page=5", "gh api repos/o/r --jq '.name'",
    "ss -ltn", "cat f | tr a-z A-Z", "cat f | cut -d: -f1", "cat f | column -t",
    "basename /a/b.txt", "dirname /a/b.txt", "realpath x", "stat f", "file f", "du -sh .", "df -h",
    "git merge-base main HEAD", "git ls-remote origin", "git rev-parse HEAD", "git cat-file -p HEAD",
    "git branch --contains HEAD", "git branch -a", "git branch -vv", "git worktree list",
]
NEW_REJECTED = [
    "awk '{system(\"rm x\")}'", "awk 'BEGIN{system(\"id\")}'", "awk -i inplace '{print}' f", "awk -iinplace '{print}' f",
    "awk --include=inplace f", "awk -f prog.awk f", "awk -E prog.awk f", "awk -l foo '{print}' f",
    "awk 'BEGIN{print > \"x\"}'", "awk '{print >> \"x\"}' f", "awk '{print | \"sh\"}' f", "awk 'BEGIN{getline x < \"f\"}'",
    "awk '{print \"x\" | \"cat\"}' f", "awk '@load \"ext\"'", "awk '{print}' f > out", "awk",
    "awk -- ", "gh api -X POST repos/o/r", "gh api -XPOST repos/o/r", "gh api -f a=b repos/o/r",
    "gh api -F a=b repos/o/r", "gh api --method POST repos/o/r", "gh api --method=DELETE x", "gh api --input - x",
    "gh api --raw-field a=b x", "gh api --field a=b x", "gh api graphql -f query='mutation{x}'", "gh pr merge 1",
    "gh pr ready 1", "gh pr create --draft", "gh pr comment 1 -b hi", "gh pr close 1", "gh issue create -t x",
    "gh repo delete o/r", "gh run download 1", "gh -R o/r pr view 1", "gh auth token", "gh",
    "git branch -D x", "git branch -d x", "git branch newname", "git branch -a -D x",
    "rm -rf /", "sed -i s/a/b/ f", "echo hi", "python3 -c 'print(1)'",
]


ALLOWED = [_fx(c) for c in ALLOWED]    # script paths carry the drive on Windows (see DRIVE)
REJECTED = [_fx(c) for c in REJECTED]
NEW_ALLOWED = [_fx(c) for c in NEW_ALLOWED]
NEW_REJECTED = [_fx(c) for c in NEW_REJECTED]


def analyzer_refused_policy_denies(cmd, cwd):
    """The read-only allowlist refuses cmd, and the main-session shell policy denies it as well."""
    ok, why = mr.is_readonly_command(cmd)
    if ok:
        raise AssertionError("allowlist unexpectedly accepts %r" % cmd)
    got = run({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd})
    if got != "deny":
        raise AssertionError("policy said %s for %r" % (got, cmd))


def analyzer_refused_policy_allows(cmd, cwd):
    """The read-only allowlist refuses cmd, and the main-session shell policy allows it (no code path is written)."""
    ok, why = mr.is_readonly_command(cmd)
    if ok:
        raise AssertionError("allowlist unexpectedly accepts %r" % cmd)
    got = run({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd})
    if got != "allow":
        raise AssertionError("policy said %s for %r (allowlist: %s)" % (got, cmd, why))


class ReadOnlyShapes(unittest.TestCase):
    def test_new_allowed(self):
        for c in NEW_ALLOWED:
            ok, why = mr.is_readonly_command(c)
            self.assertTrue(ok, "%r: %s" % (c, why))

    def test_new_rejected(self):
        for c in NEW_REJECTED:
            ok, why = mr.is_readonly_command(c)
            self.assertFalse(ok, c)
            self.assertTrue(why)

    def test_end_to_end_new_shapes(self):
        d = tempfile.mkdtemp()
        try:
            pl = lambda c: {"tool_name": "Bash", "tool_input": {"command": c}, "cwd": d}
            self.assertEqual(run(pl("gh pr view 12")), "allow")
            self.assertEqual(run(pl("awk '{print}' f")), "allow")
            # main's gh api is read-only (GET and HEAD, inline graphql queries); git branch -D stays denied
            self.assertEqual(run(pl("gh pr merge 1")), "deny")
            self.assertEqual(run(pl("gh api -f a=b repos/o/r")), "deny")
            self.assertEqual(run(pl("git branch -D x")), "deny")
            repo = _git_repo(d + "/repo")
            self.assertEqual(run(dict(pl("rm x"), cwd=repo)), "deny")
            self.assertIn("rule 2", reason(dict(pl("rm x"), cwd=repo)))
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Allowlist(unittest.TestCase):
    def test_allowed(self):
        for c in ALLOWED:
            ok, why = mr.is_readonly_command(c)
            self.assertTrue(ok, "%r: %s" % (c, why))

    def test_rejected(self):
        for c in REJECTED:
            ok, why = mr.is_readonly_command(c)
            self.assertFalse(ok, c)
            self.assertTrue(why)

    def test_end_to_end_hook(self):
        d = tempfile.mkdtemp()
        try:
            pl = lambda c: {"tool_name": "Bash", "tool_input": {"command": c}, "cwd": d}
            repo = _git_repo(d + "/repo")
            self.assertEqual(run(pl(_fx("git -C /home/test/proj log --oneline -5"))), "allow")
            self.assertEqual(run(pl("git push origin HEAD:master")), "deny")  # git push is denied for main
            self.assertEqual(run(dict(pl("rm x"), cwd=repo)), "deny")
            self.assertIn("rule 2", reason(dict(pl("rm x"), cwd=repo)))
            self.assertEqual(run(dict(pl("rm x"), cwd=repo), {"CLAUDE_MAIN_WRITE": "1"}), "allow")
            self.assertEqual(run(dict(pl("git push"), agent_id="a1")), "allow")
            self.assertEqual(run({"tool_name": "PowerShell", "tool_input": {"command": "ls"}, "cwd": d}), "allow")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_no_config_rejects_status_script(self):
        # Without a config the script is not on the allowlist; the shell policy then allows it (not a code path).
        d = tempfile.mkdtemp()
        saved = mr.SCRIPTS
        try:
            pl = lambda c: {"tool_name": "Bash", "tool_input": {"command": c}, "cwd": d}
            cmd = "bash /home/test/proj/scripts/status.sh --json"
            mr.SCRIPTS = []
            self.assertFalse(mr.is_readonly_command(cmd)[0])
            mr.SCRIPTS = saved
            self.assertEqual(run(pl(cmd), {"CLAUDE_HARNESS_CONFIG": NO_CFG}), "allow")
            self.assertEqual(run(pl(cmd), {"CLAUDE_HARNESS_CONFIG": BAD_CFG}), "allow")
            self.assertEqual(run(pl(cmd), {"CLAUDE_HARNESS_CONFIG": CFG}), "allow")
        finally:
            mr.SCRIPTS = saved
            shutil.rmtree(d, ignore_errors=True)

class ScriptPathSafety(unittest.TestCase):
    """A configured script is matched on the typed path AND on its realpath (symlinks resolved)."""
    @classmethod
    def setUpClass(cls):
        # forward slashes: readonly_scripts patterns are matched in forward-slash form (main-readonly._slash)
        r = cls.root = os.path.realpath(tempfile.mkdtemp(prefix="mr-scripts-")).replace("\\", "/")
        for d in ["proj/scripts", "proj2", "evil/sub", "evil/scripts"]:
            os.makedirs(os.path.join(r, d))
        for f in ["proj/scripts/status.sh", "evil/scripts/status.sh"]:
            with open(os.path.join(r, f), "w", encoding="utf-8") as fh:
                fh.write("#!/bin/bash\necho ok\n")
        os.symlink(os.path.join(r, "evil", "sub"), os.path.join(r, "proj", "link"))
        os.symlink(os.path.join(r, "evil", "scripts"), os.path.join(r, "proj2", "scripts"))
        cls.cfg = os.path.join(r, "harness.local.json")
        with open(cls.cfg, "w", encoding="utf-8") as fh:
            json.dump({"readonly_scripts": [
                {"pattern": "^" + re.escape(r + "/proj/scripts/status.sh") + "$", "flags": ["--json"]},
                {"pattern": "^" + re.escape(r + "/proj2/scripts/status.sh") + "$", "flags": ["--json"]}]}, fh)
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)
    def pl(self, cmd):
        return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.root}
    def env(self):
        return {"CLAUDE_HARNESS_CONFIG": self.cfg}
    def test_plain_absolute_allowed(self):
        self.assertEqual(run(self.pl("bash %s/proj/scripts/status.sh --json" % self.root), self.env()), "allow")
    def test_dotdot_through_symlink_policy_allows(self):
        cmd = "bash %s/proj/link/../scripts/status.sh --json" % self.root
        self.assertFalse(mr.is_readonly_command(cmd)[0], cmd)
        self.assertEqual(run(self.pl(cmd), self.env()), "allow", cmd)
        self.assertIn("'..'", self._check("%s/proj/link/../scripts/status.sh" % self.root, ["--json"])[1])
    def test_dotdot_without_symlink_policy_allows(self):
        cmd = "bash %s/proj/scripts/../scripts/status.sh --json" % self.root
        self.assertFalse(mr.is_readonly_command(cmd)[0], cmd)
        self.assertEqual(run(self.pl(cmd), self.env()), "allow", cmd)
    def test_symlinked_directory_realpath_policy_allows(self):
        cmd = "bash %s/proj2/scripts/status.sh --json" % self.root
        self.assertFalse(mr.is_readonly_command(cmd)[0], cmd)
        self.assertEqual(run(self.pl(cmd), self.env()), "allow", cmd)
        self.assertIn("resolves to", self._check("%s/proj2/scripts/status.sh" % self.root, ["--json"])[1])
    def test_relative_path_policy_allows(self):
        for c in ["bash scripts/status.sh --json", "bash proj/scripts/status.sh --json"]:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
            self.assertEqual(run(self.pl(c), self.env()), "allow", c)
    def test_relative_path_refused_even_if_pattern_matches(self):
        saved = mr.SCRIPTS
        mr.SCRIPTS = [(re.compile(r"^scripts/status\.sh$"), frozenset(["--json"]))]
        try:
            ok, why = mr._script_check("scripts/status.sh", ["--json"])
        finally:
            mr.SCRIPTS = saved
        self.assertFalse(ok)
        self.assertIn("absolute", why)
    def test_unconfigured_flag_policy_allows(self):
        cmd = "bash %s/proj/scripts/status.sh --evil" % self.root
        self.assertFalse(mr.is_readonly_command(cmd)[0], cmd)
        self.assertEqual(run(self.pl(cmd), self.env()), "allow", cmd)
    def _check(self, path, flags):
        """_script_check against this test's configured patterns (the hook's deny text is generic)."""
        with open(self.cfg, encoding="utf-8") as fh:
            entries = json.load(fh)["readonly_scripts"]
        saved = mr.SCRIPTS
        mr.SCRIPTS = [(re.compile(e["pattern"]), frozenset(e["flags"])) for e in entries]
        try:
            res = mr._script_check(path, flags)
        finally:
            mr.SCRIPTS = saved
        self.assertIsNotNone(res)
        return res


class ShellBypasses(unittest.TestCase):
    """Bash-syntax bypasses: mid-word '#' is literal, any unquoted '$' is refused, sort cannot write or run."""
    def setUp(self):
        self.d = tempfile.mkdtemp()
    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)
    def pl(self, cmd):
        return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.d}
    def test_hash_is_literal_mid_word(self):
        cmd = "cat /etc/hostname#x | touch /tmp/pwn"
        self.assertFalse(mr.is_readonly_command(cmd)[0])
        self.assertEqual(run(self.pl(cmd)), "allow")  # touch of a non-code path: allowed by the shell policy
    def test_hash_inside_word_or_quotes_allowed(self):
        for c in ["grep '#include' f.c", "cat a#b"]:
            ok, why = mr.is_readonly_command(c)
            self.assertTrue(ok, "%r: %s" % (c, why))
    def test_unquoted_dollar_refused_by_allowlist(self):
        # the allowlist refuses every unquoted $; the shell policy then judges the command itself
        for c in ["find . $IFS-exec rm {} +", "find . $IFS-delete", "git log $IFS--output=F",
                  "find . $'-delete'", "curl -s http://x/$HOME", "grep \\'$HOME\\' f", "sed -n 1,$p f"]:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
            want = "allow"  # sed -n 1,$p f is a read-only print form, which the policy allows
            self.assertEqual(run(self.pl(c)), want, c)
    def test_double_quoted_dollar_denied(self):
        for c in ['grep "a$" f', 'grep "x$HOME" f', 'grep "a\\$" f']:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
    def test_single_quoted_dollar_allowed(self):
        for c in ["grep 'foo$' f", "sed -n '1,$p' f"]:
            ok, why = mr.is_readonly_command(c)
            self.assertTrue(ok, "%r: %s" % (c, why))
    def test_sort_write_or_exec_refused_by_allowlist(self):
        for c in ["sort --compress-program=sh f", "sort --compress=sh f", "sort --compress-program sh f",
                  "sort -T /tmp f", "sort -T/tmp f", "sort -uT/tmp f", "sort --temporary-directory=/tmp f",
                  "sort --temp=/tmp f", "sort -o/tmp/x f", "sort -uo/tmp/x f", "sort --out=/tmp/x f",
                  "sort --output /tmp/x f"]:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
        # the shell policy has no sort rule: sorting to a non-code path is allowed for main
        self.assertEqual(run(self.pl("sort --compress-program=sh f")), "allow")
        self.assertEqual(run(self.pl("sort -uT/tmp f")), "allow")
    def test_sort_plain_allowed(self):
        for c in ["sort -u f", "sort -n -k2 f", "sort -k2,2 -t, --reverse f"]:
            ok, why = mr.is_readonly_command(c)
            self.assertTrue(ok, "%r: %s" % (c, why))
        self.assertEqual(run(self.pl("sort -u f")), "allow")


class SymlinkedWriteRoots(unittest.TestCase):
    """Writes through symlinked roots, or into hooks/settings, are denied. HOME is a temp dir (via env)."""
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="mr-links-"))
        self.home = os.path.join(self.root, "home")
        self.hooks = os.path.join(self.home, ".claude", "hooks")
        os.makedirs(self.hooks)
        for path in [os.path.join(self.hooks, "harness.local.json"),
                     os.path.join(self.home, ".claude", "settings.json"),
                     os.path.join(self.home, ".claude", "settings.local.json")]:
            open(path, "w").close()
    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
    def env(self):
        return {"HOME": self.home}
    def write(self, path, cwd):
        return {"tool_name": "Write", "tool_input": {"file_path": path}, "cwd": cwd}
    def proj(self, name):
        d = os.path.join(self.root, name)
        os.makedirs(os.path.join(d, ".claude"))
        return d
    def test_real_plans_dir_allowed(self):
        p = self.proj("real")
        os.makedirs(p + "/.claude/plans")
        self.assertEqual(run(self.write(p + "/.claude/plans/x.md", p), self.env()), "allow")
        self.assertEqual(run(self.write(".claude/plans/x.md", p), self.env()), "allow")
    def test_symlinked_cwd_plans_into_repo_denied(self):
        p = self.proj("linked")
        os.symlink(_git_repo(os.path.join(self.root, "linked-repo")), p + "/.claude/plans")
        self.assertEqual(run(self.write(p + "/.claude/plans/x.md", p), self.env()), "deny")
        self.assertEqual(run(self.write(p + "/.claude/plans/harness.local.json", p), self.env()), "deny")
    def test_symlinked_claude_dir_into_repo_denied(self):
        p = self.proj("cdir")
        elsewhere = _git_repo(os.path.join(self.root, "elsewhere"))
        os.makedirs(elsewhere + "/plans")
        os.rmdir(p + "/.claude")
        os.symlink(elsewhere, p + "/.claude")
        self.assertEqual(run(self.write(p + "/.claude/plans/x.md", p), self.env()), "deny")
    def test_plans_symlink_inside_root_into_repo_denied(self):
        p = self.proj("inner")
        os.makedirs(p + "/.claude/plans")
        os.symlink(_git_repo(os.path.join(self.root, "inner-repo")), p + "/.claude/plans/evil")
        os.symlink(os.path.join(self.home, ".claude"), p + "/.claude/plans/evil2")
        self.assertEqual(run(self.write(p + "/.claude/plans/evil/f.py", p), self.env()), "deny")
        # protected (local rule A): a symlink into ~/.claude does not reach settings, checked by realpath
        self.assertEqual(run(self.write(p + "/.claude/plans/evil2/settings.json", p), self.env()), "deny")
        self.assertEqual(run(self.write(p + "/.claude/plans/evil2/settings.local.json", p), self.env()), "deny")
    def test_hooks_and_settings_denied_directly(self):
        p = self.proj("direct")
        os.makedirs(p + "/.claude/plans")
        for f in [self.hooks + "/harness.local.json", self.hooks + "/new.py",
                  self.home + "/.claude/settings.json", self.home + "/.claude/settings.local.json"]:
            self.assertEqual(run(self.write(f, p), self.env()), "deny", f)
    def test_home_plans_symlink_into_repo_denied(self):
        os.symlink(_git_repo(os.path.join(self.root, "home-repo")), self.home + "/.claude/plans")
        p = self.proj("hp")
        self.assertEqual(run(self.write(self.home + "/.claude/plans/f.py", p), self.env()), "deny")
        self.assertEqual(run(self.write(self.home + "/.claude/plans/x.md", p), self.env()), "deny")
    def test_memory_dir_rules(self):
        p = self.proj("mem")
        os.makedirs(self.home + "/.claude/projects/-proj/memory")
        self.assertEqual(run(self.write(self.home + "/.claude/projects/-proj/memory/a.md", p), self.env()), "allow")
        os.makedirs(self.home + "/.claude/projects/other")
        os.symlink(_git_repo(os.path.join(self.root, "mem-repo")), self.home + "/.claude/projects/other/memory")
        self.assertEqual(run(self.write(self.home + "/.claude/projects/other/memory/f.py", p), self.env()), "deny")
        # not a memory layout, and not code: allowed
        self.assertEqual(run(self.write(self.home + "/.claude/projects/x/y/memory/a.md", p), self.env()), "allow")


class ScriptEntryFlags(unittest.TestCase):
    """A configured entry must fullmatch both the typed path and the realpath, and permit the flags."""
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="mr-entry-")).replace("\\", "/")
        os.makedirs(os.path.join(self.root, "proj"))
        os.makedirs(os.path.join(self.root, "evil", "sub"))
        os.symlink(os.path.join(self.root, "evil", "sub"), os.path.join(self.root, "proj", "linkdir"))
        self.typed = self.root + "/proj/linkdir/status.sh"
        self.real = self.root + "/evil/sub/status.sh"
        self.saved = mr.SCRIPTS
    def tearDown(self):
        mr.SCRIPTS = self.saved
        shutil.rmtree(self.root, ignore_errors=True)
    def test_entries_split_between_typed_and_real_denied(self):
        # entry A matches only the typed path (flags --json); entry B matches only the realpath (flags --evil)
        mr.SCRIPTS = [(re.compile("^" + re.escape(self.typed) + "$"), frozenset(["--json"])),
                      (re.compile("^" + re.escape(self.real) + "$"), frozenset(["--evil"]))]
        self.assertFalse(mr._script_check(self.typed, ["--evil"])[0])
        self.assertFalse(mr.is_readonly_command("bash %s --evil" % self.typed)[0])
        self.assertFalse(mr.is_readonly_command("bash %s --json" % self.typed)[0])
    def test_single_entry_matching_both_permits_its_flags(self):
        both = re.compile("^" + re.escape(self.root) + r"/(?:proj/linkdir|evil/sub)/status\.sh$")
        mr.SCRIPTS = [(both, frozenset(["--json"]))]
        self.assertTrue(mr.is_readonly_command("bash %s --json" % self.typed)[0])
        self.assertFalse(mr.is_readonly_command("bash %s --evil" % self.typed)[0])


class ReviewBypasses(unittest.TestCase):
    """Bypasses closed in review pass 3: brace expansion, sed -i after the script, rg exec flags,
    git --output/--ext-diff on every subcommand, option-aware bad flags, empty arguments, and
    symlinked write roots (job tmp dir and /tmp/claude-UID)."""
    def setUp(self):
        self.d = tempfile.mkdtemp()
    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)
    def pl(self, cmd):
        return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.d}
    def assertDenied(self, cmd):
        self.assertFalse(mr.is_readonly_command(cmd)[0], cmd)
        self.assertEqual(run(self.pl(cmd)), "deny", cmd)
    def assertAllowed(self, cmd):
        ok, why = mr.is_readonly_command(cmd)
        self.assertTrue(ok, "%r: %s" % (cmd, why))
        self.assertEqual(run(self.pl(cmd)), "allow", cmd)
    def test_brace_expansion_refused_by_allowlist(self):
        # bash expands these into separate flags; the allowlist refuses them, and the shell policy has no rule for them
        for c in ["sort {-o,/tmp/x} f", "find D {-delete,-print}", "find . {-fprint,F}",
                  "git log {--output=F,--oneline}", "sort {--compress-program=X,-S1}"]:
            analyzer_refused_policy_allows(c, self.d)
    def test_quoted_brace_allowed(self):
        # '{' inside double or single quotes is literal for bash, so it is allowed
        for c in ["grep '{' f", "grep -c '{' f", "find . -name '{}' -print", 'grep "{" f', 'grep "a { b } c" f']:
            self.assertAllowed(c)
    def test_sed_in_place_denied(self):
        # sed -i on a file inside a work tree is denied; the other sed forms are denied anywhere (rule 4)
        repo = _git_repo(self.d + "/repo")
        for c in ["sed -n s/a/b/p -i F", "sed -n p F -i", "sed -ni p F", "sed --in-pl p F", "sed -f s.sed F",
                  "sed -n -i p F", "sed -n s/a/b/p -i.bak F", "sed -n --in-place=.bak p F",
                  "sed -n -s p F", "sed -n p -s F", "sed -n -e 1p -e q F", "sed -n -e s/a/b/p -i F"]:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
            self.assertEqual(run(dict(self.pl(c), cwd=repo)), "deny", c)
    def test_sed_read_only_allowed(self):
        for c in ["sed -n 1,5p F", "sed -n '/x/p' F", "sed -n -e 1,5p F", "sed -n p F", "sed -n -E 's/a/b/p' F"]:
            self.assertAllowed(c)
    def test_rg_exec_flags_refused_by_allowlist(self):
        for c in ["rg --hostname-bin=sh x", "rg --hostname-bin sh x", "rg --hostn=sh x",
                  "rg --pr=sh x", "rg --pre=sh x", "rg --pre sh x"]:
            analyzer_refused_policy_allows(c, self.d)
    def test_rg_plain_allowed(self):
        for c in ["rg -n foo .", "rg --pretty -n foo ."]:
            self.assertAllowed(c)
    def test_git_output_refused_by_allowlist(self):
        for c in ["git reflog --output=F", "git rev-list --output=F HEAD", "git shortlog --output=F",
                  "git shortlog --outp=F", "git reflog --output F", "git rev-list --outp F HEAD",
                  "git status --output=F", "git blame --output=F f"]:
            analyzer_refused_policy_denies(c, self.d)
    def test_git_wrapper_and_pager_flags_refused_by_allowlist(self):
        for c in ["git -c core.pager=sh log", "git --exec-path=/x log", "git -p log",
                  "git --paginate log", "git log --ext-diff"]:
            analyzer_refused_policy_denies(c, self.d)
    def test_git_output_names_not_over_blocked(self):
        for c in ["git log --oneline -3", "git log --output-indicator-new=x"]:
            self.assertAllowed(c)
    def test_option_aware_bad_flags_refused_by_allowlist(self):
        for c in ["file --comp -m M", "file -Cz", "tail --fol f", "date --se=x", "ss --kil",
                  "tail -n5f f", "date -s x", "sort --out=/tmp/x f"]:
            analyzer_refused_policy_allows(c, self.d)
    def test_option_aware_plain_allowed(self):
        for c in ["tail -n 5 f", "date +%F", "file f", "ss -ltnp", "tail -5 f", "sort -k2,2 -t, f"]:
            self.assertAllowed(c)
    def test_empty_argument_allowed(self):
        self.assertAllowed('grep -c "" f')
        self.assertAllowed("grep -c '' f")
    def test_job_tmp_symlink_into_repo_denied_real_dir_allowed(self):
        other = _git_repo(tempfile.mkdtemp())
        job = tempfile.mkdtemp()
        real_job = tempfile.mkdtemp()
        try:
            os.symlink(other, os.path.join(job, "tmp"))
            wr = lambda j: {"tool_name": "Write", "tool_input": {"file_path": j + "/tmp/x.txt"}, "cwd": self.d}
            self.assertEqual(run(wr(job), {"CLAUDE_JOB_DIR": job}), "deny")
            os.makedirs(os.path.join(real_job, "tmp"))
            self.assertEqual(run(wr(real_job), {"CLAUDE_JOB_DIR": real_job}), "allow")
        finally:
            for x in (other, job, real_job):
                shutil.rmtree(x, ignore_errors=True)
    @unittest.skipUnless(hasattr(os, "getuid"), "os.getuid is absent on this platform (no /tmp/claude-UID root)")
    def test_scratch_root_symlink_denied_real_dir_allowed(self):
        from unittest import mock
        fake = 900000 + os.getpid() % 50000  # fake uid: the /tmp/claude-<uid> root is this test's own
        root = "/tmp/claude-%d" % fake
        self.assertFalse(os.path.lexists(root))
        outside = tempfile.mkdtemp()
        try:
            with mock.patch("os.getuid", return_value=fake):
                os.symlink(outside, root)
                try:
                    self.assertFalse(mr.path_allowed(root + "/x.txt", self.d, tmp_only=True))  # reviewers: temp roots only
                finally:
                    os.unlink(root)
                os.makedirs(root)
                try:
                    self.assertTrue(mr.path_allowed(root + "/x.txt", self.d))
                finally:
                    os.rmdir(root)
        finally:
            shutil.rmtree(outside, ignore_errors=True)


class CodePathWrites(unittest.TestCase):
    """Main may write anything that is not code. Code is inside a git work tree: a .git directory, or a .git
    file (linked worktree). HOME and USERPROFILE point at a temp dir, so the deny log lands there."""
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="mr-code-"))
        self.home = os.path.join(self.root, "home")
        os.makedirs(os.path.join(self.home, ".claude", "hooks"))
        self.cwd = os.path.join(self.root, "notrepo")
        os.makedirs(self.cwd)
        self.log = os.path.join(self.home, ".claude", "hooks", "main-readonly.log")
    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
    def env(self, **extra):
        e = {"HOME": self.home, "USERPROFILE": self.home}
        e.update(extra)
        return e
    def write(self, path, cwd, agent=None):
        pl = {"tool_name": "Write", "tool_input": {"file_path": path}, "cwd": cwd}
        if agent:
            pl["agent_id"] = "a1"
            pl["agent_type"] = agent
        return pl
    def log_lines(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as f:
            return f.read().splitlines()
    def test_write_into_git_repo_denied(self):
        repo = _git_repo(os.path.join(self.root, "repo"))
        for f in [repo + "/f.py", repo + "/src/deep/g.ts"]:
            self.assertEqual(run(self.write(f, self.cwd), self.env()), "deny", f)
        self.assertEqual(run(self.write("f.py", repo), self.env()), "deny")
    def test_write_into_linked_worktree_denied(self):
        wt = os.path.join(self.root, "wt")
        os.makedirs(wt + "/sub")
        with open(wt + "/.git", "w") as f:  # a linked worktree has a .git FILE
            f.write("gitdir: /elsewhere/.git/worktrees/wt\n")
        for f in [wt + "/f.py", wt + "/sub/g.py"]:
            self.assertEqual(run(self.write(f, self.cwd), self.env()), "deny", f)
    def test_write_outside_repos_allowed(self):
        for f in [self.cwd + "/notes.md", os.path.join(self.root, "scratch", "a.txt")]:
            self.assertEqual(run(self.write(f, self.cwd), self.env()), "allow", f)
    def test_hooks_and_settings_denied(self):
        c = os.path.join(self.home, ".claude")
        for f in [c + "/hooks/harness.local.json", c + "/hooks/new.py", c + "/settings.json", c + "/settings.local.json"]:
            self.assertEqual(run(self.write(f, self.cwd), self.env()), "deny", f)
    def test_allowed_roots_pass_for_main(self):
        repo = _git_repo(os.path.join(self.root, "repo2"))
        job = os.path.join(self.root, "job")
        self.assertEqual(run(self.write(repo + "/.claude/plans/x.md", repo), self.env()), "allow")
        self.assertEqual(run(self.write(self.home + "/.claude/plans/p.md", repo), self.env()), "allow")
        self.assertEqual(run(self.write(self.home + "/.claude/projects/-p/memory/a.md", repo), self.env()), "allow")
        self.assertEqual(run(self.write(job + "/tmp/a.txt", repo), self.env(CLAUDE_JOB_DIR=job)), "allow")
    def test_reviewer_non_temp_non_repo_path_denied(self):
        for f in [self.cwd + "/notes.md", self.home + "/.claude/notes/x.md"]:
            self.assertEqual(run(self.write(f, self.cwd, agent="reviewer"), self.env()), "deny", f)
        job = os.path.join(self.root, "job")
        self.assertEqual(run(self.write(job + "/tmp/a.txt", self.cwd, agent="reviewer"),
                             self.env(CLAUDE_JOB_DIR=job)), "allow")
    def test_deny_log_has_reason_and_long_detail(self):
        repo = _git_repo(os.path.join(self.root, "logrepo"))
        long_path = repo + "/" + "d" * 260 + ".py"
        before = len(self.log_lines())
        self.assertEqual(run(self.write(long_path, self.cwd), self.env()), "deny")
        lines = self.log_lines()
        self.assertEqual(len(lines), before + 1)
        self.assertIn(" DENY Write " + long_path + " || reason=Write to " + long_path + " blocked for the main agent. ", lines[-1])
        self.assertIn("main may not edit code in a git repo/worktree (", lines[-1])
    def test_deny_log_escapes_newlines_and_caps_detail(self):
        repo = _git_repo(os.path.join(self.root, "nlrepo"))
        before = len(self.log_lines())
        self.assertEqual(run(self.write(repo + "/a\nb.py", self.cwd), self.env()), "deny")
        lines = self.log_lines()
        self.assertEqual(len(lines), before + 1)  # one entry, one line
        self.assertIn("a\\nb.py || reason=", lines[-1])
        capped = repo + "/" + "e" * 2500 + ".py"
        self.assertEqual(run(self.write(capped, self.cwd), self.env()), "deny")
        last = self.log_lines()[-1]
        self.assertIn("e" * 1000, last)
        self.assertNotIn(".py || reason=", last)  # detail is cut at 2000 characters
    def test_deny_log_reason_for_reviewer(self):
        self.assertEqual(run(self.write(self.cwd + "/notes.md", self.cwd, agent="reviewer"), self.env()), "deny")
        self.assertIn("|| reason=Write to ", self.log_lines()[-1])
        self.assertIn("reviewer and designer agents may write only temp roots", self.log_lines()[-1])


class ShellRules(unittest.TestCase):
    """Quote-aware shell rules: single quotes are fully literal, double quotes only let $ and backtick
    through, newlines are refused, chains split at unquoted && || ;, a lone & is refused, and only the
    four harmless redirects are allowed. Deny output must carry the reason."""
    def setUp(self):
        self.d = tempfile.mkdtemp()
    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)
    def pl(self, cmd):
        return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.d}
    def assertAllowed(self, cmd):
        ok, why = mr.is_readonly_command(cmd)
        self.assertTrue(ok, "%r: %s" % (cmd, why))
        self.assertEqual(run(self.pl(cmd)), "allow", cmd)
    def assertDenied(self, cmd):
        self.assertFalse(mr.is_readonly_command(cmd)[0], cmd)
        self.assertEqual(run(self.pl(cmd)), "deny", cmd)
    def test_single_quoted_operators_allowed(self):
        for c in ["jq '.a | select(.x>30)' f.json", "grep 'a|b' f", "grep 'a;b' f", "grep 'a&&b' f",
                  "grep 'x > y' f", "grep 'a b' f", "grep 'x<y' f"]:
            self.assertAllowed(c)
    def test_double_quoted_operators_literal(self):
        for c in ['grep "a|b" f', 'grep "a;b" f', 'grep "a&&b" f', 'grep "a||b" f', 'grep "x > y" f',
                  'grep "x < y" f', 'grep "a & b" f']:
            self.assertAllowed(c)
    def test_quoted_redirect_names_not_refused(self):
        self.assertAllowed('grep "2>/dev/null" f')
        self.assertAllowed("grep '>/dev/null' f")
    def test_allowed_redirects(self):
        for c in ["cat f 2>/dev/null", "cat f >/dev/null", "cat f 2>&1", "cat f &>/dev/null",
                  "cat f 2>/dev/null | head -3", "git status 2>/dev/null && git log -1",
                  "git status 2>/dev/null; git log -1", "git status 2>&1 | head -2"]:
            self.assertAllowed(c)
    def test_other_redirects_refused_by_allowlist(self):
        # the allowlist refuses these; the shell policy allows redirects outside a work tree and denies writes into one
        repo = _git_repo(self.d + "/repo")
        for c in ["cat f 2>/dev/nullx", "cat f 2>/tmp/x", "cat f 2>>/dev/null",
                  "cat f > /dev/null", "cat f 2>&12", "cat < x", "cat f >&2"]:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
            self.assertEqual(run(self.pl(c)), "allow", c)
        for c in ["cat x > y", "cat f &>x"]:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
        for c in ["cat x > y", "cat f &>x"]:
            self.assertEqual(run(dict(self.pl(c), cwd=repo)), "deny", c)
    def test_newline_refused_by_allowlist(self):
        repo = _git_repo(self.d + "/repo")
        for c in ["ls\nrm x", "grep 'a\nb' f", 'grep "a\nb" f', "git status\r"]:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
        self.assertEqual(run(self.pl("grep 'a\nb' f")), "allow")
        self.assertEqual(run(self.pl('grep "a\nb" f')), "allow")
        self.assertEqual(run(self.pl("git status\r")), "deny")  # \r is refused everywhere
        self.assertEqual(run(self.pl("ls\nrm x")), "allow")
        self.assertEqual(run(dict(self.pl("ls\nrm x"), cwd=repo)), "deny")  # rm writes into the repo
    def test_expansion_refused_by_allowlist(self):
        repo = _git_repo(self.d + "/repo")
        for c in ['grep "a$" f', 'grep "x$HOME" f', 'grep "`id`" f', "cat `rm x`", "echo $(rm x)",
                  "grep ${x} f", "grep $HOME f"]:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
        for c in ['grep "a$" f', 'grep "x$HOME" f', 'grep "`id`" f', "grep ${x} f", "grep $HOME f"]:
            self.assertEqual(run(self.pl(c)), "allow", c)
        for c in ["cat `rm x`", "echo $(rm x)"]:  # the substituted rm writes into the repo
            self.assertEqual(run(dict(self.pl(c), cwd=repo)), "deny", c)
    def test_chains_split_and_checked(self):
        repo = _git_repo(self.d + "/repo")
        for c in ["git status && git log -1", "git status || git log -1", "git status; git log -1",
                  "git status ;git log -1", "git status ; git log -1 ; git branch --list"]:
            self.assertAllowed(c)
        for c in ["ls || rm x", "ls && rm x",
                  "git status || curl -X POST https://a"]:
            self.assertFalse(mr.is_readonly_command(c)[0], c)
            self.assertEqual(run(self.pl(c)), "allow", c)  # no code path is written
        self.assertEqual(run(dict(self.pl("ls || rm x"), cwd=repo)), "deny")
        self.assertEqual(run(self.pl("git status && git push origin HEAD:master")), "deny")
        self.assertEqual(run(dict(self.pl("ls; rm x"), cwd=repo)), "deny")
        self.assertEqual(run(self.pl("ls; rm -rf /")), "deny")  # rule 5 (local): rm -r outside scratch
    def test_quoted_pipe_is_an_argument_not_a_pipe(self):
        # the quoted | is an argument; git --output writes a file, so main is denied whatever the quoting
        analyzer_refused_policy_denies('git log "|" cat --output=x', self.d)
        # find -delete outside scratch is denied by rule 5 (local), whatever the quoting of the | argument
        for c in ['find . "|" cat -delete', "find . '|' cat -delete", 'find . "|" cat -delete | head -1']:
            self.assertEqual(run({"tool_name": "Bash", "tool_input": {"command": c}, "cwd": self.d}), "deny", c)
        self.assertAllowed('grep "a|b" file')
        self.assertAllowed("grep 'a|b' file")
        self.assertAllowed("cat file | head")
        self.assertAllowed("cat file \\| head")
    def test_empty_pipe_stage_refused_by_allowlist(self):
        for c in ["cat f |", "| cat f", "cat f | | head"]:
            analyzer_refused_policy_allows(c, self.d)
    def test_lone_background_ampersand(self):
        repo = _git_repo(self.d + "/repo")
        self.assertEqual(run(dict(self.pl("sleep 1 & rm x"), cwd=repo)), "deny")  # the rm writes into the repo
        for c in ["git status &", "git status & git log -1"]:
            analyzer_refused_policy_allows(c, self.d)
    def test_deny_output_carries_reason(self):
        repo = _git_repo(self.d + "/repo")
        cases = [("cat x > y", "rule 2"), ("ls\nrm x", "rule 2"), ("echo $(rm x)", "rule 2"),
                 ("sleep 1 & rm x", "rule 2")]
        for cmd, needle in cases:
            msg = reason(dict(self.pl(cmd), cwd=repo))
            self.assertIn("Shell command blocked for the main agent", msg, cmd)
            self.assertIn(needle, msg, cmd)
            self.assertIn("subagent_type", msg, cmd)
        msg = reason(self.pl("make"))
        self.assertIn("rule 1", msg)
        self.assertIn("subagent_type", msg)


class TestReviewerReadOnly(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)
    def p(self, tool, agent_type=None, **ti):
        pl = {"tool_name": tool, "tool_input": ti, "cwd": self.d}
        if agent_type is not None:
            pl["agent_id"] = "a1"
            pl["agent_type"] = agent_type
        return pl
    def test_reviewer_type_denied_writes_and_git_push(self):
        self.assertEqual(run(self.p("Write", "reviewer", file_path=self.d + "/f.txt")), "deny")
        self.assertEqual(run(self.p("Bash", "reviewer", command="git push origin HEAD")), "deny")
        self.assertEqual(run(self.p("Bash", "reviewer", command="git push")), "deny")
    def test_executor_not_treated_as_reviewer(self):
        self.assertTrue(mr.is_reviewer("reviewer"))
        self.assertFalse(mr.is_reviewer("executor"))
        self.assertEqual(run(self.p("Write", "executor", file_path=self.d + "/f.txt")), "allow")
        self.assertEqual(run(self.p("Bash", "executor", command="git push origin HEAD")), "allow")
    def test_reviewer_denied_writes_and_mutating_shell(self):
        for t in ["reviewer"]:
            self.assertEqual(run(self.p("Write", t, file_path=self.d + "/f.txt")), "deny", t)
            self.assertEqual(run(self.p("Edit", t, file_path=self.d + "/f.txt")), "deny", t)
            for c in ["echo x > f", "git commit -m x", "git push"]:
                self.assertEqual(run(self.p("Bash", t, command=c)), "deny", (t, c))
    def test_reviewer_kill_switch_does_not_lift_rules(self):
        self.assertEqual(run(self.p("Bash", "reviewer", command="git push"), {"CLAUDE_MAIN_WRITE": "1"}), "deny")
    def test_reviewer_allowed_readonly_and_cd_prefix(self):
        for c in ["git diff", "gh pr view 1", "cd /tmp && git log -1", "cd /tmp", "cd '/tmp/x y' && git diff"]:
            self.assertEqual(run(self.p("Bash", "reviewer", command=c)), "allow", c)
    def test_reviewer_diagnosis_rules_read_only(self):
        self.assertEqual(run(self.p("Write", "reviewer", file_path=self.d + "/f.txt")), "deny")
        self.assertEqual(run(self.p("Bash", "reviewer", command="grep -n foo file.txt")), "allow")
        self.assertEqual(run(self.p("Bash", "reviewer", command="python3 -c 'print(1)'")), "deny")
    def test_reviewer_cd_does_not_allow_mutation(self):
        for c in ["cd /tmp && rm x", "cd /tmp; git log -1", "cd /tmp && echo x > f", "cd /tmp &&", "cd $HOME && git log",
                  "gh pr merge 1", "gh pr ready 1", "gh pr view 1 > f"]:
            self.assertEqual(run(self.p("Bash", "reviewer", command=c)), "deny", c)
    def test_reviewer_denial_message(self):
        msg = reason(self.p("Write", "reviewer", file_path=self.d + "/f.txt"))
        self.assertIn("Reviewer and designer agents are read-only: report findings, never edit/commit/push.", msg)
        self.assertNotIn("subagent_type", msg)
    def test_executor_still_unrestricted(self):
        self.assertEqual(run(self.p("Write", "executor", file_path="/etc/zz-not-allowed")), "allow")
        self.assertEqual(run(self.p("Bash", "executor", command="rm -rf /tmp/zz-nothing")), "allow")
    def test_reviewer_cd_gh_views_allowed(self):
        for c in ["cd /x && gh pr view 3 --json url,headRefOid", "cd /x && gh pr diff 3"]:
            self.assertEqual(run(self.p("Bash", "reviewer", command=c)), "allow", c)
    def test_reviewer_cd_gh_redirect_and_merge_denied(self):
        for c in ["cd /x && gh pr diff 3 > f", "cd /x && gh pr merge 3"]:
            self.assertEqual(run(self.p("Bash", "reviewer", command=c)), "deny", c)
    def test_reviewer_pytest_and_unittest_denied(self):
        for c in ["cd /x && python3 -m pytest -q .claude/hooks", "cd /x && python3 -m unittest discover -s /tmp/claude-1000",
                  "cd /x && python3 -m pytest --junitxml=/home/u/.bashrc", "cd /x && python3 -m pytest -p evilmod"]:
            self.assertEqual(run(self.p("Bash", "reviewer", command=c)), "deny", c)
    def test_monitor_without_command_key_does_not_crash(self):
        for pl in [{"tool_name": "Monitor", "tool_input": {"timeout_ms": 1000}, "cwd": self.d},
                   {"tool_name": "Monitor", "tool_input": {}, "cwd": self.d}]:
            self.assertIn(run(pl), ("allow", "deny"), pl)
    def test_reviewer_pytest_redirect_denied(self):
        for c in ["python3 -m pytest -q > out", "python3 -m pytest -q | tail", "python3 -m pytest -q; rm x"]:
            self.assertEqual(run(self.p("Bash", "reviewer", command=c)), "deny", c)
    def test_main_pytest_unchanged(self):
        self.assertEqual(run({"tool_name": "Bash", "tool_input": {"command": "python3 -m pytest -q"}, "cwd": self.d}), "deny")
    def test_reviewer_write_to_memory_denied(self):
        self.assertEqual(run(self.p("Write", "reviewer", file_path=HOME + "/.claude/projects/x/memory/MEMORY.md")), "deny")
    def test_reviewer_write_to_plans_denied(self):
        self.assertEqual(run(self.p("Write", "reviewer", file_path=HOME + "/.claude/plans/p.md")), "deny")
        self.assertEqual(run(self.p("Write", "reviewer", file_path=self.d + "/.claude/plans/p.md")), "deny")
    def test_reviewer_write_to_job_tmp_allowed(self):
        self.assertEqual(run(self.p("Write", "reviewer", file_path="/j/tmp/a"), {"CLAUDE_JOB_DIR": "/j"}), "allow")
    def test_main_write_to_plans_still_allowed(self):
        self.assertEqual(run({"tool_name": "Write", "tool_input": {"file_path": HOME + "/.claude/plans/p.md"}, "cwd": self.d}), "allow")
    def test_monitor_git_push_denied_main_and_reviewer(self):
        self.assertEqual(run({"tool_name": "Monitor", "tool_input": {"command": "git push origin HEAD"}, "cwd": self.d}), "deny")
        self.assertEqual(run(self.p("Monitor", "reviewer", command="git push origin HEAD")), "deny")
    def test_designer_type_denied_writes_and_git_push(self):
        self.assertEqual(run(self.p("Write", "designer", file_path=self.d + "/f.txt")), "deny")
        self.assertEqual(run(self.p("Bash", "designer", command="git push origin HEAD")), "deny")
        self.assertEqual(run(self.p("Bash", "designer", command="git push")), "deny")
    def test_designer_denied_writes_and_mutating_shell(self):
        self.assertEqual(run(self.p("Write", "designer", file_path=self.d + "/f.txt")), "deny")
        self.assertEqual(run(self.p("Edit", "designer", file_path=self.d + "/f.txt")), "deny")
        for c in ["echo x > f", "git commit -m x", "git push"]:
            self.assertEqual(run(self.p("Bash", "designer", command=c)), "deny", c)
    def test_designer_kill_switch_does_not_lift_rules(self):
        self.assertEqual(run(self.p("Bash", "designer", command="git push"), {"CLAUDE_MAIN_WRITE": "1"}), "deny")
    def test_designer_allowed_readonly_and_cd_prefix(self):
        for c in ["git diff", "gh pr view 1", "cd /tmp && git log -1", "cd /tmp", "cd '/tmp/x y' && git diff",
                  "grep -n foo file.txt"]:
            self.assertEqual(run(self.p("Bash", "designer", command=c)), "allow", c)
    def test_designer_cd_does_not_allow_mutation(self):
        for c in ["cd /tmp && rm x", "cd /tmp; git log -1", "cd /tmp && echo x > f", "cd /tmp &&", "cd $HOME && git log",
                  "gh pr merge 1", "gh pr ready 1", "gh pr view 1 > f", "python3 -c 'print(1)'"]:
            self.assertEqual(run(self.p("Bash", "designer", command=c)), "deny", c)
    def test_designer_denial_message(self):
        msg = reason(self.p("Write", "designer", file_path=self.d + "/f.txt"))
        self.assertIn("Reviewer and designer agents are read-only: report findings, never edit/commit/push.", msg)
        self.assertIn("Reviewer and designer agents are read-only", msg)
        self.assertNotIn("subagent_type", msg)
    def test_designer_shell_denial_message_names_both_agents(self):
        msg = reason(self.p("Bash", "designer", command="git push"))
        self.assertIn("Shell is disabled for reviewer and designer agents.", msg)
        self.assertNotIn("subagent_type", msg)
    def test_designer_write_to_job_tmp_allowed(self):
        self.assertEqual(run(self.p("Write", "designer", file_path="/j/tmp/a"), {"CLAUDE_JOB_DIR": "/j"}), "allow")
    def test_designer_write_to_non_temp_path_denied(self):
        for f in [self.d + "/notes.md", HOME + "/.claude/projects/x/memory/MEMORY.md", HOME + "/.claude/plans/p.md"]:
            self.assertEqual(run(self.p("Write", "designer", file_path=f)), "deny", f)
    def test_designer_type_exact_match_only(self):
        self.assertTrue(mr.is_reviewer("designer"))
        self.assertFalse(mr.is_reviewer("designer-x"))
        self.assertFalse(mr.is_reviewer("Designer"))
        self.assertEqual(run(self.p("Write", "designer-x", file_path=self.d + "/f.txt")), "allow")
        self.assertEqual(run(self.p("Bash", "designer-x", command="git push origin HEAD")), "allow")
    def test_monitor_git_log_allowed_main(self):
        self.assertEqual(run({"tool_name": "Monitor", "tool_input": {"command": "git log -1"}, "cwd": self.d}), "allow")


class MainAllowCommandsAndJobScripts(unittest.TestCase):
    """main_allow_commands globs and scripts run from a Claude job tmp dir. Both apply to the main session
    only: a reviewer payload is never allowed them. Config and HOME are set through the hook's env."""
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.home = tempfile.mkdtemp()
        self.cfg_dir = tempfile.mkdtemp()
    def tearDown(self):
        for x in (self.d, self.home, self.cfg_dir):
            shutil.rmtree(x, ignore_errors=True)
    def pl(self, cmd, agent_type=None):
        p = {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.d}
        if agent_type is not None:
            p["agent_id"] = "a1"
            p["agent_type"] = agent_type
        return p
    def env(self, text=None, **extra):
        """Hook env: the config holding text (raw), or no config when text is None; HOME is self.home."""
        if text is None:
            e = {"CLAUDE_HARNESS_CONFIG": NO_CFG}
        else:
            path = os.path.join(self.cfg_dir, "harness.local.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            e = {"CLAUDE_HARNESS_CONFIG": path}
        e["HOME"] = self.home
        e.update(extra)
        return e
    def ok(self, cmd, text=None, agent_type=None, **extra):
        return run(self.pl(cmd, agent_type), self.env(text, **extra)) == "allow"
    def cfg_allow(self, globs):
        return json.dumps({"main_allow_commands": globs})

    def test_pattern_allows_matching_simple_command(self):
        cfg = self.cfg_allow(["make -C * build"])
        self.assertTrue(self.ok("make -C /x build", cfg))
        self.assertTrue(self.ok("make -C '/x y' build", cfg))
        self.assertFalse(self.ok("make -C /x install", cfg))
        self.assertFalse(self.ok("make -C /x build extra", cfg))

    def test_pattern_refuses_chains_pipes_and_redirects(self):
        cfg = self.cfg_allow(["make -C * build"])
        for c in ["make -C /x build; rm -rf /", "make -C /x build | tee f", "make -C /x build $(id)",
                  "make -C /x build || rm x", "make -C /x build > f", "make -C /x build && rm x"]:
            self.assertFalse(self.ok(c, cfg), c)

    def test_banned_words_refused_even_when_pattern_matches(self):
        # banned words stop the allowlist; the shell policy then refuses make as a build runner (rule 1)
        cfg = self.cfg_allow(["*"])
        for c in ["make eval", "make sudo x", "make exec", "make source f"]:
            self.assertFalse(self.ok(c, cfg), c)

    def test_pattern_does_not_bypass_global_checks(self):
        cfg = self.cfg_allow(["*"])
        for c in ["make > f", "make 2>/tmp/x", "make $HOME", "make ${X}", "make `id`", "make\nrm x",
                  "make | cat", "make 2>/dev/null | cat", "make 2>&1 > f"]:
            self.assertFalse(self.ok(c, cfg), repr(c))
        self.assertTrue(self.ok("make build 2>/dev/null", cfg))

    def test_missing_or_malformed_config_gives_no_patterns(self):
        self.assertFalse(self.ok("make build", None))
        for text in ['{not json', json.dumps({"main_allow_commands": "make *"}),
                     json.dumps({"main_allow_commands": {"a": "make *"}}), json.dumps(["main_allow_commands"]),
                     json.dumps({"main_allow_commands": [3, None, ["make *"]]})]:
            self.assertFalse(self.ok("make build", text), text)

    def test_non_string_entries_skipped(self):
        cfg = self.cfg_allow([3, "make build", None, "  "])
        self.assertTrue(self.ok("make build", cfg))
        self.assertFalse(self.ok("make install", cfg))

    def test_reviewer_not_allowed_pattern_command(self):
        cfg = self.cfg_allow(["make build", "*"])
        self.assertTrue(self.ok("make build", cfg))
        self.assertEqual(run(self.pl("make build", "reviewer"), self.env(cfg)), "deny")
        self.assertEqual(run(self.pl("make build", "executor"), self.env(cfg)), "allow")  # executor is not a reviewer

    def test_job_tmp_script_rules(self):
        jobs = os.path.join(self.home, ".claude", "jobs")
        script = os.path.join(jobs, "abcd1234", "tmp", "deploy.ps1")
        cases_ok = ["powershell -NoProfile -ExecutionPolicy Bypass -File " + script,
                    "PowerShell.exe -NonInteractive -executionpolicy bypass -File " + script + " arg1",
                    "pwsh -File " + script, "bash '%s'" % script, "sh '%s' x y" % script,
                    "python3 -I '%s'" % script, "python -u '%s'" % script, "py '%s'" % script,
                    "powershell -File " + script]
        for c in cases_ok:
            self.assertTrue(self.ok(c), c)
        # refused by the allowlist (the run-anything-from-job-tmp rule); the shell policy is checked separately
        cases_bad = ["powershell -Command " + script, "powershell -EncodedCommand x",
                     "powershell -NoProfile -File " + os.path.join(jobs, "abcd1234", "deploy.ps1"),
                     "powershell -ExecutionPolicy -File " + script,
                     "bash /tmp/evil.sh", "bash tmp/a.sh",
                     "powershell -File " + os.path.join(jobs, "abcd1234", "tmp", "..", "tmp", "a.ps1"),
                     "powershell -File " + os.path.join(jobs, "x", "tmp2", "a.ps1"),
                     "powershell -File " + os.path.join(jobs, "a", "b", "tmp", "a.ps1"),
                     "powershell -File " + os.path.join(jobs, "abcd1234", "tmp", "*.ps1"),
                     "python -c 'x'", "python3 a.py",
                     "powershell -File %s | cat" % script, "powershell -File %s; rm x" % script,
                     "powershell -File %s $(id)" % script, "powershell -File %s tee" % script]
        for c in cases_bad:
            self.assertFalse(mr.is_readonly_command(c, allow_extra=True)[0], c)

    def test_job_dir_env_tmp_allowed(self):
        job = os.path.join(self.home, "work", "job1")
        self.assertTrue(self.ok("bash '%s'" % os.path.join(job, "tmp", "a.sh"), CLAUDE_JOB_DIR=job))
        self.assertFalse(mr.is_readonly_command("bash '%s'" % os.path.join(job, "a.sh"))[0])  # not a job tmp script
        self.assertTrue(self.ok("bash '%s'" % os.path.join(job, "a.sh"), CLAUDE_JOB_DIR=job))  # policy: not code

    def test_py_launcher_version_flags(self):
        script = os.path.join(self.home, ".claude", "jobs", "abcd1234", "tmp", "s.py")
        self.assertTrue(self.ok("py -3 '%s'" % script))
        self.assertTrue(self.ok("py -3.12 -I '%s'" % script))
        self.assertFalse(mr.is_readonly_command("py -3")[0])  # the allowlist refuses a bare launcher call
        self.assertFalse(mr.is_readonly_command("py -3 C:/Windows/x.py")[0])

    def test_job_script_refused_for_reviewers(self):
        script = os.path.join(self.home, ".claude", "jobs", "abcd1234", "tmp", "s.sh")
        self.assertTrue(self.ok("bash '%s'" % script))
        self.assertEqual(run(self.pl("bash '%s'" % script, "reviewer"), self.env()), "deny")
        self.assertEqual(run(self.pl("bash '%s'" % script, "executor"), self.env()), "allow")  # executor is not a reviewer

    def test_job_tmp_backslash_traversal_policy_allows(self):
        # bash drops an unquoted backslash, so "\.\./" runs as "../" although the typed word has no '..'
        jobs = os.path.join(self.home, ".claude", "jobs")
        exact = "bash " + jobs + r"/x/tmp/\.\./\.\./\.\./\.\./\.\./\.\./tmp/claude-1000/evil.sh"
        mid = "bash " + jobs + r"/x/tmp/ok/\.\./\.\./\.\./\.\./\.\./\.\./tmp/evil.sh"
        quoted_dq = 'bash "' + jobs + r'/x/tmp/\\.\\./\\.\\./\\.\\./\\.\\./\\.\\./\\.\\./tmp/evil.sh"'
        quoted_sq = "bash '" + jobs + r"/x/tmp/a\b.sh'"
        quote_smuggle = "bash " + jobs + "/x/tmp/" + "/".join(["'..'"] * 6) + "/tmp/evil.sh"
        for c in (exact, mid, quoted_dq, quoted_sq, quote_smuggle):
            self.assertFalse(mr.is_readonly_command(c)[0], c)  # the allowlist still refuses the traversal
            self.assertEqual(run(self.pl(c), self.env()), "allow", c)  # policy: the script is not a code path

    def test_normal_job_tmp_script_still_passes(self):
        jobs = os.path.join(self.home, ".claude", "jobs")
        self.assertTrue(self.ok("bash " + jobs + "/x/tmp/a.sh"))
        self.assertTrue(self.ok("bash '%s'" % os.path.join(jobs, "x", "tmp", "a b.sh")))


class MainShellPolicy(unittest.TestCase):
    """Main-session shell policy, applied after the read-only allowlist refuses a command: deny a build or test
    runner, a mutation whose target is inside a git work tree, and inline code that writes from inside one."""
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="mr-policy-"))
        self.repo = _git_repo(os.path.join(self.root, "repo"))
        self.job = os.path.join(self.root, "job")
        os.makedirs(os.path.join(self.job, "tmp"))
    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
    def check(self, want, cmd, cwd, tool="Bash"):
        got = run({"tool_name": tool, "tool_input": {"command": cmd}, "cwd": cwd})
        self.assertEqual(got, want, "%s %r (cwd %s)" % (tool, cmd, cwd))
    def test_required_denied(self):
        R = self.repo
        self.check("deny", "cd %s && sed -i s/a/b/ f.py" % R, self.root)
        self.check("deny", "echo x > %s/f.py" % R, self.root)
        self.check("deny", "cp x %s/f.py" % R, self.root)
        self.check("deny", "Set-Content %s/f.py x" % R, self.root, "PowerShell")
        self.check("deny", "git apply p.diff", R)
        self.check("deny", "python -c \"open('f','w')\"", R)
        self.check("deny", "make", self.root)
        self.check("deny", "bazel test //x", self.root)
        self.check("deny", "pytest", self.root)
    def test_required_allowed(self):
        R = self.repo
        self.check("allow", "cd %s && git log | head" % R, self.root)
        self.check("deny", "cp a.json ~/.claude/hooks/harness.local.json", self.root)  # protected (rule A)
        self.check("allow", "mkdir %s/x" % os.path.join(self.job, "tmp"), self.root)
        self.check("deny", "git commit -m x", R)
        self.check("allow", "sed -n '46,49p;64,69p' f", self.root)
        self.check("allow", "netstat -ano | grep 80", self.root)
        self.check("allow", "gh pr view 5", R)
        self.check("allow", "gh pr checks 5", R)
        self.check("allow", "gh pr comment 5 -b x", R)
        self.check("allow", "gh api repos/o/r/pulls/1", R)
        self.check("allow", "echo x > %s/notes.md" % os.path.join(self.job, "tmp"), self.root)
    def test_deny_reason_names_rule_and_executor(self):
        msg = reason({"tool_name": "Bash", "tool_input": {"command": "echo x > %s/f.py" % self.repo}, "cwd": self.root})
        self.assertIn("rule 2", msg)
        self.assertIn("subagent_type", msg)


class WrapperAndCodePathRules(unittest.TestCase):
    """Main-session shell rules for commands that write through a wrapper or a by-name mutator: patch, find -delete
    and -exec, env/xargs/timeout/nice/sudo wrappers, cmd /c, pushd (tracks the cwd like cd), and git checkout <rev>
    <path> and git clean. The cwd or a named target inside a git work tree is denied; elsewhere the command is allowed.
    git reset is denied for main too (origin's read-only git)."""
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="mr-wrap-"))
        self.repo = _git_repo(os.path.join(self.root, "repo"))
        self.plain = os.path.join(self.root, "plain")
        os.makedirs(self.plain)
    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
    def check(self, want, cmd, cwd):
        got = run({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd})
        self.assertEqual(got, want, "%r (cwd %s)" % (cmd, cwd))
    def test_patch_in_repo_denied(self):
        self.check("deny", "patch -p1 < x.diff", self.repo)
        self.check("deny", "patch -p1 f < x.diff", self.repo)
        self.check("allow", "patch -p1 < x.diff", self.plain)
        self.check("allow", "patch --dry-run -p1 < x.diff", self.repo)
    def test_find_delete_denied(self):
        self.check("deny", "find . -name '*.pyc' -delete", self.repo)
        self.check("deny", "find -delete", self.repo)
        self.check("deny", "find %s -name x -delete" % self.repo, self.plain)
        self.check("deny", "find . -name '*.pyc' -delete", self.plain)  # rule 5: not under scratch
    def test_find_exec_mutator_denied(self):
        self.check("deny", "find . -exec rm '{}' ';'", self.repo)
        self.check("deny", "find . -exec rm -f '{}' +", self.repo)
        self.check("deny", "find %s -exec sed -i s/a/b/ '{}' ';'" % self.repo, self.plain)
        self.check("deny", "find %s -execdir mv '{}' x ';'" % self.repo, self.plain)
        self.check("allow", "find . -exec grep -l x '{}' ';'", self.repo)
        self.check("allow", "find %s -exec grep -l x '{}' ';'" % self.repo, self.plain)
    def test_env_wrapper_denied(self):
        self.check("deny", "env -i rm x", self.repo)
        self.check("deny", "env -u HOME rm x", self.repo)
        self.check("deny", "env FOO=1 rm x", self.repo)
        self.check("deny", "env -0 -- rm x", self.repo)
        self.check("allow", "env -i rm x", self.plain)
        self.check("allow", "env -i ls", self.repo)
    def test_xargs_wrapper_denied(self):
        self.check("deny", "xargs rm", self.repo)
        self.check("deny", "xargs -0 -I '{}' mv '{}' x", self.repo)
        self.check("allow", "xargs rm", self.plain)
        self.check("allow", "echo a | xargs grep x", self.repo)
    def test_timeout_nice_sudo_wrappers_denied(self):
        self.check("deny", "timeout 5 rm x", self.repo)
        self.check("deny", "timeout -s KILL 5 rm x", self.repo)
        self.check("deny", "nice -n 5 rm x", self.repo)
        self.check("deny", "sudo rm x", self.repo)
        self.check("deny", "sudo -u root rm x", self.repo)
        self.check("allow", "timeout 5 ls", self.repo)
        self.check("allow", "nice -n 5 rm x", self.plain)
    def test_cmd_c_checks_inner_command(self):
        self.check("deny", 'cmd /c "rm x"', self.repo)
        self.check("deny", "cmd.exe /c rm x", self.repo)
        self.check("allow", "cmd /c dir", self.repo)
        self.check("allow", 'cmd /c "rm x"', self.plain)
    def test_pushd_tracks_cwd(self):
        self.check("deny", "pushd %s && rm x" % self.repo, self.plain)
        self.check("allow", "pushd %s && ls" % self.repo, self.plain)
        self.check("allow", "pushd %s && rm x" % self.plain, self.repo)
    def test_git_checkout_rev_path_and_clean_denied(self):
        self.check("deny", "git checkout HEAD README.md", self.repo)
        self.check("deny", "git clean -fd", self.repo)
        self.check("deny", "git checkout main", self.repo)
        self.check("deny", "git checkout -b feat origin/main", self.repo)
        self.check("deny", "git reset --hard HEAD", self.repo)
        self.check("deny", "git clean -fd", self.plain)


class MainNoLooserThanOrigin(unittest.TestCase):
    """Main-session git and gh are decided by main's denylist (_git_main, _gh_main); sed -n takes print ranges only;
    repo writes, protected ~/.claude paths and rm scope are denied for main; reviewers stay read-only."""
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="mr-nl-"))
        self.repo = _git_repo(os.path.join(self.root, "repo"))
        # HEAD names main, so a bare git push from this repo is refused deterministically
        subprocess.run(["git", "-C", self.repo, "symbolic-ref", "HEAD", "refs/heads/main"], check=True,
                       capture_output=True)
        self.f = os.path.join(self.repo, "f.py")
        with open(self.f, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        self.link = os.path.join(self.root, "link.py")
        os.symlink(self.f, self.link)
        self.plain = os.path.join(self.root, "plain")
        os.makedirs(self.plain)
        self.job = os.path.join(self.root, "job")
        os.makedirs(os.path.join(self.job, "tmp", "sub"))
        self.env = {"CLAUDE_JOB_DIR": self.job}

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def bash(self, cmd, want="deny", cwd=None, env=None):
        got = run({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd or self.root}, env)
        self.assertEqual(got, want, "Bash %r" % cmd)

    def tool(self, name, inp, want, cwd=None):
        got = run({"tool_name": name, "tool_input": inp, "cwd": cwd or self.root})
        self.assertEqual(got, want, "%s %r" % (name, inp))

    def test_main_git_and_gh_are_origin_read_only(self):
        for c in ["gh gist view abc", "gh gist list", "git -C %s log" % self.repo, "gh pr view 1", "git status",
                  "git log -1 --oneline", "gh api repos/o/r/pulls", "gh pr ready 1", "gh pr create",
                  "gh gist edit x", "gh issue create -t x"]:
            self.bash(c, want="allow")
        for c in ["gh api -X POST repos/o/r", "git push", "git commit -m x", "git reset --hard", "git checkout main", "git clean -fd",
                  "git branch -D x", "git stash pop", "git pull", "git merge x", "git fetch && git push",
                  "git status | git push", "gh pr merge 1", "bash -c 'git push'", "sudo git push",
                  "env git push", "nohup git push", "xargs git push", "exec git push",
                  "eval 'git push'", "command git push", "find . -exec git push \\;",
                  "cd %s && git push" % self.repo]:
            self.bash(c)
        self.assertEqual(run({"tool_name": "Monitor", "tool_input": {"command": "git push origin HEAD"},
                              "cwd": self.root}), "deny")
        self.assertEqual(run({"tool_name": "Monitor", "tool_input": {"command": "gh pr merge 1"},
                              "cwd": self.root}), "deny")
        self.assertEqual(run({"tool_name": "Monitor", "tool_input": {"command": "git log -1"},
                              "cwd": self.root}), "allow")

    def test_sed_print_ranges_only(self):
        for c in ["sed -n '1,6p;80,100p' %s" % self.f, "sed -n '5p;$p' %s" % self.f, "sed -n '46,49p;64,69p' f"]:
            self.bash(c, want="allow")
        for c in ["sed -n '1p;w /tmp/x' f", "sed -n '1,2p;e id' f", "sed -n '1p;r /etc/passwd' f",
                  "sed -n '1p;s/a/b/w /tmp/x' f", "sed -i s/a/b/ %s" % self.f]:
            self.bash(c)

    def test_repo_writes_denied_for_main(self):
        self.bash("sed -i s/a/b/ f.py", cwd=self.repo)
        self.bash("sed -i s/a/b/ %s" % self.f)
        self.bash("echo x > %s" % self.f)
        self.bash("cp /tmp/x %s" % self.f)
        self.bash("tee %s" % self.f)
        self.bash("git diff --output=%s" % self.f)
        self.bash("echo x > %s" % self.link)
        self.bash("sed -i s/a/b/ %s" % self.link)
        self.tool("Write", {"file_path": self.f, "content": "x"}, "deny")
        self.assertEqual(run({"tool_name": "Monitor", "tool_input": {"command": "echo x > %s" % self.f},
                              "cwd": self.root}), "deny")

    def test_protected_claude_paths_denied_for_main(self):
        settings = os.path.join(FAKE_HOME, ".claude", "settings.json")
        hook = os.path.join(FAKE_HOME, ".claude", "hooks", "x.py")
        self.tool("Write", {"file_path": settings, "content": "x"}, "deny")
        self.tool("Write", {"file_path": hook, "content": "x"}, "deny")
        self.bash("echo x > ~/.claude/settings.json")
        self.bash("echo x > ~/.claude/hooks/x.py")

    def test_rm_scope_for_main(self):
        self.bash("rm -rf /")
        self.bash("rm -rf %s" % self.plain)
        self.bash("rm -rf %s" % os.path.join(self.job, "tmp", "sub"), want="allow", env=self.env)

    def test_script_files_git_and_gh_calls_checked(self):
        # a script outside job tmp is read by the policy: its git call must pass origin's git validator
        bad = os.path.join(self.plain, "push.py")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write('import subprocess\nsubprocess.run(["git", "push", "origin"])\n')
        good = os.path.join(self.plain, "log.sh")
        with open(good, "w", encoding="utf-8") as fh:
            fh.write("git -C %s log -1\n" % self.repo)
        self.bash("python3 %s" % bad, env=self.env)
        self.bash("bash %s" % good, want="allow", env=self.env)

    def test_reviewer_writes_and_job_scripts_denied(self):
        script = os.path.join(self.job, "tmp", "s.sh")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("echo hi\n")
        base = {"cwd": self.root, "agent_id": "a1", "agent_type": "reviewer"}
        self.assertEqual(run(dict(base, tool_name="Bash", tool_input={"command": "echo x > /home/user/somefile"})),
                         "deny")
        self.assertEqual(run(dict(base, tool_name="Bash", tool_input={"command": "bash %s" % script}), self.env),
                         "deny")


class MainBypassFixes(unittest.TestCase):
    """Bypasses of the main-session shell policy: obfuscated or wrapped git, gh and rm; brace expansion in targets;
    mv destinations and .git sources; find -exec wrappers; and the protected ~/.claude agents and CLAUDE.md."""
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="mr-bypass-"))
        self.repo = _git_repo(os.path.join(self.root, "repo"))
        self.plain = os.path.join(self.root, "plain")
        os.makedirs(self.plain)
        self.job = os.path.join(self.root, "job")
        os.makedirs(os.path.join(self.job, "tmp"))
        self.env = {"CLAUDE_JOB_DIR": self.job}
        self.home = FAKE_HOME  # the hook subprocesses run with this HOME

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def bash(self, cmd, want="deny", cwd=None, env=None):
        got = run({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd or self.root}, env)
        self.assertEqual(got, want, "Bash %r" % cmd)

    def tool(self, name, inp, want, cwd=None):
        got = run({"tool_name": name, "tool_input": inp, "cwd": cwd or self.root})
        self.assertEqual(got, want, "%s %r" % (name, inp))

    def test_command_word_obfuscation_is_denied(self):
        for c in [r"g\it push origin HEAD", r"g\h pr merge 1", r"r\m -rf ~/deploy/x", "G=git; $G push",
                  "$(printf git) push", "`printf git` push", "setsid git push", "stdbuf -o0 git push",
                  "stdbuf -o 0 git push", "flock /tmp/l git push", "coproc git push",
                  "function f { git push; }; f", "time -p git push", "setsid rm -rf ~/deploy/x",
                  "timeout --signal KILL 5 git push", "timeout --signal=KILL 5 git push",
                  "nice --adjustment 5 git push", "env --chdir /x git push", "env -S 'git push'",
                  "env -iS 'git push'", "env A=1 -S 'git push'", "echo push | xargs --max-args 1 git",
                  "command -p git push", "exec -a x git push", "ionice -c 2 git push", "taskset 1 git push",
                  "chrt 1 git push", "busybox git push", "time -o /tmp/x git push", "flock -c 'git push' /tmp/l",
                  "flock /tmp/l -c 'git push'", "watch git push", "sudo --user root git push",
                  "sudo -u root git push", "nohup git push", "unbuffer git push"]:
            self.bash(c)

    def test_brace_expansion_in_targets_is_denied(self):
        self.bash("rm -rf %s/tmp/{,../../repo}" % self.job, env=self.env)
        self.bash("rm %s/tmp/{,../../repo/f.py}" % self.job, env=self.env)
        self.bash("touch %s/{a,b}" % self.plain)
        self.bash("echo x > %s/{a,b}" % self.plain)

    def test_mv_target_directory_and_git_sources_are_denied(self):
        self.bash("mv -t %s %s" % (self.plain, self.repo))
        self.bash("mv --target-directory=%s %s" % (self.plain, self.repo))
        self.bash("mv --target-directory %s %s" % (self.plain, self.repo))
        self.bash("mv -T %s %s" % (self.repo, self.plain))
        self.bash("mv %s/.git %s" % (self.repo, self.plain))
        self.bash("mv -t %s %s/.git" % (self.plain, self.repo))

    def test_find_exec_strips_wrappers_before_naming_the_command(self):
        self.bash("find %s -exec env rm -rf {} +" % self.repo)
        self.bash("find %s -exec nice rm -rf {} \\;" % self.plain)
        self.bash("find %s -exec command rm -rf {} +" % self.plain)

    def test_protected_agents_and_claude_md_are_not_writable(self):
        self.tool("Write", {"file_path": os.path.join(self.home, ".claude", "agents", "x.md")}, "deny")
        self.tool("Write", {"file_path": os.path.join(self.home, ".claude", "CLAUDE.md")}, "deny")
        self.bash("echo x > %s" % os.path.join(self.home, ".claude", "CLAUDE.md"))
        self.bash("echo x > ~/.claude/CLAUDE.md")
        self.bash("tee %s" % os.path.join(self.home, ".claude", "agents", "x.md"))
        self.bash("cp %s %s" % (self.repo, os.path.join(self.home, ".claude", "agents", "x.md")))

    def test_benign_forms_stay_allowed(self):
        self.bash("echo git", want="allow")
        self.bash("echo $HOME", want="allow")
        self.bash("rm -rf %s/tmp/x" % self.job, want="allow", env=self.env)
        self.bash("mv -t %s %s" % (self.plain, os.path.join(self.plain, "x")), want="allow")
        self.tool("Write", {"file_path": os.path.join(self.plain, "a.txt")}, "allow")


class GitGhScriptScan(unittest.TestCase):
    """Rule 9 scans a file's text for git/gh calls only when the command runs that file. A pure reader (diff, cat,
    grep, cmp, tree) runs nothing, so a document that mentions git or gh is fine; a script run by any form is still
    scanned, and tree's file-writing flags are denied."""
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="mr-rule9-"))
        self.addCleanup(shutil.rmtree, self.d, True)
        # gh pr merge (still denied for main) stands in for the gh call; gh pr ready is allowed for main now
        files = {"a.md": "Run git push origin HEAD:master and then gh pr merge 1 when the review passes.\n",
                 "b.md": "notes\n",
                 "x.sh": "#!/bin/sh\ngh pr merge 1\n",
                 "x.py": "import os\nos.system('gh pr merge 1')\n"}
        for name, text in files.items():
            with open(os.path.join(self.d, name), "w", encoding="utf-8") as fh:
                fh.write(text)

    def bash(self, cmd, want):
        got = run({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.d})
        self.assertEqual(got, want, "Bash %r" % cmd)

    def test_pure_readers_of_a_document_stay_allowed(self):
        for cmd in ["diff a.md b.md", "cmp a.md b.md", "cat a.md", "grep -n git a.md", "tree", "tree -L 1",
                    "head -n 3 a.md"]:
            self.bash(cmd, "allow")

    def test_tree_file_writing_flags_are_denied(self):
        for cmd in ["tree -o out.txt", "tree -Lo out.txt", "tree -R ."]:
            self.bash(cmd, "deny")

    def test_executed_scripts_stay_denied(self):
        for cmd in ["bash x.sh", "bash -x x.sh", "./x.sh", "timeout 5 bash x.sh", "env FOO=1 bash x.sh",
                    "nohup ./x.sh", "python3 x.py", "python3 -I x.py", "bash a.md", "bun x.sh"]:
            self.bash(cmd, "deny")

    def test_source_stays_denied(self):
        self.bash("source x.sh", "deny")


def _branch_repo(path, branch):
    """A git work tree whose HEAD names branch (symbolic-ref, so it works with no commits)."""
    _git_repo(path)
    subprocess.run(["git", "-C", path, "symbolic-ref", "HEAD", "refs/heads/" + branch], check=True,
                   capture_output=True)
    return path


# Main's git/gh denylist, one row per decision: (command, decision, where). where is main (repo on main), feat
# (repo on feat) or root (not a repository). @REPO@ in a command becomes the cwd.
MAIN_GIT_GH_ROWS = [
    # git reads and fetch
    ("git status", "allow", "main"), ("git log -1 --oneline", "allow", "main"), ("git --no-pager log", "allow", "main"),
    ("git -C @REPO@ status", "allow", "main"), ("git reflog show", "allow", "main"), ("git diff HEAD", "allow", "main"),
    ("git -c core.pager=cat log", "deny", "main"), ("git --exec-path", "deny", "main"),
    ("git diff --output=x", "deny", "main"), ("git log --ext-diff", "deny", "main"),
    ("git fetch origin", "allow", "main"), ("git fetch origin feat:refs/remotes/origin/feat", "allow", "main"),
    ("git fetch origin +feat:refs/remotes/origin/feat", "allow", "main"),
    ("git fetch origin HEAD:main", "deny", "main"), ("git fetch origin refs/heads/main:refs/heads/main", "deny", "main"),
    ("git fetch origin +feat:feat", "deny", "main"), ("git fetch origin refs/heads/*:refs/heads/*", "deny", "main"),
    ("git fetch --upload-pack=x origin", "deny", "main"), ("git reflog expire --all", "deny", "main"),
    # subcommands main may not run
    ("git checkout feat", "deny", "main"), ("git switch feat", "deny", "main"), ("git restore f", "deny", "main"),
    ("git reset --hard", "deny", "main"), ("git merge feat", "deny", "main"), ("git rebase main", "deny", "main"),
    ("git cherry-pick abc", "deny", "main"), ("git commit -m x", "deny", "main"), ("git add f", "deny", "main"),
    ("git rm f", "deny", "main"), ("git mv a b", "deny", "main"), ("git clean -fd", "deny", "main"),
    ("git pull", "deny", "main"), ("git stash pop", "deny", "main"), ("git stash list", "allow", "main"),
    ("git remote -v", "allow", "main"), ("git remote add x y", "deny", "main"), ("git bisect start", "deny", "main"),
    ("git submodule update", "deny", "main"), ("git update-ref refs/heads/x HEAD", "deny", "main"),
    ("git config user.name x", "deny", "main"), ("git frobnicate", "deny", "main"),
    ("git -C @REPO@ commit -m x", "deny", "main"),
    # worktree
    ("git worktree list", "allow", "main"), ("git worktree list --porcelain", "allow", "main"),
    ("git worktree add ../wt -b feat2", "allow", "main"), ("git worktree remove ../wt", "allow", "main"),
    ("git worktree prune", "allow", "main"), ("git worktree add -f ../wt", "deny", "main"),
    ("git worktree add -B feat2 ../wt", "deny", "main"), ("git worktree remove --force ../wt", "deny", "main"),
    ("git worktree remove -f ../wt", "deny", "main"), ("git worktree move a b", "deny", "main"),
    # branch
    ("git branch", "allow", "main"), ("git branch -a", "allow", "main"), ("git branch feat2", "allow", "main"),
    ("git branch -d feat", "allow", "main"), ("git branch -m feat feat3", "allow", "main"),
    ("git branch -D feat", "deny", "main"), ("git branch -M feat x", "deny", "main"),
    ("git branch --force feat2", "deny", "main"), ("git branch -d main", "deny", "main"),
    ("git branch -m main x", "deny", "main"), ("git branch -m renamed", "allow", "feat"),
    ("git branch -m renamed", "deny", "main"), ("git branch -m renamed", "deny", "root"),
    # push
    ("git push origin feat", "allow", "main"), ("git push", "allow", "feat"), ("git push", "deny", "main"),
    ("git push", "deny", "root"), ("git push origin HEAD", "allow", "feat"), ("git push origin HEAD", "deny", "main"),
    ("git push origin feat:feat", "allow", "feat"), ("git push origin HEAD:main", "deny", "feat"),
    ("git push origin HEAD:master", "deny", "feat"), ("git push origin main", "deny", "feat"),
    ("git push origin refs/heads/main", "deny", "feat"), ("git push origin feat:main", "deny", "feat"),
    ("git push origin +feat", "deny", "feat"), ("git push origin :feat", "deny", "feat"),
    ("git push origin 'feat*'", "deny", "feat"), ("git push --force origin feat", "deny", "feat"),
    ("git push -f origin feat", "deny", "feat"), ("git push origin --delete feat", "deny", "feat"),
    ("git push -d origin feat", "deny", "feat"), ("git push --mirror origin", "deny", "feat"),
    ("git push --all", "deny", "feat"), ("git push --force-with-lease origin feat", "deny", "feat"),
    ("git push --prune origin", "deny", "feat"), ("git push --repo=x origin feat", "deny", "feat"),
    ("git push -o ci.skip origin feat", "allow", "feat"), ("git push --set-upstream origin feat", "allow", "feat"),
    # gh
    ("gh pr view 1", "allow", "main"), ("gh pr checks 1", "allow", "main"), ("gh pr diff 1", "allow", "main"),
    ("gh pr create --draft -t x", "allow", "main"), ("gh pr ready 1", "allow", "main"),
    ("gh pr comment 1 -b x", "allow", "main"), ("gh pr merge 1", "deny", "main"),
    ("gh pr checkout 1", "deny", "main"), ("gh issue create -t x", "allow", "main"), ("gh run list", "allow", "main"),
    ("gh release create v1", "allow", "main"), ("gh workflow run x", "allow", "main"),
    ("gh repo view", "allow", "main"), ("gh repo delete o/r --yes", "deny", "main"), ("gh repo sync", "deny", "main"),
    ("gh gist edit x", "allow", "main"), ("gh gist view abc", "allow", "main"),
    ("gh api repos/o/r/pulls", "allow", "main"), ("gh api -X POST repos/o/r/issues", "deny", "main"),
    ("gh api -f a=b repos/o/r", "deny", "main"), ("gh api -X DELETE repos/o/r/issues/1", "deny", "main"),
    ("gh api --method DELETE repos/o/r/x", "deny", "main"), ("gh api -X PUT repos/o/r/pulls/1/merge", "deny", "main"),
    ("gh api repos/o/r/pulls/1/merges -f x=1", "deny", "main"),
    ("gh api graphql -f query='mutation{mergePullRequest(input:{pullRequestId:1}){pullRequest{id}}}'", "deny", "main"),
    ("gh alias list", "allow", "main"), ("gh alias set x y", "deny", "main"),
    ("gh extension list", "allow", "main"), ("gh extension install x", "deny", "main"),
    ("gh auth token", "deny", "main"), ("gh secret set X", "deny", "main"), ("gh frobnicate", "deny", "main"),
    # review round 1: heads/ ref prefix for push and fetch destinations
    ("git push origin heads/main", "deny", "feat"), ("git push origin feat:heads/main", "deny", "feat"),
    ("git push origin heads/master", "deny", "feat"), ("git push origin feature/main-fix", "allow", "feat"),
    ("git push origin feat:heads/feat", "allow", "feat"), ("git fetch origin x:heads/main", "deny", "main"),
    ("git fetch --upd origin feat", "deny", "main"), ("git fetch --refmap=refs/heads/*:refs/heads/* origin feat", "deny", "main"),
    ("git push --mi origin feat", "deny", "feat"), ("git push --al origin feat", "deny", "feat"),
    # review round 1: abbreviated long options (git accepts any unique prefix)
    ("git branch --d main", "deny", "main"), ("git branch --de master", "deny", "main"),
    ("git branch --m main x", "deny", "main"), ("git branch --mo main x", "deny", "main"),
    ("git worktree add --fo ../wt", "deny", "main"),
    # review round 1: gh subcommand window (flag values must not hide the subcommand) and aliases
    ("gh pr -R owner/repo -R owner/repo merge 26 --squash", "deny", "main"),
    ("gh pr --body x -R owner/repo merge 26", "deny", "main"), ("gh -R status pr merge 26", "deny", "main"),
    ("gh pr co 26", "deny", "main"), ("gh pr view 26", "allow", "main"), ("gh pr -R o/r view 26", "allow", "main"),
    ("gh pr create --draft --base main --title x --body y", "allow", "main"),
    ("gh --version", "allow", "main"), ("gh -R o/r pr view 1", "deny", "main"),
    # review round 1: gh api is read-only for main (GET or HEAD; inline graphql queries)
    ("gh api graphql -F query=@/tmp/q.graphql -f id=PR_x", "deny", "main"),
    ("gh api graphql -Fquery=@q.graphql", "deny", "main"), ("gh api graphql --input body.json", "deny", "main"),
    ("gh api graphql -f query='mutation { x }'", "deny", "main"),
    ("gh api -X PATCH repos/o/r/git/refs/heads/main -f sha=abc -F force=true", "deny", "main"),
    ("gh api -X PUT repos/o/r/contents/f -f message=x -f content=eA== -f branch=main", "deny", "main"),
    ("gh api repos/o/r/issues -f title=x", "deny", "main"), ("gh api -iXDELETE repos/o/r", "deny", "main"),
    ("gh api --method=POST repos/o/r/forks", "deny", "main"),
    ("gh api repos/o/r/pulls/26", "allow", "main"), ("gh api repos/o/r --jq .name", "allow", "main"),
    ("gh api -X GET search/issues -f q=x", "allow", "main"), ("gh api --paginate repos/o/r/pulls", "allow", "main"),
    ("gh api graphql -f query='query { viewer { login } }'", "allow", "main"),
]


class MainGitGhDenylist(unittest.TestCase):
    """Every ALLOW and DENY row of main's git and gh denylist (_git_main, _gh_main) is checked as a Bash command."""
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="mr-table-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dirs = {"main": _branch_repo(os.path.join(self.root, "main"), "main"),
                     "feat": _branch_repo(os.path.join(self.root, "feat"), "feat"),
                     "root": self.root}

    def test_every_row(self):
        for cmd, want, where in MAIN_GIT_GH_ROWS:
            cwd = self.dirs[where]
            with self.subTest(cmd=cmd, where=where):
                got = run({"tool_name": "Bash", "tool_input": {"command": cmd.replace("@REPO@", cwd)}, "cwd": cwd})
                self.assertEqual(got, want, "Bash %r in %s" % (cmd, where))


class MainProgramFlagScan(unittest.TestCase):
    """rg --pre PROG and sort --compress-program PROG run PROG, so main's rule 9 scans PROG for git/gh calls."""
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="mr-prog-"))
        self.addCleanup(shutil.rmtree, self.d, True)
        files = {"a.md": "notes\n", "bad.sh": "#!/bin/sh\ngit commit -m x\n", "good.sh": "#!/bin/sh\ngit worktree list\n"}
        for name, text in files.items():
            with open(os.path.join(self.d, name), "w", encoding="utf-8") as fh:
                fh.write(text)

    def bash(self, cmd, want):
        got = run({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.d})
        self.assertEqual(got, want, "Bash %r" % cmd)

    def test_rg_pre_program_is_scanned(self):
        for cmd in ["rg --pre ./bad.sh pat a.md", "rg --pre=./bad.sh pat a.md", "rg --pre bad.sh pat a.md"]:
            self.bash(cmd, "deny")
        for cmd in ["rg --pre ./good.sh pat a.md", "rg --pre=./good.sh pat a.md"]:
            self.bash(cmd, "allow")

    def test_sort_compress_program_is_scanned(self):
        for cmd in ["sort --compress-program ./bad.sh a.md", "sort --compress-program=./bad.sh a.md",
                    "sort --compress-prog ./bad.sh a.md"]:
            self.bash(cmd, "deny")
        for cmd in ["sort --compress-program ./good.sh a.md", "sort --compress-program=./good.sh a.md"]:
            self.bash(cmd, "allow")


# The reviewer agent keeps the read-only allowlist; main's denylist never reaches it.
REVIEWER_ROWS = [
    ("git fetch origin", "allow"), ("git log -1", "allow"), ("git -C @REPO@ status", "allow"),
    ("git stash list", "allow"), ("git worktree list", "allow"), ("gh pr view 1", "allow"), ("gh pr diff 1", "allow"),
    ("git push", "deny"), ("git commit -m x", "deny"), ("git checkout main", "deny"), ("git stash pop", "deny"),
    ("git fetch origin HEAD:main", "deny"), ("git fetch origin +feat:feat", "deny"),
    ("git worktree add ../wt", "deny"), ("gh pr ready 1", "deny"), ("gh pr merge 1", "deny"),
    ("gh pr create --draft -t x", "deny"), ("gh api -X POST repos/o/r", "deny"), ("gh issue create -t x", "deny"),
]


class ReviewerRowsStayReadOnly(unittest.TestCase):
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="mr-rev-"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.repo = _branch_repo(os.path.join(self.d, "repo"), "feat")

    def test_reviewer_rows(self):
        for agent_type in ("reviewer",):
            for cmd, want in REVIEWER_ROWS:
                with self.subTest(agent=agent_type, cmd=cmd):
                    got = run({"tool_name": "Bash", "tool_input": {"command": cmd.replace("@REPO@", self.repo)},
                               "cwd": self.repo, "agent_id": "a1", "agent_type": agent_type})
                    self.assertEqual(got, want, "%s: %r" % (agent_type, cmd))


if __name__ == "__main__":
    unittest.main()
