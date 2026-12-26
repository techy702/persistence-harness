# Shared paths for the macOS scripts. Sourced, not run.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUPPORT="${HOME}/Library/Application Support/Persistence Harness"
LIFE="${PERSISTENCE_LIFE:-$SUPPORT/life}"
VENV="$ROOT/.venv"
PYTHON="$VENV/bin/python"
LABEL="local.persistence-harness"
# Kept outside ~/Library/LaunchAgents so launchd never loads it at login; start.sh loads it.
PLIST="${SUPPORT}/${LABEL}.plist"
