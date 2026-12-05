#!/usr/bin/env bash
# One-time (and idempotent) setup for claude-hybrid:
# checks ollama, starts the server, verifies the model is pulled, warms it, and links claude-hybrid into ~/.local/bin.
# It also removes the old launcher symlinks (claude-gpt, claude-local, claude-local-all, claude-route, claude-anthropic).
# Never pulls a model automatically. If the default tag qwen3-coder:30b is missing but qwen3-coder:latest is
# pulled, it creates the 30b tag from it with `ollama cp` (no extra disk: the weights are shared).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=config.sh
source "$DIR/config.sh"

OLLAMA_BIN="${OLLAMA_BIN:-$(command -v ollama || echo /usr/local/bin/ollama)}"

model_present() { # $1 = name:tag, checked against the global $list
  printf '%s\n' "$list" | awk -v m="$1" 'NR>1 && $1==m {found=1} END {exit !found}'
}

echo "== ollama binary"
if [[ ! -x "$OLLAMA_BIN" ]]; then
  echo "FAIL: ollama not found (looked for $OLLAMA_BIN). Install ollama first." >&2
  exit 1
fi
echo "ok: $OLLAMA_BIN ($("$OLLAMA_BIN" --version 2>/dev/null | tail -n 1))"

echo "== server"
"$DIR/ollama-up.sh"

echo "== model: $LOCAL_LLM_MODEL"
want="$LOCAL_LLM_MODEL"
if [[ "$want" != *:* ]]; then want="$want:latest"; fi
list="$("$OLLAMA_BIN" list)"
if ! model_present "$want" && [[ "$want" == "qwen3-coder:30b" ]] && model_present "qwen3-coder:latest"; then
  echo "note: $want is not pulled, but qwen3-coder:latest is. Creating $want from it with ollama cp (no extra disk, the weights are shared)."
  "$OLLAMA_BIN" cp qwen3-coder:latest "$want"
  list="$("$OLLAMA_BIN" list)"
fi
if ! model_present "$want"; then
  echo "FAIL: model '$LOCAL_LLM_MODEL' is not pulled. Not pulling automatically." >&2
  echo "Free disk on home filesystem:" >&2
  df -h ~ >&2
  echo "To pull it (needs free disk for the download), run:" >&2
  echo "  $OLLAMA_BIN pull $LOCAL_LLM_MODEL" >&2
  exit 1
fi
echo "ok: $want is pulled"

echo "== warm model"
"$OLLAMA_BIN" run "$LOCAL_LLM_MODEL" "hi" >/dev/null
echo "ok: warmed $LOCAL_LLM_MODEL"

echo "== symlink"
BIN_DIR="$HOME/.local/bin"
mkdir -p "$BIN_DIR"

# link_launcher NAME TARGET: point ~/.local/bin/NAME at TARGET. An existing symlink is replaced;
# a regular file is left alone with a warning.
link_launcher() {
  local name="$1" target="$2" dest="$BIN_DIR/$1"
  if [[ -e "$dest" && ! -L "$dest" ]]; then
    echo "WARN: $dest is a regular file, not a symlink; left in place. Move it aside to install $name." >&2
    return 0
  fi
  ln -sfn "$target" "$dest"
  echo "ok: $dest -> $target"
}

# remove_old_launcher NAME: delete ~/.local/bin/NAME only when it is a symlink (a dangling one counts).
remove_old_launcher() {
  local dest="$BIN_DIR/$1"
  if [[ -L "$dest" ]]; then
    rm -f "$dest"
    echo "removed: $dest (old launcher symlink)"
  elif [[ -e "$dest" ]]; then
    echo "WARN: $dest is a regular file, not a symlink; left in place. Remove it by hand if it is an old launcher." >&2
  fi
}

link_launcher claude-hybrid "$DIR/claude-hybrid"
for old in claude-gpt claude-local claude-local-all claude-route claude-anthropic; do
  remove_old_launcher "$old"
done

case ":$PATH:" in
  *":$HOME/.local/bin:"*) echo "ok: ~/.local/bin is on PATH" ;;
  *)
    echo "WARN: ~/.local/bin is not on PATH. Add this line to ~/.bashrc:"
    echo '  export PATH="$HOME/.local/bin:$PATH"'
    ;;
esac

cat <<'EOF'

== migration from the old launchers
claude-gpt -> claude-hybrid gpt
claude-gpt --hybrid -> claude-hybrid gpt-haiku
claude-hybrid (old) -> claude-hybrid exec-local
claude-local-all -> claude-hybrid local
claude-local -> claude-hybrid --direct local
claude-anthropic -> claude-hybrid (default) or stock claude

notes:
- A router that is already running keeps the old code: restart it with `systemctl --user restart hybrid-proxy`,
  or run `tools/local-llm/hybrid-proxy.sh down` and then start claude-hybrid again. A plain restart re-runs whatever
  path the installed unit points to; `tools/local-llm/install.sh` installs or repoints that service file.
- If a shell startup file (e.g. ~/.bashrc) defines a `claude()` function that calls claude-route, delete that function.
  This script does not edit shell files.
- An old `claude-gpt --hybrid` router listens on port 18766 and writes its pid to
  ~/.local/state/claude-local/hybrid-proxy-gpt.pid. hybrid-proxy.sh no longer manages that profile. Once no session
  uses it, stop that pid by hand.
EOF

echo "setup complete. Run: claude-hybrid -p \"...\""
