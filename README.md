# virgil

A thin CLI for calling LLMs from the terminal.

This is an experiment in keeping the tooling small: a lightweight markdown-driven loop (`ralph.py`) on top of LiteLLM that can edit the project itself. It is not a framework.

## What it does right now

- Reads a prompt from a CLI argument or stdin
- Calls a model via LiteLLM (default: configured in `models.toml`)
- Streams the reply to stdout
- Accepts `-m` to switch models
- Includes a stateless `.md`-driven Ralph loop (`ralph.py`) with plan checklists, model presets, reasoning effort, diffs, and verification hooks

## Setup

Requires Python 3.11+ (uses stdlib `tomllib`) and `litellm`:

```bash
pip install litellm
export OPENROUTER_API_KEY="your-key-here"
cp models.example.toml models.toml
```

Edit `models.toml` with your preferred models, or optionally override the fallback default model with `DEFAULT_MODEL` if `default_model` is not set in `models.toml`.

## Configuration (`models.toml`)

Copy `models.example.toml` to `models.toml` (gitignored) to configure your default model and optional shortcuts:

```toml
default_model = "openrouter/google/gemini-4-hydrogen"
default_reasoning_effort = "high"

[models]
hydrogen = "openrouter/google/gemini-4-hydrogen"
hydrogen-med = { model = "openrouter/google/gemini-4-hydrogen", reasoning_effort = "medium" }
neon-high = { model = "openrouter/google/gemini-4-neon", reasoning_effort = "high" }
```

- `ralph.py` reads `default_model`, `default_reasoning_effort`, and `[models]` shortcuts (selectable via `-m` and overridden with `-r`).

## Ralph loop (`ralph.py`)

The project includes `ralph.py`, a stateless markdown-driven loop that executes a plan file one step at a time. Each iteration reads `PROMPT.md`, the active plan file, and any declared context files, applies returned `<file>` blocks, and logs the run to `ralph-log.md`.

### Plan file format

Plans live in `plans/*.md` (working plans are gitignored; see `plans/example-plan.md` for a template) and use standard Markdown checkboxes, with an optional `files:` header at the top to declare editable context files:

```markdown
files: ralph.py, README.md

# Plan: Example

- [ ] 1. First small task
- [ ] 2. Second small task
```

By default, Ralph runs 1 iteration (`-n 1`), completes 1 unchecked item per iteration, skips calling the model if all checklist items are already marked `[x]`, and never runs `git add` or `git commit`.

### Examples

```bash
# Run 1 iteration against a plan file
python3 ralph.py -p plans/my-plan.md

# Preview resolved config and assembled prompt without calling the model
python3 ralph.py -p plans/my-plan.md --dry-run

# Include editable context files, show diffs, and run a verification command
python3 ralph.py -p plans/my-plan.md -f ralph.py --diff --verify "python3 -m py_compile ralph.py"

# Use a models.toml shortcut and override reasoning effort
python3 ralph.py -p plans/my-plan.md -m neon-high -r medium

# Run up to 3 iterations and allow creating new files inside the repo
python3 ralph.py -p plans/my-plan.md -n 3 --allow-new
```

## Project layout

- `ralph.py` — stateless `.md`-driven iteration loop
- `PROMPT.md` — default system/task instructions used by Ralph
- `models.example.toml` — template for local `models.toml` (default model, reasoning effort, and model shortcuts; `models.toml` is gitignored)
- `plans/` — plan markdown files (`example-*.md` tracked as templates; working plans gitignored)

## What's next

- Council mode (parallel models → anonymized review → chairman synthesis)
- Cleaner config (shared `models.toml` shortcuts/presets, optional config directory)
- Neovim pipe helpers so visual selections can go straight to virgil
- Keep the Ralph loop as the main way the project grows itself

## Acknowledgments

The external-state loop is Geoffrey Huntley’s Ralph Wiggum technique:  
https://ghuntley.com/ralph/

The multi-model peer-review pattern (planned) is Andrej Karpathy’s LLM Council:  
https://github.com/karpathy/llm-council

## License

MIT
