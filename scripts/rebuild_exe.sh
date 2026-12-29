#!/usr/bin/env bash
# Compatibility entrance: all packaging uses the verified Python workflow.
set -euo pipefail
cd "$(dirname "$0")/.."
exec uv run --no-sync --group agent python scripts/package_exe.py "$@"
