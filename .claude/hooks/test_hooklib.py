"""Unit tests for _hooklib, the helper module shared by the hooks in this directory.

Runs under pytest and as a plain script (python3 -I path/to/test_hooklib.py): the hook directory
is put on sys.path here, because -I keeps it off the path.
"""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import _hooklib  # noqa: E402

try:
    import fcntl
except ImportError:
    fcntl = None


def _jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f.read().splitlines() if x]


class EnvAndConfigTest(unittest.TestCase):
    def test_env_value_uses_non_empty_value(self):
        with mock.patch.dict(os.environ, {"HL_TEST": "x"}):
            self.assertEqual(_hooklib.env_value("HL_TEST", "d"), "x")

    def test_env_value_default_when_unset_or_empty(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HL_TEST", None)
            self.assertEqual(_hooklib.env_value("HL_TEST", "d"), "d")
            with mock.patch.dict(os.environ, {"HL_TEST": ""}):
                self.assertEqual(_hooklib.env_value("HL_TEST", "d"), "d")

    def test_env_switch_off_only_for_exact_zero(self):
        with mock.patch.dict(os.environ, {"HL_SW": "0"}):
            self.assertTrue(_hooklib.env_switch_off("HL_SW"))
        with mock.patch.dict(os.environ, {"HL_SW": "1"}):
            self.assertFalse(_hooklib.env_switch_off("HL_SW"))
        with mock.patch.dict(os.environ, {"HL_SW": ""}):
            self.assertFalse(_hooklib.env_switch_off("HL_SW"))
        os.environ.pop("HL_SW", None)
        self.assertFalse(_hooklib.env_switch_off("HL_SW"))

    def test_env_number_parses_and_falls_back(self):
        with mock.patch.dict(os.environ, {"HL_N": "7"}):
            self.assertEqual(_hooklib.env_number("HL_N", 3), 7)
        with mock.patch.dict(os.environ, {"HL_N": "1.5"}):
            self.assertEqual(_hooklib.env_number("HL_N", 3.0, float), 1.5)
        with mock.patch.dict(os.environ, {"HL_N": "abc"}):
            self.assertEqual(_hooklib.env_number("HL_N", 3), 3)
        with mock.patch.dict(os.environ, {"HL_N": ""}):
            self.assertEqual(_hooklib.env_number("HL_N", 3), 3)
        os.environ.pop("HL_N", None)
        self.assertEqual(_hooklib.env_number("HL_N", 3), 3)

    def test_harness_config_path_precedence(self):
        with mock.patch.dict(os.environ, {"CLAUDE_HARNESS_CONFIG": "/x/cfg.json"}):
            self.assertEqual(_hooklib.harness_config_path("/d.json"), "/x/cfg.json")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_HARNESS_CONFIG", None)
            self.assertEqual(_hooklib.harness_config_path("/d.json"), "/d.json")
            self.assertTrue(_hooklib.harness_config_path().endswith(
                os.path.join(".claude", "hooks", "harness.local.json")))

    def test_read_json_object_error_paths(self):
        with tempfile.TemporaryDirectory() as d:
            good = os.path.join(d, "good.json")
            with open(good, "w", encoding="utf-8") as f:
                json.dump({"a": 1}, f)
            self.assertEqual(_hooklib.read_json_object(good), {"a": 1})
            lst = os.path.join(d, "list.json")
            with open(lst, "w", encoding="utf-8") as f:
                f.write("[1, 2]")
            self.assertEqual(_hooklib.read_json_object(lst), {})
            bad = os.path.join(d, "bad.json")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("{not json")
            self.assertEqual(_hooklib.read_json_object(bad), {})
            self.assertEqual(_hooklib.read_json_object(os.path.join(d, "missing.json")), {})

    def test_load_exempt_env_strict_skips_whole_entry_on_bad_pattern(self):
        cfg = {"exempt_env": {"A": ["x*"], "B": ["ok", 3], "C": "notalist", "": ["z"], "D": ["d"]}}
        self.assertEqual(_hooklib.load_exempt_env(cfg), {"A": ["x*"], "D": ["d"]})

    def test_load_exempt_env_non_dict_inputs(self):
        self.assertEqual(_hooklib.load_exempt_env(None), {})
        self.assertEqual(_hooklib.load_exempt_env({"exempt_env": ["A"]}), {})

    def test_env_exempt_matches_glob(self):
        cfg = {"exempt_env": {"HL_EX": ["bench-*"]}}
        with mock.patch.dict(os.environ, {"HL_EX": "bench-1"}):
            self.assertTrue(_hooklib.env_exempt(cfg))
        with mock.patch.dict(os.environ, {"HL_EX": "prod"}):
            self.assertFalse(_hooklib.env_exempt(cfg))
        with mock.patch.dict(os.environ, {"HL_EX": ""}):
            self.assertFalse(_hooklib.env_exempt(cfg))

    def test_env_exempt_strict_skips_entry_with_non_string_pattern(self):
        cfg = {"exempt_env": {"HL_EX": ["bench-*", 5]}}
        with mock.patch.dict(os.environ, {"HL_EX": "bench-1"}):
            self.assertFalse(_hooklib.env_exempt(cfg))

    def test_env_exempt_lenient_keeps_string_patterns(self):
        cfg = {"exempt_env": {"HL_EX": ["bench-*", 5]}}
        with mock.patch.dict(os.environ, {"HL_EX": "bench-1"}):
            self.assertTrue(_hooklib.env_exempt_lenient(cfg))
        with mock.patch.dict(os.environ, {"HL_EX": "prod"}):
            self.assertFalse(_hooklib.env_exempt_lenient(cfg))

    def test_env_exempt_lenient_skips_bad_entries(self):
        self.assertFalse(_hooklib.env_exempt_lenient(None))
        self.assertFalse(_hooklib.env_exempt_lenient({"exempt_env": ["x"]}))
        cfg = {"exempt_env": {"HL_EX": "notalist"}}
        with mock.patch.dict(os.environ, {"HL_EX": "anything"}):
            self.assertFalse(_hooklib.env_exempt_lenient(cfg))


class PayloadAndOutputTest(unittest.TestCase):
    def _stdin(self, raw):
        return mock.patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))

    def test_safe_sid_replaces_unsafe_characters(self):
        self.assertEqual(_hooklib.safe_sid("a/b c.d-1_x"), "a_b_c_d-1_x")

    def test_safe_sid_non_string_and_empty_use_fallback(self):
        self.assertIsNone(_hooklib.safe_sid(None))
        self.assertEqual(_hooklib.safe_sid(None, "unknown"), "unknown")
        self.assertEqual(_hooklib.safe_sid(42, "unknown"), "unknown")
        self.assertEqual(_hooklib.safe_sid("", "unknown"), "unknown")

    def test_read_payload_object_bom_and_errors(self):
        with self._stdin(b'{"session_id": "s1"}'):
            self.assertEqual(_hooklib.read_payload(), {"session_id": "s1"})
        with self._stdin(b'\xef\xbb\xbf{"a": 1}'):
            self.assertEqual(_hooklib.read_payload(), {"a": 1})
        with self._stdin(b"not json"):
            self.assertIsNone(_hooklib.read_payload())
        with self._stdin(b"[1, 2]"):
            self.assertIsNone(_hooklib.read_payload())
        with self._stdin(b"\xff\xfe"):
            self.assertIsNone(_hooklib.read_payload())

    def test_emit_json_writes_one_line(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            _hooklib.emit_json({"decision": "block", "reason": "r"})
        self.assertEqual(buf.getvalue(), '{"decision": "block", "reason": "r"}\n')

    def test_run_fail_open_swallows_exceptions(self):
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("x")

        _hooklib.run_fail_open(boom)  # must not raise
        self.assertEqual(calls, [1])

        def fine():
            calls.append(2)

        _hooklib.run_fail_open(fine)
        self.assertEqual(calls, [1, 2])


class JsonFileTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.d = self._td.name

    def tearDown(self):
        self._td.cleanup()

    def test_load_json_default_on_missing_or_invalid(self):
        self.assertIsNone(_hooklib.load_json(os.path.join(self.d, "none.json")))
        self.assertEqual(_hooklib.load_json(os.path.join(self.d, "none.json"), {}), {})
        bad = os.path.join(self.d, "bad.json")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("{oops")
        self.assertEqual(_hooklib.load_json(bad, "dflt"), "dflt")

    def test_load_json_valid(self):
        p = os.path.join(self.d, "ok.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"k": [1, 2]}, f)
        self.assertEqual(_hooklib.load_json(p), {"k": [1, 2]})

    def test_append_jsonl_creates_dirs_and_appends(self):
        p = os.path.join(self.d, "sub", "deep", "log.jsonl")
        _hooklib.append_jsonl(p, [{"a": 1}, {"text": "héllo"}])
        _hooklib.append_jsonl(p, [{"a": 2}])
        self.assertEqual(_jsonl(p), [{"a": 1}, {"text": "héllo"}, {"a": 2}])
        with open(p, encoding="utf-8") as f:
            self.assertIn("héllo", f.read())  # non-ASCII kept, not escaped

    def test_atomic_write_text_replaces_and_leaves_no_tmp(self):
        p = os.path.join(self.d, "state.json")
        _hooklib.atomic_write_text(p, "one")
        _hooklib.atomic_write_text(p, "two\nlines")
        with open(p, encoding="utf-8", newline="") as f:
            self.assertEqual(f.read(), "two\nlines")
        self.assertFalse(os.path.exists(p + ".tmp"))

    def test_atomic_write_text_custom_tmp_path(self):
        p = os.path.join(self.d, "s.txt")
        tmp = os.path.join(self.d, "custom.tmp")
        _hooklib.atomic_write_text(p, "x", tmp)
        self.assertFalse(os.path.exists(tmp))
        with open(p, encoding="utf-8") as f:
            self.assertEqual(f.read(), "x")

    def test_atomic_write_text_missing_directory_raises(self):
        with self.assertRaises(OSError):
            _hooklib.atomic_write_text(os.path.join(self.d, "nodir", "f.txt"), "x")

    def test_atomic_write_json_mode_0600_and_content(self):
        p = os.path.join(self.d, "st", "a.json")
        _hooklib.atomic_write_json(p, {"x": "é"}, ensure_ascii=False)
        with open(p, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"x": "é"})
        if os.name == "posix":
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        self.assertEqual([n for n in os.listdir(os.path.dirname(p)) if n != "a.json"], [])

    def test_atomic_write_json_error_removes_tmp_and_keeps_old(self):
        p = os.path.join(self.d, "a.json")
        _hooklib.atomic_write_json(p, {"v": 1})
        with self.assertRaises(TypeError):
            _hooklib.atomic_write_json(p, {"v": object()})
        with open(p, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"v": 1})
        self.assertEqual(os.listdir(self.d), ["a.json"])

    def test_prune_json_removes_old_json_only(self):
        old = os.path.join(self.d, "old.json")
        new = os.path.join(self.d, "new.json")
        keep_txt = os.path.join(self.d, "old.txt")
        for p in (old, new, keep_txt):
            with open(p, "w", encoding="utf-8") as f:
                f.write("{}")
        past = time.time() - 10_000
        os.utime(old, (past, past))
        os.utime(keep_txt, (past, past))
        _hooklib.prune_json(self.d, 3600)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(new))
        self.assertTrue(os.path.exists(keep_txt))

    def test_prune_json_missing_directory_is_ignored(self):
        _hooklib.prune_json(os.path.join(self.d, "missing"), 3600)  # must not raise


@unittest.skipIf(fcntl is None, "no fcntl on this platform")
class FileLockTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._td.name, "lock")
        open(self.path, "w").close()

    def tearDown(self):
        self._td.cleanup()

    def test_lock_exclusive_then_unlock(self):
        with open(self.path, "a+") as fh:
            _hooklib.lock_exclusive(fh, 0.5)
            _hooklib.unlock_fh(fh)
            with open(self.path, "a+") as other:
                self.assertTrue(_hooklib.try_lock_exclusive(other, 0.1))

    def test_try_lock_returns_false_when_held(self):
        with open(self.path, "a+") as holder:
            _hooklib.lock_exclusive(holder, 0.5)
            with open(self.path, "a+") as fh:
                self.assertFalse(_hooklib.try_lock_exclusive(fh, 0.1))
            _hooklib.unlock_fh(holder)

    def test_lock_exclusive_raises_at_deadline_when_held(self):
        with open(self.path, "a+") as holder:
            _hooklib.lock_exclusive(holder, 0.5)
            with open(self.path, "a+") as fh:
                with self.assertRaises(OSError):
                    _hooklib.lock_exclusive(fh, 0.05)
            _hooklib.unlock_fh(holder)


class ExclusiveLockFileTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._td.name, "sub", "x.lock")

    def tearDown(self):
        self._td.cleanup()

    def test_takes_and_releases_lock_file(self):
        with _hooklib.ExclusiveLockFile(self.path, wait=0.2) as lk:
            self.assertTrue(lk.held)
            self.assertTrue(os.path.exists(self.path))
        self.assertFalse(os.path.exists(self.path))

    def test_second_holder_gives_up_after_wait(self):
        with _hooklib.ExclusiveLockFile(self.path, wait=0.2):
            with _hooklib.ExclusiveLockFile(self.path, wait=0.05, retry=0.01) as second:
                self.assertFalse(second.held)
            # the second holder must not remove the first holder's lock file
            self.assertTrue(os.path.exists(self.path))

    def test_stale_lock_is_removed_and_taken(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        open(self.path, "w").close()
        past = time.time() - 100
        os.utime(self.path, (past, past))
        with _hooklib.ExclusiveLockFile(self.path, wait=0.2, stale=10) as lk:
            self.assertTrue(lk.held)

    def test_unusable_path_never_raises(self):
        blocker = os.path.join(self._td.name, "afile")
        open(blocker, "w").close()
        with _hooklib.ExclusiveLockFile(os.path.join(blocker, "x.lock"), wait=0.05) as lk:
            self.assertFalse(lk.held)


class DiagnosticsLogTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.d = self._td.name

    def tearDown(self):
        self._td.cleanup()

    def test_now_utc_format(self):
        self.assertRegex(_hooklib.now_utc(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_short(self):
        self.assertIsNone(_hooklib.short(None))
        self.assertEqual(_hooklib.short(12), "12")
        self.assertEqual(len(_hooklib.short("x" * 500)), 100)

    def test_log_run_writes_keys_not_values(self):
        p = os.path.join(self.d, "log", "run.log")
        _hooklib.log_run(p, {"hook_event_name": "SubagentStop", "agent_type": "reviewer",
                             "secret": "value"}, "recorded")
        rec = _jsonl(p)[0]
        self.assertEqual(rec["keys"], ["agent_type", "hook_event_name", "secret"])
        self.assertEqual(rec["outcome"], "recorded")
        self.assertNotIn("failed", rec)
        self.assertNotIn("value", json.dumps(rec))

    def test_log_run_extra_adds_failed_and_non_dict_payload(self):
        p = os.path.join(self.d, "run.log")
        _hooklib.log_run(p, None, "none", ["rule"])
        rec = _jsonl(p)[0]
        self.assertEqual(rec["keys"], [])
        self.assertEqual(rec["failed"], ["rule"])

    def test_log_run_never_raises(self):
        blocker = os.path.join(self.d, "afile")
        open(blocker, "w").close()
        _hooklib.log_run(os.path.join(blocker, "run.log"), {}, "none")  # must not raise


class TranscriptTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.d = self._td.name

    def tearDown(self):
        self._td.cleanup()

    def _transcript(self, entries):
        p = os.path.join(self.d, "t.jsonl")
        with open(p, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        return p

    def test_text_blocks(self):
        entry = {"message": {"content": [{"type": "text", "text": "a"}, {"type": "tool_use"},
                                         {"type": "text", "text": "b"}]}}
        self.assertEqual(_hooklib.text_blocks(entry), "a\nb")
        self.assertEqual(_hooklib.text_blocks({"message": {"content": "plain"}}), "")
        self.assertEqual(_hooklib.text_blocks({"message": {"content": [{"type": "text", "text": 1}]}}), "")
        self.assertEqual(_hooklib.text_blocks("not a dict"), "")
        self.assertEqual(_hooklib.text_blocks({}), "")

    def test_user_text(self):
        self.assertEqual(_hooklib.user_text({"message": {"content": "hi"}}), "hi")
        self.assertEqual(_hooklib.user_text({"message": {"content": [
            {"type": "text", "text": "x"}, {"type": "text", "text": "y"}]}}), "x\ny")
        self.assertEqual(_hooklib.user_text({"message": {"content": 5}}), "")
        self.assertEqual(_hooklib.user_text(None), "")

    def test_text_of_entry(self):
        self.assertEqual(_hooklib.text_of_entry({"type": "assistant", "message": {"content": "s"}}), "s")
        self.assertIsNone(_hooklib.text_of_entry({"type": "assistant", "message": {"content": ""}}))
        self.assertEqual(_hooklib.text_of_entry({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "t"}]}}), "t")
        self.assertIsNone(_hooklib.text_of_entry({"type": "assistant", "message": {"content": [
            {"type": "tool_use"}]}}))
        self.assertIsNone(_hooklib.text_of_entry({"type": "user", "message": {"content": "s"}}))
        self.assertIsNone(_hooklib.text_of_entry("x"))

    def test_first_prompt_returns_first_user_text(self):
        path = self._transcript([{"type": "summary"}, {"type": "user", "message": {"content": "brief"}},
                                 {"type": "user", "message": {"content": "later"}}])
        self.assertEqual(_hooklib.first_prompt({"agent_transcript_path": path}), "brief")

    def test_first_prompt_error_paths(self):
        self.assertEqual(_hooklib.first_prompt({}), "")
        self.assertEqual(_hooklib.first_prompt({"agent_transcript_path": 3}), "")
        self.assertEqual(_hooklib.first_prompt({"agent_transcript_path": os.path.join(self.d, "no.jsonl")}), "")
        path = os.path.join(self.d, "empty.jsonl")
        open(path, "w").close()
        self.assertEqual(_hooklib.first_prompt({"agent_transcript_path": path}), "")

    def test_final_text_prefers_last_assistant_message(self):
        self.assertEqual(_hooklib.final_text({"last_assistant_message": "lam"}), "lam")

    def test_final_text_reads_last_assistant_in_transcript(self):
        path = self._transcript([
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "first"}]}},
            {"type": "user", "message": {"content": "x"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "last"}]}},
        ])
        self.assertEqual(_hooklib.final_text({"agent_transcript_path": path}), "last")

    def test_final_text_empty_and_missing_transcript_error(self):
        self.assertEqual(_hooklib.final_text({}), "")
        self.assertEqual(_hooklib.final_text({"last_assistant_message": ""}), "")
        with self.assertRaises(OSError):
            _hooklib.final_text({"agent_transcript_path": os.path.join(self.d, "missing.jsonl")})


class DiagnoseRunTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.d = self._td.name

    def tearDown(self):
        self._td.cleanup()

    def _brief(self, text):
        path = os.path.join(self.d, "brief.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"content": text}}) + "\n")
        return path

    def _tg_state(self, data, sid="s1"):
        state = os.path.join(self.d, "tg")
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, sid + ".json"), "w", encoding="utf-8") as f:
            json.dump(data, f)
        return state

    def test_is_diagnose_prompt(self):
        self.assertTrue(_hooklib.is_diagnose_prompt("MODE: diagnose\nmore"))
        self.assertTrue(_hooklib.is_diagnose_prompt(
            "You are Vexlor, the engineer assigned to this task.\n\nMODE: diagnose\nbody"))
        self.assertFalse(_hooklib.is_diagnose_prompt("MODE: review\nbody"))
        self.assertFalse(_hooklib.is_diagnose_prompt("body\nMODE: diagnose"))
        self.assertFalse(_hooklib.is_diagnose_prompt(""))

    def test_task_gate_diagnose_matches_agent_with_diagnoses_metadata(self):
        state = self._tg_state({"_meta": {}, "t1": {"agent_id": "ag1", "metadata": {"diagnoses": "t0"}}})
        self.assertTrue(_hooklib.task_gate_diagnose({"agent_id": "ag1", "session_id": "s1"}, state))

    def test_task_gate_diagnose_negative_and_error_paths(self):
        state = self._tg_state({"t1": {"agent_id": "ag1", "metadata": {}}})
        self.assertFalse(_hooklib.task_gate_diagnose({"agent_id": "ag1", "session_id": "s1"}, state))
        self.assertFalse(_hooklib.task_gate_diagnose({"session_id": "s1"}, state))
        self.assertFalse(_hooklib.task_gate_diagnose({"agent_id": "", "session_id": "s1"}, state))
        self.assertFalse(_hooklib.task_gate_diagnose({"agent_id": "ag1", "session_id": "nope"}, state))
        self.assertFalse(_hooklib.task_gate_diagnose({"agent_id": "ag1", "session_id": "s1"},
                                                     os.path.join(self.d, "absent")))
        state2 = os.path.join(self.d, "tg2")
        os.makedirs(state2)
        with open(os.path.join(state2, "s1.json"), "w", encoding="utf-8") as f:
            f.write("[1]")
        self.assertFalse(_hooklib.task_gate_diagnose({"agent_id": "ag1", "session_id": "s1"}, state2))

    def test_is_diagnose_run_by_prompt(self):
        path = self._brief("MODE: diagnose\nfix it")
        self.assertTrue(_hooklib.is_diagnose_run({"agent_transcript_path": path}, "", self.d))

    def test_is_diagnose_run_by_verdict_without_review_verdict(self):
        text = "## Root cause\nx\nDIAGNOSIS-VERDICT: SPEC"
        self.assertTrue(_hooklib.is_diagnose_run({}, text, self.d))
        text_review = text + "\nREVIEW-VERDICT: APPROVE a/b#1@" + "a" * 40
        self.assertFalse(_hooklib.is_diagnose_run({}, text_review, self.d))

    def test_is_diagnose_run_by_task_gate(self):
        state = self._tg_state({"t1": {"agent_id": "ag9", "metadata": {"diagnoses": "t0"}}})
        self.assertTrue(_hooklib.is_diagnose_run({"agent_id": "ag9", "session_id": "s1"}, "", state))

    def test_is_diagnose_run_false_for_plain_review(self):
        path = self._brief("MODE: review\nreview the PR")
        self.assertFalse(_hooklib.is_diagnose_run({"agent_transcript_path": path}, "REVIEW-VERDICT: ABSTAIN x",
                                                  self.d))


class TaskGraphTests(unittest.TestCase):
    """The readiness and executor-pool rules shared by task-gate.py and dispatch-stop.py."""

    def _task(self, **kw):
        e = {"status": "pending", "owner": None, "blockedBy": [], "metadata": {}}
        e.update(kw)
        return e

    def test_is_num_rejects_bool(self):
        self.assertTrue(_hooklib.is_num(1))
        self.assertTrue(_hooklib.is_num(1.5))
        self.assertFalse(_hooklib.is_num(True))
        self.assertFalse(_hooklib.is_num("1"))
        self.assertFalse(_hooklib.is_num(None))

    def test_task_key_numeric_before_text(self):
        self.assertEqual(sorted(["10", "x", "2"], key=_hooklib.task_key), ["2", "10", "x"])

    def test_task_entries_skip_bookkeeping_and_non_dicts(self):
        state = {"1": self._task(), "_autoclaims": {"a": 1}, "2": "not a dict"}
        self.assertEqual([k for k, _ in _hooklib.task_entries(state)], ["1"])

    def test_ready_needs_pending_unowned_and_no_open_blockers(self):
        state = {"1": self._task(status="completed"), "2": self._task(blockedBy=["1"]),
                 "3": self._task(blockedBy=["4"]), "4": self._task(status="in_progress", owner="executor"),
                 "5": self._task(owner="executor")}
        self.assertEqual(_hooklib.ready_ids(state), ["2"])

    def test_ready_excludes_dispatch_false_adhoc_and_hold(self):
        state = {"1": self._task(metadata={"dispatch": False}),
                 "2": self._task(metadata={"adhoc": True}),
                 "3": self._task(metadata={"hold": "wait for user"}),
                 "4": self._task(metadata={"hold": "   "}),
                 "5": self._task(metadata={"dispatch": True, "adhoc": False})}
        self.assertEqual(_hooklib.ready_ids(state), ["4", "5"])

    def test_is_held_needs_non_blank_string(self):
        self.assertTrue(_hooklib.is_held(self._task(metadata={"hold": "x"})))
        self.assertFalse(_hooklib.is_held(self._task(metadata={"hold": ""})))
        self.assertFalse(_hooklib.is_held(self._task(metadata={"hold": True})))

    def test_open_among_keeps_order_and_missing_ids_open(self):
        state = {"1": self._task(status="completed"), "2": self._task(), "3": "not a dict"}
        # a missing id or a non-dict entry is not a blocker, so it is not reported as open
        self.assertEqual(_hooklib.open_among(state, ["2", "1", "9", "3"]), ["2"])

    def test_is_running_plain_window(self):
        now = 1000.0
        recent = self._task(status="in_progress", owner="executor", dispatched_at=now - 10)
        old = self._task(status="in_progress", owner="executor", dispatched_at=now - 200)
        self.assertTrue(_hooklib.is_running(recent, now, 100.0))
        self.assertFalse(_hooklib.is_running(old, now, 100.0))

    def test_is_running_pending_window_and_finished(self):
        now = 1000.0
        pending = self._task(status="in_progress", owner="executor", dispatched_at=now - 60,
                             dispatch_pending_at=now - 50)
        self.assertTrue(_hooklib.is_running(pending, now, 3600.0, pending_window=120.0))
        self.assertFalse(_hooklib.is_running(pending, now, 3600.0, pending_window=30.0))
        done = dict(pending, finished_at=now - 5)
        self.assertFalse(_hooklib.is_running(done, now, 3600.0))

    def test_is_running_owner_and_status(self):
        now = 1000.0
        rev = self._task(status="in_progress", owner="reviewer", dispatched_at=now - 1)
        self.assertFalse(_hooklib.is_running(rev, now, 100.0))
        self.assertTrue(_hooklib.is_running(rev, now, 100.0, owner="reviewer"))
        pending = self._task(status="pending", owner="executor", dispatched_at=now - 1)
        self.assertFalse(_hooklib.is_running(pending, now, 100.0))

    def test_designer_tasks_not_in_executor_pool(self):
        now = 1000.0
        self.assertEqual(_hooklib.DESIGNER_TYPE, "designer")
        des = self._task(status="in_progress", owner="designer", dispatched_at=now - 1)
        self.assertFalse(_hooklib.is_running(des, now, 100.0))
        self.assertTrue(_hooklib.is_running(des, now, 100.0, owner="designer"))
        state = {"1": des}
        _, running, _ = _hooklib.pool_slots(state, 1, 100.0, now)
        self.assertEqual(running, 0)
        self.assertEqual(_hooklib.running_ids(state, now, 100.0, owner="designer"), ["1"])

    def test_pool_slots_fills_free_capacity_only(self):
        now = 1000.0
        run = {"owner": "executor", "status": "in_progress", "dispatched_at": now - 1}
        state = {"1": dict(run), "2": dict(run), "3": self._task(), "4": self._task(), "5": self._task()}
        k, running, ready = _hooklib.pool_slots(state, 3, 100.0, now)
        self.assertEqual((k, running, ready), (1, 2, ["3", "4", "5"]))

    def test_pool_slots_never_negative(self):
        now = 1000.0
        run = {"owner": "executor", "status": "in_progress", "dispatched_at": now - 1}
        state = {"1": dict(run), "2": dict(run), "3": self._task()}
        self.assertEqual(_hooklib.pool_slots(state, 1, 100.0, now)[0], 0)

    def test_running_ids_exclude_and_sort(self):
        now = 1000.0
        run = {"owner": "executor", "status": "in_progress", "dispatched_at": now - 1}
        state = {"10": dict(run), "2": dict(run), "7": dict(run)}
        self.assertEqual(_hooklib.running_ids(state, now, 100.0), ["2", "7", "10"])
        self.assertEqual(_hooklib.running_ids(state, now, 100.0, exclude="7"), ["2", "10"])

    def test_read_only_helper_types(self):
        self.assertEqual(_hooklib.READ_ONLY_HELPER_TYPES,
                         frozenset({"web-fetch", "claude-code-guide", "Explore", "Plan"}))
        self.assertNotIn("reviewer", _hooklib.READ_ONLY_HELPER_TYPES)


if __name__ == "__main__":
    unittest.main()
