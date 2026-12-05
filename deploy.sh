#!/usr/bin/env bash
# Install this repo's tracked Claude Code config (the tracked files under .claude/ in this repo)
# into ${CLAUDE_DIR:-$HOME/.claude}. Paths inside .claude/ map to the same relative paths in the
# target: .claude/hooks/x.py installs to <target>/hooks/x.py. Two exceptions: .claude/CLAUDE.harness.md
# is installed as <target>/CLAUDE.md (and never as CLAUDE.harness.md), and settings.harness.json is
# merged (below). Nothing outside .claude/ is installed.
# Copies tracked files. The install never deletes anything in the target directory. The separate
# --prune mode removes a regular file under <target>/agents, hooks or scripts only when (a) some
# commit reachable from HEAD tracked the same relative path under .claude/, (b) the repo does not
# track it now, and (c) its content equals one of those committed versions. Locally modified copies,
# symlinks (never followed or removed) and files this repo never tracked are kept. Empty
# subdirectories of scripts/ that the prune empties are removed too. If the history query fails,
# nothing is deleted. --prune never installs or merges settings.
# The repo's settings file is .claude/settings.harness.json (not settings.json, so Claude Code
# does not load it as project settings when run inside this repo). It is deep-merged into the
# target's settings.json, not copied: keys from the repo win, other keys
# already in the target are kept (dicts merge recursively; lists are replaced).
# Exception for hooks: for each hooks.<Event> list present on both sides, the result is the repo
# entries, followed by every target entry none of whose hooks[].command strings appear in the repo
# entries for that event (order kept, no duplicates). So local-only hooks (e.g. deploy-trigger.py)
# survive a deploy, and a stale copy of a repo hook is replaced by the repo's version.
# The merge runs first in every mode, so a bad settings file stops the script before
# any file is copied. The merged file keeps the mode of the target settings.json it replaces.
# If the target settings.json is a symlink, the merged file is written to the real file it
# points to, so the symlink stays in place.
#
#   ./deploy.sh            copy tracked files and merge settings.harness.json into the target settings.json
#   ./deploy.sh --dry-run  list what would change, change nothing
#   ./deploy.sh --diff     show unified diffs target -> repo, change nothing
#   ./deploy.sh --prune    preview the files --prune would remove and what is kept and why, change nothing
#   ./deploy.sh --prune --apply  remove the files listed by --prune (installs and merges nothing)
set -euo pipefail

# CLAUDE_DIR is relative to the caller's working directory, so resolve it to an absolute path
# before the cd calls below move us into the repo. A leading ~ or ~/ means $HOME (the shell does
# not expand a tilde that comes from a variable's value).
CLAUDE_DIR="${CLAUDE_DIR:-$HOME/.claude}"
case "$CLAUDE_DIR" in
  "~") CLAUDE_DIR="$HOME" ;;
  "~/"*) CLAUDE_DIR="$HOME/${CLAUDE_DIR#"~/"}" ;;
esac
case "$CLAUDE_DIR" in
  /*) ;;
  *) CLAUDE_DIR="$PWD/$CLAUDE_DIR" ;;
esac

cd "$(dirname "${BASH_SOURCE[0]}")"
# Everything below works relative to the harness directory in this repo.
cd .claude

usage() {
  echo "usage: $0 [--dry-run | --diff | --prune [--apply]]" >&2
  exit 2
}

mode=install
case "$#" in
  0) mode=install ;;
  1)
    case "$1" in
      --dry-run) mode=dry-run ;;
      --diff)    mode=diff ;;
      --prune)   mode=prune-preview ;;
      *) usage ;;
    esac
    ;;
  2)
    if [ "$1" = --prune ] && [ "$2" = --apply ]; then
      mode=prune-apply
    else
      usage
    fi
    ;;
  *) usage ;;
esac

# The harness instructions: CLAUDE.harness.md is installed as <target>/CLAUDE.md, the user's global
# instructions file. It is never copied under its own name.
HARNESS_MD=CLAUDE.harness.md
TARGET_MD=CLAUDE.md

# Tracked files that get deployed: git ls-files run inside .claude/ lists paths relative to it.
# settings.harness.json is merged separately, so it is excluded (and .gitignore, if one exists there).
# It is never copied as a plain file: it lands in the target only as the merged settings.json.
# CLAUDE.harness.md is excluded too; it is copied as CLAUDE.md (see HARNESS_MD above).
list_files() {
  git ls-files | grep -vxF -e .gitignore -e settings.harness.json -e "$HARNESS_MD" || true
}

# Write the merged settings.json (target deep-merged with the repo settings.harness.json) to the
# file given as $1, and copy the mode of $2 onto it when $2 exists. $2 is the real destination (a
# symlink is resolved by the caller). A missing target is treated as {}. Invalid JSON in either
# file, or a top-level value that is not an object, exits nonzero with a message naming the file,
# and nothing is written.
merge_settings() {
  python3 -I - "$CLAUDE_DIR/settings.json" settings.harness.json "$1" "$2" <<'PY'
import json
import os
import stat
import sys


def merge(base, over):
    out = dict(base)
    for key, value in over.items():
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def commands_of(entry):
    hooks = entry.get("hooks", []) if isinstance(entry, dict) else []
    if not isinstance(hooks, list):
        return set()
    return {h.get("command") for h in hooks
            if isinstance(h, dict) and isinstance(h.get("command"), str)}


def combine_hooks(repo_entries, target_entries):
    repo_cmds = set()
    for entry in repo_entries:
        repo_cmds |= commands_of(entry)
    out = list(repo_entries)
    for entry in target_entries:
        if commands_of(entry) & repo_cmds:
            continue
        if entry not in out:
            out.append(entry)
    return out


def load(path, label):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:  # includes json.JSONDecodeError and UnicodeDecodeError
        sys.exit("deploy.sh: %s (%s) is not valid JSON: %s" % (label, path, e))
    if not isinstance(data, dict):
        sys.exit("deploy.sh: %s (%s) must contain a JSON object" % (label, path))
    return data


target, repo, out, dest = sys.argv[1:5]
existing = load(target, "target settings.json") if os.path.exists(target) else {}
incoming = load(repo, "repo settings.harness.json")
merged = merge(existing, incoming)
ex_hooks = existing.get("hooks")
in_hooks = incoming.get("hooks")
if isinstance(ex_hooks, dict) and isinstance(in_hooks, dict):
    for event, repo_entries in in_hooks.items():
        if isinstance(repo_entries, list) and isinstance(ex_hooks.get(event), list):
            merged["hooks"][event] = combine_hooks(repo_entries, ex_hooks[event])
text = json.dumps(merged, indent=2) + "\n"
with open(out, "w", encoding="utf-8") as f:
    f.write(text)
if os.path.exists(dest):
    os.chmod(out, stat.S_IMODE(os.stat(dest).st_mode))
PY
}

# Prune: $1 is the target directory, $2 is preview or apply. Everything is decided before anything
# is removed. The only deletions are regular files that pass all three tests from the header, and
# empty subdirectories of scripts/ that those deletions leave empty (os.rmdir only). A missing
# target exits 0. Any git failure exits nonzero before a deletion.
prune_target() {
  python3 -I - "$1" "$2" <<'PY'
import os
import re
import subprocess
import sys

target, action = sys.argv[1], sys.argv[2]
SUBDIRS = ("agents", "hooks", "scripts")
PREFIX = ".claude/"
# One raw record from `git log --raw -z`: ":<mode> <mode> <old sha> <new sha> <status>\0<path>\0".
RAW = re.compile(rb":\d+ \d+ ([0-9a-f]+) ([0-9a-f]+) [A-Z][0-9]*\x00([^\x00]*)\x00")


def die(msg):
    sys.exit("deploy.sh: prune: " + msg)


def git(args, cwd, data=None):
    try:
        proc = subprocess.run(["git"] + args, cwd=cwd, input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        die("cannot run git: %s" % e)
    if proc.returncode != 0:
        die("git %s failed, nothing deleted: %s"
            % (args[0], proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout


def rel_of(full):
    return os.path.relpath(full, target).replace(os.sep, "/")


if not os.path.isdir(target):
    print("nothing to prune: no directory at %s" % target)
    sys.exit(0)

top = os.fsdecode(git(["rev-parse", "--show-toplevel"], cwd=None).rstrip(b"\n"))
specs = [PREFIX + s for s in SUBDIRS]

# (c) needs the committed blobs of every path; (a) needs the path to appear in history at all.
# --no-renames makes an old name of a renamed file show up as a deletion, so it still counts.
tracked = {os.fsdecode(p) for p in git(["ls-files", "-z", "--"] + specs, cwd=top).split(b"\0") if p}
log = git(["log", "--no-renames", "--root", "-m", "--raw", "--no-abbrev", "-z", "--format=",
           "HEAD", "--"] + specs, cwd=top)
history_paths = set()
history_blobs = {}
for m in RAW.finditer(log):
    path = os.fsdecode(m.group(3))
    history_paths.add(path)
    new_sha = m.group(2).decode("ascii")
    if new_sha.strip("0"):
        history_blobs.setdefault(path, set()).add(new_sha)

# Walk the three subtrees without following symlinks.
entries = []      # (full path, is_symlink)
script_dirs = []  # real subdirectories under scripts/ (the scripts/ root itself is never removed)
for sub in SUBDIRS:
    root = os.path.join(target, sub)
    if os.path.islink(root):
        entries.append((root, True))
    elif os.path.isdir(root):
        for dirpath, dirnames, filenames in os.walk(root):
            for d in list(dirnames):
                full = os.path.join(dirpath, d)
                if os.path.islink(full):
                    dirnames.remove(d)
                    entries.append((full, True))
                elif sub == "scripts":
                    script_dirs.append(full)
            for f in filenames:
                full = os.path.join(dirpath, f)
                if os.path.islink(full):
                    entries.append((full, True))
                elif os.path.isfile(full):
                    entries.append((full, False))

removable = []   # (full, rel)
modified = []    # rel
links = []       # rel
tracked_n = 0
other_n = 0
for full, is_link in entries:
    rel = rel_of(full)
    if is_link:
        links.append(rel)
        continue
    git_path = PREFIX + rel
    if git_path in tracked:
        tracked_n += 1
    elif git_path not in history_paths:
        other_n += 1
    else:
        with open(full, "rb") as fh:
            data = fh.read()
        sha = os.fsdecode(git(["hash-object", "--no-filters", "--stdin"], cwd=top, data=data)).strip()
        if sha in history_blobs.get(git_path, ()):
            removable.append((full, rel))
        else:
            modified.append(rel)

# A scripts/ subdirectory is removed only if the prune empties it: every entry is a removed file or
# an emptied subdirectory, and at least one of them is removed. Deepest first.
removed_full = {full for full, _ in removable}
empty_dirs = []
empty_set = set()
for d in sorted(script_dirs, key=len, reverse=True):
    kids = [os.path.join(d, k) for k in os.listdir(d)]
    if kids and all(k in removed_full or k in empty_set for k in kids):
        empty_dirs.append(d)
        empty_set.add(d)

if action == "preview":
    print("prune preview for %s (nothing changed)" % target)
    print("would remove (%d):" % len(removable))
    for _, rel in removable:
        print("  " + rel)
    print("would remove empty directory (%d):" % len(empty_dirs))
    for d in empty_dirs:
        print("  " + rel_of(d) + "/")
    print("kept, locally modified (differs from every committed version) (%d):" % len(modified))
    for rel in modified:
        print("  " + rel)
    print("kept, symbolic link (never followed or removed) (%d):" % len(links))
    for rel in links:
        print("  " + rel)
    print("kept, currently tracked by this repo: %d file(s)" % tracked_n)
    print("kept, never tracked by this repo (user or runtime files): %d file(s)" % other_n)
    if removable or empty_dirs:
        print("to remove the files listed under 'would remove', run: ./deploy.sh --prune --apply")
    else:
        print("nothing to remove")
else:
    for full, rel in removable:
        try:
            os.remove(full)
        except OSError as e:
            die("cannot remove %s: %s" % (rel, e))
        print("removed " + rel)
    for d in empty_dirs:
        try:
            os.rmdir(d)
        except OSError as e:
            die("cannot remove empty directory %s: %s" % (rel_of(d), e))
        print("removed empty directory " + rel_of(d) + "/")
    print("pruned %d file(s) and %d empty director(ies) from %s; kept %d locally modified file(s); "
          "nothing installed or merged" % (len(removable), len(empty_dirs), target, len(modified)))
PY
}

case "$mode" in
  prune-preview) prune_target "$CLAUDE_DIR" preview; exit 0 ;;
  prune-apply)   prune_target "$CLAUDE_DIR" apply; exit 0 ;;
esac

# The real file that settings.json is written to. A symlink is followed; anything else is
# used as is.
SETTINGS="$CLAUDE_DIR/settings.json"
dest="$SETTINGS"
if [ -L "$SETTINGS" ]; then
  dest=$(python3 -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$SETTINGS")
fi

# Merge first, into a temp file, in every mode. A failing merge exits here (set -e), before
# anything in the target directory is touched. The temp file sits beside the real destination,
# so the final mv is a rename on one filesystem. The trap removes the temp file on any exit.
if [ "$mode" = install ]; then
  mkdir -p "$CLAUDE_DIR"
  tmp=$(mktemp "$(dirname "$dest")/.settings.json.XXXXXX")
else
  tmp=$(mktemp)
fi
trap 'rm -f "$tmp"' EXIT
merge_settings "$tmp" "$dest"

case "$mode" in
  diff)
    list_files | while IFS= read -r f; do
      if [ -e "$CLAUDE_DIR/$f" ]; then
        diff -u "$CLAUDE_DIR/$f" "$f" || true
      else
        diff -u /dev/null "$f" || true
      fi
    done
    if [ -e "$CLAUDE_DIR/$TARGET_MD" ]; then
      diff -u "$CLAUDE_DIR/$TARGET_MD" "$HARNESS_MD" || true
    else
      diff -u /dev/null "$HARNESS_MD" || true
    fi
    if [ -e "$SETTINGS" ]; then
      diff -u "$SETTINGS" "$tmp" || true
    else
      diff -u /dev/null "$tmp" || true
    fi
    ;;
  dry-run)
    list_files | rsync -a -n -i --files-from=- . "$CLAUDE_DIR/"
    rsync -a -n -i "$HARNESS_MD" "$CLAUDE_DIR/$TARGET_MD"
    if [ ! -e "$SETTINGS" ] || ! cmp -s "$SETTINGS" "$tmp"; then
      echo "settings.json (merge)"
    fi
    ;;
  install)
    list_files | rsync -a --files-from=- . "$CLAUDE_DIR/"
    rsync -a "$HARNESS_MD" "$CLAUDE_DIR/$TARGET_MD"
    mv "$tmp" "$dest"
    echo "installed tracked files into $CLAUDE_DIR and merged settings.json"
    ;;
esac
