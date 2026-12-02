#!/usr/bin/env python3
"""Codex command hooks, local task tools, and terminal controls."""

import argparse
import json
import re
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

from state import EXECUTOR, REVIEWER, PolicyError, Project, claude_module, in_scope, ready

READONLY = claude_module("main-readonly")
PR_GATE = claude_module("ready-gate")
TASK_TOOL = "mcp__codex_harness__"
ROLES = {EXECUTOR, REVIEWER}
TASK_MARKER = re.compile(r"^task #([A-Za-z0-9_-]{1,64})(?=\s|$)", re.I)
FOLLOWUP_TOOLS = {"send_input", "resume_agent", "followup_task", "send_message"}
PARENT_TOOLS = {"close_agent", "interrupt_agent", "wait_agent", "wait_agents"}
PATCH_PATH = re.compile(r"^\*\*\* (?:Add File: |Delete File: |Update File: |Move to: )(.+)$", re.M)
ERRORS = (PolicyError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired)


def reply(value):
    print(json.dumps(value, ensure_ascii=True), flush=True)


def output(event, **fields):
    return {"hookSpecificOutput": {"hookEventName": event, **fields}}


def deny(reason):
    return output("PreToolUse", permissionDecision="deny", permissionDecisionReason=str(reason))


def context(event, text):
    return output(event, additionalContext=text)


def rewrite(arguments):
    return output("PreToolUse", permissionDecision="allow", updatedInput=arguments)


def field(data, name):
    value = data.get(name) if isinstance(data, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise PolicyError(f"Missing or invalid {name}.")
    return value


def tool_name(payload):
    name = re.split(r"[.:/]+", payload.get("tool_name", ""))[-1]
    return re.sub(r"^multi_agent(?:_v[12])?__", "", name)


def find_agent(result):
    # Codex can send the output hash directly or wrap the tool's JSON text in content.
    if isinstance(result, str):
        try:
            return find_agent(json.loads(result))
        except ValueError:
            return None
    if isinstance(result, list):
        return next((agent for part in result if (agent := find_agent(part))), None)
    if isinstance(result, dict):
        agent = result.get("agent_id")
        if isinstance(agent, str) and agent:
            return agent
        return find_agent(result.get("text") or result.get("content") or result.get("output"))
    return None


def is_spawn_error(payload):
    response = payload.get("tool_response")
    return (payload.get("success") is False
            or isinstance(response, dict) and any(response.get(key) is True for key in ("isError", "is_error")))


def dispatch(project, payload, args):
    if payload.get("agent_id"):
        raise PolicyError("Subagents cannot dispatch more agents.")
    message = field(args, "message")
    tag = TASK_MARKER.match(message)
    if not tag or args.get("items"):
        raise PolicyError("Start the spawn_agent message with 'task #ID' and use a configured harness role.")
    if args.get("model") or args.get("reasoning_effort"):
        raise PolicyError("Use the model and effort configured on the harness role.")
    task = project.reserve(field(payload, "session_id"), tag[1], field(payload, "tool_use_id"),
                           field(args, "agent_type"))
    location = task["worktree"]
    instructions = (f"\n\nAssigned worktree: {location}\nUse this worktree for all work. Leave changes uncommitted.\n"
                    f"Approved task: {task['subject']}\nApproved writes: {json.dumps(task['writes'])}\n")
    if task.get("review"):
        instructions += f"Review target: {task['review']}\nEnd with REVIEW-VERDICT for this exact target."
    return rewrite({**args, "message": message + instructions})


def pr_policy(project, args):
    command = field(args, "command")
    # Reuse the Claude parser and GitHub lookup, with Codex's own review ledger.
    def gate(ref, repo, cwd):
        name, number, sha, _ = PR_GATE.resolve(ref, repo, cwd)
        if not project.approved_review(f"{name}#{number}@{sha}"):
            return f"PR {name}#{number} needs a harness APPROVE for its current head {sha}."
        return None

    PR_GATE.gate_pr = gate
    reason = PR_GATE.decide("Bash", args, str(project.root))
    if reason:
        raise PolicyError(reason)
    # Allow the orchestrator's explicit draft/ready commands in an otherwise read-only shell.
    # For these mutations require a simple command resolved from the configured project root.
    if re.match(r"^gh\s+pr\s+(?:ready|create)\b", command):
        if any(char in command for char in "$`;&|<>\n\\"):
            raise PolicyError("Run PR creation/readiness as a single literal gh command.")
        words = shlex.split(command)
        if words[:3] == ["gh", "pr", "ready"] and (len(words) != 4 or not words[3].isdigit()):
            raise PolicyError("Use gh pr ready <number> from the configured project root.")
        return True
    return False


def patch_worktree(cwd, task, patch):
    worktree = Path(task["worktree"]).resolve()
    paths = PATCH_PATH.findall(patch)
    if not paths:
        raise PolicyError("The patch has no recognized file paths.")
    for path in paths:
        candidate = (cwd / path).resolve()
        if not candidate.is_relative_to(worktree):
            raise PolicyError(f"Apply patches in the assigned worktree {worktree}.")
        if not in_scope(candidate.relative_to(worktree).as_posix(), task["writes"]):
            raise PolicyError(f"Patch path is outside the approved writes: {path}")


def check_edit(project, payload, name, args):
    role = payload.get("agent_type")
    agent = payload.get("agent_id")
    if name == "Bash":
        pr_allowed = pr_policy(project, args)
        if pr_allowed and agent:
            raise PolicyError("Only the parent session may request a PR state change.")
        if pr_allowed:
            return rewrite({"command": f"cd -- {shlex.quote(str(project.root))} && {args['command']}"})
    if not agent or role != EXECUTOR:
        if name != "Bash":
            raise PolicyError("The planner and reviewers cannot apply patches.")
        allowed, reason = READONLY.is_readonly_command(field(args, "command"))
        if not allowed:
            raise PolicyError(f"The planner and reviewers use read-only commands. {reason}")
        if not agent or role != REVIEWER:
            return None
    plan = project.status(field(payload, "session_id"))
    task = next((entry for entry in (plan or {}).get("tasks", ())
                 if entry.get("agent") == agent and entry["phase"] == "running"), None)
    if not task:
        raise PolicyError("Subagent commands require a bound, running task.")
    if name == "apply_patch":
        patch_worktree(Path(payload.get("cwd") or project.root), task, field(args, "command"))
        return None
    command = field(args, "command")
    # The native child starts in the parent checkout. Set the default shell directory for it.
    return rewrite({"command": f"cd -- {shlex.quote(task['worktree'])} && {{\n{command}\n}}"})


def pre_tool(project, payload):
    args = payload.get("tool_input")
    if not isinstance(args, dict):
        args = {"command": args} if isinstance(args, str) else {}
    name = tool_name(payload)
    if name in {"Agent", "spawn_agent"}:
        return dispatch(project, payload, args)
    if name in FOLLOWUP_TOOLS:
        raise PolicyError("Create a fresh, gated task dispatch for follow-up work.")
    if name in PARENT_TOOLS and payload.get("agent_id"):
        raise PolicyError("Only the parent session coordinates other agents.")
    if name.startswith(TASK_TOOL):
        if payload.get("agent_id") or args.get("session") != payload.get("session_id"):
            raise PolicyError("Only the parent session may invoke its own harness task tools.")
    if name in {"Bash", "apply_patch"}:
        return check_edit(project, payload, name, args)
    if name.startswith("mcp__") and not name.startswith(TASK_TOOL):
        raise PolicyError("This harness session permits only the local harness MCP tools.")
    return None


def session_context(project, payload):
    session = field(payload, "session_id")
    return context("SessionStart", (
        f"Native Codex harness is active. Use the local codex_harness tools with session={session!r}. "
        "For delegated work, submit Markdown containing a tasks fence with a JSON array of tasks "
        "(id, subject, writes, optional needs and dispatch) and a files fence with the write paths tagged "
        "by task ID. Show the plan to the user. Wait for terminal approval before dispatch. "
        f"Approval command: python3 {shlex.quote(str(Path(__file__).resolve()))} approve {session} <digest>. "
        "Start each spawn_agent message with 'task #ID' and choose harness-executor or harness-reviewer. "
        "Put the goals and acceptance checks in the brief. Close agents after receiving their report. "
        "Executor tasks end with HARNESS-RESULT: PASS or HARNESS-RESULT: FAIL on the last line. "
        "Read the report, inspect the worktree diff, and record acceptance-check evidence via verify_task. "
        "Review tasks set review='owner/repo#N@SHA', writes=[]. Reviewers report a REVIEW-VERDICT line. "
        "Use the separate harness assemble command after verification. Keep the parent checkout read-only. "
        f"Worktree directory (pass this as --add-dir at launch): {project.worktrees}."
    ))


def stop(project, payload):
    if payload.get("stop_hook_active") or payload.get("agent_id"):
        return None
    session = field(payload, "session_id")
    with project.transaction() as db:
        plan = project.load(db, session)
        if not plan or not plan["approved"] or plan.get("paused"):
            return None
        active = sum(t["phase"] in {"reserved", "running"} for t in plan["tasks"])
        pending = [t["id"] for t in plan["tasks"] if t["dispatch"] and ready(plan, t)]
        turn = payload.get("turn_id")
        if active >= project.pool or not pending or plan.get("stop_nudged") == turn:
            return None
        plan["stop_nudged"] = turn
        project.save(db, session, plan)
        return {"decision": "block", "reason": "Approved harness tasks are ready: " + ", ".join(pending)}


def hook(project, payload):
    event = field(payload, "hook_event_name")
    if event == "SessionStart":
        return session_context(project, payload)
    if event == "PreToolUse":
        return pre_tool(project, payload)
    if event == "PostToolUse" and tool_name(payload) in {"Agent", "spawn_agent"}:
        project.bind(field(payload, "session_id"), field(payload, "tool_use_id"),
                     find_agent(payload.get("tool_response")), is_spawn_error(payload))
    if event == "SubagentStop":
        project.stop_agent(field(payload, "session_id"), field(payload, "agent_id"),
                           field(payload, "agent_type"), payload.get("last_assistant_message"))
    if event == "Stop":
        return stop(project, payload)
    return None


def tool_schema(properties, required):
    return {"type": "object", "properties": {"session": {"type": "string"}, **properties},
            "required": ["session", *required], "additionalProperties": False}


TOOLS = {
    "submit_plan": ("Submit a tasks/files plan for terminal approval.",
                    tool_schema({"markdown": {"type": "string"}}, ["markdown"])),
    "status": ("Read this session's plan, readiness, reports, and worktree paths.", tool_schema({}, [])),
    "verify_task": ("Record the parent's acceptance-check evidence for a reported or manual task.",
                    tool_schema({"task": {"type": "string"}, "evidence": {"type": "string"},
                                 "passed": {"type": "boolean"}}, ["task", "evidence", "passed"])),
}


def tool_call(project, name, args):
    session = field(args, "session")
    if name == "submit_plan":
        plan = project.submit(session, field(args, "markdown"))
        return {"session": session, "digest": plan["digest"], "approved": plan["approved"]}
    if name == "status":
        plan = project.status(session)
        return {"session": session, "plan": plan}
    if name == "verify_task":
        passed = args.get("passed")
        if type(passed) is not bool:
            raise PolicyError("passed must be a boolean.")
        return project.verify(session, field(args, "task"), field(args, "evidence"), passed)
    raise PolicyError(f"Unknown tool {name!r}.")


def serve(project):
    # The harness's MCP server only needs stdio initialization and three synchronous tools.
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            reply({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON."}})
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue
        message = {"jsonrpc": "2.0", "id": request["id"]}
        method = request.get("method")
        params = request.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "codex-harness", "version": "1.0"}}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "description": detail, "inputSchema": schema,
                                 "annotations": {"readOnlyHint": name == "status", "openWorldHint": False}}
                                for name, (detail, schema) in TOOLS.items()]}
        elif method == "tools/call":
            try:
                value = tool_call(project, field(params, "name"), params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=True)}]}
            except ERRORS as error:
                result = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
        elif method == "ping":
            result = {}
        else:
            reply({**message, "error": {"code": -32601, "message": "Method not supported."}})
            continue
        reply({**message, "result": result})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("project.json"))
    cmds = parser.add_subparsers(dest="command", required=True)
    cmds.add_parser("hook")
    cmds.add_parser("serve")
    for command in ("approve", "status", "retry", "reconcile", "pause", "resume", "assemble"):
        sub = cmds.add_parser(command)
        sub.add_argument("session")
        if command == "approve":
            sub.add_argument("digest")
        if command in {"retry", "reconcile"}:
            sub.add_argument("task")
        if command == "reconcile":
            resolution = sub.add_mutually_exclusive_group(required=True)
            resolution.add_argument("--agent")
            resolution.add_argument("--failed", action="store_true")
    args = parser.parse_args()
    payload = {}
    try:
        if args.command == "hook":
            payload = json.load(sys.stdin)
        project = Project(args.config)
        if args.command == "hook":
            result = hook(project, payload)
            if result is not None:
                reply(result)
        elif args.command == "serve":
            serve(project)
        elif args.command == "approve":
            project.approve(args.session, args.digest)
            reply({"approved": args.digest})
        elif args.command == "status":
            reply(project.status(args.session))
        elif args.command == "retry":
            project.retry(args.session, args.task)
        elif args.command == "reconcile":
            project.reconcile(args.session, args.task, args.agent, args.failed)
        elif args.command in {"pause", "resume"}:
            with project.transaction() as db:
                plan = project.load(db, args.session)
                if not plan:
                    raise PolicyError("This session has no plan.")
                plan["paused"] = args.command == "pause"
                project.save(db, args.session, plan)
        elif args.command == "assemble":
            reply(project.assemble(args.session))
    except ERRORS as error:
        if args.command == "hook" and payload.get("hook_event_name") == "PreToolUse":
            reply(deny(error))
        else:
            print(f"Codex harness: {error}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
