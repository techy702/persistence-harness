#!/bin/bash
# Let a phone or another computer reach the window through Tailscale Serve.
# The window stays on 127.0.0.1. Tailscale is not installed or signed in from here.
set -euo pipefail
source "$(dirname "$0")/common.sh"

TAILSCALE="$(command -v tailscale || true)"
if [[ -z "$TAILSCALE" && -x /Applications/Tailscale.app/Contents/MacOS/Tailscale ]]; then
  TAILSCALE=/Applications/Tailscale.app/Contents/MacOS/Tailscale
fi
if [[ -z "$TAILSCALE" ]]; then
  echo "Tailscale is not installed. Install it, sign in, then run this again." >&2
  exit 1
fi
if [[ ! -f "$SUPPORT/window.token" ]]; then
  echo "Start the window first, with macos/start.sh." >&2
  exit 1
fi

HOST="$("$TAILSCALE" status --json | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
CODE="$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
mkdir -p "$SUPPORT/remote"
printf '%s\n' "$CODE" > "$SUPPORT/remote/code"
chmod 600 "$SUPPORT/remote/code"
echo "[]" > "$SUPPORT/remote/allowed.json"

"$TAILSCALE" serve --bg --https=443 "http://127.0.0.1:47630"
nohup "$PYTHON" "$ROOT/macos/remote_entry.py" \
  --ui-port 8770 --token-file "$SUPPORT/window.token" --host "$HOST" \
  --code-file "$SUPPORT/remote/code" --allowed "$SUPPORT/remote/allowed.json" \
  >"$SUPPORT/logs/remote.log" 2>&1 &
echo $! > "$SUPPORT/remote/entry.pid"
echo "On the other device, open https://$HOST/?code=$CODE"
echo "The code is also in $SUPPORT/remote/code. Stop this with macos/remote-off.sh."
