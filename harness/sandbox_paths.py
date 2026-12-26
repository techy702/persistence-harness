"""Where the macOS sandbox of one life keeps its computer, its proxy and its screen."""

from __future__ import annotations

import os
from pathlib import Path

USER = "persistence-sandbox"
PROXY_PORT = 3128
MODEL_PORT_NOTE = "the model server stays on 127.0.0.1 and is not reached from inside the sandbox"


def root(life: Path) -> Path:
    return Path(life) / "sandbox"


def workspace(life: Path) -> Path:
    return root(life) / "workspace"


def screen_file(life: Path) -> Path:
    return Path(life) / "world" / "screens" / "latest.png"


def profile_file(life: Path) -> Path:
    return root(life) / "sandbox.sb"


def internet_file(life: Path) -> Path:
    return root(life) / "internet.json"


def proxy_record(life: Path) -> Path:
    return root(life) / "run" / "proxy.pid"


def support() -> Path:
    if os.uname().sysname == "Darwin":
        return Path.home() / "Library" / "Application Support" / "Persistence Harness"
    return Path.home() / ".local" / "share" / "persistence-harness"
