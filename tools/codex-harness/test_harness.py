"""Regression tests for the native Codex hook protocol and task lifecycle."""

import concurrent.futures
import json
import subprocess
import sys
from pathlib import Path

import pytest

import harness
from state import EXECUTOR, REVIEWER, PolicyError, Project, git, revision

HERE = Path(__file__).resolve().parent
SID = "test-session"


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "repo"
    data = tmp_path / "data"
    root.mkdir()
    git(root, "init")
    (root / "file").write_text("initial\n")
    git(root, "add", "file")
    git(root, "commit", "-m", "initial")
    config = tmp_path / "project.json"
    config.write_text(json.dumps({"root": str(root), "data": str(data), "pool": 2}))
    return Project(config)


def plan(tasks):
    files = {}
    for task in tasks:
        for path in task.get("writes", []):
            files.setdefault(path, []).append(task["id"])
    tree = "".join(f"{path}  [{', '.join(ids)}]\n" for path, ids in files.items())
    return "```tasks\n" + json.dumps(tasks) + "\n```\n```files\n" + tree + "```"


def task(id_, writes=(), **extra):
    return {"id": id_, "subject": f"Task {id_}", "writes": list(writes), **extra}


def approve(project, *tasks):
    result = project.submit(SID, plan(tasks))
    project.approve(SID, result["digest"])


def payload(event, name="", args=None, **extra):
    return {"cwd": "/workspace", "session_id": SID, "turn_id": "turn", "hook_event_name": event,
            "tool_use_id": "call", "tool_name": name, "tool_input": args or {}, **extra}


def spawn(project, task_id="A", role=EXECUTOR, call="call"):
    return harness.hook(project, payload("PreToolUse", "spawn_agent",
                                        {"agent_type": role, "message": f"task #{task_id} brief"})
                        | {"tool_use_id": call})


def bind(project, call="call", agent="worker"):
    harness.hook(project, payload("PostToolUse", "spawn_agent", tool_response=json.dumps({"agent_id": agent}))
                 | {"tool_use_id": call})


def report(project, text="Done\nHARNESS-RESULT: PASS", agent="worker", role=EXECUTOR):
    harness.hook(project, payload("SubagentStop", agent_type=role, agent_id=agent, last_assistant_message=text))


def test_plan_rejects_cycles_and_escapes(project):
    with pytest.raises(PolicyError, match="dependency cycle"):
        project.submit(SID, plan([task("A", needs={"B": "needs B"}), task("B", needs={"A": "needs A"})]))
    with pytest.raises(PolicyError, match="repo-relative"):
        project.submit(SID, plan([task("A", ["../file"])]))


def test_approval_dispatch_and_dependency_worktrees(project):
    pending = project.submit(SID, plan([task("A", ["file"]), task("B", ["file"])]))
    with pytest.raises(PolicyError, match="terminal approval"):
        spawn(project)
    with pytest.raises(PolicyError, match="digest"):
        project.approve(SID, "stale")
    project.approve(SID, pending["digest"])
    response = spawn(project)
    assert response["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "Assigned worktree:" in response["hookSpecificOutput"]["updatedInput"]["message"]
    with pytest.raises(PolicyError, match="dependencies"):
        spawn(project, "B", call="other")
    bind(project)
    current = project.status(SID)["tasks"][0]
    worktree = Path(current["worktree"])
    (worktree / "file").write_text("first task\n")
    report(project)
    assert project.status(SID)["tasks"][0]["phase"] == "reported"
    with pytest.raises(PolicyError, match="dependencies"):
        spawn(project, "B", call="other")
    project.verify(SID, "A", "Reviewed diff and reported test result.", True)
    spawn(project, "B", call="other")
    second = Path(project.status(SID)["tasks"][1]["worktree"])
    assert (second / "file").read_text() == "first task\n"
    assert (project.root / "file").read_text() == "initial\n"
    (second / "file").write_text("both tasks\n")
    bind(project, "other", "worker-b")
    report(project, agent="worker-b")
    project.verify(SID, "B", "Reviewed the second diff.", True)
    assembled = project.assemble(SID)
    assert (Path(assembled["worktree"]) / "file").read_text() == "both tasks\n"


def test_pool_claims_are_atomic_and_confirmed_failure_releases_slot(project):
    project.pool = 1
    approve(project, task("A"), task("B"))

    def try_claim(task_id):
        try:
            spawn(project, task_id, call=task_id)
            return task_id
        except PolicyError as error:
            assert "pool is full" in str(error)
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(try_claim, ["A", "B"]))
    assert claims.count(None) == 1
    winner = next(filter(None, claims))
    missing = "B" if winner == "A" else "A"
    harness.hook(project, payload("PostToolUse", "spawn_agent", tool_response={"isError": True})
                 | {"tool_use_id": winner})
    spawn(project, missing)


def test_stop_before_bind_and_out_of_scope_verification(project):
    approve(project, task("A", ["file"]))
    spawn(project)
    report(project)
    bind(project)
    report(project, "late duplicate")
    result = project.status(SID)["tasks"][0]
    assert result["phase"] == "reported"
    (Path(result["worktree"]) / "other").write_text("escape\n")
    with pytest.raises(PolicyError, match="outside the approved"):
        project.verify(SID, "A", "Checked the diff.", True)
    assert project.status(SID)["tasks"][0]["phase"] == "reported"


def test_planner_write_and_subagent_spawn_blocked(project):
    with pytest.raises(PolicyError, match="read-only"):
        harness.hook(project, payload("PreToolUse", "Bash", {"command": "touch new-file"}))
    with pytest.raises(PolicyError, match="cannot apply patches"):
        harness.hook(project, payload("PreToolUse", "apply_patch", {"command": "*** Begin Patch"}))
    with pytest.raises(PolicyError, match="cannot dispatch"):
        harness.hook(project, payload("PreToolUse", "spawn_agent", agent_id="worker"))


def test_stop_only_once(project):
    approve(project, task("A"))
    first = harness.hook(project, payload("Stop"))
    assert first["decision"] == "block"
    assert harness.hook(project, payload("Stop")) is None
    assert harness.hook(project, payload("Stop", stop_hook_active=True)) is None


def test_review_is_bound_to_agent_target_and_current_head(project, monkeypatch):
    head = revision(project.root)
    target = f"owner/repo#12@{head}"
    approve(project, task("R", review=target), task("S", review=target))
    spawn(project, "R", REVIEWER)
    bind(project, agent="review-r")
    report(project, f"REVIEW-VERDICT: APPROVE {target}", "someone-else", REVIEWER)
    assert not project.approved_review(target)
    report(project, f"REVIEW-VERDICT: APPROVE {target}", "review-r", REVIEWER)
    assert project.approved_review(target)

    def set_head(sha):
        monkeypatch.setattr(harness.PR_GATE, "resolve", lambda *a: ("owner/repo", 12, sha, "https://example.test"))

    set_head(head)
    assert harness.pr_policy(project, {"command": "gh pr ready 12"})
    set_head("a" * 40)
    with pytest.raises(PolicyError, match="current head"):
        harness.pr_policy(project, {"command": "gh pr ready 12"})
    set_head(head)
    spawn(project, "S", REVIEWER, call="other")
    bind(project, "other", "review-s")
    report(project, f"REVIEW-VERDICT: CHANGES {target}", "review-s", REVIEWER)
    with pytest.raises(PolicyError, match="current head"):
        harness.pr_policy(project, {"command": "gh pr ready 12"})


def test_installer_dry_run_and_repeat(project):
    def install(*flags):
        return subprocess.run([sys.executable, str(HERE / "install.py"), str(project.root),
                               "--data-dir", str(project.data), *flags], capture_output=True, text=True, check=True)

    install("--dry-run")
    assert not (project.root / ".codex").exists()
    install()
    hooks = project.root / ".codex" / "hooks.json"
    before = hooks.read_bytes()
    install()
    assert hooks.read_bytes() == before
    program = project.root / ".codex" / "harness" / "harness.py"
    result = subprocess.run([sys.executable, str(program), "hook"], text=True, capture_output=True, check=True,
                            input=json.dumps(payload("PreToolUse", "apply_patch")))
    assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
