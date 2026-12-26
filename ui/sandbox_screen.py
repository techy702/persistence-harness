"""Live view of the macOS sandbox: the latest browser picture, not a QEMU display."""

from __future__ import annotations

import time
from pathlib import Path

from .screen import Picture, ScreenUnavailable, png_size


class SandboxScreen:
    def __init__(self, picture: Path):
        self.picture_path = Path(picture)

    def picture(self) -> Picture:
        try:
            data = self.picture_path.read_bytes()
            width, height = png_size(data)
        except (OSError, ValueError) as error:
            raise ScreenUnavailable(
                "the sandbox browser has not made a picture yet", off=not self.picture_path.exists()
            ) from error
        return Picture(data, time.time(), width, height)

    def machine_status(self):
        if self.picture_path.parent.is_dir():
            return {"status": "running"}, "sandbox"
        return None, "the sandbox is not there"

    def snapshot(self, name: str) -> None:
        return None

    def drop_snapshot(self, name: str) -> None:
        return None

    def close(self) -> None:
        return None

    def clear_leftovers(self) -> None:
        return None
