#!/bin/bash
# Stop the life gently. A stop by hand is not started again by launchd.
set -euo pipefail
source "$(dirname "$0")/common.sh"
cd "$ROOT"
launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
if [[ -x "$PYTHON" && -d "$LIFE" ]]; then
  "$PYTHON" -m harness.owner --life "$LIFE" stop || true
fi
if [[ -f "$SUPPORT/supervise.pid" ]]; then
  kill "$(cat "$SUPPORT/supervise.pid")" >/dev/null 2>&1 || true
  rm -f "$SUPPORT/supervise.pid"
fi
echo "Stopped."
