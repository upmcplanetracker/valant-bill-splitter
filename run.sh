#!/bin/bash
set -euo pipefail

# Overlapping runs are prevented by split_bills.py itself (lock file in the
# output directory), so cron/systemd/containers calling it directly are covered too.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Verify venv exists before sourcing
if [[ ! -f "$SCRIPT_DIR/venv/bin/activate" ]]; then
    echo "ERROR: Virtual environment not found at $SCRIPT_DIR/venv"
    exit 1
fi

source "$SCRIPT_DIR/venv/bin/activate"

# exec: signals (SIGTERM from systemd/podman stop) go straight to Python,
# which cleans up its temp files before exiting.
exec python3 "$SCRIPT_DIR/split_bills.py" "$@"
