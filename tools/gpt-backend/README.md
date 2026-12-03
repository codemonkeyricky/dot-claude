# gpt-backend

Use `claude-gpt` to run Claude Code on GPT through your ChatGPT Plus/Pro subscription. To opt into native Claude Haiku for executor calls while keeping the main session on GPT, launch a fresh session from the repository checkout with:

```sh
CLAUDE_LOCAL_KILL=no tools/gpt-backend/claude-gpt --hybrid
```

See the [detailed setup and usage guide](GPT-BACKEND.md) for prerequisites, routing details, and safety notes.

`claude-gpt` runs the Claude Code frontend on GPT models through a ChatGPT Plus/Pro subscription, via the [claude-code-proxy](https://github.com/raine/claude-code-proxy) (no API key). The model is remote; nothing runs locally.

Files here:

- `claude-gpt`: the launcher. Starts the proxy on demand and runs `claude` with generated settings.
- `claude-code-proxy.service`: optional systemd user unit template for the proxy (not enabled by default).
- `GPT-BACKEND.md`: the setup and usage guide, written as steps for a coding agent. Start there.

Dependency: `claude-gpt` sources `../local-llm/config.sh` and runs `../local-llm/claude-kill-bg.sh`, so keep `tools/local-llm/` in the same checkout. The `local-llm` name refers only to that shared-launcher directory.
