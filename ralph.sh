#!/usr/bin/env bash
set -euo pipefail

# Thin wrapper around ralph.py.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$SCRIPT_DIR/ralph.py" "$@"
