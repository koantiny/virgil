#!/usr/bin/env python3
"""Ralph – a lightweight, stateless .md-driven iteration loop."""

import argparse
import difflib
import os
import re
import subprocess
import sys
import time
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple


DEFAULT_FALLBACK_MODEL = "openrouter/google/gemini-4-hydrogen"
MAX_VERIFY_OUTPUT_CHARS = 8000

FILE_BLOCK_RE = re.compile(
    r'<file\s+path=["\']([^"\']+)["\']\s*>\r?\n?(.*?)\r?\n?</file>',
    re.DOTALL,
)
DONE_RE = re.compile(r"^\s*<promise>DONE</promise>\s*$", re.MULTILINE)
PLAN_FILES_HEADER_RE = re.compile(
    r"^(?:<!--\s*)?files:\s*(.+?)(?:\s*-->)?\s*$",
    re.IGNORECASE,
)
TASK_OPEN_RE = re.compile(r"^\s*-\s*\[\s\]\s+", re.MULTILINE)
TASK_DONE_RE = re.compile(r"^\s*-\s*\[[xX]\]\s+", re.MULTILINE)


def load_models_config() -> Dict:
    """Load models.toml next to this script, returning an empty dict if missing or invalid."""
    config_path = Path(__file__).parent / "models.toml"
    if not config_path.exists():
        return {}
    try:
        with open(config_path, "rb") as f:
            return tomllib.load(f)
    except (tomllib.TOMLDecodeError, OSError) as e:
        print(f"Warning: could not read {config_path.name}: {e}", file=sys.stderr)
        return {}


def load_default_model(config: Optional[Dict] = None) -> str:
    """Resolve default model: models.toml -> DEFAULT_MODEL -> fallback."""
    if config is None:
        config = load_models_config()
    if "default_model" in config:
        return config["default_model"]

    if env_default := os.environ.get("DEFAULT_MODEL"):
        return env_default

    return DEFAULT_FALLBACK_MODEL


def normalize_reasoning_effort(value: Optional[str]) -> Optional[str]:
    """Normalize a reasoning effort string; return None if unset or 'off'."""
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned or cleaned == "off":
        return None
    return cleaned


def resolve_model_spec(
    raw_model: str,
    cli_reasoning: Optional[str],
    config: Dict,
) -> Tuple[str, Optional[str], Optional[str]]:
    """Resolve a model name or models.toml shortcut into (model, reasoning_effort, shortcut_name)."""
    models_table = config.get("models")
    shortcut_name: Optional[str] = None
    resolved_model = raw_model
    preset_reasoning_defined = False
    preset_reasoning: Optional[str] = None

    if isinstance(models_table, dict) and raw_model in models_table:
        entry = models_table[raw_model]
        shortcut_name = raw_model
        if isinstance(entry, str):
            resolved_model = entry.strip()
            if not resolved_model:
                raise ValueError(f"models.toml shortcut '{raw_model}' has an empty model string")
        elif isinstance(entry, dict):
            entry_model = entry.get("model")
            if not isinstance(entry_model, str) or not entry_model.strip():
                raise ValueError(
                    f"models.toml shortcut '{raw_model}' must define a non-empty 'model'"
                )
            resolved_model = entry_model.strip()
            if "reasoning_effort" in entry:
                preset_reasoning_defined = True
                preset_reasoning = normalize_reasoning_effort(entry["reasoning_effort"])
        else:
            raise ValueError(f"models.toml shortcut '{raw_model}' must be a string or table")

    if cli_reasoning is not None:
        reasoning_effort = normalize_reasoning_effort(cli_reasoning)
    elif preset_reasoning_defined:
        reasoning_effort = preset_reasoning
    else:
        reasoning_effort = normalize_reasoning_effort(config.get("default_reasoning_effort"))

    return resolved_model, reasoning_effort, shortcut_name


def normalize_repo_path(raw_path: str, repo_root: Path) -> str:
    """Validate that raw_path stays inside repo_root and return its relative POSIX path."""
    cleaned = raw_path.strip()
    if not cleaned:
        raise ValueError("empty file path")
    candidate = Path(cleaned)
    if candidate.is_absolute():
        raise ValueError(f"absolute path not allowed: {cleaned}")

    resolved = (repo_root / candidate).resolve()
    try:
        rel = resolved.relative_to(repo_root)
    except ValueError as exc:
        raise ValueError(f"path escapes repository root: {cleaned}") from exc

    return rel.as_posix()


def parse_plan_files_header(plan_text: str) -> List[str]:
    """Extract optional `files: a.py, b.toml` declarations from the top of a plan .md."""
    found: List[str] = []
    for line in plan_text.splitlines()[:25]:
        match = PLAN_FILES_HEADER_RE.match(line.strip())
        if not match:
            continue
        raw = match.group(1).strip()
        parts = [p.strip() for p in raw.split(",")] if "," in raw else raw.split()
        found.extend(p for p in parts if p)
    return found


def count_tasks(plan_text: str) -> Tuple[int, int]:
    """Return (completed_tasks, total_tasks) based on Markdown checkboxes."""
    done = len(TASK_DONE_RE.findall(plan_text))
    open_tasks = len(TASK_OPEN_RE.findall(plan_text))
    return done, done + open_tasks


def collect_context_files(
    cli_files: List[str],
    plan_text: str,
    plan_rel: str,
    repo_root: Path,
) -> List[str]:
    """Merge plan-declared files and CLI -f files, normalized and deduplicated."""
    merged: List[str] = []
    seen = {plan_rel}
    for raw in parse_plan_files_header(plan_text) + cli_files:
        try:
            rel = normalize_repo_path(raw, repo_root)
        except ValueError as e:
            print(f"Warning: ignoring invalid context file '{raw}': {e}", file=sys.stderr)
            continue
        if rel not in seen:
            seen.add(rel)
            merged.append(rel)
    return merged


def build_user_prompt(
    prompt_text: str,
    plan_rel: str,
    plan_text: str,
    context_files: List[str],
    repo_root: Path,
    allow_new: bool,
    last_verify: Optional[Tuple[str, int, str]],
) -> str:
    """Assemble the stateless prompt for a single iteration."""
    parts: List[str] = [prompt_text.strip()]

    editable_note = (
        "You may edit the active plan file, any context file below, or create new files inside the repository."
        if allow_new
        else f"You may only edit the active plan file ({plan_rel}) and the context files listed below."
    )

    parts.append(
        "\n".join(
            [
                "## Session Context",
                f"- Active plan file: `{plan_rel}`",
                f"- {editable_note}",
                "- Return the COMPLETE contents of every file you create or modify wrapped in:",
                '  <file path="relative/path">',
                "  ...complete file content...",
                "  </file>",
                "- Always include the updated active plan file when you complete or update a task.",
                "- Only output `<promise>DONE</promise>` on its own line OUTSIDE any `<file>` block when the plan is complete.",
            ]
        )
    )

    parts.append(
        f"## Active Plan (`{plan_rel}`)\n\n"
        f'<file path="{plan_rel}">\n{plan_text.rstrip()}\n</file>'
    )

    if context_files:
        file_sections = ["## Context Files"]
        for rel in context_files:
            full_path = repo_root / rel
            if full_path.exists():
                content = full_path.read_text(encoding="utf-8", errors="replace").rstrip("\n")
                file_sections.append(f'<file path="{rel}">\n{content}\n</file>')
            else:
                file_sections.append(f'<file path="{rel}">\n(file does not exist yet)\n</file>')
        parts.append("\n\n".join(file_sections))

    if last_verify is not None:
        cmd, rc, output = last_verify
        trimmed = output if len(output) <= MAX_VERIFY_OUTPUT_CHARS else (
            output[:MAX_VERIFY_OUTPUT_CHARS] + "\n... [output truncated]"
        )
        parts.append(
            f"## Previous Verification Failure\n"
            f"Command: `{cmd}`\n"
            f"Exit code: {rc}\n"
            f"Output:\n```\n{trimmed.strip()}\n```"
        )

    return "\n\n".join(parts) + "\n"


def parse_response(content: str) -> Tuple[List[Tuple[str, str]], bool]:
    """Extract (path, body) file blocks and whether DONE was signaled outside file blocks."""
    blocks: List[Tuple[str, str]] = []
    for match in FILE_BLOCK_RE.finditer(content):
        path = match.group(1).strip()
        body = match.group(2)
        blocks.append((path, body))

    outside_files = FILE_BLOCK_RE.sub("", content)
    is_done = bool(DONE_RE.search(outside_files))
    return blocks, is_done


def compute_diff(rel_path: str, old_text: str, new_text: str) -> Tuple[int, int, str]:
    """Return (lines_added, lines_removed, unified_diff_text)."""
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=2,
        )
    )
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    return added, removed, "".join(diff_lines)


def apply_file_blocks(
    blocks: List[Tuple[str, str]],
    repo_root: Path,
    allowed_paths: set,
    allow_new: bool,
) -> Tuple[List[Dict], List[str]]:
    """Write validated file blocks to disk. Returns (change_records, warnings)."""
    changes: List[Dict] = []
    warnings: List[str] = []

    # If the model emitted the same file twice, keep the last occurrence.
    deduped: Dict[str, str] = {}
    for raw_path, body in blocks:
        try:
            rel = normalize_repo_path(raw_path, repo_root)
        except ValueError as e:
            warnings.append(f"Skipped invalid path '{raw_path}': {e}")
            continue

        if not allow_new and rel not in allowed_paths:
            warnings.append(
                f"Skipped unauthorized write to '{rel}' (add via -f or pass --allow-new)"
            )
            continue

        deduped[rel] = body

    for rel, body in deduped.items():
        target = repo_root / rel
        existed = target.exists()
        old_text = target.read_text(encoding="utf-8", errors="replace") if existed else ""
        new_text = (body + "\n") if body and not body.endswith("\n") else body

        if existed and old_text == new_text:
            changes.append(
                {
                    "path": rel,
                    "changed": False,
                    "created": False,
                    "added": 0,
                    "removed": 0,
                    "diff": "",
                }
            )
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_text, encoding="utf-8")
        added, removed, diff_text = compute_diff(rel, old_text, new_text)
        changes.append(
            {
                "path": rel,
                "changed": True,
                "created": not existed,
                "added": added,
                "removed": removed,
                "diff": diff_text,
            }
        )

    return changes, warnings


def run_verify(cmd: str, repo_root: Path) -> Tuple[int, str]:
    """Run user-provided verification command and return (exit_code, combined_output)."""
    proc = subprocess.run(
        cmd,
        shell=True,
        cwd=repo_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return proc.returncode, proc.stdout or ""


def call_llm(
    model: str,
    user_prompt: str,
    reasoning_effort: Optional[str] = None,
):
    """Call LiteLLM and return (content, usage_dict, cost, elapsed_seconds)."""
    import litellm

    litellm.suppress_debug_info = True

    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": user_prompt}],
    }
    if reasoning_effort:
        kwargs["reasoning_effort"] = reasoning_effort

    if model.startswith("openrouter/"):
        api_key = os.environ.get("OPENROUTER_API_KEY")
        if not api_key:
            raise RuntimeError("OPENROUTER_API_KEY environment variable not set")
        kwargs["api_key"] = api_key
    elif "OPENROUTER_API_KEY" in os.environ:
        kwargs["api_key"] = os.environ["OPENROUTER_API_KEY"]

    t0 = time.monotonic()
    resp = litellm.completion(**kwargs)
    elapsed = time.monotonic() - t0

    content = resp.choices[0].message.content or ""

    usage_dict: Dict[str, int] = {}
    usage = getattr(resp, "usage", None)
    if usage is not None:
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            val = getattr(usage, key, None) if not isinstance(usage, dict) else usage.get(key)
            if val is not None:
                usage_dict[key] = int(val)

    cost: Optional[float] = None
    try:
        cost = float(litellm.completion_cost(completion_response=resp))
    except Exception:
        cost = None

    return content, usage_dict, cost, elapsed


def append_log(log_path: Path, text: str) -> None:
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(text)


def format_usage(usage: Dict[str, int], cost: Optional[float], elapsed: float) -> str:
    bits = [f"{elapsed:.1f}s"]
    if usage:
        p = usage.get("prompt_tokens", 0)
        c = usage.get("completion_tokens", 0)
        bits.append(f"tokens: {p} in / {c} out")
    if cost is not None:
        bits.append(f"cost: ${cost:.4f}")
    return " | ".join(bits)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ralph – stateless .md-driven LLM iteration loop"
    )
    parser.add_argument(
        "-p", "--plan",
        default="IMPLEMENTATION_PLAN.md",
        help="Path to the active plan markdown file (default: IMPLEMENTATION_PLAN.md)",
    )
    parser.add_argument(
        "--prompt",
        default="PROMPT.md",
        help="Path to the instruction prompt markdown file (default: PROMPT.md)",
    )
    parser.add_argument(
        "-n", "--max",
        type=int,
        default=1,
        help="Maximum iterations to run (default: 1)",
    )
    parser.add_argument(
        "-f", "--files",
        nargs="+",
        action="extend",
        default=[],
        help="Context/target files to include and allow editing (merged with any plan `files:` header)",
    )
    parser.add_argument(
        "-m", "--model",
        default=None,
        help="Model or models.toml shortcut to use (default: models.toml, $DEFAULT_MODEL, or fallback)",
    )
    parser.add_argument(
        "-r", "--reasoning-effort",
        default=None,
        help="Reasoning effort level (e.g. none, minimal, low, medium, high, xhigh; 'off' to unset a preset)",
    )
    parser.add_argument(
        "--verify",
        default=None,
        help="Optional shell command to run after each iteration; failures feed into the next iteration",
    )
    parser.add_argument(
        "--allow-new",
        action="store_true",
        help="Allow creating/editing any file inside the repository, not just the plan and -f files",
    )
    parser.add_argument(
        "--log",
        default="ralph-log.md",
        help="Append-only log file path (default: ralph-log.md)",
    )
    parser.add_argument(
        "--diff",
        action="store_true",
        help="Print unified diffs of written files to stdout",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print full raw model responses to stdout (always logged to --log)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resolved config and assembled prompt without calling the model or writing files",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    repo_root = Path.cwd().resolve()

    if args.max < 1:
        print("Error: --max must be at least 1", file=sys.stderr)
        sys.exit(1)

    config = load_models_config()
    raw_model = args.model or load_default_model(config)
    try:
        model, reasoning_effort, shortcut = resolve_model_spec(
            raw_model, args.reasoning_effort, config
        )
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        plan_rel = normalize_repo_path(args.plan, repo_root)
        prompt_rel = normalize_repo_path(args.prompt, repo_root)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    plan_path = repo_root / plan_rel
    prompt_path = repo_root / prompt_rel
    log_path = Path(args.log)

    if not plan_path.exists():
        print(f"Error: plan file not found: {plan_rel}", file=sys.stderr)
        sys.exit(1)
    if not prompt_path.exists():
        print(f"Error: prompt file not found: {prompt_rel}", file=sys.stderr)
        sys.exit(1)

    initial_plan = plan_path.read_text(encoding="utf-8")
    initial_context = collect_context_files(args.files, initial_plan, plan_rel, repo_root)

    model_display = f"{model} (shortcut: {shortcut})" if shortcut else model

    print("=== Ralph Loop ===")
    print(f"Plan:    {plan_rel}")
    print(f"Prompt:  {prompt_rel}")
    print(f"Model:   {model_display}")
    if reasoning_effort:
        print(f"Effort:  {reasoning_effort}")
    print(f"Max:     {args.max}")
    print(f"Files:   {', '.join(initial_context) if initial_context else '(none)'}")
    if args.verify:
        print(f"Verify:  {args.verify}")
    if args.allow_new:
        print("Writes:  any file in repo (--allow-new)")
    print("==================")

    if args.dry_run:
        prompt_text = prompt_path.read_text(encoding="utf-8")
        assembled = build_user_prompt(
            prompt_text=prompt_text,
            plan_rel=plan_rel,
            plan_text=initial_plan,
            context_files=initial_context,
            repo_root=repo_root,
            allow_new=args.allow_new,
            last_verify=None,
        )
        print("\n--- DRY RUN: Assembled Prompt ---\n")
        print(assembled)
        return

    initial_done, initial_total = count_tasks(initial_plan)
    if initial_total > 0 and initial_done == initial_total:
        print(
            f"All tasks in {plan_rel} are already complete "
            f"({initial_done}/{initial_total}); skipping LLM call."
        )
        return

    run_stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    append_log(
        log_path,
        f"\n# Ralph Run — {run_stamp}\n"
        f"- Plan: `{plan_rel}`\n"
        f"- Prompt: `{prompt_rel}`\n"
        f"- Model: `{model}`" + (f" (shortcut `{shortcut}`)" if shortcut else "") + "\n"
        + (f"- Reasoning effort: `{reasoning_effort}`\n" if reasoning_effort else "")
        + f"- Max iterations: {args.max}\n"
        f"- Context files: {', '.join(f'`{f}`' for f in initial_context) or '(none)'}\n"
        + (f"- Verify: `{args.verify}`\n" if args.verify else ""),
    )

    last_verify: Optional[Tuple[str, int, str]] = None

    try:
        for i in range(1, args.max + 1):
            iter_stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            plan_text = plan_path.read_text(encoding="utf-8")
            prompt_text = prompt_path.read_text(encoding="utf-8")
            context_files = collect_context_files(args.files, plan_text, plan_rel, repo_root)
            allowed_paths = {plan_rel, *context_files}
            tasks_before = count_tasks(plan_text)

            effort_tag = f" (effort: {reasoning_effort})" if reasoning_effort else ""
            print(f"\n[Iteration {i}/{args.max}] calling {model}{effort_tag}...")

            user_prompt = build_user_prompt(
                prompt_text=prompt_text,
                plan_rel=plan_rel,
                plan_text=plan_text,
                context_files=context_files,
                repo_root=repo_root,
                allow_new=args.allow_new,
                last_verify=last_verify,
            )

            try:
                content, usage, cost, elapsed = call_llm(
                    model, user_prompt, reasoning_effort=reasoning_effort
                )
            except Exception as e:
                print(f"Error calling model: {e}", file=sys.stderr)
                append_log(log_path, f"\n## Iteration {i} — {iter_stamp}\n\nError: {e}\n\n---\n")
                sys.exit(1)

            print(f"Response: {format_usage(usage, cost, elapsed)}")
            if args.verbose:
                print("----- model reply -----")
                print(content)
                print("----- end reply -----")

            blocks, is_done = parse_response(content)
            changes, warnings = apply_file_blocks(
                blocks=blocks,
                repo_root=repo_root,
                allowed_paths=allowed_paths,
                allow_new=args.allow_new,
            )

            for w in warnings:
                print(f"Warning: {w}", file=sys.stderr)

            changed_records = [c for c in changes if c["changed"]]
            unchanged_records = [c for c in changes if not c["changed"]]

            if changed_records:
                for c in changed_records:
                    tag = "created" if c["created"] else "updated"
                    print(f"  {tag}: {c['path']} (+{c['added']} / -{c['removed']})")
                    if args.diff and c["diff"]:
                        print(c["diff"].rstrip())
            else:
                print("  (no file changes)")

            if unchanged_records:
                names = ", ".join(c["path"] for c in unchanged_records)
                print(f"  unchanged: {names}")

            updated_plan = plan_path.read_text(encoding="utf-8")
            tasks_after = count_tasks(updated_plan)
            if tasks_before[1] > 0 or tasks_after[1] > 0:
                print(
                    f"Tasks:   {tasks_before[0]}/{tasks_before[1]} -> "
                    f"{tasks_after[0]}/{tasks_after[1]}"
                )

            verify_log_section = ""
            verify_passed = True
            if args.verify:
                rc, v_out = run_verify(args.verify, repo_root)
                verify_passed = rc == 0
                status = "PASS" if verify_passed else f"FAIL (exit {rc})"
                print(f"Verify:  {status}")
                if not verify_passed and v_out.strip():
                    preview_lines = v_out.strip().splitlines()[-15:]
                    print("  " + "\n  ".join(preview_lines))
                last_verify = None if verify_passed else (args.verify, rc, v_out)
                verify_log_section = (
                    f"\n### Verify (`{args.verify}`)\n"
                    f"- Status: {status}\n\n"
                    f"```\n{v_out.strip()}\n```\n"
                )

            diff_log_parts = [
                f"```diff\n{c['diff'].rstrip()}\n```" for c in changed_records if c["diff"]
            ]
            append_log(
                log_path,
                f"\n## Iteration {i} — {iter_stamp}\n"
                f"- Stats: {format_usage(usage, cost, elapsed)}\n"
                f"- Changed: {', '.join(c['path'] for c in changed_records) or '(none)'}\n"
                + (
                    f"- Warnings: {'; '.join(warnings)}\n"
                    if warnings
                    else ""
                )
                + (
                    "\n### Diffs\n\n" + "\n\n".join(diff_log_parts) + "\n"
                    if diff_log_parts
                    else ""
                )
                + verify_log_section
                + f"\n### Raw Reply\n\n~~~~\n{content.strip()}\n~~~~\n\n---\n",
            )

            if is_done:
                if not verify_passed:
                    print(
                        "Model signaled DONE, but verification failed; continuing.",
                        file=sys.stderr,
                    )
                else:
                    if tasks_after[0] < tasks_after[1]:
                        print(
                            f"Note: model signaled DONE with "
                            f"{tasks_after[1] - tasks_after[0]} unchecked task(s) remaining."
                        )
                    print("Done.")
                    append_log(log_path, "\n**Status: DONE**\n")
                    break

            if not changed_records:
                print("Stopping early: iteration produced no file changes.")
                break

    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
