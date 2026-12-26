#!/bin/bash
# Let the sandbox user walk to this life's workspace and notes, and to nothing else of the owner.
# Needs an administrator once per life folder. The archive in data/ is not opened to that user.
set -euo pipefail
source "$(dirname "$0")/common.sh"

if ! id persistence-sandbox >/dev/null 2>&1; then
  echo "Run macos/setup-sandbox.sh first." >&2
  exit 1
fi

allow_search() {
  local path="$1"
  [[ -e "$path" ]] || return 0
  chmod +a# 0 "persistence-sandbox allow search,readattr" "$path" 2>/dev/null || \
    sudo chmod +a# 0 "persistence-sandbox allow search,readattr" "$path"
}

allow_search "$HOME"
allow_search "$HOME/Library"
allow_search "$HOME/Library/Application Support"
allow_search "$SUPPORT"
allow_search "$LIFE"
mkdir -p "$LIFE/world" "$LIFE/sandbox/workspace/home"
chmod +a "persistence-sandbox allow read,write,execute,delete,add_file,add_subdirectory,file_inherit,directory_inherit" "$LIFE/world" 2>/dev/null || \
  sudo chmod +a "persistence-sandbox allow read,write,execute,delete,add_file,add_subdirectory,file_inherit,directory_inherit" "$LIFE/world"
chmod +a "persistence-sandbox allow read,write,execute,delete,add_file,add_subdirectory,file_inherit,directory_inherit" "$LIFE/sandbox" 2>/dev/null || \
  sudo chmod +a "persistence-sandbox allow read,write,execute,delete,add_file,add_subdirectory,file_inherit,directory_inherit" "$LIFE/sandbox"
# The workspace and its subfolders are made before the rule above is put on the sandbox
# folder, so they do not inherit it. Give them, and what is in them, the same access.
chmod -R +a "persistence-sandbox allow read,write,execute,delete,add_file,add_subdirectory,file_inherit,directory_inherit" "$LIFE/sandbox/workspace" 2>/dev/null || \
  sudo chmod -R +a "persistence-sandbox allow read,write,execute,delete,add_file,add_subdirectory,file_inherit,directory_inherit" "$LIFE/sandbox/workspace"
if [[ -d "$LIFE/data" ]]; then
  chmod 700 "$LIFE/data"
fi
echo "The sandbox user can reach the workspace and the notes of $LIFE."
