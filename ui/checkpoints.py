"""Private, named checkpoint requests for one explicitly bound owner window."""

import contextlib
import re
import secrets
import threading
import time
from dataclasses import asdict
from functools import partial
from pathlib import Path

from harness import checkpoint_load, save_hold
from harness.life_folder import harness_running
from harness.machine_checkpoint import MachineCheckpoint
from harness.owner_checkpoints import (
    CalledOff,
    CheckpointConflict,
    CheckpointError,
    CheckpointUnavailable,
    OwnerCheckpoints,
    PublishedBranchError,
    PublishedCheckpointError,
    RemovalUnfinished,
    SavedCheckpoint,
    _name,
)

from . import application
from .life import Life, WindowError

ROUTE = "/api/checkpoints"
BRANCH_ROUTE = ROUTE + "/branch"
RESTORE_ROUTE = ROUTE + "/restore"
RENAME_ROUTE = ROUTE + "/rename"
DELETE_ROUTE = ROUTE + "/delete"
SCHEDULE_ROUTE = ROUTE + "/schedule"
LOAD_ROUTE = ROUTE + "/load"
CANCEL_ROUTE = ROUTE + "/cancel"
LEFTOVERS_ROUTE = ROUTE + "/leftovers"
CHANGES = (
    RENAME_ROUTE,
    DELETE_ROUTE,
    SCHEDULE_ROUTE,
    LOAD_ROUTE,
    CANCEL_ROUTE,
    LEFTOVERS_ROUTE,
)
BODY_LIMIT = 8192
PAGE_SIZE = 25
LOOK_SECONDS = 600
_LOOKS = 4
RETRY_SECONDS = 6 * 3600

NOT_HELD = "Files that its computer was writing at that moment may be incomplete in it."
_BACK = "The run goes back to this checkpoint. As it is now it is saved first."
_ANEW = " Its computer starts anew: its files are as they were, programs that were open are not."


class Work:
    """The one long thing under way with this run's checkpoints, in a thread of its own. To the
    window it is a command of its own (Transition.track): no switch to another run meanwhile."""

    def __init__(self, track=None):
        self._track = track
        self._turn = threading.Lock()
        self._thread = None
        self._called_off = threading.Event()
        self._now = None
        self.result = None

    def poll(self):
        return None if self._thread is not None and self._thread.is_alive() else 0

    def begin(self, what: str, words: str, do) -> dict:
        """`do(work)` gives what `result` says beside `what` and `ts`."""
        with self._turn:
            if self.poll() is None:
                raise CheckpointConflict("A checkpoint is being saved or loaded.")
            self._called_off.clear()
            self.result = None
            self._now = {"what": what, "since": time.time(), "can_cancel": False}
            self.say(words)
            self._thread = threading.Thread(target=self._run, args=(what, do), name="checkpoint")
            self._thread.start()
        if self._track:
            self._track(self)
        return self.now()

    def _run(self, what: str, do) -> None:
        try:
            said = {"ok": True, **do(self)}
        except (CheckpointError, WindowError) as error:
            said = {"ok": False, "words": str(error)}
        except Exception:
            said = {"ok": False, "words": "This could not be confirmed. Look at the run first."}
        none = {"checkpoint_id": None, "before_id": None}
        self.result = {**none, **said, "what": what, "ts": time.time()}

    def say(self, words: str, done: int | None = None, of: int | None = None) -> None:
        self._now = {**self._now, "step": words, "done": done, "of": of}

    def can_cancel(self, can: bool) -> None:
        self._now = {**self._now, "can_cancel": can}

    def now(self) -> dict | None:
        return self._now if self.poll() is None else None

    def cancel(self) -> bool:
        now = self.now()
        if not now or not now["can_cancel"]:
            return False
        self._called_off.set()
        return True

    def called_off(self) -> None:
        if self._called_off.is_set():
            raise CalledOff("It was called off. Nothing was changed.")

    def close(self) -> None:
        """What can still be called off is; the rest is finished first."""
        self._called_off.set()
        if self._thread is not None:
            self._thread.join()


class Schedule:
    """Saves by the owner's schedule while this viewer is open, and finishes deletions that had to
    wait. There is no thread without either. `running(name)`: an automatic save of a run at work."""

    def __init__(self, service: OwnerCheckpoints, needed, running):
        self._service = service
        self._needed = needed
        self._running = running
        self._serving = None
        self._closing = threading.Event()
        self._thread = None
        self._not_before = 0.0
        self.last = None

    def serve(self, serving) -> None:
        """`serving()`: whether the window is open and its run is still the one shown."""
        self._serving = serving
        self.start()

    def start(self) -> None:
        wanted = self._service.plan().every_days or self._waiting()
        if self._serving and self._thread is None and wanted:
            self._thread = threading.Thread(target=self._run, name="checkpoints", daemon=True)
            self._thread.start()

    def _waiting(self) -> bool:
        with contextlib.suppress(CheckpointError):
            return self._service.waits()
        return False

    def _run(self) -> None:
        while not self._closing.wait(LOOK_SECONDS):
            self.look(time.time())

    def look(self, now: float) -> None:
        if now < self._not_before or not self._serving or self._serving() is not True:
            return
        with contextlib.suppress(Exception):
            if self._waiting() and self._service.status() in ("ready", "active"):
                self._service.finish_removals()
        try:
            saved = self._service.save_due(now, self._running) is not None
            self._service.clear_over(self._needed)
        except CheckpointConflict:
            return
        except Exception:
            self._not_before = now + RETRY_SECONDS
            self.last = {"ts": now, "saved": False}
        else:
            if saved:
                self.last = {"ts": now, "saved": True}

    @property
    def closing(self) -> bool:
        return self._closing.is_set()

    def close(self) -> None:
        """A save under way is finished first, like the last answers of a closing viewer."""
        self._closing.set()
        if self._thread is not None:
            self._thread.join()


class CheckpointView:
    """Rebinding the window, even to the same run, invalidates old submissions."""

    def __init__(
        self,
        life: Life,
        directory: Path,
        backend,
        branch_directory: Path | None,
        *,
        snapshot: MachineCheckpoint | None,
    ):
        folder, world = life.folder, life.s.world
        if world == "vm":


            missing = snapshot is None and application.of(life) is not None
            if branch_directory is not None or not (
                missing
                or type(snapshot) is MachineCheckpoint
                and snapshot.is_bound_to(folder) is True
            ):
                raise CheckpointUnavailable("A matching machine registration is required.")
        elif world not in ("none", "sandbox") or snapshot is not None:
            raise CheckpointUnavailable("Unsupported checkpoint configuration.")
        self.folder = folder
        self.branch_directory = branch_directory
        self._service = OwnerCheckpoints(
            folder, directory, backend=backend, branch_directory=branch_directory, snapshot=snapshot
        )
        if self._service.world != world:
            raise CheckpointUnavailable("The run profile changed.")
        self.world = world
        self._run_id = secrets.token_hex(16)
        self._life = life
        self._needed = None
        if life.screen:
            self._service.deletes_while_on(life.screen.drop_snapshot)
        self.schedule = Schedule(
            self._service, self._is_needed, partial(self._save_running, automatic=True)
        )
        self.work = Work(life._track_command)

    def of_application(self, profiles) -> None:
        self._service.of_application(profiles)

    def deletes_with(self, needed) -> None:
        """`needed(id)`: whether another run needs that checkpoint, for deletions by itself."""
        self._needed = needed

    def _is_needed(self, checkpoint_id: str) -> bool:
        return self._needed(checkpoint_id) if self._needed else True

    def finish_loading(self, saving) -> None:
        """Before the page of this run is shown: a load that was broken off is finished. What
        cannot be finished now is tried again by `page`; until then the run does not start."""
        self._service.settings_go_through(saving)
        self._try_to_finish()

    def _try_to_finish(self) -> str:
        """Why the run is still between two states, or nothing."""
        try:
            if self._service.finish_loading():
                self._life.went_back()
        except CheckpointError as error:
            if checkpoint_load.pending(self.folder):
                return str(error)
        return ""

    def close(self) -> None:
        self.work.close()
        self.schedule.close()

    def settings_saved(self, raw: bytes) -> None:
        self._service.settings_saved(raw)

    def enable_siblings(self, directory: Path) -> None:
        self._service.enable_siblings(directory)
        self.branch_directory = directory

    def page(self, query: dict[str, list[str]]) -> dict:
        if query and (query.keys() != {"before"} or len(query["before"]) != 1):
            raise CheckpointError("Invalid checkpoint page.")
        for _ in range(_LOOKS - 1):
            with contextlib.suppress(CheckpointUnavailable, CheckpointConflict):
                return self._page(query)
            time.sleep(0.1)
        return self._page(query)

    def _page(self, query: dict[str, list[str]]) -> dict:

        work, result = self.work.now(), self.work.result
        rows = self._service.list_checkpoints(
            before=query["before"][0] if query else None, limit=PAGE_SIZE + 1
        )
        stuck = ""
        if checkpoint_load.pending(self.folder) and self.work.poll() is not None:
            stuck = self._try_to_finish()
        status = self._service.status()
        page = {
            "checkpoints": [asdict(row) for row in rows[:PAGE_SIZE]],
            "next_before": rows[PAGE_SIZE - 1].checkpoint_id if len(rows) > PAGE_SIZE else None,
            "run_id": self._run_id,
            "status": status,
            "save_available": not work
            and (status == "ready" or status == "active" and self._at_work()),
        }
        if self.branch_directory is not None:
            page["branch_enabled"] = True
            page["branch_available"] = status == "ready" and self._service.branch_available()
        sizes = self._service.disk_sizes()
        page["details"] = {
            (key := row["checkpoint_id"]): {
                **(about := self._service.about(key)),
                "note": NOT_HELD if about.get("disk_held") is False else "",
                "disk": self._service.disk_half(key, sizes),
            }
            for row in page["checkpoints"]
        }
        page["disk_total_bytes"] = sizes and sizes["total"]
        page["load_refused"] = stuck or self._load_refused(status, work)
        page["load_available"] = not page["load_refused"]
        page["load_says"] = _BACK + (_ANEW if self.world == "vm" else "")
        page["work"], page["result"] = work, result
        if not query:
            with contextlib.suppress(CheckpointError):
                page["next"] = self._service.next_size()
            page["leftovers"] = self._service.leftovers(sizes)
            page["unfinished"] = self._service.unfinished()[:PAGE_SIZE]
            page["schedule"] = self._schedule()
        return page

    def _load_refused(self, status: str, work: dict | None) -> str:
        if work:
            return "A checkpoint is being saved or loaded."
        if status == "active":
            return "To load a checkpoint, stop the run first."
        if status == "busy":
            return "A checkpoint is being saved or changed. Try again after it."
        if status != "ready":
            return (
                "The run and its computer have to be stopped first, or its computer is not set up "
                "here as it should be."
                if self.world == "vm"
                else "This run has nothing saved yet, or its files could not be checked."
            )
        return ""

    def _schedule(self) -> dict:
        over = self._service.over(PAGE_SIZE)
        return {
            **asdict(self._service.plan()),
            "last": self.schedule.last,
            "over": [
                {
                    "checkpoint_id": row.checkpoint_id,
                    "name": row.name,
                    "bytes": self._service.about(row.checkpoint_id).get("bytes"),
                }
                for row in over
            ],
        }

    def change(self, route: str, body: dict, *, needed) -> dict:
        """`needed(id)`: whether another run needs that checkpoint. Only False lets it go."""
        fields = {
            RENAME_ROUTE: {"checkpoint_id", "name", "new_name"},
            DELETE_ROUTE: {"checkpoint_id", "name", "bytes", "confirm"},
            SCHEDULE_ROUTE: {"every_days", "keep", "revision"},
            LOAD_ROUTE: {"checkpoint_id", "name", "confirm"},
            CANCEL_ROUTE: set(),
            LEFTOVERS_ROUTE: {"snapshots", "confirm"},
        }[route]
        if body.keys() != fields | {"run_id"}:
            raise CheckpointError("Invalid checkpoint fields.")
        if body["run_id"] != self._run_id:
            raise CheckpointConflict("The checkpoint selection changed.")
        if route == RENAME_ROUTE:
            row = self._service.rename(body["checkpoint_id"], body["name"], body["new_name"])
            return asdict(row)
        if route == SCHEDULE_ROUTE:
            self._service.set_plan(body["every_days"], body["keep"], body["revision"])
            self.schedule.start()
            return self._schedule()
        if route == CANCEL_ROUTE:
            return {"cancelled": self.work.cancel()}
        if body["confirm"] is not True:
            raise CheckpointError("Invalid checkpoint fields.")
        if route == LOAD_ROUTE:
            return self._load(body["checkpoint_id"], body["name"])
        if route == LEFTOVERS_ROUTE:
            chosen = body["snapshots"]
            if type(chosen) is not list or not all(type(one) is str for one in chosen):
                raise CheckpointError("Invalid checkpoint fields.")
            self._service.remove_leftovers(chosen)
            return {"deleted": chosen}
        key, said = body["checkpoint_id"], {"unfinished": False}
        try:
            self._service.remove(key, body["name"], body["bytes"], needed=needed)
        except RemovalUnfinished as error:
            said = {"unfinished": True, "words": str(error)}
            self.schedule.start()
        return {"deleted": key, **said}

    def _load(self, checkpoint_id: str, name: str) -> dict:
        def do(work: Work) -> dict:
            work.can_cancel(True)

            def say(words, *how_far):

                work.can_cancel(words != "Taking the run back")
                work.say(words, *how_far)

            loaded = self._service.load(checkpoint_id, name, say=say, called_off=work.called_off)
            self._life.went_back()
            return {
                "words": f"The run is as it was at “{loaded.checkpoint.name}”.",
                "checkpoint_id": loaded.checkpoint.checkpoint_id,
                "before_id": loaded.before.checkpoint_id,
            }

        if refused := self._load_refused(self._service.status(), self.work.now()):
            raise CheckpointConflict(refused)
        return {"work": self.work.begin("load", "Checking the checkpoint", do)}



    def _at_work(self) -> bool:
        return harness_running(self._life.s.lock_path)

    def _save_running(self, name: str, *, automatic=False, work: Work | None = None):
        """While its loop holds still between two steps. It goes on by itself right after."""
        life, ended = self._life, None

        def going_on() -> bool:
            if work:
                work.called_off()
            elif self.schedule.closing:
                raise CalledOff("The page is being closed.")
            return self._at_work()

        self._service.enough_room()
        try:
            with save_hold.Stillness(life.s.data_dir) as still:
                if still.wait(going_on):
                    if work:
                        work.can_cancel(False)
                        work.say("Saving the checkpoint")
                    ended = self._service.save_running(
                        name,
                        still=still,
                        snapshot=life.screen.snapshot if life.screen else None,
                        automatic=automatic,
                    )
        except save_hold.NotHeld as error:
            raise CheckpointUnavailable(str(error)) from None
        if ended is None:
            raise CheckpointConflict("The run was stopped meanwhile. Save it again.")
        return ended

    def _save_at_work(self, name: str) -> dict:
        def do(work: Work) -> dict:
            work.can_cancel(True)
            saved = self._save_running(name, work=work)
            torn = self._service.about(saved.checkpoint_id).get("disk_held") is False
            return {
                "words": "The checkpoint is saved." + (f" {NOT_HELD}" if torn else ""),
                "checkpoint_id": saved.checkpoint_id,
            }

        return {"work": self.work.begin("save", "Waiting for the end of the present step", do)}

    def submit(self, body: dict, *, branch: bool, authorize=None) -> dict:
        fields = {"run_id", "checkpoint_id", "confirm"} if branch else {"name", "run_id"}
        if body.keys() != fields or (branch and body["confirm"] is not True):
            raise CheckpointError("Invalid checkpoint fields.")
        if body["run_id"] != self._run_id:
            raise CheckpointConflict("The checkpoint selection changed.")
        if not branch and self._at_work():
            _name(body["name"])
            return self._save_at_work(body["name"])
        if not branch:
            try:
                return asdict(self._service.save(body["name"]))
            except PublishedCheckpointError as error:
                if type(error.checkpoint) is not SavedCheckpoint:
                    raise
                return {
                    **asdict(error.checkpoint),
                    "warning": "The checkpoint was saved, but finalization failed.",
                }
        result = {}
        try:
            if authorize is None:
                key = self._service.branch(body["checkpoint_id"])
            else:
                key = self._service.branch(body["checkpoint_id"], authorize=authorize)
        except PublishedBranchError as error:
            key = error.branch_id
            result["warning"] = "The branch was created, but finalization failed."
        if authorize is not None:

            self._run_id = secrets.token_hex(16)
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
            raise CheckpointUnavailable("Branch creation could not be confirmed.")
        return {"branch_id": key, **result}
