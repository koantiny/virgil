#!/usr/bin/env python3
"""Virgil – a thin multi-provider LLM CLI."""

import os
import sys
import argparse
import tomllib
from pathlib import Path

def load_default_model() -> str:
    """Load the default model name from models.toml, env var, or fallback."""
    # 1. Check for models.toml in the same directory as this script
    config_path = Path(__file__).parent / "models.toml"
    if config_path.exists():
        try:
            with open(config_path, "rb") as f:
                config = tomllib.load(f)
                if "default_model" in config:
                    return config["default_model"]
        except (tomllib.TOMLDecodeError, OSError):
            pass

    # 2. Check environment variable
    env_model = os.environ.get("DEFAULT_MODEL")
    if env_model:
        return env_model

    # 3. Fallback
    return "openrouter/deepseek/deepseek-v4-flash"


def main():
    parser = argparse.ArgumentParser(description="Virgil – LLM CLI")
    parser.add_argument(
        "-m", "--model",
        default=load_default_model(),
        help="Model to use (default: from models.toml or $DEFAULT_MODEL or openrouter/deepseek/deepseek-chat)"
    )
    parser.add_argument(
        "prompt",
        nargs="?",
        help="Prompt to send. If omitted, reads from stdin."
    )
    args = parser.parse_args()

    # Get prompt
    if args.prompt:
        prompt = args.prompt
    else:
        prompt = sys.stdin.read()

    # Call LLM
    try:
        import litellm
        response = litellm.completion(
            model=args.model,
            messages=[{"role": "user", "content": prompt}],
            api_key=os.environ["OPENROUTER_API_KEY"],
            stream=True,
        )
        for chunk in response:
            delta = chunk.choices[0].delta.content or ""
            print(delta, end="", flush=True)
        print()  # final newline
    except KeyError:
        print("Error: OPENROUTER_API_KEY environment variable not set", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
