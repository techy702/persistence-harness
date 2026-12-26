#!/bin/bash
# Take the Tailscale address away. The window on this Mac stays as it is.
set -euo pipefail
source "$(dirname "$0")/common.sh"
TAILSCALE="$(command -v tailscale || true)"
if [[ -z "$TAILSCALE" && -x /Applications/Tailscale.app/Contents/MacOS/Tailscale ]]; then
  TAILSCALE=/Applications/Tailscale.app/Contents/MacOS/Tailscale
fi
if [[ -n "$TAILSCALE" ]]; then
  "$TAILSCALE" serve --https=443 --set-path=/ off >/dev/null 2>&1 || true
fi
if [[ -f "$SUPPORT/remote/entry.pid" ]]; then
  kill "$(cat "$SUPPORT/remote/entry.pid")" >/dev/null 2>&1 || true
  rm -f "$SUPPORT/remote/entry.pid"
fi
echo "Remote access is off."
