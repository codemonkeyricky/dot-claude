# Codex CLI harness

The harness runs in an ordinary Codex CLI session. Native hooks check task dispatch and tool calls. A local MCP server supplies the session's plan and task status. The parent coordinates work, executors make changes in linked Git worktrees, and the parent verifies their reports and diffs.

## Install

Use Python 3.11+, Git, and Codex CLI 0.173.0 on Linux or macOS. Install the GitHub CLI if you use the PR gate.

```sh
python3 tools/codex-harness/install.py /path/to/repo --dry-run
python3 tools/codex-harness/install.py /path/to/repo
```

The installer prints the launch command. Run it from the selected checkout. Trust the project and approve its harness hooks using `/hooks`. The command enables workspace writes, adds only the harness worktree directory as a writable root, and uses the native V1 subagent tools. If you change the launch settings, use that same tool path and keep the state directory outside writable roots.

The installation adds project-local Codex configuration, roles, and runtime files under `.codex/`. Treat the generated runtime and project paths as local setup. The installer preserves existing project configuration entries and supports `--pool`, `--executor-model`, and `--reviewer-model`. The pool defaults to four and the roles inherit the session model unless configured.

## Run a plan

Ask Codex to prepare a plan, submit it using `codex_harness.submit_plan`, and show you the plan with its session ID and digest. The plan Markdown uses the same fenced blocks as the Claude harness.

````markdown
```tasks
[
  {"id":"A","subject":"Update the parser","writes":["src/parser.py"]},
  {"id":"B","subject":"Update its docs","writes":["docs/parser.md"],"needs":{"A":"uses the updated parser"}}
]
```

```files
src/
  parser.py  [A]
docs/
  parser.md  [B]
```
````

Use concrete repo-relative file paths or directories ending in `/`. Overlapping writes create a dependency in plan order. Optional `dispatch: false` declares a parent or human task with `writes: []`.

From a second terminal in the same repo, check the proposed plan and approve the digest for work to begin.

```sh
python3 .codex/harness/harness.py status SESSION
python3 .codex/harness/harness.py approve SESSION DIGEST
```

Tell Codex to continue in the same session. The spawn hook accepts messages that start with `task #ID`. It creates the task's worktree, applies verified prerequisite changes, and adds the worktree path to the brief. The worker leaves changes uncommitted. The parent inspects the diff and check results, then calls `verify_task` with the evidence. The task service checks the changed paths before making the changes available to dependents.

After all tasks are verified, assemble the changes into a final worktree.

```sh
python3 .codex/harness/harness.py assemble SESSION
```

The command prints the assembled worktree path, starting SHA, and final commit. Inspect and integrate that commit using your regular Git workflow. Task worktrees and their evidence stay on disk for inspection.

## Review and recovery

- For a PR review, use a task with `writes: []` and `review: "owner/repo#123@<40-character SHA>"`. Fetch the PR commit before dispatch. The reviewer gets the exact commit in its own worktree. Use a separate plan for PR review after integrating and pushing implementation changes. The hook records its verdict for that PR and SHA. A newer `CHANGES` verdict supersedes approval for the same head.
- The shell hook requires draft creation and checks the current head before a covered `gh pr ready NUMBER` call. Use the PR number in the configured checkout. The server-side head can change between the lookup and the ready operation.
- Use `pause SESSION` to suspend new dispatch and stop nudges, and `resume SESSION` to re-enable them. Retry a failed task with `retry SESSION TASK`.
- If a spawn errors or is interrupted before Codex delivers a definitive lifecycle event, inspect the Codex session and run `reconcile SESSION TASK --agent AGENT_ID` to link the known worker. Use `reconcile SESSION TASK --failed` after confirming the worker never started or has stopped, then retry if appropriate.
- Use `git worktree list` to find retained worktrees. After you have integrated or saved their changes, remove them with Git as you would any linked worktree. The verified commits also have local refs under `refs/codex-harness/`.

Subagents inherit the parent sandbox. The hooks enforce the workflow on covered native tool calls, route executor shell commands into worktrees by default, and validate the diff before verification. Arbitrary executor shell commands and scripts can still reach the other paths the shared sandbox permits.

## Tests

```sh
python3 -m pytest -q tools/codex-harness .claude/hooks
```
