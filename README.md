# virgil

LLM-centric development tools and techniques from the terminal.

This is currently an experiment in keeping the tooling small: a) a cli only version of Karpathy's Council (`council.py`), and b) a lightweight markdown-driven loop (`ralph.py`) on top of LiteLLM that can work from the council output. It is not a framework.

## What it does right now
### council.py
- Pretty much wholesale adopted from Karpathy's Council but cli only.  Still experimental but see usage examples below
  
### ralph.py
- Includes a stateless `.md`-driven Ralph loop (`ralph.py`) with plan checklists, model presets, reasoning effort, diffs, and verification hooks
- Calls a model via LiteLLM (default: configured in `models.toml`)
- Accepts `-m` to switch models

### used sequentially
- `council.py` to generate ralph wiggum `.md` plans to feed into the `ralph.py` loop.  see examples below.

## Setup

Requires Python 3.11+ (uses stdlib `tomllib`) and `litellm` and is currently openrouter focused:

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

## Council (`council.py`)

`council.py` is experimentally functional. It runs a backend-only multi-model council using `council.toml` (copied from `council.example.toml`) and `rich`, tracks token usage and costs, saves Markdown reports to `output_dir`, and can also output a Ralph-ready plan to `ralph_output_dir`.

[Check out an example summary output here!](council_summary_examples/20261129-152601-compare-sqllite-vs-duck-db-for-local-analytics.md)

### Examples

```bash
# One-time setup
pip install rich
cp council.example.toml council.toml

# Run a 3-stage council (answers -> peer ranking -> chairman synthesis)
python3 council.py "Compare SQLite vs DuckDB for local analytics"

# Run 2-stage mode (skip peer ranking)
python3 council.py --no-ranking "Compare SQLite vs DuckDB for local analytics"

# Generate both a council report and a Ralph plan file
python3 council.py --ralph "Add a --dry-run flag to export CSV stats"

# Run Ralph against the generated plan
python3 ralph.py -p plans/<generated-plan>.md -n 3
```

## Project layout

- `ralph.py` — stateless `.md`-driven iteration loop
- `PROMPT.md` — default system/task instructions used by Ralph
- `models.example.toml` — template for local `models.toml` (default model, reasoning effort, and model shortcuts; `models.toml` is gitignored)
- `plans/` — plan markdown files (`example-*.md` tracked as templates; working plans gitignored)

## What's next

- Council mode (parallel models → anonymized review → chairman synthesis)
- Cleaner config (shortcuts/presets, optional config directory)
- Neovim pipe helpers so visual selections can go straight to virgil
- Keep the Ralph loop as the main way the project grows itself

## Acknowledgments

The external-state loop is Geoffrey Huntley’s Ralph Wiggum technique:  
https://ghuntley.com/ralph/

The multi-model peer-review pattern (planned) is Andrej Karpathy’s LLM Council:  
https://github.com/karpathy/llm-council

## License

MIT
