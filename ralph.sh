#!/usr/bin/env bash
set -euo pipefail

# Ralph loop: calls the model, extracts fenced code blocks, writes files.
# Appends a timestamped log to ralph-log.md. No git writes.

MAX=${1:-5}
MODEL="${VIRGIL_MODEL:-openrouter/deepseek/deepseek-v4-flash}"
LOG="ralph-log.md"

for ((i=1; i<=MAX; i++)); do
  {
    echo ""
    echo "## Iteration $i — $(date '+%Y-%m-%d %H:%M:%S')"
    echo ""

    python - << 'PY'
import os, re, sys
from pathlib import Path
import litellm

model = os.environ.get("VIRGIL_MODEL", "openrouter/deepseek/deepseek-v4-flash")
api_key = os.environ["OPENROUTER_API_KEY"]

prompt = Path("PROMPT.md").read_text()
plan = Path("IMPLEMENTATION_PLAN.md").read_text()
full = (
    prompt
    + "\n\nCurrent plan:\n"
    + plan
    + "\n\nRespond with the complete updated files using fenced code blocks. "
    "Start each block with a comment line `# file: filename` "
    "(or put the filename on the line immediately before the fence). "
    "Include the complete updated IMPLEMENTATION_PLAN.md if you change it."
)

resp = litellm.completion(
    model=model,
    messages=[{"role": "user", "content": full}],
    api_key=api_key,
)
content = resp.choices[0].message.content
print("----- model reply -----")
print(content)
print("----- end reply -----")

pattern = re.compile(
    r"(?:^|\n)(?:#{1,3}\s*)?([^\n`]+\.(?:py|md|toml|sh|txt))?\s*\n?```(?:python|markdown|md|toml|sh|bash|text)?\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)

written = []
for match in pattern.finditer(content):
    filename_hint = match.group(1)
    code = match.group(2).strip()
    if not code:
        continue

    file_match = re.search(r"^#\s*file:\s*(\S+)", code, re.MULTILINE)
    if file_match:
        filename = file_match.group(1).strip()
        code = re.sub(r"^#\s*file:\s*\S+\s*\n?", "", code, count=1, flags=re.MULTILINE).strip()
    elif filename_hint:
        filename = filename_hint.strip()
    else:
        if "<promise>" in code or code.startswith("# Virgil"):
            filename = "IMPLEMENTATION_PLAN.md"
        elif "import litellm" in code or "def main" in code:
            filename = "virgil.py"
        else:
            print(f"Skipping unnamed block (first line: {code.splitlines()[0][:60]!r})", file=sys.stderr)
            continue

    Path(filename).write_text(code + "\n")
    written.append(filename)
    print(f"Wrote {filename}")

if not written:
    print("No files written this iteration.", file=sys.stderr)
PY

    echo ""
    echo "---"
  } | tee -a "$LOG"

  if grep -q '<promise>DONE</promise>' IMPLEMENTATION_PLAN.md; then
    echo "Done." | tee -a "$LOG"
    break
  fi
done
