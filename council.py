"""
Backend-only 3-stage LLM Council CLI with cost/latency tracking and Markdown output.

Inspired by Karpathy's llm-council (backend/council.py) while keeping a
lightweight single-file CLI workflow powered by LiteLLM, TOML config, and Rich.
"""
import argparse
import asyncio
import random
import re
import sys
import time
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import litellm
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

litellm.suppress_debug_info = True


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------
@dataclass
class ModelSpec:
    alias: str
    model_id: str
    reasoning_effort: Optional[str] = None


@dataclass
class ModelCallResult:
    alias: str
    model_id: str
    stage: str
    content: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: Optional[float] = None
    elapsed_s: float = 0.0
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class Stage1Result:
    alias: str
    model_id: str
    response: str
    call: ModelCallResult


@dataclass
class Stage2Result:
    alias: str
    model_id: str
    ranking_text: str
    parsed_ranking: List[str]
    call: ModelCallResult


@dataclass
class AggregateRanking:
    label: str
    alias: str
    model_id: str
    average_rank: float
    rankings_count: int


@dataclass
class CouncilRun:
    prompt: str
    system_prompt: Optional[str]
    timestamp: datetime
    chairman_alias: str
    chairman_model_id: str
    council_aliases: List[str]
    two_stage: bool
    stage1: List[Stage1Result]
    stage2: List[Stage2Result]
    stage3: ModelCallResult
    label_to_alias: Dict[str, str]
    alias_to_model_id: Dict[str, str]
    aggregate_rankings: List[AggregateRanking]
    ralph_mode: bool = False
    all_calls: List[ModelCallResult] = field(default_factory=list)
    total_elapsed_s: float = 0.0


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------
class CouncilConfig:
    """Load council.toml containing [models], chairman, council, and output settings."""

    def __init__(self, config_path: str = "council.toml"):
        path = Path(config_path)
        if not path.exists():
            raise FileNotFoundError(
                f"Config file '{config_path}' not found. "
                "Copy council.example.toml to council.toml and configure your models."
            )

        with path.open("rb") as f:
            data = tomllib.load(f)

        raw_models = data.get("models", {})
        if not raw_models:
            raise ValueError(f"No [models] entries defined in '{config_path}'.")

        self.models: Dict[str, ModelSpec] = {}
        for alias, entry in raw_models.items():
            if isinstance(entry, str):
                self.models[alias] = ModelSpec(alias=alias, model_id=entry)
            elif isinstance(entry, dict) and "model" in entry:
                self.models[alias] = ModelSpec(
                    alias=alias,
                    model_id=str(entry["model"]),
                    reasoning_effort=entry.get("reasoning_effort"),
                )
            else:
                raise ValueError(
                    f"Invalid model definition for '{alias}' in '{config_path}'."
                )

        default_alias = next(iter(self.models.keys()))
        self.chairman: str = data.get("chairman", default_alias)
        self.council: List[str] = list(data.get("council", list(self.models.keys())))
        self.timeout: float = float(data.get("timeout", 120))
        self.output_dir: Path = Path(data.get("output_dir", "council_outputs"))
        self.ralph_output_dir: Path = Path(data.get("ralph_output_dir", "plans"))
        self.default_format: str = str(data.get("default_format", "default"))

        self._validate()

    def _validate(self) -> None:
        if self.chairman not in self.models:
            raise ValueError(
                f"Chairman '{self.chairman}' is not defined in [models]. "
                f"Available: {', '.join(self.models.keys())}"
            )
        unknown = [name for name in self.council if name not in self.models]
        if unknown:
            raise ValueError(
                f"Unknown council model(s): {', '.join(unknown)}. "
                f"Available: {', '.join(self.models.keys())}"
            )
        if not self.council:
            raise ValueError("The 'council' model list cannot be empty.")

    def apply_overrides(
        self,
        chairman: Optional[str] = None,
        council_csv: Optional[str] = None,
        output_dir: Optional[str] = None,
        ralph_output_dir: Optional[str] = None,
    ) -> None:
        if chairman:
            self.chairman = chairman
        if council_csv:
            self.council = [m.strip() for m in council_csv.split(",") if m.strip()]
        if output_dir:
            self.output_dir = Path(output_dir)
        if ralph_output_dir:
            self.ralph_output_dir = Path(ralph_output_dir)
        self._validate()


# ---------------------------------------------------------------------------
# Low-level LiteLLM query & cost helpers
# ---------------------------------------------------------------------------
def extract_cost_usd(response: Any) -> Optional[float]:
    """Extract USD cost from LiteLLM / OpenRouter response metadata if available."""
    hidden = getattr(response, "_hidden_params", None)
    if isinstance(hidden, dict):
        cost = hidden.get("response_cost")
        if isinstance(cost, (int, float)):
            return float(cost)

    usage = getattr(response, "usage", None)
    if usage is not None:
        raw_cost = getattr(usage, "cost", None)
        if raw_cost is None and isinstance(usage, dict):
            raw_cost = usage.get("cost")
        if isinstance(raw_cost, (int, float)):
            return float(raw_cost)

    try:
        cost = litellm.completion_cost(completion_response=response)
        if isinstance(cost, (int, float)):
            return float(cost)
    except Exception:
        pass

    return None


def extract_token_usage(response: Any) -> Tuple[int, int, int]:
    """Return (prompt_tokens, completion_tokens, total_tokens)."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0, 0

    def _get(key: str) -> int:
        val = getattr(usage, key, None)
        if val is None and isinstance(usage, dict):
            val = usage.get(key)
        return int(val or 0)

    prompt_tokens = _get("prompt_tokens")
    completion_tokens = _get("completion_tokens")
    total_tokens = _get("total_tokens") or (prompt_tokens + completion_tokens)
    return prompt_tokens, completion_tokens, total_tokens


def query_model_sync(
    spec: ModelSpec,
    prompt: str,
    stage: str,
    system: Optional[str] = None,
    timeout: float = 120.0,
) -> ModelCallResult:
    """Synchronous LiteLLM completion call capturing tokens, cost, and latency."""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    kwargs: Dict[str, Any] = {
        "model": spec.model_id,
        "messages": messages,
        "timeout": timeout,
    }
    if spec.reasoning_effort:
        kwargs["reasoning_effort"] = spec.reasoning_effort

    start = time.perf_counter()
    try:
        response = litellm.completion(**kwargs)
        elapsed = time.perf_counter() - start
        content = response.choices[0].message.content or ""
        prompt_tokens, completion_tokens, total_tokens = extract_token_usage(response)
        cost_usd = extract_cost_usd(response)
        return ModelCallResult(
            alias=spec.alias,
            model_id=spec.model_id,
            stage=stage,
            content=content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            elapsed_s=elapsed,
        )
    except Exception as exc:
        elapsed = time.perf_counter() - start
        return ModelCallResult(
            alias=spec.alias,
            model_id=spec.model_id,
            stage=stage,
            elapsed_s=elapsed,
            error=str(exc),
        )


async def async_query_model(
    spec: ModelSpec,
    prompt: str,
    stage: str,
    system: Optional[str] = None,
    timeout: float = 120.0,
) -> ModelCallResult:
    """Run query_model_sync in a worker thread for asyncio parallelism."""
    return await asyncio.to_thread(
        query_model_sync, spec, prompt, stage, system, timeout
    )


# ---------------------------------------------------------------------------
# Stage helpers: anonymization, ranking parsing, aggregation, prompts
# ---------------------------------------------------------------------------
def anonymize_stage1(
    stage1_results: List[Stage1Result],
) -> Tuple[List[Tuple[str, Stage1Result]], Dict[str, str]]:
    """
    Shuffle Stage 1 responses and assign anonymous labels (Response A, Response B, ...).
    Shuffling prevents position bias from influencing Stage 2 peer rankings or Stage 3.
    """
    shuffled = stage1_results[:]
    random.shuffle(shuffled)
    labels = [f"Response {chr(ord('A') + i)}" for i in range(len(shuffled))]
    labeled_responses = list(zip(labels, shuffled))
    label_to_alias = {label: res.alias for label, res in labeled_responses}
    return labeled_responses, label_to_alias


def build_ranking_prompt(
    user_query: str, labeled_responses: List[Tuple[str, Stage1Result]]
) -> str:
    """Build Karpathy-style Stage 2 peer evaluation and ranking prompt."""
    responses_text = "\n\n".join(
        f"{label}:\n{result.response}" for label, result in labeled_responses
    )
    return f"""You are evaluating different responses to the following question:

Question: {user_query}

Here are the responses from different models (anonymized):

{responses_text}

Your task:
1. First, evaluate each response individually. For each response, explain what it does well and what it does poorly.
2. Then, at the very end of your response, provide a final ranking.

IMPORTANT: Your final ranking MUST be formatted EXACTLY as follows:
- Start with the line "FINAL RANKING:" (all caps, with colon)
- Then list the responses from best to worst as a numbered list
- Each line should be: number, period, space, then ONLY the response label (e.g., "1. Response A")
- Do not add any other text or explanations in the ranking section

Example of the correct format for your ENTIRE response:

Response A provides good detail on X but misses Y...
Response B is accurate but lacks depth on Z...
Response C offers the most comprehensive answer...

FINAL RANKING:
1. Response C
2. Response A
3. Response B

Now provide your evaluation and ranking:"""


def parse_ranking_from_text(ranking_text: str) -> List[str]:
    """Parse the FINAL RANKING section from a Stage 2 model response."""
    if "FINAL RANKING:" in ranking_text:
        parts = ranking_text.split("FINAL RANKING:")
        if len(parts) >= 2:
            ranking_section = parts[-1]
            numbered_matches = re.findall(
                r"\d+\.\s*Response\s+[A-Z]", ranking_section
            )
            if numbered_matches:
                results = []
                for match in numbered_matches:
                    found = re.search(r"Response\s+[A-Z]", match)
                    if found:
                        results.append(re.sub(r"\s+", " ", found.group()))
                return results
            matches = re.findall(r"Response\s+[A-Z]", ranking_section)
            if matches:
                return [re.sub(r"\s+", " ", m) for m in matches]

    matches = re.findall(r"Response\s+[A-Z]", ranking_text)
    return [re.sub(r"\s+", " ", m) for m in matches]


def calculate_aggregate_rankings(
    stage2_results: List[Stage2Result],
    label_to_alias: Dict[str, str],
    alias_to_model_id: Dict[str, str],
) -> List[AggregateRanking]:
    """Calculate average rank across all Stage 2 judges (lower is better)."""
    label_positions: Dict[str, List[int]] = defaultdict(list)

    for result in stage2_results:
        seen = set()
        position = 1
        for label in result.parsed_ranking:
            if label in label_to_alias and label not in seen:
                label_positions[label].append(position)
                seen.add(label)
                position += 1

    aggregates: List[AggregateRanking] = []
    for label, positions in label_positions.items():
        if positions:
            alias = label_to_alias[label]
            aggregates.append(
                AggregateRanking(
                    label=label,
                    alias=alias,
                    model_id=alias_to_model_id.get(alias, alias),
                    average_rank=round(sum(positions) / len(positions), 2),
                    rankings_count=len(positions),
                )
            )

    aggregates.sort(key=lambda item: (item.average_rank, item.label))
    return aggregates


def build_chairman_prompt(
    user_query: str,
    labeled_responses: List[Tuple[str, Stage1Result]],
    stage2_results: List[Stage2Result],
    aggregate_rankings: List[AggregateRanking],
    ralph_mode: bool = False,
) -> str:
    """Construct the Stage 3 synthesis prompt (supports 2-stage, 3-stage, and Ralph plan mode)."""
    stage1_text = "\n\n".join(
        f"### {label}\n{result.response}" for label, result in labeled_responses
    )

    if stage2_results:
        stage2_blocks = [
            f"### Reviewer {idx}\n{res.ranking_text}"
            for idx, res in enumerate(stage2_results, start=1)
        ]
        stage2_text = "\n\n".join(stage2_blocks)
        agg_lines = [
            f"- {item.label}: average rank {item.average_rank:.2f} ({item.rankings_count} votes)"
            for item in aggregate_rankings
        ]
        agg_text = "\n".join(agg_lines) if agg_lines else "No parseable aggregate rankings."
        context_block = f"""You are the Chairman of an LLM Council. Multiple AI models have provided responses to a user's question, and then peer-reviewed and ranked each other's anonymized responses.

Original Question:
{user_query}

STAGE 1 - Individual Responses (anonymized):
{stage1_text}

STAGE 2 - Peer Reviews & Rankings:
{stage2_text}

STAGE 2 - Aggregate Peer Ranking Summary (lower average rank is better):
{agg_text}"""
    else:
        context_block = f"""You are the Chairman of an LLM Council. Multiple AI models have provided anonymized responses to a user's question.

Original Question:
{user_query}

STAGE 1 - Individual Responses (anonymized):
{stage1_text}"""

    if ralph_mode:
        return f"""{context_block}

Your task as Chairman is to synthesize the council's collective wisdom into a clean, actionable Markdown implementation plan designed for `ralph.py` (a stateless LLM iteration loop that completes strictly ONE `- [ ]` task per iteration).

Format requirements (follow EXACTLY):
- Output ONLY the clean Markdown plan—no preamble, no closing remarks, and do NOT wrap the output in outer ```markdown fences.
- If specific repository-relative file paths are clearly involved, start line 1 with:
  `files: path/to/file1, path/to/file2`
  (Only include real or target repo-relative paths; omit the `files:` line entirely if no specific file paths apply.)
- Add a concise title heading: `# Plan: <concise title>`
- Add a short Context / Key Decisions section (2–6 lines) capturing the agreed design, constraints, and edge cases from the council.
- Add a `## Tasks` section containing an ordered checklist of small, concrete, self-contained tasks formatted as:
  `- [ ] 1. <single atomic step with clear scope and acceptance criteria>`
  `- [ ] 2. <next atomic step>`
- Every `- [ ]` item MUST be small enough for a single stateless iteration to implement cleanly and completely.
- Do NOT use nested `- [ ]` sub-checkboxes (use plain `- ` sub-bullets only if needed so task counts stay accurate).
- Do NOT include meta commentary about the council, models, or peer rankings, and do NOT include `git add` or `git commit` tasks.

Provide the Ralph implementation plan now:"""

    if not stage2_results:
        return f"""{context_block}

Your task as Chairman is to synthesize all of these responses into a single, comprehensive, accurate answer to the user's original question. Consider:
- The strongest insights and details across responses
- Areas of consensus and disagreement
- Any errors or omissions in individual responses

Provide a clear, well-reasoned final answer that represents the council's collective wisdom:"""

    return f"""{context_block}

Your task as Chairman is to synthesize all of this information into a single, comprehensive, accurate answer to the user's original question. Consider:
- The individual responses and their strongest insights
- The peer reviews and what they reveal about accuracy, depth, and blind spots
- Any patterns of agreement or disagreement

Provide a clear, well-reasoned final answer that represents the council's collective wisdom:"""


# ---------------------------------------------------------------------------
# Cost & usage aggregation helpers
# ---------------------------------------------------------------------------
def summarize_calls(calls: List[ModelCallResult]) -> Dict[str, Any]:
    """Summarize tokens, cost, and timing across a list of ModelCallResults."""
    prompt_tokens = sum(c.prompt_tokens for c in calls)
    completion_tokens = sum(c.completion_tokens for c in calls)
    total_tokens = sum(c.total_tokens for c in calls)
    known_costs = [c.cost_usd for c in calls if c.cost_usd is not None]
    total_cost = sum(known_costs) if known_costs else None
    missing_cost_count = sum(1 for c in calls if c.ok and c.cost_usd is None)
    errors = sum(1 for c in calls if not c.ok)
    sum_elapsed = sum(c.elapsed_s for c in calls)
    max_elapsed = max((c.elapsed_s for c in calls), default=0.0)
    return {
        "calls": len(calls),
        "errors": errors,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_usd": total_cost,
        "missing_cost_count": missing_cost_count,
        "sum_elapsed_s": sum_elapsed,
        "max_elapsed_s": max_elapsed,
    }


def format_cost(cost: Optional[float], missing_count: int = 0) -> str:
    if cost is None:
        return "n/a"
    suffix = "*" if missing_count > 0 else ""
    return f"${cost:.6f}{suffix}"


# ---------------------------------------------------------------------------
# Core 3-stage council orchestration
# ---------------------------------------------------------------------------
async def run_council(
    prompt: str,
    config: CouncilConfig,
    system_prompt: Optional[str] = None,
    two_stage: bool = False,
    ralph_mode: bool = False,
    verbose: bool = True,
) -> CouncilRun:
    """
    Execute the LLM Council pipeline:
      Stage 1: Parallel individual answers from all council models.
      Stage 2: Parallel peer evaluation & ranking (skipped if two_stage=True).
      Stage 3: Chairman synthesis of final answer (or Ralph plan when ralph_mode=True).
    """
    console = Console() if verbose else None
    run_start = time.perf_counter()
    timestamp = datetime.now()
    all_calls: List[ModelCallResult] = []

    alias_to_model_id = {alias: spec.model_id for alias, spec in config.models.items()}
    chairman_spec = config.models[config.chairman]
    council_specs = [config.models[alias] for alias in config.council]

    # --- Stage 1: Collect individual responses in parallel ---
    if console:
        console.print(
            f"[bold cyan]Stage 1:[/] Querying {len(council_specs)} council model(s) "
            f"({', '.join(config.council)})..."
        )

    stage1_calls = await asyncio.gather(
        *[
            async_query_model(
                spec, prompt, stage="stage1", system=system_prompt, timeout=config.timeout
            )
            for spec in council_specs
        ]
    )
    all_calls.extend(stage1_calls)

    stage1_results: List[Stage1Result] = []
    for call in stage1_calls:
        if call.ok:
            stage1_results.append(
                Stage1Result(
                    alias=call.alias,
                    model_id=call.model_id,
                    response=call.content,
                    call=call,
                )
            )
        elif console:
            console.print(
                f"[yellow]Warning:[/] Stage 1 failed for {call.alias}: {call.error}"
            )

    if not stage1_results:
        error_call = ModelCallResult(
            alias=chairman_spec.alias,
            model_id=chairman_spec.model_id,
            stage="stage3",
            content="Error: All council models failed to respond in Stage 1.",
            error="All Stage 1 models failed",
        )
        return CouncilRun(
            prompt=prompt,
            system_prompt=system_prompt,
            timestamp=timestamp,
            chairman_alias=chairman_spec.alias,
            chairman_model_id=chairman_spec.model_id,
            council_aliases=list(config.council),
            two_stage=two_stage,
            stage1=[],
            stage2=[],
            stage3=error_call,
            label_to_alias={},
            alias_to_model_id=alias_to_model_id,
            aggregate_rankings=[],
            ralph_mode=ralph_mode,
            all_calls=all_calls,
            total_elapsed_s=time.perf_counter() - run_start,
        )

    # Anonymize Stage 1 responses (shuffled order)
    labeled_responses, label_to_alias = anonymize_stage1(stage1_results)

    if console:
        table = Table(title="Stage 1 — Council Responses (anonymized)")
        table.add_column("Label", style="cyan")
        table.add_column("Excerpt", style="white")
        table.add_column("Tokens", justify="right")
        table.add_column("Cost", justify="right", style="green")
        table.add_column("Time", justify="right")
        for label, res in labeled_responses:
            excerpt = res.response.replace("\n", " ").strip()
            if len(excerpt) > 140:
                excerpt = excerpt[:137] + "..."
            table.add_row(
                label,
                excerpt,
                str(res.call.total_tokens),
                format_cost(res.call.cost_usd),
                f"{res.call.elapsed_s:.1f}s",
            )
        console.print(table)

    # --- Stage 2: Peer rankings in parallel ---
    stage2_results: List[Stage2Result] = []
    aggregate_rankings: List[AggregateRanking] = []

    if not two_stage and len(labeled_responses) >= 2:
        if console:
            console.print(
                f"[bold cyan]Stage 2:[/] Collecting peer rankings from "
                f"{len(council_specs)} model(s)..."
            )
        ranking_prompt = build_ranking_prompt(prompt, labeled_responses)
        stage2_calls = await asyncio.gather(
            *[
                async_query_model(
                    spec, ranking_prompt, stage="stage2", timeout=config.timeout
                )
                for spec in council_specs
            ]
        )
        all_calls.extend(stage2_calls)

        for call in stage2_calls:
            if call.ok:
                parsed = parse_ranking_from_text(call.content)
                stage2_results.append(
                    Stage2Result(
                        alias=call.alias,
                        model_id=call.model_id,
                        ranking_text=call.content,
                        parsed_ranking=parsed,
                        call=call,
                    )
                )
            elif console:
                console.print(
                    f"[yellow]Warning:[/] Stage 2 failed for {call.alias}: {call.error}"
                )

        aggregate_rankings = calculate_aggregate_rankings(
            stage2_results, label_to_alias, alias_to_model_id
        )
    elif not two_stage and console:
        console.print(
            "[yellow]Skipping Stage 2:[/] Fewer than 2 successful Stage 1 responses."
        )

    # --- Stage 3: Chairman synthesis ---
    if console:
        stage3_desc = "Ralph implementation plan" if ralph_mode else "final answer"
        console.print(
            f"[bold cyan]Stage 3:[/] Chairman ({chairman_spec.alias}) synthesizing {stage3_desc}..."
        )

    chairman_prompt = build_chairman_prompt(
        prompt,
        labeled_responses,
        stage2_results,
        aggregate_rankings,
        ralph_mode=ralph_mode,
    )
    stage3_call = await async_query_model(
        chairman_spec, chairman_prompt, stage="stage3", timeout=config.timeout
    )
    all_calls.append(stage3_call)

    if not stage3_call.ok:
        stage3_call.content = (
            f"Error: Chairman ({chairman_spec.alias}) failed to synthesize final "
            f"response: {stage3_call.error}"
        )

    run = CouncilRun(
        prompt=prompt,
        system_prompt=system_prompt,
        timestamp=timestamp,
        chairman_alias=chairman_spec.alias,
        chairman_model_id=chairman_spec.model_id,
        council_aliases=list(config.council),
        two_stage=two_stage,
        stage1=[res for _, res in labeled_responses],
        stage2=stage2_results,
        stage3=stage3_call,
        label_to_alias=label_to_alias,
        alias_to_model_id=alias_to_model_id,
        aggregate_rankings=aggregate_rankings,
        ralph_mode=ralph_mode,
        all_calls=all_calls,
        total_elapsed_s=time.perf_counter() - run_start,
    )

    if console:
        display_run_summary(console, run)

    return run


# ---------------------------------------------------------------------------
# Rich console reporting
# ---------------------------------------------------------------------------
def display_run_summary(console: Console, run: CouncilRun) -> None:
    if run.aggregate_rankings:
        rank_table = Table(title="Stage 2 — Aggregate Peer Rankings (revealed)")
        rank_table.add_column("#", justify="right", style="bold")
        rank_table.add_column("Label", style="cyan")
        rank_table.add_column("Model Alias", style="magenta")
        rank_table.add_column("Avg Rank", justify="right", style="green")
        rank_table.add_column("Votes", justify="right")
        for idx, item in enumerate(run.aggregate_rankings, start=1):
            rank_table.add_row(
                str(idx),
                item.label,
                item.alias,
                f"{item.average_rank:.2f}",
                str(item.rankings_count),
            )
        console.print(rank_table)
    elif run.label_to_alias:
        map_table = Table(title="Model → Label Mapping")
        map_table.add_column("Label", style="cyan")
        map_table.add_column("Model Alias", style="magenta")
        map_table.add_column("Model ID", style="dim")
        for label in sorted(run.label_to_alias.keys()):
            alias = run.label_to_alias[label]
            map_table.add_row(label, alias, run.alias_to_model_id.get(alias, ""))
        console.print(map_table)

    # Cost & Usage summary table by stage
    cost_table = Table(title="Cost & Usage Breakdown by Stage")
    cost_table.add_column("Stage", style="cyan")
    cost_table.add_column("Calls", justify="right")
    cost_table.add_column("Input Tok", justify="right")
    cost_table.add_column("Output Tok", justify="right")
    cost_table.add_column("Total Tok", justify="right")
    cost_table.add_column("Cost (USD)", justify="right", style="green")
    cost_table.add_column("Max Latency", justify="right")

    for stage_key, stage_label in [
        ("stage1", "Stage 1 (Answers)"),
        ("stage2", "Stage 2 (Rankings)"),
        ("stage3", "Stage 3 (Chairman)"),
    ]:
        stage_calls = [c for c in run.all_calls if c.stage == stage_key]
        if not stage_calls:
            continue
        s = summarize_calls(stage_calls)
        cost_table.add_row(
            stage_label,
            str(s["calls"]),
            f"{s['prompt_tokens']:,}",
            f"{s['completion_tokens']:,}",
            f"{s['total_tokens']:,}",
            format_cost(s["cost_usd"], s["missing_cost_count"]),
            f"{s['max_elapsed_s']:.1f}s",
        )

    totals = summarize_calls(run.all_calls)
    cost_table.add_section()
    cost_table.add_row(
        "[bold]Total[/]",
        f"[bold]{totals['calls']}[/]",
        f"[bold]{totals['prompt_tokens']:,}[/]",
        f"[bold]{totals['completion_tokens']:,}[/]",
        f"[bold]{totals['total_tokens']:,}[/]",
        f"[bold]{format_cost(totals['cost_usd'], totals['missing_cost_count'])}[/]",
        f"[bold]{run.total_elapsed_s:.1f}s wall[/]",
    )
    console.print(cost_table)


# ---------------------------------------------------------------------------
# Markdown renderers
# ---------------------------------------------------------------------------
def strip_outer_markdown_fence(text: str) -> str:
    """Strip a single outer ```markdown ... ``` wrapper if the model added one."""
    cleaned = text.strip()
    lines = cleaned.splitlines()
    if len(lines) >= 2 and re.match(r"^```(?:markdown|md)?\s*$", lines[0], re.IGNORECASE):
        if lines[-1].strip() == "```":
            inner_lines = lines[1:-1]
            inner_fence_count = sum(
                1 for ln in inner_lines if ln.strip().startswith("```")
            )
            if inner_fence_count % 2 == 0:
                return "\n".join(inner_lines).strip()
    return cleaned


def render_ralph_markdown(run: CouncilRun) -> str:
    """Render a clean, ralph.py-compatible Markdown plan without council metadata noise."""
    body = strip_outer_markdown_fence(run.stage3.content)
    return body.rstrip() + "\n"


def render_default_markdown(run: CouncilRun) -> str:
    """Render a complete default Markdown report of the council run."""
    totals = summarize_calls(run.all_calls)
    mode_str = "2-stage (no peer ranking)" if run.two_stage else "3-stage (with peer ranking)"
    if run.ralph_mode:
        mode_str += " + Ralph plan"
    alias_to_label = {alias: label for label, alias in run.label_to_alias.items()}

    lines: List[str] = [
        "# LLM Council Report",
        "",
        "## Metadata",
        "",
        f"- **Timestamp:** {run.timestamp.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **Mode:** {mode_str}",
        f"- **Chairman:** `{run.chairman_alias}` (`{run.chairman_model_id}`)",
        f"- **Council Models:** {', '.join(f'`{a}`' for a in run.council_aliases)}",
        f"- **Total Tokens:** {totals['total_tokens']:,} "
        f"({totals['prompt_tokens']:,} in / {totals['completion_tokens']:,} out)",
        f"- **Total Cost (USD):** {format_cost(totals['cost_usd'], totals['missing_cost_count'])}",
        f"- **Total Wall Time:** {run.total_elapsed_s:.2f}s",
        "",
        "## Prompt",
        "",
        run.prompt,
        "",
    ]

    if run.system_prompt:
        lines.extend(
            [
                "### System Prompt",
                "",
                run.system_prompt,
                "",
            ]
        )

    # Stage 3 synthesis at the top for readability
    lines.extend(
        [
            "## Stage 3 — Chairman's Final Synthesis",
            "",
            f"*Synthesized by `{run.chairman_alias}` (`{run.chairman_model_id}`) "
            f"in {run.stage3.elapsed_s:.2f}s | "
            f"{run.stage3.total_tokens:,} tokens | "
            f"{format_cost(run.stage3.cost_usd)}*",
            "",
            run.stage3.content,
            "",
        ]
    )

    # Cost & Usage breakdown
    lines.extend(
        [
            "## Cost & Usage Breakdown",
            "",
            "### By Stage",
            "",
            "| Stage | Calls | Errors | Input Tokens | Output Tokens | Total Tokens | Cost (USD) | Max Latency |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for stage_key, stage_label in [
        ("stage1", "Stage 1 — Answers"),
        ("stage2", "Stage 2 — Peer Rankings"),
        ("stage3", "Stage 3 — Chairman"),
    ]:
        stage_calls = [c for c in run.all_calls if c.stage == stage_key]
        if not stage_calls:
            continue
        s = summarize_calls(stage_calls)
        lines.append(
            f"| {stage_label} | {s['calls']} | {s['errors']} | "
            f"{s['prompt_tokens']:,} | {s['completion_tokens']:,} | "
            f"{s['total_tokens']:,} | {format_cost(s['cost_usd'], s['missing_cost_count'])} | "
            f"{s['max_elapsed_s']:.2f}s |"
        )

    lines.append(
        f"| **Total** | **{totals['calls']}** | **{totals['errors']}** | "
        f"**{totals['prompt_tokens']:,}** | **{totals['completion_tokens']:,}** | "
        f"**{totals['total_tokens']:,}** | "
        f"**{format_cost(totals['cost_usd'], totals['missing_cost_count'])}** | "
        f"**{run.total_elapsed_s:.2f}s wall** |"
    )
    lines.append("")

    # By model table
    lines.extend(
        [
            "### By Model",
            "",
            "| Alias | Model ID | Calls | Errors | Input Tokens | Output Tokens | Total Tokens | Cost (USD) | Sum Latency |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    seen_aliases: List[str] = []
    for c in run.all_calls:
        if c.alias not in seen_aliases:
            seen_aliases.append(c.alias)

    for alias in seen_aliases:
        m_calls = [c for c in run.all_calls if c.alias == alias]
        ms = summarize_calls(m_calls)
        model_id = run.alias_to_model_id.get(alias, m_calls[0].model_id)
        lines.append(
            f"| `{alias}` | `{model_id}` | {ms['calls']} | {ms['errors']} | "
            f"{ms['prompt_tokens']:,} | {ms['completion_tokens']:,} | "
            f"{ms['total_tokens']:,} | {format_cost(ms['cost_usd'], ms['missing_cost_count'])} | "
            f"{ms['sum_elapsed_s']:.2f}s |"
        )

    if totals["missing_cost_count"] > 0:
        lines.extend(
            [
                "",
                "*\\* Cost metadata was unavailable for one or more calls; total reflects known costs only.*",
            ]
        )
    lines.append("")

    # Stage 2 Aggregate Rankings
    if run.aggregate_rankings:
        lines.extend(
            [
                "## Stage 2 — Aggregate Peer Rankings",
                "",
                "| Rank | Label | Model Alias | Model ID | Avg Rank | Votes |",
                "| ---: | --- | --- | --- | ---: | ---: |",
            ]
        )
        for idx, item in enumerate(run.aggregate_rankings, start=1):
            lines.append(
                f"| {idx} | {item.label} | `{item.alias}` | `{item.model_id}` | "
                f"{item.average_rank:.2f} | {item.rankings_count} |"
            )
        lines.append("")
    elif run.label_to_alias:
        lines.extend(
            [
                "## Anonymized Label Mapping",
                "",
                "| Label | Model Alias | Model ID |",
                "| --- | --- | --- |",
            ]
        )
        for label in sorted(run.label_to_alias.keys()):
            alias = run.label_to_alias[label]
            lines.append(
                f"| {label} | `{alias}` | `{run.alias_to_model_id.get(alias, '')}` |"
            )
        lines.append("")

    # Stage 1 individual responses
    lines.extend(["## Stage 1 — Individual Responses", ""])
    for res in run.stage1:
        label = alias_to_label.get(res.alias, res.alias)
        lines.extend(
            [
                "<details>",
                f"<summary><strong>{label} — {res.alias}</strong> "
                f"(<code>{res.model_id}</code> | {res.call.total_tokens:,} tok | "
                f"{format_cost(res.call.cost_usd)} | {res.call.elapsed_s:.2f}s)</summary>",
                "",
                res.response,
                "",
                "</details>",
                "",
            ]
        )

    # Stage 2 individual critiques
    if run.stage2:
        lines.extend(["## Stage 2 — Peer Critiques & Rankings", ""])
        for res in run.stage2:
            parsed_str = (
                " > ".join(res.parsed_ranking)
                if res.parsed_ranking
                else "unparsed"
            )
            lines.extend(
                [
                    "<details>",
                    f"<summary><strong>Judge: {res.alias}</strong> "
                    f"(<code>{res.model_id}</code> | {parsed_str} | "
                    f"{res.call.total_tokens:,} tok | {format_cost(res.call.cost_usd)} | "
                    f"{res.call.elapsed_s:.2f}s)</summary>",
                    "",
                    res.ranking_text,
                    "",
                    "</details>",
                    "",
                ]
            )

    # Failed calls, if any
    failed_calls = [c for c in run.all_calls if not c.ok]
    if failed_calls:
        lines.extend(["## Errors", ""])
        for c in failed_calls:
            lines.append(
                f"- **{c.stage}** `{c.alias}` (`{c.model_id}`): {c.error}"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


RENDERERS: Dict[str, Callable[[CouncilRun], str]] = {
    "default": render_default_markdown,
    "ralph": render_ralph_markdown,
}


def slugify_prompt(prompt: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", prompt.strip().lower()).strip("-")
    if not slug:
        return "query"
    return slug[:max_len].rstrip("-") or "query"


def save_markdown_report(
    run: CouncilRun,
    output_dir: Path,
    fmt: str = "default",
    explicit_path: Optional[str] = None,
) -> Path:
    if fmt not in RENDERERS:
        raise ValueError(
            f"Unknown output format '{fmt}'. Available: {', '.join(RENDERERS.keys())}"
        )

    markdown_text = RENDERERS[fmt](run)

    if explicit_path:
        out_path = Path(explicit_path)
    else:
        stamp = run.timestamp.strftime("%Y%m%d-%H%M%S")
        slug = slugify_prompt(run.prompt)
        out_path = output_dir / f"{stamp}-{slug}.md"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(markdown_text, encoding="utf-8")
    return out_path


def save_run_outputs(
    run: CouncilRun,
    config: CouncilConfig,
    ralph_mode: bool,
    explicit_report_path: Optional[str] = None,
    explicit_ralph_path: Optional[str] = None,
    quiet: bool = False,
) -> Tuple[Path, Optional[Path]]:
    """
    Save the full council report to config.output_dir and, when ralph_mode is True,
    also save a clean Ralph plan file to config.ralph_output_dir.
    """
    report_path = save_markdown_report(
        run,
        config.output_dir,
        fmt="default",
        explicit_path=explicit_report_path,
    )
    ralph_path: Optional[Path] = None

    if ralph_mode:
        if run.stage3.ok:
            ralph_path = save_markdown_report(
                run,
                config.ralph_output_dir,
                fmt="ralph",
                explicit_path=explicit_ralph_path,
            )
        elif not quiet:
            print(
                "Warning: Skipping Ralph plan file because Stage 3 failed.",
                file=sys.stderr,
            )

    if not quiet:
        console = Console()
        console.print(f"[dim]Saved report to {report_path}[/]")
        if ralph_path is not None:
            console.print(f"[dim]Saved Ralph plan to {ralph_path}[/]")

    return report_path, ralph_path


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run a 3-stage LLM Council with cost tracking and Markdown output."
    )
    parser.add_argument("prompt", nargs="?", help="Prompt to send to the council")
    parser.add_argument(
        "--prompt-file",
        "-f",
        help="Read the prompt from a text or Markdown file",
    )
    parser.add_argument(
        "--config",
        "-c",
        default="council.toml",
        help="Path to council TOML config (default: council.toml)",
    )
    parser.add_argument("--system", "-s", help="Optional system prompt for Stage 1")
    parser.add_argument(
        "--models",
        help="Comma-separated model aliases to override council list from config",
    )
    parser.add_argument(
        "--chairman",
        help="Model alias to override chairman from config",
    )
    parser.add_argument(
        "--no-ranking",
        "--two-stage",
        dest="no_ranking",
        action="store_true",
        help="Skip Stage 2 peer ranking (2-stage mode for PoC cost comparison)",
    )
    parser.add_argument(
        "--ralph",
        action="store_true",
        help="Synthesize a Ralph-ready plan in Stage 3 and save it to ralph_output_dir "
        "in addition to the full council report",
    )
    parser.add_argument(
        "--format",
        choices=sorted(RENDERERS.keys()),
        help="Output mode: 'default' (full report only) or 'ralph' (full report + Ralph plan)",
    )
    parser.add_argument(
        "--output",
        "-o",
        help="Explicit path for the saved full council Markdown report",
    )
    parser.add_argument(
        "--output-dir",
        help="Override output_dir from config",
    )
    parser.add_argument(
        "--ralph-output",
        help="Explicit path for the saved Ralph plan Markdown file",
    )
    parser.add_argument(
        "--ralph-output-dir",
        help="Override ralph_output_dir from config",
    )
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="Do not write any Markdown output files",
    )
    parser.add_argument(
        "--interactive",
        "-i",
        action="store_true",
        help="Interactive mode — enter prompts one after another",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress progress tables; print only the Chairman's final answer",
    )
    return parser


def resolve_single_prompt(args: argparse.Namespace) -> Optional[str]:
    if args.prompt_file:
        return Path(args.prompt_file).read_text(encoding="utf-8").strip()
    if args.prompt:
        return args.prompt.strip()
    if not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
        if piped:
            return piped
    return None


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()

    try:
        config = CouncilConfig(args.config)
        config.apply_overrides(
            chairman=args.chairman,
            council_csv=args.models,
            output_dir=args.output_dir,
            ralph_output_dir=args.ralph_output_dir,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)

    output_format = "ralph" if args.ralph else (args.format or config.default_format)
    if output_format not in RENDERERS:
        print(
            f"Configuration error: unknown format '{output_format}'. "
            f"Available: {', '.join(sorted(RENDERERS.keys()))}",
            file=sys.stderr,
        )
        sys.exit(1)
    ralph_mode = output_format == "ralph"

    if args.interactive:
        console = Console()
        mode_desc = "2-stage" if args.no_ranking else "3-stage"
        if ralph_mode:
            mode_desc += " + ralph"
        console.print(
            f"[bold]LLM Council[/] | Chairman: [magenta]{config.chairman}[/] | "
            f"Council: [cyan]{', '.join(config.council)}[/] | "
            f"Mode: {mode_desc}"
        )
        while True:
            try:
                user_prompt = console.input("[bold red]Council ➤ [/]")
                if not user_prompt.strip():
                    continue
                if user_prompt.strip().lower() in ("exit", "quit"):
                    break
                run = asyncio.run(
                    run_council(
                        user_prompt.strip(),
                        config,
                        system_prompt=args.system,
                        two_stage=args.no_ranking,
                        ralph_mode=ralph_mode,
                        verbose=not args.quiet,
                    )
                )
                if args.quiet:
                    print(run.stage3.content)
                else:
                    console.print(
                        Panel(
                            Markdown(run.stage3.content),
                            title=f"Chairman ({run.chairman_alias})",
                            border_style="green",
                        )
                    )
                if not args.no_save:
                    save_run_outputs(
                        run,
                        config,
                        ralph_mode=ralph_mode,
                        quiet=args.quiet,
                    )
            except (KeyboardInterrupt, EOFError):
                break
        return

    user_prompt = resolve_single_prompt(args)
    if not user_prompt:
        print(
            "Please provide a prompt, --prompt-file, piped stdin, or --interactive.",
            file=sys.stderr,
        )
        sys.exit(1)

    run = asyncio.run(
        run_council(
            user_prompt,
            config,
            system_prompt=args.system,
            two_stage=args.no_ranking,
            ralph_mode=ralph_mode,
            verbose=not args.quiet,
        )
    )

    if args.quiet:
        print(run.stage3.content)
    else:
        console = Console()
        console.print(
            Panel(
                Markdown(run.stage3.content),
                title=f"Chairman ({run.chairman_alias})",
                border_style="green",
            )
        )

    if not args.no_save:
        save_run_outputs(
            run,
            config,
            ralph_mode=ralph_mode,
            explicit_report_path=args.output,
            explicit_ralph_path=args.ralph_output,
            quiet=args.quiet,
        )


if __name__ == "__main__":
    main()
