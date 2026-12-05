#!/usr/bin/env python3
"""PreToolUse guard: main agent plans + dispatches; subagents write.

Main agent == hook payload without `agent_id` (verified by probe).
Denies Bash/Monitor/PowerShell and file-mutating tools for the main agent, except
writes to paths that are not code. Code is anything inside a git work tree (a .git
directory or a linked worktree's .git file). Fails open on unparseable input.
Disable for the main session with CLAUDE_MAIN_WRITE=1 (this does not lift reviewer rules).
Reviewer subagents (payload `agent_id` set and `agent_type` exactly `reviewer`, which also does failure
diagnosis) get the read-only rules of the reviewer kind (is_reviewer), and may start a shell command with `cd <path> &&`
(or a plain `cd <path>`). Reviewers never get main's git/gh allowances (rules 6, 7 and 9 below).
Reviewer writes are limited to temp roots (the job tmp dir and /tmp/claude-UID): no plans dirs, no memory dir.
Other subagents, including `executor`, are unrestricted.
Machine-local settings come from one config file (not committed): the path in
CLAUDE_HARNESS_CONFIG, or ~/.claude/hooks/harness.local.json. See README.md, "Local config".
  readonly_scripts  extra read-only scripts (e.g. a project status check) are allowed:
                    [{"pattern": "<regex>", "flags": ["--json", ...]}]
  exempt_env        {"VAR": ["glob", ...]}: a session is exempt (this hook does not
                    restrict it) when some VAR is non-empty and matches one glob.
  main_allow_commands  ["glob", ...]: extra single simple commands allowed for the MAIN session only
                    (never reviewers). A glob (fnmatch.fnmatchcase) must match the command's words joined
                    by single spaces, quotes removed. BAD_CHARS, the '$'/'{' rule, the redirect rule and
                    BANNED_WORDS still apply, and a command with an unquoted pipe never matches.
A missing, unreadable or malformed file, or a malformed entry, means no scripts, no exemptions
and no extra commands. Globs use fnmatch.fnmatchcase, so matching is case-sensitive.

Shell rules (Bash): the command must pass a read-only allowlist. Quoting follows bash. Single quotes are
fully literal, so nothing inside them counts. Inside double quotes only '$' and backtick count (they expand);
';', '&', '|', '<', '>', '{' and '}' are literal there. Outside quotes a backslash makes the next character
literal, but '$', backtick and '{' are still refused. Newline and CR are refused everywhere. The command is
split at unquoted '&&', '||' and ';', and every non-empty part must pass the pipeline checks below. For the main session only, a command the
allowlist refuses is judged by the shell policy (shell_denial). It is denied by a build or test runner (rule 1); by a write whose target
lies inside a git work tree, through a redirect, cp, mv, sed -i or similar (rule 2); by inline code (python -c, bash -c and similar)
that can write while its cwd or an argument is inside a work tree (rule 3); and by sed outside its read-only print, delete and
substitute forms (rule 4). Otherwise it is allowed. A command matching main_allow_commands, or a script run from a Claude job tmp dir
(is_job_script_command: bash/sh/py/python/powershell with a path under ~/.claude/jobs/<id>/tmp/ or $CLAUDE_JOB_DIR/tmp/), is allowed
as before. For the main session, nothing else is refused by the policy: background '&', '$(' and backticks pass unless a rule above denies them. The redirects 2>/dev/null, >/dev/null, 2>&1 and &>/dev/null are allowed when unquoted
and delimited, and are stripped before the check; any other '<' or '>' is refused. Shell comments are off
(a mid-word '#' is literal, as in bash). Each command's banned
options (SIMPLE_BAD_FLAGS) are matched option-aware: a long name is refused when any banned long
option starts with it (GNU prefixes), and a short cluster when it holds a banned letter. sed is
print/delete/substitute only, with no -i, -f, -s or extra scripts. git --output and --ext-diff
are refused on every subcommand. rg --pre and --hostname-bin are refused.

Main's git and gh (rules 6, 7 and 9) use a denylist, not the read-only allowlist. Rule 6 (_git_main): reads, fetch
(a refspec may not write refs/heads/main or master, and a forced refspec may write only refs/remotes or refs/tags),
git worktree add, list, prune and remove (never forced), git branch (never forced; main and master are never deleted or
renamed), non-forced git push (never to main or master, never deleting, mirror or --all), stash list and remote [-v] are
allowed. checkout, switch, reset, merge, rebase, commit, add, pull and the other GIT_MAIN_DENY subcommands, and any
unrecognised subcommand, are refused. Rule 7 (_gh_main): gh is allowed except for an unrecognised top-level command
(it may be an alias or extension), pr merge and pr checkout, repo delete and sync, alias set and import, extension
install and exec, and the api forms refused by _gh_api_main. Rule 9: a script that main runs (its file operands, see
_run_targets) has its text scanned for git and gh calls, and each call gets the same decision as a command line.
Reviewers get neither rule: their git is the read-only allowlist and their gh is limited to REVIEWER_GH.

Write rules: the main session may write any path that is not code. A path is code when it lies inside
a git work tree, checked as typed and as its realpath (code_root). Protected paths (_protected) are never
writable by the main session: ~/.claude/hooks, ~/.claude/agents, ~/.claude/CLAUDE.md, ~/.claude/settings.json and ~/.claude/settings.local.json,
checked as typed and by realpath, through the Write tools and shell writes alike. A write under an allowed
root (cwd/.claude/plans, ~/.claude/plans, the job tmp dir, /tmp/claude-UID, or the memory dir) is allowed
when it is not protected, as long as the lexical path and the realpath are both under the root and no root
guard path is a symlink. Other code outside those roots is denied for the main session. Reviewer and
reviewer writes stay limited to the temp roots (tmp_only). Delete rules (main session only, rule 5): rm -r/-R
(and long-option prefixes of --recursive) and find -delete or find -exec rm are allowed only when every target
is strictly under a scratch root (the job tmp dir or /tmp/claude-UID), checked lexically and by realpath; a
variable, an unmatched glob, an xargs-supplied target or a relative target after a cd in the same command is
denied. mv of a directory that is a git work tree, or holds .git within 3 levels, is denied unless it is
strictly under scratch.
"""
import fnmatch, json, os, posixpath, re, shlex, subprocess, sys, time

HOME = os.path.expanduser("~")
WRITE_TOOLS = {"Write": "file_path", "Edit": "file_path",
               "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
SHELL_TOOLS = {"Bash", "Monitor", "PowerShell"}  # Monitor runs a free-form shell command too
def hint():
    return ('Main agent is read-only for code: delegate this to a subagent, e.g. '
            'Agent(subagent_type="executor", isolation="worktree", description="<short name> · #<id>", '
            'prompt=<self-contained task + short report format>); '
            'the task must be in_progress with owner equal to "executor". '
            'Main may write any file that is not inside a git repo or worktree (plans, memory, scratch and job tmp dirs). '
            '~/.claude/hooks, settings.json and settings.local.json are never writable by main.')


def _real(path):
    """Canonical comparison form: symlinks/junctions resolved, case folded on Windows."""
    return os.path.normcase(os.path.realpath(path))


def _lexical(path):
    """Typed form: absolute and normalized, symlinks NOT resolved."""
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _under(p, root):
    return p == root or p.startswith(root + os.sep)


def _root_candidates(cwd, tmp_only=False):
    """[(root, guard)]: root is an unresolved directory; the root counts only when no guard
    path is a symlink. The cwd and HOME plans roots are guarded against symlinked .claude,
    .claude/plans and plans; the job tmp and scratchpad roots are guarded by their own path.
    tmp_only drops the plans roots (reviewers may write to temp roots only)."""
    base = cwd or os.getcwd()
    cwd_claude = os.path.join(base, ".claude")
    home_plans = os.path.join(HOME, ".claude", "plans")
    out = [] if tmp_only else [(os.path.join(cwd_claude, "plans"), [cwd_claude, os.path.join(cwd_claude, "plans")]),
                               (home_plans, [home_plans])]
    job = os.environ.get("CLAUDE_JOB_DIR")
    if job:
        job_tmp = os.path.join(job, "tmp")
        out.append((job_tmp, [job_tmp]))
    if hasattr(os, "getuid"):  # POSIX only: harness scratchpad
        scratch = "/tmp/claude-%d" % os.getuid()
        out.append((scratch, [scratch]))
    return out


def code_root(path, cwd):
    """The git work tree (repo root) that path lies in, or None. Checked as typed and as its realpath.
    A work tree is a directory with a .git entry: a .git directory, or a .git file in a linked worktree.
    Walks up from path, or from its nearest existing parent, to the filesystem root."""
    full = os.path.join(cwd or os.getcwd(), path)
    for start in (_lexical(full), _real(full)):
        d = start
        while not os.path.exists(d) and os.path.dirname(d) != d:
            d = os.path.dirname(d)
        while True:
            if os.path.exists(os.path.join(d, ".git")):
                return d
            if os.path.dirname(d) == d:
                break
            d = os.path.dirname(d)
    return None


def code_path(path, cwd):
    """True when path lies inside a git work tree (see code_root)."""
    return code_root(path, cwd) is not None


def _memory_rel(p, base):
    """Parts after <base>/<one segment>/memory/ when p has that layout with a non-empty file part, else None."""
    if not _under(p, base):
        return None
    parts = p[len(base) + 1:].split(os.sep)
    return parts if len(parts) >= 3 and parts[0] and parts[1] == "memory" and parts[2] else None


def _in_memory_dir(typed, real):
    """True for <HOME>/.claude/projects/<one segment>/memory/<something...>. The layout must hold
    for the typed path (lexical root) and for the realpath (resolved root), and the memory dir
    itself must not be a symlink."""
    proj_typed = _lexical(os.path.join(HOME, ".claude", "projects"))
    proj_real = _real(os.path.join(HOME, ".claude", "projects"))
    t_parts = _memory_rel(typed, proj_typed)
    if t_parts is None or _memory_rel(real, proj_real) is None:
        return False
    return not os.path.islink(os.path.join(proj_typed, t_parts[0], "memory"))


def _protected(path):
    """True for a normalized path (typed or real) the main session never writes: anything under ~/.claude/hooks or
    ~/.claude/agents, ~/.claude/CLAUDE.md, ~/.claude/settings.json and settings.local.json. Both the typed and the resolved HOME are compared."""
    for home in {_lexical(HOME), _real(HOME)}:
        for d in ("hooks", "agents"):
            top = os.path.join(home, ".claude", d)
            if _under(path, _lexical(top)) or _under(path, _real(top)):
                return True
        for name in ("CLAUDE.md", "settings.json", "settings.local.json"):
            base = os.path.join(home, ".claude", name)
            if path in (_lexical(base), _real(base)):
                return True
    return False


def _in_allowed_root(typed, real, cwd, tmp_only):
    """True when a write lands under an allowed root: (a) the lexical (normalized, unresolved) target is under
    the lexical root, (b) the realpath of the target is under the realpath of the root, (c) no guard path of
    that root is a symlink. Main also gets the memory dir. tmp_only (reviewers) gets the temp roots only."""
    for root, guard in _root_candidates(cwd, tmp_only):
        if any(os.path.islink(g) for g in guard):
            continue
        if _under(typed, _lexical(root)) and _under(real, _real(root)):
            return True
    return False if tmp_only else _in_memory_dir(typed, real)


def write_denial(path, cwd, tmp_only=False):
    """None when a write to path is allowed, else the reason it is denied. A write under an allowed root is
    always allowed (see _in_allowed_root). Otherwise the main session may write anything that is not code
    (code_root); reviewers (tmp_only) are denied outside the temp roots."""
    if not path or not isinstance(path, str):
        return "no file path"
    full = os.path.join(cwd or os.getcwd(), path)
    typed, real = _lexical(full), _real(full)
    if _protected(typed) or _protected(real):
        return "%s is a protected harness path (hooks, agents, CLAUDE.md, settings.json, settings.local.json)" % full
    if _in_allowed_root(typed, real, cwd, tmp_only):
        return None
    if tmp_only:
        return "reviewer agents may write only temp roots (job tmp dir, /tmp/claude-UID)"
    repo = code_root(path, cwd)
    if repo:
        return "main may not edit code in a git repo/worktree (%s); delegate to an executor" % repo
    return None


def path_allowed(path, cwd, tmp_only=False):
    """True when write_denial allows the write."""
    return write_denial(path, cwd, tmp_only) is None


def _one_line(text):
    """text with CR and LF escaped, so a log entry stays on one line."""
    return str(text).replace("\r", "\\r").replace("\n", "\\n")


def deny(reason, tool, detail):
    try:
        log = os.path.join(HOME, ".claude", "hooks", "main-readonly.log")
        with open(log, "a", encoding="utf-8", errors="replace") as f:
            f.write("%s DENY %s %s || reason=%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), tool,
                                                      _one_line(detail)[:2000], _one_line(reason)))
    except Exception:
        pass
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason}}))
    sys.exit(0)


# ---- read-only shell allowlist (pure; tested in test_main_readonly.py) ----

BANNED_WORDS = {"tee", "xargs", "eval", "exec", "source", "sudo"}
BAD_CHARS = ["\n", "\r"]  # refused everywhere, quotes or not
EXPANSION_CHARS = "$`{"  # refused outside single quotes (see _unquoted_hit)
REDIRECT_OK = re.compile(r"\d?>&1|&>/dev/null|\d?>/dev/null")  # the only redirects allowed (when unquoted)
SIMPLE_CMDS = {"cat", "head", "tail", "wc", "ls", "stat", "readlink", "realpath", "file", "du", "df",
               "ps", "ss", "pgrep", "date", "pwd", "whoami", "which", "jq", "grep", "rg", "sort", "uniq",
               "cut", "tr", "column", "basename", "dirname", "nproc", "free", "uptime", "diff", "cmp", "tree"}
# per-command flags that write files, run programs or follow forever
SIMPLE_BAD_FLAGS = {
    "tail": {"-f", "-F", "--follow", "--retry"},
    "sort": {"-o", "--output", "-T", "--temporary-directory", "--compress-program"},
    "rg": {"--pre", "--pre-glob", "--hostname-bin"},
    "date": {"-s", "--set"},
    "file": {"-C", "--compile"},
    "ss": {"-K", "--kill"},
    "tree": {"-o", "-R"},  # -o writes the listing to a file; -R writes 00Tree.html files
}
GIT_ALWAYS = {"fetch", "log", "status", "rev-parse", "merge-base", "show", "diff", "ls-remote", "cat-file",
              "for-each-ref", "rev-list", "describe", "shortlog", "blame", "ls-files", "ls-tree", "reflog"}
FIND_BAD = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fls"}
CURL_FLAGS = {"-s", "-S", "-sS", "-I", "-L", "-f", "-sL", "-sI", "--silent", "--head", "--location",
              "--fail", "--compressed"}
# Machine-local config (not committed), shared with task-gate.py:
#   {"readonly_scripts": [{"pattern": "<regex>", "flags": ["--json", "--expected"]}],
#    "exempt_env": {"CLAUDE_LOCAL": ["1"], "VAR": ["glob", ...]},
#    "main_allow_commands": ["glob", ...]}
# A script path must be absolute, with no '..' as typed. A single entry must fullmatch both its
# os.path.normpath and its os.path.realpath, and that entry's flags must permit every given flag.
HARNESS_CONFIG = (os.environ.get("CLAUDE_HARNESS_CONFIG")
                  or os.path.join(HOME, ".claude", "hooks", "harness.local.json"))


def _read_config():
    """The parsed HARNESS_CONFIG object, or {} when missing, unreadable or not a JSON object."""
    try:
        with open(HARNESS_CONFIG, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def load_scripts():
    """Return [(compiled_regex, frozenset(flags))] from readonly_scripts. Never raises: a missing,
    unreadable or malformed file yields [], and a bad entry is skipped."""
    entries = _read_config().get("readonly_scripts", [])
    if not isinstance(entries, list):
        return []
    out = []
    for e in entries:
        try:
            pat, flags = e["pattern"], e.get("flags", [])
            if not isinstance(pat, str) or not isinstance(flags, list) or not all(isinstance(x, str) for x in flags):
                continue
            out.append((re.compile(pat), frozenset(flags)))
        except Exception:  # bad regex, non-dict entry, missing pattern
            continue
    return out


SCRIPTS = load_scripts()
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SED_ADDR = r"(?:\d+|\$|/(?:\\.|[^/\\])*/)"
SED_SCRIPT = re.compile(r"^\s*(?:" + SED_ADDR + r"(?:,\s*" + SED_ADDR + r")?)?\s*!?\s*(?:[pPd=q]|s/(?:\\.|[^/\\])*/(?:\\.|[^/\\])*/[gpI0-9]*)\s*$")


def _prefix_flag(arg, full, minlen):
    """True if arg (before '=') is an abbreviation of the long option `full` (git accepts prefixes)."""
    name = arg.split("=", 1)[0]
    return name.startswith("--") and len(name) >= minlen and full.startswith(name)


def _git_branch(args):
    value_flags = {"--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort", "--format"}
    ok_flags = {"-a", "-r", "-v", "-vv", "-l", "-i", "--list", "--all", "--remotes", "--verbose",
                "--show-current", "--color", "--no-color", "--column", "--no-column", "--no-abbrev",
                "--ignore-case", "--abbrev"} | value_flags
    list_mode = any(a in ("-l", "--list") for a in args)
    i = 0
    pos = []
    while i < len(args):
        a = args[i]
        if a == "--":
            pos += args[i + 1:]
            break
        if a.startswith("-"):
            name = a.split("=", 1)[0]
            if name not in ok_flags and not name.startswith("--abbrev"):
                return False, "git branch flag %s not allowed" % a
            if name in value_flags and "=" not in a and i + 1 < len(args) and not args[i + 1].startswith("-"):
                i += 1
        else:
            pos.append(a)
        i += 1
    if pos and not list_mode:
        return False, "git branch with a positional name (would create a branch)"
    return True, ""


MAIN_BRANCHES = ("main", "master")


def _is_main_ref(ref):
    """True when git would resolve ref to main or master: refs/ and then heads/ are stripped first, so heads/main
    and refs/heads/main name the same branch as main."""
    name = ref[len("refs/"):] if ref.startswith("refs/") else ref
    name = name[len("heads/"):] if name.startswith("heads/") else name
    return name in MAIN_BRANCHES


GIT_MAIN_DENY = {"checkout", "switch", "restore", "reset", "merge", "rebase", "cherry-pick", "revert", "am", "apply",
                 "commit", "add", "rm", "mv", "clean", "pull", "checkout-index", "read-tree", "update-index",
                 "update-ref", "filter-branch", "sparse-checkout", "bisect", "submodule"}  # stash is handled apart


def _git_split(args):
    """(subcommand, its arguments, -C directory or None), or (None, reason) when a global option or an argument
    is refused. Only -C <dir>, --no-pager and -P come before the subcommand. ext::, --exec, --upload-pack,
    --output and --ext-diff (prefixes count) are refused for every subcommand."""
    cdir = None
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args) and not args[i + 1].startswith("-"):
            cdir = args[i + 1] if cdir is None else os.path.join(cdir, args[i + 1])
            i += 2
        elif args[i] in ("--no-pager", "-P"):
            i += 1
        else:
            return None, "git global option %s not allowed" % args[i]
    if i >= len(args):
        return None, "git needs a subcommand"
    sub, rest = args[i], args[i + 1:]
    for a in rest:
        if "ext::" in a or a.startswith("--exec") or _prefix_flag(a, "--upload-pack", 4):
            return None, "git argument %s not allowed" % a
        # every subcommand: --output writes a file, --ext-diff runs a program (prefixes count)
        if _prefix_flag(a, "--output", 3) or _prefix_flag(a, "--ext-diff", 5):
            return None, "git %s %s not allowed" % (sub, a)
    return (sub, rest, cdir), ""


def _fetch_refspecs(rest):
    """git fetch: a refspec may not write refs/heads/main or master, and a forced (+) refspec may write only
    refs/remotes/ or refs/tags/. A wildcard destination outside those two is refused too. --update-head-ok (-u)
    and --refmap (prefixes count) can write the current branch or remap refs, so they are refused."""
    for a in rest:
        if _prefix_flag(a, "--update-head-ok", 3) or _prefix_flag(a, "--refmap", 3):
            return False, "git fetch %s is not allowed" % a
        if a.startswith("-") and not a.startswith("--") and "u" in a[1:]:
            return False, "git fetch %s (update-head-ok, -u) is not allowed" % a
    for r in [a for a in rest if not a.startswith("-")][1:]:
        force = r.startswith("+")
        body = r[1:] if force else r
        if ":" not in body:
            continue
        dst = body.split(":", 1)[1]
        if _is_main_ref(dst):
            return False, "git fetch %s would write %s" % (r, dst)
        if "*" in dst and not dst.startswith(("refs/remotes/", "refs/tags/")):
            return False, "git fetch %s has a wildcard destination outside refs/remotes or refs/tags" % r
        if force and not dst.startswith(("refs/remotes/", "refs/tags/")):
            return False, "git fetch %s forces a write to %s" % (r, dst)
    return True, ""


def _git(args):
    """Read-only git: the allowlist for the read-only shell rules (reviewers, and the first pass for main).
    fetch is a read here except for its refspec checks (_fetch_refspecs)."""
    parsed, why = _git_split(args)
    if parsed is None:
        return False, why
    sub, rest, _ = parsed
    if sub in GIT_ALWAYS:
        if sub == "reflog" and any(a in ("expire", "delete") for a in rest):
            return False, "git reflog expire/delete not allowed"
        if sub == "fetch":
            return _fetch_refspecs(rest)
        return True, ""
    if sub == "worktree":
        if rest[:1] == ["list"] and all(a in ("--porcelain", "-v", "--verbose", "-z") for a in rest[1:]):
            return True, ""
        return False, "only git worktree list is allowed"
    if sub == "branch":
        return _git_branch(rest)
    if sub == "stash":
        return (True, "") if rest[:1] == ["list"] else (False, "only git stash list is allowed")
    if sub == "remote":
        return (True, "") if rest in ([], ["-v"]) else (False, "only git remote [-v] is allowed")
    return False, "git %s is not read-only" % sub


def _current_branch(directory):
    """The branch HEAD names in directory, or None when HEAD is detached, the directory is missing or it is not a
    repository. symbolic-ref works on an unborn branch too."""
    if not directory or not os.path.isdir(directory):
        return None
    try:
        r = subprocess.run(["git", "-C", directory, "symbolic-ref", "--short", "-q", "HEAD"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def _short_letters(a):
    return a[1:] if a.startswith("-") and not a.startswith("--") else ""


def _main_worktree(rest):
    """Main may add, remove and prune worktrees and list them. -f and --force (and -B on add) are refused."""
    op, wt = (rest[0], rest[1:]) if rest else ("", [])
    if op == "list":
        return (True, "") if all(a in ("--porcelain", "-v", "--verbose", "-z") for a in wt) else (False, "git worktree list flag not allowed")
    if op == "prune":
        return True, ""
    if op in ("add", "remove"):
        letters = "fB" if op == "add" else "f"
        for a in wt:
            if _prefix_flag(a, "--force", 3) or any(ch in _short_letters(a) for ch in letters):
                return False, "git worktree %s with force (-f, --force%s) is not allowed" % (op, ", -B" if op == "add" else "")
        return True, ""
    return False, "only git worktree add, list, prune and remove are allowed"


def _main_branch(rest, where):
    """Main may list and create branches and delete them with -d. -D, -f, -M, -C and --force are refused. A rename
    (-m) or a delete (-d) may not name main or master, and renaming the current branch needs it to be known and not main."""
    delete = rename = False
    names = []
    for a in rest:
        if a == "--":
            continue
        if a.startswith("--"):
            if _prefix_flag(a, "--force", 3):
                return False, "git branch --force is not allowed"
            if _prefix_flag(a, "--delete", 3):
                delete = True
            elif _prefix_flag(a, "--move", 3):
                rename = True
            continue
        if a.startswith("-") and a != "-":
            if any(ch in "fDMC" for ch in a[1:]):
                return False, "git branch %s (force, -D, -M or -C) is not allowed" % a
            delete = delete or "d" in a[1:]
            rename = rename or "m" in a[1:]
            continue
        names.append(a)
    if delete or rename:
        for n in names:
            if n.rsplit("/", 1)[-1] in MAIN_BRANCHES:
                return False, "git branch -d or -m may not touch %s" % n
        if rename and len(names) < 2:
            current = _current_branch(where)
            if current is None or current in MAIN_BRANCHES:
                return False, "git branch -m of the current branch (%s) may not rename main or master" % (current or "unknown")
    return True, ""


PUSH_DENY_LONG = ("--all", "--mirror", "--delete", "--prune", "--force", "--force-with-lease", "--force-if-includes",
                  "--repo", "--receive-pack")


def _main_push(rest, where):
    """Main's push: never forced, deleting, mirror, all, prune or --repo, and never to main or master. With no
    refspec git pushes the current branch, so that branch must be known and not main or master. Ref names are
    compared after refs/ and heads/ are stripped (_is_main_ref)."""
    pos = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-o", "--push-option"):  # takes a value
            i += 2
            continue
        if a.startswith("--"):
            if any(_prefix_flag(a, full, 3) for full in PUSH_DENY_LONG):
                return False, "git push %s is not allowed (forced, deleting, mirror, all, prune or --repo)" % a
        elif a.startswith("-") and a != "-":
            if any(ch in "fd" for ch in a[1:]):
                return False, "git push %s (force or delete) is not allowed" % a
        else:
            pos.append(a)
        i += 1
    refspecs = pos[1:]
    if not refspecs:
        current = _current_branch(where)
        if current is None or current in MAIN_BRANCHES:
            return False, "git push with no refspec pushes the current branch, which is %s" % (current or "unknown")
        return True, ""
    for r in refspecs:
        if r == "" or r.startswith(("+", ":")):
            return False, "git push refspec %s is forced, deletes or matches branches" % r
        if ":" in r:
            src, dst = r.split(":", 1)
            if dst == "":
                return False, "git push refspec %s has an empty destination" % r
        else:
            src, dst = r, r
            if src in ("HEAD", "@"):
                dst = _current_branch(where)
                if dst is None:
                    return False, "git push HEAD with an unknown branch"
        if "*" in dst:
            return False, "git push refspec %s has a wildcard destination" % r
        if _is_main_ref(dst) or dst in ("HEAD", "@"):
            return False, "git push to %s is not allowed (main and master are never pushed)" % dst
    return True, ""


def _git_main(args, cwd=None):
    """Main's git, decided by a denylist. Reads, fetch (with its refspec checks), worktree add/list/prune/remove
    (no force), branch (no force; no delete or rename of main/master), push (never forced, deleting or to
    main/master), stash list and remote [-v] are allowed. The GIT_MAIN_DENY subcommands and any unrecognised
    subcommand (it may be an alias) are refused. Global option tricks are refused as for every git call."""
    parsed, why = _git_split(args)
    if parsed is None:
        return False, why
    sub, rest, cdir = parsed
    where = os.path.join(cwd or os.getcwd(), cdir) if cdir else (cwd or os.getcwd())
    if sub in GIT_MAIN_DENY:
        return False, "git %s changes files, the index or refs, which main may not run" % sub
    if sub in GIT_ALWAYS:
        return _git(args)
    if sub == "worktree":
        return _main_worktree(rest)
    if sub == "branch":
        return _main_branch(rest, where)
    if sub == "push":
        return _main_push(rest, where)
    if sub == "stash":
        return (True, "") if rest[:1] == ["list"] else (False, "only git stash list is allowed for main")
    if sub == "remote":
        return (True, "") if rest in ([], ["-v"]) else (False, "only git remote [-v] is allowed for main")
    return False, "git %s is not on main's list (an unrecognised subcommand may be an alias)" % sub


def _curl(args):
    urls = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--max-time", "-m"):
            if i + 1 >= len(args) or not re.fullmatch(r"\d+(\.\d+)?", args[i + 1]):
                return False, "curl %s needs a number" % a
            i += 2
            continue
        if re.fullmatch(r"--max-time=\d+(\.\d+)?", a) or a in CURL_FLAGS:
            pass
        elif re.fullmatch(r"-[sSILf]+", a):
            pass
        elif a.startswith("-"):
            return False, "curl flag %s not allowed" % a
        else:
            urls.append(a)
        i += 1
    if len(urls) != 1 or not re.match(r"^https?://", urls[0], re.I):
        return False, "curl needs exactly one http(s) URL"
    return True, ""


def _find(args):
    for a in args:
        if a in FIND_BAD or a.startswith("-fprint"):
            return False, "find %s not allowed" % a
    return True, ""


AWK_TEXT_BAD = ("system", "getline", ">", "|", "@")  # command run, file read, output redirect or pipe, gawk directive
GH_READ = {"pr": {"view", "list", "checks", "diff", "status"}, "run": {"view", "list"},
           "issue": {"view", "list"}, "repo": {"view"}}
GH_API_BAD_LONG = ("--method", "--field", "--raw-field", "--input")  # each makes gh api write or read stdin


def _awk(args):
    """awk for reading only. Options: -F and -v (attached or separate value) only, so -i, -f, -e, -E and
    -l are refused. The program may not contain system, getline, > (also >>), | or @ (gawk directives).
    The remaining operands are input files or var=value assignments."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        a = args[i]
        if a == "--":
            i += 1
            break
        if a[:2] in ("-F", "-v"):
            i += 1 if len(a) > 2 else 2
            continue
        return False, "awk option %s not allowed (only -F and -v)" % a
    if i >= len(args):
        return False, "awk needs a program"
    prog = args[i]
    if any(bad in prog for bad in AWK_TEXT_BAD):
        return False, "awk program uses system, getline, a redirect, a pipe or @"
    return True, ""


def _gh(args):
    """Read-only gh: pr view|list|checks|diff|status, run view|list, issue view|list, repo view, and
    gh api only for GET (no -X/--method, -f/-F/--field/--raw-field, --input). The subcommand must be the first word."""
    if len(args) >= 2 and args[1] in GH_READ.get(args[0], ()):
        return True, ""
    if args[:1] == ["api"]:
        for a in args[1:]:
            if a.startswith("--"):
                name = a.split("=", 1)[0]
                if any(full.startswith(name) for full in GH_API_BAD_LONG):
                    return False, "gh api %s makes a write or reads a body (GET only)" % a
            elif a.startswith("-") and a != "-" and any(ch in "XfF" for ch in a[1:]):
                return False, "gh api %s is not GET only" % a
        return True, ""
    return False, "gh %s is not on the read-only list" % " ".join(args[:2])


# sed -n print ranges only, joined by ';' (e.g. '1,6p;80,100p' or '5p;$p'): nothing else may appear in the script.
SED_PRINT = re.compile(r"^\s*(?:\d+|\$)(?:\s*,\s*(?:\d+|\$))?\s*p(?:\s*;\s*(?:\d+|\$)(?:\s*,\s*(?:\d+|\$))?\s*p)*\s*$")
SED_FLAGS = {"-n", "-E", "-r", "--quiet", "--silent", "--regexp-extended"}


def _sed(args):
    """sed -n only. Every argument is checked: the only options are SED_FLAGS and -e/--expression,
    so -i, -f, -s, --in-place and the like are refused wherever they appear (before or after the
    script). There is exactly one script (the -e value, or else the first operand when there is no
    -e), and it must pass SED_SCRIPT. A second script, including a second -e, is refused."""
    if not args or args[0] != "-n":
        return False, "only sed -n is allowed"
    exprs, operands = [], []
    i = 1
    while i < len(args):
        a = args[i]
        if a in ("-e", "--expression"):
            if i + 1 >= len(args):
                return False, "sed %s needs a script" % a
            exprs.append(args[i + 1])
            i += 2
            continue
        if a in SED_FLAGS:
            pass
        elif a.startswith("-") and a != "-":
            return False, "sed flag %s not allowed (only -n, -E, -r, -e)" % a
        else:
            operands.append(a)
        i += 1
    if len(exprs) > 1:
        return False, "sed: only one script allowed"
    script = exprs[0] if exprs else (operands[0] if operands else None)
    if script is None or not (SED_SCRIPT.match(script) or SED_PRINT.match(script)):
        return False, "sed script not in the simple print/delete/substitute form"
    return True, ""


def _bad_option(cmd, a):
    """True when option argument a of cmd is a banned flag (SIMPLE_BAD_FLAGS) or abbreviates one. GNU getopt
    takes unambiguous long-option prefixes, so a long name is refused when any banned long option
    starts with it (conservative). A single-dash cluster such as -Cz is refused when any letter in
    it is a banned short flag. Operands, '-' and '--' are never refused."""
    if not a.startswith("-") or a in ("-", "--"):
        return False
    banned = SIMPLE_BAD_FLAGS.get(cmd, ())
    if a.startswith("--"):
        name = a.split("=", 1)[0]
        return any(full.startswith(name) for full in banned if full.startswith("--"))
    letters = {full[1] for full in banned if not full.startswith("--")}
    return any(ch in letters for ch in a[1:])


def _simple(cmd, args):
    for a in args:
        if _bad_option(cmd, a):
            return False, "%s %s not allowed" % (cmd, a)
    if cmd == "uniq" and len([a for a in args if not a.startswith("-")]) > 1:
        return False, "uniq with an output file not allowed"
    return True, ""


def _script_check(path, flags):
    """None if path names no configured script; else (allowed, reason). A script is allowed only when:
    (a) path is absolute; (b) no component of path as typed is '..'; and (c) a single configured
    entry fullmatches BOTH os.path.normpath(path) and os.path.realpath(path) AND its flags permit
    every given flag. Requiring one entry to match both paths stops a symlink from making a typed
    name match one entry while the resolved file is governed by another entry's flags."""
    # Patterns are in forward-slash form; on Windows normpath/realpath return backslashes, so fold them.
    norm = _slash(os.path.normpath(path))
    if not any(rx.fullmatch(norm) for rx, _ in SCRIPTS):
        return None
    if not os.path.isabs(path):
        return False, "script path %s must be absolute" % path
    if ".." in _slash(path).split("/"):
        return False, "script path %s contains '..'" % path
    real = _slash(os.path.realpath(path))
    both = [allowed for rx, allowed in SCRIPTS if rx.fullmatch(norm) and rx.fullmatch(real)]
    if not both:
        return False, "script path %s resolves to %s, which no single configured entry matches" % (path, real)
    if any(all(f in allowed for f in flags) for allowed in both):
        return True, ""
    return False, "script flags not allowed"


def _segment(tokens):
    if not tokens:
        return False, "empty pipeline segment"
    if ENV_RE.match(tokens[0]):
        if tokens[0] != "GIT_PAGER=cat":
            return False, "env prefix %s not allowed" % tokens[0]
        tokens = tokens[1:]
        if not tokens:
            return False, "empty pipeline segment"
    cmd, args = tokens[0], tokens[1:]
    if cmd in ("bash", "sh"):
        if not args:
            return False, "%s needs a script path" % cmd
        res = _script_check(args[0], args[1:])
        if res and res[0]:
            return True, ""
        return False, "%s only runs configured read-only scripts" % cmd
    res = _script_check(cmd, args)
    if res is not None:
        return res
    if cmd == "git":
        return _git(args)
    if cmd == "curl":
        return _curl(args)
    if cmd == "find":
        return _find(args)
    if cmd == "sed":
        return _sed(args)
    if cmd == "awk":
        return _awk(args)
    if cmd == "gh":
        return _gh(args)
    if cmd in SIMPLE_CMDS:
        return _simple(cmd, args)
    return False, "command %s is not in the read-only allowlist" % cmd


DQ_LIVE = "$`"  # the only characters that still expand inside double quotes


def _unquoted_hit(cmd, chars):
    """True if a character in chars is live for bash. Outside double and single quotes a listed character
    is refused even when backslash-escaped. Inside double quotes only DQ_LIVE characters count, so '{' and
    the operators are literal there. Inside single quotes nothing counts. Outside quotes a backslash
    escapes the next character, so an escaped quote does not open a quote."""
    state = None  # None (unquoted), "'" (single), or '"' (double)
    i = 0
    while i < len(cmd):
        c = cmd[i]
        nxt = cmd[i + 1] if i + 1 < len(cmd) else ""
        if state == "'":
            if c == "'":
                state = None
        elif state == '"':
            if c in DQ_LIVE and c in chars:
                return True
            if c == "\\":
                if nxt and nxt in DQ_LIVE and nxt in chars:
                    return True
                i += 1  # skip the escaped character
            elif c == '"':
                state = None
        elif c == "\\":
            if nxt and nxt in chars:
                return True
            i += 1  # skip the escaped character
        elif c in chars:
            return True
        elif c in "'\"":
            state = c
        i += 1
    return False


def _live_indices(cmd):
    """Indices of characters bash reads as syntax: not inside single or double quotes, and not
    backslash-escaped outside quotes (an escaped character is an ordinary word character)."""
    out = []
    state = None
    i = 0
    while i < len(cmd):
        c = cmd[i]
        if state == "'":
            if c == "'":
                state = None
        elif state == '"':
            if c == '"':
                state = None
            elif c == "\\":
                i += 1
        elif c == "\\":
            i += 1
        elif c in "'\"":
            state = c
        else:
            out.append(i)
        i += 1
    return out


def _strip_redirects(cmd):
    """(cmd with allowed redirects blanked, "") or (None, reason). A redirect is allowed only when it is
    one of REDIRECT_OK, unquoted, not glued to a preceding < > &, and followed by whitespace, an operator
    or the end (so /dev/nullx is not taken for /dev/null). Any other live < or > is refused. Each allowed
    redirect is replaced by a space so that neighbouring words do not merge."""
    live = set(_live_indices(cmd))
    spans = []
    i = 0
    while i < len(cmd):
        if i in live:
            m = REDIRECT_OK.match(cmd, i)
            if (m and (m.end() == len(cmd) or cmd[m.end()] in " \t|;&")
                    and (i == 0 or cmd[i - 1] not in "<>&")):
                spans.append((i, m.end()))
                i = m.end()
                continue
            if cmd[i] in "<>":
                return None, "redirection not allowed (only 2>/dev/null, >/dev/null, 2>&1, &>/dev/null)"
        i += 1
    out, pos = [], 0
    for a, b in spans:
        out.append(cmd[pos:a])
        out.append(" ")
        pos = b
    out.append(cmd[pos:])
    return "".join(out), ""


def _split_chains(cmd):
    """(parts, "") split at unquoted '&&', '||' and ';' (blank parts dropped), or (None, reason) when an
    unquoted lone '&' (background) is present."""
    live = set(_live_indices(cmd))
    parts, start, i = [], 0, 0
    while i < len(cmd):
        if i in live:
            if cmd[i:i + 2] in ("&&", "||") and i + 1 in live:
                parts.append(cmd[start:i])
                i += 2
                start = i
                continue
            if cmd[i] == ";":
                parts.append(cmd[start:i])
                i += 1
                start = i
                continue
            if cmd[i] == "&":
                return None, "background & not allowed"
        i += 1
    parts.append(cmd[start:])
    return [p.strip() for p in parts if p.strip()], ""


def _pipe_stages(cmd):
    """Split at unquoted, unescaped '|' only (the same quote tracking as _split_chains). A quoted or
    backslash-escaped '|' stays inside its stage as an ordinary argument."""
    live = set(_live_indices(cmd))
    stages, start = [], 0
    for i, c in enumerate(cmd):
        if c == "|" and i in live:
            stages.append(cmd[start:i])
            start = i + 1
    stages.append(cmd[start:])
    return stages


def _pipeline(cmd):
    """Allowlist check for one command or pipeline (no unquoted &&, || or ;). Returns (allowed, reason)."""
    segs = []
    for stage in _pipe_stages(cmd):
        try:
            # comments off: bash treats a mid-word '#' as literal, shlex would drop the rest of the line
            lex = shlex.shlex(stage, posix=True)
            lex.whitespace_split = True
            lex.commenters = ""
            tokens = list(lex)
        except ValueError as e:
            return False, "unparseable command: %s" % e
        if any(t in BANNED_WORDS for t in tokens):
            return False, "forbidden word in command"
        segs.append(tokens)
    for seg in segs:
        ok, why = _segment(seg)
        if not ok:
            return False, why
    return True, ""


def is_readonly_command(cmd, allow_extra=False):
    """Strict allowlist for read-only shell commands. Returns (allowed, reason). Newlines are refused
    everywhere; expansions are refused outside single quotes; allowed redirects are blanked; the command
    is split at unquoted && || ; and every part must pass _pipeline. allow_extra (main session only, never
    reviewers) also lets a refused part pass via _extra_allowed (main_allow_commands or a job-tmp script)."""
    if not isinstance(cmd, str) or not cmd.strip():
        return False, "empty command"
    for bad in BAD_CHARS:
        if bad in cmd:
            return False, "newline or carriage return not allowed"
    if _unquoted_hit(cmd, EXPANSION_CHARS):
        return False, "shell expansion ($, backtick or {) not allowed outside single quotes"
    stripped, why = _strip_redirects(cmd)
    if stripped is None:
        return False, why
    parts, why = _split_chains(stripped)
    if parts is None:
        return False, why
    if not parts:
        return False, "empty command"
    for part in parts:
        ok, why = _pipeline(part)
        if not ok and allow_extra and _extra_allowed(part):
            ok, why = True, ""
        if not ok:
            return False, why
    return True, ""


def load_main_allow_commands():
    """fnmatch globs from main_allow_commands. Never raises: a missing, unreadable or malformed file,
    or a value that is not a list, yields []; non-string and blank entries are skipped."""
    raw = _read_config().get("main_allow_commands", [])
    if not isinstance(raw, list):
        return []
    return [p for p in raw if isinstance(p, str) and p.strip()]


def _pattern_allowed(tokens):
    """True when the words of one simple command, joined by single spaces, fullmatch a main_allow_commands glob."""
    line = " ".join(tokens)
    return any(fnmatch.fnmatchcase(line, p) for p in load_main_allow_commands())


JOB_SHELLS = {"bash", "sh", "py", "python", "python3", "powershell", "powershell.exe", "pwsh"}


def _slash(p):
    """The path with Windows separators folded to '/'."""
    return p.replace("\\", "/")


def _key(p):
    """Normalized comparison key: forward slashes, case-folded on Windows (case-insensitive file system)."""
    k = posixpath.normpath(_slash(p))
    return k.lower() if os.name == "nt" else k


def _real_key(p):
    """_key of the resolved path (symlinks and junctions followed)."""
    return _key(os.path.realpath(p))


def _under_job_dir(p, base):
    """True when the key p is base/<one segment>/tmp/<file...>; base is a key with no trailing slash."""
    if not p.startswith(base + "/"):
        return False
    parts = p[len(base) + 1:].split("/")
    return len(parts) >= 3 and parts[0] != "" and parts[1] == "tmp" and parts[2] != ""


def _under_tree(p, base):
    """True when the key p lies strictly under the directory key base."""
    return p.startswith(base + "/")


def _job_tmp_script(path):
    """True when path (as typed) is an absolute script under <HOME>/.claude/jobs/<one segment>/tmp/ or
    under $CLAUDE_JOB_DIR/tmp/. Both the typed form (normalized, unresolved) and the realpath must
    qualify. Relative paths, '..' components (either separator) and glob characters are refused. Off
    Windows a backslash is refused too: the path is the word bash runs, and bash treats '\\' as an escape."""
    if not (path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:[\\/]", path)):
        return False
    if os.name != "nt" and "\\" in path:
        return False
    if ".." in re.split(r"[\\/]", path) or re.search(r"[*?\[]", path):
        return False
    typed, real = _key(path), _real_key(path)
    jobs = os.path.join(HOME, ".claude", "jobs")
    if _under_job_dir(typed, _key(jobs)) and _under_job_dir(real, _real_key(jobs)):
        return True
    job = os.environ.get("CLAUDE_JOB_DIR")
    if job:
        tmp = os.path.join(job, "tmp")
        if _under_tree(typed, _key(tmp)) and _under_tree(real, _real_key(tmp)):
            return True
    return False


def _words_literal(cmd):
    """Words of cmd as the script path bash will receive, or None when unparseable. Off Windows these are
    posix-shlex words (quotes removed, backslash escapes applied), the same words bash passes on, so the
    '..' and job-tmp checks see what runs. On Windows quotes are stripped and backslashes are kept literal,
    since they are path separators there."""
    posix = os.name != "nt"
    try:
        lex = shlex.shlex(cmd, posix=posix)
        lex.whitespace_split = True
        lex.commenters = ""
        words = list(lex)
    except ValueError:
        return None
    if posix:
        return words
    return [w[1:-1] if len(w) >= 2 and w[0] == w[-1] and w[0] in "'\"" else w for w in words]


def is_job_script_command(cmd):
    """True when cmd is one simple command that runs a script from a Claude job tmp dir:
      powershell | powershell.exe | pwsh  [-NoProfile] [-NonInteractive] [-ExecutionPolicy <word>] -File <path> [args...]
      bash | sh  <path> [args...]
      py  [-2 | -3 | -3.12 | -3-64 ...]  [-I | -u] <path> [args...]
      python | python3  [-I | -u] <path> [args...]
    The name is matched case-insensitively. The path must pass _job_tmp_script. Arguments after the
    path are not checked. The caller has already run the global checks and checked that cmd is one command."""
    words = _words_literal(cmd)
    if not words:
        return False
    name, args = words[0].lower(), words[1:]
    if name not in JOB_SHELLS:
        return False
    if name in ("powershell", "powershell.exe", "pwsh"):
        i = 0
        while i < len(args):
            opt = args[i].lower()
            if opt in ("-noprofile", "-noninteractive"):
                i += 1
            elif opt == "-executionpolicy" and i + 1 < len(args) and not args[i + 1].startswith("-"):
                i += 2
            else:
                break
        if i + 1 >= len(args) or args[i].lower() != "-file":
            return False
        path = args[i + 1]
    elif name in ("python", "python3"):
        i = 0
        while i < len(args) and args[i] in ("-I", "-u"):
            i += 1
        if i >= len(args):
            return False
        path = args[i]
    elif name == "py":
        i = 0
        while i < len(args) and re.match(r"^-[23](\.\d+)?(-(32|64))?$", args[i]):
            i += 1
        while i < len(args) and args[i] in ("-I", "-u"):
            i += 1
        if i >= len(args):
            return False
        path = args[i]
    else:
        if not args:
            return False
        path = args[0]
    return _job_tmp_script(path)


def _extra_allowed(cmd):
    """True when one command part that the built-in allowlist refused is allowed for the main session: it is
    one simple command (no unquoted pipe) that matches main_allow_commands, or runs a job-tmp script
    (is_job_script_command). BANNED_WORDS still refuse it. The caller has run the global checks."""
    if len(_pipe_stages(cmd)) != 1:
        return False
    try:
        lex = shlex.shlex(cmd, posix=True)
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        return False
    if not tokens or any(t in BANNED_WORDS for t in tokens):
        return False
    return _pattern_allowed(tokens) or is_job_script_command(cmd)


def load_exempt_env():
    """{var: [glob, ...]} from exempt_env. Never raises: a missing, unreadable or malformed
    file yields {}, and a malformed entry is skipped."""
    raw = _read_config().get("exempt_env", {})
    if not isinstance(raw, dict):
        return {}
    out = {}
    for var, pats in raw.items():
        if isinstance(var, str) and var and isinstance(pats, list) and all(isinstance(p, str) for p in pats):
            out[var] = pats
    return out


def env_exempt():
    """True when some exempt_env variable is non-empty and matches one of its globs."""
    for var, pats in load_exempt_env().items():
        val = os.environ.get(var, "")
        if val and any(fnmatch.fnmatchcase(val, p) for p in pats):
            return True
    return False


# The subagent type `reviewer` (PR review and failure diagnosis) gets the read-only reviewer rules
# (plus `cd <path> &&`). Every other agent_type, including `executor`, is not a reviewer.
REVIEWER_TYPE = "reviewer"
REVIEWER_READ_ONLY = "The reviewer agent is read-only: report findings, never edit/commit/push."
# A leading `cd <path>` (plain, or followed by `&&`). The path is one bare word or one quoted
# word; quotes, $, backticks, braces and shell operators are excluded so the match stays simple.
# Reviewers only: plain `gh pr view|diff|checks` with bare words and options (no quotes, pipes or redirects).
REVIEWER_GH = re.compile(r"gh pr (?:view|diff|checks)(?: [A-Za-z0-9_./:#@=,-]+)*")
_CD_PREFIX = re.compile(r"""\s*cd\s+('[^']*'|"[^"$`]*"|[^\s;&|<>$`{}'"\\]+)\s*(?:&&(.*))?\Z""", re.S)


def is_reviewer(agent_type):
    """True only when a subagent's agent_type is exactly 'reviewer' (the reviewer also diagnoses failures)."""
    return agent_type == REVIEWER_TYPE


def strip_reviewer_cd(cmd):
    """Reviewers only: drop a leading `cd <path> &&`. Returns the rest of the command, or None for a
    plain `cd <path>`. Anything else (or a newline anywhere) is returned unchanged, so the normal
    read-only check still refuses it. A bare `cd <path> &&` leaves blank text, which is refused."""
    if not isinstance(cmd, str) or any(bad in cmd for bad in BAD_CHARS):
        return cmd
    m = _CD_PREFIX.match(cmd)
    if not m:
        return cmd
    if m.group(2) is None:
        return None
    return m.group(2).strip() or " "


# ---- main-session shell policy ----
# A command the read-only allowlist accepts passes unchanged. Any other command is allowed unless a rule
# denies it: 1 build/test runner; 2 a file-mutating command or redirect whose target is a code path
# (sed -i and perl -i included); 3 inline code that can write while the cwd or an argument is a code path;
# 4 sed outside the read-only print/delete/substitute form (sed -n, no -i). `cd X` changes the cwd used
# to resolve relative targets for the rest of the command. Reviewers never reach this code.

MAX_NEST = 4
SHELL_EXT = (".exe", ".cmd", ".bat", ".ps1")
OPS = ("&>>", "&>", "&&", "||", "<<<", "<<-", "<<", ">>", ">|", ">&", "<&", ";", "|", "&", "<", ">", "(", ")", "\n")
OPCH = set("&|;<>()\n")
WRITE_REDIRS = ("&>>", "&>", ">>", ">|", ">")
PREFIX_WORDS = {"do", "then", "else", "elif", "if", "while", "until", "!", "{"}  # reserved words, skipped first
UNSAFE_WORD = re.compile(r"[$`\\]")  # a variable, substitution or backslash: a command name that cannot be checked
BRACE = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")  # a brace expansion ({a,b} or {1..3}) in a word
def _braced(word):
    """True when word holds a brace expansion, which the policy cannot resolve."""
    return bool(BRACE.search(word))


def _option_brace(word):
    """True when word is a brace expansion with an option alternative ({-delete,-print}, {-fprint,F}): find reads
    those as flags, not as start paths, as the read-only allowlist tests document."""
    m = re.fullmatch(r"([^{}]*)\{([^{}]*)\}([^{}]*)", word)
    return bool(m) and any(alt.startswith("-") for alt in m.group(2).split(","))


SUDO_ARG = {"-u", "-g", "-C", "-D", "-p", "-r", "-t", "-T", "-U", "--user", "--group", "--chdir", "--prompt",
            "--role", "--type", "--command-timeout", "--other-user", "--close-from"}  # sudo options with a value
XARGS_ARG = {"-I", "-n", "-P", "-L", "-d", "-a", "-s", "-E", "--max-args", "--max-procs", "--max-lines",
             "--delimiter", "--arg-file", "--process-slot-var"}  # xargs options with a value
# Wrappers run the command after their options: name -> (options with a value, operands before the command).
# _after_wrapper skips them; env -S, flock -c and watch run the script their options name (see _strip_prefix).
WRAPPERS = {
    "env": ({"-u", "--unset", "-C", "--chdir"}, 0),
    "nice": ({"-n", "--adjustment"}, 0),
    "timeout": ({"-s", "--signal", "-k", "--kill-after"}, 1),  # then the DURATION operand
    "sudo": (SUDO_ARG, 0),
    "xargs": (XARGS_ARG, 0),
    "nohup": (set(), 0), "command": (set(), 0), "builtin": (set(), 0), "busybox": (set(), 0),
    "exec": ({"-a"}, 0), "setsid": (set(), 0), "unbuffer": (set(), 0),
    "time": ({"-f", "--format", "-o", "--output"}, 0),
    "stdbuf": ({"-i", "-o", "-e", "--input", "--output", "--error"}, 0),
    "flock": ({"-w", "--timeout", "-E", "--conflict-exit-code"}, 1),  # then the FILE operand
    "ionice": ({"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"}, 0),
    "taskset": (set(), 1),  # then the MASK operand
    "chrt": ({"-T", "--sched-runtime", "-P", "--sched-period", "-D", "--sched-deadline"}, 1),  # then PRIORITY
    "watch": ({"-n", "--interval"}, 0),
}
FIND_EXEC = ("-exec", "-execdir", "-ok", "-okdir")
BUILD_NAMES = {"make", "gmake", "mingw32-make", "nmake", "msbuild", "ctest"}
PY_NAMES = {"python", "python3", "py"}
PY_VER = re.compile(r"^python\d+(\.\d+)*$")
INLINE_NAMES = {"node", "perl", "ruby", "php"}
SH_SHELLS = {"bash", "sh", "zsh"}
PS_SHELLS = {"pwsh", "powershell"}
MUT_LAST = {"cp", "install", "ln"}                         # the written entry is the last operand
MUT_ALL = {"mv", "rm", "touch", "mkdir", "rmdir", "tee"}   # every operand is written or removed
INLINE_FLAGS = {"-c", "-e", "-E", "--eval", "-r"}
PS_NAMED = {"-path", "-filepath", "-literalpath", "-destination", "-name"}
PS_MUT = {"set-content", "add-content", "out-file", "copy-item", "move-item", "remove-item", "new-item",
          "sc", "ac", "ni", "ri", "mi", "cpi", "del", "erase"}
PS_COPYLIKE = {"copy-item", "move-item", "cpi", "mi"}
PS_WRITE = re.compile(r"Set-Content|Add-Content|Out-File|Copy-Item|Move-Item|Remove-Item|New-Item"
                      r"|\b(sc|ac|ni|ri|mi|cpi|del|erase)\b|>", re.I)
WRITE_HINT = re.compile(r"open\s*\(|write|unlink|remove|rmtree|rename|replace\s*\(|mkdir|makedirs|copy|move|"
                        r"touch|system|popen|spawn|exec|subprocess|shutil|truncate|chmod|\b(rm|mv|cp|sed|git|tee)\b|>",
                        re.I)


def _native(p):
    """Git Bash drive form (/c/x) as C:/x on Windows; other paths unchanged."""
    m = re.match(r"^/([A-Za-z])(?:/|$)", p)
    if m and os.name == "nt":
        return m.group(1).upper() + ":" + p[2:] if p[2:] else m.group(1).upper() + ":/"
    return p


def _resolve(p, base):
    """Normalized absolute form of word p relative to base (~ and known $VARs expanded)."""
    p = _native(os.path.expandvars(os.path.expanduser(p)))
    return os.path.normpath(os.path.join(base, p))


def _code_hit(p, base):
    """What a write to word p (relative to base) would land in, or None: "git work tree <root>" for a path inside
    a work tree, "protected path <path>" for a protected harness path. An empty word is not a path."""
    if not p:
        return None
    full = _resolve(p, base)
    if _protected(_lexical(full)) or _protected(_real(full)):
        return "protected path " + full
    repo = code_root(full, base)
    return "git work tree " + repo if repo else None


def _arg_hit(args, base):
    """First code path among the cwd, the arguments and the path-like pieces of each argument, or None."""
    hit = code_root(base, base)
    if hit:
        return "git work tree " + hit
    for a in args:
        for piece in [a] + [q for q in re.split(r"[\s'\"(),;=|]+", a) if re.search(r"[\\/]", q)]:
            hit = _code_hit(piece, base)
            if hit:
                return hit
    return None


def _operands(args):
    return [a for a in args if a and a != "--" and not a.startswith("-")]


def _cmd_name(word):
    """Lowercase command name: directory and Windows executable extension removed."""
    base = _slash(word).rsplit("/", 1)[-1].lower()
    for ext in SHELL_EXT:
        if base.endswith(ext):
            return base[:-len(ext)]
    return base


def _takes_value(tok, values):
    """True when option tok takes its argument as the next word: an exact value option, a unique long-option prefix of
    one (getopt abbreviation), or a short cluster whose first value letter ends the word (-iu NAME). --opt=value and
    -oVALUE carry their argument in the same word."""
    if tok in values:
        return True
    if tok.startswith("--"):
        return "=" not in tok and len([v for v in values if v.startswith(tok)]) == 1
    for k in range(1, len(tok)):
        if "-" + tok[k] in values:
            return k == len(tok) - 1
    return False


def _after_wrapper(name, words):
    """Index in words (words[0] is the wrapper) of the first word after the wrapper's options and leading operands:
    an option that takes a value consumes the next word, env's VAR=value pairs are skipped, and the operands
    (timeout's DURATION, taskset's MASK, ...) are skipped too. A -- ends the options."""
    values, operands = WRAPPERS[name]
    i, n = 1, len(words)
    while i < n:
        w = words[i]
        if name == "env" and ENV_RE.match(w):
            i += 1
        elif w == "--":
            i += 1
            break
        elif w.startswith("-") and len(w) > 1:
            i += 2 if _takes_value(w, values) else 1
        else:
            break
    return i + operands


def _split_words(text):
    """The words env -S makes of its string (shell-style splitting; no shell runs). A string that does not split
    becomes one word holding a backtick, which the command-name rule denies."""
    try:
        return shlex.split(text)
    except ValueError:
        return ["`unparsable`"]


def _env_split(words, i):
    """env -S STRING (also -SSTRING, -iS STRING, --split-string=STRING): the words that replace words[i:], or None
    when env is not given a split string."""
    j, n = i + 1, len(words)
    while j < n and words[j] != "--":
        w = words[j]
        if ENV_RE.match(w):
            j += 1
            continue
        if not (w.startswith("-") and len(w) > 1):
            break
        if w.startswith("--"):
            if w == "--split-string" and j + 1 < n:
                return _split_words(words[j + 1]) + words[j + 2:]
            if w.startswith("--split-string="):
                return _split_words(w.split("=", 1)[1]) + words[j + 1:]
        else:
            for k in range(1, len(w)):
                if w[k] == "S":
                    if w[k + 1:]:
                        return _split_words(w[k + 1:]) + words[j + 1:]
                    return _split_words(words[j + 1]) + words[j + 2:] if j + 1 < n else []
                if "-" + w[k] in WRAPPERS["env"][0]:
                    break
        j += 2 if _takes_value(w, WRAPPERS["env"][0]) else 1
    return None


def _c_script(words, j):
    """The script a flock option word at words[j] gives with -c (-c STRING, -cSTRING or -xc STRING in a cluster,
    --command=STRING, --command STRING), or None when the word is not one of those."""
    w = words[j]
    if w.startswith("--command="):
        return w.split("=", 1)[1]
    if w == "--command" or (w.startswith("-") and not w.startswith("--") and "c" in w[1:]):
        return words[j + 1] if j + 1 < len(words) else ""
    return None


def _flock_split(words, i):
    """flock [options] FILE COMMAND, or flock [options] FILE -c STRING (-c may also come before FILE): the words that
    replace words[i:], sh -c STRING for -c."""
    values = WRAPPERS["flock"][0]
    j, n = i + 1, len(words)
    while j < n and words[j].startswith("-") and len(words[j]) > 1 and words[j] != "--":
        s = _c_script(words, j)
        if s is not None:
            return ["sh", "-c", s]
        j += 2 if _takes_value(words[j], values) else 1
    if j < n and words[j] == "--":
        j += 1
    j += 1  # the FILE operand
    s = _c_script(words, j) if j < n else None
    if s is not None:
        return ["sh", "-c", s]
    return words[j:]


def _watch_split(words, i):
    """watch runs its command with sh -c, so the words after its options are one script."""
    k = i + _after_wrapper("watch", words[i:])
    return ["sh", "-c", " ".join(words[k:])] if k < len(words) else []


def _strip_prefix(words, wrappers=None):
    """Words after leading VAR=value assignments, reserved words and wrappers (do, then, env, timeout, command, ...).
    A wrapper that runs a script its options name (env -S, flock -c, watch) is replaced by the words it runs. The
    names of the wrappers passed through are appended to wrappers when that is a list."""
    words = list(words)
    i = 0
    while i < len(words):
        name = _cmd_name(words[i])
        if ENV_RE.match(words[i]) or words[i] in PREFIX_WORDS:
            i += 1
        elif name in WRAPPERS:
            if wrappers is not None:
                wrappers.append(name)
            splitter = {"env": _env_split, "flock": _flock_split, "watch": _watch_split}.get(name)
            repl = splitter(words, i) if splitter else None
            if repl is not None:
                words = words[:i] + repl
            else:
                i += _after_wrapper(name, words[i:])
        else:
            break
    return words[i:]


def _mutating(name, args):
    """True when the command name with args writes or removes files (the by-name mutators of rules 2 and 4)."""
    if name in MUT_LAST or name in MUT_ALL or name == "dd" or name in PS_MUT:
        return True
    if name == "sed":
        return any(a == "--in-place" or a.startswith("--in-place=")
                   or (a.startswith("-") and not a.startswith("--") and "i" in a[1:]) for a in args)
    if name == "perl":
        return any(re.match(r"^-[A-Za-z]*i", a) for a in args)
    return name == "patch" and "--dry-run" not in args  # patch edits the files its diff names, from the cwd


def _lex(cmd):
    """Tokens of cmd with bash quoting: ("w", word), ("rw", op, target) for a redirect target, ("hd", delim) for
    a heredoc delimiter, ("op", op) for a separator or redirect operator, ("body", text) for a heredoc body.
    Raises ValueError on an unterminated quote."""
    toks, cur = [], None
    pend = None      # redirect operator waiting for its target word
    hd_next = False  # the next word is a heredoc delimiter
    hds = []         # delimiters opened on the current line
    i, n = 0, len(cmd)

    def add_word(text):
        nonlocal pend, hd_next
        if hd_next:
            hd_next = False
            hds.append(text)
            toks.append(("hd", text))
        elif pend is not None:
            toks.append(("rw", pend, text))
            pend = None
        else:
            toks.append(("w", text))

    while i < n:
        c = cmd[i]
        if c in " \t":
            if cur is not None:
                add_word(cur)
                cur = None
            i += 1
        elif c == "'":
            j = cmd.find("'", i + 1)
            if j < 0:
                raise ValueError("unterminated single quote")
            cur = (cur or "") + cmd[i + 1:j]
            i = j + 1
        elif c == '"':
            j, s = i + 1, []
            while j < n and cmd[j] != '"':
                if cmd[j] == "\\" and j + 1 < n and cmd[j + 1] in '"\\$`\n':
                    s.append(cmd[j + 1])
                    j += 2
                else:
                    s.append(cmd[j])
                    j += 1
            if j >= n:
                raise ValueError("unterminated double quote")
            cur = (cur or "") + "".join(s)
            i = j + 1
        elif c == "\\" and i + 1 < n and (cmd[i + 1].isalnum() or cmd[i + 1] in "._-:~"):
            # A Windows path separator (C:\Users\x), not an escape: keep the backslash.
            cur = (cur or "") + c
            i += 1
        elif c == "\\" and i + 1 < n:
            cur = (cur or "") + cmd[i + 1]
            i += 2
        elif c in OPCH:
            op = next(o for o in OPS if cmd.startswith(o, i))
            if cur is not None:
                if op[0] in "<>" and cur.isdigit():
                    cur = None  # a file descriptor number, as in 2>
                else:
                    add_word(cur)
                    cur = None
            i += len(op)
            toks.append(("op", op))
            if op[0] in "<>" or op in ("&>", "&>>"):  # &> and &>> redirect stdout and stderr
                pend = op
                hd_next = op in ("<<", "<<-")
            else:
                pend, hd_next = None, False
                if op == "\n" and hds:
                    for delim in hds:
                        lines = []
                        while i < n:
                            j = cmd.find("\n", i)
                            j = n if j < 0 else j
                            line = cmd[i:j]
                            i = j + 1
                            if line.lstrip("\t") == delim:
                                break
                            lines.append(line)
                        toks.append(("body", "\n".join(lines)))
                    hds.clear()
        else:
            cur = (cur or "") + c
            i += 1
    if cur is not None:
        add_word(cur)
    return toks


def _commands(toks):
    """Simple commands in order: dicts with words, redirs [(op, target)] and heredoc (its body text or None)."""
    out, cur, hd_cmd = [], None, None
    for t in toks:
        kind = t[0]
        if kind == "op":
            if t[1][0] not in "<>" and t[1] not in ("&>", "&>>"):
                cur = None  # a separator starts a new simple command
            continue
        if kind == "body":
            if hd_cmd is not None:
                hd_cmd["heredoc"] = t[1]
            hd_cmd = None
            continue
        if cur is None:
            cur = {"words": [], "redirs": [], "heredoc": None}
            out.append(cur)
        if kind == "w":
            cur["words"].append(t[1])
        elif kind == "rw":
            cur["redirs"].append((t[1], t[2]))
        elif kind == "hd":
            hd_cmd = cur
    return out


def _subst(cmd):
    """Text inside backticks, $( ), <( ) and >( ): commands the shell runs as well."""
    out = re.findall(r"`([^`]*)`", cmd)
    for opener in ("$(", "<(", ">("):
        i = 0
        while True:
            j = cmd.find(opener, i)
            if j < 0:
                break
            depth, k = 0, j + len(opener) - 1
            while k < len(cmd):
                if cmd[k] == "(":
                    depth += 1
                elif cmd[k] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                k += 1
            out.append(cmd[j + len(opener):k])
            i = j + len(opener)
    return out


def _why2(shown, path, repo):
    return ("rule 2 (code-path mutation): %s would write %s, inside %s" % (shown, path, repo))


def _is_build_test(name, args):
    sub = next((a for a in args if not a.startswith("-")), "")
    if name in BUILD_NAMES:
        return True
    if name == "cmake":
        return "--build" in args
    if name.startswith("bazel"):
        return sub in ("build", "test", "run", "coverage")
    if name in ("pytest", "py.test"):
        return True
    if name in ("npm", "pnpm", "yarn"):
        return sub in ("test", "build", "run")
    if name in ("cargo", "go"):
        return sub in ("build", "test")
    if name in PY_NAMES or PY_VER.match(name):
        return "-m" in args and args[args.index("-m") + 1:args.index("-m") + 2] == ["pytest"]
    return False


def _sed_denial(args, cwd, shown):
    inplace = [a for a in args if a == "--in-place" or a.startswith("--in-place=")
               or (a.startswith("-") and not a.startswith("--") and "i" in a[1:])]
    if inplace:
        ops = _operands(args)
        script_given = any(a in ("--expression", "--file") or a.startswith(("--expression=", "--file="))
                           or (a.startswith("-") and not a.startswith("--") and re.search(r"[ef]", a[1:]))
                           for a in args)
        if not script_given:
            ops = ops[1:]  # the first operand is the script; the rest are the files it edits
        for t in ops:
            hit = _code_hit(t, cwd)
            if hit:
                return _why2(shown, t, hit)
        return None
    if _sed(args)[0]:
        return None
    return "rule 4 (sed): %s is not a read-only sed -n print/delete/substitute form" % shown


def _ps_targets(name, args):
    """Paths a PowerShell write cmdlet names: its -Path/-FilePath/... values, else its first positional
    (every positional for Copy-Item and Move-Item)."""
    named, pos, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a.startswith("-") and len(a) > 1:
            if a.lower() in PS_NAMED and i + 1 < len(args):
                named.append(args[i + 1])
                i += 2
                continue
            i += 1
            continue
        pos.append(a)
        i += 1
    if name in PS_COPYLIKE:
        return named + pos
    return named or pos[:1]


def _git_denial(args, cwd, shown):
    """Main's git: the denylist in _git_main (reads, fetch, worktree add/remove/prune, branch, push and more are
    allowed; checkout, commit, forced or main-targeted pushes and unrecognised subcommands are denied)."""
    ok, why = _git_main(args, cwd)
    if ok:
        return None
    return "rule 6 (git): %s (%s)" % (why, shown)


GH_MAIN_TOP = {"pr", "issue", "run", "repo", "release", "workflow", "gist", "api", "search", "status", "label",
               "browse", "alias", "extension", "cache", "project", "ruleset", "variable", "help", "version"}
GH_MAIN_DENY_WORDS = {"pr": {"merge", "checkout", "co"}, "repo": {"delete", "sync"}, "alias": {"set", "import"},
                      "extension": {"install", "exec"}}


GH_API_SHORT_VALUE = {"F": "--field", "f": "--raw-field", "H": "--header", "X": "--method", "q": "--jq",
                      "t": "--template", "p": "--preview"}  # pflag short flags that take a value
GH_API_LONG_VALUE = {"--method", "--field", "--raw-field", "--input", "--header", "--jq", "--template", "--preview",
                     "--hostname", "--cache"}
GH_API_LONG_BOOL = {"--include", "--paginate", "--slurp", "--silent", "--verbose"}


def _gh_api_parse(args):
    """Parse the argv after `gh api` like pflag: (positionals, options), options a list of (long name, value or
    None). A value flag takes the rest of a short token (a leading = is stripped) or else the next token. -i is
    --include. Returns None for any option it does not know (the caller denies)."""
    pos, opts = [], []
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            pos += args[i:]
            break
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if name in GH_API_LONG_VALUE:
                if not eq:
                    if i >= len(args):
                        return None
                    val = args[i]
                    i += 1
                opts.append((name, val))
            elif name in GH_API_LONG_BOOL and not eq:
                opts.append((name, None))
            else:
                return None
        elif a.startswith("-") and a != "-":
            j = 1
            while j < len(a):
                ch = a[j]
                if ch in GH_API_SHORT_VALUE:
                    rest = a[j + 1:]
                    if rest.startswith("="):
                        val = rest[1:]
                    elif rest:
                        val = rest
                    else:
                        if i >= len(args):
                            return None
                        val = args[i]
                        i += 1
                    opts.append((GH_API_SHORT_VALUE[ch], val))
                    break
                if ch == "i":
                    opts.append(("--include", None))
                    j += 1
                    continue
                return None
        else:
            pos.append(a)
    return pos, opts


def _gh_graphql_main(opts):
    """gh api graphql for main: an inline query= field only, no body file (--input, or @file in -F), GET or POST,
    and a query that is not a mutation (no `mutation` word, no leading $, no backtick, no $( )."""
    if any(n == "--input" for n, _ in opts):
        return False, "gh api graphql --input (a body file) is not allowed for main"
    queries = []
    for n, v in opts:
        if n in ("--field", "--raw-field"):
            key, _, part = v.partition("=")
            if n == "--field" and part.startswith("@"):
                return False, "gh api graphql reads a file (-F @file) and is not allowed for main"
            if key == "query" and "=" in v:
                queries.append(part)
        elif n == "--method" and v.upper() not in ("GET", "POST"):
            return False, "gh api graphql %s is not allowed for main (GET or POST only)" % v
    if not queries:
        return False, "gh api graphql needs an inline query= field"
    for q in queries:
        if "mutation" in q.lower() or q.lstrip().startswith("$") or "`" in q or "$(" in q:
            return False, "gh api graphql query is a mutation or dynamic, not allowed for main"
    return True, ""


def _gh_api_main(args):
    """gh api is read-only for main: GET and HEAD, and graphql only as an inline query (_gh_graphql_main). Any
    option the parser does not know is refused, and so is a method-override header. Fields or --input with no
    explicit method make gh POST, so they are refused too."""
    if any("mergepullrequest" in a.lower() for a in args):
        return False, "gh api graphql mergePullRequest is not allowed"
    parsed = _gh_api_parse(args[1:])
    if parsed is None:
        return False, "gh api option not recognised (main's gh api is read-only)"
    pos, opts = parsed
    if len(pos) != 1:
        return False, "gh api needs exactly one endpoint"
    for n, v in opts:
        if n == "--header" and "method-override" in (v or "").lower():
            return False, "gh api method-override header is not allowed"
    if pos[0].lstrip("/") == "graphql":
        return _gh_graphql_main(opts)
    methods = [(v or "") for n, v in opts if n == "--method"]
    for m in methods:
        if m.upper() not in ("GET", "HEAD"):
            return False, "gh api %s is not allowed for main (GET and HEAD only)" % m
    body = any(n in ("--field", "--raw-field", "--input") for n, _ in opts)
    if body and not methods:
        return False, "gh api with fields or --input sends a POST, which main may not run"
    return True, ""


def _gh_main(args):
    """Main's gh, decided by a denylist: unrecognised top-level commands (they may be aliases or extensions) are
    refused, and so are the api forms in _gh_api_main. Any later word that is a GH_MAIN_DENY_WORDS entry for the
    top command is refused wherever it sits, so flag values cannot push the subcommand out of the check."""
    if args in (["--version"], ["--help"], ["-h"]):
        return True, ""
    if not args:
        return False, "gh needs a command"
    top = args[0]
    if top.startswith("-"):
        return False, "gh %s: the command must come first (no global flags for main)" % top
    if top not in GH_MAIN_TOP:
        return False, "gh %s is not a known main-session command (it may be an alias or extension)" % top
    if top == "api":
        return _gh_api_main(args)
    deny_words = GH_MAIN_DENY_WORDS.get(top, set())
    for a in args[1:]:
        if not a.startswith("-") and a in deny_words:
            return False, "gh %s %s is not allowed for main" % (top, a)
    return True, ""


def _gh_denial(args, shown):
    """Main's gh: the denylist in _gh_main."""
    ok, why = _gh_main(args)
    if ok:
        return None
    return "rule 7 (gh): %s (%s)" % (why, shown)


GITGH_CALL = re.compile(r"""(?:^|["'`(\[;&|]|\b(?:then|do|exec|sudo|env|xargs)\s)\s*(?:[\w./-]*/)?(git|gh)\b([^\n;&|`]*)""",
                        re.M)


def _gitgh_text_denial(text, cwd=None):
    """A script's git/gh calls, found where a command can start, get the same main-session decision as a command
    line (_git_main, _gh_main), judged in the cwd the script runs in."""
    for m in GITGH_CALL.finditer(text):
        toks = [t for t in re.split(r"[\s\"',\[\]()]+", m.group(2)) if t]
        if not toks:
            continue
        ok, why = _git_main(toks, cwd) if m.group(1) == "git" else _gh_main(toks)
        if not ok:
            return "rule 9 (script): %s %s. A script run by main may not run it (%s)" % (m.group(1), " ".join(toks), why)
    return None


PROGRAM_FLAGS = ("--pre", "--compress-program")  # rg --pre PROG and sort --compress-program PROG execute PROG


def _run_targets(name, words, args):
    """The file operands a command may run, whose text main scans for git/gh calls: words[0] when it is a path
    (./x.sh, /abs/x.sh), and every non-option operand unless the command is a pure reader (SIMPLE_CMDS: cat, diff,
    grep, cmp, tree, ...) that runs nothing. Interpreters and other runners (bash -x x.sh, python3 -I x.py, node a.js,
    bun x.ts) keep their operands in scope: their option words can hide which operand is the script. A program
    named by rg --pre or sort --compress-program (also as --flag=PROG or an unambiguous prefix) is a target too."""
    targets = [words[0]] if "/" in words[0] or "\\" in words[0] else []
    if name not in SIMPLE_CMDS:
        targets += [a for a in args if a and not a.startswith("-")]
    for i, a in enumerate(args):
        name_part, eq, value = a.partition("=")
        if any(_prefix_flag(name_part, full, 5) for full in PROGRAM_FLAGS):
            if eq:
                targets.append(value)
            elif i + 1 < len(args):
                targets.append(args[i + 1])
    return targets


def _gitgh_in_run(name, words, args, body, cwd):
    """Scans inline code, heredoc bodies and small script files that main runs for git/gh calls."""
    texts = [t for t in (body, _flag_arg(args, INLINE_FLAGS)) if t]
    for t in _run_targets(name, words, args):
        p = _resolve(t, cwd)
        if os.path.isfile(p) and os.path.getsize(p) <= 262144:
            with open(p, "rb") as fh:
                texts.append(fh.read().decode("utf-8", "replace"))
    for text in texts:
        why = _gitgh_text_denial(text, cwd)
        if why:
            return why
    return None


RECURSIVE_LONG = "--recursive"


def _recursive(args):
    """True when rm's args select recursion: -r or -R in a short cluster, or a long-option prefix of --recursive."""
    for a in args:
        if a == "--":
            break
        if a.startswith("--"):
            if len(a) >= 3 and RECURSIVE_LONG.startswith(a):
                return True
        elif a.startswith("-") and len(a) > 1 and ("r" in a[1:] or "R" in a[1:]):
            return True
    return False


def _absolute(p):
    return os.path.isabs(os.path.expanduser(p))


def _scratch_roots():
    """The scratch roots: the Claude job tmp dir (CLAUDE_JOB_DIR/tmp) and /tmp/claude-UID, when known."""
    roots = []
    job = os.environ.get("CLAUDE_JOB_DIR")
    if job:
        roots.append(os.path.join(job, "tmp"))
    if hasattr(os, "getuid"):  # POSIX only
        roots.append("/tmp/claude-%d" % os.getuid())
    return roots


def _scratch_target(full):
    """True when the absolute path full lies strictly under a scratch root (never the root itself), both as typed
    and by realpath."""
    typed, real = _lexical(full), _real(full)
    for root in _scratch_roots():
        r_typed, r_real = _lexical(root), _real(root)
        if typed.startswith(r_typed + os.sep) and real.startswith(r_real + os.sep):
            return True
    return False


def _scratch_ok(raw, cwd, moved):
    """True when target word raw can be checked and lies strictly under scratch: no variable or substitution, no
    relative path after a cd in the same command, and the resolved path passes _scratch_target."""
    if "$" in raw or "`" in raw or (moved and not _absolute(raw)):
        return False
    return _scratch_target(_resolve(raw, cwd))


def _rm_denial(args, cwd, shown, fed, moved):
    """rule 5: rm -r/-R removes whole trees, so every target must be strictly under a scratch root. A variable, a glob
    whose directory is not under scratch, an xargs-supplied target or a relative target after a cd cannot be checked
    and is denied. Non-recursive rm is left to rule 2."""
    if not _recursive(args):
        return None
    if fed:
        return "rule 5 (delete): %s takes its targets from xargs, which cannot be checked against scratch" % shown
    for t in _operands(args):
        glob = re.search(r"[*?\[]", t)
        if glob:  # the directory the glob works in must be under scratch; its matches then are too
            base_part = t[:glob.start()]
            base_part = base_part[:base_part.rfind("/") + 1] or "."
            ok = _scratch_ok(base_part, cwd, moved) and "$" not in t and "`" not in t
        else:
            ok = _scratch_ok(t, cwd, moved)
        if not ok:
            return ("rule 5 (delete): %s removes %s, which is not a path strictly under a scratch dir "
                    "(job tmp or /tmp/claude-UID)" % (shown, t))
    return None


def _has_git_within(top, levels, cap=5000):
    """True when top, or a directory up to levels below it, holds a .git entry; False otherwise; None when the walk
    reaches cap entries (the caller denies). Symlinked directories are not followed."""
    stack, seen = [(top, 0)], 0
    while stack:
        d, depth = stack.pop()
        if os.path.exists(os.path.join(d, ".git")):
            return True
        if depth >= levels:
            continue
        try:
            with os.scandir(d) as it:
                children = [e.path for e in it if e.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for child in children:
            seen += 1
            if seen > cap:
                return None
            stack.append((child, depth + 1))
    return False


def _mv_split(args):
    """(sources, target) of mv's args. -t DIR, -tDIR and --target-directory (DIR, =DIR or an unambiguous prefix) name
    the target, so every operand is a source; otherwise the last operand is the target."""
    target, ops, i = None, [], 0
    while i < len(args):
        a = args[i]
        if a == "--":
            ops.extend(args[i + 1:])
            break
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if len(name) >= 3 and "--target-directory".startswith(name):
                if eq:
                    target = val
                else:
                    target = args[i + 1] if i + 1 < len(args) else ""
                    i += 1
        elif a.startswith("-") and len(a) > 1:
            for k in range(1, len(a)):
                if a[k] == "t":
                    if k + 1 < len(a):
                        target = a[k + 1:]
                    else:
                        target = args[i + 1] if i + 1 < len(args) else ""
                        i += 1
                    break
        elif a:
            ops.append(a)
        i += 1
    if target is not None:
        return ops, target
    return ops[:-1], (ops[-1] if ops else None)


def _mv_denial(args, cwd, shown):
    """rule 5: mv of a directory that is a git work tree, or holds a .git within 3 levels, or of a .git entry, would
    move a repo: denied unless the source is strictly under a scratch root. A walk that hits its cap is denied too."""
    sources, _ = _mv_split(args)
    for s in sources:
        if "$" in s or "`" in s:
            return "rule 5 (delete): %s moves %s, which cannot be checked (variable or substitution)" % (shown, s)
        full = _resolve(s, cwd)
        if _scratch_target(full):
            continue
        if ".git" in full.split(os.sep):
            return "rule 5 (delete): %s would move %s, a .git entry, outside scratch" % (shown, s)
        if not os.path.isdir(full):
            continue
        found = _has_git_within(full, 3)
        if found is None or found:
            return ("rule 5 (delete): %s would move %s, a git work tree or a tree holding .git, outside scratch"
                    % (shown, s))
    return None


def _find_denial(args, cwd, shown, depth, moved=False):
    """find -delete removes what it finds under its start paths; -exec/-ok runs a command on them. The command
    run by -exec is checked too (find . -exec sh -c ... is a shell)."""
    starts = []
    for a in args:
        if a.startswith("-") or a in ("(", "!", ")") or _option_brace(a):
            break
        starts.append(a)
    if any(_braced(s) for s in starts):
        return "rule 2 (brace expansion): %s has a brace expansion in its start path, which cannot be checked" % shown
    mutates = removes = "-delete" in args
    for i, a in enumerate(args):
        if a not in FIND_EXEC:
            continue
        end = next((j for j in range(i + 1, len(args)) if args[j] in (";", "+")), len(args))
        inner = _strip_prefix(args[i + 1:end])  # env, nice, command, ... name the command they run
        if not inner:
            continue
        mutates = mutates or _mutating(_cmd_name(inner[0]), inner[1:])
        if _cmd_name(inner[0]) == "rm":
            removes = True  # its targets are the start paths' contents, checked below
            continue
        why = _rule_denial(inner, cwd, {}, depth + 1, moved=moved)
        if why:
            return why
    if removes:
        for s in (starts or ["."]):
            if not _scratch_ok(s, cwd, moved):
                return ("rule 5 (delete): %s deletes under %s, which is not a path strictly under a scratch dir "
                        "(job tmp or /tmp/claude-UID)" % (shown, s))
    for s in (starts or ["."]):
        hit = _code_hit(s, cwd) if mutates else None
        if hit:
            return _why2(shown, s, hit)
    return None


def _cmd_script(args):
    """The command text cmd.exe runs after its /c or /k switch (the rest of the line), or None."""
    for i, a in enumerate(args[:-1]):
        if a.lower() in ("/c", "/k"):
            return " ".join(args[i + 1:])
    return None


def _dash_c(args):
    """The script after a bash/sh -c style flag (-c, -lc, ...), or None."""
    for i, a in enumerate(args):
        if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a) and i + 1 < len(args):
            return args[i + 1]
    return None


def _ps_text(args):
    """The PowerShell command text after -Command (or a prefix of it), or None."""
    for i, a in enumerate(args):
        if a.lower() in ("-c", "-co", "-com", "-comm", "-comma", "-comman", "-command") and i + 1 < len(args):
            return " ".join(args[i + 1:])
    return None


def _flag_arg(args, flags):
    for i, a in enumerate(args[:-1]):
        if a in flags:
            return args[i + 1]
    return None


def _rule_denial(words, cwd, c, depth, fed=False, moved=False):
    """The denial reason for one simple command (after cd handling), or None. fed: an xargs wrapper feeds the
    command its targets on stdin, so the cwd stands for them. moved: an earlier cd in the same command changed cwd."""
    name, args = _cmd_name(words[0]), words[1:]
    shown = " ".join(words)[:160]
    if UNSAFE_WORD.search(words[0]):
        return ("rule 0 (command name): %s has a variable, substitution or backslash in its command name, which "
                "cannot be checked" % shown)
    if name in ("function", "coproc"):
        return "rule 0 (shell construct): %s defines a function or coprocess, which cannot be checked" % shown
    if fed and name in ("git", "gh"):
        return "rule 6 or 7 (git/gh): %s takes its arguments from xargs on stdin, which cannot be checked" % shown
    if (name in MUT_LAST or name in MUT_ALL) and any(_braced(a) for a in args):
        return "rule 2 (brace expansion): %s has a brace expansion in its arguments, which cannot be checked" % shown
    if _is_build_test(name, args):
        return "rule 1 (build/test): %s runs a build or test runner" % shown
    if fed and _mutating(name, args):
        hit = _code_hit(cwd, cwd)
        if hit:
            return _why2(shown, cwd, hit)
    if name == "rm":
        why = _rm_denial(args, cwd, shown, fed, moved)
        if why:
            return why
    if name == "mv":
        why = _mv_denial(args, cwd, shown)
        if why:
            return why
    if name == "sed":
        return _sed_denial(args, cwd, shown)
    if name == "git":
        return _git_denial(args, cwd, shown)
    if name == "gh":
        return _gh_denial(args, shown)
    if name == "eval":  # eval runs its words as a command line: checked like bash -c
        return shell_denial(" ".join(args), cwd, depth + 1, moved) if args else None
    if name in ("source", "."):  # sourcing runs a file the policy cannot check
        return "rule 8 (sourcing): %s runs a file the policy cannot check" % shown if args else None
    if name == "find":
        return _find_denial(args, cwd, shown, depth, moved)
    if name == "cmd":  # cmd /c "<command>" runs the rest of its line as a command, checked like bash -c
        script = _cmd_script(args)
        return shell_denial(script, cwd, depth + 1, moved) if script is not None else None
    tgts = None
    if name in MUT_LAST:
        tgts = _operands(args)[-1:]
    elif name in MUT_ALL:
        tgts = _operands(args)
    elif name == "dd":
        tgts = [a[3:] for a in args if a.startswith("of=")]
    elif name == "perl" and any(re.match(r"^-[A-Za-z]*i", a) for a in args):
        tgts = _operands(args)
    elif name == "patch" and "--dry-run" not in args:
        tgts = [cwd] + _operands(args)
    elif name in PS_MUT:
        tgts = _ps_targets(name, args)
    if tgts is not None:
        for t in tgts:
            hit = _code_hit(t, cwd)
            if hit:
                return _why2(shown, t, hit)
        return None
    if name == "tree" and any(_bad_option(name, a) for a in args):  # tree -o and -R write files; the policy has no target
        return "rule 2 (banned flag): %s writes a file (tree -o, -R)" % shown
    body = c.get("heredoc")
    why = _gitgh_in_run(name, words, args, body, cwd)
    if why:
        return why
    if name in SH_SHELLS:
        script = _dash_c(args)
        if script is None and body is not None:
            script = body
        if script is not None:
            return shell_denial(script, cwd, depth + 1, moved)
        return None
    text, pat = None, WRITE_HINT
    if name in PS_SHELLS:
        text, pat = _ps_text(args), PS_WRITE
    elif name in PY_NAMES or PY_VER.match(name) or name in INLINE_NAMES:
        text = body if body is not None else _flag_arg(args, INLINE_FLAGS)
    if text and pat.search(text) and _arg_hit(args, cwd):
        return ("rule 3 (inline code): %s runs inline code that can write while the cwd or an argument is inside "
                "%s" % (shown, _arg_hit(args, cwd)))
    return None


def _simple_denial(c, cwd, depth, moved=False):
    """(denial reason or None, cwd after this simple command)."""
    for op, tgt in c["redirs"]:
        if op in WRITE_REDIRS or (op == ">&" and tgt != "-" and not tgt.isdigit()):
            if _braced(tgt):
                return ("rule 2 (brace expansion): redirect %s %s has a brace expansion, which cannot be checked"
                        % (op, tgt)), cwd
            hit = _code_hit(tgt, cwd)
            if hit:
                return ("rule 2 (code-path mutation): redirect %s %s writes inside %s"
                        % (op, tgt, hit)), cwd
    wrappers = []
    words = _strip_prefix(c["words"], wrappers)
    if not words:
        return None, cwd
    if _cmd_name(words[0]) in ("cd", "pushd"):
        args = [a for a in words[1:] if not a.startswith("-")]
        if words[1:2] == ["-"]:
            return None, cwd
        return None, _resolve(args[0] if args else "~", cwd)
    return _rule_denial(words, cwd, c, depth, "xargs" in wrappers, moved), cwd


def shell_denial(cmd, cwd=None, depth=0, moved=False):
    """None when the main session may run cmd under the shell policy, else the denial reason (rule number first).
    moved: the cwd was already changed by an earlier cd in the same command (relative targets then cannot be checked)."""
    cwd = cwd or os.getcwd()
    if depth > MAX_NEST:
        return None
    try:
        simple = _commands(_lex(cmd))
    except ValueError:
        return None  # bash refuses an unterminated quote too
    if depth == 0 and any(UNSAFE_WORD.search(w) and re.sub(r"[$`\\]", "", w).lower() in ("git", "gh")
                          for c in simple for w in c["words"]):
        return ("rule 0 (safety net): a git or gh word is hidden by a variable, substitution or backslash, which "
                "cannot be checked")
    for inner in _subst(cmd):
        why = shell_denial(inner, cwd, depth + 1, moved)
        if why:
            return why
    start = cwd
    for c in simple:
        why, cwd = _simple_denial(c, cwd, depth, moved or cwd != start)
        if why:
            return why
    return None


def main():
    try:
        p = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        tool = p.get("tool_name", "")
        ti = p.get("tool_input") or {}
        cwd = p.get("cwd")
    except Exception:
        return  # fail open
    reviewer = bool(p.get("agent_id")) and is_reviewer(p.get("agent_type"))
    if not reviewer:
        if os.environ.get("CLAUDE_MAIN_WRITE") == "1":
            return  # kill switch: main session only; reviewers stay read-only
        if env_exempt():
            return  # session matched by exempt_env in the local harness config: not restricted
        if p.get("agent_id"):
            return  # subagent (not a reviewer): unrestricted
    if tool in SHELL_TOOLS:
        why = ""
        if tool in ("Bash", "Monitor"):  # same read-only check for the free-form command of both
            try:
                cmd = ti.get("command", "")
                if reviewer:
                    cmd = strip_reviewer_cd(cmd)
                    if cmd is None:
                        return  # plain `cd <path>`: changes nothing on disk
                    if REVIEWER_GH.fullmatch(cmd):
                        return  # read-only PR views for the review itself
                ok, why = is_readonly_command(cmd, allow_extra=not reviewer)
            except Exception:
                ok, why = False, "internal error"
            if ok:
                return
        if reviewer:
            deny("Shell is disabled for reviewer agents. " + REVIEWER_READ_ONLY + " "
                 "Read-only commands (git diff/log/show, gh pr view, cat/grep/ls, cd <path> && ...) are allowed."
                 + (" Rejected because: " + why if why else ""), tool, str(ti.get("command", "")))
        # main session: the read-only allowlist did not accept the command, so apply the shell policy
        cmd = str(ti.get("command", ""))
        try:
            why = shell_denial(cmd, cwd)
        except Exception:
            why = "rule 0 (internal error): the shell policy could not classify the command"
        if why is None:
            return
        deny("Shell command blocked for the main agent. " + why + ". Main does not run builds, tests or code-path "
             "edits itself: " + hint() + " Read-only commands, git, gh and scratch or non-repo writes stay allowed.",
             tool, cmd)
    if tool in WRITE_TOOLS:
        path = ti.get(WRITE_TOOLS[tool], "")
        why = write_denial(path, cwd, tmp_only=reviewer)
        if why:
            if reviewer:
                deny("Write to %s blocked. %s %s" % (path, why, REVIEWER_READ_ONLY), tool, str(path))
            deny("Write to %s blocked for the main agent. %s. %s" % (path, why, hint()), tool, str(path))


if __name__ == "__main__":
    main()
