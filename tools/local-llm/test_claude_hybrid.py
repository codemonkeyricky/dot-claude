#!/usr/bin/env python3
"""Tests for tools/local-llm/claude-hybrid.

Run: python3 -I tools/local-llm/test_claude_hybrid.py

Each test copies tools/local-llm to a temp dir and replaces hybrid-proxy.sh, ollama-up.sh and claude-kill-bg.sh
with recording stubs. Stub claude, systemctl, curl and ollama (first on PATH) append one JSON line per call
(name, argv, env, and the --settings JSON when present) to a per-run log.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
GPT_ID = "gpt-6.2-sol[1m]"
LUNA_ID = "gpt-6-luna[1m]"
INHERITED_PINS = {
    # Inherited harness pins must not defeat role-alias routing (ported from claude-gpt's test).
    "CLAUDE_CODE_SUBAGENT_MODEL": "inherited-haiku-pin",
    "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "inherited-forced-pin",
}

RECORDER = r'''
import json, os, sys
name = sys.argv[1]
args = sys.argv[2:]
rec = {"name": name, "argv": args, "env": dict(os.environ), "settings": None, "settings_path": None}
if "--settings" in args:
    rec["settings_path"] = args[args.index("--settings") + 1]
    with open(rec["settings_path"], encoding="utf-8") as fh:
        rec["settings"] = json.load(fh)
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\n")
if name == "ollama" and args[:1] == ["list"]:
    print("NAME ID SIZE MODIFIED")
    with open(os.environ["STUB_OLLAMA_TAGS"], encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                print(line.strip() + " abc123 4.7GB now")
if name == "claude-kill-bg.sh" and "--count" in args:
    print(os.environ.get("STUB_STALE_COUNT", "0"))
'''


def write_stub(path, name, recorder):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\nexec %s -I %s %s \"$@\"\n"
                 % (shlex.quote(sys.executable), shlex.quote(recorder), shlex.quote(name)))
    os.chmod(path, 0o755)


class Run:
    def __init__(self, rc, out, err, calls):
        self.rc, self.out, self.err, self.calls = rc, out, err, calls

    def named(self, name):
        return [c for c in self.calls if c["name"] == name]

    def claude(self):
        recs = self.named("claude")
        assert len(recs) == 1, self.err
        return recs[0]


class ClaudeHybridTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="claude-hybrid-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "local-llm")
        shutil.copytree(SRC_DIR, self.root)
        recorder = os.path.join(self.tmp, "recorder.py")
        with open(recorder, "w", encoding="utf-8") as fh:
            fh.write(RECORDER)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        for name in ("claude", "systemctl", "curl", "ollama"):
            write_stub(os.path.join(self.bin, name), name, recorder)
        for name in ("hybrid-proxy.sh", "ollama-up.sh", "claude-kill-bg.sh"):
            write_stub(os.path.join(self.root, name), name, recorder)
        self.xdg = os.path.join(self.tmp, "xdg")
        self.auth = os.path.join(self.xdg, "claude-code-proxy", "codex", "auth.json")
        os.makedirs(os.path.dirname(self.auth))
        with open(self.auth, "w", encoding="utf-8") as fh:
            fh.write('{"dummy": true}\n')
        self.tags = os.path.join(self.tmp, "tags.txt")
        self.set_tags(["qwen3.8:27b"])
        self.state = os.path.join(self.tmp, "state", "claude-local")
        self.base_env = {
            "PATH": self.bin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.path.join(self.tmp, "home"),
            "XDG_CONFIG_HOME": self.xdg,
            "XDG_STATE_HOME": os.path.join(self.tmp, "state"),
            "LOCAL_LLM_STATE_DIR": self.state,
            "OLLAMA_BIN": os.path.join(self.bin, "ollama"),
            "STUB_OLLAMA_TAGS": self.tags,
            "HYBRID_PORT": "4000",
            "CLAUDE_LOCAL_KILL": "no",
        }
        self.runs = 0

    def set_tags(self, tags):
        with open(self.tags, "w", encoding="utf-8") as fh:
            fh.write("".join(t + "\n" for t in tags))

    def run_launcher(self, *args, env=None):
        self.runs += 1
        log = os.path.join(self.tmp, "calls-%d.jsonl" % self.runs)
        full = dict(self.base_env)
        full["STUB_LOG"] = log
        full.update(env or {})
        proc = subprocess.run([os.path.join(self.root, "claude-hybrid"), *args], env=full, cwd=self.tmp,
                              capture_output=True, text=True, timeout=60, check=False)
        calls = []
        if os.path.exists(log):
            with open(log, encoding="utf-8") as fh:
                calls = [json.loads(line) for line in fh if line.strip()]
        return Run(proc.returncode, proc.stdout, proc.stderr, calls)

    def ok(self, run):
        self.assertEqual(run.rc, 0, run.err + run.out)

    def rejected(self, run, msg=None):
        self.assertEqual(run.rc, 2, run.err + run.out)
        if msg:
            self.assertIn(msg, run.err)

    def mode(self):
        with open(os.path.join(self.state, ".mode"), encoding="utf-8") as fh:
            return fh.read().strip()

    def stale_args(self, run):
        return [c["argv"] for c in run.named("claude-kill-bg.sh")]

    # Settings and pins for each backend mix.

    def test_sol_sol_haiku_pins_settings_and_router(self):
        run = self.run_launcher("sol/sol/haiku", env=INHERITED_PINS)
        self.ok(run)
        rec = run.claude()
        env, settings = rec["env"], rec["settings"]
        self.assertEqual(env["ANTHROPIC_MODEL"], "opusplan")
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], GPT_ID)
        self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], GPT_ID)
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "claude-haiku-5-5")
        self.assertEqual(env["ANTHROPIC_SMALL_FAST_MODEL"], "claude-haiku-5-5")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL"], "")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"], "")
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:4000")
        self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "272000")
        self.assertEqual(env["CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK"], "1")
        self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertEqual(env["DISABLE_TELEMETRY"], "1")
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)  # an Anthropic slot keeps OAuth
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("LOCAL_DISPATCH", env)
        self.assertNotIn("CLAUDE_LOCAL", env)
        self.assertEqual(env["CLAUDE_HYBRID"], "main=%s plan=%s exec=claude-haiku-5-5" % (GPT_ID, GPT_ID))
        settings_env = settings["env"]
        self.assertEqual(settings["model"], "opusplan")
        self.assertEqual(settings["autoCompactWindow"], 272000)
        self.assertEqual(settings_env["CLAUDE_CODE_SUBAGENT_MODEL"], "")
        self.assertEqual(settings_env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"], "")
        self.assertEqual(settings_env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:4000")
        self.assertEqual(settings["modelSettings"], {GPT_ID: {"effortLevel": "high"}})
        self.assertEqual(rec["argv"][0], "--settings")
        self.assertIn("claude-hybrid: main=%s plan=%s exec=claude-haiku-5-5 (anthropic+gpt via :4000)"
                      % (GPT_ID, GPT_ID), run.err)
        proxy = run.named("hybrid-proxy.sh")
        self.assertEqual(proxy[0]["argv"], ["up", "--quiet"])
        self.assertEqual(proxy[0]["env"]["HYBRID_GPT_URL"], "http://127.0.0.1:18765")
        self.assertIn(["--stale-for", "hybrid", "--match-config", "--count"], self.stale_args(run))
        self.assertEqual(self.mode(), "hybrid")

    def test_gpt_haiku_preset_matches_sol_sol_haiku(self):
        run = self.run_launcher("gpt-haiku")
        self.ok(run)
        env = run.claude()["env"]
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], GPT_ID)
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "claude-haiku-5-5")
        self.assertEqual(env["CLAUDE_HYBRID"], "main=%s plan=%s exec=claude-haiku-5-5" % (GPT_ID, GPT_ID))

    def test_gpt_preset_all_gpt_uses_dummy_token(self):
        run = self.run_launcher("gpt")
        self.ok(run)
        rec = run.claude()
        env = rec["env"]
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], LUNA_ID)
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "unused")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "")
        self.assertNotIn("LOCAL_DISPATCH", env)
        self.assertEqual(rec["settings"]["modelSettings"],
                         {GPT_ID: {"effortLevel": "high"}, LUNA_ID: {"effortLevel": "high"}})
        self.assertIn("(gpt via :4000)", run.err)

    def test_qwen_sol_haiku_local_main_compacts_for_local(self):
        self.set_tags([])
        run = self.run_launcher("qwen/sol/haiku")
        self.ok(run)
        rec = run.claude()
        env, settings = rec["env"], rec["settings"]
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], "qwen3.8:27b")
        self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], GPT_ID)
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "claude-haiku-5-5")
        self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "130000")
        self.assertEqual(env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "163840")
        self.assertEqual(settings["autoCompactWindow"], 130000)
        self.assertEqual(settings["modelSettings"],
                         {"qwen3.8:27b": {"effortLevel": "high"}, GPT_ID: {"effortLevel": "high"}})
        self.assertNotIn("LOCAL_DISPATCH", env)  # executors are on Anthropic
        self.assertEqual(len(run.named("ollama-up.sh")), 1)
        self.assertEqual(run.named("ollama-up.sh")[0]["argv"], ["--quiet"])
        self.assertIn("ollama pull qwen3.8:27b", run.err)
        self.assertIn("(anthropic+gpt+local via :4000)", run.err)

    def test_exec_local_preset_keeps_oauth_and_no_compact(self):
        run = self.run_launcher("exec-local")
        self.ok(run)
        rec = run.claude()
        env, settings = rec["env"], rec["settings"]
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], "claude-sonnet-5-5")
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "qwen3.8:27b")
        self.assertEqual(env["LOCAL_DISPATCH"], "subagents")
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", env)
        self.assertNotIn("autoCompactWindow", settings)
        self.assertEqual(settings["modelSettings"], {"qwen3.8:27b": {"effortLevel": "high"}})

    def test_local_preset_all_local(self):
        run = self.run_launcher("local")
        self.ok(run)
        rec = run.claude()
        env = rec["env"]
        self.assertEqual(env["LOCAL_DISPATCH"], "all")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "unused")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "")
        self.assertEqual(env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "163840")
        self.assertNotIn("CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK", env)
        self.assertEqual(rec["settings"]["modelSettings"], {"qwen3.8:27b": {"effortLevel": "high"}})
        self.assertIn("(local via :4000)", run.err)
        self.assertNotIn("ollama pull", run.err)

    def test_default_is_all_anthropic_stock(self):
        run = self.run_launcher()
        self.ok(run)
        rec = run.claude()
        env = rec["env"]
        self.assertNotIn("--settings", rec["argv"])
        self.assertIsNone(rec["settings"])
        for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_AUTH_TOKEN", "LOCAL_DISPATCH",
                    "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_LOCAL"):
            self.assertNotIn(key, env)
        self.assertEqual(run.named("hybrid-proxy.sh"), [])
        self.assertIn(["--stale-for", "anthropic", "--match-config", "--count"], self.stale_args(run))
        self.assertEqual(env["CLAUDE_HYBRID"],
                         "main=claude-sonnet-5-5 plan=claude-opus-5-5 exec=claude-haiku-5-5")
        self.assertIn("claude-hybrid: main=claude-sonnet-5-5 plan=claude-opus-5-5 exec=claude-haiku-5-5 (anthropic)",
                      run.err)
        self.assertEqual(self.mode(), "anthropic")

    def test_spec_from_environment_and_bad_environment_preset(self):
        run = self.run_launcher(env={"CLAUDE_HYBRID_SPEC": "local"})
        self.ok(run)
        self.assertEqual(run.claude()["env"]["LOCAL_DISPATCH"], "all")
        run = self.run_launcher(env={"CLAUDE_HYBRID_SPEC": "nosuch"})
        self.rejected(run, "unknown preset")

    def test_nonstock_anthropic_writes_pins_without_base_url(self):
        run = self.run_launcher("opus/opus/sonnet")
        self.ok(run)
        rec = run.claude()
        env, settings = rec["env"], rec["settings"]
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], "claude-opus-5-5")
        self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], "claude-opus-5-5")
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "claude-sonnet-5-5")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL"], "")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"], "")
        self.assertNotIn("ANTHROPIC_BASE_URL", env)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)
        self.assertNotIn("ANTHROPIC_BASE_URL", settings["env"])
        self.assertEqual(settings["modelSettings"], {})
        self.assertNotIn("autoCompactWindow", settings)
        self.assertEqual(run.named("hybrid-proxy.sh"), [])
        self.assertIn(["--stale-for", "anthropic", "--match-config", "--count"], self.stale_args(run))

    def test_plan_override_to_local_tag_and_missing_pull_warning(self):
        self.set_tags([])
        run = self.run_launcher("sol/sol/haiku", "--plan", "hf.co/x/y:q")
        self.ok(run)
        rec = run.claude()
        self.assertEqual(rec["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"], "hf.co/x/y:q")
        self.assertEqual(rec["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "272000")  # main is still gpt
        self.assertNotIn("LOCAL_DISPATCH", rec["env"])
        self.assertEqual(rec["settings"]["modelSettings"],
                         {GPT_ID: {"effortLevel": "high"}, "hf.co/x/y:q": {"effortLevel": "high"}})
        self.assertIn("ollama pull hf.co/x/y:q", run.err)
        self.assertIn("plan=hf.co/x/y:q", run.err)

    def test_local_dispatch_values(self):
        cases = {
            "sol/sol/haiku": None,
            "sol/sol/qwen": "subagents",
            "qwen/sol/qwen": "subagents",
            "sol/qwen/qwen": "all",
            "qwen/qwen/qwen": "all",
            "qwen/qwen/haiku": None,
        }
        for spec, expected in cases.items():
            with self.subTest(spec=spec):
                run = self.run_launcher(spec)
                self.ok(run)
                self.assertEqual(run.claude()["env"].get("LOCAL_DISPATCH"), expected)

    def test_gpt_family_rules_for_executor_ids(self):
        run = self.run_launcher("sol/sol/haiku", "--exec", "gpt-oss:20b")
        self.ok(run)
        self.assertEqual(run.claude()["env"]["LOCAL_DISPATCH"], "subagents")
        self.assertEqual(run.claude()["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "gpt-oss:20b")
        run = self.run_launcher("sol/sol/haiku", "--exec", "gpt-6-luna")
        self.ok(run)
        rec = run.claude()
        self.assertNotIn("LOCAL_DISPATCH", rec["env"])
        self.assertIn("gpt-6-luna", rec["settings"]["modelSettings"])
        self.assertIn("(gpt via :4000)", run.err)

    def test_direct_sets_claude_local_with_any_spec(self):
        run = self.run_launcher("qwen/qwen/qwen", "--direct")
        self.ok(run)
        self.assertEqual(run.claude()["env"]["CLAUDE_LOCAL"], "1")
        run = self.run_launcher("sol/sol/haiku", "--direct")
        self.ok(run)
        self.assertEqual(run.claude()["env"]["CLAUDE_LOCAL"], "1")
        run = self.run_launcher("--direct")
        self.ok(run)
        self.assertEqual(run.claude()["env"]["CLAUDE_LOCAL"], "1")
        self.assertIsNone(run.claude()["settings"])
        run = self.run_launcher("qwen/qwen/qwen")
        self.ok(run)
        self.assertNotIn("CLAUDE_LOCAL", run.claude()["env"])

    def test_inherited_launcher_variables_are_scrubbed(self):
        run = self.run_launcher(env={
            "ANTHROPIC_BASE_URL": "http://bogus:1",
            "ANTHROPIC_AUTH_TOKEN": "x",
            "ANTHROPIC_API_KEY": "y",
            "ANTHROPIC_MODEL": "m",
            "LOCAL_DISPATCH": "all",
            "CLAUDE_LOCAL": "1",
            "CLAUDE_ROUTER": "1",
            "CLAUDE_ROUTE_ACTIVE": "1",
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "9",
            "CLAUDE_HYBRID": "stale",
            "HYBRID_GPT_URL": "http://bogus",
            "ANTHROPIC_CUSTOM_HEADERS": "x-local-dispatch: all\nx-keep: 1",
        })
        self.ok(run)
        env = run.claude()["env"]
        for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL",
                    "LOCAL_DISPATCH", "CLAUDE_LOCAL", "CLAUDE_ROUTER", "CLAUDE_ROUTE_ACTIVE",
                    "CLAUDE_CODE_MAX_CONTEXT_TOKENS", "HYBRID_GPT_URL"):
            self.assertNotIn(key, env)
        self.assertEqual(env["ANTHROPIC_CUSTOM_HEADERS"], "x-keep: 1")
        self.assertEqual(env["CLAUDE_HYBRID"], "main=claude-sonnet-5-5 plan=claude-opus-5-5 exec=claude-haiku-5-5")
        run = self.run_launcher(env={"ANTHROPIC_CUSTOM_HEADERS": "x-local-dispatch: all"})
        self.ok(run)
        self.assertNotIn("ANTHROPIC_CUSTOM_HEADERS", run.claude()["env"])

    def test_user_models_conf_overrides_and_extends(self):
        models = os.path.join(self.xdg, "claude-hybrid", "models.conf")
        os.makedirs(os.path.dirname(models))
        with open(models, "w", encoding="utf-8") as fh:
            fh.write('HYBRID_PRESETS[mine]="qwen/sol/haiku"\n'
                     'HYBRID_ALIASES[fable]="claude-fable-6-0"\n'
                     'HYBRID_EFFORT[gpt]="medium"\n')
        run = self.run_launcher("mine", "--exec", "fable")
        self.ok(run)
        rec = run.claude()
        self.assertEqual(rec["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "claude-fable-6-0")
        self.assertEqual(rec["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"], "qwen3.8:27b")
        self.assertEqual(rec["settings"]["modelSettings"],
                         {"qwen3.8:27b": {"effortLevel": "high"}, GPT_ID: {"effortLevel": "medium"}})

    def test_gpt_auth_missing_exits_1(self):
        os.remove(self.auth)
        run = self.run_launcher("sol/sol/haiku")
        self.assertEqual(run.rc, 1, run.err)
        self.assertIn("not logged in", run.err)

    def test_extra_args_pass_through(self):
        run = self.run_launcher("qwen/qwen/qwen", "-p", "hello world", "--model", "x")
        self.ok(run)
        self.assertEqual(run.claude()["argv"][2:], ["-p", "hello world", "--model", "x"])
        run = self.run_launcher("sol/sol/haiku", "--", "--foo")
        self.ok(run)
        self.assertEqual(run.claude()["argv"][2:], ["--foo"])
        run = self.run_launcher("-p", "hi")
        self.ok(run)
        self.assertEqual(run.claude()["argv"], ["-p", "hi"])
        run = self.run_launcher("nosuch")
        self.ok(run)
        self.assertEqual(run.claude()["argv"], ["nosuch"])

    def test_help_only_as_first_argument(self):
        for flag in ("--help", "-h"):
            run = self.run_launcher(flag)
            self.assertEqual(run.rc, 0, run.err)
            self.assertIn("usage: claude-hybrid", run.out)
            self.assertEqual(run.calls, [])
        run = self.run_launcher("sol/sol/haiku", "--help")
        self.ok(run)
        self.assertIn("--help", run.claude()["argv"])
        self.assertNotIn("usage:", run.out)

    def test_bad_specs_and_ids_exit_2(self):
        cases = [
            (("sol/sol",), None, "SPEC must be"),
            (("sol//haiku",), None, "SPEC must be"),
            (("/sol/haiku",), None, "SPEC must be"),
            (("sol/sol/haiku/x",), None, "SPEC must be"),
            (("sol/sol/ha iku",), None, "exec id"),
            (("sol/sol/haiku", "--main", 'a"b'), None, "main id"),
            (("sol/sol/haiku", "--plan", "x\\y"), None, "plan id"),
            (("sol/sol/haiku", "--exec", ""), None, "exec id"),
            (("sol/sol/haiku", "--main"), None, "needs an id"),
            (("sol/sol/haiku",), {"HYBRID_PORT": "0"}, "HYBRID_PORT"),
            (("sol/sol/haiku",), {"HYBRID_PORT": "70000"}, "HYBRID_PORT"),
            (("sol/sol/haiku",), {"GPT_PROXY_PORT": "abc"}, "GPT_PROXY_PORT"),
            (("sol/sol/haiku",), {"GPT_COMPACT_WINDOW": "abc"}, "GPT_COMPACT_WINDOW"),
            (("qwen/qwen/qwen",), {"LOCAL_LLM_COMPACT_WINDOW": "0"}, "LOCAL_LLM_COMPACT_WINDOW"),
            (("qwen/qwen/qwen",), {"LOCAL_LLM_CTX": "0"}, "LOCAL_LLM_CTX"),
        ]
        for args, env, msg in cases:
            with self.subTest(args=args, env=env):
                self.rejected(self.run_launcher(*args, env=env), msg)

    def test_stale_cleanup_and_mode_marker_for_hybrid(self):
        run = self.run_launcher("qwen/qwen/qwen")
        self.ok(run)
        self.assertIn(["--stale-for", "hybrid", "--match-config", "--count"], self.stale_args(run))
        self.assertEqual(self.mode(), "hybrid")

    def test_stale_calls_pass_match_config_and_configuration(self):
        run = self.run_launcher("--direct", "local", env={"STUB_STALE_COUNT": "2", "CLAUDE_LOCAL_KILL": "yes"})
        self.ok(run)
        expected = "main=qwen3.8:27b plan=qwen3.8:27b exec=qwen3.8:27b"
        count, kill = run.named("claude-kill-bg.sh")
        self.assertEqual(count["argv"], ["--stale-for", "hybrid", "--match-config", "--count"])
        self.assertEqual(kill["argv"], ["--stale-for", "hybrid", "--match-config", "--yes"])
        for rec in (count, kill):
            self.assertEqual(rec["env"]["CLAUDE_HYBRID"], expected)
            self.assertEqual(rec["env"]["CLAUDE_LOCAL"], "1")
        self.assertIn("found 2 stale daemon-tree", run.err)
        run = self.run_launcher("sol/sol/haiku", env={"CLAUDE_LOCAL": "1", "CLAUDE_HYBRID": "stale"})
        self.ok(run)
        count = run.named("claude-kill-bg.sh")[0]
        self.assertEqual(count["argv"], ["--stale-for", "hybrid", "--match-config", "--count"])
        self.assertNotIn("CLAUDE_LOCAL", count["env"])
        self.assertEqual(count["env"]["CLAUDE_HYBRID"], "main=%s plan=%s exec=claude-haiku-5-5" % (GPT_ID, GPT_ID))
        run = self.run_launcher(env={"CLAUDE_LOCAL_KILL": "yes", "STUB_STALE_COUNT": "1"})
        self.ok(run)
        self.assertEqual(run.named("claude-kill-bg.sh")[1]["argv"],
                         ["--stale-for", "anthropic", "--match-config", "--yes"])
        self.assertEqual(run.named("claude-kill-bg.sh")[1]["env"]["CLAUDE_HYBRID"],
                         "main=claude-sonnet-5-5 plan=claude-opus-5-5 exec=claude-haiku-5-5")

    def test_spec_may_follow_options(self):
        # --direct local: the preset after an option is SPEC, not a prompt for claude.
        run = self.run_launcher("--direct", "local")
        self.ok(run)
        rec = run.claude()
        self.assertEqual(rec["env"]["CLAUDE_LOCAL"], "1")
        self.assertEqual(rec["env"]["CLAUDE_HYBRID"], "main=qwen3.8:27b plan=qwen3.8:27b exec=qwen3.8:27b")
        self.assertEqual(rec["argv"][2:], [])  # non-stock: argv starts with --settings <path>
        self.assertEqual(rec["settings"]["modelSettings"], {"qwen3.8:27b": {"effortLevel": "high"}})
        self.assertIn("(local via :4000)", run.err)
        # --direct gpt: all GPT slots of the gpt preset, same rule.
        run = self.run_launcher("--direct", "gpt")
        self.ok(run)
        rec = run.claude()
        self.assertEqual(rec["env"]["CLAUDE_LOCAL"], "1")
        self.assertEqual(rec["env"]["CLAUDE_HYBRID"], "main=%s plan=%s exec=%s" % (GPT_ID, GPT_ID, LUNA_ID))
        self.assertEqual(rec["argv"][2:], [])
        # --main <id> <preset>: the override applies to the preset that follows.
        run = self.run_launcher("--main", "sonnet", "local")
        self.ok(run)
        rec = run.claude()
        self.assertEqual(rec["env"]["CLAUDE_HYBRID"], "main=claude-sonnet-5-5 plan=qwen3.8:27b exec=qwen3.8:27b")
        self.assertEqual(rec["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"], "claude-sonnet-5-5")
        self.assertNotIn("CLAUDE_LOCAL", rec["env"])
        self.assertEqual(rec["argv"][2:], [])
        # After --, the spec-like word is a prompt for claude.
        run = self.run_launcher("--direct", "--", "local")
        self.ok(run)
        rec = run.claude()
        self.assertEqual(rec["argv"], ["local"])
        self.assertEqual(rec["env"]["CLAUDE_HYBRID"], "main=claude-sonnet-5-5 plan=claude-opus-5-5 exec=claude-haiku-5-5")
        self.assertEqual(rec["env"]["CLAUDE_LOCAL"], "1")
        # A non-spec word is a prompt with the default preset.
        run = self.run_launcher("--direct", "fix the bug")
        self.ok(run)
        rec = run.claude()
        self.assertEqual(rec["argv"], ["fix the bug"])
        self.assertEqual(rec["env"]["CLAUDE_HYBRID"], "main=claude-sonnet-5-5 plan=claude-opus-5-5 exec=claude-haiku-5-5")
        self.assertEqual(rec["env"]["CLAUDE_LOCAL"], "1")
        self.assertIsNone(rec["settings"])
        # Only the first spec-like word is SPEC; a second one goes to claude.
        run = self.run_launcher("local", "gpt")
        self.ok(run)
        self.assertEqual(run.claude()["argv"][2:], ["gpt"])
        self.assertEqual(run.claude()["env"]["CLAUDE_HYBRID"], "main=qwen3.8:27b plan=qwen3.8:27b exec=qwen3.8:27b")
        run = self.run_launcher("--direct", "local", "-p", "hi")
        self.ok(run)
        self.assertEqual(run.claude()["argv"][2:], ["-p", "hi"])

    def test_distinct_specs_write_distinct_settings_files(self):
        first = self.run_launcher("sol/sol/haiku")
        self.ok(first)
        first_path = first.claude()["settings_path"]
        with open(first_path, encoding="utf-8") as fh:
            first_content = fh.read()
        second = self.run_launcher("qwen/qwen/qwen")
        self.ok(second)
        second_path = second.claude()["settings_path"]
        self.assertNotEqual(first_path, second_path)
        self.assertTrue(os.path.isfile(first_path))
        self.assertTrue(os.path.isfile(second_path))
        with open(first_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), first_content)
        self.assertIn(GPT_ID, first_content)
        self.assertNotIn("qwen3.8:27b", first_content)

    def test_same_spec_twice_reuses_settings_path(self):
        first = self.run_launcher("gpt")
        self.ok(first)
        second = self.run_launcher("gpt")
        self.ok(second)
        self.assertEqual(first.claude()["settings_path"], second.claude()["settings_path"])
        self.assertRegex(os.path.basename(first.claude()["settings_path"]),
                         r"^claude-hybrid\.[0-9]+\.settings\.json$")
        self.assertEqual(os.path.dirname(first.claude()["settings_path"]), self.state)

    def test_gpt_haiku_listed_in_usage_and_unknown_preset(self):
        run = self.run_launcher("--help")
        self.assertEqual(run.rc, 0, run.err)
        self.assertIn("gpt-haiku", run.out)
        run = self.run_launcher(env={"CLAUDE_HYBRID_SPEC": "nosuch"})
        self.rejected(run, "unknown preset")
        self.assertIn("gpt-haiku", run.err)


if __name__ == "__main__":
    unittest.main()
