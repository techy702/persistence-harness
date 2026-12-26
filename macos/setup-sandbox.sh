#!/bin/bash
# One-time setup of the sandbox user. Needs an administrator once. Later runs do not use sudo
# except the single rule written here, which can start only the sandbox user.
set -euo pipefail
source "$(dirname "$0")/common.sh"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "The sandbox user is set up on macOS." >&2
  exit 1
fi

if ! id persistence-sandbox >/dev/null 2>&1; then
  sudo sysadminctl -addUser persistence-sandbox -fullName "Persistence sandbox" -password - -home /Users/persistence-sandbox
fi
sudo mkdir -p /Users/persistence-sandbox
sudo chown persistence-sandbox /Users/persistence-sandbox
sudo chmod 750 /Users/persistence-sandbox
# The owner may start only the sandbox wrapper as that user. The model itself is not given sudo.
echo "$(id -un) ALL=(persistence-sandbox) NOPASSWD: /usr/bin/sandbox-exec, /usr/bin/true" | sudo tee /etc/sudoers.d/persistence-sandbox >/dev/null
sudo chmod 440 /etc/sudoers.d/persistence-sandbox
"$ROOT/macos/allow-sandbox.sh"
echo "The sandbox user is ready. Commands of the model run as that user when sudo -n allows it."
