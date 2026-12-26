"""A local OpenAI-compatible server for the macOS life, such as oMLX.

The harness talks to the server itself, on 127.0.0.1. The sandbox does not.
The key, when the server wants one, is kept sealed for this account and is never
written in plain text.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from harness import context_limits  # noqa: E402
from harness.endpoint import origin, profile  # noqa: E402
from harness.windows_secret import protect, unprotect  # noqa: E402

KEY_FILE = "model.key"
DEFAULT_URL = "http://127.0.0.1:8000/v1"
OLLAMA_URL = "http://127.0.0.1:11434/v1"


def support() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Persistence Harness"
    return Path.home() / ".local" / "share" / "persistence-harness"


def key_path() -> Path:
    return support() / KEY_FILE


def read_key() -> str:
    """The key from the environment, or from the sealed file. Empty when there is none."""
    for name in ("HARNESS_MODEL_API_KEY", "PERSISTENCE_API_KEY", "OMLX_API_KEY"):
        value = os.environ.get(name, "")
        if value:
            return value
    path = key_path()
    if not path.is_file():
        return ""
    return unprotect(path.read_bytes()).decode("ascii")


def seal_key(key: str) -> None:
    if not key:
        return
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in key):
        raise SystemExit("The model server key must be printable ASCII with no spaces.")
    path = key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(protect(key.encode("ascii")))
    os.chmod(path, 0o600)


def models(url: str, key: str) -> list[dict]:
    try:
        base = origin(url)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    request = urllib.request.Request(base + "/v1/models")
    if key:
        request.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            body = json.loads(answer.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise SystemExit(
                "The model server refused the key. Set HARNESS_MODEL_API_KEY and run install again."
            ) from None
        raise SystemExit(f"The model server answered {error.code} for /v1/models.") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as error:
        raise SystemExit(f"The model server at {base}/v1 did not answer ({error}).") from None
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise SystemExit("The model server did not return a list of models.")
    found = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].isprintable():
            found.append(row)
    return found


def choose(rows: list[dict], wanted: str) -> dict:
    ids = [row["id"] for row in rows]
    if not ids:
        raise SystemExit("The model server listed no models.")
    if wanted:
        if wanted not in ids:
            raise SystemExit("That model id is not in /v1/models. The server lists:\n" + "\n".join(ids))
        return next(row for row in rows if row["id"] == wanted)
    if len(rows) == 1:
        return rows[0]
    raise SystemExit(
        "Set PERSISTENCE_MODEL to one of these model ids:\n" + "\n".join(ids)
    )


def context_of(row: dict, asked: str) -> int:
    """The loaded window when the server reports it. A training maximum is not used."""
    if asked:
        try:
            context = int(asked)
        except ValueError:
            raise SystemExit("PERSISTENCE_CONTEXT must be a whole number.") from None
    else:
        loaded = row.get("loaded_context_length")
        context = loaded if type(loaded) is int else context_limits.MIN_WINDOW
    if context < context_limits.MIN_WINDOW:
        raise SystemExit(
            f"The context must be at least {context_limits.MIN_WINDOW} tokens."
        )
    return context


def write_life(path: Path, url: str, model: str, context: int) -> None:
    values = {
        "world": "sandbox",
        **profile(url, model, context, vision=False),
    }
    text = path.read_text(encoding="utf-8")
    lines = []
    seen = set()
    for line in text.splitlines():
        raw = line[1:].strip() if line.startswith("#") else line.strip()
        key = raw.split("=", 1)[0].strip() if "=" in raw else ""
        if key in values and key not in seen:
            lines.append(f"{key} = {_toml(values[key])}")
            seen.add(key)
        else:
            lines.append(line)
    for key, value in values.items():
        if key not in seen:
            lines.append(f"{key} = {_toml(value)}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _toml(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def main(argv: list[str]) -> int:
    if argv[1:] == ["key"]:
        sys.stdout.write(read_key())
        return 0
    if len(argv) < 2 or argv[1] != "prepare":
        raise SystemExit("macos/local_server.py prepare <life.toml> | key")
    life = Path(argv[2])
    url = os.environ.get("PERSISTENCE_BASE_URL") or DEFAULT_URL
    if os.environ.get("PERSISTENCE_BACKEND") == "ollama" and not os.environ.get("PERSISTENCE_BASE_URL"):
        url = OLLAMA_URL
    key = read_key()
    rows = models(url, key)
    chosen = choose(rows, os.environ.get("PERSISTENCE_MODEL", ""))
    context = context_of(chosen, os.environ.get("PERSISTENCE_CONTEXT", ""))
    if key:
        seal_key(key)
    write_life(life, url, chosen["id"], context)
    print(f"Model {chosen['id']} at {origin(url)}/v1, context {context}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
