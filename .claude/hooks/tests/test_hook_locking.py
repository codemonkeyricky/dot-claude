"""Locking, concurrency and fail-safe tests for agent-names.py and session-repo.py, plus the
sessions-by-repo title-prefix check. All state lives in temp dirs; live ~/.claude is never used.

Run from .claude/hooks with:
python3 -I -m unittest discover -s tests -p 'test_hook_locking.py' -v
"""

import collections
import contextlib
import hashlib
import importlib.util
import io
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

try:
    import fcntl
except ImportError:  # Windows: the flock-based tests are skipped
    fcntl = None

HOOKS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
WORKERS = 8
PER_WORKER = 25
SID = "lock-test-session"


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HOOKS, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


AGENT_NAMES = _load("agent_names_hook", "agent-names.py")
SESSION_REPO = _load("session_repo_hook", "session-repo.py")
SESSIONS_BY_REPO = _load("sessions_by_repo_hook", "sessions-by-repo.py")

HAVE_FORK = "fork" in multiprocessing.get_all_start_methods()


def _names_worker(mod, state_dir, sid, barrier, out):
    os.environ["CLAUDE_AGENT_NAMES_STATE"] = state_dir
    try:
        barrier.wait()
        out.put(("ok", [mod.next_name(sid) for _ in range(PER_WORKER)]))
    except Exception as exc:  # reported to the parent, which fails the test
        out.put(("err", repr(exc)))


def _state_worker(mod, state_dir, sid, k, barrier, out):
    os.environ["SESSION_REPO_STATE_DIR"] = state_dir
    try:
        barrier.wait()
        for i in range(PER_WORKER):
            tag = "%d-%d" % (k, i)

            def mutate(st, tag=tag):
                st.setdefault("probe", []).append(tag)
                return True

            mod.update_state(sid, mutate)
        out.put(("ok", None))
    except Exception as exc:
        out.put(("err", repr(exc)))


class AgentNamesLockTest(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="agent-names-lock-")
        self.addCleanup(shutil.rmtree, self.state, True)

    @unittest.skipUnless(HAVE_FORK, "needs the fork start method")
    def test_concurrent_writers_no_lost_or_corrupt_counter(self):
        ctx = multiprocessing.get_context("fork")
        barrier = ctx.Barrier(WORKERS)
        out = ctx.Queue()
        procs = [ctx.Process(target=_names_worker,
                             args=(AGENT_NAMES, self.state, SID, barrier, out))
                 for _ in range(WORKERS)]
        for p in procs:
            p.start()
        results = [out.get(timeout=120) for _ in procs]
        for p in procs:
            p.join(60)
        self.assertEqual([r for r in results if r[0] != "ok"], [])
        total = WORKERS * PER_WORKER
        with open(os.path.join(self.state, SID + ".count")) as fh:
            self.assertEqual(fh.read().strip(), str(total))
        # Each call reads and bumps the counter under the lock, so the calls must have used
        # counter values 0..total-1 exactly once: the names are then fully determined.
        pool = AGENT_NAMES.POOL
        offset = int(hashlib.sha1(SID.encode()).hexdigest(), 16) % len(pool)
        expected = collections.Counter(pool[(offset + n) % len(pool)] for n in range(total))
        names = [n for _, ns in results for n in ns]
        self.assertEqual(collections.Counter(names), expected)

    @unittest.skipUnless(fcntl, "flock test needs fcntl")
    def test_lock_timeout_raises_and_main_fails_open(self):
        path = os.path.join(self.state, SID + ".count")
        holder = open(path, "a+")
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX)  # another writer holds the counter lock
        payload = json.dumps({"tool_name": "Agent", "session_id": SID,
                              "tool_input": {"description": "d", "prompt": "p"}})
        env = {"CLAUDE_AGENT_NAMES_STATE": self.state}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(AGENT_NAMES, "LOCK_TIMEOUT_SECONDS", 0.2):
            os.environ.pop("CLAUDE_AGENT_NAMES", None)
            start = time.monotonic()
            with self.assertRaises(OSError):
                AGENT_NAMES.next_name(SID)
            self.assertLess(time.monotonic() - start, 5)
            # main() must return without output (Agent call proceeds unnamed), never hang.
            out = io.StringIO()
            with mock.patch("sys.stdin", io.StringIO(payload)), contextlib.redirect_stdout(out):
                AGENT_NAMES.main()
            self.assertEqual(out.getvalue(), "")


class SessionRepoLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="session-repo-lock-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state", "session-repo")
        os.makedirs(self.state)

    @unittest.skipUnless(HAVE_FORK, "needs the fork start method")
    def test_concurrent_writers_no_lost_or_corrupt_state(self):
        ctx = multiprocessing.get_context("fork")
        barrier = ctx.Barrier(WORKERS)
        out = ctx.Queue()
        procs = [ctx.Process(target=_state_worker,
                             args=(SESSION_REPO, self.state, SID, k, barrier, out))
                 for k in range(WORKERS)]
        for p in procs:
            p.start()
        results = [out.get(timeout=120) for _ in procs]
        for p in procs:
            p.join(60)
        self.assertEqual([r for r in results if r[0] != "ok"], [])
        path = os.path.join(self.state, SID + ".json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)  # raises on corruption
        expected = {"%d-%d" % (k, i) for k in range(WORKERS) for i in range(PER_WORKER)}
        probe = data["probe"]
        self.assertEqual(len(probe), len(expected))
        self.assertEqual(set(probe), expected)

    @unittest.skipUnless(fcntl, "flock test needs fcntl")
    def test_lock_timeout_raises_and_hook_exits_zero_without_output(self):
        base = os.path.join(self.state, SID)
        holder = open(base + ".json.lock", "a")
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX)  # another writer holds the session lock
        with mock.patch.object(SESSION_REPO, "LOCK_TIMEOUT_SECONDS", 0.2):
            with mock.patch.dict(os.environ, {"SESSION_REPO_STATE_DIR": self.state}):
                start = time.monotonic()
                with self.assertRaises(OSError):
                    SESSION_REPO.update_state(SID, lambda st: True)
                self.assertLess(time.monotonic() - start, 5)
        # End to end: the real script with the default 4 s timeout must exit 0, print nothing.
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": SID,
                   "cwd": self.tmp, "prompt": "hello"}
        env = dict(os.environ, SESSION_REPO_STATE_DIR=self.state,
                   SESSION_REPO_JOBS_DIR=os.path.join(self.tmp, "jobs"))
        start = time.monotonic()
        r = subprocess.run([sys.executable, "-I", os.path.join(HOOKS, "session-repo.py")],
                           input=json.dumps(payload), capture_output=True, text=True,
                           env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertLess(time.monotonic() - start, 30)


class SessionsByRepoPrefixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sessions-by-repo-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "session-repo")
        os.makedirs(self.state)
        self.ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _write(self, applied):
        state = {
            "session_id": "abcdef12-3456-7890", "updated_ts": self.ts, "first_prompt": "do stuff",
            "repos": {"/work/my-app": {"name": "my-app", "count": 3}},
            "dominant": {"root": "/work/my-app", "name": "my-app", "branch": "feat-x"},
            "title": {"applied": applied, "history": [applied]},
        }
        with open(os.path.join(self.state, "abcdef12-3456-7890.json"), "w", encoding="utf-8") as fh:
            json.dump(state, fh)

    def _run(self, argv):
        env = {"SESSION_REPO_STATE_DIR": self.state,
               "RESULT_CAPTURE_LOG": os.path.join(self.tmp, "none.jsonl")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            SESSIONS_BY_REPO.main(argv)
        return out.getvalue()

    def test_stored_prefix_is_not_doubled_in_text_output(self):
        self._write("[my-app] feat-x")
        text = self._run(["--days", "0"])
        self.assertNotIn("[my-app] [my-app]", text)
        self.assertIn("[my-app] feat-x", text)
        self.assertEqual(text.count("feat-x"), 1)

    def test_stored_prefix_is_stripped_from_json_title(self):
        self._write("[my-app] feat-x")
        buckets = json.loads(self._run(["--days", "0", "--json"]))
        self.assertEqual(buckets[0]["sessions"][0]["title"], "feat-x")

    def test_unprefixed_applied_title_is_kept(self):
        self._write("plain title")
        buckets = json.loads(self._run(["--days", "0", "--json"]))
        self.assertEqual(buckets[0]["sessions"][0]["title"], "plain title")


if __name__ == "__main__":
    unittest.main()
