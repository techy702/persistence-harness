"""Named saves of one trusted, stopped run. The host supplies the checkpoint module.

Each published directory contains the ordinary checkpoint under "checkpoint" and a
small private receipt. Listing reports what passed verification at capture. Recovery
must check the checkpoint again and independently verify any external disk snapshot.

The receipt is never changed: a new name is kept in a file beside it. A checkpoint is deleted
only one at a time, by its name and size, and only while the host can say that no other run
needs it. It is first set aside whole under a name no listing takes, so a deletion cut off
half way leaves nothing that looks usable. For a run with a machine the other half of a checkpoint
is a snapshot inside the disk of its machine. It is deleted before the folder that names it.

Loading a checkpoint takes the run itself back (checkpoint_load).
"""

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import (
    backup_return,
    checkpoint_load,
    checkpoint_state,
    returned_settings,
    run_disks,
    save_hold,
    startguard,
)
from .config import Settings
from .control import owner_log
from .life_folder import (
    ENDED_FILE,
    LIFE_FILE,
    NEUTRAL_ENDED_FILE,
    OPENING_FILE,
    SETTINGS_LOCK,
    LifeBusy,
    LifeLock,
    _settings_file,
    life_settings,
    lock_held,
)
from .run_draft import DraftError
from .run_library import _identity, _route
from .run_prepare import _publish

NAME_LIMIT = 80
PAGE_LIMIT = 50
_MAX_ENTRIES = 1024
_MANIFEST_BYTES = 32 * 1024 * 1024
_TOTAL_OF = 100
_RECEIPT_BYTES = 4096
_KEY = re.compile("[a-f0-9]{32}")
_SAVED = re.compile(r"[0-9]{20}-([a-f0-9]{32})")
_LOCK = ".checkpoint.lock"

_ASIDE = ".capture-removing-"
_PLAN = ".capture-plan.json"
_LABEL = "label.json"
_LOOSE = ".capture-loose.json"


_CARRIED = {
    "data/life.db",
    "data/recall-shadow.db",
    "data/web-in-notes.db",
    "data/ALERT.txt",
    f"data/{ENDED_FILE}",
    f"data/{NEUTRAL_ENDED_FILE}",
    f"data/{startguard.START_MARK}",
}
_LOGS = (
    "growth.jsonl",
    "harness-log.txt",
    "health.jsonl",
    "llama-server.log",
    "strata-server.log",
)
_STATES = (
    "backup-state.json",
    "fallback-process.json",
    "harness-process.json",
    "indexing.json",
    "live.json",
    "model-server.json",
    "resources.json",
    "supervisor-process.json",
)

_LEFT_BEHIND = {
    *(f"data/{name}{end}" for name in _LOGS for end in ("", ".1")),
    *(f"data/{name}{end}" for name in _STATES for end in ("", ".tmp")),
    f"data/{startguard.PERMISSION_FILE}",
    "data/ALERT.txt.new",
    "data/control/pc-in-use",
    "data/backup-checks.json",
    "data/backup-checks.tmp",
    "data/mailbox/backup-checks.json",
    "data/mailbox/backup-checks.tmp",
    "data/beat.txt",
    "data/live-reply.jsonl",
    "data/owner-log.jsonl",
    "data/stop-window.txt",
    *(f"data/{name}" for name in save_hold.FILES),
    checkpoint_load.WENT_BACK,
    "data/control/window-id",
    "data/control/window-id.tmp",
    "data/control/window.lock",
    "data/control/supervising.lock",
    "data/control/stop",
    "data/control/stop-generation",
}

_LEFT_NAMES = re.compile(
    r"data/(?:[0-9a-f]{24}-emergency-stop-window\.txt|recall-shadow-[1-9][0-9]?\.f16)"
)


_GOES_BACK = {
    "data/ALERT.txt.new",
    "data/beat.txt",
    "data/indexing.json",
    "data/indexing.json.tmp",
    "data/live-reply.jsonl",
    "data/live.json",
    "data/live.json.tmp",
    checkpoint_load.WENT_BACK,
}
_OWN_SNAPSHOT = re.compile("checkpoint-[0-9a-f]{32}")
_REMOVED_ENTRIES = 200_000
EVERY_DAYS = (0, 1, 3, 7, 14, 30)
KEEP = (0, 3, 5, 7, 10, 20)
KEEP_FIRST = 7
QUIET_SECONDS = 600
_NOT_STILL = (
    "The run did not hold still to the end, so nothing was saved: it was stopped, or its files take "
    "longer than a minute to copy. Save it while it is stopped."
)
_ALWAYS_FREE = 5 * 2**30
_SIZE_STANDS = 60.0
ROOM = 10 * 2**30


class CheckpointError(Exception):
    """Invalid input."""


class CheckpointConflict(CheckpointError):
    """The source is active, changed or busy."""


class CheckpointUnavailable(CheckpointError):
    """The operation could not be verified."""


class CheckpointIncompatible(CheckpointUnavailable):
    """The checkpoint needs its original environment or cannot safely move."""


class CheckpointNotHere(CheckpointIncompatible):
    """What the run works with is not set up on this PC. The words are the owner's."""


class CheckpointNeeded(CheckpointUnavailable):
    """Another run needs the checkpoint, or the host cannot tell."""


class LoadNotFinished(CheckpointUnavailable):
    """The run is past the turning point. It cannot start until the rest is done."""


class RemovalUnfinished(CheckpointUnavailable):
    """The checkpoint is out of every list, but some of its files are still there."""


class CalledOff(CheckpointConflict):
    """The owner called it off before anything was changed."""


class PublishedBranchError(CheckpointUnavailable):
    """Publication succeeded, but cleanup or lock release failed."""

    def __init__(self, branch_id: str):
        self.branch_id = branch_id
        super().__init__("The branch was created, but finalization failed.")


@contextmanager
def _private():
    try:
        yield
    except CheckpointError:
        raise
    except LifeBusy:
        raise CheckpointConflict(
            "A checkpoint is being saved, restored or changed. Try again after it."
        ) from None
    except Exception:

        raise CheckpointUnavailable("Checkpoint storage or verification failed.") from None


def _gb(size: int) -> str:
    return f"{size / 1e9:.1f} GB"


def _name(value: str) -> None:
    if (
        type(value) is not str
        or len(value) > NAME_LIMIT
        or not value.strip()
        or not value.isprintable()
    ):
        raise CheckpointError("Expected a printable checkpoint name of 1 to 80 characters.")


@dataclass(frozen=True)
class SavedCheckpoint:
    checkpoint_id: str
    name: str
    made_ts: float
    highest_item: int
    world: str
    inference_state: str

    def __post_init__(self):
        _name(self.name)
        if (
            not _KEY.fullmatch(self.checkpoint_id)
            or type(self.made_ts) is not float
            or not math.isfinite(self.made_ts)
            or self.made_ts <= 0
            or type(self.highest_item) is not int
            or self.highest_item < 0
            or self.world not in ("none", "vm", "sandbox")
            or self.inference_state not in ("candidate", "omitted")
        ):
            raise CheckpointUnavailable("Invalid checkpoint receipt.")


class PublishedCheckpointError(CheckpointUnavailable):
    """The verified checkpoint exists despite a failed reservation release or cleanup."""

    def __init__(self, checkpoint: SavedCheckpoint):
        self.checkpoint = checkpoint
        self.checkpoint_id = checkpoint.checkpoint_id
        super().__init__("The checkpoint was saved, but finalization failed.")


@dataclass(frozen=True)
class Plan:
    """The owner's choice for this checkpoint folder. Zero is off, and both are off at first."""

    every_days: int = 0
    keep: int = 0
    revision: int = 0
    clears: bool = False

    def __post_init__(self):
        if (
            type(self.every_days) is not int
            or type(self.keep) is not int
            or type(self.revision) is not int
            or type(self.clears) is not bool
            or self.every_days not in EVERY_DAYS
            or self.keep not in KEEP
            or not 0 <= self.revision < 2**53
        ):
            raise CheckpointError("Invalid checkpoint schedule.")



_UNREAD = (
    CheckpointError,
    AttributeError,
    KeyError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)

@dataclass(frozen=True)
class Loaded:
    checkpoint: SavedCheckpoint
    before: SavedCheckpoint | None


@dataclass(frozen=True)
class VerifiedSnapshot:
    """Host-only proof of the matching, stopped machine and disk at the source cut."""

    name: str
    scripts: Path
    verify: Callable[[Path, str], bool]
    drop: Callable[[], None] | None = None

    def check(self, life: Path) -> None:
        if (
            not re.fullmatch("[A-Za-z0-9_-]{1,128}", self.name)
            or not self.scripts.is_absolute()
            or self.scripts.drive.startswith("\\")
            or not _identity(self.scripts, directory=True)
            or self.verify(life, self.name) is not True
        ):
            raise CheckpointUnavailable("The stopped disk snapshot could not be verified.")


def _storage(path: Path) -> tuple:
    identity = _identity(path, directory=True)
    for folder in (path, *path.parents):
        if any((folder / marker).exists() for marker in (LIFE_FILE, "life.db")):
            raise CheckpointUnavailable("Checkpoint storage must be outside all runs.")
    return identity


def _small_json(path: Path):
    if not _identity(path, optional=True):
        return None
    with path.open("rb") as source:
        return json.loads(source.read(_RECEIPT_BYTES).decode("utf-8"))


def _only_ordinary(folder: Path) -> None:
    """Nothing in a checkpoint may lead anywhere else, or it is not deleted."""
    pending, left = [folder], _REMOVED_ENTRIES
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                linked = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                left -= 1
                if (
                    linked
                    or left < 0
                    or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                ):
                    raise CheckpointUnavailable(
                        "The checkpoint holds a link or too many files. Nothing was deleted."
                    )
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))


def _delete(folder: Path) -> None:
    """Remove a checkpoint set aside, also the files in it that are read-only."""

    def writable(again, path, error):
        if not isinstance(error, PermissionError):
            raise error
        os.chmod(path, stat.S_IWRITE)
        again(path)

    shutil.rmtree(folder, onexc=writable)


def _logged(log: Path, checkpoint_id: str) -> bool:
    """Whether the deletion of this checkpoint is in the owner's record already."""
    if not _identity(log, optional=True):
        return False
    said = f'"action": "checkpoint_deleted", "checkpoint": "{checkpoint_id}"'
    with log.open(encoding="utf-8", errors="replace") as lines:
        return any(said in line for line in lines)


def _held(path: Path) -> bool:
    return bool(_identity(path, optional=True) and lock_held(path))


def _quiet(*_said) -> None:
    pass


def _no_command(*_args, **_kwargs):
    raise CheckpointUnavailable("Disk commands are unavailable.")


def _completed_stop(paths: dict, source: Path) -> None:
    """Only a counted, empty gentle request can be left with the old run."""
    stop, generation = "data/control/stop", "data/control/stop-generation"
    if generation not in paths and stop not in paths:
        return
    if generation in paths and paths.get(stop, 0) == 0:
        _identity(source / generation)
        with (source / generation).open("rb") as stream:
            if re.fullmatch(rb"[1-9][0-9]{0,18}-[0-9a-f]{8}", stream.read(32)):
                return
    raise CheckpointIncompatible("The checkpoint has an unresolved stop request.")


def _branch_files(profile: dict, made: dict, source: Path) -> dict:
    """Project a verified manifest onto durable, relocatable files only."""
    if (
        profile.get("world", "none") != "none"
        or profile.get("inference", "managed") != "managed"
        or profile.get("lock_settings") is not True
        or SETTINGS_LOCK not in (made["begun_with"] or {})
        or made["begun_with"].get("strata_config")
        or any(k.startswith("vm_") for k in profile)
        or {
            "strata_config",
            "server_url",
            "server_program",
            "ssh_program",
            "embed_cache_dir",
            "backup_dir",
            "chat_template_file",
        }
        & profile.keys()
    ):
        raise CheckpointIncompatible("The checkpoint needs a locked, portable profile.")
    if (
        made["pictures"]["files"]
        or made["first_request"].get("pictures")
        or made["messages"]["waiting_outside"]
    ):
        raise CheckpointIncompatible("Attachments or pending messages require the original run.")
    keep = {LIFE_FILE, OPENING_FILE, *_CARRIED}
    paths = {f["path"]: f["bytes"] for f in made["files"]}
    _completed_stop(paths, source)
    for key in ("model_file", "vision_file", "lora_file"):
        if value := profile.get(key):
            path = Path(value)
            if (
                path.anchor
                or ".." in path.parts
                or path.as_posix() not in paths
                or path.parts[0].casefold() in ("world", "data")
                or path.suffix.lower() != ".gguf"
            ):
                raise CheckpointIncompatible("A model asset cannot be relocated.")
            keep.add(path.as_posix())
    files = []
    for item in made["files"]:
        path = item["path"]
        if path in _LEFT_BEHIND or _LEFT_NAMES.fullmatch(path):
            continue
        if path in keep or path.startswith(("world/", "data/archive-copy/", "data/mailbox/")):
            files.append(item)
        else:
            raise CheckpointIncompatible("The checkpoint contains files that cannot be relocated.")
    return {**made, "files": files, "bytes": sum(f["bytes"] for f in files)}


def _without_start(profile: dict, made: dict) -> tuple[dict, dict]:
    """The same without what the run is started with: that is taken from this PC, and its files are
    none of the checkpoint's."""
    rest = {k: v for k, v in profile.items() if k not in returned_settings.STARTED_WITH}
    began = {**(made["begun_with"] or {}), "strata_config": None}
    return rest, {**made, "begun_with": began}


@contextmanager
def _said_here():
    try:
        yield
    except (returned_settings.NotUsed, backup_return.ReturnRefused) as error:
        raise CheckpointNotHere(str(error)) from None
    except DraftError:
        raise CheckpointNotHere(
            "The list of models on this PC could not be read. Nothing was made."
        ) from None


class OwnerCheckpoints:
    """An existing dedicated local directory and a run chosen by the host, never the client."""

    _profiles: Callable[[], list[dict]] | None = None
    _drop_while_on = None
    _saving = None

    def __init__(
        self,
        life: Path,
        directory: Path,
        *,
        backend,
        snapshot=None,
        branch_directory: Path | None = None,
    ):
        with _private():
            for path in (life, directory):
                if not path.is_absolute() or path.drive.startswith("\\") or not path.name:
                    raise CheckpointUnavailable("Local checkpoint paths are required.")
                backend._local(path)
            backend._output(life, directory)
            self._branches = branch_directory
            if branch_directory is not None:
                if (
                    not branch_directory.is_absolute()
                    or not branch_directory.name
                    or any(
                        p.is_relative_to(branch_directory) or branch_directory.is_relative_to(p)
                        for p in (life, directory)
                    )
                ):
                    raise CheckpointUnavailable("A dedicated local branch folder is required.")
                backend._local(branch_directory)
                self._branch_root = _storage(branch_directory)
            self._life = life
            self._root = directory
            self._backend = backend
            self._snapshot = snapshot
            self._storage = _storage(directory)
            self._route = _route(life)
            self._binding_lock = threading.Lock()
            self._profile = backend._sha(life / LIFE_FILE)
            self._world = _settings_file(life / LIFE_FILE, direct=True).get("world", "none")
            self._world_id = _identity(life / "world", directory=True, optional=True)
            self._lock = directory / _LOCK
            self._contents = {}
            self._next = None
            self._went_back = False
            self._entries()


            self._destination = hashlib.sha256(os.fsencode(os.path.normcase(life))).hexdigest()
            self.run_key = hashlib.sha256(repr(self._route).encode()).hexdigest()[:32]

    @property
    def world(self) -> str:
        """The registered run profile's world, checked against its viewer at binding."""
        return self._world

    def _entries(self) -> dict[str, Path]:
        """Bound directory work without opening any archive or model state."""
        found = []
        with os.scandir(self._root) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_ENTRIES:
                    raise CheckpointUnavailable("Checkpoint directory limit reached.")
                if entry.name == _LOCK or entry.name.startswith(".capture-"):
                    continue
                if not _SAVED.fullmatch(entry.name):
                    raise CheckpointUnavailable("A dedicated checkpoint folder is required.")
                found.append(Path(entry.path))
        entries = {path.name.split("-")[1]: path for path in sorted(found, reverse=True)}
        if len(entries) != len(found):
            raise CheckpointUnavailable("Ambiguous checkpoint identifier.")
        return entries

    def is_bound_to(self, life: Path) -> bool:
        try:
            if life != self._life:
                return False
            with self._binding_lock:
                route = _route(life)
                if (
                    route[:3] != self._route[:3]
                    or _identity(life / "world", directory=True, optional=True) != self._world_id
                    or self._backend._sha(life / LIFE_FILE) != self._profile
                    or _storage(self._root) != self._storage
                ):
                    return False

                if self._route[-1] is None:
                    self._route = route
                return self._route == route
        except (OSError, ValueError, RuntimeError, CheckpointError):
            return False

    def settings_saved(self, raw: bytes) -> None:
        """The host itself has just written these settings into the bound run, before its first
        start. Any other change still ends the binding."""
        with self._binding_lock:
            run, _, *rest = _route(self._life)
            path = self._life / LIFE_FILE
            if (run, *rest) != (self._route[0], *self._route[2:]) or path.read_bytes() != raw:
                return
            self._route = _route(self._life)
            self._profile = self._backend._sha(path)
        if follow := getattr(self._snapshot, "settings_saved", None):
            follow(raw)

    def _source(self) -> None:
        if not self.is_bound_to(self._life):
            raise CheckpointConflict("The selected run or checkpoint folder has changed.")
        if checkpoint_load.pending(self._life):
            raise CheckpointConflict("A checkpoint is being loaded.")
        locks = ("harness.lock", "control/supervising.lock", "control/window.lock")
        if any(_held(self._life / "data" / name) for name in locks):
            raise CheckpointConflict("The run is active.")
        if not self._route[-1] or self._world not in ("none", "vm", "sandbox"):
            raise CheckpointUnavailable("No supported archive is available.")
        if self._world in ("none", "sandbox") and not self._world_id:
            raise CheckpointUnavailable("Run files are missing.")
        if self._world == "vm" and not callable(self._snapshot):
            raise CheckpointUnavailable("A verified stopped disk snapshot is required.")

    def status(self) -> str:
        """Advisory only. Every save rechecks before capture and publication."""
        try:
            with _private():
                self._source()
                if _held(self._lock):
                    return "busy"
                if self._world == "vm":
                    ready = getattr(self._snapshot, "ready", None)
                    if ready is not None and ready(self._life) is not True:
                        return "unavailable"
                return "ready"
        except CheckpointConflict:
            return "active" if self.is_bound_to(self._life) else "unavailable"
        except CheckpointError:
            return "unavailable"

    def _receipt(self, folder: Path, *, verify: bool = False) -> SavedCheckpoint:
        _identity(folder, directory=True)
        path = folder / "receipt.json"
        _identity(path)
        with path.open("rb") as source:
            raw = source.read(_RECEIPT_BYTES + 1)
        if len(raw) > _RECEIPT_BYTES:
            raise CheckpointUnavailable("Invalid checkpoint receipt.")
        data = json.loads(raw.decode("utf-8"))
        if (
            data.pop("destination") != self._destination
            or data["checkpoint_id"] != folder.name.rsplit("-", 1)[-1]
        ):
            raise CheckpointUnavailable("Checkpoint identity mismatch.")
        checkpoint = folder / "checkpoint"
        _identity(checkpoint, directory=True)
        required = [self._backend.MANIFEST, LIFE_FILE, "data/life.db"]
        if data["inference_state"] == "candidate":
            required.extend((checkpoint_state.RECORD, checkpoint_state.SLOT))
        for rel in required:
            _identity(self._backend._child(checkpoint, rel))
        digest = data.pop("manifest_sha256", None)
        if verify and digest is None:
            raise CheckpointIncompatible("This checkpoint has no recorded manifest fingerprint.")
        if verify and digest != self._backend._sha(checkpoint / self._backend.MANIFEST):
            raise CheckpointUnavailable("The checkpoint manifest cannot be verified.")
        saved = SavedCheckpoint(**data)
        return replace(saved, name=self._label(folder).get("name", saved.name))

    def _label(self, folder: Path) -> dict:
        """The name given since, and whether nobody named it. A damaged file counts as none."""
        try:
            found = _small_json(folder / _LABEL)
            if found is None:
                return {}
            _name(found["name"])
            return {"name": found["name"], "automatic": found["automatic"] is True}
        except (CheckpointError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return {}

    def about(self, checkpoint_id: str) -> dict:
        """What one listed checkpoint contains, and whether it was saved by the schedule."""
        with _private():
            folder = self._chosen(checkpoint_id)
            automatic = self._label(folder).get("automatic", False)
            return {**self._about(folder), "automatic": automatic}

    def _chosen(self, checkpoint_id: str) -> Path:
        if type(checkpoint_id) is not str or not _KEY.fullmatch(checkpoint_id):
            raise CheckpointError("Invalid checkpoint identifier.")
        folder = self._entries().get(checkpoint_id)
        if folder is None:
            raise CheckpointConflict("This checkpoint is not there any more.")
        return folder

    @contextmanager
    def _changing(self):
        """No save, branch, restore or other change goes on meanwhile. Never waits."""
        with _private():
            if not self.is_bound_to(self._life):
                raise CheckpointConflict("The selected run or checkpoint folder has changed.")
            _identity(self._lock, optional=True)
            with LifeLock(self._lock, wait=0):
                yield

    def rename(self, checkpoint_id: str, name: str, new_name: str) -> SavedCheckpoint:
        """`name` is the one the page showed: a name given meanwhile is never lost."""
        _name(new_name)
        with self._changing():
            folder = self._chosen(checkpoint_id)
            if self._receipt(folder).name != name:
                raise CheckpointConflict("This checkpoint was renamed in another window.")
            self._backend._write_json(folder / _LABEL, {"name": new_name, "automatic": False})
            return self._receipt(folder)

    def unfinished(self) -> list[str]:
        """Checkpoints whose deletion was cut off."""
        with _private():
            return list(self._aside())

    def _aside(self) -> dict[str, Path]:
        found = {}
        with os.scandir(self._root) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_ENTRIES:
                    raise CheckpointUnavailable("Checkpoint directory limit reached.")
                match = _SAVED.fullmatch(entry.name.removeprefix(_ASIDE))
                if match and entry.name.startswith(_ASIDE):
                    found[match[1]] = Path(entry.path)
        return found

    def remove(self, checkpoint_id: str, name: str, size: int | None, *, needed) -> None:
        """Delete one checkpoint the owner confirmed by its name and size. `needed(id)` must
        answer False, literally, at the last moment. One set aside before is only finished."""
        with self._changing():
            left = self._aside().get(checkpoint_id) if type(checkpoint_id) is str else None
            if left is None:
                folder = self._chosen(checkpoint_id)
                identity = _identity(folder, directory=True)
                saved = self._receipt(folder)
                if saved.name != name or self._about(folder).get("bytes") != size:
                    raise CheckpointConflict("This checkpoint is not the one that was confirmed.")
                _only_ordinary(folder)
                if needed(checkpoint_id) is not False:
                    raise CheckpointNeeded(
                        "Another run needs this checkpoint for its recovery. It is kept."
                    )
                left = self._set_aside(folder, identity, saved)
            else:
                identity = None
            try:
                identity = identity or _identity(left, directory=True)
                if not _logged(self._owner_log, checkpoint_id):
                    self._log_deletion(left, checkpoint_id)
                _only_ordinary(left)
            except Exception:
                raise RemovalUnfinished(
                    "The checkpoint is deleted, but some of its files are still there."
                ) from None
            self._drop_snapshot_of(left)
            try:
                if _identity(left, directory=True) != identity:
                    raise CheckpointUnavailable("The checkpoint folder changed.")
                _delete(left)
            except Exception:
                raise RemovalUnfinished(
                    "The checkpoint is deleted, but some of its files are still there."
                ) from None

    def finish_removals(self) -> None:
        """What a break, or a machine that was on, left of deletions the owner confirmed."""
        for checkpoint_id in self.unfinished():
            with suppress(RemovalUnfinished):
                self.remove(checkpoint_id, "", None, needed=None)
        if (loose := self._loose()) and self._disk:
            with self._changing():
                named = self._named_snapshots()
                self._drop([one for one in loose if one not in named])
                (self._root / _LOOSE).unlink()

    def waits(self) -> bool:
        """Whether there is something for `finish_removals`."""
        return bool(self.unfinished() or self._loose())



    @property
    def _disk(self):
        """The run's machine, where snapshots can be gone back to and deleted."""
        found = self._snapshot if self._world == "vm" else None
        return found if getattr(found, "goes_back", False) else None

    def _snapshot_name(self, folder: Path) -> str | None:
        """What this checkpoint says of its other half. An error when that cannot be read."""
        name = self._manifest(folder / "checkpoint")[0]["disk"]["snapshot"]
        if name is not None and type(name) is not str:
            raise ValueError
        return name

    def _named_snapshots(self, *, but: Path | None = None) -> set[str]:
        folders = [*self._entries().values(), *self._aside().values()]
        return {self._snapshot_name(folder) for folder in folders if folder != but} - {None}

    def _drop_snapshot_of(self, aside: Path) -> None:
        """Only one that nothing else names. When that is not known it stays, and is found again
        as a left-over one (`leftovers`)."""
        if self._disk is None:
            return
        try:
            name = self._snapshot_name(aside)
            if name is None or name in self._named_snapshots(but=aside):
                return
        except _UNREAD:
            return
        try:
            self._drop([name])
        except CheckpointError:
            raise RemovalUnfinished(
                "The checkpoint is deleted. Its copy inside the computer's disk goes by itself as "
                "soon as the computer of this run is off."
            ) from None

    def deletes_while_on(self, drop: Callable[[str], None]) -> None:
        self._drop_while_on = drop

    def _drop(self, names: list[str]) -> None:
        """With the machine off by qemu-img, and while it is on by the machine itself: a run that is
        never switched off would fill the drive otherwise."""
        try:
            self._disk.drop(names)
        except CheckpointError:
            if self._drop_while_on is None or not self._disk.is_its_own():
                raise
            there = self._disk.snapshots() or {}
            with suppress(Exception):
                for name in names:
                    if name in there:
                        self._drop_while_on(name)
            left = self._disk.snapshots()
            if left is None or left.keys() & set(names):
                raise

    def disk_sizes(self) -> dict | None:
        """What deleting each checkpoint gives back inside the disk file of the run's computer, and
        what all of them hold on to there. The file on this PC does not get smaller."""
        there = self._disk.snapshots() if self._disk else None
        if there is None:
            return None
        alone, total = self._disk.held_by() or ({}, None)
        return {"there": there, "alone": alone, "total": total}

    def disk_half(self, checkpoint_id: str, sizes: dict | None) -> dict | None:
        """For one listed checkpoint. `sizes`: disk_sizes()."""
        if self._world != "vm":
            return None
        try:
            name = self._snapshot_name(self._chosen(checkpoint_id))
        except _UNREAD:
            return {"there": False, "own_bytes": None}
        if sizes is None:
            return {"there": None, "own_bytes": None}
        return {"there": name in sizes["there"], "own_bytes": sizes["alone"].get(name)}

    def leftovers(self, sizes: dict | None) -> list[dict]:
        """Snapshots made for checkpoints that are gone: 1.0.0 deleted only the folder. None is
        named while a checkpoint cannot be read, whose it could be."""
        if sizes is None:
            return []
        try:
            with _private():
                named = self._named_snapshots()
        except (CheckpointError, *_UNREAD):
            return []
        loose = [
            one
            for name, one in sizes["there"].items()
            if _OWN_SNAPSHOT.fullmatch(name) and name not in named
        ]
        names = self._deleted_names({one.name for one in loose}) if loose else {}
        return [
            {
                "snapshot": one.name,
                "made_ts": one.made_ts,
                "name": names.get(one.name),
                "own_bytes": sizes["alone"].get(one.name),
            }
            for one in sorted(loose, key=lambda one: one.made_ts)
        ]

    def _deleted_names(self, snapshots: set[str]) -> dict[str, str]:
        found = {}
        with suppress(OSError, RuntimeError, ValueError):
            if _identity(self._owner_log, optional=True):
                with self._owner_log.open(encoding="utf-8", errors="replace") as lines:
                    for line in lines:
                        if '"action": "checkpoint_deleted"' in line:
                            said = json.loads(line)
                            if said.get("snapshot") in snapshots:
                                found[said["snapshot"]] = said.get("name")
        return found

    def remove_leftovers(self, snapshots: list[str]) -> None:
        """Those the owner confirmed, all of them left-over ones still."""
        with self._changing():
            loose = {one["snapshot"] for one in self.leftovers(self.disk_sizes())}
            if not snapshots or not set(snapshots) <= loose:
                raise CheckpointConflict("These are not left-over copies any more.")
            owner_log(self._owner_log, "checkpoint_leftovers_deleted", snapshots=snapshots)
            self._drop(snapshots)

    @property
    def _owner_log(self) -> Path:
        return self._life / "data" / "owner-log.jsonl"

    def _log_deletion(self, folder: Path, checkpoint_id: str) -> None:
        """With all that is known of it, also the disk snapshot of a machine that stays behind."""
        said = {"checkpoint": checkpoint_id}
        try:
            saved = self._receipt(folder)
            said.update(name=saved.name, made=saved.made_ts)
        except Exception:
            said["name"] = None
        said["bytes"] = self._about(folder).get("bytes")
        try:
            said["snapshot"] = self._snapshot_name(folder)
        except _UNREAD:
            said["snapshot"] = "not known: the checkpoint's own record cannot be read"
        _identity(self._owner_log, optional=True)
        owner_log(self._owner_log, "checkpoint_deleted", **said)

    def _set_aside(self, folder: Path, identity: tuple, saved: SavedCheckpoint) -> Path:
        aside = self._root / (_ASIDE + folder.name)
        try:
            folder.rename(aside)
        except PermissionError:
            raise CheckpointConflict("Files of this checkpoint are in use. It is kept.") from None
        try:
            if _identity(aside, directory=True) != identity:
                raise CheckpointUnavailable("The checkpoint folder changed.")
            self._log_deletion(aside, saved.checkpoint_id)
        except Exception:
            aside.rename(folder)
            raise
        return aside

    def plan(self) -> Plan:
        try:
            return Plan(**(_small_json(self._root / _PLAN) or {}))
        except (CheckpointError, OSError, RuntimeError, TypeError, ValueError):
            return Plan()

    def set_plan(self, every_days: int, keep: int, revision: int) -> Plan:

        limit = keep or (KEEP_FIRST if every_days else 0)
        wanted = Plan(every_days, limit, revision, clears=True)
        with self._changing():
            if self.plan().revision != revision:
                raise CheckpointConflict("The schedule was changed in another window.")
            made = replace(wanted, revision=revision + 1)
            self._backend._write_json(self._root / _PLAN, asdict(made))
            return made

    def over(self, limit: int) -> list[SavedCheckpoint]:
        """Automatic checkpoints beyond the number to keep, the oldest first, at most `limit`.
        They are only named here."""
        keep = self.plan().keep
        if not keep:
            return []
        with _private():
            folders = self._entries().values()
            automatic = [f for f in folders if self._label(f).get("automatic")]
            return [self._receipt(f) for f in reversed(automatic[keep:])][:limit]

    def due(self, now: float, *, at_work: bool = False) -> bool:
        """Whether the schedule asks for a save: something new, and the run at work (it is then
        saved while it holds still) or left alone."""
        every = self.plan().every_days
        if not every:
            return False
        with _private():
            newest = next(iter(self._entries().values()), None)
        changed = 0.0
        for name in ("life.db", "life.db-wal"):
            try:
                info = (self._life / "data" / name).stat()
            except FileNotFoundError:
                continue
            if info.st_size:
                changed = max(changed, info.st_mtime)
        made = int(newest.name[:20]) / 1_000_000 if newest else 0.0
        alone = at_work or now - changed >= QUIET_SECONDS
        return changed > made and now - made >= every * 86400 and alone

    def save_due(self, now: float, running=None) -> SavedCheckpoint | None:
        """One automatic save if it is due. Nothing is stopped for it: of a run at work it is made
        by `running(name)`."""
        at_work = running is not None and self.status() == "active"
        if not self.due(now, at_work=at_work) or not (at_work or self.status() == "ready"):
            return None
        with _private():
            newest = next(iter(self._entries().values()), None)
            last = self._about(newest).get("bytes", 0) if newest else 0
            if shutil.disk_usage(self._root).free < ROOM + 2 * last:
                raise CheckpointUnavailable("Not enough free space for an automatic checkpoint.")
        day = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
        name = f"Automatic {day}"
        return running(name) if at_work else self.save(name, automatic=True)

    def clear_over(self, needed) -> None:
        """Delete the automatic checkpoints beyond the number to keep. One that the owner has given
        a name is not automatic any more, and one that another run needs stays."""
        if not self.plan().clears:
            return
        for row in self.over(PAGE_LIMIT):
            size = self._about(self._chosen(row.checkpoint_id)).get("bytes")
            with suppress(CheckpointNeeded, RemovalUnfinished):
                self.remove(row.checkpoint_id, row.name, size, needed=needed)

    def _about(self, folder: Path) -> dict:
        """What the manifest counted at capture, read once for each checkpoint and never the
        files themselves. Empty when it cannot be told."""
        if folder.name not in self._contents:
            try:
                self._contents[folder.name] = self._counted(folder / "checkpoint")
            except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
                return {}
        return self._contents[folder.name]

    def _manifest(self, checkpoint: Path) -> tuple[dict, int]:
        path = self._backend._child(checkpoint, self._backend.MANIFEST)
        with path.open("rb") as source:
            raw = source.read(_MANIFEST_BYTES + 1)
        if len(raw) > _MANIFEST_BYTES:
            raise ValueError("Oversized manifest.")
        return json.loads(raw.decode("utf-8")), len(raw)

    def _counted(self, checkpoint: Path) -> dict:
        made, own = self._manifest(checkpoint)
        state = made.get("inference_state") or {}
        about = {
            "bytes": made["bytes"] + state.get("bytes", 0) + own,
            "files": len(made["files"]),
            "items": made["archive"]["items"],
            "contexts": made["archive"]["contexts"],
            "notes": made["notes"]["versions"],
            "pictures": made["pictures"]["files"],
        }
        if any(type(n) is not int or n < 0 for n in about.values()):
            raise ValueError("Invalid manifest counts.")

        about["disk_held"] = made["disk"].get("held")
        return about

    def next_size(self) -> dict:
        """What one more checkpoint would take on this PC now, and what is free there."""
        with _private():
            now = time.monotonic()
            if self._next is None or now - self._next[0] > _SIZE_STANDS:
                self._next = (now, self._backend.size_now(self._life))
            return {"bytes": self._next[1], "free": shutil.disk_usage(self._root).free}

    def enough_room(self) -> None:
        """Before a save, and of a run at work before it holds still. Refuses in words to show."""
        self._next = None
        size = self.next_size()
        if size["free"] < size["bytes"] + _ALWAYS_FREE:
            raise CheckpointUnavailable(
                f"There is not enough room on this PC: the checkpoint takes "
                f"{_gb(size['bytes'])}, {_gb(size['free'])} are free, and "
                f"{_gb(_ALWAYS_FREE)} stay free. Nothing was saved."
            )

    def total(self) -> dict:
        """How many there are and what they take by their own records."""
        with _private():
            folders = list(self._entries().values())
        sizes = [self._about(folder).get("bytes") for folder in folders[:_TOTAL_OF]]
        return {
            "count": len(folders),
            "bytes": sum(n for n in sizes if n is not None),
            "partial": len(folders) > _TOTAL_OF or None in sizes,
        }

    def list_checkpoints(
        self, *, before: str | None = None, limit: int = 25
    ) -> list[SavedCheckpoint]:
        if type(limit) is not int or not 1 <= limit <= PAGE_LIMIT:
            raise CheckpointError("Invalid checkpoint page size.")
        if before is not None and (type(before) is not str or not _KEY.fullmatch(before)):
            raise CheckpointError("Invalid checkpoint cursor.")
        with _private():
            if not self.is_bound_to(self._life):
                raise CheckpointConflict("The selected run or checkpoint folder has changed.")
            entries = self._entries()
            if before is not None and before not in entries:
                raise CheckpointConflict("The selected checkpoint is unavailable.")
            start = list(entries).index(before) + 1 if before else 0
            return [self._receipt(path) for path in list(entries.values())[start : start + limit]]

    def save(self, name: str, *, automatic: bool = False) -> SavedCheckpoint:
        """The trusted snapshot provider must reserve the stopped machine until publication."""
        _name(name)
        with _private():
            self._source()
            _identity(self._lock, optional=True)
            published = None
            try:
                with LifeLock(self._lock, wait=0):
                    self._source()
                    self._room_for_one()
                    self.enough_room()
                    settings = self._baseline()
                    seen = self._backend._marks(settings)
                    reserve = self._snapshot(self._life) if self._world == "vm" else nullcontext()
                    with self._stage(name, automatic) as stage, reserve as proof:
                        try:
                            published = self._save_reserved(
                                stage, name, proof, lambda: self._check_cut(settings, seen)
                            )
                        except BaseException:
                            self._undo_snapshot(proof)
                            raise
            except Exception:
                if published is not None:
                    raise PublishedCheckpointError(published) from None
                raise
            if published is None:
                raise CheckpointUnavailable("Checkpoint publication was not confirmed.")
            return published

    def _room_for_one(self) -> None:
        entries = self._entries()
        if entries:
            self._receipt(next(iter(entries.values())))
        if len(entries) >= _MAX_ENTRIES - 1:
            raise CheckpointUnavailable("Checkpoint directory limit reached.")

    @contextmanager
    def _stage(self, name: str, automatic: bool):
        with tempfile.TemporaryDirectory(dir=self._root, prefix=".capture-") as tmp:
            stage = Path(tmp) / "save"
            stage.mkdir()
            if automatic:
                self._backend._write_json(stage / _LABEL, {"name": name, "automatic": True})
            yield stage

    def save_running(self, name: str, *, still, snapshot=None, automatic=False) -> SavedCheckpoint:
        """Of a run at work whose loop holds still now (save_hold.Stillness), and is let go as soon
        as everything is copied. `snapshot(name)`: the machine makes one of its own disk."""
        _name(name)
        with _private():
            if not self.is_bound_to(self._life) or checkpoint_load.pending(self._life):
                raise CheckpointConflict("The selected run or checkpoint folder has changed.")
            with LifeLock(self._lock, wait=0):
                self._room_for_one()
                proof, whole = None, None
                if self._world == "vm":
                    proof, whole = self._running_snapshot(snapshot, still)
                try:
                    with self._stage(name, automatic) as stage:
                        return self._save_reserved(
                            stage, name, proof, self._still_bound, still, whole
                        )
                except BaseException:
                    if proof is not None:
                        self._remember_loose(proof.name)
                    if still.lost():
                        raise CheckpointUnavailable(_NOT_STILL) from None
                    raise

    def _still_bound(self) -> None:
        if not self.is_bound_to(self._life):
            raise CheckpointConflict("The selected run or checkpoint folder has changed.")

    def _running_snapshot(self, snapshot, still) -> tuple[VerifiedSnapshot, bool]:
        """And whether the computer wrote nothing while it was made."""
        machine = self._disk
        if machine is None or snapshot is None or not machine.is_its_own():
            raise CheckpointUnavailable("The computer of this run could not be found.")

        def there(_life, name):
            return name in (machine.snapshots() or ())

        proof = VerifiedSnapshot("checkpoint-" + secrets.token_hex(16), machine.scripts, there)
        try:
            snapshot(proof.name)
            whole = still.disk_copied()
            if not there(None, proof.name):
                raise CheckpointUnavailable(
                    "The computer's disk could not be saved, so nothing was."
                )
        except BaseException as error:
            self._remember_loose(proof.name)
            if isinstance(error, save_hold.NotHeld):
                raise CheckpointUnavailable(str(error)) from None
            raise
        return proof, whole



    def _loose(self) -> list[str]:
        try:
            names = _small_json(self._root / _LOOSE) or []
            return [one for one in names if _OWN_SNAPSHOT.fullmatch(one)]
        except (OSError, RuntimeError, TypeError, ValueError):
            return []

    def _remember_loose(self, name: str) -> None:
        with suppress(OSError):
            self._backend._write_json(self._root / _LOOSE, [*self._loose()[-20:], name])

    def _undo_snapshot(self, proof) -> None:
        """No checkpoint came of it. If even that is not known, it stays (`leftovers`)."""
        with suppress(Exception):
            if proof.drop is not None and proof.name not in self._named_snapshots():
                proof.drop()

    def _baseline(self) -> Settings:


        for rel in ("data/life.db-wal", "data/mailbox/in", "data/mailbox/out"):
            self._backend._child(self._life, rel)
        return Settings(data_dir=self._life / "data", world_dir=self._life / "world")

    def _save_reserved(
        self, stage, name, proof, check_cut, still=None, whole=None
    ) -> SavedCheckpoint:
        if self._world == "vm":
            if type(proof) is not VerifiedSnapshot:
                raise CheckpointUnavailable("A verified stopped disk snapshot is required.")
            proof.check(self._life)
            check_cut()
        result = self._capture(stage, name, proof, still, whole)
        manifest = stage / "checkpoint" / self._backend.MANIFEST
        receipt = {
            "destination": self._destination,
            **asdict(result),
            "manifest_sha256": self._backend._sha(manifest),
        }
        self._backend._write_json(stage / "receipt.json", receipt)
        if proof is not None:
            proof.check(self._life)
        check_cut()
        checkpoint_load.settle(stage)
        prefix = int(result.made_ts * 1_000_000)
        _publish(stage, self._root / f"{prefix:020d}-{result.checkpoint_id}")
        return result

    def _check_cut(self, settings: Settings, seen: dict) -> None:
        self._source()
        if self._backend.life_changed(self._life, settings, seen):
            raise CheckpointConflict("The run changed during checkpoint verification.")

    def of_application(self, profiles: Callable[[], list[dict]]) -> None:
        """A run of the installed application names a model of this PC's list, with its files. From
        a saved point it goes on with that model as it is set up now. `profiles`: the settings of
        each model in the list."""
        self._profiles = profiles

    def settings_go_through(self, saving: Callable) -> None:
        """`saving(raw)`: the host's list of runs follows a change of the run's settings file made
        inside this block."""
        self._saving = saving



    def load(self, checkpoint_id: str, name: str, *, say=_quiet, called_off=_quiet) -> Loaded:
        """The run goes back to this checkpoint, whole, or stays as it is. `say(words, done, of)`:
        what is being done. `called_off()` raises CalledOff when the owner wants to stop it."""
        with _private():
            self._source()
            say("Checking the checkpoint")
            chosen = self._loadable(checkpoint_id, name)
            say("Saving the run as it is now")
            before = self._save_the_present(chosen)
            self._went_back = False
            settings = self._baseline()
            seen = self._backend._marks(settings)
            try:
                called_off()
                with LifeLock(self._lock, wait=0):
                    self._clear_unused()
                    stage = Path(tempfile.mkdtemp(prefix=checkpoint_load.STAGE, dir=self._root))
                    try:
                        self._go_back(chosen, before, stage, settings, seen, say, called_off)
                    finally:
                        if not checkpoint_load.pending(self._life):
                            self._clear_unused()
            except Exception:
                if not (self._went_back or checkpoint_load.pending(self._life)):
                    self._not_loaded(before)
                raise
            return Loaded(chosen, before)

    def _save_the_present(self, chosen: SavedCheckpoint) -> SavedCheckpoint:
        try:
            return self.save(f"Before loading {chosen.name}"[:NAME_LIMIT].strip())
        except PublishedCheckpointError as error:
            return error.checkpoint
        except CheckpointError as error:
            raise CheckpointUnavailable(
                f"The run as it is now could not be saved first. {error} Nothing was changed. If "
                "it has a computer, see that no computer of a run is on, then try again."
            ) from None

    def _not_loaded(self, before: SavedCheckpoint) -> None:
        """Nothing was changed, so the checkpoint made for the way back is of no use."""
        with suppress(CheckpointError):
            size = self._about(self._chosen(before.checkpoint_id)).get("bytes")
            self.remove(before.checkpoint_id, before.name, size, needed=lambda _key: False)

    def _loadable(self, checkpoint_id: str, name: str) -> SavedCheckpoint:
        """The checkpoint, when both its halves are there and of this run. Quick: the files
        themselves are checked when they are laid ready."""
        folder = self._chosen(checkpoint_id)
        try:
            saved = self._receipt(folder, verify=True)
            snapshot = self._snapshot_name(folder)
        except CheckpointIncompatible:
            raise CheckpointIncompatible(
                "This checkpoint was made by an earlier version that did not record what is needed "
                "to check it. Nothing was changed."
            ) from None
        except _UNREAD:
            raise CheckpointUnavailable(
                "This checkpoint is damaged: its own record cannot be read or was changed. "
                "Nothing was changed."
            ) from None
        if saved.name != name:
            raise CheckpointConflict("This checkpoint was renamed in another window.")
        if saved.world != self._world or (snapshot is None) != (self._world != "vm"):
            raise CheckpointIncompatible(
                "This checkpoint does not fit this run. Nothing was changed."
            )
        if self._world == "vm":
            self._other_half(snapshot)
        return saved

    def _other_half(self, snapshot: str) -> None:
        if self._disk is None:
            raise CheckpointUnavailable(
                "The computer of this run is not set up here as it should be, so the checkpoint "
                "cannot be loaded. Nothing was changed."
            )
        there = self._disk.snapshots()
        if there is None:
            raise CheckpointUnavailable(
                "The disk of the run's computer could not be read. Nothing was changed."
            )
        if snapshot not in there:
            raise CheckpointIncompatible(
                "Half of this checkpoint is missing: the disk of the run's computer does not have "
                "its copy any more. Nothing was changed."
            )

    def _go_back(self, chosen, before, stage, settings, seen, say, called_off) -> None:
        source = self._chosen(chosen.checkpoint_id) / "checkpoint"
        say("Laying the files of that moment ready")
        made = self._lay_ready(source, chosen, stage)
        called_off()
        with self._beside(made["disk"]["snapshot"], say, called_off) as take_disk:
            if self._receipt(source.parent, verify=True) != chosen:
                raise CheckpointConflict("The selected checkpoint has changed.")
            self._check_cut(settings, seen)
            called_off()
            say("Taking the run back")

            with LifeLock(self._life / "data" / "harness.lock", wait=0):
                mark = {
                    "format": 1,
                    "checkpoint_id": chosen.checkpoint_id,
                    "before_id": before.checkpoint_id,
                    "stage": str(stage),
                    "disk": made["disk"]["snapshot"],
                    "archive": made["archive"],
                    "files": checkpoint_load.named(made["files"]),
                }
                checkpoint_load.write_mark(self._life, mark)
                self._finish(take_disk)

    def _lay_ready(self, source: Path, chosen: SavedCheckpoint, stage: Path) -> dict:
        cp, run = self._backend, stage / "run"
        try:
            made = cp.read_manifest(source)
            whole = (
                made["life_folder"] == str(self._life)
                and made["world"] == chosen.world
                and made["made_ts"] == chosen.made_ts
                and made["archive"]["highest_item"] == chosen.highest_item
                and cp.check(source, scratch=stage)[0] is True
                and not cp.put_back(source, run, made)
            )
        except (cp.CheckpointError, *_UNREAD):
            whole = False
        if not whole:
            raise CheckpointUnavailable(
                "This checkpoint is damaged or incomplete, or there is no room for its files. "
                "Nothing was changed."
            )
        own_id = run_disks.RUN_ID
        if self._world == "vm" and run_disks.id_of(run) != run_disks.id_of(self._life):
            raise CheckpointIncompatible(f"{own_id} differs: this is another run's checkpoint.")
        if life_settings(run, for_start=True).world != self._world:
            raise CheckpointIncompatible("This checkpoint does not fit this run.")
        if startguard.build_refusal(run):
            raise CheckpointIncompatible(
                "This checkpoint was made by a newer version of the program. Nothing was changed."
            )
        if checkpoint_load.misfit(self._life, run, cp.DATABASES):
            raise CheckpointIncompatible("This checkpoint does not fit the run's archive.")
        checkpoint_load.settle(stage)
        return made

    def _beside(self, snapshot: str | None, say, called_off):
        if snapshot is None:
            return nullcontext(lambda: True)
        return self._disk.beside(self._life, snapshot, say, called_off)

    @staticmethod
    def _stays(rel: str) -> bool:
        return rel not in _GOES_BACK and bool(rel in _LEFT_BEHIND or _LEFT_NAMES.fullmatch(rel))

    def _finish(self, take_disk) -> dict:
        loading = checkpoint_load.Loading(self._life, self._backend, self._stays, self._saving)
        try:
            mark = loading.finish(take_disk)
            said = {"checkpoint": mark["checkpoint_id"], "before": mark["before_id"]}
            owner_log(self._owner_log, "checkpoint_loaded", **said)
            loading.done(mark)
            self._went_back = True
        except (checkpoint_load.LoadUnfinished, *_UNREAD) as error:
            why = f" {error}" if isinstance(error, checkpoint_load.LoadUnfinished) else ""
            raise LoadNotFinished(
                "The checkpoint is being loaded, but that could not be finished yet." + why
            ) from None
        return mark

    def finish_loading(self) -> bool:
        """Whether a load that was broken off after its turning point was finished now. Before that
        point nothing had changed, and only what was laid ready is cleared away."""
        with _private():
            _identity(self._lock, optional=True)
            with LifeLock(self._lock, wait=0):
                if not checkpoint_load.pending(self._life):
                    self._clear_unused()
                    return False
                with LifeLock(self._life / "data" / "harness.lock", wait=0):
                    here = self._disk
                    self._finish(here.take_beside if here else lambda: self._world != "vm")
                return True

    def _clear_unused(self) -> None:
        for left in self._root.glob(checkpoint_load.STAGE + "*"):
            shutil.rmtree(left, ignore_errors=True)
        if self._disk:
            self._disk.clear_beside()

    def enable_siblings(self, directory: Path) -> None:
        """Only after host registry verification, before serving any requests."""
        if (
            self._branches is not None
            or self._world != "none"
            or not re.fullmatch("branch-[0-9a-f]{32}", self._life.name)
            or self._life.parent != directory
            or self._root.is_relative_to(directory)
        ):
            raise CheckpointUnavailable("Invalid branch parent.")
        self._branch_root = _storage(directory)
        self._branches = directory

    def branch_available(self) -> bool:
        """Host capability only. Run status and individual checkpoint eligibility are separate."""
        try:
            return (
                self._branches is not None
                and self._world == "none"
                and _storage(self._branches) == self._branch_root
            )
        except (OSError, RuntimeError, ValueError, CheckpointError):
            return False

    def _branch_source(self) -> None:
        if not self.branch_available():
            raise CheckpointIncompatible("Branching is unavailable for this run.")
        self._source()

    def branch(self, checkpoint_id: str, *, authorize=None) -> str:
        """Publish a stopped, cold branch. No launcher or engine is assigned."""
        if type(checkpoint_id) is not str or not _KEY.fullmatch(checkpoint_id):
            raise CheckpointError("Invalid checkpoint identifier.")
        with _private():
            self._branch_source()
            _identity(self._lock, optional=True)
            key = secrets.token_hex(16)
            published = False
            try:
                with (
                    LifeLock(self._lock, wait=0),
                    tempfile.TemporaryDirectory(dir=self._branches, prefix=".branch-") as tmp,
                ):
                    folder = self._entries().get(checkpoint_id)
                    if folder is None:
                        raise CheckpointConflict("The selected checkpoint is unavailable.")
                    saved = self._receipt(folder, verify=True)
                    stage = Path(tmp) / f"branch-{key}"
                    self._restore_branch(folder / "checkpoint", saved, stage)
                    self._branch_source()
                    if self._receipt(folder, verify=True) != saved:
                        raise CheckpointConflict("The selected checkpoint has changed.")
                    if authorize is not None and authorize() is not True:
                        raise CheckpointConflict("The checkpoint selection changed.")
                    _publish(stage, self._branches / stage.name)
                    published = True
            except Exception:
                if published:
                    raise PublishedBranchError(key) from None
                raise
            return key

    def _restore_branch(self, source: Path, saved: SavedCheckpoint, stage: Path) -> None:
        cp = self._backend
        made = cp.read_manifest(source)
        if (
            made["life_folder"] != str(self._life)
            or saved.world != "none"
            or made["world"] != saved.world
            or made["disk"]["snapshot"] is not None
            or made["made_ts"] != saved.made_ts
            or made["archive"]["highest_item"] != saved.highest_item
            or made["inference_state"]["status"] != saved.inference_state
            or cp._sha(source / LIFE_FILE) != made["life_toml_sha256"]
        ):
            raise CheckpointUnavailable("Checkpoint identity mismatch.")
        profile = _settings_file(source / LIFE_FILE, direct=True)
        text, here = None, ()
        if self._profiles is None:
            portable = _branch_files(profile, made, source)
        else:
            text, *here = self._as_set_up_here(source)
            portable = _branch_files(*_without_start(profile, made), source)
        stage.mkdir()
        if cp.check(source, scratch=stage.parent)[0] is not True or cp.put_back(
            source, stage, portable
        ):
            raise CheckpointUnavailable("Checkpoint verification failed.")
        if here:
            (stage / LIFE_FILE).write_bytes(text.encode())
            with _said_here():
                backup_return.start_as_here(stage, *here)
        settings = life_settings(stage, for_start=True)
        defaults = Settings(data_dir=settings.data_dir, world_dir=settings.world_dir)
        if (
            not settings.lock_settings
            or settings.world != "none"
            or not (
                here
                or settings.server_args == defaults.server_args
                and ("lora_file" in profile or settings.lora_file == defaults.lora_file)
                and getattr(settings, "strata_config", None) is None
            )
            or startguard.build_refusal(stage)
        ):
            raise CheckpointIncompatible("The locked run cannot continue on this build.")
        settings.make_dirs()

    def _as_set_up_here(self, source: Path) -> tuple[str, dict, set[str]]:
        with _said_here():
            text = (source / LIFE_FILE).read_bytes().decode()
            return returned_settings.taken(text, self._profiles())

    def _capture(self, stage: Path, name: str, proof, still, whole) -> SavedCheckpoint:
        cp = self._backend
        life = self._life
        captured = cp.take(
            life,
            stage,
            disk="named" if proof else "none",
            vm=proof.scripts if proof else stage,
            snapshot_name=proof.name if proof else None,
            run=_no_command,
            with_model_state=True,
            **({"still": still.stands, "copied": still.release} if still else {}),
            disk_held=whole,
        )
        if captured.parent != stage or not _identity(captured, directory=True):
            raise CheckpointUnavailable("Unexpected checkpoint storage.")
        target = stage / "checkpoint"
        captured.rename(target)
        made = cp.read_manifest(target)
        if (
            made["life_folder"] != str(life)
            or made["world"] != self._world
            or made["life_toml_sha256"] != self._profile
            or made["disk"]["snapshot"] != (proof.name if proof else None)
            or made["disk"].get("vm") != (str(proof.scripts) if proof else None)
            or cp.check(target, scratch=stage)[0] is not True

            or life_settings(target, for_start=True).world != self._world
        ):
            raise CheckpointUnavailable("Checkpoint verification failed.")
        return SavedCheckpoint(
            secrets.token_hex(16),
            name,
            made["made_ts"],
            made["archive"]["highest_item"],
            made["world"],
            made["inference_state"]["status"],
        )
