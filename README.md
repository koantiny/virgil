# virgil

A thin CLI for calling LLMs from the terminal.

This is an experiment in keeping the tooling small: a single Python file on top of LiteLLM, plus a bash loop that can edit the project itself. It is not a framework.

## What it does right now

- Reads a prompt from stdin
- Calls a model (default: a cheap OpenRouter model)
- Streams the reply to stdout
- Accepts `-m` to switch models
- Optionally reads a default model from `models.toml`

## What's next

- Council mode (parallel models → anonymized review → chairman synthesis)
- Cleaner config (proper defaults, optional config directory)
- Neovim pipe helpers so visual selections can go straight to virgil
- Keep the Ralph loop as the main way the project grows itself

## Acknowledgments

The external-state loop is Geoffrey Huntley’s Ralph Wiggum technique:  
https://ghuntley.com/ralph/

The multi-model peer-review pattern (planned) is Andrej Karpathy’s LLM Council:  
https://github.com/karpathy/llm-council

## License

MIT
