#!/bin/bash
# Remove the launchd job. Runs, models and the life stay.
set -euo pipefail
source "$(dirname "$0")/common.sh"
"$ROOT/macos/stop.sh" || true
"$ROOT/macos/remote-off.sh" || true
rm -f "$PLIST" "${HOME}/Library/LaunchAgents/${LABEL}.plist"
echo "The launchd job is gone. The life in $LIFE and the models were left in place."
echo "To remove the sandbox user, run macos/teardown-sandbox.sh."
