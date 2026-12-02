#!/usr/bin/env python3
"""Install the native harness into a selected Git checkout (Python 3.11+)."""

import argparse
import hashlib
import json
import os
import shlex
import sys
import tempfile
import tomllib
from pathlib import Path

from state import EXECUTOR, REVIEWER, PolicyError, git

HERE = Path(__file__).resolve().parent
SHARED = HERE.parents[1] / ".claude" / "hooks"
MARKER = "# dot-claude Codex harness"
EVENTS = ("SessionStart", "PreToolUse", "PostToolUse", "SubagentStop", "Stop")
ROLE_TEXT = {
    EXECUTOR: ("Implement a single approved task in its assigned Git worktree.",
               "Use the assigned worktree. Edit only the approved task files. Leave edits uncommitted. "
               "Run the brief's checks and report commands and results. End with exactly "
               "HARNESS-RESULT: PASS or HARNESS-RESULT: FAIL on the last line."),
    REVIEWER: ("Review the exact SHA in an approved PR review task.",
               "Use the assigned worktree and inspect the exact approved PR head. Use read-only tools. "
               "Report blocking findings and end with REVIEW-VERDICT: APPROVE owner/repo#N@SHA or "
               "REVIEW-VERDICT: CHANGES owner/repo#N@SHA. If review cannot proceed, end with "
               "REVIEW-VERDICT: ABSTAIN and the reason."),
}


def checked_text(path, root):
    if not path.resolve().is_relative_to(root) or path.is_symlink():
        raise PolicyError(f"Refusing to modify a symlink or file outside the selected checkout: {path}")
    return path.read_text() if path.exists() else ""


def role_toml(role, model):
    description, instructions = ROLE_TEXT[role]
    content = (f"{MARKER}\nname = {json.dumps(role)}\ndescription = {json.dumps(description)}\n"
               f"developer_instructions = {json.dumps(instructions)}\n")
    return content + (f"model = {json.dumps(model)}\n" if model else "")


def atomic_write(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as tmp:
        temp_path = Path(tmp.name)
        try:
            tmp.write(text)
            tmp.flush()
            os.chmod(temp_path, path.stat().st_mode & 0o777 if path.exists() else 0o600)
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def checkout_changes(root, data, pool, executor_model, reviewer_model):
    base = root / ".codex"
    runtime = base / "harness"
    program = runtime / "harness.py"
    python = sys.executable
    command = shlex.join([python, str(program), "hook"])
    files = {}

    config_path = base / "config.toml"
    current = checked_text(config_path, root)
    config = tomllib.loads(current)
    if "codex_harness" in config.get("mcp_servers", {}) and MARKER not in current:
        raise PolicyError("The checkout already defines an MCP server named codex_harness.")
    if MARKER not in current:
        current = current.rstrip() + ("\n\n" if current.strip() else "")
        current += (f"{MARKER}\n[mcp_servers.codex_harness]\n"
                    f"command = {json.dumps(python)}\nargs = {json.dumps([str(program), 'serve'])}\n"
                    'default_tools_approval_mode = "approve"\n')
    else:
        server = config.get("mcp_servers", {}).get("codex_harness", {})
        if server.get("command") != python or server.get("args") != [str(program), "serve"]:
            raise PolicyError("The existing harness MCP entry uses a different Python or path. Update that marked entry first.")
    tomllib.loads(current)
    files[config_path] = current

    hooks_path = base / "hooks.json"
    current = checked_text(hooks_path, root)
    hooks_data = json.loads(current) if current.strip() else {}
    if not isinstance(hooks_data, dict) or not isinstance(hooks_data.setdefault("hooks", {}), dict):
        raise PolicyError("The existing hooks.json must contain a hooks object.")
    for event in EVENTS:
        groups = hooks_data["hooks"].setdefault(event, [])
        if not isinstance(groups, list):
            raise PolicyError(f"hooks.{event} must be a list.")
        if not any(isinstance(group, dict) and group.get("matcher") == "*" and any(
            isinstance(hook, dict) and hook.get("command") == command
            for hook in group.get("hooks", [])
        ) for group in groups):
            groups.append({"matcher": "*", "hooks": [{"type": "command", "command": command, "timeout": 120}]})
    files[hooks_path] = json.dumps(hooks_data, indent=2) + "\n"

    for name in ("harness.py", "state.py"):
        files[runtime / name] = (HERE / name).read_text()
    for name in ("plan_format.py", "main-readonly.py", "ready-gate.py", "review-record.py"):
        files[runtime / "shared" / name] = (SHARED / name).read_text()
    project = runtime / "project.json"
    previous = checked_text(project, root)
    if previous and json.loads(previous).get("data") != str(data):
        raise PolicyError("Use the same data directory when reinstalling this project.")
    if not previous and runtime.exists():
        raise PolicyError(f"The existing {runtime} is not a managed harness installation.")
    files[project] = json.dumps({"root": str(root), "data": str(data), "pool": pool}, indent=2) + "\n"
    for role, model in ((EXECUTOR, executor_model), (REVIEWER, reviewer_model)):
        path = base / "agents" / (role + ".toml")
        current = checked_text(path, root)
        if current and not current.startswith(MARKER):
            raise PolicyError(f"Custom agent {path} already exists.")
        files[path] = current if current and model is None else role_toml(role, model)
    for path in files:
        checked_text(path, root)
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--pool", type=int)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--executor-model")
    parser.add_argument("--reviewer-model")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        root = args.checkout.expanduser().resolve()
        git_root = Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve()
        if root != git_root:
            raise PolicyError(f"Select the root of the Git checkout: {git_root}")
        project_path = root / ".codex" / "harness" / "project.json"
        previous = checked_text(project_path, root)
        previous = json.loads(previous) if previous else {}
        identity = hashlib.sha256(os.fsencode(root)).hexdigest()[:20]
        codex_dir = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()
        data = (args.data_dir or Path(previous.get("data") or codex_dir / "harness" / identity)).expanduser().resolve()
        if data.is_relative_to(root) or root.is_relative_to(data):
            raise PolicyError("Use a dedicated data directory outside the checkout.")
        pool = args.pool if args.pool is not None else previous.get("pool", 4)
        if not 1 <= pool <= 32:
            raise PolicyError("Use a pool size from 1 to 32.")
        files = checkout_changes(root, data, pool, args.executor_model, args.reviewer_model)
        if not args.dry_run:
            (data / "worktrees").mkdir(mode=0o700, parents=True, exist_ok=True)
        for path, content in files.items():
            if not path.exists() or path.read_text() != content:
                if not args.dry_run:
                    atomic_write(path, content)
                print(f"{'Would write' if args.dry_run else 'Installed'} {path}")
        print("Start Codex from the checkout root:")
        print("  " + shlex.join(["codex", "--sandbox", "workspace-write", "--ask-for-approval", "never",
                                  "--disable", "code_mode", "--disable", "multi_agent_v2",
                                  "--add-dir", str(data / "worktrees")]))
        print("Review and enable the project's hooks in /hooks.")
    except (PolicyError, OSError, ValueError) as error:
        print(f"Install: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
