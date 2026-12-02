import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "tools/gpt-backend/claude-gpt"
UNIT = ROOT / "tools/gpt-backend/claude-code-proxy.service"


def run_launcher(tmp_path, overrides=None):
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    config_dir = home / ".config"
    auth_file = config_dir / "claude-code-proxy/codex/auth.json"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text('{"dummy":true}\n')
    bin_dir.mkdir()

    curl = bin_dir / "curl"
    curl.write_text("#!/bin/sh\nexit 0\n")
    curl.chmod(0o755)
    claude = bin_dir / "claude"
    claude.write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$@\" >\"$CAPTURE_ARGS\"\n"
        "printf 'ANTHROPIC_DEFAULT_OPUS_MODEL=%s\\n' \"$ANTHROPIC_DEFAULT_OPUS_MODEL\" >\"$CAPTURE_ENV\"\n"
        "printf 'ANTHROPIC_DEFAULT_HAIKU_MODEL=%s\\n' \"$ANTHROPIC_DEFAULT_HAIKU_MODEL\" >>\"$CAPTURE_ENV\"\n"
        "printf 'CLAUDE_CODE_SUBAGENT_MODEL=%s\\n' \"$CLAUDE_CODE_SUBAGENT_MODEL\" >>\"$CAPTURE_ENV\"\n"
        "printf 'CLAUDE_CODE_SUBAGENT_MODEL_FORCE=%s\\n' \"$CLAUDE_CODE_SUBAGENT_MODEL_FORCE\" >>\"$CAPTURE_ENV\"\n"
    )
    claude.chmod(0o755)

    capture_args = tmp_path / "args"
    capture_env = tmp_path / "env"
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(config_dir),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
        "CAPTURE_ARGS": str(capture_args),
        "CAPTURE_ENV": str(capture_env),
        "CLAUDE_LOCAL_KILL": "no",
        # Prove that inherited harness pins cannot defeat role alias routing.
        "CLAUDE_CODE_SUBAGENT_MODEL": "inherited-haiku-pin",
        "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "inherited-forced-haiku-pin",
    }
    env.update(overrides or {})
    result = subprocess.run(
        [str(LAUNCHER), "-p", "offline-test"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    args = capture_args.read_text().splitlines()
    settings_path = Path(args[args.index("--settings") + 1])
    settings = json.loads(settings_path.read_text())
    child_env = dict(line.split("=", 1) for line in capture_env.read_text().splitlines() if "=" in line)
    return settings, child_env


def test_defaults_route_aliases_and_clear_inherited_subagent_pins(tmp_path):
    settings, child_env = run_launcher(tmp_path)
    env = settings["env"]

    assert env["ANTHROPIC_MODEL"] == "gpt-6.2-sol[1m]"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "gpt-6.2-sol[1m]"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "gpt-6.1-terra[1m]"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "gpt-6-luna[1m]"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "gpt-6-luna[1m]"
    for key in ("CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL_FORCE"):
        assert env[key] == ""
        assert child_env[key] == ""
    assert settings["effortLevel"] == "high"
    assert settings["model"] == "gpt-6.2-sol[1m]"


def test_model_overrides_and_launcher_environment(tmp_path):
    settings, child_env = run_launcher(
        tmp_path,
        {
            "GPT_MODEL_MAIN": "main-override[1m]",
            "GPT_MODEL_SONNET": "sonnet-override[1m]",
            "GPT_MODEL_SMALL": "small-override[1m]",
        },
    )
    env = settings["env"]

    assert env["ANTHROPIC_MODEL"] == "main-override[1m]"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "main-override[1m]"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "sonnet-override[1m]"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "small-override[1m]"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "small-override[1m]"
    assert settings["model"] == "main-override[1m]"
    assert settings["effortLevel"] == "high"
    assert child_env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "main-override[1m]"
    assert child_env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "small-override[1m]"


def test_service_keeps_loopback_and_sets_upstream_effort():
    service = UNIT.read_text()
    assert "Environment=CCP_BIND_ADDRESS=127.0.0.1" in service
    assert "Environment=CCP_CODEX_EFFORT=high" in service
