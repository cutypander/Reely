#!/usr/bin/env bash
# Compatibility wrapper delegating to cross-OS pure-stdlib Reely/launch.py.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONDONTWRITEBYTECODE=1
exec python3 -B "$SCRIPT_DIR/launch.py" "$@"
