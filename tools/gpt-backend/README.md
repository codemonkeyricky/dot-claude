# gpt-backend

Use `claude-hybrid gpt` to run Claude Code on GPT through your ChatGPT Plus/Pro subscription. To keep the main session on GPT while executor calls go to a real Claude Haiku, use `claude-hybrid gpt-haiku`. Run either from the repository checkout:

```sh
tools/local-llm/claude-hybrid gpt
tools/local-llm/claude-hybrid gpt-haiku
```

See the [detailed setup and usage guide](GPT-BACKEND.md) for prerequisites, routing details, and safety notes.

The GPT backend uses the [claude-code-proxy](https://github.com/raine/claude-code-proxy) (no API key). The model is remote; nothing runs locally. GPT requests go through the `claude-hybrid` router on `127.0.0.1:4000` to the proxy on `127.0.0.1:18765`.

Files here:

- `claude-code-proxy.service`: optional systemd user unit template for the proxy (not enabled by default; `claude-hybrid` starts it on demand).
- `GPT-BACKEND.md`: the setup and usage guide, written as steps for a coding agent. Start there.

The launcher itself is `tools/local-llm/claude-hybrid`. It sources `../local-llm/config.sh` and `../local-llm/hybrid-models.conf`, and runs `../local-llm/claude-kill-bg.sh`, so keep `tools/local-llm/` in the same checkout. The `local-llm` name refers only to that shared directory.
