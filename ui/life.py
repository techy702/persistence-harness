"""One life as the window sees it: everything read from its archive (read-only)
and its files on the host, and the things the window may change, each through
the owner's own function or command: mail to the model, the PC switch, and the three
power controls (start, stop gently, emergency stop).

Nothing here writes to the archive. Nothing here reaches the model's machine except
the screen picture (screen.py), which is taken outside it."""
from __future__ import annotations

import base64
import difflib
import inspect
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, fields
from functools import partial
from pathlib import Path
from typing import Any, Optional

from harness import (
    approval_session,
    checkpoint_load,
    clear_stop,
    contacts,
    internet_switch,
    mailbox,
    no_run,
    owner,
    start_watch,
    startwindow,
    stopfacts,
)
from harness import archive as A
from harness import stats as harness_stats
from harness import stop_records as SR
from harness.carry import _NOT_POSTED
from harness.config import Settings, as_lived
from harness.contacts import MAIL_ALERT_BEGINS, WEBMAIL_NOTICE_BEGINS
from harness.control import ALERT_FILE, EMERGENCY_FILE, GENTLE_STOP_SECONDS, Control
from harness.details import contexts, diagnostics, exports, timeline
from harness.details import health as health_details
from harness.life_folder import (
    BEGUN_WITH,
    LifeError,
    end_mark,
    harness_running,
    refused_because_ended,
    target_path,
)
from harness.life_folder import target_settings as life_settings
from harness.live import REPLY_FILE, waiting_before_first_step
from harness.loop import (
    OLD_STOP_RECORDS,
    PC_HELD,
    STOPPED_AT_ONCE,
    STOPPED_BY_HAND,
    UNCLEAN_RESTART,
    is_at_once_record,
)
from harness.mail_files import FilesRefused
from harness.model import FOR_MESSAGE
from harness.naming import AT_ONCE_BEGINS, TOOLS_RENAMED, both, unsaid
from harness.post import door_problem, entry_of
from harness.power import (
    HARNESS_RECORD,
    PYTHON_PROGRAMS,
    SUPERVISOR_RECORD,
    VM_MARK,
    VmPaths,
    generation_token,
    identified,
    is_ours,
    place_doubt,
    read_record,
)
from harness.progress import beat_age
from harness.startguard import build_refusal, start_refused

from . import message_files
from .db import ReadOnlyDb, connect_read_only
from .screen import VIEW_FOLDER, VIEW_SOCKET, ScreenView
from .text import clip, harmless

STREAM_TEXT_CHARS = 4_000
PAGE_ITEMS = 100
NEW_ITEMS = 200
LOCK_LOOK_SECONDS = 5.0
_ON_OFF = {True: "on", False: "off"}
FACTS_SECONDS = 2.0


NEVER_STARTING = ("finished", "ended_by_him", "emergency_stopped", "stopped_by_harness")
ACTIVE_STATES = ("thinking", "writing", "tool", "processing", "waiting", "paused")
WAITING_STATES = {"model_down": "waiting for the model", "machine_down": "the model's machine not reachable",
                  "pc_in_use": "PC in use: the model is stopped"}
LIVE_STALE_SECONDS = 30.0
STATS_KEEP_SECONDS = 120.0
TAIL_BYTES = 64 * 1024
EGRESS_DAYS = 7
EGRESS_TAIL_BYTES = 2 * 1024 * 1024
LIVE_FILE = "live.json"
REPLY_READ_BYTES = 4 * 1024 * 1024
REPLY_OLD_MS = 2000


NOTICE_BEGINS = (MAIL_ALERT_BEGINS, WEBMAIL_NOTICE_BEGINS)
EARLIER_ALERTS = 10
STOP_PAGE = 50
EXPORT_IN_MEMORY = 8 * 1024 * 1024
PICTURE_MAX = mailbox.MAX_PICTURES
PICTURE_BYTES = mailbox.MAX_PICTURE_BYTES
SEARCH_HITS = 50
SEARCH_WORDS = 16
PICTURE_TYPES = {"image/png": (b"\x89PNG\r\n\x1a\n", ".png"), "image/jpeg": (b"\xff\xd8\xff", ".jpg")}
TEXT_FILE_BYTES = 1024 * 1024
FINISHED_LIFE_FILE = "trial.json"
PROJECT = Path(__file__).resolve().parent.parent
EMERGENCY_WAIT_SECONDS = 90
EMERGENCY_OUTPUT = "emergency-stop-window.txt"
STOP_OUTPUT = "stop-window.txt"
STOP_ANSWER_SECONDS = 3.0
START_ANSWER_SECONDS = 3.0
START_SETTLES_SECONDS = 2.0
START_WATCH_SECONDS = 600
START_LINES = 15
_START_READ = threading.Lock()
OWNER_LOG_TAIL_BYTES = 256 * 1024


def launch(command: Any, *, start: bool = False, locator: str | None = None) -> Any:
    """Keep fallback launches separate. A viewer start owns all three standard handles."""
    if not start:
        return _detached(command)

    env = {**os.environ, startwindow.START_LOG: "1", "PYTHONIOENCODING": "utf-8"}
    env.pop(approval_session.LOCATOR, None)
    if locator:
        env[approval_session.LOCATOR] = locator
    with ExitStack() as pending:
        output = pending.enter_context(tempfile.NamedTemporaryFile(buffering=0))

        flags = os.O_WRONLY | getattr(os, "O_TEMPORARY", 0)
        with (
            os.fdopen(os.open(output.name, flags), "wb") as writer,
            tempfile.TemporaryFile() as empty,
        ):
            proc = _launch_output(command, writer, stdin=empty, env=env)
        pending.pop_all()
        return proc, output


def _detached(command, *, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, env=None):
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
        subprocess, "CREATE_NO_WINDOW", 0
    )

    def submit(extra):
        return subprocess.Popen(
            command,
            cwd=PROJECT,
            stdin=stdin,
            stdout=stdout,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=flags | extra,
        )

    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
    if breakaway:
        with suppress(PermissionError):
            return submit(breakaway)
    return submit(0)


def start_output(output) -> list[str]:
    """Read independently of the writer, even after a fast failure."""
    if output is None:
        return []

    try:
        with _START_READ:
            size = output.seek(0, os.SEEK_END)
            output.seek(max(0, size - TAIL_BYTES))
            text = output.read(TAIL_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError):
        return ["Startup output unavailable."]
    return harmless(text.replace("\r\n", "\n")).splitlines()[-START_LINES:]


def start_command(script: Path, folder: Path, generation: str | None = None):
    """The command line that runs `Start the model.cmd` for a life, as Explorer runs a .cmd file:
    cmd /s strips only the outer pair of quotes, so the script's path and the life's folder
    stay quoted whatever they hold (spaces, brackets, &)."""
    check = ""
    if generation is not None:
        count = r"[0-9]+(?:-[0-9a-fA-F]+)?"
        if not re.fullmatch(rf"{count}\+(?:-|{count})", generation):
            raise WindowError("The stop counts could not be read, so the model was not started.")
        check = f' --window-generation "{generation}"'
    if sys.platform != "win32":
        command = [sys.executable, "-m", "harness.supervise", "--life", str(folder)]
        if generation is not None:
            command += ["--began-generation", generation]
        return command
    return f'cmd.exe /d /s /c ""{script}" "{folder}"{check}"'


def output_file(preferred: Path) -> tuple[Any, Optional[Path]]:
    """A file for what a stop says: `preferred` (in the life's data folder), else one in the
    temporary folder; (open file, its path), or (DEVNULL, None) when neither can be made. A
    stop never depends on it."""

    def create(path: Path) -> tuple[Any, Path]:
        path.parent.mkdir(parents=True, exist_ok=True)
        return open(path, "wb"), path

    with suppress(OSError, ValueError):
        return create(preferred)
    with suppress(OSError, ValueError):
        return create(Path(tempfile.gettempdir()) / f"{os.getpid()}-{preferred.name}")
    return subprocess.DEVNULL, None


def _close_output(f: Any) -> None:
    """Closing the window's copy must not prevent a launch or lose its process handle."""
    if f is not subprocess.DEVNULL:
        with suppress(OSError, ValueError):
            f.close()


def _launch_output(command, output, *, stdin=subprocess.DEVNULL, env=None):
    return subprocess.Popen(
        command,
        cwd=PROJECT,
        stdin=stdin,
        stdout=output,
        stderr=subprocess.STDOUT,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def start_detached(argv: list[str], output: Path) -> tuple[Any, Optional[Path]]:
    """Start a command of the owner's that must never be ended by the window (the stops),
    its output going to a file (`output_file`); returns the process (anything with poll())
    and the file its output goes to (None: none could be made). Tests put a stand-in
    here."""
    f, path = output_file(output)
    try:
        return _launch_output(argv, f), path
    finally:
        _close_output(f)


RUNNER = PROJECT / "scripts" / "emergency_runner.py"


@dataclass
class _Emergency:
    """Guard restart through verified supervisor exit or caller-owned recovery."""

    folder: Path
    output: Path | None
    supervisor: Any = None
    code: int | None = None
    fallback: Any = None
    uncertain: bool = False
    retained: bool = False

    def poll(self):
        return self.code

    def _recover(self):
        if sys.platform != "win32":
            command = [sys.executable, "-m", "harness.power", "--life", str(self.folder), "emergency"]
            with suppress(OSError, ValueError):
                self.fallback = launch(command)
            return
        command = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(RUNNER.with_name("emergency_fallback.ps1")),
            "-Life",
            str(self.folder),
        ]
        if self.output is not None:
            command += ["-OutFile", str(self.output)]
        with suppress(OSError, ValueError):
            self.fallback = launch(command)

    def _take_back(self, permit):
        with suppress(OSError):
            if os.read(permit, 1) == b"1":
                self.retained = True
                self._recover()

    def start(self, env):


        try:
            permit = _window_permit()
        except OSError:
            self.retained = True
            self._recover()
            return
        try:
            timer = threading.Timer(2.0, self._take_back, args=(permit,))
            try:
                timer.start()
            except RuntimeError:
                self.retained = True
                self._recover()
                return
            try:
                with suppress(OSError, ValueError):
                    self.supervisor = _detached(
                        [sys.executable, "-I", str(RUNNER), "--supervise", "--window"],
                        stdin=permit,
                        stdout=subprocess.PIPE,
                        env=env,
                    )
                if self.supervisor is not None:
                    with suppress(subprocess.TimeoutExpired):
                        self.supervisor.wait(timeout=2.0)
            finally:
                timer.cancel()
                timer.join()
            if not self.retained and self.supervisor is None:
                self.retained = True
                self._recover()
            elif not self.retained:
                self._take_back(permit)
        finally:
            os.close(permit)

    def watch(self):
        if self.retained:

            if self.supervisor is not None:
                self.supervisor.wait()
                self.supervisor.stdout.close()
            self.code = self.fallback.wait() if self.fallback is not None else 1
            return
        if self.supervisor is not None:
            code = self.supervisor.wait()
            with self.supervisor.stdout as stream, suppress(OSError, ValueError):
                if code in (0, 1) and stream.read(2) == str(code).encode("ascii"):
                    self.code = code
                    return
        self.uncertain = True


def _window_permit() -> int:
    """Share a single byte, with no writer left that could keep either reader waiting."""
    reader, writer = os.pipe()
    try:
        try:
            if os.write(writer, b"1") != 1:
                raise OSError("The emergency handoff pipe could not be initialized.")
        finally:
            os.close(writer)
    except OSError:
        os.close(reader)
        raise
    return reader


def start_runner(folder: Path, output: Path) -> tuple[Any, Optional[Path]]:
    """Start the detached supervisor. Only its verified result can release the guard."""
    f, path = output_file(output)
    _close_output(f)
    env = {**os.environ, "EMERGENCY_STOP_LIFE": str(folder)}
    if path is not None:
        env["EMERGENCY_STOP_OUTPUT"] = str(path)
    else:
        env.pop("EMERGENCY_STOP_OUTPUT", None)
    job = _Emergency(folder, path)
    job.start(env)
    return job, path



_KNOWN_KINDS = (A.THOUGHT, A.CUT_REPLY, A.ACTION, A.OBSERVATION, A.WAKE, A.RECALL, A.MAIL_IN,
                A.MAIL_OUT, A.JOURNAL, A.NOTE_EDIT)
GROUPS: dict[str, tuple[str, str]] = {
    "thinking": ("Thinking", "(kind='thought' AND json_extract(meta, '$.thinking') IS NOT NULL)"),
    "wrote": ("Said (not sent to you)", "((kind='thought' AND json_extract(meta, '$.thinking') IS NULL) "
                       "OR kind='cut_reply')"),
    "did": ("Actions", "kind='action'"),
    "came_back": ("Results", "kind='observation'"),
    "shown": ("Shown by the harness", "kind IN ('wake', 'recall')"),
    "mail": ("Messages", "kind IN ('mail_in', 'mail_out')"),
    "journal": ("Journal", "kind='journal'"),
    "notes": ("Notes", "kind='note_edit'"),
    "records": ("Harness records", f"kind NOT IN ({', '.join(repr(k) for k in _KNOWN_KINDS)})"),
}


_STEP_TOOL = "COALESCE(json_extract(meta, '$.tool'), '')"
_FAULT = "COALESCE(json_extract(meta, '$.is_error'), 0)"
_APART = {"web": both(("web_search", "read_page")), "screen": both(("desktop",))}
_NAMES = {sort: "(" + ", ".join(repr(name) for name in names) + ")" for sort, names in _APART.items()}
_OTHER_TOOL = " AND ".join(f"{_STEP_TOOL} NOT IN {names}" for names in _NAMES.values())


_STOP_BEGINS = (
    "stopped: ", "the harness was stopped", "the harness was started", "harness started",
    "harness restarted", "the running was ended here", "the stop was cleared", "continued after ",
    "you could not be run", "you could be run again after ", "the model server did not answer",
    "the model server could not be started", "the machine could not be reached",
    "the machine could be reached again after ", "the memory files could not be read",
    "the memory files could be read again after ",
)
_STOPS = "(kind='system' AND (json_extract(meta, '$.stop') IS NOT NULL OR " + " OR ".join(
    f"COALESCE(text, '') GLOB '{words}*'" for words in _STOP_BEGINS) + "))"
SORTS: dict[str, str] = {
    **{name: condition for name, (_, condition) in GROUPS.items()},
    "mail": f"({GROUPS['mail'][1]} OR kind='picture')",
    "records": f"({GROUPS['records'][1]} AND kind<>'picture' AND NOT {_STOPS})",
    "stops": _STOPS,
    "did": f"(kind='action' AND {_OTHER_TOOL})",
    "came_back": f"(kind='observation' AND {_FAULT}=0 AND {_OTHER_TOOL})",
    **{sort: f"((kind='action' OR (kind='observation' AND {_FAULT}=0)) AND {_STEP_TOOL} IN {names})"
       for sort, names in _NAMES.items()},
    "faults": f"(kind='observation' AND {_FAULT}<>0)",
}
TOOL_WORDS = {
    "shell": "ran a command",
    "search": "searched the model's archive",
    "read": "read from the model's archive",
    "notes_add": "added to the model's notes",
    "notes_replace": "changed the model's notes",
    "pause": "paused",
    "set_alarm": "set an alarm",
    "send_mail": "wrote to {who}",
    "web_search": "searched the web",
    "read_page": "opened a page",
    "desktop": "used the model's screen",
}

TOOL_WORDS.update({new: TOOL_WORDS[old] for old, new in TOOLS_RENAMED.items()})
PICTURE_KEYS = ("images", "pictures", "picture", "image", "file_path")


_stops: list[float] = []


def stops_asked() -> int:
    """How many stops of any run, by whichever way: whoever is about to start a run by itself
    (run_start) looks whether one came since."""
    return len(_stops)


NONE_OPEN = "No run is open. Choose one in the list of runs."

YOU_STOPPED, WAS_STOPPED = "You stopped it.", "It was stopped."


class WindowError(Exception):
    """Something asked of the window that cannot be done; the message says why, plainly.
    `status` and `more`: how the page is answered, and what it is told beside the words."""

    def __init__(self, *words, status: int = 400, **more):
        super().__init__(*words)
        self.status, self.more = status, more


class _State:
    """The harness's stored values (table `state`), read through the window's
    read-only connection. Stands in for a Store where a harness function only
    reads them (`mailbox.waiting_for_him`, `mailbox.new_mail`)."""

    def __init__(self, db: ReadOnlyDb):
        self.db = db

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.one("SELECT value FROM state WHERE key=?", key)
        return json.loads(row["value"]) if row else default


@dataclass
class Mode:
    live: bool
    label: str


def _meta(row: Any) -> dict:
    try:
        return json.loads(row["meta"]) if row["meta"] else {}
    except ValueError:
        return {}


def _letter_item(name: str) -> Optional[int]:
    """The item number of a message of the model's in the outbox, from its name (STAMP_ITEM.md)."""
    item = name.rsplit(".", 1)[0].rpartition("_")[2]
    return int(item) if item.isdigit() else None


def _one_line(text: str, limit: int = 200) -> str:
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _group(kind: str, meta: dict) -> str:
    if kind == A.THOUGHT:
        return "thinking" if meta.get("thinking") else "wrote"
    return {A.CUT_REPLY: "wrote", A.ACTION: "did", A.OBSERVATION: "came_back", A.WAKE: "shown",
            A.RECALL: "shown", A.MAIL_IN: "mail", A.MAIL_OUT: "mail", A.JOURNAL: "journal",
            A.NOTE_EDIT: "notes"}.get(kind, "records")


def _sort(kind: str, group: str, meta: dict, text: str) -> str:
    """Which of SORTS an item belongs to."""
    if kind == A.PICTURE:
        return "mail"
    if kind == A.SYSTEM and (meta.get("stop") is not None or text.startswith(_STOP_BEGINS)):
        return "stops"
    if group == "came_back" and meta.get("is_error"):
        return "faults"
    if group in ("did", "came_back"):
        return next((sort for sort, names in _APART.items() if meta.get("tool") in names), group)
    return group



RUN_REGISTRY = Path("registry") / "run-selection.db"
_MANAGED_RUN = re.compile(r"(?:run|branch)-([0-9a-f]{32})")


class Life:
    """A life folder (`life_folder`), or the data folder of a finished test life
    (`data_dir`, read-only: no mail, no switch)."""

    _track_command = None
    approval_session = None
    _named: tuple[int, str] = (0, "")
    _sending = threading.Lock()
    initial_of: Path | None = None

    def __init__(
        self,
        *,
        life_folder: Path | None = None,
        data_dir: Path | None = None,
        allow_first_start: bool = False,
        application=None,
    ):
        self.application = application
        if (life_folder is None) == (data_dir is None):
            raise ValueError("give a life folder or a data folder")
        if life_folder is not None:

            shown = {"reach": False} if application else {}
            self.s = life_settings(Path(life_folder), **shown)
            self.folder = Path(life_folder).resolve()
            self.mode = Mode(True, "life")
        else:
            data = target_path(data_dir, data=True)
            if not (data / "life.db").is_file():
                raise LifeError(f"There is no life.db in {data}. Give the data folder of a life.")
            self.s = Settings(data_dir=data, world_dir=data.parent / "world",
                              **_finished_life_settings(data.parent / FINISHED_LIFE_FILE))
            self.folder = data.parent
            self.mode = Mode(False, "a finished test life")
        first = allow_first_start and self.mode.live
        if not first and not self.s.db_path.is_file():
            raise LifeError(f"This life has no archive yet ({self.s.db_path} does not exist): it has "
                            f"never run. Start it once, then open the window.")
        self.db = ReadOnlyDb(self.s.db_path, frozen=not self.mode.live, wait_for_archive=first)
        if self.db.waiting:

            problem = build_refusal(self.folder)
            if problem:
                raise LifeError(problem)
        self.state = _State(self.db)
        self.screen: Optional[ScreenView] = None
        if self.mode.live and self.s.world == "sandbox":
            from .sandbox_screen import SandboxScreen

            self.screen = SandboxScreen(Path(self.s.world_dir) / "screens" / "latest.png")
        elif self.mode.live and self.s.world == "vm":
            run = Path(self.s.vm_qmp_address).parent


            self.screen = ScreenView(run / VIEW_SOCKET, Path(self.s.vm_screens_dir).parent / VIEW_FOLDER,
                                     stop_marks=[self.s.control_dir / EMERGENCY_FILE,
                                                 run.parent / VM_MARK])
            self.screen.clear_leftovers()
        self._alert_cache = (None, None)
        self._lock_seen = (0.0, False)
        self._unread_cache: tuple[Any, list] = (None, [])
        self._mail_seen: tuple[int, Optional[int]] = (0, None)
        self._stats_cache: tuple[float, Optional[dict]] = (0.0, None)

        self._facts_seen: tuple[float, Optional[dict], Optional[tuple]] = (
            -FACTS_SECONDS - 1.0, None, None)
        self._facts_busy = False
        self._guard = threading.Lock()
        self._power_lock = threading.Lock()
        self._awaiting_start = None
        self._start_counts = None
        self._emergencies = {}
        self._marking = threading.Lock()



    @property
    def name(self) -> str:
        """What the owner calls this run. A run of a library goes by its name there, read again only
        after a change there: a prepared or branched run's folder is only an identifier, and the
        first run of a storage lies wherever it was. Never waited for, as the answer to a stop names
        the run too: until then the last one."""
        found = _MANAGED_RUN.fullmatch(self.folder.name)
        if self.initial_of:
            registry, where, key = self.initial_of, "kind='initial'", ()
        elif found:
            registry, where = self.folder.parent.parent / RUN_REGISTRY, "run_key=?"
            key = found.groups()
        else:
            return self.folder.name
        with suppress(OSError, sqlite3.Error):
            changed = registry.stat().st_mtime_ns
            if changed != self._named[0]:
                with closing(connect_read_only(registry, busy_ms=0)) as db:
                    row = db.execute(f"SELECT name FROM runs WHERE {where}", key).fetchone()
                self._named = (changed, row["name"] if row else "")
        return self._named[1] or self.folder.name

    @property
    def no_run(self) -> bool:
        """Whether this only stands in the place of a run, while none is open."""
        return no_run.is_it(self.folder)

    def messages_off(self) -> bool:
        """Whether a message of the owner's never reaches this run's model."""
        return self._messages_disabled() or not (self.s.mailbox or self.s.post_program)

    def _messages_disabled(self) -> bool:
        began = getattr(self, "state", {}).get(BEGUN_WITH, {})
        return owner.messages_disabled(self.s, began)

    def info(self) -> dict:
        s = self.s
        quoted = f'"{self.folder}"'
        marks = self._marks()
        disabled = self._messages_disabled()
        no_door = self.messages_off()
        communication = s.post_setup if s.post_program else "start"
        return {
            "name": self.name,
            "folder": str(self.folder),
            "data": str(s.data_dir),
            "live": self.mode.live,
            "mode": self.mode.label,
            "world": s.world,
            "owner": s.owner_label,
            "model": s.model,


            "mail_delivery": s.mail_delivery,
            "line_role": s.line_role,
            "context": {
                "window": s.context_tokens,
                "turnover": s.turnover_tokens,
                "ceiling": s.reply_ceiling_tokens,
                "ends": self._context_ends(marks),
                "marks": marks,
            },

            "stop_seconds": GENTLE_STOP_SECONDS,
            "communication": "none" if no_door else communication,
            "messages_disabled": disabled,
            **({"no_run": True} if self.no_run else {}),
            "messages": {
                "way": self._message_way(),
                "change": self.mode.live and self._may_change(),
                "now": self.mode.live and self._may_change() and s.mail_direct,
            },
            "no_door": no_door,
            "post": bool(s.post_program) and not disabled,
            "groups": {k: v[0] for k, v in GROUPS.items()},
            "sorts": list(SORTS),
            "pictures": not disabled and self.pictures_supported(),
            "files": message_files.facts(self),
            "limits": {
                "message_chars": self.message_limit(),
                "text_file_bytes": TEXT_FILE_BYTES,
                "pictures": PICTURE_MAX,
                "picture_bytes": PICTURE_BYTES,
            },
            "commands": {
                "clear_alert": f".venv\\Scripts\\python -m harness.run --life {quoted} --clear-alert",
                "restore": f".venv\\Scripts\\python -m harness.owner --life {quoted} restore N",
                "status": f".venv\\Scripts\\python -m harness.owner --life {quoted} status",
            },
        }

    def _message_way(self) -> str:
        """How the owner's messages come before the model, for the page."""
        s = self.s
        if self._messages_disabled() or not (s.mailbox or s.post_program):
            return "none"
        if s.post_program:
            return "hidden"
        return "opened" if s.mail_delivery == "notice" else "direct"

    def _may_change(self) -> bool:
        """Whether a message that waits can be changed or taken back: with the mailbox, where the
        loop takes it in in one act (with the post program it is listed there first)."""
        return self.s.mailbox and not self._messages_disabled()

    def _marks(self) -> list[dict]:
        """The context sizes at which ending becomes possible or automatic."""
        s = self.s
        if s.handover != "staged":
            return [{"words": "ends", "at": s.turnover_tokens}]
        quiet = getattr(s, "quiet_rollover", False)
        last = s.last_reply_at()
        final = {"words": "ends", "at": last, "after": True}
        if not quiet and not s.handover_gate_replies and s.handover_gate_tokens <= last:
            final = {"words": "ends", "at": s.handover_gate_tokens}
        if quiet and (getattr(s, "voluntary_handover", False) or unsaid(s)):
            return [final]
        first = s.handover_gate_tokens if quiet else s.turnover_tokens
        if first >= final["at"]:
            return [final]
        return [{"words": "can end", "at": first}, final]

    def _context_ends(self, marks: list[dict]) -> str:
        if self.s.handover != "staged":
            return owner.context_ends(self.s)
        *earlier, final = marks
        when = "past" if final.get("after") else "from"
        automatic = f"the final reply is requested {when} {final['at']:,} tokens"
        if earlier:
            first = earlier[0]["at"]
            return f"The model can end it from {first:,} tokens. {automatic.capitalize()}"
        return automatic

    def message_limit(self) -> int:
        """The most characters one message may hold, attachments included. The
        mailbox itself sets no limit; a message is shown to the model whole in the model's
        context, so the window keeps it within what the harness shows of any one
        archive item at a time when the model reads (read_cap_chars)."""
        return self.s.read_cap_chars

    def pictures_supported(self) -> bool:
        """Both the sender and the life must support pictures."""
        if not self.mode.live or not self.s.supports_images:
            return False
        try:
            return "pictures" in inspect.signature(owner.send_mail).parameters
        except (TypeError, ValueError):
            return False



    def _items_out(self, rows, limit: int = STREAM_TEXT_CHARS) -> list[dict]:
        """Report delivery from the same two records as carried mail. Read pending
        first, so a failure committed between the two reads cannot look like success."""
        items = [self.item_out(r, limit) for r in rows]
        outgoing = [item for item in items if item["kind"] == A.MAIL_OUT]
        if outgoing:
            pending = set(self._pending_out())
            failures = self.db.rows(
                "SELECT text FROM items WHERE id > ? AND kind=? AND source=? "
                "AND text LIKE 'the message in item % could not be %'",
                min(item["id"] for item in outgoing),
                A.SYSTEM,
                A.HARNESS,
            )
            failed = {int(m[1]) for r in failures if (m := _NOT_POSTED.match(r["text"]))}
            for item in outgoing:
                if item["id"] in failed:
                    item["delivery"] = "failed"
                    item["label"] += " (not sent)"
                elif item["id"] in pending:
                    item["delivery"] = "pending"
                    item["label"] += " (delivery pending)"
                else:
                    item["delivery"] = "sent"
        return items

    def item_out(self, row: Any, limit: int = STREAM_TEXT_CHARS) -> dict:
        meta = _meta(row)
        kind = row["kind"]
        text = row["text"] or ""
        files = message_files.of_item(self, kind, meta) if kind in (A.MAIL_IN, A.MAIL_OUT) else []
        if files:
            text = text[: meta.get("typed")]
        shown, cut = clip(text, limit)
        out: dict[str, Any] = {"id": row["id"], "ts": row["ts"], "ctx": row["context_no"],
                               "kind": kind, "source": row["source"], "group": _group(kind, meta),
                               "text": harmless(shown), "cut": cut, "length": len(text)}
        out["sort"] = _sort(kind, out["group"], meta, text)
        if out["sort"] == "stops" and (event := timeline._stop(text, meta)):
            out["event"] = {key: event[key] for key in ("type", "what", "cause", "from_outside")}
        out["label"] = self._label(kind, row["source"], row["origin"], meta, text)
        if kind == A.ACTION:
            if meta.get("tool_use_id"):
                out["call_id"] = meta["tool_use_id"]
            out["tool"] = harmless(str(meta.get("tool", text.partition(" ")[0])))
        if kind == A.OBSERVATION and meta.get("is_error"):
            out["error"] = True
        if kind == A.THOUGHT and meta.get("cut"):
            out["cut_off"] = True
        if kind == A.WAKE and (meta.get("description") or meta.get("opening")):
            out["fold"] = True
        pictures = self._pictures(meta)
        if pictures:
            out["pictures"] = len(pictures)
        if files:
            out["files"] = files
        return out

    def meta_of(self, item_id: int, kind: str) -> dict:
        row = self.db.one("SELECT meta FROM items WHERE id=? AND kind=?", item_id, kind)
        return _meta(row) if row else {}

    def _label(self, kind: str, source: str, origin: Optional[str], meta: dict, text: str) -> str:
        who = self.s.owner_label
        if kind == A.THOUGHT:
            words = "thinking" if meta.get("thinking") else "said (not sent to you)"
            return f"{words}, cut off for your message" if meta.get("cut") else words
        if kind == A.CUT_REPLY and meta.get("why") == FOR_MESSAGE:
            return "calls that were not run: the reply was cut off for your message"
        if kind == A.CUT_REPLY:
            return "a reply cut off by the harness (the model was told; never shown to the model again)"
        if kind == A.ACTION:
            name = str(meta.get("tool", text.partition(" ")[0]))
            return TOOL_WORDS.get(name, f"used {name}").replace("{who}", who)
        if kind == A.OBSERVATION:
            where = {A.MACHINE: " from the model's machine", A.WEB: f" from the web ({origin or 'a page'})"
                     }.get(source, "")
            return f"result{where}" + (": an error" if meta.get("is_error") else "")
        if kind == A.WAKE:
            if meta.get("description"):
                return "the harness showed the model: the model's description, at the start of a context"
            if meta.get("opening"):
                return "the harness showed the model: the model's journal, at the start of a context"
            return "the harness showed the model"
        if kind == A.RECALL:
            return "the harness showed the model: surfaced from the archive"
        if kind == A.MAIL_IN:
            return f"message from {who}" if source == A.OWNER else "message"
        if kind == A.MAIL_OUT:
            return f"message to {who}"
        if kind == A.JOURNAL:
            return "journal entry"
        if kind == A.NOTE_EDIT:
            return "the model's notes changed" if source == A.SELF else "the model's notes changed (not by the model)"
        return "harness record (not shown to the model)" if source == A.HARNESS else f"record: {kind}"

    @staticmethod
    def _filter(groups: Optional[list[str]]) -> tuple[str, list]:
        chosen = [g for g in (groups or []) if g in SORTS]
        if not chosen or len(chosen) == len(SORTS):
            return "1", []
        return "(" + " OR ".join(SORTS[g] for g in chosen) + ")", []

    def items_after(self, after: int, groups: Optional[list[str]] = None,
                    limit: int = NEW_ITEMS) -> list[dict]:
        where, _ = self._filter(groups)
        rows = self.db.rows(f"SELECT * FROM items WHERE id > ? AND {where} ORDER BY id LIMIT ?",
                            after, min(limit, NEW_ITEMS))
        return self._items_out(rows)

    def items_before(self, before: int, groups: Optional[list[str]] = None,
                     limit: int = PAGE_ITEMS) -> list[dict]:
        where, _ = self._filter(groups)
        rows = self.db.rows(f"SELECT * FROM items WHERE id < ? AND {where} ORDER BY id DESC LIMIT ?",
                            before, min(limit, PAGE_ITEMS))
        return self._items_out(reversed(rows))

    def items_around(self, item_id: int, groups: Optional[list[str]] = None) -> list[dict]:
        return (self.items_before(item_id, groups, PAGE_ITEMS // 2)
                + self.items_after(item_id - 1, groups, PAGE_ITEMS))

    def last_id(self) -> int:
        return int(self.db.value("SELECT MAX(id) FROM items", default=0))

    def item(self, item_id: int) -> dict:
        row = self.db.one("SELECT * FROM items WHERE id=?", item_id)
        if row is None:
            raise WindowError(f"There is no item {item_id}.")
        return self._items_out([row], limit=10_000_000)[0]

    def search_page(self, query: str, groups, before) -> dict:
        hits = self.search(query, groups, before, limit=SEARCH_HITS + 1)
        return {
            "items": hits[:SEARCH_HITS],
            "more": len(hits) > SEARCH_HITS,
            "words_cut": len(re.findall(r"\w+", query.lower())) > SEARCH_WORDS,
        }

    def search(self, query: str, groups: Optional[list[str]] = None,
               before: Optional[int] = None, limit: int = 50) -> list[dict]:
        """Items holding every word of `query`, newest first. The archive's own
        keyword index covers what the model can search; the harness's lines (not in
        that index) are matched as plain text. No model is ever loaded here."""
        words = re.findall(r"\w+", query.lower())[:SEARCH_WORDS]
        if not words:
            return []
        where, _ = self._filter(groups)
        bound = "AND i.id < ?" if before else ""
        args: list[Any] = [before] if before else []
        match = " ".join(f'"{w}"' for w in words)
        hits = self.db.rows(
            f"SELECT i.* FROM items_fts JOIN items i ON i.id = items_fts.rowid "
            f"WHERE items_fts MATCH ? AND {where.replace('kind', 'i.kind').replace('meta', 'i.meta')} "
            f"{bound} ORDER BY i.id DESC LIMIT ?", match, *args, limit)
        like = [w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") for w in words]
        conds = " AND ".join("text LIKE ? ESCAPE '\\'" for _ in like)
        plain = self.db.rows(
            f"SELECT * FROM items WHERE searchable = 0 AND {conds} AND {where} "
            f"{bound.replace('i.id', 'id')} ORDER BY id DESC LIMIT ?",
            *[f"%{w}%" for w in like], *args, limit)
        rows = sorted({r["id"]: r for r in list(hits) + list(plain)}.values(),
                      key=lambda r: r["id"], reverse=True)[:limit]
        return self._items_out(rows, limit=600)



    def _pictures(self, meta: dict) -> list[str]:
        found: list[str] = []
        for key in PICTURE_KEYS:
            value = meta.get(key)
            if isinstance(value, str):
                found.append(value)
            elif isinstance(value, list):
                found += [v for v in value if isinstance(v, str)]
        return [p for p in found if p.lower().endswith((".png", ".jpg", ".jpeg"))]

    def picture(self, item_id: int, n: int = 0) -> tuple[bytes, str]:
        """A picture an archive item links to (a screenshot the model took, a picture in
        mail), by the item's number only. Served only from inside the life's own
        data folder, and only when it really is a PNG or JPEG."""
        row = self.db.one("SELECT meta FROM items WHERE id=?", item_id)
        paths = self._pictures(_meta(row)) if row else []
        if not 0 <= n < len(paths):
            raise WindowError(f"Item {item_id} has no picture {n}.")
        path = Path(paths[n])
        if not path.is_absolute():
            path = self.s.data_dir / path
        base = self.s.data_dir.resolve()
        try:
            real = path.resolve(strict=True)
        except OSError:
            raise WindowError("The picture's file is gone.") from None
        if base not in real.parents:
            raise WindowError("That picture is not in the life's own folder.")
        data = real.read_bytes()
        for media, (magic, _) in PICTURE_TYPES.items():
            if data.startswith(magic):
                return data, media
        raise WindowError("That file is not a PNG or JPEG picture.")



    def harness_alive(self) -> bool:
        """Whether a harness holds the life's lock, looked at every few seconds
        (the look takes the lock for an instant; the harness waits for it)."""
        if not self.mode.live:
            return False
        with self._guard:
            seen_at, alive = self._lock_seen
            if time.monotonic() - seen_at > LOCK_LOOK_SECONDS:
                alive = harness_running(self.s.lock_path)
                self._lock_seen = (time.monotonic(), alive)
            return alive

    def live_state(self, now: Optional[float] = None) -> Optional[dict]:
        """The harness's live state file (when the harness writes one), if fresh."""
        now = time.time() if now is None else now
        try:
            live = json.loads((self.s.data_dir / LIVE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(live, dict):
            return None
        updated = live.get("updated")
        requested = self._awaiting_start
        if (
            not isinstance(updated, (int, float))
            or isinstance(updated, bool)
            or not 0 < updated <= now + LOCK_LOOK_SECONDS
            or requested is not None
            and updated < requested
        ):
            return None





        if live.get("state") not in ("stopped", "ended", "starting") and now - updated > LIVE_STALE_SECONDS \
                and not (live.get("state") in ("thinking", "writing")
                         and _reply_open(self.s.data_dir / REPLY_FILE) == live.get("reply") is not None):
            return None
        if live.get("state") not in ("stopped", "ended") and not self.harness_alive():
            return None
        return live

    def status(self, now: Optional[float] = None) -> dict:
        st, s = self.state, self.s
        running = self.harness_alive()
        if running and not st.get("alive") and read_record(s.data_dir / HARNESS_RECORD) is None:


            self._lock_seen = (-math.inf, False)
            running = self.harness_alive()
        live = self.live_state(now) if self.mode.live else None
        pc_on = Control(s.control_dir).pc_in_use() if self.mode.live else False
        held = self._held()
        ctx = st.get("context_no")
        size = st.get("context_size")
        tokens = size["tokens"] if size and size.get("ctx") == ctx else None
        if tokens is None and ctx is not None:
            tokens = self.db.value("SELECT input_tokens + output_tokens FROM calls WHERE "
                                   "context_no=? AND status='settled' ORDER BY id DESC LIMIT 1", ctx)
        if live and isinstance(live.get("context_tokens"), int):
            tokens = live["context_tokens"]
            ctx = live.get("context", ctx)


        first_step = waiting_before_first_step(s.data_dir) if running and self.mode.live else None
        requested = self._awaiting_start
        if first_step is not None and requested is not None and first_step < requested:
            first_step = None
        state, words = self._overall(running, pc_on, held, first_step)
        waits_for = None


        if (not running or state == "ending") and state not in NEVER_STARTING and self._start_under_way():
            state, words = "starting", "starting"
            waits_for = self._waits_for() if s.world == "vm" else None
        power = self._power()
        facts = self.facts(running, held) if self.mode.live else None


        confirmed = running and first_step is None and self._activity_confirmed(live, now)
        now = time.time() if now is None else now
        if running and not confirmed:
            facts = _unconfirmed_facts(facts, power)
            said = live.get("state") if live else None
            if state == "pc_in_use":
                words = "PC switch on (model activity not confirmed)"
            elif state in ("running", "starting"):

                if requested is not None or "starting" in (said, state):
                    state, words = "starting", "starting (model activity not confirmed)"
                elif said in WAITING_STATES:
                    state, words = said, WAITING_STATES[said]
                elif said in ("stopped", "ended"):
                    state, words = "unknown", "the harness is ending (model activity not confirmed)"
                else:
                    state, words = "unknown", "running (model activity not confirmed)"
            doing = {"what": "unknown", "words": "model activity not confirmed"}
            if first_step is not None or said == "starting" or said in WAITING_STATES:
                doing = self._doing(running, pc_on, held, live, now, first_step)
        else:
            doing = self._doing(running, pc_on, held, live, now, first_step)
        return {
            "now": now,
            "running": running,
            "state": state,
            "state_words": words,

            "starting_since": (live.get("since") if live and live.get("state") == "starting" else requested)
            if state == "starting" else None,
            "waits_for": waits_for,
            "self_stop": {"reason": harmless(str(st.get("stopped"))),
                          "since": (st.get("self_stop") or {}).get("ts")}
            if state == "stopped_by_harness" else None,
            "awaiting_archive": self.db.waiting,
            "doing": doing,
            "context": {
                "no": ctx,
                "tokens": tokens,
                "last": None if ctx is not None else self.db.value("SELECT MAX(no) FROM contexts"),
            },
            "speed": self._speed(),
            "uptime_since": self._started() if confirmed else None,
            "heartbeat": st.get("heartbeat"),
            "last_reply_ts": st.get("last_reply_ts"),
            "pc": {"on": pc_on, "held": held},
            "power": power,
            **self._alerts(),
            **self._mail_status(),
            "waiting_for_him": self._waiting_for_him(),
            "live_file": live is not None,

            "door_problem": door_problem(s, st),

            "facts": facts,
        }

    def _activity_confirmed(self, live: dict | None, now: float | None) -> bool:
        requested = self._awaiting_start
        if requested is not None:
            return self._active_since(live, requested)
        if live and (time.time() if now is None else now) - live["updated"] <= LIVE_STALE_SECONDS:
            return self._active_since(live, 0)
        if live and live["state"] in ("stopped", "ended"):
            return False


        age = beat_age(self.s.data_dir, now)
        return bool(self.state.get("alive") and age is not None and 0 <= age < LOCK_LOOK_SECONDS)

    def facts(self, running: bool, held: bool) -> Optional[dict]:
        """The model's thinking, the model's machine, the model's internet (stopfacts), as last looked at: looked at
        again in a thread of its own at most every FACTS_SECONDS, so a slow or hung QEMU never
        holds up the window's answers. None until the first look is done, and None (looked at
        again at once) while the last look was made with another `running` or `held` than now:
        facts from before a stop are never shown beside the state after it (not:
        "stopped, the model's thinking only: the model's thinking running")."""
        with self._guard:
            seen_at, found, seen_with = self._facts_seen
            fresh = seen_with == (running, held)
            if (not fresh or time.monotonic() - seen_at > FACTS_SECONDS) and not self._facts_busy:
                self._facts_busy = True
                threading.Thread(target=self._look_at_facts, args=(running, held),
                                 daemon=True).start()
            return found if fresh else None

    def _look_at_facts(self, running: bool, held: bool) -> None:
        try:
            found = self.facts_now(running, held)
        except Exception as e:
            found = {"error": f"{type(e).__name__}: {e}"}
        with self._guard:
            self._facts_seen = (time.monotonic(), found, (running, held))
            self._facts_busy = False

    def facts_now(self, running: bool, held: bool) -> dict:
        """The three facts, looked at now. QEMU's state is asked through the window's own
        screen connection (view.sock), never the harness's or the scripts' socket; the model's internet
        by the quick look (the proxy recorded for the model's machine, then anything of the model's machine's
        Python listening)."""
        def ask(vm):
            if self.screen is None:
                return None, "the window has no connection to the model's machine"
            return self.screen.machine_status()
        facts = stopfacts.gather(self.s, thorough=False, lock=running, held=held, ask=ask)
        return {**facts.as_dict(), "all_stopped": facts.all_stopped}

    def _power(self) -> dict:
        """An emergency stop in force (its line), and a stop asked for ("clean" or "now")."""
        if not self.mode.live:
            return {"emergency": None, "stop": None}
        control = Control(self.s.control_dir)
        return {"emergency": control.emergency(), "stop": control.stop_request()}

    def _held(self) -> bool:
        if self.state.get("pc_held"):
            return True


        row = self.db.one("SELECT kind, text, meta FROM items WHERE source != ? ORDER BY id DESC "
                          "LIMIT 1", A.OWNER)
        return row is not None and row["kind"] == A.SYSTEM and SR.is_pc_hold(row["text"],
                                                                             row["meta"])

    def _overall(self, running: bool, pc_on: bool, held: bool,
                 first_step: Optional[float] = None) -> tuple[str, str]:
        st = self.state
        if not self.mode.live:
            return "finished", "a finished test run (read-only)"


        ended = st.get("ended_by_him") or end_mark(self.s)
        if ended:
            return "ended_by_him", (f"the model itself ended it at "
                                    f"{owner.ended_at(ended, self.s.shown_timezone)}")
        if not running and Control(self.s.control_dir).emergency():
            return "emergency_stopped", "emergency stop in force"
        stopped = st.get("stopped")
        if stopped:
            return "stopped_by_harness", f"stopped by the harness: {harmless(str(stopped))}"
        if not running:
            if st.get("alive"):

                if (self.s.data_dir / Path(checkpoint_load.WENT_BACK).name).is_file():
                    return "stopped", "stopped: a checkpoint was loaded"
                return self._unclean_end(st.get("heartbeat"))
            last = self.db.one("SELECT text FROM items WHERE kind=? AND source=? "
                               "ORDER BY id DESC LIMIT 1", A.SYSTEM, A.HARNESS)
            if last and is_at_once_record(last["text"]):

                return "stopped", "stopped at once"
            if last and last["text"] in (STOPPED_BY_HAND, *OLD_STOP_RECORDS):
                return "stopped_by_hand", "stopped by hand"
            if st.get("heartbeat") is None:
                return "never_started", "never started"
            return "stopped", "stopped"
        if first_step is not None:
            return "machine_down", "the model's machine not reachable"
        if pc_on:
            return "pc_in_use", ("PC in use: the model is stopped" if held
                                 else "PC in use: the model is about to stop")
        if st.get("outage_since") is not None:
            return "model_down", "waiting for the model"
        if st.get("unreachable_since") is not None:
            return "machine_down", "the model's machine not reachable"
        if not st.get("alive"):
            if self._taken_up() or Control(self.s.control_dir).emergency():
                return "ending", "stopping…"
            return "starting", "starting (waiting for the model's machine or the model server)"
        return "running", "running"

    def _taken_up(self) -> bool:
        """Whether the harness that holds the lock has already gone on with this run (`run_by`,
        harness/loop.py). Not marked alive any more, it is on its way out, not starting."""
        by = self.state.get("run_by")
        return bool(by) and identified(by) and read_record(self.s.data_dir / HARNESS_RECORD) == by

    def _unclean_end(self, heartbeat: Any) -> tuple[str, str]:
        """The log times the entry, not the stop. Its unnamed steps may concern other
        lives, and a stop during startup can leave an earlier run marked as running."""
        for line in reversed(_tail_lines(self.s.owner_log_path, OWNER_LOG_TAIL_BYTES)):
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(entry, dict) or entry.get("action") != "emergency_stop":
                continue
            ts = entry.get("ts")
            if type(ts) not in (int, float) or type(heartbeat) not in (int, float):
                break
            if not 0 < heartbeat < ts:
                break
            try:
                when = owner.fmt_ts(ts, self.s.shown_timezone)
            except (OSError, OverflowError, ValueError):
                break
            return "stopped", (
                "no harness lock at last check. Life still marked as running. "
                f"Emergency stop logged at {when}"
            )
        return "crashed", "stopped: it ended without stopping cleanly"

    def stop_work(self) -> dict:
        """Bound the preview. A command timeout is a limit, not an end time."""
        now = time.time()
        if not self.mode.live or not self.harness_alive():
            return {"now": now, "work": []}
        rows = self.db.rows(
            "SELECT name, input, extra, started_ts FROM tool_runs "
            "WHERE status='started' ORDER BY started_ts DESC LIMIT 6"
        )
        work = []
        for row in rows[:5]:
            name = row["name"]
            entry = {"name": harmless(name)}
            try:
                if name == "pause":
                    entry["until"] = float(json.loads(row["extra"])["until"])
                elif name == "shell":
                    args = json.loads(row["input"])
                    command, cut = clip(str(args["command"]), 160)
                    entry["command"] = harmless(command) + ("..." if cut else "")
                    seconds = int(args.get("timeout") or self.s.shell_timeout_seconds)
                    entry["limit"] = row["started_ts"] + seconds
            except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                pass
            work.append(entry)
        return {"now": now, "work": work, "more": len(rows) > len(work)}

    def _doing(self, running: bool, pc_on: bool, held: bool, live: Optional[dict],
               now: float, first_step: Optional[float] = None) -> dict:
        """What the model is doing now: from the harness's live state when it writes one,
        otherwise worked out from the archive."""
        if first_step is not None:
            return {"what": "machine_down", "words": "waiting for the model's machine before the "
                    "first step", "since": first_step, "from": "live"}
        if live:
            out = {"what": str(live.get("state", "")), "since": live.get("since"),
                   "until": live.get("until"), "from": "live"}
            if live.get("call"):
                out["call"] = harmless(str(live["call"]))
            if live.get("tool"):
                out["tool"] = harmless(str(live["tool"]))
                out["call_id"] = live.get("call_id")
            out["words"] = {"thinking": "thinking", "writing": "writing",
                            "tool": "running a tool", "waiting": "waiting for the next time line",
                            "processing": "reading what it was given",
                            "paused": "pausing", "stopped": "stopped",
                            "ended": "nothing: the model itself ended it",
                            "pc_in_use": "stopped while you use the PC",
                            "model_down": "waiting for the model",
                            "machine_down": "waiting for the model's machine",
                            "starting": "starting"}.get(out["what"], harmless(out["what"]))
            if out["what"] == "writing" and out.get("call"):
                out["words"] = f"writing an action: {out['call']}"
            return out
        if not running:
            return {"what": "stopped", "words": "nothing: the harness is not running"}
        st = self.state
        if pc_on:
            return {"what": "pc_in_use", "words": "stopped while you use the PC" if held
                    else "about to stop"}
        if st.get("outage_since") is not None:
            return {"what": "model_down", "words": "waiting for the model server",
                    "since": st.get("outage_since")}
        if st.get("unreachable_since") is not None:
            return {"what": "machine_down", "words": "waiting for the model's machine",
                    "since": st.get("unreachable_since")}
        call = self.db.one("SELECT ts, status FROM calls ORDER BY id DESC LIMIT 1")
        if call is not None and call["status"] == "reserved":
            return {"what": "writing", "words": "thinking or writing a reply", "since": call["ts"]}
        run = self.db.one(
            "SELECT name, started_ts, extra, tool_use_id FROM tool_runs "
            "WHERE status='started' ORDER BY started_ts DESC LIMIT 1"
        )
        if run is not None:
            if run["name"] == "pause":
                try:
                    until = float(json.loads(run["extra"] or "{}").get("until"))
                except (TypeError, ValueError):
                    until = None
                if until and until > now:
                    return {"what": "paused", "words": "pausing", "since": run["started_ts"],
                            "until": until}
            else:
                return {
                    "what": "tool",
                    "words": "running a tool",
                    "tool": harmless(run["name"]),
                    "since": run["started_ts"],
                    "call_id": run["tool_use_id"],
                }
        idle = st.get("idle_since")
        if idle is not None:
            return {"what": "waiting", "words": "waiting for the next time line", "since": idle,
                    "until": idle + self.s.idle_gap_seconds}
        if not st.get("alive"):
            return {"what": "starting", "words": "starting"}
        return {"what": "between", "words": "between steps"}

    def _speed(self) -> Optional[float]:
        rows = self.db.rows("SELECT tokens_per_second FROM calls WHERE status='settled' AND "
                            "tokens_per_second IS NOT NULL ORDER BY id DESC LIMIT 20")
        speeds = [r[0] for r in rows if r[0]]
        return round(statistics.median(speeds), 1) if speeds else None

    def _started(self) -> Optional[float]:
        """When the running harness started, from its newest health line."""
        for line in reversed(_tail_lines(self.s.data_dir / "health.jsonl", 8192)):
            try:
                d = json.loads(line)
                return float(d["ts"]) - float(d["harness_uptime_s"])
            except (ValueError, KeyError, TypeError):
                continue
        return None

    def _waiting_for_him(self) -> int:
        try:
            return mailbox.waiting_for_him(self.s, self.state)
        except OSError:
            return 0

    def alert(self) -> Optional[dict]:
        return self._alerts()["alert"]

    def _alerts(self) -> dict:
        """Keep the newest entries of each kind independently of long runs of notices."""
        path = self.s.data_dir / ALERT_FILE
        try:
            stat = path.stat()
        except OSError:
            key = None
        else:
            key = stat.st_mtime_ns, stat.st_size
        seen, stored = self._alert_cache
        if key is not None and key == seen:
            return stored
        heads = {"alert": None, "notice": None}
        earlier = {kind: [] for kind in heads}
        counts = dict.fromkeys(heads, 0)
        before = None
        note = ""
        while True:
            page = self.alert_history(before=before)
            note = note or page["history_note"]
            for kind in heads:
                rows = page[kind + "s"]
                counts[kind] += len(rows)
                if not heads[kind] and rows:
                    heads[kind] = rows.pop(0)
                keep = earlier[kind]
                keep.extend(rows[: EARLIER_ALERTS - len(keep)])
            before = page["before"]
            if not before:
                break
        for kind, head in heads.items():
            if head:
                head.update(
                    lines=counts[kind],
                    earlier=list(earlier[kind]),
                    key=f"{counts[kind]}:{head['ts']}:{head['text']}",
                )
        result = {**heads, "history_note": note}
        if not note:
            self._alert_cache = key, result
        return result

    def alert_history(self, since: int = 0, before: int | None = None) -> dict:
        """One page of complete lines, newest first. The cursor is a byte offset."""
        since_ts = self.db.value("SELECT ts FROM items WHERE id=?", since) if since else None
        page = {"alerts": [], "notices": [], "before": None, "history_note": ""}
        try:
            with (self.s.data_dir / ALERT_FILE).open("rb") as file:
                end = file.seek(0, 2)
                if before is not None:
                    if not 0 < before <= end:
                        raise OSError
                    file.seek(before - 1)
                    if file.read(1) != b"\n":
                        raise OSError
                    end = before
                start = max(0, end - TAIL_BYTES)
                file.seek(max(0, start - 1))
                if start and file.read(1) != b"\n":
                    file.readline(end - start)
                    if file.tell() == end:
                        page["history_note"] = "An entry exceeded one page and was omitted."
                        page["before"] = _preceding_line(file, start)
                        return page
                start = file.tell()
                data = file.read(end - start)
                if len(data) != end - start:
                    raise OSError
                page["before"] = start or None
        except FileNotFoundError:
            if before:
                page["history_note"] = "Earlier alerts are no longer available."
            return page
        except OSError:
            page["history_note"] = "Alert history could not be read."
            return page
        _history_lines(page, data, since_ts)
        return page

    def _mail_status(self) -> dict:
        """Use the same pending list for the conversation refresh and the unread badge."""
        if not self.mode.live:
            return {"mail_mark": "", "pending_out": [], "unread": 0}
        unread = sorted(mailbox.not_read(self.state))
        try:
            waiting = [
                (
                    p.name,
                    p.stat().st_mtime_ns,
                    mailbox.is_asked_now(self.s, p.name),
                    message_files.waiting(self, p, self.harness_alive())["files_state"],
                )
                for p in mailbox.waiting_mail(self.s, self.state)
            ]
        except OSError:
            waiting = []
        with self._guard:
            looked, newest = self._mail_seen
        last = self.last_id()
        if last > looked:
            query = (
                "SELECT id FROM items WHERE id > ? AND id <= ? AND kind IN (?, ?) "
                "ORDER BY id DESC LIMIT 1"
            )
            newest = self.db.value(query, looked, last, A.MAIL_IN, A.MAIL_OUT) or newest
            with self._guard:
                self._mail_seen = (last, newest)
        names, pending = self._unread_and_pending()
        told = self.state.get(mailbox.TOLD, {})
        return {
            "mail_mark": json.dumps([unread, waiting, newest, names, pending, told]),
            "pending_out": pending,
            "unread": len(names),
        }

    def _pending_out(self) -> list[int]:
        return [m["item"] for m in self.state.get(mailbox.UNPOSTED, [])]



    def unread(self, *, fresh: bool = False) -> list[str]:
        """Confirmed messages the owner has not read."""
        return self._unread_and_pending(fresh=fresh)[0]

    def _unread_and_pending(self, *, fresh: bool = False) -> tuple[list[str], list[int]]:


        names = mailbox.unread_names(self.s) if fresh else self._unread_files()
        pending = self._pending_out()
        if pending:
            hidden = set(pending)
            names = [name for name in names if _letter_item(name) not in hidden]
        return names, pending

    def _unread_files(self) -> list[str]:
        """Cache only the file list, including any still awaiting confirmation."""
        out_dir = self.s.mail_out_dir
        read_list = out_dir.parent / "read-by-owner.txt"
        key = tuple(p.stat().st_mtime_ns if p.exists() else 0 for p in (out_dir, read_list))
        with self._guard:
            if key != self._unread_cache[0]:
                self._unread_cache = (key, mailbox.unread_names(self.s))
            return list(self._unread_cache[1])

    def conversation(self, before: Optional[int] = None, limit: int = 100) -> dict:
        bound = "AND id < ?" if before else ""
        rows = self.db.rows(
            f"SELECT * FROM items WHERE kind IN (?, ?) {bound} ORDER BY id DESC LIMIT ?",
            A.MAIL_IN,
            A.MAIL_OUT,
            *([before] if before else []),
            limit + 1,
        )
        more = len(rows) > limit
        rows = rows[:limit]
        pictures = self._mail_pictures(rows)

        names = self._unread_files() if self.mode.live else []
        unread_ids = {_letter_item(name) for name in names}


        not_opened = mailbox.not_read(self.state)
        not_begun = self.state.get(mailbox.TOLD, {})
        direct = self.s.mail_direct
        ids = mailbox.message_ids(self.s) if self.mode.live else {}
        messages = []
        for r, d in zip(reversed(rows), self._items_out(reversed(rows), 10_000_000), strict=True):
            if d.get("delivery", "sent") != "sent":
                continue
            d["from"] = "him" if d["kind"] == A.MAIL_OUT else "you"
            d["unread"] = d["id"] in unread_ids
            d["picture_items"] = pictures.get(d["id"], [])
            if r["kind"] == A.MAIL_IN and _meta(r).get("post"):


                d["post"] = entry_of(str(_meta(r)["post"]))
            if r["kind"] == A.MAIL_IN:
                d["file"] = _meta(r).get("file")
                d["sent"] = None
                with suppress(TypeError, ValueError):
                    d["sent"] = mailbox.sent_at(d["file"])
                d["message_id"] = ids.get(d["file"])
                d["state"] = mailbox.state_of(
                    r["id"], shown=direct, unread=not_opened, not_begun=not_begun
                )
                d["opened"] = d["state"] == "read"
            messages.append(d)
        return {
            "messages": messages,
            "pending": self._pending() if not before else [],
            "more": more,
            "before": rows[-1]["id"] if more else None,
        }

    def _mail_pictures(self, rows) -> dict[int, list[int]]:
        ids = [r["id"] for r in rows if r["kind"] == A.MAIL_IN]
        found: dict[int, list[int]] = {}
        if ids:
            for row in self.db.rows(
                "SELECT id, json_extract(meta, '$.mail_item') AS parent FROM items "
                "WHERE id > ? AND kind=? AND source=? AND parent IN "
                "(SELECT value FROM json_each(?)) ORDER BY id",
                min(ids),
                A.PICTURE,
                A.OWNER,
                json.dumps(ids),
            ):
                found.setdefault(row["parent"], []).append(row["id"])
        return found

    def _pending(self) -> list[dict]:
        """Messages to the model that the loop has not taken in yet."""
        if not self.mode.live or not self.s.mail_in_dir.is_dir():
            return []
        out = []
        ids = mailbox.message_ids(self.s)
        kept, works = self._message_way() == "none", self.harness_alive()
        for p in mailbox.waiting_mail(self.s, self.state):
            try:
                raw = p.read_bytes()
                ts = p.stat().st_mtime
            except OSError:
                continue
            with suppress(ValueError):
                ts = mailbox.sent_at(p.name)
            text = raw.decode("utf-8", "replace").replace("\r\n", "\n")
            try:
                count = len(mailbox.mail_pictures(self.s, p))
            except OSError:
                count = None
            out.append({
                "name": p.name,
                "order": len(out) + 1,
                "ts": ts,
                "text": harmless(text),
                "picture_count": count,
                **message_files.waiting(self, p, works),
                "state": "kept" if kept else "waiting",
                "revision": mailbox.revision(raw),
                "message_id": ids.get(p.name),
                "now": mailbox.is_asked_now(self.s, p.name),
                "change": self._may_change(),
            })
        return out

    @contextmanager
    def _on_waiting(self):
        """Around one act on a message that waits: why it was not done, as the page is told it."""
        self._require_live()
        if not self._may_change():
            raise WindowError("In this run a message cannot be changed once it is sent.")
        if checkpoint_load.pending(self.folder):
            raise WindowError("A checkpoint is being loaded. Nothing was changed.")
        try:
            yield
        except mailbox.MailError as e:
            raise WindowError(str(e).replace("Nothing was sent.", "Nothing was changed.")) from None
        except (OSError, mailbox.NotWaiting) as e:
            if isinstance(e, OSError) or e.reason == "busy":
                raise WindowError(
                    "The run is busy. Nothing was changed. Try again.", status=503, reason="busy"
                ) from None
            now = {} if e.raw is None else {
                "revision": mailbox.revision(e.raw),
                "text": harmless(e.raw.decode("utf-8", "replace")),
            }
            words = {
                "delivered": "The model has this message already. Nothing was changed.",
                "taken_back": "This message was taken back already.",
                "changed": "This message was changed on another page. Nothing was changed.",
                "landed": "Its files are in the computer already, or may be, so it cannot be taken back.",
            }
            raise WindowError(words[e.reason], status=409, reason=e.reason, **now) from None

    def change_mail(self, name: str, mark: str, text: str) -> dict:
        message = text.strip("\n")
        with self._on_waiting():
            new = mailbox.change_mail(self.s, name, mark, message)
        owner.log_message(self.s, "mail_changed", name, text=message)
        return {"state": "waiting", "file": name, "revision": new, "chars": len(message)}

    def withdraw_mail(self, name: str, mark: str) -> dict:
        with self._on_waiting():
            text, pictures, files = mailbox.withdraw_mail(self.s, name, mark)
        owner.log_message(self.s, "mail_taken_back", name)
        return {
            "state": "taken_back", "file": name, "text": text, "pictures": pictures, "files": files,
        }

    def deliver_now(self, name: str, mark: str) -> dict:
        if not self.s.mail_direct:
            raise WindowError("Send now is not possible in this run.")
        with self._on_waiting():
            mailbox.deliver_now(self.s, name, mark)
        return {"state": "waiting", "now": True, "file": name, "revision": mark}

    def mark_seen(self, items: Any) -> int:
        """Note as read by the owner the model's messages the page has shown in full, by their
        item numbers (a message counts as read once it has been seen, as in a mail app); any
        other number is passed over. The owner's list only: nothing reaches the model."""
        self._require_live()
        if not isinstance(items, list) or len(items) > 10_000:
            raise WindowError("the messages seen are given as a list of item numbers")
        wanted = {i for i in items if isinstance(i, int) and not isinstance(i, bool)}
        with self._marking:
            names = [n for n in self.unread(fresh=True) if _letter_item(n) in wanted]
            mailbox.mark_read(self.s, names)
        return len(names)

    def compose(self, text: str, attachment: Optional[dict] = None) -> dict:
        """The message exactly as the model will see it, and what is wrong with it, if anything."""
        text = text or ""
        message, problem = text.strip("\n"), ""
        if attachment:
            name = _one_line(Path(str(attachment.get("name") or "file.txt")).name, 120) or "file.txt"
            content = str(attachment.get("text") or "")
            problem = _binary_problem(content)
            content = content.replace("\r\n", "\n").lstrip("\ufeff").rstrip()
            block = (f"[text file: {name}, {len(content):,} characters]\n{content}\n"
                     f"[end of {name}]")
            message = f"{message}\n\n{block}" if message.strip() else block
        limit = self.message_limit()
        if not problem and len(message) > limit:
            problem = (f"This message would be {len(message):,} characters; at most {limit:,} "
                       f"can be sent at once. Make it shorter or send it in parts.")
        return {"message": harmless(message), "chars": len(message), "limit": limit,
                "problem": problem, "_raw": message}

    def send(self, text: str, attachment: Optional[dict] = None,
             pictures: Optional[list[dict]] = None, now: Optional[float] = None, *,
             message_id: Optional[str] = None, at_once: bool = False,
             files: Optional[str] = None) -> dict:
        """Send a message to the model through the owner's own send function. `message_id`: the
        page's own name for it. Sent again under it, it is answered and not sent twice.
        `at_once`: "Send now". `files`: the batch of files that goes with it (mail_files.Uploads)."""
        self._require_live()
        if self._messages_disabled():
            raise WindowError(owner.MESSAGES_DISABLED)
        composed = self.compose(text, attachment)
        if composed["problem"]:
            raise WindowError(composed["problem"])
        message = composed["_raw"]
        if not message.strip() and not pictures and files is None:
            raise WindowError("The message is empty. Nothing was sent.")
        if at_once and self._message_way() != "direct":
            raise WindowError("Send now is not possible in this run. Nothing was sent.")
        now = time.time() if now is None else now
        receipt = {"chars": len(message), "pictures": len(pictures or []), "message_id": message_id}
        how: dict[str, Any] = {"at_once": True} if at_once else {}
        with self._sending, mailbox.send_warnings() as warnings, ExitStack() as held:
            try:
                if message_id is not None:
                    if before := mailbox.sent_as(self.s, message_id):
                        return receipt | self._sent_before(*before)
                    how["named"] = partial(mailbox.name_message, self.s, message_id=message_id)
                if files is not None:
                    how["files"] = held.enter_context(message_files.uploads(self).going(files))
                if pictures:
                    path = self._send_with_pictures(message, pictures, now, **how)
                else:
                    path = owner.send_mail(self.s, message, now, **how)
            except (owner.OwnerError, mailbox.MailError) as e:
                raise WindowError(str(e)) from None
            except FilesRefused as e:
                raise WindowError(str(e), reason=e.reason) from None
            except mailbox.PublicationUnconfirmed:
                raise WindowError(
                    "It is not known whether this was sent.", status=500, reason="unconfirmed"
                ) from None
        kept = not (self.s.mailbox or self.s.post_program)
        said = [owner.NOT_DELIVERED, *warnings] if kept else warnings
        receipt |= {
            "sent": now,
            "file": path.name,
            "state": "kept" if kept else "waiting",
            "revision": mailbox.revision(message.encode("utf-8")),
            "again": False,
        }
        if said:
            receipt["not_delivered"] = " ".join(said)
        if warnings:
            receipt["warning"] = True
        return receipt

    def _sent_before(self, name: str, place: str) -> dict:
        """The receipt of a message that was sent already: what became of it since."""
        found = {"sent": mailbox.sent_at(name), "file": name, "again": True, "revision": None}
        row = self.db.one(
            "SELECT id FROM items WHERE kind=? AND json_extract(meta, '$.file')=? "
            "ORDER BY id DESC LIMIT 1", A.MAIL_IN, name)
        if row is not None:
            unread = mailbox.not_read(self.state)
            found["state"] = mailbox.state_of(
                row["id"], shown=self.s.mail_direct,
                unread=unread, not_begun=self.state.get(mailbox.TOLD, {}))
        elif place == "taken_back":
            found["state"] = place
        else:
            found["state"] = "kept" if self._message_way() == "none" else "waiting"
            with suppress(OSError):
                found["revision"] = mailbox.revision((self.s.mail_in_dir / name).read_bytes())
        return found

    def _send_with_pictures(
        self, message: str, pictures: list[dict], now: float, **how
    ) -> Any:
        if not self.pictures_supported():
            raise WindowError("Pictures cannot be sent yet. Picture delivery is unavailable.")
        if len(pictures) > PICTURE_MAX:
            raise WindowError(f"At most {PICTURE_MAX} pictures go in one message.")
        folder = Path(tempfile.mkdtemp(prefix="window-pictures-"))
        try:
            paths = []
            for n, pic in enumerate(pictures, 1):
                data, suffix = _picture_bytes(pic)
                path = folder / f"picture-{n}{suffix}"
                path.write_bytes(data)
                paths.append(path)
            return owner.send_mail(self.s, message, now, pictures=paths, **how)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def set_pc(self, on: bool) -> dict:
        """The PC switch, through the owner's own function."""
        self._require_live()
        owner.set_pc(self.s, on)
        return {"on": Control(self.s.control_dir).pc_in_use()}

    def _at_work(self) -> bool:
        """Whether the run is running, or its supervisor may start it again. Looked at now."""
        with self._guard:
            self._lock_seen = (float("-inf"), False)
        if self.harness_alive():
            return True
        record = read_record(self.s.data_dir / SUPERVISOR_RECORD)
        return identified(record) and is_ours(record["pid"], record["created"], PYTHON_PROGRAMS)

    def _goes_on(self, seconds: float) -> bool:
        """Whether the run is still at work after `seconds`: a start can find itself refused."""
        end = time.monotonic() + seconds
        while self._at_work():
            if time.monotonic() >= end:
                return True
            time.sleep(0.1)
        return False

    def stop_model(self) -> dict:
        """Unload the model of a run that is running or just starting: the PC switch on. The run
        itself, its commands and its machine go on. A run that is not running gets no switch, which
        would hold its next start. A start under way that shows no sign of itself yet is met by
        counting a stop: it is refused, unless it is past that check. Then it holds the life's lock,
        and gets the switch as any running one."""
        self._require_live()
        _stops.append(time.time())
        control = Control(self.s.control_dir)
        held, settled = control.pc_in_use(), self._at_work()
        counted = settled or control.count_stop()
        if settled or self._at_work():
            owner.set_pc(self.s, True)
            if self._goes_on(0 if settled else START_SETTLES_SECONDS):
                return {"done": True, "ok": True, "lines": ["The model is asked to stop."]}
            if not held:
                owner.set_pc(self.s, False)
        elif not counted:
            raise WindowError(
                "The run is not running, but a start under way could not be ruled out: the stop "
                "could not be counted. Try again."
            )
        held = control.pc_in_use()
        words = (
            "This run is not running. Its model was already held and stays held until Start."
            if held
            else "This run is not running, so its model was not held."
        )
        if not settled:
            words += " A start already under way, if there was one, is called off."
        return {"done": True, "ok": False, "running": False, "held": held, "lines": [words]}




    def _emergency_pending(self):
        return any(
            running is None or running[0].poll() is None for running in self._emergencies.values()
        )

    def _check_start(self):
        emergency = getattr(self, "_emergency", None)
        if self._emergency_pending() or (emergency is not None and emergency[0].poll() is None):
            raise WindowError(
                "The emergency stop started from this window has not finished "
                "yet: start the model once it has.",
                calm=True,
            )
        return next(reversed(self._emergencies), None)

    def _start_refusal(self):
        return start_refused(self.folder, rights=self.s.world == "vm")

    def power_start(
        self, wait: float = START_ANSWER_SECONDS, *, wanted: Callable[[], bool] = lambda: True
    ) -> dict:
        """Start / continue: `Start the model.cmd` for this life in the background. Its answer
        waits up to `wait` seconds, then says how the start goes (`power_start_progress`).
        `wanted`: asked once the stop counts are read, so that a stop is either seen by it or
        counted after them. It is the owner's own start, so it takes back an earlier "Only stop
        thinking". What starts again by itself (harness/supervise.py) does not come this way and
        leaves that switch alone."""
        self._require_live()
        if self.no_run:
            raise WindowError(NONE_OPEN, calm=True)
        with self._power_lock:
            previous = self._check_start()
        vm = VmPaths.for_life(self.s)
        began = generation_token(self.s, vm)
        if began is None:
            raise WindowError("The stop counts could not be read, so the model was not started.")
        if not wanted():
            raise WindowError(YOU_STOPPED, called_off=True)
        if self.harness_alive():
            raise WindowError(
                "The life lock is unavailable. The model may be starting or already running.",
                calm=True,
            )
        refused = refused_because_ended(self.s, self.folder)
        if refused and not Control(self.s.control_dir).emergency():


            raise WindowError(refused[0].upper() + refused[1:])


        refused = self._start_refusal()
        if refused:
            raise WindowError(refused)


        under_way = startwindow.stopping(vm)
        if under_way is not None:
            raise WindowError(f"The model's machine is being shut down "
                              f"({startwindow.stopping_words(under_way, self.s)}), so the model was "
                              f"not started. Start it once that stop has ended.", calm=True)
        if vm and (not vm.scripts or place_doubt(vm)):
            raise WindowError("The machine folder does not match this window's launcher.")
        command = start_command(PROJECT / "Start the model.cmd", self.folder, began)
        with self._power_lock:
            if previous != self._check_start():
                raise WindowError(YOU_STOPPED, called_off=True)


        if Control(self.s.control_dir).pc_in_use():
            owner.set_pc(self.s, False)
        requested = time.time()
        if self.approval_session is None:
            proc, output = launch(command, start=True)
        else:
            try:
                proc, output = self.approval_session.launch(
                    lambda locator: launch(command, start=True, locator=locator)
                )
            except Exception:
                raise WindowError("The local approval session could not start.") from None
        if self._track_command:
            self._track_command(proc)
        self._awaiting_start = requested
        self._start_counts = began
        self._start = (proc, time.monotonic(), output, requested)
        end = time.monotonic() + wait
        while proc is not None and proc.poll() is None and time.monotonic() < end \
                and not self.harness_alive():
            time.sleep(0.2)
        return {"started": True, **self.power_start_progress()}

    def _start_under_way(self) -> bool:
        """Whether a start that this window made is still on its way to the life's lock: its launch
        runs, and no stop of any kind was made since."""
        started = getattr(self, "_start", None)
        if started is None or self._awaiting_start != started[3]:
            return False
        proc = started[0]
        return (proc is not None and proc.poll() is None
                and generation_token(self.s, VmPaths.for_life(self.s)) == self._start_counts)

    def _waits_for(self) -> str:
        """What a start under way waits for: how far its launch says the model's machine is."""
        said = start_output(self._start[2])
        if any(line.startswith(start_watch.FAILED) for line in said):
            return "the model's machine to be shut down, because the start failed"
        on = ", which is on and still starting up" if start_watch.ON in said else ""
        return "the model's machine" + on

    def allow_start(self) -> dict:
        """"Allow this run to start again", after the harness stopped it: the owner's
        `--clear-alert` without running anything."""
        self._require_live()
        with self._power_lock:
            self._check_start()
        if self._start_under_way():
            raise WindowError("A start is still under way. Try again once it has ended.")
        try:
            clear_stop.clear(self.folder)
        except clear_stop.Refused as refused:
            raise WindowError(str(refused)) from None
        return {"allowed": True}

    def _start_failed(self, lines: list[str], hangs: int = 0) -> dict:
        """A start that is over and did not work, or hangs (`hangs`: for so many minutes): in plain
        words what happened and what to press. The emergency stop ends every run on the PC, so it
        is named only where this run's own machine came up and was left on, or its launch hangs.
        What the launch said stays in `lines`, which the page shows under Details."""
        said = "\n".join(lines)
        clear = "Press Emergency stop (it ends all runs on this PC) to clear what is left, then Start. "
        vm = self.s.world == "vm"
        seen = [line for line in lines if line.startswith(start_watch.FAILED)]
        if seen:
            words = seen[-1].removeprefix(start_watch.FAILED)
            words = words[0].upper() + words[1:].rstrip() + " "
            if start_watch.SLOW not in seen[-1] + " ":
                words += "Press Start to try again. " if start_watch.OFF_AGAIN in lines else clear
        elif re.search(r"The machine of [^\n]+ is still ", said):
            words = "The model did not start: another run's machine is still on. Shut down that machine, then Start. "
        elif re.search(r"ssh did not answer|the machine stopped:", said) and vm:
            words = "The model's machine did not come up. " + clear
        elif hangs:
            words = f"The model has not started after {hangs} minutes. " + (clear if vm else "")
        else:
            words = "The model did not start. "
        return {"done": True, "ok": False, "lines": lines, "plain": words + "Details say why."}

    def power_start_progress(self) -> dict:
        """Report the launch separately from confirmed model activity."""
        running = getattr(self, "_start", None)
        if running is None:
            return {"done": True, "ok": False, "lines": ["No start was made from this window."]}
        proc, began, output, requested = running
        pid = getattr(proc, "pid", None)
        head = "Background start" + (f" (process {pid})." if pid else ".")
        code = proc.poll() if proc is not None else None
        locked = self.harness_alive()
        live = self.live_state() if locked and code is None else None
        if self._active_since(live, requested):
            return {
                "done": True,
                "ok": True,
                "lines": [head, "The model is running: its harness has taken the life up."],
            }
        if locked and self._held_since(requested):
            return {
                "done": True,
                "ok": True,
                "lines": [head, "The run has started. Its thinking is stopped until Start."],
            }
        lines = [head, *start_output(output)]
        if locked:
            done = code is not None or time.monotonic() - began > START_WATCH_SECONDS
            reason = (
                f"The launch command ended (exit code {code}). "
                if code is not None
                else ("The start check timed out. " if done else "")
            )
            answer = {
                "done": done,
                "ok": False,
                "lines": lines
                + [reason + "The life lock is unavailable. Model activity is not confirmed."],
            }
            if done and self._called_off():
                return self._start_called_off(answer["lines"], requested)
            if done:
                answer["plain"] = "It is not confirmed that the model started. Stop ends it; Details say more."
            return answer
        if code is not None and self.state.get("stopped"):
            return {"done": True, "ok": False, "see": "alerts",
                    "lines": lines + [f"The launch command ended (exit code {code}). Model activity was not confirmed."],
                    "plain": "The harness stopped this run itself, and it stays stopped until you allow "
                             "it. Open Alerts: it says why and what to do."}


        failed = any(line.startswith(start_watch.FAILED) for line in lines)
        if not failed and self._called_off():
            return self._start_called_off(lines, requested)
        if code is not None:
            return self._start_failed(
                lines + [f"The launch command ended (exit code {code}). Model activity was not confirmed."])
        if time.monotonic() - began > START_WATCH_SECONDS:
            minutes = START_WATCH_SECONDS // 60
            return self._start_failed(
                lines + [f"The model is still not running {minutes} minutes after Start. The launch command is still running."],
                minutes)
        return {
            "done": False,
            "ok": False,
            "lines": lines
            + ["(The model is not running yet. This is looked at again every few seconds.)"],
        }

    @staticmethod
    def _start_called_off(lines: list[str], requested: float) -> dict:
        """No fault of the start, so the page says it calmly."""
        words = YOU_STOPPED if any(when >= requested for when in _stops) else WAS_STOPPED
        return {"done": True, "ok": False, "called_off": True, "plain": words,
                "lines": lines + ["A stop was asked for since this start."]}

    def _active_since(self, live: dict | None, requested: float) -> bool:


        active = bool(
            live
            and live.get("state") in ACTIVE_STATES
            and live["updated"] >= requested
            and self.state.get("alive")
            and (self.state.get("heartbeat") or 0) >= requested
        )
        if active and getattr(self, "_awaiting_start", None) == requested:
            self._awaiting_start = None
        return active

    def _held_since(self, requested: float) -> bool:
        """Whether the harness has taken the run up since then and "Only stop thinking" holds it.
        Its heartbeat is asked, not the live file, which is written once when the hold begins."""
        held = bool(
            self.state.get("alive")
            and (self.state.get("heartbeat") or 0) >= requested
            and Control(self.s.control_dir).pc_in_use()
        )
        if held and getattr(self, "_awaiting_start", None) == requested:
            self._awaiting_start = None
        return held

    def _called_off(self) -> bool:
        """Whether a stop of any kind was counted since this window's start."""
        given = getattr(self, "_start_counts", None)
        now = generation_token(self.s, VmPaths.for_life(self.s)) if given else None
        return now is not None and now != given

    def power_stop(
        self, machine: bool = False, wait: float = STOP_ANSWER_SECONDS, *, for_start: bool = False
    ) -> dict:
        """Stop gently: `owner … stop` (`--with-machine`), which waits for the model, started on its
        own (never ended by the window), its output to a file; its answer waits up to `wait`
        seconds, then `power_stop_progress` shows what it says, and whether it worked (its
        exit code), until it has finished. `for_start`: it makes room for the run that is started
        next, so it is not counted as a stop the owner asked for."""
        self._require_live()
        if not for_start:
            _stops.append(time.time())
        command = [sys.executable, "-m", "harness.owner", "--life", str(self.folder), "stop"]

        if machine and self.s.world == "vm":
            command.append("--with-machine")
        operation = start_detached(command, self.s.data_dir / STOP_OUTPUT)
        self._stop = operation
        if self._track_command:
            self._track_command(operation[0])
        return self._wait_and_show("_stop", wait, "stop")

    def power_stop_progress(self) -> dict:
        return self._progress("_stop", "stop")

    def power_emergency(self, wait: float = EMERGENCY_WAIT_SECONDS) -> dict:
        """The emergency stop as Emergency stop.cmd runs it (`start_runner`: the Python stop,
        and the fallback when it is needed), started on its own and never ended by the window:
        its answer waits up to `wait` seconds; if it has not finished by then, the answer says
        its outcome is not known yet, and `power_emergency_progress` goes on showing what it
        says until it has. It is started even when no file can be made for what it says (then
        only its outcome is shown; ALERT.txt has its line)."""
        self._require_live()
        _stops.append(time.time())
        end = time.monotonic() + wait
        operation = secrets.token_hex(12)
        with self._power_lock:
            if not self._emergency_pending():
                self._emergencies.clear()
            self._emergencies[operation] = None
        output = self.s.data_dir / f"{operation}-{EMERGENCY_OUTPUT}"
        running = start_runner(self.folder, output)
        with self._power_lock:
            self._emergencies[operation] = running
            self._emergency = self._emergencies[next(reversed(self._emergencies))]
        proc = running[0]
        if isinstance(proc, _Emergency):
            try:


                threading.Thread(target=proc.watch, daemon=True).start()
            except RuntimeError:
                proc.watch()
        while proc.poll() is None and time.monotonic() < end:
            if isinstance(proc, _Emergency) and proc.uncertain:
                break
            time.sleep(0.2)
        return self.power_emergency_progress()

    def power_emergency_progress(self) -> dict:
        """What the emergency stop the window started has said so far; `done` once it has
        ended (then `ok` is its outcome); before that its outcome is not known."""
        with self._power_lock:
            group = tuple(self._emergencies.items())
        if not group:
            return self._progress("_emergency", "emergency stop")
        lines = []
        done = ok = True
        for operation, running in group:
            if len(group) > 1:
                lines.append(f"Emergency stop {operation}")
            if running is None:
                done = ok = False
                lines.append("The emergency stop is starting. Its outcome is unknown.")
                continue
            info = self._show_progress(running, "emergency stop")
            done = done and info["done"]
            ok = ok and info["ok"]
            lines.extend(info["lines"])
        return {"done": done, "ok": ok, "lines": lines, "operation": group[-1][0]}

    def _wait_and_show(self, which: str, wait: float, what: str) -> dict:
        end = time.monotonic() + wait
        while getattr(self, which)[0].poll() is None and time.monotonic() < end:
            time.sleep(0.2)
        return self._progress(which, what)

    def _progress(self, which: str, what: str) -> dict:
        running = getattr(self, which, None)
        return self._show_progress(running, what)

    @staticmethod
    def _show_progress(running, what: str) -> dict:
        if running is None:
            return {
                "done": True,
                "ok": False,
                "lines": [f"No {what} was started from this window."],
            }
        proc, output = running
        code = proc.poll()
        try:
            out = output.read_bytes().decode("utf-8", "replace") if output else ""
        except OSError:
            out = f"(The {what} output could not be read.)"
        lines = harmless(out).splitlines()
        if output is None:
            lines.append(
                f"(No file could be made for what the {what} says, so only its outcome "
                f"is shown here.)"
            )
        if isinstance(proc, _Emergency) and proc.uncertain:
            lines.append("The worker's final result is unknown. Start remains blocked.")
        elif code is None:
            lines.append(
                f"(The {what} has not finished yet, so its outcome is not known yet; it "
                f"goes on, and what it says is shown here as it comes.)"
            )
        elif code != 0:
            lines.append(
                f"(The {what} ended with exit code {code}: not everything worked; the "
                f"lines above say what.)"
            )
        return {"done": code is not None, "ok": code == 0, "lines": lines}

    def _require_live(self) -> None:
        if not self.mode.live:
            raise WindowError("This is a finished test life: it is only for looking. "
                              "Nothing can be sent or switched.")



    def notes_versions(self) -> list[dict]:
        rows = self.db.rows("SELECT id, ts, context_no, via, chars, added, removed, large_deletion, "
                            "item_id FROM notes_versions ORDER BY id")
        return [{**dict(r), "who": _who_changed(r["via"])} for r in rows]

    def notes_text(self, version: int) -> dict:
        row = self.db.one("SELECT id, ts, text, chars FROM notes_versions WHERE id=?", version)
        if row is None:
            raise WindowError(f"There is no version {version}.")
        return {"id": row["id"], "ts": row["ts"], "chars": row["chars"], "text": harmless(row["text"])}

    def notes_diff(self, a: int, b: int) -> list[list[str]]:
        old, new = self.notes_text(a)["text"], self.notes_text(b)["text"]
        out = []
        for line in difflib.ndiff(old.splitlines(), new.splitlines()):
            mark = line[:1]
            if mark in ("+", "-", " "):
                out.append([mark, line[2:]])
        return out

    def journal(self) -> list[dict]:
        rows = self.db.rows("SELECT id, ts, context_no, first_item, last_item, item_id, edit_of, text "
                            "FROM journal ORDER BY id DESC")
        return [{**dict(r), "text": harmless(r["text"])} for r in rows]

    def alarms(self) -> list[dict]:
        rows = self.db.rows("SELECT id, due_ts, note, set_ts, fired_ts FROM alarms ORDER BY due_ts DESC")
        return [{**dict(r), "note": harmless(r["note"])} for r in rows]

    def health(self, points: int = 400) -> dict:
        """The health history. `gap_after`: between two points of a chart further apart than this
        many seconds, readings are missing, even where other numbers were sampled."""
        out = self._health_report(points)
        every = max(self.s.health_every_seconds, health_details.SHORTEST_INTERVAL)
        after = every * health_details.INTERVALS
        if out["coverage"]["thinned"]:

            after *= 2 * math.ceil(out["coverage"]["samples"] / max(1, (points - 2) // 2))
        return {**out, "gap_after": after}

    def _health_report(self, points: int = 400) -> dict:
        return health_details.report(
            self.s.data_dir / "health.jsonl",
            now=time.time(),
            every=self.s.health_every_seconds,
            points=points,
            zone=self.s.shown_timezone,

            own=getattr(self, "application", None) is not None,
        )



    def _details(self, read: Any, *args: Any, **options: Any) -> Any:
        """One report, on a connection of its own that ends with it."""
        if self.db.waiting:
            return {"waiting": True}
        conn = self.db.connection()
        try:
            return _for_page(read(conn, *args, **options))
        except ValueError as e:
            raise WindowError(str(e)) from None
        finally:
            conn.close()

    def contexts(self, before: int | None = None) -> dict:
        return self._details(contexts.page, before=before)

    def handover(self, no: int) -> dict:
        """The text a context saved and the opening the next one was shown."""
        found = self._details(contexts.handover, no)
        if found is None:
            raise WindowError(f"There is no context {no}.")
        return found

    def timeline(self, after: int = 0, before: int | None = None) -> dict:
        return self._details(timeline.page, after=after, before=before)

    def events_since(self, item: int) -> dict:
        return self._details(timeline.since, item)

    def diagnostics(self) -> dict:
        return self._details(diagnostics.report)

    def runs(self, before: int | None = None) -> dict:
        return self._details(diagnostics.runs, before=before)

    def setups(self, before: int | None = None) -> dict:
        return self._details(diagnostics.setups, before=before)

    def private_export(self) -> Any:
        """The operator export as an open temporary file, which closing removes. It is made whole
        first: the read of the archive then never lasts as long as a slow download."""
        if self.db.waiting:
            raise WindowError("Nothing is recorded yet.")
        try:
            health = self._health_report()
        except OSError:
            health = None
        with ExitStack() as made:
            file = made.enter_context(tempfile.SpooledTemporaryFile(max_size=EXPORT_IN_MEMORY))
            conn = self.db.connection()
            try:
                for piece in exports.operator(conn, now=time.time(), health=health):
                    file.write(piece.encode())
            finally:
                conn.close()
            made.pop_all()
        return file

    def stats(self, fresh: bool = False) -> dict:
        """harness.stats, on a connection of its own. It reads the whole archive,
        so it is worked out only when asked for, and kept for a while."""
        if self.db.waiting:
            return {"text": "No activity yet.", "at": time.time()}
        with self._guard:
            at, kept = self._stats_cache
        if kept is not None and not fresh and time.time() - at < STATS_KEEP_SECONDS:
            return kept
        conn = self.db.connection()
        try:
            data = harness_stats.summary(conn)
        finally:
            conn.close()
        out = {"text": harmless(harness_stats.render(data, self.s.shown_timezone)),
               "at": time.time()}
        with self._guard:
            self._stats_cache = (out["at"], out)
        return out

    def host_log(self, lines: int = 300) -> list[str]:
        return [harmless(x) for x in _tail_lines(self.s.host_log_path, TAIL_BYTES)[-lines:]]

    def egress_dir(self) -> Path:
        return Path(self.s.vm_qmp_address).parent.parent / "logs" / "egress"

    def egress(self, host: str = "", limit: int = 300, *, paged=False, before="") -> dict:
        """Merge this run's recent records by day, with the moments its internet was switched. A
        paged search can continue into earlier days without scanning every file on each
        keypress."""
        page = {"records": [], "note": "", "folder": "", "before": None}
        if not self.mode.live or self.s.world != "vm":
            return page
        folder = self.egress_dir()
        page["folder"] = str(folder)
        never = self.db.waiting or self.state.get("heartbeat") is None
        try:
            days = _connection_days(folder, before)
        except FileNotFoundError:
            if never:
                page["nothing_yet"] = True
                return page
            page["note"] = "The connection folder could not be read."
            return page
        except OSError:
            page["note"] = "The connection folder could not be read."
            return page
        host = host.strip().lower()
        run = self.s.data_dir.parent
        switched = {} if host else _switched(run, before)
        days = dict(sorted({**dict.fromkeys(switched, []), **days}.items(), reverse=True))
        began = self.db.value("SELECT ts FROM items ORDER BY id LIMIT 1", default=None)
        mine = _of_this_run(contacts.run_tag(self.s), began)
        records = page["records"]
        notes: set[str] = set()
        cut_days = []
        for i, day in enumerate(days):
            rows = _day_rows(day, days[day], (mine, host), cut_days, notes)
            rows = sorted(rows + switched.get(day, []), key=lambda r: r["time"], reverse=True)
            records.extend(rows)
            more = i + 1 < len(days)
            if len(records) >= limit:
                if len(records) > limit or more:
                    notes.add(f"Only the newest {limit} rows are shown; older ones are left out.")
                break
            if paged and i + 1 >= EGRESS_DAYS and more:
                page["before"] = day
                notes.add("Earlier days have not been searched.")
                break
        if cut_days:
            notes.add(
                f"Only the last {EGRESS_TAIL_BYTES // 1048576} MB of each day's file is read, "
                f"so older records are left out for: {', '.join(cut_days)}."
            )
        page["records"] = records[:limit]
        page["note"] = " ".join(sorted(notes))
        if never and not records and not notes and not host:
            page["nothing_yet"] = True
        return page

    def away(self, since_item: int, before: int | None = None) -> dict:
        """What happened after item `since_item`: counts by group, new contexts,
        mail, alerts, guard stops and stops, each with an item to jump to."""
        since_ts = self.db.value("SELECT ts FROM items WHERE id=?", since_item, default=0.0)
        counts = {}
        for key, (_, cond) in GROUPS.items():
            row = self.db.one(
                f"SELECT COUNT(*) AS n, MIN(id) AS first FROM items WHERE id > ? AND {cond}",
                since_item,
            )
            if row and row["n"]:
                counts[key] = {"n": row["n"], "first": row["first"]}
        contexts = [
            dict(r)
            for r in self.db.rows(

                "SELECT * FROM (SELECT no, COALESCE(first_item, (SELECT MIN(id) FROM items "
                "WHERE context_no=contexts.no)) AS first_item, started_ts FROM contexts) "
                "WHERE first_item > ? ORDER BY no",
                since_item,
            )
        ]
        guard = self.db.one(
            "SELECT COUNT(*) AS n, MIN(first_item) AS first FROM guard_log WHERE ts > ?", since_ts
        ) or {"n": 0, "first": None}


        rows = self.db.rows(
            "SELECT id, ts, text, meta FROM items WHERE id > ? AND (? IS NULL OR id < ?) "
            "AND kind=? AND source=? AND "
            "(text IN (?, ?, ?, ?, ?) OR text LIKE 'stopped: %' OR text LIKE ? OR "
            "json_extract(meta, '$.phase') IN "
            "(?, ?) AND json_extract(meta, '$.stop') IN (?, ?, ?)) ORDER BY id DESC LIMIT ?",
            since_item,
            before,
            before,
            A.SYSTEM,
            A.HARNESS,
            PC_HELD,
            STOPPED_BY_HAND,
            OLD_STOP_RECORDS[0],
            STOPPED_AT_ONCE,
            UNCLEAN_RESTART,
            AT_ONCE_BEGINS + "%",
            SR.BEGAN,
            SR.RESTARTED,
            SR.PC,
            SR.CRASH,
            SR.SELF,
            STOP_PAGE + 1,
        )
        cursor = rows[STOP_PAGE - 1]["id"] if len(rows) > STOP_PAGE else None
        stops = [
            {"id": r["id"], "ts": r["ts"], "text": harmless(SR.reason_of(r["text"], r["meta"]))}
            for r in reversed(rows[:STOP_PAGE])
            if r["text"] in (STOPPED_BY_HAND, OLD_STOP_RECORDS[0])
            or is_at_once_record(r["text"])
            or SR.kind_of(r["text"], r["meta"])
            in ((SR.PC, SR.BEGAN), (SR.CRASH, SR.RESTARTED), (SR.SELF, SR.BEGAN))
        ]
        history = self.alert_history(since_item)
        return {
            "since": since_item,
            "since_ts": since_ts,
            "last": self.last_id(),
            "counts": counts,
            "contexts": contexts,
            "guard": {"n": guard["n"], "first": guard["first"]},
            "stops": stops,
            "before": cursor,
            "alerts_before": history.pop("before"),
            **history,
        }

    def live_reply(self, reply: str = "", start: int = 0, live: Optional[dict] = None,
                   looked: bool = False) -> dict:
        """What was added to the reply being written since byte `start` of live-reply.jsonl
        (`reply`: the name of the reply the caller has; another one is sent from its start).
        `live`: the live state the caller read just now (`looked`), else read here.
        A harness that does not write that file: the end of the reply, from live.json ("tail").
        "over": whether the caller's reply is known to be over. Hearing nothing of it is not that."""
        if not looked:
            live = self.live_state() if self.mode.live else None
        now = time.time_ns() // 1_000_000
        going = bool(live) and live.get("state") in ("thinking", "writing")
        out: dict[str, Any] = {"now": now, "live": going, "reply": None,
                               "state": live.get("state") if live else None,
                               "over": bool(live) and not going or not self.harness_alive()}
        found = _read_reply(self.s.data_dir / REPLY_FILE, reply, start, now) if live else None
        tail = going and not live.get("reply") and (live.get("thinking") or live.get("answer"))
        if found:


            writing = not found["ended"] and (going and live.get("reply") == found["reply"]
                                              or found["began"] > live["updated"])
            if writing or (found["reply"] == reply and not tail):
                return {**out, **found, "live": writing, "over": not writing and (out["over"] or found["ended"])}
        if tail:
            return {**out, "reply": f"since {live.get('since')}", "tail": {
                "thinking": harmless(str(live.get("thinking", ""))),
                "text": harmless(str(live.get("answer", "")))}}
        if reply and not out["over"]:
            name = _reply_name(self.s.data_dir / REPLY_FILE)
            out["over"] = name is not None and (name != reply or _reply_open(self.s.data_dir / REPLY_FILE) is None)
        return out

    def poll(self, after: int, groups: Optional[list[str]] = None) -> dict:
        """The one cheap request a second: anything new since item `after`?"""
        last = self.last_id()
        items = self.items_after(after, groups) if last > after else []
        return {"last": last, "items": items, "more": bool(items) and len(items) >= NEW_ITEMS,
                "status": self.status()}

    def settings_changed(self) -> None:
        """The program itself has just written this run's settings anew."""
        self.s = life_settings(self.folder, **({"reach": False} if self.application else {}))

    def went_back(self) -> None:
        """The run is an older one now (a checkpoint was loaded): what was remembered of it goes."""
        self.s = life_settings(self.folder, **({"reach": False} if self.application else {}))
        self._alert_cache = (None, None)
        self._unread_cache = (None, [])
        self._mail_seen = (0, None)
        self._stats_cache = (0.0, None)
        self._facts_seen = (-FACTS_SECONDS - 1.0, None, None)

    def close(self) -> None:
        if self.approval_session is not None:
            self.approval_session.close()
        if self.screen is not None:
            self.screen.close()
        self.db.close()
        self._start = None





def _reply_name(path: Path) -> Optional[str]:
    """The name of the reply in live-reply.jsonl, over or not; None: it cannot be read now."""
    try:
        with open(path, "rb") as f:
            return str(json.loads(f.readline())["reply"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _reply_open(path: Path) -> Optional[str]:
    """The name of the reply in live-reply.jsonl while it has no end yet; None: it is over, or
    there is none. Only the file's first line and its last bytes are read."""
    try:
        with open(path, "rb") as f:
            name = str(json.loads(f.readline())["reply"])
            f.seek(max(0, f.seek(0, 2) - 64))
            return None if f.read().rpartition(b"\n")[0].rpartition(b"\n")[2].startswith(b'["end"') else name
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _read_reply(path: Path, reply: str, start: int, now: int) -> Optional[dict]:
    """The reply in live-reply.jsonl (harness/live.py) from byte `start` (from its beginning
    when it is not `reply`): its name, when it began, its pieces, where the next look starts, and
    whether it is over. None: no such file, it began anew while it was read, or it holds
    another reply than the caller's and that one is over (the archive has it)."""
    try:
        with open(path, "rb") as f:
            head = f.readline()
            first = json.loads(head)
            name, began = str(first["reply"]), float(first["began"])
            if name != reply and _reply_open(path) is None:
                return None
            at = max(start, len(head)) if name == reply else len(head)
            f.seek(at)
            data = f.read(REPLY_READ_BYTES)
            f.seek(0)
            if f.readline() != head:
                return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    data = data[:data.rfind(b"\n") + 1]
    pieces: list[list] = []
    ended = False
    for line in data.splitlines():
        try:
            kind, ts, *rest = json.loads(line)
            if kind == "end":
                ended = True
            elif kind in ("thinking", "text", "call"):
                piece, ts = harmless(str(rest[0])), int(ts)
                if pieces and pieces[-1][0] == kind and ts < now - REPLY_OLD_MS:
                    pieces[-1][1], pieces[-1][2] = ts, pieces[-1][2] + piece
                else:
                    pieces.append([kind, ts, piece])
        except (ValueError, TypeError, IndexError):
            continue
    return {"reply": name, "began": began, "pieces": pieces, "next": at + len(data),
            "ended": ended}


def _finished_life_settings(path: Path) -> dict:
    """The settings a finished test life recorded about itself (trial.json):
    only plain values of known settings, used for the sizes shown."""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    known = {f.name: f.type for f in fields(Settings)}
    out = {}
    settings = d.get("settings") if isinstance(d.get("settings"), dict) else {}

    settings = as_lived(settings)
    if isinstance(d.get("owner_label"), str):
        settings = {**settings, "owner_label": d["owner_label"]}
    for key, value in settings.items():
        if key in known and key not in ("data_dir", "world_dir") and \
                isinstance(value, (int, float, str)) and not isinstance(value, bool):
            out[key] = value
    if d.get("world") in ("none", "vm"):
        out["world"] = d["world"]
    return out


def _of_this_run(tag: str, began: float | None) -> Callable[[dict], bool]:
    """Whether a record of the machine's proxy is this run's. Those of 1.0.0 name no run: they are
    taken from this run's first item on."""

    def mine(record: dict) -> bool:
        if "run" in record:
            return contacts.of_run(record, tag)
        at = contacts._at(record)
        return at is None or (began is not None and at >= math.floor(began))

    return mine


def _switched(run: Path, before: str) -> dict[str, list[dict]]:
    """The moments the owner switched the internet, as rows of the list, by day."""
    try:
        changes = internet_switch.wanted(run).changes
    except ValueError:
        return {}
    days: dict[str, list[dict]] = {}
    for at, on in changes:
        when = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(at))
        if not before or when[:10] < before:
            row = {"time": when, "host": "", "port": None, "allowed": True, "why": "", "ip": "",
                   "switched": _ON_OFF[on]}
            days.setdefault(when[:10], []).append(row)
    return days


def _day_rows(day, paths, asked, cut_days, notes):
    mine, host = asked
    rows = []
    for path in paths:
        read = _egress_records if path.name.startswith("egress-") else _refused_records
        try:
            lines, cut = _read_tail(path, EGRESS_TAIL_BYTES)
            if cut and day not in cut_days:
                cut_days.append(day)
            rows.extend(read(filter(mine, _proxy_rows(lines, notes)), host))
        except OSError:
            notes.add("Some connection files could not be read.")
    for row in rows:
        if not row["allowed"] and row["host"].startswith(("'", '"')):
            row["host"] = "an unusable name: " + row["host"]
    rows.sort(key=lambda r: r["time"], reverse=True)
    return rows


def _connection_days(folder: Path, before: str) -> dict:
    found = {}
    for path in sorted(folder.iterdir()):
        match = re.fullmatch(r"(?:egress|refused)-(\d{4}-\d\d-\d\d)\.jsonl", path.name)
        if match and (not before or match[1] < before):
            found.setdefault(match[1], []).append(path)
    return dict(sorted(found.items(), reverse=True))


def _proxy_rows(lines, notes):
    for raw in lines:
        try:
            row = json.loads(raw)
            if not isinstance(row, dict) or not isinstance(row.get("event"), str):
                raise ValueError
            ident = row.get("id")
            if row["event"] in ("open", "close", "dropped") and (
                isinstance(ident, bool) or not isinstance(ident, (str, int))
            ):
                raise ValueError
            for field in ("port", "bytes_in", "bytes_out", "seconds"):
                value = row.get(field)
                if value is not None and (isinstance(value, bool) or not math.isfinite(value)):
                    raise ValueError
            if isinstance(row.get("destinations"), list):
                named = row["destinations"]
                row["destinations"] = [d for d in named if isinstance(d, dict) and d.get("host")]
                if len(row["destinations"]) != len(named):
                    notes.add("Malformed destinations were skipped.")
            yield row
        except (ValueError, TypeError, OverflowError, RecursionError):
            notes.add("Malformed connection records were skipped.")


def _tail_lines(path: Path, max_bytes: int) -> list[str]:
    try:
        return _read_tail(path, max_bytes)[0]
    except OSError:
        return []


def _read_tail(path: Path, max_bytes: int) -> tuple[list[str], bool]:
    with path.open("rb") as file:
        size = file.seek(0, 2)
        start = max(0, size - max_bytes)
        file.seek(max(0, start - 1))
        partial = start and file.read(1) != b"\n"
        data = file.read(size - start)
        if len(data) != size - start:
            raise OSError


    lines = [
        x[:-1] if x.endswith("\r") else x
        for x in data.decode("utf-8", errors="replace").split("\n")
    ]
    if lines and lines[-1] == "":
        lines.pop()
    return (lines[1:] if partial else lines), bool(start)


def _unconfirmed_facts(facts, power):
    """Change only the lock-based thinking claim, never the cached observations."""
    if not facts or facts.get("error"):
        return facts
    request = power.get("stop")
    detail = "The life lock is unavailable. Model activity is not confirmed."
    if request:
        detail = ("A gentle stop" if request == "clean" else "A stop") + " was requested. " + detail
    thinking = {"value": "stopping" if request else "unknown", "detail": detail}
    return {**facts, "thinking": thinking, "all_stopped": False}


def _history_lines(page: dict, data: bytes, since_ts: float | None) -> None:


    boundary = math.floor(since_ts) if since_ts is not None else None
    for line in reversed(data.decode("utf-8", errors="replace").split("\n")):
        if not line.strip():
            continue
        ts, text = _log_time(line.removesuffix("\r"))
        if boundary is not None and ts is not None:
            if ts < boundary:
                continue
            if ts == boundary:
                page["history_note"] = (
                    "Entries in the same second as the last item are included. "
                    "Their order relative to that item is unknown."
                )
        key = "notices" if text.startswith(NOTICE_BEGINS) else "alerts"
        page[key].append({"text": harmless(text), "ts": ts})


def _preceding_line(file, start: int) -> int | None:
    """Skip the entire oversized record, avoiding fragments on earlier pages."""
    while start:
        size = min(start, TAIL_BYTES)
        start -= size
        file.seek(start)
        newline = file.read(size).rfind(b"\n")
        if newline >= 0:
            return start + newline + 1
    return None


def _log_time(line: str) -> tuple[Optional[float], str]:
    """A line of a host log or ALERT.txt: its local time and its text."""
    m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+(.*)", line)
    if not m:
        return None, line
    try:
        return time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")), m.group(2)
    except (ValueError, OverflowError):
        return None, m.group(2)


def _for_page(value: Any) -> Any:
    """A report with every text made harmless, and no number that JSON does not have."""
    if isinstance(value, str):
        return harmless(value)
    if isinstance(value, dict):
        return {harmless(str(key)): _for_page(part) for key, part in value.items()}
    if isinstance(value, list):
        return [_for_page(part) for part in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _who_changed(via: str) -> str:
    who = {"tool": "written by the model with a notes tool",
           "direct": "edited by the model in the file itself",
           "outside": "changed on the host side, outside the loop"}.get(via)
    if who is None:
        who = f"put back by you (a copy of version {str(via).rpartition(':')[2]})"
    return who


def _binary_problem(content: str) -> str:
    if "\x00" in content:
        return "That file is not a text file (it holds binary data). Only text files can be attached."
    controls = sum(1 for c in content if ord(c) < 32 and c not in "\t\n\r\f")
    if content and controls / len(content) > 0.01:
        return "That file does not look like plain text. Only text files can be attached."
    if "\ufffd" in content[:4096] and content[:4096].count("\ufffd") > 8:
        return "That file is not UTF-8 text. Only text files can be attached."
    return ""


def _picture_bytes(pic: dict) -> tuple[bytes, str]:
    media = str(pic.get("type", ""))
    if media not in PICTURE_TYPES:
        raise WindowError("Only PNG and JPEG pictures can be sent.")
    try:
        data = base64.b64decode(str(pic.get("data", "")), validate=True)
    except ValueError:
        raise WindowError("A picture did not arrive whole. Choose it again.") from None
    magic, suffix = PICTURE_TYPES[media]
    if not data.startswith(magic):
        raise WindowError("A picture is not what its name says (not a real PNG or JPEG).")
    if len(data) > PICTURE_BYTES:
        raise WindowError(f"A picture is {len(data) / 1048576:.1f} MB; at most "
                          f"{PICTURE_BYTES // 1048576} MB each.")
    return data, suffix


def _egress_records(entries, host: str) -> list[dict]:
    """One day's connection log, newest first: each connection with its sizes
    (its close record joined to its open record) and each refusal."""
    records: list[dict] = []
    opened: dict[Any, dict] = {}
    for r in entries:
        event = r.get("event")
        if event == "listening":
            opened = {}
        elif event in ("open", "refused"):
            rec = {"time": harmless(str(r.get("time", ""))), "host": harmless(str(r.get("host", ""))),
                   "port": r.get("port"), "allowed": event == "open",
                   "why": harmless(str(r.get("reason", ""))), "ip": harmless(str(r.get("ip", "")))}
            records.append(rec)
            if event == "open":
                opened[r.get("id")] = rec
        elif event == "dropped":
            opened.pop(r["id"], None)
        elif event == "close" and r.get("id") in opened:
            rec = opened.pop(r.get("id"))
            rec.update(bytes_out=r.get("bytes_out"), bytes_in=r.get("bytes_in"),
                       seconds=r.get("seconds"))
    if host:
        records = [r for r in records if host in r["host"].lower()]
    return list(reversed(records))


def _repeated_destinations(record):
    named = record.get("destinations")
    category = record.get("category", "")
    if isinstance(named, list):
        for dest in named:
            times = dest.get("times") if isinstance(dest.get("times"), int) else 0
            yield (
                dest,
                (
                    f"refused {times:,} more time{'s' if times != 1 else ''} in the same "
                    f"10 seconds: {dest.get('reason', '')} ({category})"
                ),
            )
    elif record.get("host"):
        repeats = record.get("repeats") if isinstance(record.get("repeats"), int) else 0
        yield (
            record,
            (
                f"{repeats:,} more refusals ({category}) in the same 10 seconds; this "
                "is the last of them: an earlier proxy did not keep where the others went"
            ),
        )


def _tried_while_off(record: dict, when: str, said: Callable[[object], str]) -> list[dict]:
    """What the run's computer tried while its internet was switched off. No fault."""
    if contacts._is_check(record):
        return []
    tried = "tried while the internet was off"
    if record["event"] == "repeated":
        named = [(d, f"{tried}, {_times(d)} more within 10 seconds")
                 for d in record.get("destinations") or [] if _times(d)]
    else:
        named = [(record, tried)] if record.get("host") else []
    return [{"time": when, "host": said(d["host"]), "port": d.get("port"), "allowed": False,
             "why": why, "ip": "", "off": True} for d, why in named]


def _times(destination: dict) -> int:
    times = destination.get("times")
    return times if type(times) is int and times > 0 else 0


def _refused_records(entries, host: str) -> list[dict]:
    """One day's refusals' file (the proxy's Refusals), newest first: a row for each refusal
    that names a destination, and for each destination a "repeated" record names, with how
    many times it was refused then. A "repeated" record of an earlier proxy, which kept only
    the last of them, gives one row saying so. Past the day's limit (a "not written" record):
    a row for each destination named the first time it was met that day, and one for the
    count. Refusals that name no destination (dropped connections, unreadable requests) are
    left out here; `owner contacts` counts them."""
    from harness.ownerview import _escaped

    def said(text) -> str:
        return harmless(_escaped(str(text)))

    rows: list[dict] = []
    for r in entries:
        if r.get("event") not in ("refused", "repeated", "not written"):
            continue

        when = said(r.get("time", ""))

        if r.get("category") == contacts.OFF:
            rows.extend(_tried_while_off(r, when, said))
            continue

        def row(h, port, why: str, *, when=when) -> dict:
            port = port if isinstance(port, int) and not isinstance(port, bool) else None
            return {
                "time": when,
                "host": said(h),
                "port": port,
                "allowed": False,
                "why": why,
                "ip": "",
            }

        if r["event"] == "not written":
            n = r.get("refusals") if isinstance(r.get("refusals"), int) else 0
            if n and not host:
                rows.append(
                    row(
                        "",
                        None,
                        said(
                            f"{n:,} refused attempt{'s' if n != 1 else ''} counted after the day's "
                            "refusals file had reached its limit (some destinations may be unnamed)"
                        ),
                    )
                )
            named = r.get("destinations")
            for d in named if isinstance(named, list) else []:
                rows.append(
                    row(
                        d["host"],
                        d.get("port"),
                        said(
                            "refused after the day's refusals file had reached its limit; named "
                            f"the first time only ({d.get('category', '')})"
                        ),
                    )
                )
        elif r["event"] == "refused":
            if r.get("host"):
                rows.append(
                    row(
                        r["host"],
                        r.get("port"),
                        said(f"{r.get('reason', '')} ({r.get('category', '')})"),
                    )
                )
        else:
            for destination, reason in _repeated_destinations(r):
                rows.append(row(destination["host"], destination.get("port"), said(reason)))
    if host:
        rows = [x for x in rows if host in x["host"].lower()]
    return list(reversed(rows))
