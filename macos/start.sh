#!/bin/bash
# Start the life and the window. The window listens on 127.0.0.1 only.
set -euo pipefail
source "$(dirname "$0")/common.sh"
cd "$ROOT"

if [[ ! -x "$PYTHON" || ! -f "$ROOT/place.txt" ]]; then
  echo "Run macos/install.sh first." >&2
  exit 1
fi

mkdir -p "$SUPPORT/logs" "$SUPPORT/checkpoints"
if [[ "${1:-}" == "--launchd" ]]; then
  exec "$ROOT/macos/run.sh"
fi

launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Started. The window address is in $SUPPORT/logs/launchd.out"
