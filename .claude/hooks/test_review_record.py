import importlib.util, json, os, re, shutil, subprocess, sys, tempfile, threading, unittest
from pathlib import Path
from unittest import mock

HOME = os.path.expanduser("~")
HOOK = str(Path(__file__).resolve().parent / "review-record.py")  # the worktree copy
SHA = "ABCDEF0123456789abcdef0123456789ABCDEF01"  # 40 hex, mixed case
SHA_LOWER = SHA.lower()
TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def verdict_text(verdict="APPROVE", repo="Acme/Widget", pr=42, sha=SHA):
    return "Looks fine.\nREVIEW-VERDICT: %s %s#%d@%s" % (verdict, repo, pr, sha)


DIAG_SPEC = "\n".join(["## Root cause", "Drops a token.", "", "## Fix spec", "Keep it.", "",
                       "## Checks", "- pytest -q", "", "DIAGNOSIS-VERDICT: SPEC"])


def assistant_text(text):
    return {"type": "assistant", "message": {"role": "assistant",
                                             "content": [{"type": "text", "text": text}]}}


class T(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.log = os.path.join(self.root, "review-record.log")
        self.prlog = os.path.join(self.root, "state", "pr-reviews.jsonl")
        self.tg_dir = os.path.join(self.root, "task-gate")  # empty unless a test writes state

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _run(self, raw):
        """Run the hook with raw stdin (str or bytes). Returns stdout text; asserts exit 0."""
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        e = dict(os.environ)
        e["REVIEW_RECORD_LOG"] = self.log
        e["PR_REVIEWS_LOG"] = self.prlog
        e["TASK_GATE_STATE_DIR"] = self.tg_dir  # isolated from the live task-gate state
        r = subprocess.run([sys.executable, "-I", HOOK], input=raw, capture_output=True, env=e)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        return r.stdout.decode("utf-8")

    def hook(self, **fields):
        p = {"hook_event_name": "SubagentStop", "agent_type": "reviewer",
             "agent_id": "agent-1", "session_id": "sess-1", "stop_hook_active": False}
        p.update(fields)
        return self._run(json.dumps(p))

    def task_gate_state(self, agent_id, metadata, sid="sess-1"):
        """A task-gate state file whose one task carries agent_id and metadata."""
        os.makedirs(self.tg_dir, exist_ok=True)
        with open(os.path.join(self.tg_dir, sid + ".json"), "w", encoding="utf-8") as f:
            json.dump({"_agents": {}, "3": {"status": "in_progress", "agent_id": agent_id,
                                            "metadata": metadata}}, f)

    def records(self):
        if not os.path.exists(self.prlog):
            return []
        with open(self.prlog, encoding="utf-8") as f:
            return [json.loads(x) for x in f.read().splitlines()]

    def log_lines(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(x) for x in f.read().splitlines()]

    def transcript(self, entries):
        path = os.path.join(self.root, "agent.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        return path

    # 1
    def test_01_approve_via_last_assistant_message(self):
        out = self.hook(last_assistant_message=verdict_text("APPROVE"))
        self.assertEqual(out, "")
        recs = self.records()
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["repo"], "acme/widget")
        self.assertIs(type(rec["pr"]), int)
        self.assertEqual(rec["pr"], 42)
        self.assertEqual(rec["sha"], SHA_LOWER)
        self.assertEqual(rec["verdict"], "APPROVE")
        self.assertEqual(rec["agent_type"], "reviewer")
        self.assertEqual(rec["agent_id"], "agent-1")
        self.assertEqual(rec["session_id"], "sess-1")
        self.assertRegex(rec["ts"], TS)
        self.assertEqual(set(rec), {"ts", "repo", "pr", "sha", "verdict", "agent_type",
                                    "agent_id", "session_id"})

    # 2
    def test_02_approve_via_transcript_fallback(self):
        path = self.transcript([
            {"type": "user", "message": {"role": "user", "content": "review PR 42"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "gh pr view"}}]}},
            assistant_text(verdict_text("APPROVE")),
        ])
        out = self.hook(agent_transcript_path=path)
        self.assertEqual(out, "")
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["verdict"], "APPROVE")
        self.assertEqual(recs[0]["repo"], "acme/widget")
        self.assertEqual(recs[0]["sha"], SHA_LOWER)

    def test_02b_transcript_plain_string_content_counts_as_text(self):
        path = self.transcript([
            {"type": "assistant", "message": {"role": "assistant", "content": verdict_text("CHANGES")}},
        ])
        self.assertEqual(self.hook(agent_transcript_path=path), "")
        self.assertEqual(self.records()[0]["verdict"], "CHANGES")

    # 3
    def test_03_changes_recorded_as_changes(self):
        self.assertEqual(self.hook(last_assistant_message=verdict_text("CHANGES", pr=7)), "")
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["verdict"], "CHANGES")
        self.assertEqual(recs[0]["pr"], 7)

    # 4
    def test_04_non_reviewer_ignored(self):
        out = self.hook(agent_type="executor", last_assistant_message=verdict_text("APPROVE"))
        self.assertEqual(out, "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    def test_04b_missing_agent_type_ignored(self):
        p = {"hook_event_name": "SubagentStop", "last_assistant_message": verdict_text("APPROVE")}
        self.assertEqual(self._run(json.dumps(p)), "")
        self.assertEqual(self.records(), [])

    # 5
    def test_05_reviewer_type_records_each_review_run(self):
        self.assertEqual(self.hook(agent_type="reviewer", last_assistant_message=verdict_text("APPROVE", pr=1)), "")
        self.assertEqual(self.hook(agent_type="reviewer", last_assistant_message=verdict_text("APPROVE", pr=2)), "")
        recs = self.records()
        self.assertEqual([r["agent_type"] for r in recs], ["reviewer", "reviewer"])
        self.assertEqual([r["pr"] for r in recs], [1, 2])

    # the old per-agent type names are not reviewers any more
    def test_05a_retired_type_names_ignored(self):
        for t in ("pr-reviewer-2", "opus-reviewer", "diagnoser-1"):
            self.assertEqual(self.hook(agent_type=t, last_assistant_message=verdict_text("APPROVE")), "", t)
        self.assertEqual(self.records(), [])

    def test_05b_review_run_by_brief_is_reviewed(self):
        path = self.transcript([{"type": "user", "message": {"role": "user", "content": "MODE: review\n\nReview it."}}])
        out = self.hook(agent_transcript_path=path, last_assistant_message=verdict_text("APPROVE"))
        self.assertEqual(out, "")
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.log_lines()[-1]["outcome"], "recorded")

    # a reviewer run is always a review, whatever its brief says: a diagnose brief does not skip it
    def test_05c_reviewer_diagnose_brief_handled_as_review(self):
        path = self.transcript([{"type": "user", "message": {"role": "user", "content": "MODE: diagnose\n\nWhy?"}}])
        out = self.hook(agent_transcript_path=path, last_assistant_message=DIAG_SPEC)
        self.assertIn("REVIEW-VERDICT", json.loads(out)["reason"])
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "blocked")

    def test_05d_reviewer_diagnose_brief_after_naming_intro_handled_as_review(self):
        intro = ('You are Priya Sharma, the engineer assigned to this task. Start your final report with '
                 '"Priya Sharma here:".\n\n')
        path = self.transcript([{"type": "user", "message": {"role": "user", "content": intro + "MODE: diagnose\n\nWhy?"}}])
        out = self.hook(agent_transcript_path=path, last_assistant_message="No verdict here.")
        self.assertIn("REVIEW-VERDICT", json.loads(out)["reason"])
        self.assertEqual(self.log_lines()[-1]["outcome"], "blocked")

    def test_05e_reviewer_with_task_gate_diagnose_entry_handled_as_review(self):
        self.task_gate_state("agent-1", {"diagnoses": "2"})
        out = self.hook(last_assistant_message="No verdict here.")
        self.assertIn("REVIEW-VERDICT", json.loads(out)["reason"])
        self.assertEqual(self.log_lines()[-1]["outcome"], "blocked")

    def test_05f_reviewer_with_only_diagnosis_verdict_is_not_a_diagnosis(self):
        out = self.hook(last_assistant_message=DIAG_SPEC)
        self.assertIn("REVIEW-VERDICT", json.loads(out)["reason"])
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "blocked")

    # a reviewer run with a REVIEW-VERDICT is recorded as a review even when its prompt says MODE: diagnose
    def test_05i_reviewer_review_verdict_with_diagnose_brief_recorded_as_review(self):
        path = self.transcript([{"type": "user", "message": {"role": "user", "content": "MODE: diagnose\n\nWhy?"}}])
        self.assertEqual(self.hook(agent_transcript_path=path, last_assistant_message=verdict_text("APPROVE")), "")
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["verdict"], "APPROVE")
        self.assertEqual(recs[0]["agent_type"], "reviewer")
        self.assertEqual(self.log_lines()[-1]["outcome"], "recorded")

    # a designer run is ignored by the review recorder: a design run and a diagnose run alike
    def test_05j_designer_design_run_ignored(self):
        path = self.transcript([{"type": "user", "message": {"role": "user", "content": "MODE: design\n\nDesign it."}}])
        out = self.hook(agent_type="designer", agent_transcript_path=path,
                        last_assistant_message=verdict_text("APPROVE"))
        self.assertEqual(out, "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    def test_05k_designer_diagnose_run_ignored(self):
        path = self.transcript([{"type": "user", "message": {"role": "user", "content": "MODE: diagnose\n\nWhy?"}}])
        out = self.hook(agent_type="designer", agent_transcript_path=path, last_assistant_message=DIAG_SPEC)
        self.assertEqual(out, "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    def test_05g_review_run_without_verdict_still_blocked(self):
        path = self.transcript([{"type": "user", "message": {"role": "user", "content": "MODE: review\n\nGo."}}])
        out = self.hook(agent_transcript_path=path, last_assistant_message="No verdict here.")
        self.assertIn("REVIEW-VERDICT", json.loads(out)["reason"])

    def test_05h_task_gate_entry_for_other_agent_is_not_diagnose(self):
        self.task_gate_state("agent-other", {"diagnoses": "2"})
        out = self.hook(last_assistant_message="No verdict here.")
        self.assertIn("REVIEW-VERDICT", json.loads(out)["reason"])

    # 6
    def test_06_last_verdict_line_wins(self):
        text = verdict_text("APPROVE", pr=10) + "\nREVIEW-VERDICT: CHANGES acme/widget#11@" + SHA
        self.assertEqual(self.hook(last_assistant_message=text), "")
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["verdict"], "CHANGES")
        self.assertEqual(recs[0]["pr"], 11)

    # 7
    def test_07_short_sha_blocks(self):
        short = SHA[:39]
        out = self.hook(last_assistant_message=verdict_text("APPROVE", sha=short))
        decision = json.loads(out)
        self.assertEqual(decision["decision"], "block")
        self.assertIn("REVIEW-VERDICT: APPROVE|CHANGES", decision["reason"])
        self.assertEqual(self.records(), [])

    # 8
    def test_08_short_sha_with_stop_hook_active_is_silent(self):
        out = self.hook(stop_hook_active=True, last_assistant_message=verdict_text("APPROVE", sha=SHA[:39]))
        self.assertEqual(out, "")
        self.assertEqual(self.records(), [])

    # 9
    def test_09_abstain_records_nothing(self):
        out = self.hook(last_assistant_message="Could not fetch the diff.\nREVIEW-VERDICT: ABSTAIN gh auth failed")
        self.assertEqual(out, "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "abstain")

    def test_09b_abstain_after_approve_wins(self):
        text = verdict_text("APPROVE") + "\nREVIEW-VERDICT: ABSTAIN changed my mind"
        self.assertEqual(self.hook(last_assistant_message=text), "")
        self.assertEqual(self.records(), [])

    # 10
    def test_10_garbage_stdin_fails_open(self):
        for raw in [b"not json", b"", b"\xff\xfe\x00bad", b"[1, 2]"]:
            self.assertEqual(self._run(raw), "", repr(raw))
        self.assertEqual(self.records(), [])

    def test_10b_utf8_bom_payload_accepted(self):
        p = {"hook_event_name": "SubagentStop", "agent_type": "reviewer",
             "last_assistant_message": verdict_text("APPROVE")}
        self.assertEqual(self._run(b"\xef\xbb\xbf" + json.dumps(p).encode("utf-8")), "")
        self.assertEqual(len(self.records()), 1)

    # 11
    def test_11_log_has_keys_not_message_text(self):
        marker = "SECRET-BODY-MARKER-4711"
        self.hook(last_assistant_message=marker + "\n" + verdict_text("APPROVE"))
        with open(self.log, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn(marker, raw)
        self.assertNotIn(SHA, raw)
        line = self.log_lines()[-1]
        self.assertIn("last_assistant_message", line["keys"])
        self.assertEqual(line["keys"], sorted(line["keys"]))
        self.assertEqual(line["agent_type"], "reviewer")
        self.assertEqual(line["hook_event_name"], "SubagentStop")
        self.assertEqual(line["outcome"], "recorded")
        self.assertRegex(line["ts"], TS)

    def test_11b_log_written_on_garbage_input(self):
        self._run(b"not json")
        line = self.log_lines()[-1]
        self.assertEqual(line["keys"], [])
        self.assertEqual(line["outcome"], "none")

    def test_11c_no_verdict_blocks_and_logs(self):
        out = self.hook(last_assistant_message="I looked at it, no verdict")
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertEqual(self.log_lines()[-1]["outcome"], "blocked")

    # 12: one review = one round. A mid-review pause (no verdict line) is not recorded, and the
    # final firing with the verdict records exactly one line.
    def test_12_mid_review_pause_then_final_records_one_round(self):
        out = self.hook(agent_id="run-A", last_assistant_message="Running the code-review skill now.")
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.hook(agent_id="run-A", stop_hook_active=True,
                                   last_assistant_message=verdict_text("APPROVE")), "")
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["verdict"], "APPROVE")
        self.assertEqual(recs[0]["agent_id"], "run-A")

    # 13: the same reviewer run fires twice with an APPROVE: still one line; the later verdict wins.
    def test_13_same_run_two_approve_firings_record_one_line(self):
        self.assertEqual(self.hook(agent_id="run-B", last_assistant_message=verdict_text("APPROVE")), "")
        self.assertEqual(self.hook(agent_id="run-B", last_assistant_message=verdict_text("APPROVE")), "")
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["agent_id"], "run-B")

    # Stricter than the gist: a CHANGES line is never collapsed, so a same-run CHANGES round still
    # counts toward the 3-round cap, and the run's later APPROVE is kept as a second line.
    def test_13b_same_run_changes_then_approve_keeps_both_lines(self):
        self.hook(agent_id="run-C", last_assistant_message=verdict_text("CHANGES"))
        self.hook(agent_id="run-C", last_assistant_message=verdict_text("APPROVE"))
        recs = self.records()
        self.assertEqual([r["verdict"] for r in recs], ["CHANGES", "APPROVE"])

    def test_13c_same_run_repeated_changes_both_count(self):
        self.hook(agent_id="run-D", last_assistant_message=verdict_text("CHANGES", pr=5))
        self.hook(agent_id="run-E", last_assistant_message=verdict_text("CHANGES", pr=6))
        self.hook(agent_id="run-D", last_assistant_message=verdict_text("CHANGES", pr=5))
        self.assertEqual(sorted((r["agent_id"], r["pr"]) for r in self.records()),
                         [("run-D", 5), ("run-D", 5), ("run-E", 6)])

    def test_13d_approve_then_changes_same_run_replaces_to_one_changes_line(self):
        self.hook(agent_id="run-F", last_assistant_message=verdict_text("APPROVE"))
        self.hook(agent_id="run-F", last_assistant_message=verdict_text("CHANGES"))
        recs = self.records()
        self.assertEqual([r["verdict"] for r in recs], ["CHANGES"])

    # 14: genuinely new reviews still count: a new agent run on the same head, and a new head
    # sha from the same agent run.
    def test_14_new_agent_run_same_sha_counts(self):
        self.hook(agent_id="run-G", last_assistant_message=verdict_text("CHANGES"))
        self.hook(agent_id="run-H", last_assistant_message=verdict_text("CHANGES"))
        self.assertEqual([r["agent_id"] for r in self.records()], ["run-G", "run-H"])

    def test_14b_same_run_new_head_sha_counts(self):
        new_sha = "1" * 40
        self.hook(agent_id="run-I", last_assistant_message=verdict_text("CHANGES"))
        self.hook(agent_id="run-I", last_assistant_message=verdict_text("APPROVE", sha=new_sha))
        recs = self.records()
        self.assertEqual(len(recs), 2)
        self.assertEqual([r["sha"] for r in recs], [SHA_LOWER, new_sha])

    def test_14c_missing_agent_id_still_appends(self):
        p = {"hook_event_name": "SubagentStop", "agent_type": "reviewer",
             "last_assistant_message": verdict_text("CHANGES")}
        self._run(json.dumps(p))
        self._run(json.dumps(p))
        self.assertEqual(len(self.records()), 2)


def load_hook():
    """The hook module loaded in-process, so tests can drive record_verdict with threads."""
    spec = importlib.util.spec_from_file_location("review_record_under_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LockAndOrderTests(unittest.TestCase):
    """Locking of the PR reviews log and the order rule for a replaced same-run APPROVE."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.prlog = os.path.join(self.root, "state", "pr-reviews.jsonl")
        self.mod = load_hook()
        patcher = mock.patch.object(self.mod, "PR_REVIEWS", self.prlog)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def match(self, verdict, pr=42, sha=SHA):
        return self.mod.VERDICT_RE.search(verdict_text(verdict, pr=pr, sha=sha))

    def record(self, agent_id, verdict, pr=42, sha=SHA):
        p = {"agent_id": agent_id, "session_id": "sess-L"}
        self.mod.record_verdict(p, verdict, self.match(verdict, pr=pr, sha=sha), "reviewer")

    def lines(self):
        with open(self.prlog, encoding="utf-8") as f:
            return [json.loads(x) for x in f.read().splitlines() if x]

    def test_concurrent_records_lose_no_line(self):
        os.makedirs(os.path.dirname(self.prlog), exist_ok=True)
        self.record("seed", "APPROVE", pr=8)
        errors = []

        def changes_worker(i):
            try:
                for j in range(5):
                    self.record("c-%d-%d" % (i, j), "CHANGES", pr=7)
            except Exception as e:  # surfaced by the assertion below
                errors.append(e)

        def approve_worker():
            try:
                for _ in range(30):
                    self.record("rw", "APPROVE", pr=8)  # repeat firings rewrite the file
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=changes_worker, args=(i,)) for i in range(4)]
        threads += [threading.Thread(target=approve_worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        recs = self.lines()
        changes = sorted(r["agent_id"] for r in recs if r["verdict"] == "CHANGES")
        self.assertEqual(changes, sorted("c-%d-%d" % (i, j) for i in range(4) for j in range(5)))
        self.assertEqual(sorted(r["agent_id"] for r in recs if r["verdict"] == "APPROVE"), ["rw", "seed"])

    def test_rewrite_never_drops_another_runs_changes(self):
        self.record("run-A", "CHANGES", pr=5)
        self.record("run-B", "APPROVE", pr=5)
        self.record("run-B", "APPROVE", pr=5)
        self.assertEqual([(r["agent_id"], r["verdict"]) for r in self.lines()],
                         [("run-A", "CHANGES"), ("run-B", "APPROVE")])

    def test_repeat_approve_keeps_position_before_later_changes(self):
        # run-P approves the head, run-Q then requests CHANGES on the same head. A repeat firing
        # of run-P must not move its APPROVE past that CHANGES (the latest verdict must stay CHANGES).
        self.record("run-P", "APPROVE", pr=9)
        self.record("run-Q", "CHANGES", pr=9)
        self.record("run-P", "APPROVE", pr=9)
        self.assertEqual([(r["agent_id"], r["verdict"]) for r in self.lines()],
                         [("run-P", "APPROVE"), ("run-Q", "CHANGES")])

    def test_repeat_approve_moves_to_end_without_later_changes(self):
        self.record("run-R", "APPROVE", pr=10)
        self.record("run-S", "APPROVE", pr=11)
        self.record("run-R", "APPROVE", pr=10)
        self.assertEqual([r["agent_id"] for r in self.lines()], ["run-S", "run-R"])

    def test_lock_timeout_appends_plain_line(self):
        if self.mod.fcntl is None:
            self.skipTest("no fcntl on this platform")
        self.record("run-T", "APPROVE", pr=12)
        holder = open(self.prlog + ".lock", "a+", encoding="utf-8")
        self.addCleanup(holder.close)
        self.mod.fcntl.flock(holder.fileno(), self.mod.fcntl.LOCK_EX)
        with mock.patch.object(self.mod, "LOCK_TIMEOUT_SECONDS", 0.2):
            self.record("run-T", "APPROVE", pr=12)
        # The rewrite could not take the lock, so the repeat firing was appended, not rewritten.
        self.assertEqual([(r["agent_id"], r["verdict"]) for r in self.lines()],
                         [("run-T", "APPROVE"), ("run-T", "APPROVE")])


if __name__ == "__main__":
    unittest.main()
