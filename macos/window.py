"""Open the window on one life, with checkpoints, and keep the key for Tailscale access."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import checkpoint  # noqa: E402
from ui import __main__ as window  # noqa: E402

SUPPORT = Path.home() / "Library" / "Application Support" / "Persistence Harness"
LIFE = Path(__import__("os").environ.get("PERSISTENCE_LIFE", SUPPORT / "life"))


def main() -> int:
    checkpoints = SUPPORT / "checkpoints"
    checkpoints.mkdir(parents=True, exist_ok=True)
    token_file = SUPPORT / "window.token"

    def ready_token(text: str) -> None:
        # The window prints its address. The key is the part after t=.
        if "t=" in text:
            token_file.write_text(text.split("t=", 1)[1].split()[0], encoding="utf-8")
            token_file.chmod(0o600)

    # ui.main prints the address itself. Read it back from the server by wrapping print.
    printed = getattr(window, "print", print)

    def capture(*args, **kwargs):
        printed(*args, **kwargs)
        ready_token(" ".join(str(a) for a in args))

    window.print = capture
    return window.main(
        ["--life", str(LIFE), "--port", "8770", "--owner-checkpoints", str(checkpoints)],
        checkpoint_backend=checkpoint,
    )


if __name__ == "__main__":
    sys.exit(main())
