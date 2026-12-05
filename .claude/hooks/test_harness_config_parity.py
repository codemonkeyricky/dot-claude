"""Harness config reading and exempt_env matching, shared through _hooklib.py.

Six hooks read harness.local.json and apply exempt_env through the shared helpers in _hooklib.py
(read_json_object, harness_config_path, load_exempt_env, env_exempt, env_exempt_lenient). main-readonly.py,
subagent-worktree.py and main-dirty-check.py use them directly (main-dirty-check uses the lenient variant).
task-gate.py, plan-gate.py and dispatch-stop.py reach the same library through their own load_exempt_env and
env_exempt names, which only delegate to it (a gate may keep those names, but not a re-implementation).

This file checks:
  1. the library loader and matcher give the expected result for every case in CASES;
  2. every migrated hook reads the same config file and uses the library: the three direct hooks keep no local
     copy at all, and the three gate hooks only delegate, so each of them must agree with every case in CASES;
  3. main-readonly.py and subagent-worktree.py exit 2 when _hooklib.py is missing or broken, and
     main-dirty-check.py exits 0 in that case (its fail-open rule).

Each case writes its own config file and loads the hooks fresh, since each hook reads
CLAUDE_HARNESS_CONFIG once, at import time.
"""
import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HOOKS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HOOKS)
import _hooklib  # noqa: E402

# Hooks that call the library directly; they must keep no local copy of the loader or the config reader.
MIGRATED = {"main-readonly": "main-readonly.py", "subagent-worktree": "subagent-worktree.py",
            "main-dirty-check": "main-dirty-check.py"}
# Gate hooks: their load_exempt_env / env_exempt names may only delegate to the library.
GATES = {"task-gate": "task-gate.py", "plan-gate": "plan-gate.py", "dispatch-stop": "dispatch-stop.py"}
# Call sites that must stay in the hooks (source-level check that they use the library).
LIBRARY_CALLS = {"main-readonly": "_hooklib.env_exempt(_hooklib.read_json_object(HARNESS_CONFIG))",
                 "subagent-worktree": "_hooklib.env_exempt(_hooklib.read_json_object(HARNESS_CONFIG))",
                 "main-dirty-check": "_hooklib.env_exempt_lenient(cfg)"}
GATE_CALLS = {"task-gate": "_hooklib.env_exempt(load_config())",
              "plan-gate": "_hooklib.env_exempt(_hooklib.read_json_object(HARNESS_CONFIG))",
              "dispatch-stop": "env_exempt = _hooklib.env_exempt"}
VAR = "HARNESS_PARITY_ROLE"
VALID = json.dumps({"exempt_env": {VAR: ["bot", "bot-*"]}})
MISSING = None  # no file is written for this case
MIXED_PATTERNS = "pattern list holds a non-string"

# (name, config text or MISSING, value of VAR in the environment, expected loader result, expected exempt)
CASES = [
    ("valid config, glob match", VALID, "bot-worker", {VAR: ["bot", "bot-*"]}, True),
    ("valid config, exact match", VALID, "bot", {VAR: ["bot", "bot-*"]}, True),
    ("valid config, glob is case-sensitive", VALID, "Bot-worker", {VAR: ["bot", "bot-*"]}, False),
    ("valid config, no match", VALID, "human", {VAR: ["bot", "bot-*"]}, False),
    ("missing file", MISSING, "bot-worker", {}, False),
    ("invalid JSON", "{not json", "bot-worker", {}, False),
    ("top-level value is not an object", '["exempt_env"]', "bot", {}, False),
    ("exempt_env missing", "{}", "bot", {}, False),
    ("exempt_env is a list", json.dumps({"exempt_env": ["bot"]}), "bot", {}, False),
    (MIXED_PATTERNS, json.dumps({"exempt_env": {VAR: ["bot-*", 3]}}), "bot-1", {}, False),
    ("pattern is not a list", json.dumps({"exempt_env": {VAR: "bot*"}}), "bot-1", {}, False),
    ("empty var name is skipped", json.dumps({"exempt_env": {"": ["*"]}}), "x", {}, False),
    ("empty var value never exempts", json.dumps({"exempt_env": {VAR: ["*"]}}), "", {VAR: ["*"]}, False),
    ("broad glob matches any non-empty value", json.dumps({"exempt_env": {VAR: ["*"]}}), "anything",
     {VAR: ["*"]}, True),
]
# The lenient rule (main-dirty-check) differs from the strict one only where a pattern list holds a
# non-string: lenient ignores that pattern and still matches the string ones.
LENIENT_DIFFERS = {MIXED_PATTERNS: True}


def load_hook(name, filename):
    path = os.path.join(HOOKS, filename)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def call_load(stem, mod):
    # dispatch-stop takes the parsed config as an argument; task-gate and plan-gate read HARNESS_CONFIG themselves.
    if stem == "dispatch-stop":
        return mod.load_exempt_env(mod.load_config())
    return mod.load_exempt_env()


def call_exempt(stem, mod):
    if stem == "dispatch-stop":
        return mod.env_exempt(mod.load_config())
    return mod.env_exempt()


class HarnessConfigParityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="harness-parity-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._saved = {k: os.environ.get(k) for k in ("CLAUDE_HARNESS_CONFIG", VAR)}
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _write_config(self, config_text):
        path = os.path.join(self.tmp, "harness.local.json")
        if config_text is MISSING:
            path = os.path.join(self.tmp, "missing.json")  # never created
        else:
            with open(path, "w", encoding="utf-8") as f:
                f.write(config_text)
        os.environ["CLAUDE_HARNESS_CONFIG"] = path
        return path

    def _load_hooks(self, case_no, filenames):
        return {
            stem: load_hook("%s_case%d" % (stem.replace("-", "_"), case_no), filename)
            for stem, filename in filenames.items()
        }

    def test_library_loader_and_matcher_on_every_case(self):
        for case_no, (name, config_text, value, expected_load, expected_exempt) in enumerate(CASES):
            with self.subTest(case=name):
                os.environ[VAR] = value
                cfg = _hooklib.read_json_object(self._write_config(config_text))
                self.assertEqual(_hooklib.load_exempt_env(cfg), expected_load)
                self.assertEqual(_hooklib.env_exempt(cfg), expected_exempt)
                self.assertEqual(_hooklib.env_exempt_lenient(cfg),
                                 LENIENT_DIFFERS.get(name, expected_exempt))

    def test_migrated_hooks_read_the_config_and_use_the_library(self):
        for case_no, (name, config_text, value, expected_load, expected_exempt) in enumerate(CASES):
            with self.subTest(case=name):
                os.environ[VAR] = value
                path = self._write_config(config_text)
                mods = self._load_hooks(case_no, {**MIGRATED, **GATES})
                for stem, mod in mods.items():
                    self.assertEqual(mod.HARNESS_CONFIG, path, "%s reads another config file" % stem)
                    self.assertIs(mod._hooklib, _hooklib, "%s does not import _hooklib" % stem)
                self.assertEqual(_hooklib.load_exempt_env(_hooklib.read_json_object(path)), expected_load)
                strict = _hooklib.read_json_object(mods["main-readonly"].HARNESS_CONFIG)
                self.assertEqual(mods["main-readonly"]._hooklib.env_exempt(strict), expected_exempt)
                self.assertEqual(mods["subagent-worktree"]._hooklib.env_exempt(
                    _hooklib.read_json_object(mods["subagent-worktree"].HARNESS_CONFIG)), expected_exempt)
                self.assertEqual(_hooklib.env_exempt_lenient(_hooklib.read_json_object(path)),
                                 LENIENT_DIFFERS.get(name, expected_exempt))

    def test_migrated_hooks_have_no_local_copy_and_call_the_library(self):
        for stem, filename in MIGRATED.items():
            with self.subTest(hook=stem):
                with open(os.path.join(HOOKS, filename), encoding="utf-8") as f:
                    src = f.read()
                self.assertIn("import _hooklib", src)
                for local in ("def load_exempt_env(", "def env_exempt(", "def _read_config("):
                    self.assertNotIn(local, src, "%s still has a local %s" % (stem, local))
                self.assertIn(LIBRARY_CALLS[stem], src, "%s does not call the library exemption" % stem)

    def test_gate_hooks_delegate_to_the_library(self):
        for stem, filename in GATES.items():
            with self.subTest(hook=stem):
                with open(os.path.join(HOOKS, filename), encoding="utf-8") as f:
                    src = f.read()
                self.assertIn("import _hooklib", src)
                self.assertNotIn("def _read_config(", src, "%s still has a local _read_config" % stem)
                self.assertIn(GATE_CALLS[stem], src, "%s does not call the library exemption" % stem)
                for node in ast.walk(ast.parse(src)):
                    if isinstance(node, ast.FunctionDef) and node.name in ("load_exempt_env", "env_exempt"):
                        calls = {ast.unparse(c.func) for c in ast.walk(node) if isinstance(c, ast.Call)}
                        self.assertIn("_hooklib." + node.name, calls,
                                      "%s: local %s does not delegate to the library" % (stem, node.name))

    def test_gate_loaders_agree_with_every_case(self):
        # The gate hooks' load_exempt_env / env_exempt must return what the library returns for every case.
        for case_no, (name, config_text, value, expected_load, expected_exempt) in enumerate(CASES):
            with self.subTest(case=name):
                os.environ[VAR] = value
                self._write_config(config_text)
                mods = self._load_hooks(case_no, GATES)
                for stem, mod in mods.items():
                    self.assertEqual(call_load(stem, mod), expected_load,
                                     "load_exempt_env in %s differs from the library" % stem)
                    self.assertEqual(call_exempt(stem, mod), expected_exempt,
                                     "env_exempt in %s differs from the library" % stem)


class GateWithoutLibraryTest(unittest.TestCase):
    """Step 3: a gate copied alone (or next to a broken _hooklib.py) must not pass silently."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hooklib-missing-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._n = 0

    def _run_alone(self, filename, library_text=None):
        self._n += 1
        d = os.path.join(self.tmp, "run%d" % self._n, "hooks")
        os.makedirs(d)
        shutil.copy(os.path.join(HOOKS, filename), d)
        if library_text is not None:
            with open(os.path.join(d, "_hooklib.py"), "w", encoding="utf-8") as f:
                f.write(library_text)
        return subprocess.run([sys.executable, "-I", os.path.join(d, filename)], input=b"{}",
                              capture_output=True, timeout=60)

    def test_blocking_gates_exit_2_when_hooklib_is_missing_or_broken(self):
        for stem in ("main-readonly", "subagent-worktree"):
            for label, library_text in (("alone", None), ("broken _hooklib.py", "def (:\n")):
                with self.subTest(gate=stem, case=label):
                    r = self._run_alone(MIGRATED[stem], library_text)
                    self.assertEqual(r.returncode, 2, r.stderr.decode("utf-8", "replace"))
                    lines = r.stderr.decode("utf-8", "replace").splitlines()
                    self.assertEqual(len(lines), 1, lines)
                    self.assertIn("_hooklib.py could not be loaded", lines[0])
                    self.assertIn("rerun deploy.sh", lines[0])

    def test_dirty_check_fails_open_when_hooklib_is_missing_or_broken(self):
        for label, library_text in (("alone", None), ("broken _hooklib.py", "def (:\n")):
            with self.subTest(case=label):
                r = self._run_alone(MIGRATED["main-dirty-check"], library_text)
                self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
                self.assertEqual(r.stdout, b"")
                self.assertEqual(r.stderr, b"")


if __name__ == "__main__":
    unittest.main()
