#!/bin/bash
set -euo pipefail

LOCKFILE=/tmp/splitbills.lock

exec 200>"$LOCKFILE"
if ! flock -n 200; then
    echo "Another instance is running. Exiting."
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Verify venv exists before sourcing
if [[ ! -f "$SCRIPT_DIR/venv/bin/activate" ]]; then
    echo "ERROR: Virtual environment not found at $SCRIPT_DIR/venv"
    exit 1
fi

source "$SCRIPT_DIR/venv/bin/activate"

# Trap to ensure cleanup on exit
cleanup() {
    deactivate 2>/dev/null || true
}
trap cleanup EXIT

# Run the refactored script, passing through all arguments
python3 "$SCRIPT_DIR/split_bills.py" "$@"
