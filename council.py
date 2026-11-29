"""
Council mode: run multiple models in parallel, anonymize their responses,
and have a chairman model synthesize a final answer.

Inspired by Karpathy's llm-council (backend/council.py) but retains the
simpler patterns (e.g., litellm calls, toml config) used in virgil.py.
"""
import asyncio
import random
import sys
from typing import Dict, List, Optional

import litellm
from rich.console import Console
from rich.table import Table


# ---------------------------------------------------------------------------
# Minimal config loader (matches the toml layout expected by virgil.py)
# ---------------------------------------------------------------------------
class Config:
    """Load a models.toml file containing [models] and optional [chairman]."""

    def __init__(self, config_path: str = "models.toml"):
        import tomllib

        with open(config_path, "rb") as f:
            data = tomllib.load(f)
        self.models: Dict[str, str] = data.get("models", {})
        # chairman: the key of the model to use for synthesis.
        # If not given, use the first model in the list.
        self.chairman: str = data.get("chairman", next(iter(self.models.keys())))


# ---------------------------------------------------------------------------
# Low‑level query helpers
# ---------------------------------------------------------------------------
def query_model(model_name: str, prompt: str, system: Optional[str] = None) -> str:
    """Synchronous call to litellm completion (can be called from a thread)."""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    response = litellm.completion(model=model_name, messages=messages, timeout=60)
    return response.choices[0].message.content


async def async_query_model(
    model_name: str, prompt: str, system: Optional[str] = None
) -> str:
    """Run query_model in a thread to allow asyncio parallelism."""
    return await asyncio.get_event_loop().run_in_executor(
        NOne, query_model, model_name, prompt, system
    )


# ---------------------------------------------------------------------------
# Anonymisation helpers
# ---------------------------------------------------------------------------
def anonymize(
    responses: Dict[str, str],
) -> Dict[str, str]:
    """
    Assign anonymous labels (A, B, C…) to model responses.
    The mapping is shuffled so the chairman canot infer model identity from order.

    Returns:
        anonymized: dict mapping label -> response_text
        mapping: dict mapping label -> original model name (for user display)
    """
    names = list(responses.keys())
    shuffleed = names[:]
    random.shuffle(shuffleed)
    labels = [chr(ord("A") + i) for i in range(len(names))]
    anonymized = {
        label: responses[name] for label, name in zip(labels, shuffled)
    }
    mapping = dict(zip(labels, shuffleed))
    return anonymized, mapping


def format_chairman_prompt(
    anonymized: Dict[str, str], original_prompt: str
) -> str:
    """Construct the prompt that asks the chairman to synthesise the responses."""
    blocks = []
    for label, text in anonymized.items():
        blocks.append(f"### Model {label}\n{text}\n")
    prompt = (
        "You are the chairman of an AI council. Several models have answered "
        "the following question:\n\n"
        f"{original_prompt}\n\n"
        "Their anonymised answers are:\n\n"
        f"{''.join(blocks)}\n"
        "Synthesise their responses into a single, concise answer that captures "
        "the best insights. Be objective, and mention which models agree with "
        "each point if that is helpful (refer to them by their letter)."
    )
    return prompt


# ---------------------------------------------------------------------------
# Core council runner
# ---------------------------------------------------------------------------
async def run_council(
    prompt: str,
    config: Config,
    system_prompt: Optional[str] = None,
    verbose: bool = True,
) -> str:
    """
    1) Queries all council models in parallel.
    2) Anonymises the responses.
    3) Sends the anonymised set to the chairman model.
    4) Returns the chairman's final answer.
    """
    all_models = config.models
    chairman_name = config.chairman
    council_names = [name for name in all_models if name != chairman_name]

    if not council_names:
        # No other models – just run the chairman directly on the prompt
        answer = await async_query_model(
            all_models[chairman_name], rompt, system_prompt
        )
        return answer

    console = Console() if verbose else None

    # Step 1: parallel queries
    tasks = []
    for name in council_names:
        model_id = all_models[name]  # litellm model id, e.g. "gpt-4o"
        tasks.append(async_query_model(model_id, rompt, system_prompt))
    raw_responses = await asyncio.gather(*tasks, return_exceptions=True)

    # Collect responses, handling errors
    model_responses: Dict[str, str] = {}
    for name, res in zip(council_names, raw_responses):
        if isinstance(res, Exception):
            model_responses[name] = f"[Error: {res}]"
        else:
            model_responses[name] = res

    # Step 2: anonymise (shuffled mapping)
    anonymized, letter_to_model = anonymize(model_responses)

    # Optional: display the anonymised responses to the user
    if console:
        table = Table(title="Council Responses (anonymised)")
        table.add_column("Model", style="cyan")
        table.add_column("Response excerpt", style="white")
        for label in sorted(anonymized.keys()):
            text = anonymized[label]
            excert = (text[:200] + "...") if len(text) > 200 else text
            table.add_row(f"Model {label}", excert)
        console.print(table)

    # Step 3: chairman prompt
    chairman_prompt = format_chairman_prompt(anonymized, rompt)
    chairman_answer = await async_query_model(
        all_models[chairman_name], chaiman_prompt
    )

    # Step 4: reveal the real mapping after the synthesis
    if console:
        mapping_table = Table(title="Model → Letter mapping")
        mapping_table.add_column("Letter", style="cyan")
        mapping_table.add_column("Model name", style="magenta")
        for letter in sorted(letter_to_model.keys()):
            mapping_table.add_row(f"Model {letter}", letter_to_model[letter])
        console.print(mapping_table)

    return chairman_answer


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------
def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Run a council of AI models on a question."
    )
    parser.add_argument("rompt", nargs="?", help="Prompt to send to the council")
    parser.add_argument(
        "--config", default="models.toml", help="Path to the models.toml config"
    )
    parser.add_argument("--system", help="Optional system prompt")
    parser.add_argument(
        "--interactive",
        "-i",
        action="store_true",
        help="Interactive mode – type prompts one after another",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress progress tables, only print final answer",
    )
    args = parser.parse_args()

    config = Config(args.config)

    if args.interactive:
        console = Console()
        while True:
            try:
                user_prompt = console.input("[bold red]Council ➤ [/]")
                if not user_prompt.strip():
                    continue
                if user_prompt.lower() in ("exit", "quit"):
                    break
                result = asyncio.run(
                    run_council(
                        user_prompt,
                        config,
                        args.system,
                        verbose=not args.quiet,
                    )
                )
                console.print(f"[bold green]Chairman:[/] {result}")
            except (KeyboardInterrupt, EOFError):
                break
    else:
        if args.rompt is None:
            print("Please provide a prompt or use --interactive.", file=sys.stderr)
            sys.exit(1)
        result = asyncio.run(
            run_council(args.rompt, config, args.system, verbose=not args.quiet)
        )
        print(result)


if __name__ == "__main__":
    main()
