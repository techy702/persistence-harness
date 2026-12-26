#!/bin/bash
# Remove the sandbox user and its sudo rule. The life itself stays.
set -euo pipefail
sudo rm -f /etc/sudoers.d/persistence-sandbox
if id persistence-sandbox >/dev/null 2>&1; then
  sudo sysadminctl -deleteUser persistence-sandbox
fi
echo "The sandbox user is gone."
