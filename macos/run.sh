#!/bin/bash
# launchd starts this. A crash exits non-zero, and launchd starts it again.
# A stop by hand ends launchd first, so this is not started again.
set -euo pipefail
source "$(dirname "$0")/common.sh"
cd "$ROOT"
export PYTHONUNBUFFERED=1
mkdir -p "$SUPPORT/logs"
# The harness calls the model server. The key stays out of the life and the logs.
if [[ -z "${HARNESS_MODEL_API_KEY:-}" ]]; then
  HARNESS_MODEL_API_KEY="$("$PYTHON" "$ROOT/macos/local_server.py" key || true)"
  export HARNESS_MODEL_API_KEY
fi
"$PYTHON" -m harness.supervise --life "$LIFE" >>"$SUPPORT/logs/supervise.log" 2>&1 &
echo $! > "$SUPPORT/supervise.pid"
trap 'kill "$(cat "$SUPPORT/supervise.pid")" >/dev/null 2>&1 || true' EXIT
"$PYTHON" "$ROOT/macos/window.py"
