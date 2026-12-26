#!/bin/bash
# Install Persistence Harness for this macOS user. Does not download a model.
set -euo pipefail
source "$(dirname "$0")/common.sh"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "This install is for macOS." >&2
  exit 1
fi

mkdir -p "$SUPPORT" "$SUPPORT/embedding" "$SUPPORT/logs" "$LIFE"
if [[ ! -x "$PYTHON" ]]; then
  python3 -m venv "$VENV"
fi
"$PYTHON" -m pip install -r "$ROOT/requirements.txt"

BACKEND="${PERSISTENCE_BACKEND:-openai-local}"
if [[ "$BACKEND" != "openai-local" && "$BACKEND" != "ollama" && "$BACKEND" != "llama" ]]; then
  echo "PERSISTENCE_BACKEND must be openai-local, ollama or llama." >&2
  exit 1
fi
if [[ "$BACKEND" == "openai-local" || "$BACKEND" == "ollama" ]]; then
  if [[ ! -f "$LIFE/life.toml" ]]; then
    "$PYTHON" -m harness.run --life "$LIFE" --new
  fi
  "$PYTHON" "$ROOT/macos/local_server.py" prepare "$LIFE/life.toml"
  cat > "$ROOT/place.txt" <<EOF
machine=
ssh port=
engine=
model=
embedding=$SUPPORT/embedding
runs=$SUPPORT
EOF
  "$PYTHON" - "$LIFE/life.toml" <<'PY'
import sys
from pathlib import Path
path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
lines, seen = [], False
for line in text.splitlines():
    key = line.split("=", 1)[0].strip().lstrip("# ").strip()
    if key == "world" and not seen and (line.startswith("#") or line.startswith("world")):
        lines.append('world = "sandbox"')
        seen = True
    else:
        lines.append(line)
if not seen:
    lines.append('world = "sandbox"')
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
else
if [[ -n "${PERSISTENCE_ENGINE:-}" ]]; then
  ENGINE="$PERSISTENCE_ENGINE"
elif [[ -x /opt/homebrew/bin/llama-server ]]; then
  ENGINE=/opt/homebrew/bin/llama-server
elif [[ -x /usr/local/bin/llama-server ]]; then
  ENGINE=/usr/local/bin/llama-server
else
  ENGINE=/opt/homebrew/bin/llama-server
fi
if [[ ! -x "$ENGINE" ]]; then
  echo "llama-server was not found at $ENGINE." >&2
  echo "Set PERSISTENCE_ENGINE to that program, or use the local OpenAI server." >&2
  exit 1
fi
MODEL="${PERSISTENCE_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  MODEL="$(find "/Volumes/LLM Models" -name '*.gguf' -print -quit 2>/dev/null || true)"
fi
if [[ -z "$MODEL" ]]; then
  echo "No .gguf file was found in /Volumes/LLM Models."
  echo "Set PERSISTENCE_MODEL to the model file, then run this again."
  exit 1
fi

cat > "$ROOT/place.txt" <<EOF
machine=
ssh port=
engine=$ENGINE
model=$MODEL
embedding=$SUPPORT/embedding
runs=$SUPPORT
EOF

if [[ ! -f "$LIFE/life.toml" ]]; then
  "$PYTHON" -m harness.run --life "$LIFE" --new
fi
# The new life starts as memory only. Give it the sandbox computer and the local model.
"$PYTHON" - "$LIFE/life.toml" "$ENGINE" "$MODEL" <<'PY'
import sys
from pathlib import Path
path, engine, model = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
text = path.read_text(encoding="utf-8")
lines = []
seen = set()
want = {
    "world": '"sandbox"',
    "inference": '"managed"',
    "server_program": repr(engine),
    "model_file": repr(model),
    "server_args": '["-ngl", "99"]',
}
for line in text.splitlines():
    key = line.split("=", 1)[0].strip().lstrip("# ").strip()
    if key in want and key not in seen and (line.startswith("#") or line.startswith(key)):
        lines.append(f"{key} = {want[key]}")
        seen.add(key)
    else:
        lines.append(line)
for key, value in want.items():
    if key not in seen:
        lines.append(f"{key} = {value}")
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
fi

mkdir -p "$SUPPORT"
rm -f "${HOME}/Library/LaunchAgents/${LABEL}.plist"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>WorkingDirectory</key><string>${ROOT}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${ROOT}/macos/run.sh</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>${SUPPORT}/logs/launchd.out</string>
  <key>StandardErrorPath</key><string>${SUPPORT}/logs/launchd.err</string>
</dict>
</plist>
EOF

echo "Installed. Start with: $ROOT/macos/start.sh"
echo "The window stays on 127.0.0.1. Phone access is macos/remote-on.sh, and only through Tailscale."
