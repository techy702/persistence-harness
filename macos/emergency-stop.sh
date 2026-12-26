#!/bin/bash
# Emergency stop: end the harness, the model server and the sandbox proxy.
set -euo pipefail
source "$(dirname "$0")/common.sh"
cd "$ROOT"
launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
"$PYTHON" -m harness.power --life "$LIFE" emergency
