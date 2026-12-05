import json, os, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

HOOK = str(Path(__file__).resolve().parent / "diagnose-record.py")  # the worktree copy
TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
DIAGNOSE_PROMPT = "MODE: diagnose\n\nFind the root cause of the failing parser test."
REVIEW_PROMPT = "MODE: review\n\nReview PR acme/widget#42 at the given head."
INTRO = ('You are Priya Sharma, the engineer assigned to this task. Start your final report with '
         '"Priya Sharma here:".\n\n')


def good_spec(verdict="DIAGNOSIS-VERDICT: SPEC"):
    return "\n".join([
        "## Root cause",
        "The parser drops the last token.",
        "",
        "## Fix spec",
        "Keep the final token in parse().",
        "",
        "## Checks",
        "- pytest -q tests/test_parser.py",
        "",
        verdict,
    ])


def assistant_text(text):
    return {"type": "assistant", "message": {"role": "assistant",
                                             "content": [{"type": "text", "text": text}]}}


def user_text(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def code_block(n):
    return "```python\n" + "\n".join("x = %d" % i for i in range(n)) + "\n```"


class T(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.log = os.path.join(self.root, "diagnose-record.log")
        self.diagnoses = os.path.join(self.root, "state", "diagnoses.jsonl")
        self.tg_dir = os.path.join(self.root, "task-gate")  # empty unless a test writes state

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _run(self, raw):
        """Run the hook with raw stdin (str or bytes). Returns stdout text; asserts exit 0."""
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        e = dict(os.environ)
        e["DIAGNOSE_RECORD_LOG"] = self.log
        e["DIAGNOSES_LOG"] = self.diagnoses
        e["TASK_GATE_STATE_DIR"] = self.tg_dir  # isolated from the live task-gate state
        r = subprocess.run([sys.executable, "-I", HOOK], input=raw, capture_output=True, env=e)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        return r.stdout.decode("utf-8")

    def transcript(self, prompt, reply=None):
        """Agent transcript with one user prompt and, when given, one assistant reply."""
        path = os.path.join(self.root, "agent.jsonl")
        entries = [user_text(prompt)] + ([assistant_text(reply)] if reply is not None else [])
        with open(path, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        return path

    def task_gate_state(self, agent_id, metadata, sid="sess-1"):
        """A task-gate state file whose one task carries agent_id and metadata."""
        os.makedirs(self.tg_dir, exist_ok=True)
        with open(os.path.join(self.tg_dir, sid + ".json"), "w", encoding="utf-8") as f:
            json.dump({"_agents": {}, "3": {"status": "in_progress", "agent_id": agent_id,
                                            "metadata": metadata}}, f)

    def hook(self, **fields):
        """A designer SubagentStop payload. Unless given, its transcript opens with MODE: diagnose
        (a diagnose run by the brief route)."""
        p = {"hook_event_name": "SubagentStop", "agent_type": "designer",
             "agent_id": "agent-1", "session_id": "sess-1", "stop_hook_active": False}
        if "agent_transcript_path" not in fields:
            p["agent_transcript_path"] = self.transcript(DIAGNOSE_PROMPT)
        p.update(fields)
        return self._run(json.dumps(p))

    def records(self):
        if not os.path.exists(self.diagnoses):
            return []
        with open(self.diagnoses, encoding="utf-8") as f:
            return [json.loads(x) for x in f.read().splitlines()]

    def log_lines(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(x) for x in f.read().splitlines()]

    def block_reason(self, out):
        decision = json.loads(out)
        self.assertEqual(decision["decision"], "block")
        return decision["reason"]

    # non-designer is ignored, even with a bad report
    def test_01_non_designer_ignored(self):
        out = self.hook(agent_type="executor", last_assistant_message="no headings at all")
        self.assertEqual(out, "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    def test_01b_missing_agent_type_ignored(self):
        p = {"hook_event_name": "SubagentStop", "last_assistant_message": "no headings"}
        self.assertEqual(self._run(json.dumps(p)), "")
        self.assertEqual(self.records(), [])
        self.assertFalse(os.path.exists(self.log) and any(
            x["outcome"] != "ignored" for x in self.log_lines()))

    # a reviewer's review run is not a diagnosis, even when its report would fail the format
    def test_01c_reviewer_review_run_ignored(self):
        p = {"agent_type": "reviewer", "agent_transcript_path": self.transcript(REVIEW_PROMPT),
             "last_assistant_message": "Looks fine.\nREVIEW-VERDICT: APPROVE acme/widget#42@"
                                       + "a" * 40}
        self.assertEqual(self.hook(**p), "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    # a reviewer run that ends only in DIAGNOSIS-VERDICT is not a diagnosis, even with a diagnose brief
    def test_01d_reviewer_run_with_only_diagnosis_verdict_not_recorded(self):
        for path in (self.transcript(DIAGNOSE_PROMPT), self.transcript("Check the parser.")):
            out = self.hook(agent_type="reviewer", agent_transcript_path=path, last_assistant_message=good_spec())
            self.assertEqual(out, "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    # a reviewer run with a bad report is not flagged here: the review recorder owns it
    def test_01e_reviewer_run_with_bad_report_not_blocked(self):
        out = self.hook(agent_type="reviewer", last_assistant_message="## Root cause\nno verdict")
        self.assertEqual(out, "")
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    # a designer design run (not MODE: diagnose, no diagnoses task) is ignored, even with a bad report
    def test_01f_designer_design_run_ignored(self):
        path = self.transcript("MODE: design\n\nDesign a card layout for the session list.")
        out = self.hook(agent_transcript_path=path, last_assistant_message="## Design\nno verdict")
        self.assertEqual(out, "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    # a designer diagnose run with a bad report is flagged
    def test_01g_designer_diagnose_run_bad_format_blocked(self):
        path = self.transcript(DIAGNOSE_PROMPT)
        reason = self.block_reason(self.hook(agent_transcript_path=path, last_assistant_message="## Root cause\nno verdict"))
        self.assertIn("## Fix spec", reason)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "blocked")

    # good spec passes and logs one line
    def test_02_good_spec_passes_and_logs(self):
        out = self.hook(last_assistant_message=good_spec())
        self.assertEqual(out, "")
        recs = self.records()
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(set(rec), {"kind", "ts", "session_id", "agent_id", "agent_type",
                                    "verdict", "chars"})
        self.assertEqual(rec["kind"], "diagnosis-spec")
        self.assertRegex(rec["ts"], TS)
        self.assertEqual(rec["session_id"], "sess-1")
        self.assertEqual(rec["agent_id"], "agent-1")
        self.assertEqual(rec["agent_type"], "designer")
        self.assertEqual(rec["verdict"], "SPEC")
        self.assertEqual(rec["chars"], len(good_spec()))
        self.assertEqual(self.log_lines()[-1]["outcome"], "recorded")

    def test_02b_needs_user_verdict_logged(self):
        out = self.hook(last_assistant_message=good_spec("DIAGNOSIS-VERDICT: NEEDS-USER"))
        self.assertEqual(out, "")
        self.assertEqual(self.records()[0]["verdict"], "NEEDS-USER")

    # the three detection routes: each makes a reviewer run a diagnose run that this hook enforces
    def test_02c_route_brief_transcript_fallback(self):
        path = self.transcript(DIAGNOSE_PROMPT, reply=good_spec())
        self.assertEqual(self.hook(agent_transcript_path=path), "")
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.log_lines()[-1]["outcome"], "recorded")

    def test_02d_route_brief_after_naming_intro(self):
        path = self.transcript(INTRO + DIAGNOSE_PROMPT, reply=good_spec())
        self.assertEqual(self.hook(agent_transcript_path=path), "")
        self.assertEqual(len(self.records()), 1)

    def test_02e_route_task_gate_diagnose_task(self):
        self.task_gate_state("agent-1", {"diagnoses": "2"})
        path = self.transcript("Check the parser.")  # no MODE line: only the task-gate route applies
        out = self.hook(agent_transcript_path=path, last_assistant_message="## Root cause\nno verdict")
        reason = self.block_reason(out)
        self.assertIn("last non-empty line", reason)
        self.assertEqual(self.log_lines()[-1]["outcome"], "blocked")

    def test_02f_route_verdict_line_in_output(self):
        path = self.transcript("Check the parser.")
        self.assertEqual(self.hook(agent_transcript_path=path, last_assistant_message=good_spec()), "")
        self.assertEqual(len(self.records()), 1)

    def test_02g_task_gate_entry_for_another_agent_is_not_a_diagnosis(self):
        self.task_gate_state("agent-other", {"diagnoses": "2"})
        path = self.transcript("Check the parser.")
        out = self.hook(agent_transcript_path=path, last_assistant_message="## Root cause\nno verdict")
        self.assertEqual(out, "")
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    def test_02h_task_gate_entry_without_diagnoses_is_not_a_diagnosis(self):
        self.task_gate_state("agent-1", {"escalate_reason": "x"})
        path = self.transcript("Check the parser.")
        self.assertEqual(self.hook(agent_transcript_path=path, last_assistant_message="## Root cause\nno verdict"), "")
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    def test_02i_review_verdict_with_diagnose_text_stays_a_review_run(self):
        path = self.transcript("Check the parser.")
        text = good_spec() + "\nREVIEW-VERDICT: APPROVE acme/widget#42@" + "a" * 40
        self.assertEqual(self.hook(agent_transcript_path=path, last_assistant_message=text), "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "ignored")

    # missing heading blocks
    def test_03_missing_heading_blocks(self):
        text = good_spec().replace("## Checks", "## Check list")
        reason = self.block_reason(self.hook(last_assistant_message=text))
        self.assertIn("## Checks", reason)
        self.assertIn("## Root cause", reason)  # restates the required format
        self.assertIn("DIAGNOSIS-VERDICT: SPEC", reason)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "blocked")

    def test_03b_heading_must_be_its_own_line(self):
        text = good_spec().replace("## Fix spec", "Text ## Fix spec")
        reason = self.block_reason(self.hook(last_assistant_message=text))
        self.assertIn("## Fix spec", reason)

    # bad last line blocks
    def test_04_bad_last_line_blocks(self):
        text = good_spec() + "\nThanks for reading."
        reason = self.block_reason(self.hook(last_assistant_message=text))
        self.assertIn("last non-empty line", reason)
        self.assertEqual(self.records(), [])

    def test_04b_verdict_not_last_blocks(self):
        text = good_spec() + "\nDIAGNOSIS-VERDICT: SPEC extra"
        self.block_reason(self.hook(last_assistant_message=text))
        self.assertEqual(self.records(), [])

    # > 8000 chars blocks
    def test_05_over_8000_chars_blocks(self):
        text = good_spec().replace("The parser drops the last token.",
                                   "The parser drops the last token. " + "x" * 8000)
        self.assertGreater(len(text), 8000)
        reason = self.block_reason(self.hook(last_assistant_message=text))
        self.assertIn("8000", reason)
        self.assertEqual(self.records(), [])

    def test_05b_exactly_8000_chars_passes(self):
        base = good_spec()
        text = base.replace("The parser drops the last token.",
                            "The parser drops the last token." + " " * (8000 - len(base)))
        self.assertEqual(len(text), 8000)
        self.assertEqual(self.hook(last_assistant_message=text), "")
        self.assertEqual(len(self.records()), 1)

    # 25-line code block blocks
    def test_06_long_code_block_blocks(self):
        text = good_spec().replace("Keep the final token in parse().",
                                   "Keep the final token in parse().\n" + code_block(25))
        reason = self.block_reason(self.hook(last_assistant_message=text))
        self.assertIn("25 lines", reason)
        self.assertEqual(self.records(), [])

    def test_06b_twenty_line_code_block_passes(self):
        text = good_spec().replace("Keep the final token in parse().",
                                   "Keep the final token in parse().\n" + code_block(20))
        self.assertEqual(self.hook(last_assistant_message=text), "")
        self.assertEqual(len(self.records()), 1)

    # every failed rule is listed
    def test_07_all_failures_listed(self):
        text = "## Root cause\nno other headings\n" + "x" * 8000 + "\n" + code_block(25) + "\nDone."
        reason = self.block_reason(self.hook(last_assistant_message=text))
        self.assertIn("## Fix spec", reason)
        self.assertIn("## Checks", reason)
        self.assertIn("last non-empty line", reason)
        self.assertIn("8000", reason)
        self.assertIn("25 lines", reason)

    # second stop after a block is allowed
    def test_08_second_stop_after_block_allowed(self):
        bad = good_spec().replace("## Checks", "## Check list")
        self.block_reason(self.hook(last_assistant_message=bad))
        self.assertEqual(self.hook(last_assistant_message=bad, stop_hook_active=True), "")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "allowed")

    def test_09_garbage_stdin_fails_open(self):
        for raw in [b"not json", b"", b"\xff\xfe\x00bad", b"[1, 2]"]:
            self.assertEqual(self._run(raw), "", repr(raw))
        self.assertEqual(self.records(), [])
        self.assertEqual(self.log_lines()[-1]["outcome"], "none")

    def test_10_log_has_keys_not_message_text(self):
        marker = "SECRET-BODY-MARKER-4711"
        self.hook(last_assistant_message=good_spec().replace("parser", marker))
        with open(self.log, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn(marker, raw)
        line = self.log_lines()[-1]
        self.assertIn("last_assistant_message", line["keys"])
        self.assertEqual(line["keys"], sorted(line["keys"]))


if __name__ == "__main__":
    unittest.main()
