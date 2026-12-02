"""Task state and Git worktrees for the Codex lifecycle hooks."""

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import uuid
from pathlib import Path, PurePosixPath


class PolicyError(ValueError):
    """An action the harness can explain and refuse."""


def claude_module(name):
    here = Path(__file__).resolve().parent
    scripts = here / "shared"
    if not scripts.is_dir():
        scripts = here.parents[1] / ".claude" / "hooks"
    spec = importlib.util.spec_from_file_location(name, scripts / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PLAN = claude_module("plan_format")
VERDICT = claude_module("review-record")
TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
PR_REF = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)@([0-9a-fA-F]{40})")
EXECUTOR = "harness-executor"
REVIEWER = "harness-reviewer"


def git(cwd, *args, data=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Codex Harness",
         "-c", "user.email=codex-harness@localhost", "-c", "commit.gpgSign=false",
         "-C", str(cwd), *args], env=env, input=data, capture_output=True, timeout=12,
    )
    if result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        raise PolicyError(error or f"git {args[0]} failed ({result.returncode})")
    return result.stdout


def revision(cwd, ref="HEAD"):
    return git(cwd, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()


def validate_write(path):
    raw = path.rstrip("/")
    if (not raw or "\\" in raw or any(char in raw for char in "*?[\0")
            or any(part in {"", ".", "..", ".git", ".codex"} for part in raw.split("/"))
            or PurePosixPath(raw).is_absolute()):
        raise PolicyError(f"Use a concrete repo-relative file or directory in writes: {path!r}")


def parse_plan(text):
    if not isinstance(text, str) or len(text) > 100_000:
        raise PolicyError("Submit plan Markdown of at most 100,000 characters.")
    doc, blockers, problems = PLAN.lint(text)
    if problems:
        raise PolicyError("\n".join(problems))
    if not doc["tasks"]:
        raise PolicyError("The plan must contain at least one task.")
    raw = json.loads(PLAN.fenced_blocks(text)[0][0])
    raw_tasks = raw if isinstance(raw, list) else raw["tasks"]
    for task, original in zip(doc["tasks"], raw_tasks):
        if not TASK_ID.fullmatch(task["id"]):
            raise PolicyError("Task IDs must use 1–64 letters, digits, underscores, or hyphens.")
        for path in task["writes"]:
            validate_write(path)
        if not task["dispatch"] and task["writes"]:
            raise PolicyError("Parent and human tasks must declare writes=[]. Delegate changes in a worktree.")
        review = original.get("review")
        if review is not None:
            if (not isinstance(review, str) or not PR_REF.fullmatch(review)
                    or task["writes"] or not task["dispatch"]):
                raise PolicyError("A review task needs review='owner/repo#N@SHA', writes=[], and dispatch enabled.")
            task["review"] = review.lower()
        task.update(blockers=sorted(blockers[task["id"]]), phase="pending")
    return doc["tasks"]


def require_plan(plan, approved=True):
    if not plan or (approved and not plan["approved"]):
        raise PolicyError("Submit a plan and get terminal approval for its revision first.")
    return plan


def task_by_id(plan, task_id):
    for task in plan["tasks"]:
        if task["id"] == task_id:
            return task
    raise PolicyError(f"Unknown task {task_id!r}.")


def ready(plan, task):
    return task["phase"] == "pending" and all(
        task_by_id(plan, blocker)["phase"] == "verified" for blocker in task["blockers"]
    )


def ordered_tasks(plan, roots):
    visited = set()

    def visit(task):
        if task["id"] in visited:
            return
        visited.add(task["id"])
        for blocker in task["blockers"]:
            yield from visit(task_by_id(plan, blocker))
        yield task

    for task in roots:
        yield from visit(task)


def changed_paths(worktree, base):
    changes = git(worktree, "diff", "--name-only", "--no-renames", "-z", base, "--")
    untracked = git(worktree, "ls-files", "--others", "--exclude-standard", "-z")
    return {os.fsdecode(path) for path in (changes + untracked).split(b"\0") if path}


def in_scope(path, writes):
    return any(path.startswith(write) if write.endswith("/") else path == write for write in writes)


def new_worktree(project, base, dependencies):
    path = project.worktrees / uuid.uuid4().hex
    git(project.root, "worktree", "add", "--detach", str(path), base)
    try:
        for commit in dependencies:
            git(path, "cherry-pick", "--allow-empty", "--keep-redundant-commits", commit)
    except (PolicyError, subprocess.TimeoutExpired) as error:
        raise PolicyError(f"Could not apply dependencies in {path}: {error}") from error
    return path, revision(path)


class Project:
    def __init__(self, config):
        settings = json.loads(Path(config).read_text())
        self.root = Path(settings["root"])
        self.data = Path(settings["data"])
        self.worktrees = self.data / "worktrees"
        self.pool = settings["pool"]
        self.worktrees.mkdir(parents=True, mode=0o700, exist_ok=True)

    @contextlib.contextmanager
    def transaction(self):
        database = self.data / "state.sqlite3"
        descriptor = os.open(database, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(descriptor)
        with contextlib.closing(sqlite3.connect(database, timeout=5)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS plans (session TEXT PRIMARY KEY, value TEXT)")
                db.execute("""CREATE TABLE IF NOT EXISTS reviews (
                    sequence INTEGER PRIMARY KEY, agent TEXT UNIQUE, target TEXT, verdict TEXT
                )""")
                yield db

    @staticmethod
    def load(db, session):
        row = db.execute("SELECT value FROM plans WHERE session=?", (session,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def save(db, session, plan):
        db.execute("INSERT OR REPLACE INTO plans VALUES (?, ?)", (session, json.dumps(plan)))

    def submit(self, session, text):
        tasks = parse_plan(text)
        with self.transaction() as db:
            plan = self.load(db, session)
            digest = hashlib.sha256(text.encode()).hexdigest()
            if plan and digest == plan["digest"]:
                return plan
            if plan and any(t["phase"] != "pending" for t in plan["tasks"]):
                raise PolicyError("This session already started work. Submit a replacement in a new session.")
            plan = {"digest": digest, "approved": False, "markdown": text,
                    "base": revision(self.root), "tasks": tasks}
            self.save(db, session, plan)
            return plan

    def approve(self, session, digest):
        with self.transaction() as db:
            plan = require_plan(self.load(db, session), approved=False)
            if digest != plan["digest"]:
                raise PolicyError("That digest does not match the submitted plan revision.")
            if not plan["approved"] and revision(self.root) != plan["base"]:
                raise PolicyError("The checkout advanced after submission. Submit a fresh plan in a new session.")
            plan["approved"] = True
            self.save(db, session, plan)

    def status(self, session):
        with self.transaction() as db:
            return self.load(db, session)

    def reserve(self, session, task_id, call_id, role):
        with self.transaction() as db:
            plan = require_plan(self.load(db, session))
            if plan.get("paused"):
                raise PolicyError("The plan is paused. Resume it from the terminal before dispatching.")
            task = task_by_id(plan, task_id)
            expected = REVIEWER if task.get("review") else EXECUTOR
            if role != expected or not task["dispatch"]:
                raise PolicyError(f"Task {task_id} does not allow dispatch as {role!r}.")
            if task.get("call_id") == call_id and task["phase"] == "reserved":
                return task
            if not ready(plan, task):
                raise PolicyError(f"Task {task_id} is already claimed or its dependencies are incomplete.")
            active = sum(t["phase"] in {"reserved", "running"} for t in plan["tasks"])
            if active >= self.pool:
                raise PolicyError(f"The executor pool is full ({self.pool} active).")
            if task.get("review"):
                base = PR_REF.fullmatch(task["review"])[3]
                worktree, start = new_worktree(self, revision(self.root, base), [])
            else:
                dependencies = ordered_tasks(plan, [task_by_id(plan, t) for t in task["blockers"]])
                commits = [dep["commit"] for dep in dependencies if dep.get("commit")]
                worktree, start = new_worktree(self, plan["base"], commits)
            task.update(phase="reserved", call_id=call_id, worktree=str(worktree), start=start)
            self.save(db, session, plan)
            return task

    def bind(self, session, call_id, agent, failed=False):
        with self.transaction() as db:
            plan = self.load(db, session)
            if not plan:
                return
            task = next((t for t in plan["tasks"] if t.get("call_id") == call_id), None)
            if not task or task["phase"] != "reserved":
                return
            if failed:
                task["phase"] = "pending"
                for field in ("call_id", "worktree", "start"):
                    task.pop(field, None)
            elif agent and not any(t.get("agent") == agent for t in plan["tasks"]):
                self.assign_agent(db, plan, task, agent)
            else:
                return
            self.save(db, session, plan)

    def assign_agent(self, db, plan, task, agent):
        task.update(agent=agent, phase="running")
        stopped = plan.get("early_stops", {}).pop(agent, None)
        if stopped:
            self.finish(db, task, agent, stopped)

    def reconcile(self, session, task_id, agent, failed):
        with self.transaction() as db:
            plan = require_plan(self.load(db, session))
            task = task_by_id(plan, task_id)
            if failed and task["phase"] in {"reserved", "running"}:
                task.update(phase="failed", report="Terminal reconciliation confirmed the dispatch ended.")
            elif agent and task["phase"] == "reserved" and not any(
                other.get("agent") == agent for other in plan["tasks"]
            ):
                self.assign_agent(db, plan, task, agent)
            else:
                raise PolicyError("This task cannot be reconciled in its present state.")
            self.save(db, session, plan)

    def retry(self, session, task_id):
        with self.transaction() as db:
            plan = require_plan(self.load(db, session))
            task = task_by_id(plan, task_id)
            if task["phase"] != "failed":
                raise PolicyError("Only failed tasks may be retried. Resolve an uncertain spawn before retrying.")
            for field in ("call_id", "agent", "report", "worktree", "start"):
                task.pop(field, None)
            task["phase"] = "pending"
            self.save(db, session, plan)

    def stop_agent(self, session, agent, role, text):
        if role not in {EXECUTOR, REVIEWER}:
            return
        with self.transaction() as db:
            plan = self.load(db, session)
            if not plan:
                return
            task = next((t for t in plan["tasks"] if t.get("agent") == agent), None)
            report = {"role": role, "text": (text or "")[-16000:]}
            if task and task["phase"] == "running":
                self.finish(db, task, agent, report)
            elif task is None and any(t["phase"] == "reserved" for t in plan["tasks"]):
                plan.setdefault("early_stops", {})[agent] = report
            else:
                return
            self.save(db, session, plan)

    @staticmethod
    def finish(db, task, agent, report):
        text = report["text"]
        task.update(phase="failed", report=text)
        if task.get("review"):
            verdict = VERDICT.find_verdict(text)
            if report["role"] != REVIEWER or not verdict:
                return
            kind, match = verdict
            if kind == "ABSTAIN":
                return
            target = f"{match[2].lower()}#{int(match[3])}@{match[4].lower()}"
            if target != task["review"]:
                return
            db.execute("INSERT OR IGNORE INTO reviews (agent, target, verdict) VALUES (?, ?, ?)",
                       (agent, target, kind))
            if kind == "APPROVE":
                task["phase"] = "reported"
        elif report["role"] == EXECUTOR and text.rstrip().splitlines()[-1:] == ["HARNESS-RESULT: PASS"]:
            task["phase"] = "reported"

    def verify(self, session, task_id, evidence, passed):
        if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 4000:
            raise PolicyError("Include specific acceptance-check evidence (up to 4,000 characters).")
        with self.transaction() as db:
            plan = require_plan(self.load(db, session))
            task = task_by_id(plan, task_id)
            if task["phase"] == "verified" and passed:
                return task
            if task["phase"] != "reported" and (task["dispatch"] or not ready(plan, task)):
                raise PolicyError("The task has no passing report or its dependencies are incomplete.")
            if passed and task.get("worktree"):
                worktree, start = Path(task["worktree"]), task["start"]
                if revision(worktree) != start:
                    raise PolicyError("The task changed its checkout HEAD. Leave edits uncommitted for verification.")
                changes = changed_paths(worktree, start)
                outside = sorted(path for path in changes if not in_scope(path, task["writes"]))
                if outside:
                    raise PolicyError("Changes outside the approved task scope: " + ", ".join(outside))
                if changes:
                    git(worktree, "add", "-A", "--", ".")
                    tree = git(worktree, "write-tree").decode().strip()
                    commit = git(worktree, "commit-tree", tree, "-p", start,
                                 data=f"Harness task {task_id}: {task['subject']}\n".encode()).decode().strip()
                    git(worktree, "update-ref", f"refs/codex-harness/{worktree.name}", commit)
                    task["commit"] = commit
            task.update(phase="verified" if passed else "failed", evidence=evidence)
            self.save(db, session, plan)
            return task

    def approved_review(self, target):
        with self.transaction() as db:
            latest = db.execute("SELECT verdict FROM reviews WHERE target=? ORDER BY sequence DESC LIMIT 1",
                                (target,)).fetchone()
            return latest == ("APPROVE",)

    def assemble(self, session):
        with self.transaction() as db:
            plan = require_plan(self.load(db, session))
            if any(task["phase"] != "verified" for task in plan["tasks"]):
                raise PolicyError("Verify all tasks before assembling changes.")
            commits = [task["commit"] for task in ordered_tasks(plan, plan["tasks"]) if task.get("commit")]
            worktree, head = new_worktree(self, plan["base"], commits)
            return {"worktree": str(worktree), "head": head, "base": plan["base"]}
