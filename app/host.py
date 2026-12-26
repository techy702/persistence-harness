"""The background host: one for each Windows user, started by the window's program.

    pythonw -B -m app.host --data <data folder>

It has two states. In setup no run exists, and the front serves only setup's own routes. After
that it holds the managed viewer (ui/managed.py) behind the same fixed address. It never starts a
run by itself, and a run never depends on it: runs are started apart from it and are found again by
their own records, so this program can end at any time.

Exit codes: 0 only after an accepted quit; TAKEN when another host has the data folder; AGAIN
when setup asked for a new start; else a fault.
No stop imports this file or waits for it."""

import argparse
import contextlib
import ctypes
import itertools
import json
import os
import re
import sys
import threading
import time
import tomllib
import traceback
from contextlib import closing
from dataclasses import replace
from functools import partial
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from harness import no_run, place, power, startguard, stopfacts
from harness.config import Settings
from harness.control import Control
from harness.life_folder import (
    LifeBusy,
    LifeError,
    LifeLock,
    harness_running,
    life_settings,
)
from harness.run_selection import SelectionError
from scripts import checkpoint
from ui import managed
from ui.application import Application
from ui.life import Life, WindowError
from ui.server import LOOK_HEADER
from vm.private import PrivateError, _close_empty, current_user, private_folder

from . import (
    chatgpt_sign_in,
    claude_code_here,
    cloud_models,
    dictation,
    first_run,
    hardware,
    models,
    notices,
    own,
    remote,
    updates,
)
from .away import STOP, Away
from .devices import ROUTES as DEVICE_ROUTES
from .devices import Devices
from .entry import Entry, Login, session_of
from .front import Front
from .setup import Setup, adding

ROOT = Path(__file__).resolve().parents[1]
PORTS = range(47610, 47620)
TAKEN, REFUSED, AGAIN = 3, 4, 5
SAME_PORT_SECONDS = 5.0
LOOK_SECONDS = 3.0
HOLD_SECONDS = 60.0
QUIT_SECONDS = 265.0
AGAIN_SECONDS = 30.0
LATE_SECONDS = 20.0
ALERT_SECONDS = 3600.0
PAGE_KEYS = "APP_PAGE_KEYS"
ADD_SECONDS = 30.0
SIGN_OUT_SECONDS = 3.5
NOT_OUT = "The address for your other devices could not be taken out of Tailscale. "
FIRST = "first-run"
LOCK = Path("data") / "harness.lock"
NOW, RETRY, OTHER = "/api/app/now", "/api/app/retry", "/api/app/other-run"
RUN, MACHINE, INTERNET = "the run", "the model's machine", "the machine's way to the internet"
START = "a start that is under way"
CONTROL = "It can open and control this application. Settings shows all devices."
HIDDEN = (
    "a Python program (number {} in Windows' Task Manager) that cannot be looked at. It may belong"
    " to another program that runs as administrator: close that one, then try again"
)
REGISTRY = Path("registry") / "run-selection.db"
AWAKE, AWAKE_END = 0x80000001, 0x80000000


def unknown(what: str) -> str:
    return f"not known: {what}"


def works(*facts: tuple[str, stopfacts.Fact]) -> list[str]:
    """What is still there, or is not proven gone."""
    return [
        unknown(name) if fact.value == "unknown" else name
        for name, fact in facts
        if fact.value not in ("stopped", "off", "cut", "none")
    ]


def _settings(folder: Path) -> Settings:
    """A run's settings, to look at it: also when its machine is gone. Where they cannot be
    read, its folder alone says enough."""
    try:
        return life_settings(folder, reach=False)
    except (LifeError, OSError, ValueError):
        return Settings(data_dir=folder / "data", world_dir=folder / "world")


def _not_asked(_vm):
    """Whether the machine is paused makes no difference here, so QEMU is not asked."""
    return None, "not asked"


class Host:
    def __init__(
        self,
        data: Path,
        *,
        ports=PORTS,
        viewer=managed.viewer,
        entry=(remote.ENTRY_PORT, remote._Tool),
        setup=Setup,
    ):
        """entry: the port for other devices, and what makes the runner of Tailscale's program.
        setup(data, begin=, again=): what the front serves while no run exists."""
        self.data = data
        self.ports, self.viewer = ports, viewer
        (self.entry_port, self.tool), self.setup = entry, setup
        self.product = json.loads((ROOT / "app" / "product.json").read_text("utf-8"))
        self.version = self.product["version"]
        new_run = tomllib.loads((ROOT / "app" / "new_run.toml").read_text("utf-8"))
        pause = new_run["draft"]["max_sleep_seconds"] // 60
        settings = new_run["settings"] | hardware.new_machine()
        shown = self.product.get("shown", self.version)
        self.application = Application(shown, settings, pause_minutes=pause)
        self.application.opening = new_run["opening"]
        self.application.new_name = new_run["draft"]["name"]
        self.application.first_text = partial(
            first_run.registered_text, data, self.application.machine
        )
        self.front: Front | None = None
        self.remote: remote.Remote | None = None
        self._shown: Path | None = None
        self.opened = None
        self.trouble = ""
        self._first_name: str | None = None
        self._adding = False


        outside = models.Outside(at_work=self._run_with_card)
        self.models = models.Models(data, self.page, outside)
        plan = self.product.get("chatgpt_plan") is True
        self.claude_code = claude_code_here.ClaudeCodeHere(self.product.get("claude_code") is True)
        by_program = self.claude_code if self.claude_code.offered else None
        cloud_out = cloud_models.Outside(plan=plan, claude_code=by_program)
        self.cloud = cloud_models.CloudModels(data, self.page, self.models, cloud_out)
        self.sign_in = chatgpt_sign_in.SignIn(
            plan, self.product["name"], self.cloud.known, self.models._fresh
        )
        self.dictation = dictation.Dictation(data)
        self.workers: list = [self.models, self.dictation]
        self.application.not_ready = self.models.testing
        self.application.context = self.models.context
        self.application.leaves = cloud_models.leaves
        self._leaving = False
        self._gone_at = time.monotonic()
        self._heard = -HOLD_SECONDS * 2
        self._news = notices.News()
        looks = bool(self.product.get("update_address")) and sys.platform == "win32"
        self.updates = updates.Updates(looks, self._run_at_work, self._look_now_please)
        self.updates.window = lambda: time.monotonic() - self._heard < HOLD_SECONDS * 2
        self._wake = threading.Event()
        self._look_now = threading.Event()
        self._done, self._code = False, 0
        self._quitting = threading.Lock()
        self._changed = threading.Condition()
        self._seq, self._state = 0, {}



    @property
    def storage(self) -> Path:
        return self.data / "storage"

    def set_up(self) -> bool:
        """Not by an empty file: a first opening that failed leaves one, and is made again."""
        with contextlib.suppress(FileNotFoundError):
            return (self.storage / REGISTRY).stat().st_size > 0
        return False

    def begin(self, name: str, approved: str | None = None) -> None:
        """Setup's last step: the run in first-run\\ is ready, and its page takes over. `approved`:
        the sha256 of the settings setup prepared. Or setup was opened again, and the runs take
        over once more."""
        self._first_name, self._adding = name, False
        self.application.approved_first = approved
        self._wake.set()

    def again(self) -> list[str]:
        """Setup has written the place file, which every program here reads only at its start. What
        still works, or nothing: then this host ends, and the window's program starts it anew."""
        if not self._quitting.acquire(blocking=False):
            return ["the end of this program"]
        try:
            if still := self._left():
                return still
            self._code = AGAIN
            self._end()
            return []
        finally:
            self._quitting.release()

    def add(self) -> list[str]:
        """Opens setup again beside the runs there are, to repair or to add something. What still
        works, or nothing: then it is open. No page of a run is there meanwhile."""
        if not self._quitting.acquire(blocking=False):
            return ["the end of this program"]
        try:
            if still := self._left():
                return still
            free = self.front.close_changes()
            if still := self._left() if free else ["something the page was asked to do"]:
                return still
            self._adding = True
            self._wake.set()
            until = time.monotonic() + ADD_SECONDS
            while self.front.setup is None and time.monotonic() < until:
                time.sleep(0.05)
            return []
        finally:
            self.front.close_changes(False)
            self._quitting.release()

    def page(self):
        """The page server that is active now. Never waits: a stop comes through here."""
        opened = self.opened
        return None if opened is None else opened.page



    def serve(self) -> int:
        folder = private_folder(self.data / "host")
        try:
            with LifeLock(folder / "host.lock", wait=0):
                self.front = self._listen(folder / "host.json")
                self._take_keys()
                self.application.address = self.front.origin
                self.front.away = Away(self._runs_to_stop, self._any_run, self._life)
                devices, entry = self._for_devices()
                try:
                    return self._serve(folder / "host.json")
                finally:
                    entry.close()
                    devices.close()
                    self.front.away.close()
                    self.front.shutdown()
                    self.front.server_close()
        except LifeBusy:
            _say("Another background host has this data folder.")
            return TAKEN

    def _listen(self, file: Path) -> Front:
        """At the address of the last time, so that links stay good; else the next free one."""
        try:
            last = urlsplit(json.loads(file.read_text("utf-8"))["address"]).port
        except (OSError, ValueError, KeyError, TypeError):
            last = None
        native = {
            ("GET", "/host/state"): self._tell_state,
            ("POST", "/host/stop-run"): self._stop_run,
            ("POST", "/host/quit"): self._quit,
            ("POST", "/host/sign-out"): self._sign_out,
            ("POST", "/host/update"): self.updates.told,
        }
        order = [last] if last in self.ports else []
        until = time.monotonic() + (SAME_PORT_SECONDS if order else 0)
        while True:
            for port in order or self.ports:
                with contextlib.suppress(OSError):
                    return Front(port, self.page, native, self._words)
            if order and time.monotonic() > until:
                order = []
            elif not order:
                raise OSError("None of the program's ports is free.")
            else:
                time.sleep(0.2)

    def _for_devices(self) -> tuple[Devices, Entry]:
        """Remote access. Nothing listens for it until it is switched on."""

        login = Login(partial(remote.signed_in, self.tool()))
        devices = Devices(self._access_folder)
        entry = Entry(self.front, devices, login, port=self.entry_port)
        self.remote = remote.Remote(self.data, entry, tool=self.tool(), port=self.entry_port)
        entry.mark = self.remote.mark
        contact = self.product.get("address", "https://localhost")
        self.notices = notices.Notices(self.data, contact, devices.there)
        cut = devices.removed

        def removed(own_id: str) -> None:
            cut(own_id)
            self.notices.forget(own_id)

        devices.removed = removed
        devices.asked_now = self._look_now_please
        devices.joined = lambda name: self.notices.tell(notices.ADDED, f"{name} was added", CONTROL)


        self.front.hosted = {
            **dict.fromkeys(remote.ROUTES, self.remote.answer),
            **dict.fromkeys(DEVICE_ROUTES, devices.answer),
            **dict.fromkeys(own.ROUTES, self._own().answer),
            **dict.fromkeys(notices.ROUTES, self.notices.answer),
            **dict.fromkeys(updates.ROUTES, self.updates.answer),
            **dict.fromkeys(models.ROUTES, self.models.answer),
            **dict.fromkeys(cloud_models.ROUTES, self.cloud.answer),
            **dict.fromkeys(chatgpt_sign_in.ROUTES, self.sign_in.answer),
            **dict.fromkeys(claude_code_here.ROUTES, self.claude_code.answer),
            **dict.fromkeys(dictation.ROUTES, self.dictation.answer),
            NOW: self._now,
            RETRY: self._retry,
            OTHER: self._other_run,
        }
        self.front.raw = {dictation.SOUND: dictation.MOST_BYTES}
        self.front.late = lambda: time.monotonic() - self._gone_at > LATE_SECONDS or bool(self.trouble)
        self.front.also_in_setup = notices.ROUTES | updates.ROUTES | {own.QUIT, NOW}
        self._entry, self._devices = entry, devices
        return devices, entry

    def _own(self) -> own.Own:
        unknown = partial(getattr, self.application, "unknown", ())
        return own.Own(self.data, self.product, self._quit, self.add, unknown)

    def _now(self, method: str, _path: str, _body: dict | None = None, asker=None) -> tuple:
        """What can come up at any moment. The page asks every few seconds while it is seen."""
        if method != "GET":
            return HTTPStatus.NOT_FOUND, {"error": "there is nothing here"}
        self.notices.looked(notices.PC if asker is None else asker.device.id)
        return HTTPStatus.OK, {
            "asking": self._devices.asking(),
            "update": self.updates.look(),
            "loading": self._loading(),
            "quitting": self._leaving,
        }

    def _retry(self, method: str, _path: str, _body: dict | None = None, _asker=None) -> tuple:
        """The owner does not want to wait until the page is tried again by itself."""
        if method != "POST":
            return HTTPStatus.NOT_FOUND, {"error": "there is nothing here"}
        self._wake.set()
        return HTTPStatus.OK, {}

    def _other_run(self, method: str, _path: str, body: dict | None = None, _asker=None) -> tuple:
        """While the page of the chosen run cannot be opened: the others, and one of them instead.
        The registry looks into none that is chosen away; that nothing of it works is proven here."""
        if self.page() is not None or not self.set_up():
            return HTTPStatus.CONFLICT, {"error": "The page of a run is open. Switch there."}
        try:
            if method == "GET":
                found = managed.runs_beside(self.data / FIRST, self.storage, self.application)
                return HTTPStatus.OK, {"runs": found}
            if type(run_id := (body or {}).get("id")) is not str:
                return HTTPStatus.BAD_REQUEST, {"error": "Choose a run."}
            if still := self._left():
                words = f"Stop the run first. Still there: {still[0]}."
                return HTTPStatus.CONFLICT, {"error": words}
            given = (self.data / FIRST, self.storage, self.application, run_id)
            managed.choose_beside(*given, lambda: not self._left())
        except (LifeBusy, SelectionError, OSError, ValueError) as error:
            _say(f"other run: {type(error).__name__}: {error}")
            return HTTPStatus.CONFLICT, {"error": "This did not work just now. Try again."}
        self._wake.set()
        return HTTPStatus.OK, {}

    def _access_folder(self) -> Path | None:
        """Where the viewer keeps access.db, once it does."""
        folder = self.storage / "drafts"
        return folder if self.set_up() and folder.is_dir() else None

    def _serve(self, file: Path) -> int:
        self._adding = self.set_up() and adding(self.data)
        if self._adding or not self.set_up():
            self._open_setup()
        threading.Thread(target=self.front.serve_forever, args=(0.2,), daemon=True).start()
        self._write(file)
        self.remote.restore()
        threading.Thread(target=self._watch, daemon=True).start()
        while not self._done:
            self._wake.clear()
            if self._adding:
                if self.front.setup is None:
                    self._open_setup()
            elif self.set_up() or self._first_name is not None:
                self._hold()
            if not self._done:
                self._wake.wait(AGAIN_SECONDS if self.trouble else None)
        return self._code

    def _open_setup(self) -> None:
        more = {"add": True} if self._adding else {}
        self.front.setup = self.setup(self.data, begin=self.begin, again=self.again, **more)

    def _take_keys(self) -> None:
        """The keys of the page's session, from the memory of the window's program: so an open tab
        goes on over a new start of this one, and nothing is on the disk. Nobody inherits them."""
        given = os.environ.pop(PAGE_KEYS, "")
        if re.fullmatch("[A-Za-z0-9_-]{43} [A-Za-z0-9_-]{43}", given):
            self.front.session, self.front.page_key = given.split()

    def _write(self, file: Path) -> None:
        said = {
            "pid": os.getpid(),
            "created": power.identity(os.getpid())[0],
            "address": self.front.origin,
            "key": self.front.key,
            "version": self.version,
        }
        new = file.with_suffix(".new")
        new.write_bytes(b"")
        _close_empty(new, current_user())
        new.write_text(json.dumps(said), "utf-8")
        for wait in (0.1,) * 50:
            with contextlib.suppress(PermissionError):
                new.replace(file)
                return
            time.sleep(wait)
        new.replace(file)

    def _hold(self) -> None:
        """Opens the viewer and keeps it until the end, or until it could not be kept."""
        name = None if self.set_up() else self._first_name
        self.front.setup = None
        try:
            if name is not None:
                private_folder(self.storage)
                with contextlib.suppress(FileNotFoundError):
                    (self.storage / REGISTRY).unlink()
                for (
                    left
                ) in managed._FOLDERS:
                    with contextlib.suppress(FileNotFoundError):
                        (self.storage / left).rmdir()
            with self.viewer(
                self.data / FIRST,
                self.storage,
                name,
                backend=checkpoint,
                application=self.application,
            ) as self.opened:
                self.trouble = ""
                self._shown = self.opened.page.life.folder
                self._look_now.set()
                self._models_go_on()
                while not (self._done or self._adding or self.opened.finished.wait(0.2)):
                    pass
                if not (self._done or self._adding):
                    self.trouble = "The page of the run ended. It is opened again."
        except LifeBusy:
            self.trouble = "Another program has the runs of this program open. It is tried again."
        except managed.StorageError as error:
            self.trouble = f"The page of the run could not be opened. {error} It is tried again."
        except Exception as error:
            self.trouble = "The page of the run could not be opened. It is tried again."
            _say(f"viewer: {type(error).__name__}: {error}")
            _say("".join(traceback.format_tb(error.__traceback__)))
        finally:
            self.opened, self._gone_at = None, time.monotonic()
            self._look_now.set()

    def _models_go_on(self) -> None:
        try:
            self.models.begin()
        except Exception as error:
            _say(f"models: {type(error).__name__}: {error}")

    def _words(self) -> str:
        return self.trouble or "The page is being opened."



    def _tell_state(self, query: dict):
        try:
            after = int(query.get("after", 0))
        except ValueError:
            after = 0
        self._heard = time.monotonic()
        with self._changed:
            self._changed.wait_for(lambda: self._seq > 0, LOOK_SECONDS * 2)
            if after > 0:
                self._changed.wait_for(lambda: self._seq != after, HOLD_SECONDS)
            return {**self._state, "seq": self._seq}, None

    def _stop_run(self, _body: dict):
        """Accepted only when every run that may work was asked."""
        try:
            asked = self._stop()
            self.front.away.forget(STOP)
            return {"accepted": asked}, None
        except Exception as error:
            _say(f"stop: {type(error).__name__}: {error}")
            return {"accepted": False}, None

    def _quit(self, body: dict):
        """Ends the run with its machine, and then this program. It stays when something is left.
        With "idle" nothing is ended: what works is named at once (the X of the window asks so)."""
        with self._quitting, self._shown_as_leaving():
            until, asked = time.monotonic() + QUIT_SECONDS, set()
            while still := self._left():
                if body.get("idle") is True:
                    return {"gone": False, "still": still}, None
                self._stop(asked)
                for job in self._jobs():
                    job.stop()
                if time.monotonic() > until:
                    return {"gone": False, "still": still}, None
                time.sleep(1)
            still = [] if self.front.close_changes() else ["something the page was asked to do"]
            if still := still or self._left():
                self.front.close_changes(False)
                return {"gone": False, "still": still}, None
            forget, said = body.get("reason") == "uninstall", {"gone": True, "still": []}
            if not self.remote.withdraw(forget=forget) and (line := self.remote.stays()):
                said["note"] = NOT_OUT + (
                    f"To remove it, run this line in PowerShell as administrator: {line}"
                    if forget
                    else "Open this program again and switch Remote Access off there: until then "
                    "another program on this PC could answer at that address."
                )
            return said, self._end

    @contextlib.contextmanager
    def _shown_as_leaving(self):
        self._leaving = True
        try:
            yield
        finally:
            self._leaving = self._done

    def _sign_out(self, _body: dict):
        """Windows ends the session, and nothing works any more: only the address is taken out."""
        return {"done": self.remote.withdraw(seconds=SIGN_OUT_SECONDS)}, None

    def _end(self) -> None:
        self._done = True
        self._wake.set()



    def _folders(self) -> list[Path]:
        """Every run here. An error when that cannot be told."""
        found = [self.data / FIRST]
        for kind in ("prepared", "branches"):
            with contextlib.suppress(FileNotFoundError):
                found += (self.storage / kind).iterdir()
        return found

    @staticmethod
    def _of_run(folder: Path) -> list[str]:
        """What of this run itself still works. The machine is one for all runs and has its own look
        (_machine): a run that names one that is gone or was moved does not hold up an end."""
        return works((RUN, stopfacts.thinking(_settings(folder))))

    @staticmethod
    def _has_machine(folder: Path) -> bool:
        """Whether this run's own stop reaches the machine that is there now."""
        s = _settings(folder)
        named = power.VmPaths.for_life(s) if s.world == "vm" else None
        return named is not None and named.root == place.found(ROOT).machine

    def _at_work(self) -> dict[Path, list[str]]:
        """Every run of which something still works. One run works at a time, but for a quit this is
        looked at, not believed."""
        return {folder: left for folder in self._folders() if (left := self._of_run(folder))}

    def _machine(self) -> list[str]:
        """The machine the place file names now, whether a run here has one or not."""
        here = place.found(ROOT)
        if here.problem:
            if self.front.setup is not None and not (self.data / "place.txt").exists():
                return []
            return [unknown(f"{MACHINE}, because {here.problem}")]
        if here.machine is None:
            return []
        vm = replace(power.VmPaths.at(here.machine), ssh_port=here.ssh_port)
        return works(
            (MACHINE, stopfacts.machine(vm, _not_asked)),
            (INTERNET, stopfacts.internet(vm, thorough=False)),
        )

    def _programs(self) -> list[str]:
        """The harnesses of this copy or of a run here, by the list of running programs."""
        rows = power.harness_processes()
        if rows is None:
            return [unknown("the running programs could not be listed")]
        left = {}
        for pid, line in rows:
            if line is None:

                if session_of(pid) == session_of(os.getpid()):
                    left[unknown(HIDDEN.format(pid))] = None
                continue
            program = Path(power.command_arguments(line)[0])
            life = power.life_named(line)
            if program.is_relative_to(ROOT) or (life and life.is_relative_to(self.data)):
                left[RUN] = None
        return list(left)

    def _jobs(self) -> list:
        """What can load or install something now: setup, while it is open, and the workers."""
        setup = None if self.front is None else self.front.setup
        return [*([] if setup is None else [setup]), *self.workers]

    def _loading(self) -> dict | None:
        """{"what", "percent" (None: not known)} while something is loaded or installed. More, if
        so: "failed", why it stopped; "paused"; "waits", the question it has at the PC. It keeps
        the PC awake itself."""
        for job in self._jobs():
            if (tell := getattr(job, "loading", None)) is not None:
                if load := tell():
                    return load
            elif job.working():
                return {"what": "Setup", "percent": None}
        return None

    @staticmethod
    def _starting_from_the_list(page):
        """What starts a run by itself from the page's list (ui/run_start.py), if it is at work."""
        found = getattr(getattr(page, "runs", None), "starting", None)
        return found if found is not None and found.working else None

    def _starting(self, page) -> bool:
        start = getattr(page.life, "_start", None) if page is not None else None
        return bool(start) and start[0].poll() is None

    def _left(self) -> list[str]:
        """Everything not proven gone. The list of programs, the slowest look, comes last."""
        try:
            left = {name: None for names in self._at_work().values() for name in names}
        except OSError:
            left = {unknown("a folder of runs could not be read"): None}
        if self._starting(self.page()) or self._starting_from_the_list(self.page()):
            left[START] = None
        for job in self._jobs():
            left |= dict.fromkeys(job.working())
        left |= dict.fromkeys(self._machine())
        return list(left) or self._programs()

    def _to_stop(self, page, work: dict) -> list[tuple[Path, str]]:
        """The runs to be asked to stop, and for what."""
        shown = None if page is None else page.life.folder
        found = [(f, RUN) for f, left in work.items() if {RUN, unknown(RUN)} & set(left)]
        if self._starting(page) and (shown, RUN) not in found:
            found.append((shown, START))
        if not found and self._machine():

            folders = sorted(self._folders(), key=lambda folder: folder.resolve() != shown)
            having = (folder.resolve() for folder in folders if self._has_machine(folder))
            found += [(folder, MACHINE) for folder in itertools.islice(having, 1)]
        return found

    def _any_run(self) -> list[Path]:
        """For an emergency stop while the page server is away: the run shown last, then the others.
        Nothing is looked at."""
        try:
            folders = self._folders()
        except OSError:
            folders = [self.data / FIRST]
        found = [self._shown, *folders] if self._shown else folders
        return [folder for folder in dict.fromkeys(found) if folder.is_dir()]

    def _runs_to_stop(self, machine: bool) -> list[Path]:
        """For an ordinary stop while the page server is away (away.py)."""
        try:
            work = {folder.resolve(): left for folder, left in self._at_work().items()}
        except OSError:
            work = {}
        found = self._to_stop(self.page(), work)
        return [folder for folder, what in found if machine or what != MACHINE]

    def _stop(self, asked: set | None = None) -> bool:
        """The ordinary stop, with the machine, of each run at work. Never two of one run at the
        same time, and with `asked` never twice for the same. False when one could not be asked, or
        it is not known which work."""
        page, good = self.page(), True
        if starting := self._starting_from_the_list(page):
            starting.call_off()
        asked = set() if asked is None else asked
        try:
            work = {folder.resolve(): left for folder, left in self._at_work().items()}
        except OSError:
            work, good = {}, False
        for one in self._to_stop(page, work):
            if one not in asked:
                try:
                    if self._ask(page, one[0]):
                        asked.add(one)
                except (LifeError, WindowError, OSError) as error:
                    asked.add(one)
                    good = False
                    _say(f"stop: {type(error).__name__}: {error}")
        return good

    def _ask(self, page, folder: Path) -> bool:
        """False while an earlier stop of this run is still at work."""
        if page is None or page.life.folder != folder:
            with closing(self._life(folder)) as life:
                life.power_stop(machine=True, wait=0)
            return True
        running = getattr(page.life, "_stop", None)
        if running and running[0].poll() is None:
            return False
        page.life.power_stop(machine=True, wait=0)
        return True

    def _life(self, folder: Path) -> Life:
        """Also a run whose machine is gone: its harness can be stopped all the same."""
        return Life(life_folder=folder, allow_first_start=True, application=self.application)



    def _look_now_please(self) -> None:
        self._look_now.set()

    def _run_at_work(self) -> str:
        """The run that a stop would end now, by the last look."""
        return self._state.get("run") or "The run" if self._state.get("working") else ""

    def _run_with_card(self) -> str:
        page = self.page()
        starts = self._starting(page) or self._starting_from_the_list(page)
        starts = starts or self.application.launches
        return self._run_at_work() or ("A run" if starts else "")

    def _tell_news(self) -> None:
        page = self.page()
        life = None if page is None else page.life
        asks = self._devices.asking()
        for one in self._news.look(life, self.trouble, self._loading(), asks):
            self.notices.tell(*one)

    def _watch(self) -> None:
        awake, tend_at = False, time.monotonic() + remote.TEND_SECONDS
        while not self._done:
            if time.monotonic() >= tend_at:
                tend_at = time.monotonic() + remote.TEND_SECONDS
                threading.Thread(target=self.remote.tend, daemon=True).start()
            try:
                self._tell_news()
            except Exception as error:
                _say(f"news: {type(error).__name__}: {error}")
            try:
                now = self._look()
            except Exception as error:
                _say(f"look: {type(error).__name__}: {error}")
                now = {
                    "run": "",
                    "line": "The state of the run could not be read.",
                    "working": True,
                    "attention": True,
                    "healthy": False,
                }
            now |= {
                "loading": self._loading(),
                "notice": self.notices.for_pc(),
                "wish": self.updates.wish,
                own.NEWER: own.settings(self.data).get(own.NEWER, True) is not False,
            }
            with self._changed:
                if now != self._state:
                    self._state, self._seq = now, self._seq + 1
                    self._changed.notify_all()
            wanted = now["working"] and self._keep_awake()
            if wanted != awake:
                ctypes.windll.kernel32.SetThreadExecutionState(AWAKE if wanted else AWAKE_END)
                awake = wanted
            self._look_now.wait(LOOK_SECONDS)
            self._look_now.clear()

    def _keep_awake(self) -> bool:
        return own.settings(self.data).get(own.AWAKE, True)

    def _elsewhere(self, page) -> list[str]:
        """What works besides the run shown: the machine, and any other run by its lock alone."""
        others = (folder for folder in self._folders() if folder.resolve() != page.life.folder)
        other = any(harness_running(folder / LOCK) for folder in others)
        return ["another run"] * other + self._machine()

    def _look(self) -> dict:
        """From locks, records and the live file. The archive is not read."""
        page = self.page()
        if page is None:
            work, elsewhere = self._at_work(), self._machine()
        else:
            work, elsewhere = self._of_run(page.life.folder), self._elsewhere(page)
        said = {
            "run": "",
            "line": "",
            "working": bool(work or elsewhere),
            "attention": False,
            "healthy": self.trouble == "",
        }
        if page is None:
            folder = next(iter(work), None)
            said["run"] = folder.name if folder else ""
            said["line"] = self.trouble or ("" if self.front.setup else self._words())
            said["attention"] = bool(self.trouble)
            said["healthy"] = self.front.setup is not None
            return said
        life = page.life
        nothing = no_run.is_it(life.folder)
        said["run"] = "" if nothing else life.name
        said["healthy"] = self._answers(page) and not place.found(ROOT).problem
        said["line"] = "working" if work else "not running"
        if elsewhere and not work:
            said["line"] = "still on: " + ", ".join(elsewhere)
        elif nothing:
            said["line"] = "no run is open"
            return said
        elif live := life.live_state():
            said["line"] = str(live.get("state", said["line"]))
        if Control(life.s.control_dir).emergency():
            said["line"], said["attention"] = "Emergency stop in force", True
        elif (alert := life._alerts()["alert"]) and self._recent(alert):
            said["line"], said["attention"] = str(alert["text"])[:200], True
        return said

    @staticmethod
    def _recent(alert: dict) -> bool:
        return isinstance(alert["ts"], (int, float)) and time.time() - alert["ts"] < ALERT_SECONDS

    @staticmethod
    def _answers(page) -> bool:
        """The page server says no to a look without a key: then it is there."""
        look = {LOOK_HEADER: page.look_key, "Connection": "close"}
        try:
            with closing(HTTPConnection("127.0.0.1", page.port, timeout=5)) as client:
                client.request("GET", "/", headers=look)
                with client.getresponse() as answer:
                    answer.read(4096)
                    return answer.status == HTTPStatus.FORBIDDEN
        except (OSError, HTTPException):
            return False


def _say(words: str) -> None:
    """To the log the window's program keeps. Never an address or a key."""
    if sys.stderr is not None:
        sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {words}\n")
        sys.stderr.flush()


def main(argv: list[str] | None = None, **options) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.host", allow_abbrev=False)
    parser.add_argument("--data", type=Path, required=True)
    data = parser.parse_args(argv).data
    if not data.is_absolute():
        _say("The data folder needs its full path.")
        return REFUSED
    if why := startguard.elevated_refusal():
        _say(why)
        return REFUSED
    try:
        return Host(private_folder(data), **options).serve()
    except (PrivateError, OSError) as error:
        _say(str(error))
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
