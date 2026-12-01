#!/usr/bin/env python3
"""Backstop for "main must not edit code": flags files a main-session Bash/PowerShell call changed.

main-readonly.py refuses edit-shaped commands by their text. This hook catches what text cannot see,
such as `npx prettier --write src/` or a script that writes into a repo.

PreToolUse (Bash|PowerShell): skipped when the command is read-only (ls, cat, grep, find without
-delete, git log/status/diff/show, ...) or git-only (every segment is a git coordination command such
as add, commit, stash, merge, pull, checkout; cd, pushd and popd are neutral; quoted text is literal).
Otherwise take a `git status --porcelain=v1` snapshot
(status code, size and mtime per listed path) and the HEAD sha of up to 3 git work-tree roots the
command touches.
PostToolUse: load that snapshot, re-scan the same roots and delete the snapshot. Change is decided by the
file on disk only: a path newly listed is a change, and a path listed before is a change when its size
or mtime differs (or it is gone). Status-code changes alone (staging, committing, a path dropping out of
the status list with its file untouched) are not changes. A HEAD that moved during a command that was not
git-only is a change too (catches `py fix.py && git commit -am x`). Any change prints
{"decision": "block", "reason": ...} so the model is told to revert and delegate, and logs one line.

Roots come from the payload cwd, literal `cd <path>` targets, `git -C <path>` and absolute path tokens
in the command. Each maps to the nearest ancestor holding a `.git` dir or file. Paths under
.claude/plans/ are ignored. Untracked directories are listed as one entry (default -unormal), so a change
inside an already-untracked directory is seen only through that directory's mtime.

Scope: main sessions only. Skipped for payloads with `agent_id` (subagents), when CLAUDE_LOCAL=1, when
the session matches harness `exempt_env`, or when harness config `dirty_check` is false (default true).

Env overrides (tests): CLAUDE_HARNESS_CONFIG (config file), CLAUDE_HOOK_LOG_DIR (log dir),
DIRTY_CHECK_STATE_DIR (snapshot dir).
State: <DIRTY_CHECK_STATE_DIR or ~/.claude/hooks/state>/dirty-<session_id>-<tool_use_id>.json
  (snapshots older than 1 hour are swept whenever a new one is written)
Log:   <CLAUDE_HOOK_LOG_DIR or ~/.claude/hooks>/main-dirty-check.log
Fails open: any exception or bad input exits 0 silently.
"""
import fnmatch, json, os, re, subprocess, sys, time

HOME = os.path.expanduser("~")
HOOK_DIR = os.path.join(HOME, ".claude", "hooks")
TOOLS = {"Bash", "PowerShell"}
MAX_ROOTS = 3
MAX_LISTED = 10
GIT_TIMEOUT = 3
# Stop taking snapshots this long after the call starts; the hook timeout is 10 s. Roots not
# reached in time are left out and the check skips them silently.
SNAPSHOT_BUDGET_SECONDS = 7.0
# Repos under a .claude/worktrees/ checkout are written by executors and other sessions, not
# by main, so they are never snapshotted.
WORKTREE_MARK = "/.claude/worktrees/"
STALE_SECS = 3600
PLANS_PREFIX = ".claude/plans/"
# Git subcommands that are main's coordination work: a call made only of these is not checked.
GIT_ONLY_SUBS = {"add", "commit", "stash", "merge", "pull", "fetch", "checkout", "switch", "rebase",
                 "reset", "cherry-pick", "worktree", "push", "branch", "log", "status", "diff", "show"}
GIT_READ_SUBS = {"log", "status", "diff", "show"}
READ_CMDS = {"ls", "cat", "head", "tail", "grep", "rg", "wc", "pwd", "which", "echo"}
FIND_WRITE = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
GH_WRITE = {"checkout", "clone", "download", "install", "upgrade", "extension", "sync", "merge"}
HARNESS_CONFIG = (os.environ.get("CLAUDE_HARNESS_CONFIG")
                  or os.path.join(HOOK_DIR, "harness.local.json"))
MSYS_DRIVE = re.compile(r"^/([A-Za-z])(/.*)?$")
# Literal targets only: a quoted or bare word after `cd`, `git -C`, or an absolute path token.
CD_RE = re.compile(r"""(?<![\w.\-])cd\s+("[^"]*"|'[^']*'|[^\s;&|()<>"']+)""")
GITC_RE = re.compile(r"""(?<![\w.\-])git\s+-C\s+("[^"]*"|'[^']*'|[^\s;&|()<>"']+)""")
WIN_ABS_RE = re.compile(r"""(?<![\w/\\.])[A-Za-z]:[\\/][^\s"'`;&|<>()]*""")
POSIX_ABS_RE = re.compile(r"""(?<![\w.:/\\\-])/[^\s"'`;&|<>()]+""")
# Redirects that never write a repo file, removed before the command is classified.
SAFE_REDIR = re.compile(r"\d*>&\d+|&>\s*/dev/null|\d*>\s*/dev/null")
SEG_SPLIT = re.compile(r"&&|\|\||[;&|\n]")
# cd, pushd and popd segments are neutral in the git-only test (they neither make nor hide a git call).
NEUTRAL_CMDS = {"cd", "pushd", "popd"}
# The standard commit-message form "$(cat <<'EOF' ... EOF)" (quoted delimiter or no $ or backtick in the body).
MSG_SUBST = re.compile(r'"\$\(\s*cat\s+<<(-?)\s*([\x27"]?)([A-Za-z_]\w*)\2[^\n]*\n(.*?)\n[ \t]*\3[ \t]*\n?\s*\)"', re.S)


def _read_config():
    """The parsed HARNESS_CONFIG object, or {} when missing, unreadable or not a JSON object."""
    try:
        with open(HARNESS_CONFIG, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def env_exempt(cfg):
    """True when some exempt_env variable is non-empty and matches one of its globs (same rule as the other hooks)."""
    raw = cfg.get("exempt_env", {})
    if not isinstance(raw, dict):
        return False
    for var, pats in raw.items():
        if not (isinstance(var, str) and var and isinstance(pats, list)):
            continue
        val = os.environ.get(var, "")
        if val and any(isinstance(p, str) and fnmatch.fnmatchcase(val, p) for p in pats):
            return True
    return False


def _unquote(tok):
    """Token with one pair of surrounding quotes removed, or None when it holds $ or a backtick (not literal)."""
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
        tok = tok[1:-1]
    if "$" in tok or "`" in tok or not tok:
        return None
    return tok


def _resolve(p, cwd):
    """Absolute form of a command path: MSYS /c/x becomes C:/x on Windows, a relative path joins cwd."""
    if os.name == "nt":
        m = MSYS_DRIVE.match(p)
        if m:
            p = m.group(1).upper() + ":" + (m.group(2) or "/")
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.abspath(os.path.expanduser(p))


def _start_dir(p):
    """p if it is a directory, else its nearest existing ancestor (None at the filesystem root)."""
    d = p
    while not os.path.isdir(d):
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
    return d


def _work_tree_root(p):
    """Nearest ancestor of p (or p itself) that holds a .git dir or file, else None."""
    d = _start_dir(p)
    while d:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
    return None


def command_dirs(cmd):
    """Literal path tokens of a command, in order: cd targets, git -C targets, then absolute paths."""
    out = []
    for rx in (CD_RE, GITC_RE):
        for m in rx.finditer(cmd):
            tok = _unquote(m.group(1))
            if tok:
                out.append(tok)
    for rx in (WIN_ABS_RE, POSIX_ABS_RE):
        for m in rx.finditer(cmd):
            tok = _unquote(m.group(0))
            if tok:
                out.append(tok)
    return out


def find_roots(cwd, cmd):
    """Up to MAX_ROOTS distinct work-tree roots: the payload cwd first, then the command's paths."""
    cands = [cwd] if cwd else []
    cands += command_dirs(cmd)
    roots, seen = [], set()
    for c in cands:
        try:
            root = _work_tree_root(_resolve(c, cwd or os.getcwd()))
        except Exception:
            root = None
        if not root:
            continue
        key = os.path.normcase(os.path.normpath(root))
        if key in seen:
            continue
        seen.add(key)
        roots.append(root)
        if len(roots) >= MAX_ROOTS:
            break
    return roots


def _base(tok):
    """Lowercase command word with quotes and a .exe suffix removed."""
    t = tok.strip("\"'").lower()
    return t[:-4] if t.endswith(".exe") else t


def _segments(cmd):
    """Token lists of the command's segments, or None when it cannot be read literally (a file redirect, $( or a backtick)."""
    if "$(" in cmd or "`" in cmd:
        return None
    text = SAFE_REDIR.sub(" ", cmd)
    if ">" in text:
        return None
    segs = [s.split() for s in SEG_SPLIT.split(text)]
    segs = [s for s in segs if s]
    return segs or None


def _git_sub(toks):
    """The git subcommand of a `git ...` segment (skipping -C/-c arguments and other options), else None."""
    if _base(toks[0]) != "git":
        return None
    i = 1
    while i < len(toks):
        t = toks[i]
        if t in ("-C", "-c"):
            i += 2
        elif t.startswith("-"):
            i += 1
        else:
            break
    return _base(toks[i]) if i < len(toks) else None


def _seg_read_only(toks):
    sub = _git_sub(toks)
    if sub is not None:
        return sub in GIT_READ_SUBS and not any(t.startswith("--output") for t in toks)
    name = _base(toks[0])
    if name in READ_CMDS:
        return True
    if name == "find":
        return not any(t in FIND_WRITE for t in toks)
    if name == "gh":
        return not any(_base(t) in GH_WRITE or t.startswith(("-o", "--output")) for t in toks)
    return False


def is_read_only(cmd):
    """True when every segment is a read-only command and nothing redirects to a file."""
    segs = _segments(cmd)
    return bool(segs) and all(_seg_read_only(s) for s in segs)


class _Unsafe(Exception):
    """The command cannot be read as literal text (see _scan)."""


def _msg_sub(m):
    """Replace the standard commit-message substitution by one plain word. An unquoted heredoc whose body would expand is kept, so it stays unreadable."""
    if not m.group(2) and ("$" in m.group(4) or "`" in m.group(4)):
        return m.group(0)
    return "__msg__"


def _scan(cmd):
    """Segments of cmd as lists of words with quotes removed. Quoted text is literal and heredoc bodies are dropped.
    Raises _Unsafe for an unquoted $( or backtick, a subshell, a redirect other than to /dev/null or a fd duplicate,
    an unterminated quote or heredoc, a heredoc body that would expand, or a redirect with no target at a segment end."""
    segs, words = [], []
    cur, quoted, pend = None, False, None  # word being built, whether it had quotes, redirect op awaiting its target
    heredocs = []                           # (delim, quoted delim, strip tabs) opened on the current line
    i, n = 0, len(cmd)

    def end_word():
        nonlocal cur, quoted, pend, heredocs
        if cur is None:
            return
        if pend in ("<<", "<<-"):
            heredocs.append((cur, quoted, pend == "<<-"))
        elif pend == ">&":
            if not (cur.isdigit() or cur == "-"):
                raise _Unsafe()
        elif pend is not None:
            if cur != "/dev/null":
                raise _Unsafe()
        else:
            words.append(cur)
        cur, quoted, pend = None, False, None

    def end_seg():
        nonlocal words
        if pend is not None:
            raise _Unsafe()
        if words:
            segs.append(words)
        words = []

    while i < n:
        c = cmd[i]
        if c in " \t":
            end_word()
            i += 1
        elif c == "\n":
            end_word()
            end_seg()
            i += 1
            for delim, quoted_delim, strip in heredocs:
                body = []
                while True:
                    if i >= n:
                        raise _Unsafe()
                    j = cmd.find("\n", i)
                    j = n if j < 0 else j
                    line = cmd[i:j]
                    i = j + 1
                    if (line.lstrip("\t") if strip else line) == delim:
                        break
                    body.append(line)
                text = "\n".join(body)
                if not quoted_delim and ("$" in text or "`" in text):
                    raise _Unsafe()
            heredocs = []
        elif cmd.startswith("&>", i):
            end_word()
            if pend is not None:
                raise _Unsafe()
            op = "&>>" if cmd.startswith("&>>", i) else "&>"
            pend, i = op, i + len(op)
        elif c in ";|&":
            end_word()
            end_seg()
            i += 2 if cmd[i:i + 2] in ("&&", "||") else 1
        elif c == ">":
            if cur is not None and not quoted and cur.isdigit():
                cur, quoted = None, False  # a file descriptor, as in 2>
            end_word()
            if pend is not None:
                raise _Unsafe()
            if cmd.startswith(">>", i):
                op = ">>"
            elif cmd.startswith(">&", i):
                op = ">&"
            else:
                op = ">"
            pend, i = op, i + len(op)
        elif c == "<":
            if not cmd.startswith("<<", i) or cmd.startswith("<<<", i):
                raise _Unsafe()
            end_word()
            if pend is not None:
                raise _Unsafe()
            op = "<<-" if cmd.startswith("<<-", i) else "<<"
            pend, i = op, i + len(op)
        elif c in "()`" or cmd.startswith("$(", i):
            raise _Unsafe()
        elif c == "'":
            j = cmd.find("'", i + 1)
            if j < 0:
                raise _Unsafe()
            cur = (cur or "") + cmd[i + 1:j]
            quoted, i = True, j + 1
        elif c == '"':
            j, s = i + 1, []
            while j < n and cmd[j] != '"':
                ch = cmd[j]
                if ch == "\\" and j + 1 < n and cmd[j + 1] in '"\\$`\n':
                    s.append(cmd[j + 1])
                    j += 2
                elif ch == "`" or cmd.startswith("$(", j):
                    raise _Unsafe()
                else:
                    s.append(ch)
                    j += 1
            if j >= n:
                raise _Unsafe()
            cur = (cur or "") + "".join(s)
            quoted, i = True, j + 1
        elif c == "\\":
            if i + 1 >= n:
                raise _Unsafe()
            cur = (cur or "") + cmd[i + 1]
            i += 2
        else:
            cur = (cur or "") + c
            i += 1
    end_word()
    end_seg()
    if heredocs:
        raise _Unsafe()
    return segs


def is_git_only(cmd):
    """True when every segment is a git coordination command (at least one) and cd/pushd/popd segments are neutral.
    Quoted text is literal, so a message holding ; && > or $(...) does not hide the git call. Any unreadable
    command (unquoted $( or backtick, file redirect, unbalanced quote) is not git-only."""
    try:
        segs = _scan(MSG_SUBST.sub(_msg_sub, cmd))
    except Exception:
        return False
    git = 0
    for s in segs:
        if _base(s[0]) in NEUTRAL_CMDS:
            continue
        if _git_sub(s) not in GIT_ONLY_SUBS:
            return False
        git += 1
    return git > 0


def _disk(root, rel):
    """[size, mtime_ns] of root/rel on disk, or [None, None] when it does not exist."""
    try:
        st = os.stat(os.path.join(root, rel))
        return [st.st_size, st.st_mtime_ns]
    except OSError:
        return [None, None]


def scan(root):
    """{relpath: [status, size, mtime_ns]} from git status for root, or None when git fails or times out."""
    try:
        proc = subprocess.run(["git", "-C", root, "status", "--porcelain=v1"],
                              capture_output=True, timeout=GIT_TIMEOUT)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    out = {}
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        if len(line) < 4:
            continue
        xy, rel = line[:2], line[3:]
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1]
        if len(rel) >= 2 and rel[0] == '"' and rel[-1] == '"':
            rel = rel[1:-1]
        rel = rel.replace("\\", "/")
        if rel.startswith(PLANS_PREFIX):
            continue
        out[rel] = [xy] + _disk(root, rel)
    return out


def head(root):
    """The HEAD sha of root, or None when git fails or times out."""
    try:
        proc = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True, timeout=GIT_TIMEOUT)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace").strip() or None


def changed_paths(before, after, root):
    """Paths the command changed on disk: newly listed, or listed before with a different size or mtime (or gone).

    The status code is ignored, so a path that drops out of the status list with its file untouched is not a change.
    """
    out = set(rel for rel in after if rel not in before)
    for rel, old in before.items():
        cur = after[rel][1:] if rel in after else _disk(root, rel)
        if cur != old[1:]:
            out.add(rel)
    return sorted(out)


def _head_moved(old, root):
    if not isinstance(old, str) or not old:
        return False
    new = head(root)
    return new is not None and new != old


def _safe(s):
    return re.sub(r"[^A-Za-z0-9_-]", "_", s)


def state_dir():
    return os.environ.get("DIRTY_CHECK_STATE_DIR") or os.path.join(HOOK_DIR, "state")


def snap_path(sid, tid):
    return os.path.join(state_dir(), "dirty-%s-%s.json" % (_safe(sid), _safe(tid)))


def sweep_stale(now):
    """Delete snapshot files left behind by calls whose PostToolUse never ran (older than STALE_SECS)."""
    d = state_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return
    for n in names:
        if not (n.startswith("dirty-") and n.endswith(".json")):
            continue
        p = os.path.join(d, n)
        try:
            if now - os.path.getmtime(p) > STALE_SECS:
                os.remove(p)
        except OSError:
            pass


def _ignored_root(root):
    """True for a repo under a .claude/worktrees/ checkout (executors and other sessions write there)."""
    return WORKTREE_MARK in root.replace("\\", "/")


def _over_budget(started):
    return time.monotonic() - started >= SNAPSHOT_BUDGET_SECONDS


def pre(cwd, cmd, sid, tid):
    if is_read_only(cmd) or is_git_only(cmd):
        return
    started = time.monotonic()
    snaps, heads = {}, {}
    for root in find_roots(cwd, cmd):
        if _ignored_root(root):
            continue
        if _over_budget(started):
            break  # out of time: keep the roots snapshotted so far, skip the rest silently
        st = scan(root)
        if st is None:
            continue
        if _over_budget(started):
            break  # the scan itself used up the budget: do not add this root
        snaps[root] = st
        heads[root] = head(root)
    if not snaps:
        return
    os.makedirs(state_dir(), exist_ok=True)
    sweep_stale(time.time())
    with open(snap_path(sid, tid), "w", encoding="utf-8") as f:
        json.dump({"roots": snaps, "heads": heads}, f)


def _log(sid, root, files):
    try:
        log = os.path.join(os.environ.get("CLAUDE_HOOK_LOG_DIR") or HOOK_DIR, "main-dirty-check.log")
        listed = ", ".join(files[:MAX_LISTED]) + (" (+%d more)" % (len(files) - MAX_LISTED)
                                                  if len(files) > MAX_LISTED else "")
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a", encoding="utf-8", errors="replace") as f:
            f.write("%s FLAG session=%s root=%s files=%s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), sid, root, listed))
    except Exception:
        pass


def post(sid, tid):
    path = snap_path(sid, tid)
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    roots = data.get("roots") if isinstance(data, dict) else None
    if not isinstance(roots, dict):
        return
    heads = data.get("heads") if isinstance(data, dict) else None
    if not isinstance(heads, dict):
        heads = {}
    sentences = []
    for root, before in roots.items():
        if _ignored_root(root):
            continue
        after = scan(root)
        if after is None or not isinstance(before, dict):
            continue
        files = changed_paths(before, after, root)
        moved = _head_moved(heads.get(root), root)
        if not files and not moved:
            continue
        if files:
            listed = ", ".join(files[:MAX_LISTED]) + (" (+%d more)" % (len(files) - MAX_LISTED)
                                                      if len(files) > MAX_LISTED else "")
            sentences.append("files changed during this call in %s: %s." % (root, listed))
        if moved:
            sentences.append("HEAD moved during this call in %s (may be another session)." % root)
        _log(sid, root, (["HEAD moved"] if moved else []) + files)
    if not sentences:
        return
    reason = " ".join(sentences) + (" Main must not edit code. Check who made the change first; "
                                    "revert only if unintended, and delegate edits to an executor.")
    sys.stdout.write(json.dumps({"decision": "block", "reason": reason}) + "\n")


def main():
    if os.environ.get("CLAUDE_LOCAL") == "1":
        return
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
    if not isinstance(payload, dict) or payload.get("agent_id"):
        return
    if payload.get("tool_name") not in TOOLS:
        return
    sid, tid = payload.get("session_id"), payload.get("tool_use_id")
    if not isinstance(sid, str) or not sid or not isinstance(tid, str) or not tid:
        return
    cfg = _read_config()
    if cfg.get("dirty_check") is False or env_exempt(cfg):
        return
    event = payload.get("hook_event_name")
    if event == "PostToolUse":
        post(sid, tid)
    elif event == "PreToolUse":
        ti = payload.get("tool_input") or {}
        cmd = ti.get("command") if isinstance(ti, dict) else None
        cwd = payload.get("cwd")
        cwd = cwd if isinstance(cwd, str) and cwd else None
        pre(cwd, cmd if isinstance(cmd, str) else "", sid, tid)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
