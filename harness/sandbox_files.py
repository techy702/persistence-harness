"""Owner files into the macOS sandbox workspace, and files the model sends back.

The Windows path runs a program inside the virtual machine. Here the same acts write the
life's own workspace folder. A path that leaves that folder is refused.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

from .guest_files import GuestRefused, GuestUnavailable

STAGE = "incoming-files"


class SandboxGuest:
    def __init__(self, workspace: Path, home: str):
        self.root = Path(workspace)
        self.home = home
        self.stage_root = self.root / STAGE

    def begin(self, key: str, keep, stop=None):
        self.clear(keep)
        folder = self._stage(key)
        folder.mkdir(parents=True, exist_ok=True)
        have = {}
        for piece in folder.glob("*.part"):
            if piece.stem.isdigit():
                have[int(piece.stem)] = piece.stat().st_size
        free = shutil.disk_usage(self.root).free
        return free, have, set()

    def put(self, key: str, pieces, size: int, stop=None) -> None:
        folder = self._stage(key)
        folder.mkdir(parents=True, exist_ok=True)
        for number, at, length, blocks in pieces:
            path = folder / f"{number}.part"
            with path.open("r+b" if path.exists() else "wb") as out:
                out.truncate(at)
                out.seek(at)
                written = 0
                for block in blocks:
                    out.write(block)
                    written += len(block)
                if written != length:
                    raise GuestUnavailable("a piece did not come whole")

    def check(self, key: str, files: list[dict], size: int, stop=None):
        folder = self._stage(key)
        bad = []
        for one in files:
            path = folder / f"{one['n']}.part"
            if not path.is_file():
                bad.append(one["n"])
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != one.get("sha256"):
                bad.append(one["n"])
        if not bad:
            for one in files:
                named = folder / one["path"]
                named.parent.mkdir(parents=True, exist_ok=True)
                os.replace(folder / f"{one['n']}.part", named)
        return bad, {}

    def plan(self, key: str, into: str, names: list[str], stop=None) -> list[str]:
        folder = self._place(into)
        folder.mkdir(parents=True, exist_ok=True)
        taken = {path.name for path in folder.iterdir()} if folder.is_dir() else set()
        found = []
        for name in names:
            chosen = name
            n = 1
            while chosen in taken:
                stem, dot, suffix = name.partition(".")
                chosen = f"{stem}-{n}{dot}{suffix}"
                n += 1
            taken.add(chosen)
            found.append(chosen)
        return found

    def land(self, key: str, into: str, moves: list[tuple[str, str]], stop=None) -> bool:
        folder = self._stage(key)
        dest = self._place(into)
        dest.mkdir(parents=True, exist_ok=True)
        for source, name in moves:
            target = dest / Path(name).name
            if target.exists():
                return False
            staged = folder / source
            if not staged.exists():
                raise GuestRefused("lost")
            os.replace(staged, target)
        return True

    def clear(self, keep) -> None:
        kept = set(keep)
        if not self.stage_root.is_dir():
            return
        for folder in self.stage_root.iterdir():
            if folder.name not in kept:
                shutil.rmtree(folder, ignore_errors=True)

    def drop(self, key: str) -> None:
        shutil.rmtree(self._stage(key), ignore_errors=True)

    def fetch(self, path: str, file, most: int) -> tuple[int, str]:
        local = self._place(path)
        if not local.is_file() or local.is_symlink():
            raise GuestRefused("missing")
        data = local.read_bytes()
        if len(data) > most:
            raise GuestRefused("large", len(data))
        file.write(data)
        return len(data), hashlib.sha256(data).hexdigest()

    def beside(self, folder: str, most: int) -> list[str]:
        local = self._place(folder)
        if not local.is_dir():
            return []
        names = sorted(path.name for path in local.iterdir() if path.is_file() and not path.is_symlink())
        return names[: most + 1]

    def forget(self, folder: str) -> None:
        shutil.rmtree(self._place(folder), ignore_errors=True)

    def _stage(self, key: str) -> Path:
        if not key or "/" in key or key in (".", ".."):
            raise GuestRefused("place")
        return self.stage_root / key

    def _place(self, path: str) -> Path:
        raw = Path(path)
        if ".." in raw.parts:
            raise GuestRefused("place")
        # Carrier names paths under the home folder, such as <home>/Downloads.
        text = str(raw)
        home = self.home.rstrip("/")
        if text == home or text.startswith(home + "/"):
            local = self.root / "home" / text[len(home):].lstrip("/")
        elif text.startswith("/"):
            local = self.root / text.lstrip("/")
        else:
            local = self.root / text
        resolved_root = self.root.resolve()
        resolved = local.resolve()
        if resolved != resolved_root and resolved_root not in resolved.parents:
            raise GuestRefused("place")
        return local
