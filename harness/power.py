"""The emergency stop, and what comes after it, for one life (see HOW-TO-RUN.md,
"Start, stop gently, emergency stop").

    python -m harness.power --life <folder> emergency
    python -m harness.power --life <folder> resume

The emergency stop (`Emergency stop.cmd`, `owner … stop --emergency`, the window's
button) does, in this order and as fast as it can, each step on its own (one that
fails does not hold up the next), none of them needing the harness or a supervisor
to answer:

  1. before the wait in step 2, the stop tries to end the recorded egress proxy.
     The fallback search identifies the machine's proxy and SSH tunnel by their
     command lines. Both routes check the program file and creation time before
     ending a process. If the search cannot list processes, it reports NOT KNOWN.
     The stop checks separately whether the model's internet was cut.
  2. the harness is asked to stop at once (a reply being written is cut off and kept
     as a cut item, as `stop --now` does); if it has not ended within
     EMERGENCY_GRACE_SECONDS (1 second) it is ended by force, and so is the model
     server. What a forced end loses: only the reply being written, which a harness
     that ends by itself keeps as a cut item (its archive is SQLite: what was committed
     stays, what was not is as if it never began);
  3. the model's machine is frozen: QEMU is paused through QMP (`stop`), so nothing more runs
     inside it; if no control socket answers, QEMU is ended. Only then are the processes
     listed (which can take seconds): 2c, every other life whose harness runs on this PC is
     stopped through its own marks and records; 2d, every harness still running, of any life
     or of one that cannot be told, is ended by its command line, creation time and program
     file (`end_harnesses`);
  4. the life's mark: a life whose harness ran as the stop began and has gone, by
     force or by itself, and is still marked as running, is marked as stopped, so the model's
     next start tells the model the stop as it tells every stop from outside (bounded; after
     the steps, so a busy or broken archive holds none of them up);
  then each outcome is checked on its own, not by the step that was meant to bring it
  about, and said ("check, …"): the model's internet is cut (nothing listens on the proxy's
  port, as Windows' own table of ports says, the proxy process recorded for the model's
  machine is gone, no process of the model's machine listens on any port (a process of the model's
  machine's Python whose command line is not the model's machine's proxy's, a test run, is
  said and left alone), and no proxy or ssh tunnel of the model's machine is found by its
  command line; if not, the proxy step is tried once more, then checked again); the model is
  not running (the harness process recorded for this life and the model server it
  started are gone, and no harness of any life runs on this PC, found by its command
  line; a model server it did not start is reported, never ended); the model's
  machine is frozen (QEMU itself reports it paused) or QEMU is gone. What could not be
  looked at is "not known", never "stopped"; a folder that holds no life never passes.
  Every wait is bounded: seconds, whatever QMP does;
  5. one line goes into ALERT.txt and the host log, with what the checks found; then
     each step's own time ("times: …") and one overall line ("RESULT: …"). A failed
     check makes it return False (exit 1).

The invariant: no step depends on any mark, record, file or answer from the harness
being right or readable. Each step ends what it finds by itself: a process recorded by
its id with its creation time (a record without a creation time is never acted on), or
one found by the life's or the model's machine's own program files and command lines. A stale,
missing or wrong record can make a check say "not known", never stop a step from
running, and never make the result say "everything is stopped" when it is not.

Before step 1 it leaves marks that keep everything stopped: the stop request "at
once" and `control\\emergency` in the life (the harness's supervisor never starts the
harness again while they are there), and `emergency-stop.txt` in the model's machine's folder
(the machine's supervisor, vm\\supervise.py, then starts neither QEMU nor a proxy
again). Running it twice is safe.

`resume` is what Start the model.cmd runs first: after an emergency stop the model's machine
continues (QMP `cont`) and its supervisor starts a fresh proxy; if that supervisor is
gone, the machine is shut down cleanly (vm\\stop.ps1), so that Start the model.cmd starts it
fresh. The marks are taken away.

A process is ended only when it is identified as ours, never by name alone: the
harness by data\\harness-process.json (process id and creation time, written by
harness.run while it holds the life's lock), the model server by
data\\model-server.json (harness/server.py), the proxy by run\\proxy.pid (written by
vm\\supervise.py), each also by its program file; the proxy and its tunnel also by
their command lines (as vm\\config.ps1 finds them); QEMU as the machine's scripts find
it (run\\qemu.pid and its program file, in any qemu-* folder of the model's machine's own
folder), or by its program file among all processes.
Kept light on purpose: it imports little of
the harness, so a harness that is broken or hung does not stop it."""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, fields, replace
from functools import partial
from ipaddress import ip_address
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import NamedTuple, Optional

from .config import EARLIER_SSH_PORT, VM_RUN, WINDOWS_SSH, Settings, StopDefaults
from .control import (
    EMERGENCY_FILE,
    GENERATION_FILE,
    GENERATION_LOCK,
    UNCOUNTED,
    Control,
    _advance_generation,
    bump_generation,
    host_log,
    log_time,
    owner_log,
    read_generation,
    write_alert,
    one_try,
    write_held,
)
from .life_folder import BEGUN_WITH, LIFE_FILE, LifeError, harness_running, life_settings
from . import naming, place

PROJECT = Path(__file__).resolve().parent.parent
HARNESS_RECORD = "harness-process.json"
SERVER_RECORD = "model-server.json"
VM_MARK = "emergency-stop.txt"
PORT_FILE = "proxy-port.json"

FALLBACK_RECORD = "fallback-process.json"



EMERGENCY_GRACE_SECONDS = 1.0
END_WAIT_SECONDS = 5.0
QMP_TIMEOUT = 2.0
PROXY_BACK_SECONDS = 30.0
CHECK_QMP_SECONDS = 3.0
CHECK_SETTLE_SECONDS = 3.0




STARTED_FILE_VARIABLE = "EMERGENCY_STOP_STARTED_FILE"
CUT_FILE_VARIABLE = "EMERGENCY_STOP_CUT_FILE"








TEST_FOLDER_VARIABLE = "EMERGENCY_STOP_TEST_FOLDER"
TEST_MARK = "emergency-stop-tests-only.json"





LIFE_MARK_SECONDS = 3.0
LIFE_MARK_GIVE_UP_SECONDS = 10.0
PENDING_MARK = "life-mark-pending.json"
MACHINE_STOP_SECONDS = 240
PYTHON_PROGRAMS = ("python.exe", "pythonw.exe", "python", "python3", "Python")
TUNNEL_MARK = "127.0.0.1:3128:127.0.0.1:"


MACHINE_ROOT = VM_RUN.parent
SSH_PORT = place.HERE.ssh_port or EARLIER_SSH_PORT
QEMU_PROGRAM = "qemu-system-x86_64.exe"
QEMU_GLOB = "qemu-*/" + QEMU_PROGRAM




_SYNCHRONIZE, _TERMINATE, _QUERY_LIMITED, _STILL_ACTIVE = 0x00100000, 0x0001, 0x1000, 259
_EXIT_UNCONFIRMED = "NOT KNOWN: process exit was not confirmed"


def _kernel32():
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    return k32


def _who(k32, handle) -> Optional[tuple[int, str]]:
    """Creation time and program file of a process still running, by its handle."""
    from ctypes import wintypes
    code = wintypes.DWORD()
    if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
        return None
    times = [wintypes.FILETIME() for _ in range(4)]
    if not k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
        return None
    name = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(name))
    if not k32.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
        return None
    return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime, name.value


def identity(pid: int) -> Optional[tuple[int, str]]:
    """A running process's creation time (a number) and program file, or None
    (not running, not to be looked at, or not on Windows)."""
    if not pid:
        return None
    if sys.platform != "win32":
        from .unix_runtime import identity as unix_identity

        return unix_identity(pid)
    k32 = _kernel32()
    handle = k32.OpenProcess(_QUERY_LIMITED, False, int(pid))
    if not handle:
        return None
    try:
        return _who(k32, handle)
    finally:
        k32.CloseHandle(handle)


def _is_program(image: str, programs: Sequence[object]) -> bool:
    """Whether `image` (a full path) is one of `programs`: a full path compared
    whole, or a bare file name compared with the image's own name."""
    for p in programs:
        p = str(p)
        if os.path.dirname(p):
            if os.path.normcase(os.path.abspath(p)) == os.path.normcase(image):
                return True
        elif os.path.normcase(p) == os.path.normcase(os.path.basename(image)):
            return True
    return False


def is_ours(pid: int, created: Optional[int], programs: Sequence[object]) -> bool:
    """Whether process `pid` runs now, started at `created` (when known), from one
    of `programs`."""
    who = identity(pid)
    return (who is not None and (created is None or who[0] == created)
            and _is_program(who[1], programs))


def end_process(pid: int, created: Optional[int], programs: Sequence[object],
                wait: float = END_WAIT_SECONDS) -> str:
    """End process `pid` by force, only if it is ours: still the process started at
    `created` and running one of `programs`. One handle is used for
    both the check and the end, so an id taken over by another process in between
    can never be ended. Returns "ended", "gone" (not running), "not ours", or a
    plain line saying why it could not be ended."""
    if not created:
        return "not ours"
    if sys.platform != "win32":
        from .unix_runtime import end_process as unix_end

        return unix_end(pid, created, programs, wait)
    k32 = _kernel32()
    handle = k32.OpenProcess(_TERMINATE | _QUERY_LIMITED | _SYNCHRONIZE, False, int(pid))
    if not handle:
        error = ctypes.get_last_error()
        return "gone" if error == 87 else f"could not be opened (Windows error {error})"
    try:
        who = _who(k32, handle)
        if who is None:

            return (
                "gone"
                if k32.WaitForSingleObject(handle, int(wait * 1000)) == 0
                else "NOT KNOWN: process identity could not be verified"
            )
        if who[0] != created or not _is_program(who[1], programs):
            return "not ours"
        if not k32.TerminateProcess(handle, 1):
            error = ctypes.get_last_error()
            return (
                "gone"
                if k32.WaitForSingleObject(handle, int(wait * 1000)) == 0
                else f"could not be ended (Windows error {error})"
            )
        result = k32.WaitForSingleObject(handle, int(wait * 1000))
        return "ended" if result == 0 else _EXIT_UNCONFIRMED
    finally:
        k32.CloseHandle(handle)


def _drop(path: Path) -> None:
    """A process record removed, once; one held by another program for a moment stays (a
    record names its process by its creation time, so one left behind is never acted on)."""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def write_record(path: Path, pid: Optional[int] = None, **extra) -> None:
    """Record a process (this one by default) by id and creation time."""
    pid = os.getpid() if pid is None else pid
    who = identity(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"pid": pid, "created": who[0] if who else None, **extra}),
                   encoding="utf-8")
    os.replace(tmp, path)


def read_record(path: Path, *, strict: bool = False) -> dict | None:
    """Strict readers must distinguish a missing record from one they cannot verify."""
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
        if strict and (type(record["pid"]) is not int or record["pid"] not in range(1, 1 << 32)):
            raise ValueError("invalid process number")
        record["pid"] = int(record["pid"])
        return record
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        if strict:
            raise
        return None


def refused_after_emergency(s: Settings, folder: Path) -> str:
    """Why the harness must not start while an emergency stop is in force ("" when
    it may): the model's machine is still frozen, and the model's way out cut, until `resume`."""
    line = Control(s.control_dir).emergency()
    if not line:
        return ""
    return (f"An emergency stop is in force ({line}), so the model was not started. To continue, "
            f"use Start the model.cmd, or type first: python -m harness.power --life \"{folder}\" "
            f"resume")


def write_harness_record(s: Settings) -> None:
    """harness.run, once it holds the life's lock: which process the harness is."""
    write_record(s.data_dir / HARNESS_RECORD)


def clear_harness_record(s: Settings) -> None:
    path = s.data_dir / HARNESS_RECORD
    record = read_record(path)
    if record is None or record["pid"] == os.getpid():
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass



























































POWER_LOCK = "power.lock"
STOP_LOCK_SECONDS = 10.0
RESUME_LOCK_SECONDS = 60.0


def _lock_one(path: Path, deadline: float) -> Optional[int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT)
    while True:
        try:
            if sys.platform == "win32":
                import msvcrt
                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.02)


def _unlock_one(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, 0)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        os.close(fd)


class PowerLock:
    """The power lock of a life and the model's machine: held by a `resume` step and by the
    emergency stop's freeze and checks, never by anything that cuts or ends. Waited for at
    most `seconds`; `held` says whether it was had (a process that dies lets go at once).
    A lock file that cannot be made counts as not had."""

    def __init__(self, s: Optional[Settings], vm: Optional["VmPaths"], seconds: float):
        self.paths = (([s.control_dir / POWER_LOCK] if s is not None else [])
                      + ([vm.run / POWER_LOCK] if vm else []))
        self.seconds = seconds
        self.fds: list[int] = []
        self.held = False

    def __enter__(self) -> "PowerLock":
        deadline = time.monotonic() + self.seconds
        for path in self.paths:
            try:
                fd = _lock_one(path, deadline)
            except OSError:
                fd = None
            if fd is None:
                self.__exit__()
                return self
            self.fds.append(fd)
        self.held = True
        return self

    def __exit__(self, *exc) -> None:
        while self.fds:
            _unlock_one(self.fds.pop())
        self.held = False


def _machine_mark(vm: Optional["VmPaths"]) -> Optional[str]:
    """The model's machine's emergency mark exactly as written; None when there is none (or no
    machine), "" when it cannot be read."""
    if vm is None:
        return None
    try:
        return vm.mark.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return ""


def machine_generation(vm: Optional["VmPaths"]) -> Optional[str]:
    """The model's machine's stop generation (counted up by every emergency stop of any life that
    freezes it); for a life with no machine the count of this copy, which every emergency stop
    of any life raises (`copy_count_file`); None when it cannot be read."""
    if vm is None:
        file = copy_count_file()
        return read_generation(file) if file else None
    from vm.stopcount import machine_count

    return machine_count(vm.run)


def copy_count_file() -> Path | None:
    """The stops of every run of this copy, counted beside its place file. A start of a life with
    no machine reads it first of all, at the click, as one with a machine reads the machine's: a
    start made before an emergency stop refuses itself, though no program of it was seen. None
    while the place file cannot be read: no start goes ahead then."""
    folder = _test_folder() or (None if place.HERE.problem else place.HERE.folder)
    return folder and folder / GENERATION_FILE


def _count_for_every_run(say: Callable[[str], None]) -> list[tuple[str, bool, str]]:
    """Step 3a, once this stop's own cut and freeze are done: `copy_count_file` counted up, before
    the harnesses are listed, so what comes up later has refused itself. No lock is waited for:
    the count's random part makes it one that no start has read."""
    try:
        if file := copy_count_file():
            _advance_generation(file)
            say("3a. every start made before now with this copy refuses itself: counted")
    except Exception as e:
        why = f"NOT COUNTED: the stop of runs just being started ({type(e).__name__}: {e})"
        say(f"3a. {why}")
        return [("the count", False, why)]
    return []


def generation_token(s: Settings, vm: Optional["VmPaths"]) -> Optional[str]:
    """What a start reads as its first act (`python -m harness.power --life <folder>
    generation`, the first command of Start the model.cmd) and passes on: the life's stop
    generation and the model's machine's, as "<life>+<machine>" (nothing in it that a .cmd file
    treats specially). None when either cannot be read
    (then nothing that would un-stop the model goes ahead)."""
    life, machine = Control(s.control_dir).generation(), machine_generation(vm)
    if vm is not None:
        from vm.stopcount import valid_count

        if not valid_count(life) or not valid_count(machine):
            return None
    return None if life is None or machine is None else f"{life}+{machine}"


def stopped_since(s: Settings, vm: Optional["VmPaths"], began: Optional[str]) -> bool:
    """Whether a stop of this life or of the model's machine was made since a start read `began`
    (a whole token, generation_token); also when either cannot be read."""
    now = generation_token(s, vm)
    return began is None or now is None or now != began


AUTH_FILE = "start-authorized.json"


@contextlib.contextmanager
def machine_transition(vm, *, lock_file="window.lock", life=None, seconds=0.0):
    """Serialize starts and window closes. Emergency stops never take these locks."""
    from .control import file_lock

    if vm is None:
        yield True
        return
    with contextlib.ExitStack() as locks:
        if life and not locks.enter_context(file_lock(life.control_dir / lock_file, seconds)):
            yield False
            return
        yield locks.enter_context(file_lock(vm.run / lock_file, seconds))


@contextlib.contextmanager
def start_transition(vm, s):
    """Keep other starts out through supervision. A close takes only the window lock."""
    with machine_transition(vm, lock_file="supervising.lock", life=s) as free:
        if not free:
            yield False
            return
        with machine_transition(vm, life=s) as held:
            yield held


BUSY_WINDOW = "A machine start or window close is in progress, or its lock is unavailable."


def authorize(s: Settings, vm: VmPaths | None, began: str | None) -> tuple[bool, str]:
    """Standalone publication uses the same lock as a complete start."""
    from . import startwindow

    with start_transition(vm, s) as held:
        if not held:
            return False, BUSY_WINDOW
        if vm and (problem := startwindow._resource_problem(s, vm)):
            return False, problem
        return authorize_locked(s, vm, began)


def authorize_locked(s: Settings, vm: VmPaths | None, began: str | None, window=""):
    """Recheck ownership before replacing the previous start's record."""
    from . import startwindow

    if vm is None:
        return True, "this life has no machine"
    refused, lines = startwindow.before_lines(s, vm)
    if refused:
        return False, " ".join(lines)
    return _publish_start(s, vm, began, window)


def _replace_authority(tmp, path, control_dir, window):
    """Publish the machine record last. Restore a prior life receipt on refusal."""
    if not window:
        os.replace(tmp, path)
        return
    receipt = control_dir / "window-id"
    pending = control_dir / "window-id.tmp"
    control_dir.mkdir(parents=True, exist_ok=True)
    try:
        previous = receipt.read_bytes()
    except FileNotFoundError:
        previous = None
    pending.write_text(window, encoding="ascii")
    os.replace(pending, receipt)
    try:
        os.replace(tmp, path)
    except OSError:
        if previous is None:
            receipt.unlink(missing_ok=True)
        else:
            pending.write_bytes(previous)
            os.replace(pending, receipt)
        raise


def _publish_start(s, vm, began, window):
    if stopped_since(s, vm, began):
        return False, "a stop was made after this start began"
    life, machine = began.split("+", 1)
    record = {
        "life_count": str(s.control_dir / GENERATION_FILE),
        "life": life,
        "machine_count": str(vm.run / GENERATION_FILE),
        "machine": machine,
        "life_folder": str(s.data_dir.parent),
    }
    if window:
        record["window"] = window
    if profile := getattr(s, "machine_profile", None):
        record["machine_cpus"] = profile.cpus
        record["machine_memory_mb"] = profile.memory_mb
    path = vm.run / AUTH_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    from .control import HELD_TRIES

    for n in range(HELD_TRIES):


        if stopped_since(s, vm, began):
            return False, "a stop was made after this start began"
        try:
            tmp.write_text(json.dumps(record), encoding="utf-8")
            _replace_authority(tmp, path, s.control_dir, window)
            return True, "recorded"
        except OSError as e:
            if n == HELD_TRIES - 1:
                return False, (
                    f"the record of the start's stop counts ({path}) could not be "
                    f"written ({e}; another program may hold it open)"
                )
            time.sleep(0.05)
    return False, "not recorded"


def count_window_close(vm, expected):
    """The window lock excludes other closes. Never write the emergency counter."""
    from vm.stopcount import WINDOW_COUNT

    raw = read_generation(vm.run / GENERATION_FILE)
    if raw is None or expected is None or machine_generation(vm) != expected:
        raise ValueError("The original machine stop count could not be verified.")
    number = int(expected.partition("-")[0]) + 1
    token = f"{number}-{os.urandom(4).hex()}"
    pending = vm.run / (WINDOW_COUNT + ".tmp")
    pending.write_text(f"{raw}+{token}", encoding="ascii")
    os.replace(pending, vm.run / WINDOW_COUNT)
    if machine_generation(vm) != token:
        raise ValueError("Another machine stop intervened.")
    return token


def bump_machine(vm: Optional["VmPaths"]) -> None:
    """Count a stop of the model's machine (an emergency stop, a gentle stop with the machine)."""
    if vm is not None:
        bump_generation(vm.run / GENERATION_FILE, vm.run / GENERATION_LOCK)


def life_part(token: Optional[str]) -> Optional[str]:
    """The life's stop generation in a start's token (or the token itself, given alone)."""
    return None if not token else token.split("+", 1)[0]


def stop_marks(s: Settings, vm: Optional["VmPaths"]) -> tuple[Optional[str], Optional[str]]:
    """The life's and the model's machine's emergency marks, exactly as written (each with the id of
    the stop that wrote it); "" for one that cannot be read."""
    return Control(s.control_dir).emergency_mark(), _machine_mark(vm)




@dataclass(frozen=True)
class VmPaths:
    """Where the model's machine's processes are recorded and
    which program files are its own. `scripts`: the folder of the machine's own
    PowerShell scripts (vm\\stop.ps1), which act on the machine the place file names
    (MACHINE_ROOT); None for any other folder (a test's), so that nothing built for
    another folder can ever shut down the real machine."""
    root: Path
    python_exe: Path
    qemu_exe: Path
    scripts: Optional[Path] = None


    ssh_port: int = field(default=SSH_PORT, compare=False)

    @classmethod
    def at(cls, root: Path) -> "VmPaths":
        root = Path(root)
        mine = os.path.normcase(os.path.abspath(root)) == os.path.normcase(
            os.path.abspath(MACHINE_ROOT))
        found = sorted(root.glob(QEMU_GLOB)) if root.is_dir() else []
        return cls(
            root,
            root / "egress-python" / "python.exe",
            found[-1] if found else root / "qemu-11.1.0" / QEMU_PROGRAM,
            PROJECT / "vm" if mine else None,
            SSH_PORT,
        )

    @property
    def qemu_programs(self) -> list[Path]:
        """Every QEMU program file of the model's machine: `qemu_exe`, and the one in any
        qemu-* folder under the machine's own folder (QEMU updated in a folder of its
        own while the old one still runs)."""
        found = [self.qemu_exe]
        try:
            found += [p for p in sorted(self.root.glob(QEMU_GLOB)) if p != self.qemu_exe]
        except OSError:
            pass
        return found

    @classmethod
    def for_life(cls, s: Settings) -> Optional["VmPaths"]:
        """The model's machine's folder for a life with one (its control socket's folder's
        parent), or None for a memory-only life."""
        if s.world != "vm":
            return None
        vm = cls.at(Path(s.vm_qmp_address).parent.parent)
        port = getattr(s, "vm_port", SSH_PORT)
        return vm if port == SSH_PORT else replace(vm, ssh_port=port)

    @property
    def run(self) -> Path:
        return self.root / "run"

    @property
    def mark(self) -> Path:
        return self.root / VM_MARK

    @property
    def port_file(self) -> Path:
        """The proxy's own record of its process and port (vm\\egress_proxy.py PORT_FILE)."""
        return self.root / "logs" / "egress" / PORT_FILE

    @property
    def sockets(self) -> list[Path]:
        """The QMP sockets, the scripts' own first; the harness's and the window's
        are free once those have let go (QEMU serves one client per socket)."""
        return [self.run / "control.sock", self.run / "qmp.sock", self.run / "view.sock"]


@dataclass
class _MachineProcesses:
    verified: dict[int, tuple[int, str]]
    unseen: list[int]
    error: OSError | None

    @property
    def complete(self) -> bool:
        return self.error is None and not self.unseen

    @property
    def absent(self) -> bool:
        return self.complete and not self.verified


def _machine_processes(vm: VmPaths, prior: Sequence[int] = ()) -> _MachineProcesses:
    """Inspect each candidate once. A failed lookup is not evidence of exit."""
    candidates = list(prior)
    with contextlib.suppress(OSError, ValueError):
        candidates.append(int((vm.run / "qemu.pid").read_text(encoding="utf-8").strip()))
    error = None

    if os.path.normcase(vm.qemu_exe.name) not in PYTHON_PROGRAMS and not _is_program(
        str(vm.qemu_exe), [vm.python_exe]
    ):
        try:
            candidates.extend(processes_named(vm.qemu_exe.name))
        except OSError as exc:
            error = exc
    verified, unseen = {}, []
    programs = vm.qemu_programs
    for pid in dict.fromkeys(candidates):
        if pid <= 0 or pid == os.getpid():
            continue
        who, known = _looked_at(pid)
        if not known:
            unseen.append(pid)
        elif who and _is_program(who[1], programs):
            verified[pid] = who
    return _MachineProcesses(verified, unseen, error)


def qemu_pids(vm: VmPaths, strict: bool = False) -> list[int]:
    """Verified machine processes. In strict mode propagate listing errors."""
    state = _machine_processes(vm)
    if strict and state.error:
        raise state.error
    return list(state.verified)


def qemu_not_looked_at(vm: VmPaths, found: Sequence[int] = ()) -> list[int]:
    """Recheck prior PIDs too, since a later look can lose access."""
    return _machine_processes(vm, found).unseen


def qemu_pid(vm: VmPaths) -> Optional[int]:
    """QEMU of the model's machine, if it runs (the first qemu_pids finds)."""
    found = qemu_pids(vm)
    return found[0] if found else None


def supervisor_absent(vm: VmPaths) -> bool:
    """An unreadable or unverified supervisor is not proof of an idle machine."""
    known, supervisor = ready_supervisor(vm)
    return known and supervisor is None


def supervisor_record(vm: VmPaths) -> Optional[dict]:
    """The machine's supervisor (vm\\supervise.py), if it runs and recorded itself."""
    record = read_record(vm.run / "supervisor.pid")
    if identified(record) and is_ours(record["pid"], record["created"], [vm.python_exe]):
        return record
    return None


def ready_supervisor(vm: VmPaths) -> tuple[bool, dict | None]:
    """Admit a verified ready supervisor or known absence. Unknown blocks both paths."""
    try:
        record = read_record(vm.run / "supervisor.pid", strict=True)
        if record is None:
            return True, None
        if not identified(record):
            return False, None
        who, known = _looked_at(record["pid"])
        if not known or who is None:
            return known, None
        if (
            who[0] != record["created"]
            or not _is_program(who[1], [vm.python_exe])
            or record.get("ready", True) is not True
        ):
            return False, None
        return True, record
    except (OSError, ValueError, TypeError, KeyError):
        return False, None


def identified(record: Optional[dict]) -> bool:
    """Whether a process record names one process for sure: its id and its creation
    time. A record without a creation time is never acted on (its id may since belong
    to any process of the same program)."""
    return record is not None and type(record.get("created")) is int and record["created"] > 0


def qmp(path: Path, *commands: str, timeout: float = QMP_TIMEOUT) -> list:
    """Send QMP commands on one control socket; their answers, in order. The whole
    exchange ends within one `timeout` per command and one for the greeting, however
    many event lines QEMU sends meanwhile."""
    from .world.desktop import connect_unix
    deadline = time.monotonic() + timeout * (len(commands) + 2)
    sock = connect_unix(str(path), timeout)
    try:
        stream = sock.makefile("rwb")
        greeting = json.loads(stream.readline() or b"{}")
        if not isinstance(greeting, dict) or "QMP" not in greeting:
            raise OSError("the socket did not greet as QMP")
        answers = []
        for command in ("qmp_capabilities",) + commands:
            stream.write(json.dumps({"execute": command}).encode() + b"\r\n")
            stream.flush()
            while True:
                left = deadline - time.monotonic()
                late = OSError(f"{command}: no answer within {timeout * (len(commands) + 2):g} "
                               f"seconds")
                if left <= 0:
                    raise late
                sock.settimeout(min(timeout, left))
                try:
                    line = stream.readline()
                except TimeoutError:
                    if left < timeout:
                        raise late from None
                    raise
                if not line:
                    raise OSError("QEMU closed the connection")
                message = _qmp_reply(line, command)
                if "return" in message:
                    answers.append(message["return"])
                    break
        return answers[1:]
    finally:
        sock.close()


def _qmp_reply(line, command):
    """A malformed response after cont must reach the same recovery as a lost reply."""
    message = json.loads(line)
    if not isinstance(message, dict) or "error" in message:
        detail = message.get("error") if isinstance(message, dict) else None
        reason = detail.get("desc") if isinstance(detail, dict) else "invalid QMP reply"
        raise OSError(f"{command}: {reason}")
    if ("return" in message) == ("event" in message):
        raise OSError(f"{command}: invalid QMP reply")
    return message


def _qmp_any(vm: VmPaths, *commands: str) -> tuple[Optional[list], str]:
    """The first socket that answers; (answers, socket name) or (None, why)."""
    why = []
    for sock in vm.sockets:
        try:
            return qmp(sock, *commands), sock.name
        except (OSError, ValueError, RecursionError) as e:
            why.append(f"{sock.name}: {e}")
    return None, "; ".join(why)


def run_vm_script(script: Path, timeout: float, *args: str) -> tuple[int, str]:
    """Run one of the machine's PowerShell scripts; its exit code and output."""
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return 1, f"{script.name} had not finished after {timeout:.0f} seconds"
    except OSError as e:
        return 1, f"{script.name} could not be run: {e}"
    return done.returncode, (done.stdout + done.stderr).strip()


def stops_gently(vm: VmPaths) -> bool:
    """Whether this machine's own stop.ps1 declares -GentleOnly. An older copy ignores an
    unknown switch without a word, and can then force the machine off."""
    if vm.scripts is None:
        return False
    try:
        text = (vm.scripts / "stop.ps1").read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return False
    declared = re.findall(r"(?m)^param\(([^()#]*)\)", text)
    return len(declared) == 1 and "[switch]$GentleOnly" in declared[0]


def shut_down_machine(
    vm: VmPaths, resumed_first: bool = False, *, for_start=(), gentle_only: bool = False
) -> tuple[bool, str]:
    """Shut the model's machine down cleanly (vm\\stop.ps1: the model's way out closed, the power
    button pressed, up to 2 minutes for the guest, then QEMU told to quit).
    A machine an emergency stop has frozen is never let run again by stop.ps1: while its
    mark is there QEMU is told to quit at once. `resumed_first`: `resume` has let it run
    itself (under the power lock, for a start begun after the stop), so the power button
    is pressed as usual. `gentle_only`: the power button alone, never anything forceful. It
    needs `for_start`, and is refused for scripts that do not know it."""
    if place.HERE.problem:
        return False, f"NOT KNOWN: {place.HERE.problem}, so the machine was not shut down."
    if vm.scripts is None:
        return False, (
            f"no machine scripts act on {vm.root} (vm\\stop.ps1 acts only on "
            f"{MACHINE_ROOT}), so it was not shut down"
        )
    if gentle_only and not stops_gently(vm):
        return False, "This machine's stop script has no gentle-only shutdown. Nothing was asked."
    code, out = run_vm_script(
        vm.scripts / "stop.ps1",
        MACHINE_STOP_SECONDS,
        *(["-ResumedFirst"] if resumed_first else []),
        *(["-GentleOnly"] if gentle_only else []),
        *for_start,
    )
    return code == 0, out





def _observed_rows(rows: list[dict], before: dict[int, tuple[int, str]]) -> list[dict]:
    """Attach only an exact identity that bracketed the command-line observation."""
    for row in rows:
        pid = int(row.get("ProcessId") or 0)
        who = before.get(pid)
        image = row.get("ExecutablePath")
        valid = who and image and os.path.isabs(image) and _is_program(who[1], [image])
        row["Observation"] = who if valid and identity(pid) == who else None
    return rows


def _process_rows(names: Sequence[str], where: str = "") -> Optional[list[dict]]:
    """Every process running a program of one of these file names (or, with `where`, the
    processes that filter takes), as Windows lists them (ProcessId, ExecutablePath,
    CommandLine); None when they could not be listed (a timeout, an error, output that
    cannot be read): not known, never "none"."""


    script = (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; ConvertTo-Json -Compress -InputObject "
        '@(Get-CimInstance Win32_Process -Filter "'
        + (where or " or ".join(f"Name='{n}'" for n in names))
        + '" -ErrorAction Stop | Select-Object ProcessId,Name,ExecutablePath,CommandLine)'
    )
    try:


        before = {
            pid: who
            for name in names
            for pid in processes_named(name)
            if pid != os.getpid() and (who := identity(pid))
        }
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if done.returncode != 0:
            return None
        rows = json.loads(str(done.stdout, "utf-8"))
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            return None
        return _observed_rows(rows, before) if names else rows
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        return None


_CAP_FLAGS = [
    "--connections-per-minute",
    "--connections-per-hour",
    "--addresses-per-hour",
    "--mail-connections-per-hour",
    "--mail-connections-per-day",
    "--gb-out-per-day",
    "--lookups-per-minute",
]


def _serving_proxy(args: list[str], root: Path, port: int) -> bool:
    """Match only the full noninteractive launch from vm/supervise.py."""
    prefix_size = 21
    if len(args) != prefix_size + 2 * len(_CAP_FLAGS):
        return False
    zone, pid, account = args[3], args[9], args[14]
    key = "harness_ed25519" if account == "user" else "harness-account_ed25519"
    expected = [
        "-I",
        str(PROJECT / "vm" / "egress_proxy.py"),
        "--shown-timezone",
        zone,
        "--zone-file",
        str(root / "run" / "shown-timezone.txt"),
        "--log-dir",
        str(root / "logs" / "egress"),
        "--qemu-pid",
        pid,
        "--cafile",
        str(root / "egress-python" / "cacert.pem"),
        "--tunnel",
        "--ssh-user",
        account,
        "--ssh-key",
        str(root / "keys" / key),
        "--known-hosts",
        str(root / "keys" / "known_hosts"),
        "--ssh-port",
        str(port),
    ]
    if args[:prefix_size] != expected or args[prefix_size::2] != _CAP_FLAGS:
        return False
    if (
        not re.fullmatch("[A-Za-z0-9_+][A-Za-z0-9_+./-]*", zone)
        or not re.fullmatch("[1-9][0-9]{0,9}", pid)
        or not re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_-]*", account)
    ):
        return False
    for flag, value in zip(_CAP_FLAGS, args[prefix_size + 1 :: 2], strict=True):
        if flag == "--gb-out-per-day":
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?", value) or not 0 < float(
                value
            ) < float("inf"):
                return False
        elif not re.fullmatch("[1-9][0-9]*", value):
            return False
    return True


def _proxy_target(args: list[str], logs: str, port: int = SSH_PORT) -> bool | None:
    """Only the interpreter's script operand and its own log-directory argument."""
    words = iter(args)
    script = next(words, "")
    while re.fullmatch("-[bBdEiIOPqsSuvRx]+", script):
        script = next(words, "")
    if re.match("-[bBdEiIOPqsSuvRx]*[WX]", script) or script == "--check-hash-based-pycs":
        return None
    if script == "--":
        script = next(words, "")
    if script.startswith("-") or os.path.basename(script).rstrip(". ").lower() != "egress_proxy.py":
        return False
    return _proxy_arguments(args, list(words), logs, port)


def _different_machine_path(value: str, expected: str) -> bool:
    """Exclude only a clear mismatch. Never resolve another process's relative path here."""
    path = value.replace("/", "\\").rstrip("\\").lower()

    if not path or path.startswith("-") or re.search(r"[~?%$]|[. ](\\|$)|\\\\", path):
        return False
    if re.match(r"^[a-z]:\\", path):
        return path != expected.lower()
    return "\\" not in path and ":" not in path and path != os.path.basename(expected).lower()


def _proxy_arguments(args: list[str], tail: list[str], logs: str, port: int) -> bool | None:
    if any(
        word in {"--", "-h"}
        or (word.startswith("--") and "--help".startswith(word))
        or (word.startswith("--se") and "--selftest".startswith(word))
        for word in tail
    ):
        return False
    options = [word for word in tail if word.startswith("--log")]
    if options != ["--log-dir"]:
        return None
    index = tail.index("--log-dir") + 1
    if index < len(tail) and _different_machine_path(tail[index], logs):
        return False
    return True if _serving_proxy(args, Path(logs).parent.parent, port) else None


def _tunnel_target(args: list[str], keys: Path, ssh_port: int) -> bool | None:
    """Only the SSH argument sequence from vm/egress_proxy.py is actionable."""


    if len(args) > 1 and all(word and not word.startswith("-") for word in args[:2]):
        return False
    endpoint_size = 3
    if (
        len(args) < endpoint_size
        or not args[-1].endswith("@127.0.0.1")
        or not args[-3].startswith(TUNNEL_MARK)
    ):
        return None
    account = args[-1].removesuffix("@127.0.0.1")
    port = args[-3].removeprefix(TUNNEL_MARK)
    if not re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_-]*", account):
        return None
    if not re.fullmatch("[0-9]{1,5}", port) or int(port) not in range(1, 65536):
        return None


    match args:
        case ["-i", identity, "-N", "-R" | "-L", _, "--", _]:
            if args[3] == "-L" or all(
                _different_machine_path(identity, str(keys / name))
                for name in ("harness_ed25519", "harness-account_ed25519")
            ):
                return False
    return True if _launched_tunnel(args, keys, account, port, ssh_port) else None


def _launched_tunnel(args: list[str], keys: Path, account: str, port: str, ssh_port: int) -> bool:
    key = "harness_ed25519" if account == "user" else "harness-account_ed25519"
    settings = (
        "BatchMode=yes",
        "IdentitiesOnly=yes",
        "IdentityAgent=none",
        "PreferredAuthentications=publickey",
        "PasswordAuthentication=no",
        "KbdInteractiveAuthentication=no",
        "ForwardAgent=no",
        "ForwardX11=no",
        "RequestTTY=no",
        "ConnectTimeout=10",
        "LogLevel=ERROR",
        "StrictHostKeyChecking=yes",
        f'UserKnownHostsFile="{keys / "known_hosts"}"',
        "GlobalKnownHostsFile=none",
        "ExitOnForwardFailure=yes",
        "ServerAliveInterval=15",
        "ServerAliveCountMax=3",
    )
    options = [word for value in settings for word in ("-o", value)]
    expected = [
        "-F",
        "none",
        "-i",
        str(keys / key),
        "-p",
        str(ssh_port),
        *options,
        "-N",
        "-R",
        TUNNEL_MARK + port,
        "--",
        args[-1],
    ]
    return args == expected


def _machines_own(vm: VmPaths, line: str, *, tunnel: bool = False) -> bool | None:
    """Discover plausible roles separately from the exact checks authorizing action."""
    logs, keys = str(vm.root / "logs" / "egress"), vm.root / "keys"
    if tunnel:
        if TUNNEL_MARK not in line.replace('"', ""):
            return False
    elif "egress_proxy.py" not in line.replace('"', "").lower():
        return False
    try:
        argv = command_arguments(line, strict=True)
    except (OSError, ValueError):
        return None
    program = WINDOWS_SSH if tunnel else vm.python_exe
    if not argv or argv[0].lower() != str(program).lower() or subprocess.list2cmdline(argv) != line:
        return None


    own = None
    for port in dict.fromkeys((EARLIER_SSH_PORT, SSH_PORT, getattr(vm, "ssh_port", SSH_PORT))):
        if tunnel:
            own = _tunnel_target(argv[1:], keys, port)
        else:
            own = _proxy_target(argv[1:], logs, port)
        if own is not None:
            break
    return own


def _vm_processes(vm: VmPaths) -> list[tuple[int, str, int | None]] | None:
    """The model's machine's proxy and tunnel processes, found by their command lines,
    each only if its program file is the machine's own Python or
    Windows' ssh (for a machine started by an older supervisor, which recorded no
    proxy; and for the check of the model's internet). (pid, program file, creation time) for
    each, with a missing time for an unverified candidate. None when the processes
    could not be listed."""
    rows = _process_rows(["python.exe", "ssh.exe"])
    if rows is None:
        return None
    found = []
    for row in rows:
        image, line = str(row.get("ExecutablePath") or ""), str(row.get("CommandLine") or "")
        pid = int(row.get("ProcessId") or 0)
        if pid in (0, os.getpid()):
            continue
        ssh_name_only = not image and str(row.get("Name") or "").lower() == WINDOWS_SSH.name.lower()
        if not line.strip() and (ssh_name_only or _is_program(image, [vm.python_exe, WINDOWS_SSH])):
            found.append((pid, image, None))
            continue
        proxy = (not image or _is_program(image, [vm.python_exe])) and _machines_own(vm, line)
        tunnel = (not image or _is_program(image, [WINDOWS_SSH])) and _machines_own(
            vm, line, tunnel=True
        )
        if proxy is None or tunnel is None or (not image and (proxy or tunnel)):
            found.append((pid, image, None))
        elif proxy or tunnel:
            who = row.get("Observation")
            found.append((pid, image, who[0] if who else None))
    return found


def way_out_absent(vm: VmPaths) -> bool:
    """Neither the machine's proxy nor its tunnel runs. Not known is not enough.

    Any Python or ssh on the PC that is just closing is listed without its program and command line.
    So what could not be told is looked at once more: it counts only while that very process is
    there and still cannot be told."""
    found = _vm_processes(vm)
    if not found:
        return found == []
    unknown = {pid for pid, image, _ in found if not image}
    if len(unknown) < len(found):
        return False
    time.sleep(1)
    again = _vm_processes(vm)
    return again is not None and all(not image and pid not in unknown for pid, image, _ in again)


def cut_way_out(vm: Optional[VmPaths],
                find: Callable[[VmPaths], list[tuple[int, str]]] = _vm_processes
                ) -> tuple[bool, str]:
    """Step 1: end the egress proxy (its ssh tunnel is in its own kill-on-close job)."""
    if vm is None:
        return True, "this life has no machine, so there is no way out to cut"
    closed = "the model's way out was already closed: no egress proxy was running"
    record = read_record(vm.run / "proxy.pid")
    said = []
    if record is not None and not identified(record):
        said.append(f"the egress proxy's record (process {record['pid']}) has no creation time, "
                    f"so it was not acted on")
    elif record is not None:
        outcome = end_process(record["pid"], record["created"], [vm.python_exe])
        if outcome in ("ended", "gone", "not ours"):
            _drop(vm.run / "proxy.pid")
        if outcome in ("ended", _EXIT_UNCONFIRMED):
            proxy = f"the egress proxy (process {record['pid']})"
            message = f"the model's way out is cut: {proxy} was ended"
            return outcome == "ended", message if outcome == "ended" else f"{proxy} {outcome}"
        if outcome not in ("gone", "not ours"):
            said.append(f"the egress proxy (process {record['pid']}) {outcome}")



    found = find(vm)
    if found is None:
        return False, "; ".join(
            [*said, "NOT KNOWN: the processes could not be listed to verify the proxy and tunnel"]
        )


    verified = _with_times(found)
    outcomes = [(pid, end_process(pid, created, [image])) for pid, image, created in verified]
    ended = [pid for pid, outcome in outcomes if outcome == "ended"]
    failed = [f"process {pid} {outcome}" for pid, outcome in outcomes
              if outcome not in ("ended", "gone", "not ours")]
    if len(verified) != len(found):
        failed.append("NOT KNOWN: a process identity could not be verified")
    if failed:
        return False, "; ".join(said + [f"the model's way out could not be cut: {'; '.join(failed)}"])
    if ended:
        return True, "; ".join(
            said
            + [
                f"the model's way out is cut: the egress proxy and its tunnel (processes "
                f"{', '.join(map(str, ended))}, found by its command line) were ended"
            ]
        )
    if said and record is not None and identified(record):
        return False, "; ".join(said)
    return True, "; ".join(said + [closed])


def _with_times(found: Sequence[tuple]) -> list[tuple[int, str, int]]:
    """Only observations with their own creation time. Never fill in missing times."""
    return [
        (pid, image, created)
        for pid, image, *times in found
        if times and type(created := times[0]) is int and created > 0
    ]


def _wait_free(s: Settings, seconds: float, sleep: Callable[[float], None]) -> bool:
    end = time.monotonic() + seconds
    while harness_running(s.lock_path):
        if time.monotonic() >= end:
            return False
        sleep(0.1)
    return True


def _stop_record(path: Path, role: str, said: list[str]) -> tuple[dict | None, bool]:
    """Return the usable record and whether the read left an unresolved process."""
    try:
        record = read_record(path, strict=True)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        said.append(f"the {role}'s record could not be verified, so it was not acted on")
        return None, True
    if record is not None and not identified(record):
        said.append(
            f"the {role}'s record (process {record['pid']}) has no creation time, "
            "so it was not acted on"
        )
        return None, True
    return record, False


def server_programs(s: Settings, record: dict | None = None) -> list[str]:
    """The program names the recorded model server may have. The record of an engine of the owner's
    own names its program itself (own_engine). While the place file cannot be read and
    the life names none, it may be either engine; the record's id and creation time still decide."""
    own = record.get("program") if record else None
    if isinstance(own, str) and own:
        return [own]
    unknown = s.server_program.parent == place.NOWHERE
    return [s.server_program.name, *(["python.exe"] if unknown else [])]


def end_job(name: str, wait: float = END_WAIT_SECONDS) -> str:
    """End everything in the job of this name (own_engine: also what its program's programs
    started). "gone": there is no such job any more, so nothing of it runs. Else what is wrong."""
    if sys.platform != "win32" or not re.fullmatch(r"Local\\harness-engine-[0-9a-f]{32}", name):
        return "NOT KNOWN: the engine's job has another name"
    from .world.shell import _running_in

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenJobObjectW.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_wchar_p]
    k32.OpenJobObjectW.restype = ctypes.c_void_p
    k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.OpenJobObjectW(0x4 | 0x8, False, name)
    if not handle:
        error = ctypes.get_last_error()
        absent = 2
        return "gone" if error == absent else f"NOT KNOWN: its job was not opened (error {error})"
    try:
        if not k32.TerminateJobObject(handle, 1):
            return f"its programs could not be ended (Windows error {ctypes.get_last_error()})"
        job, end = SimpleNamespace(handle=handle), time.monotonic() + wait
        while left := _running_in(job):
            if time.monotonic() > end:
                return f"{left} of its programs still run"
            time.sleep(0.05)
        return "ended"
    finally:
        k32.CloseHandle(handle)


def _windows_started() -> float:
    """When this Windows was started."""
    tick = ctypes.WinDLL("kernel32").GetTickCount64
    tick.restype = ctypes.c_ulonglong
    return time.time() - tick() / 1000


def _of_an_earlier_windows(server: dict) -> bool:
    """An own engine's record from before the PC's last start: nothing it names can still run."""
    created = server.get("created")
    if type(server.get("port")) is not int or type(created) is not int or sys.platform != "win32":
        return False
    created = created / 1e7 - 11_644_473_600
    return created < _windows_started() - 60


def _still_answers(server: dict) -> str:
    """An own engine's port after its end. A silent one shows that it handed its work to nobody."""
    port = server.get("port")
    if type(port) is not int or _of_an_earlier_windows(server):
        return ""
    try:
        holders = tcp_listeners().get(port)
    except OSError as error:
        return f"NOT KNOWN: whether something still answers at port {port} ({error})"
    if not holders:
        return ""
    named = (f"{Path(who[1]).name if who else 'a program'} (process {pid})"
             for pid in sorted(holders) for who in [identity(pid)])
    return (
        f"at port {port} of the engine {', '.join(named)} still answers; the harness did not start"
        " it or cannot end it: close it in its own window or in Task Manager"
    )


def _stop_recorded_server(s: Settings, said: list[str]) -> bool:
    path = s.data_dir / SERVER_RECORD
    server, unknown = _stop_record(path, "model server", said)
    if server is None or _of_an_earlier_windows(server):
        if server is not None:
            _drop(path)
        return not unknown
    pid = server["pid"]
    job = end_job(server["job"]) if isinstance(server.get("job"), str) else "gone"
    if job not in ("ended", "gone"):
        said.append(f"the engine program (process {pid}): {job}")
        return False
    outcome = end_process(pid, server["created"], server_programs(s, server))
    if job == "ended" and outcome in ("gone", "not ours"):
        outcome = "ended"
    left = "" if outcome == "not ours" else _still_answers(server)
    if left:
        said.append(left)
        return False
    if outcome == "not ours":
        return True
    if outcome not in ("ended", "gone"):
        said.append(f"the model server (process {pid}) {outcome}")
        return False
    if outcome == "ended":
        said.append(f"the model server (process {pid}) was ended")
    _drop(path)
    return True


class VerifiedHarnessExit(NamedTuple):
    """The process exited and released the lock. Other parts of the step may have failed."""

    ok: bool
    detail: str


class HarnessAlreadyFree(NamedTuple):
    """The lock is free but only a caller with a prior observation can verify exit."""

    ok: bool
    detail: str


def _harness_active(s: Settings, record: dict | None) -> bool | None:
    if harness_running(s.lock_path):
        return True
    if record is None:
        return False
    who, known = _looked_at(record["pid"])
    if not known:
        return None
    return bool(who and who[0] == record["created"] and _is_program(who[1], PYTHON_PROGRAMS))


def _record_forced_stop(s: Settings, record: dict, said: list[str]) -> bool:
    try:
        said.append(mark_stopped(s, record))
    except Exception as error:
        said.append(f"the archive update was not confirmed ({type(error).__name__})")
        return False
    return True


def stop_harness_now(
    s: Settings,
    grace: float = EMERGENCY_GRACE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    mark: bool = True,
    *,
    ran: bool = False,
) -> tuple[bool, str]:
    """Step 2 (the stop request "at once" is already written): wait up to `grace`
    for the harness to end by itself, then end it by force, and the model server
    too. Lock release cannot confirm an unresolved harness or server exit. `ran`: this stop
    saw it run, so one gone by now is never said not to have been running."""
    said = []
    outcome = None
    was_running = harness_running(s.lock_path)
    if was_running and grace > 0 and _wait_free(s, grace, sleep):
        said.append(f"the harness stopped at once by itself (within {grace:g} seconds)")
    record, harness_unknown = _stop_record(s.data_dir / HARNESS_RECORD, "harness", said)
    active = _harness_active(s, record)
    if active is None:
        harness_unknown = True
        said.append("NOT KNOWN: the recorded harness process could not be inspected")
    elif active:
        if record is None:
            harness_unknown = True
            said.append("the harness still runs, but which process it is was not recorded, "
                        "so it was not ended")
        else:
            outcome = end_process(record["pid"], record["created"], PYTHON_PROGRAMS)
            if outcome == "ended":
                _wait_free(s, END_WAIT_SECONDS, sleep)
                said.append(f"the harness (process {record['pid']}) was ended by force")
            elif outcome in ("gone", "not ours"):
                _wait_free(s, 1.0, sleep)
                said.append(
                    "the harness had just ended"
                    if outcome == "gone"
                    else "the process no longer matched the harness record and was left alone"
                )
            else:
                harness_unknown = True
                said.append(f"the harness (process {record['pid']}) {outcome}")
    elif not said:
        said.append(
            "the harness has ended"
            if was_running
            else STOPPED_BEFORE
            if ran
            else "the harness was not running"
        )
    server_stopped = _stop_recorded_server(s, said)
    if harness_running(s.lock_path) or harness_unknown:
        return False, "; ".join(said)
    if outcome in ("ended", "gone"):
        recorded = not mark or outcome != "ended" or _record_forced_stop(s, record, said)
        return VerifiedHarnessExit(server_stopped and recorded, "; ".join(said))


    return HarnessAlreadyFree(server_stopped, "; ".join(said))


STOPPED_BEFORE = "the harness ran when this stop began and had stopped before this step"
NOT_WRITTEN_YET = ("the life's record (marked as stopped) is not written yet: its archive is "
                   "busy; it is tried on while the checks run, and what came of it is said "
                   "after them")


class LifeMarking:
    """Step 4's marking (`mark_stopped`) in a thread of its own, bounded: every statement
    of it waits for a busy archive only for the time left until `give_up` seconds after it
    began, so no thread is left waiting once its outcome has been said."""

    def __init__(self, s: Settings, before: "Before", give_up: float):
        self.s, self.before = s, before
        self.give_up = give_up
        self.deadline = time.monotonic() + give_up
        self.out: list[tuple[bool, str]] = []
        self.thread = threading.Thread(target=self._mark, daemon=True)
        self.thread.start()

    def _mark(self) -> None:
        try:
            self.out.append((True, mark_stopped(
                self.s, self.before.harness,
                busy_seconds=max(0.05, self.deadline - time.monotonic()))))
        except Exception as e:
            busy = "locked" in str(e) or "busy" in str(e)
            self.out.append((False, "" if busy else f"{type(e).__name__}: {e}"))

    def wait(self, seconds: float) -> bool:
        """Whether it has finished (marked, or given up) within `seconds` more."""
        self.thread.join(max(0.0, seconds))
        return not self.thread.is_alive()

    def outcome(self) -> tuple[bool, str]:
        """Waited for to its bound; what it did. Never a failure of the stop: a life that
        could not be marked is left to Start the model.cmd (PENDING_MARK), and that is said."""
        self.wait(self.deadline - time.monotonic() + 1.0)
        if self.out and self.out[0][0]:
            return True, self.out[0][1]
        why = (f"its archive could not be written ({self.out[0][1]})"
               if self.out and self.out[0][1] else
               f"its archive was still busy {self.give_up:g} seconds after this step began")
        if not identified(self.before.harness):


            return True, (f"the life's record (marked as stopped) could not be written: {why}; "
                          f"which harness ran could not be told, so the life is left as it was "
                          f"and the model's next start records the stop as an unclean one; everything "
                          f"else said here stands")
        return True, (f"the life's record (marked as stopped) could not be written yet: {why}; "
                      + leave_mark_to_resume(self.s, self.before, why))


def leave_mark_to_resume(s: Settings, before: "Before", why: str = "") -> str:
    """The note that leaves the life's mark to Start the model.cmd's `resume` (PENDING_MARK): the
    record of the harness that ran as the stop began (only an identified one: `LifeMarking`),
    and why the stop could not write the mark. What is said of it."""
    try:
        path = s.data_dir / PENDING_MARK
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"harness": before.harness, "why": why}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        return (f"the note for Start the model.cmd could not be written either ({e}), so the model's next start "
                f"records the stop as an unclean one; everything else said here stands")
    return ("Start the model.cmd writes it before the model is started; everything else said here stands")


def mark_life(s: Settings, before: "Before", seconds: Optional[float] = None,
              pending: Optional[list] = None) -> tuple[bool, str]:
    """Step 4, after the model's machine is frozen: the life marked as stopped (`mark_stopped`)
    when a harness ran as the stop began and none runs now, however it ended: by force,
    or by itself without finishing its own record. A best effort that never fails a stop
    and holds up no step: it comes after them, and waits `seconds` (LIFE_MARK_SECONDS) for
    a busy archive. Not done by then: with `pending`, the marking is put there and goes on
    beside the checks (its outcome said after them, `LifeMarking.outcome`); without it, it
    is waited for to its bound. Never done: left to Start the model.cmd's `resume`."""
    if not before.running:
        return True, "left as it was: no harness was running when the stop began"
    record = read_record(s.data_dir / HARNESS_RECORD)
    if harness_running(s.lock_path) or (
            identified(record) and is_ours(record["pid"], record["created"], PYTHON_PROGRAMS)):
        return False, "left as it was: the harness still runs"
    if not s.db_path.exists():
        return True, "left as it was: the life has no archive yet"
    seconds = LIFE_MARK_SECONDS if seconds is None else seconds
    if not identified(before.harness):



        return LifeMarking(s, before, seconds).outcome()
    marking = LifeMarking(s, before, max(seconds, LIFE_MARK_GIVE_UP_SECONDS))
    if marking.wait(seconds) or pending is None:
        return marking.outcome()
    pending.append(marking)
    return True, NOT_WRITTEN_YET


def mark_left_by_the_stop(s: Settings, vm: Optional["VmPaths"], seconds: float) -> str:
    """`resume`, before anything it undoes: the life's mark that an emergency stop could not
    write (its note, PENDING_MARK), written now under the power lock while no harness of the
    life runs, with the record of the harness that stop ended (so a life another harness has
    taken up since is left as it is). The note is then removed. What is said ("" for
    nothing worth saying: no note, or the stop's own thread had written it after all)."""
    path = s.data_dir / PENDING_MARK
    if not path.exists():
        return ""
    why = "its archive was busy"
    with PowerLock(s, vm, seconds) as lock:
        if not lock.held or harness_running(s.lock_path):

            return (f"The note of the emergency stop that the life is still to be marked as "
                    f"stopped ({path}) was kept: "
                    + ("the power lock could not be had" if not lock.held else
                       "a harness of the life runs")
                    + "; it is acted on at the next start, unless a harness takes the life up "
                    "first.")
        try:
            note = json.loads(path.read_text(encoding="utf-8"))
            harness = note.get("harness")
            if not identified(harness):
                raise ValueError("it holds no record of which harness ran")
            if isinstance(note.get("why"), str) and note["why"]:
                why = note["why"]
        except (OSError, ValueError, AttributeError) as e:
            text = (f"its note ({path}) could not be read ({type(e).__name__}: {e}), so the life "
                    f"was left as it was")
        else:
            try:
                text = mark_stopped(s, harness, busy_seconds=LIFE_MARK_GIVE_UP_SECONDS)
            except Exception as e:
                text = (f"the life could not be marked as stopped ({type(e).__name__}: {e}); the model's "
                        f"next start records the stop as an unclean one")
        try:
            path.unlink()
        except OSError:
            pass
    if text == "the life was already marked as stopped" or text.startswith("left as it was"):
        return ""
    if text == "the life is marked as stopped":
        return (f"The life is marked as stopped now: the emergency stop could not write that "
                f"({why}), so this start did.")
    return f"The emergency stop could not mark the life as stopped, and this start could not either: {text}."


def _forced_stop_record(s: Settings, store) -> str:
    """An outside stop can establish immediacy alone. Keep the earlier wording
    unless the effective or, as a fallback, saved setting enables the new one."""
    if isinstance(s, StopDefaults):
        try:
            saved = store.get(BEGUN_WITH)
        except Exception:

            saved = None
        enabled = isinstance(saved, dict) and saved.get("stop_record_kind") is True
    else:
        enabled = getattr(s, "stop_record_kind", False) is True
    return naming.AT_ONCE[None] if enabled else naming.STOPPED_AT_ONCE


def mark_stopped(s: Settings, harness: Optional[dict] = None,
                 busy_seconds: Optional[float] = None) -> str:
    """A harness ended by force left its life marked as running. The life is marked
    as stopped at once, as the harness itself records a stop at once, so that its
    next start tells the model the stop as it tells every stop from outside. The heartbeat
    (the last moment the model was known to run) is left as it is, so the gap the model is told
    counts from then. `harness`: the record of the harness that was ended (id and
    creation time); a life its start did not take up (the life names another process as
    the one that ran it: it was ended before its own start had marked the life, after a
    crash of the run before, say) is left as it is, so the record of how the run before
    ended stands. So is a life where either side cannot be told (no identified `harness`,
    or a life that names no process as the one that ran it: its take-up could not read its
    own record): marking it could record a crash as this stop; left as it
    is, the next start records it as an unclean end, which the model is told as any stop. No
    clock decides it. (Only what was committed is in the archive; a reply or a call that
    was under way is taken up again from there, as after any crash.)"""
    from . import archive as A
    from .archive import Archive
    from .store import BUSY_TIMEOUT_SECONDS, Store
    store = Store(s.db_path, busy_seconds=BUSY_TIMEOUT_SECONDS if busy_seconds is None
                  else busy_seconds)
    try:
        with store.tx():
            if not store.get("alive"):
                return "the life was already marked as stopped"
            run_by = store.get("run_by")
            if not identified(harness) or not isinstance(run_by, dict):
                return ("left as it was: which harness ran could not be told, so the record of "
                        "how its run ended is left to its next start")
            if (run_by.get("pid"), run_by.get("created")) != (harness["pid"],
                                                               harness["created"]):
                return ("left as it was: the harness was ended before it had taken the life up, "
                        "so the record of how its run before ended stands")
            Archive(store).append(
                A.SYSTEM,
                A.HARNESS,
                _forced_stop_record(s, store),
                context_no=store.get("context_no"),
                searchable=False,
            )
            store.set("alive", False)
    finally:
        store.close()
    return "the life is marked as stopped"


def freeze_machine(vm: Optional[VmPaths]) -> tuple[bool, str]:
    """Step 3: pause QEMU through QMP, so nothing more runs inside the model's machine;
    if no control socket answers, end QEMU."""
    if vm is None:
        return True, "this life has no machine to freeze"
    observed = _machine_processes(vm)
    unseen = observed.unseen
    if observed.absent:
        return True, "the model's machine was not running"
    if not observed.verified and observed.error:
        return _pause_unlisted(vm, observed)
    answers, where = _qmp_any(vm, "stop", "query-status")
    if answers is None:
        if unseen and not observed.verified:
            return False, (
                f"a QEMU process (process {', '.join(map(str, unseen))}) is there and could not "
                f"be looked at, and no control socket answered ({where}), so the model's "
                "machine is not known to be frozen"
            )
        return _freeze_without_socket(observed, where)
    return _pause_result(_action_status(answers), where, unseen)


def _pause_result(status, where, unseen):
    tail = ""
    if unseen:
        tail = f"; QEMU process {', '.join(map(str, unseen))} could not be inspected"
    if status.get("running") is False:
        ok, text = _not_running(status, where, "QEMU", tail)
        if ok:
            return True, f"the model's machine is frozen: paused through QMP ({where}){tail}"
        return False, text
    if status.get("running") is True:
        return False, f"NOT FROZEN: QEMU still reports it running ({where}){tail}"
    return False, f"NOT KNOWN TO BE FROZEN: QEMU did not confirm a pause ({where}){tail}"


def _action_status(answers):
    """Only an explicit query-status response following the requested action."""
    match answers:
        case [dict(), dict() as status]:
            return status
    return {}


def _pause_unlisted(vm: VmPaths, observed: _MachineProcesses) -> tuple[bool, str]:
    """An unreadable recorded candidate still warrants the independent socket request."""
    reason = f"NOT KNOWN TO BE FROZEN: QEMU could not be listed ({observed.error})"
    if not observed.unseen:
        return False, reason
    answers, where = _qmp_any(vm, "stop", "query-status")
    reply = "the control socket answered" if answers is not None else "no control socket answered"
    return False, f"{reason}. The configured pause was attempted and {reply} ({where})"


def _freeze_without_socket(observed: _MachineProcesses, where: str) -> tuple[bool, str]:
    """Use only identities established before asking QEMU to pause."""
    outcomes = [
        (pid, end_process(pid, created, [image]))
        for pid, (created, image) in observed.verified.items()
    ]
    words = {"ended": "was ended", "gone": "had already ended"}
    said = "; ".join(
        f"QEMU ({_processes([{'pid': p} for p, got in outcomes if got == outcome])}) "
        + words.get(outcome, outcome)
        for outcome in dict.fromkeys(outcome for _, outcome in outcomes)
    )
    if not observed.complete or not outcomes:
        reason = "NOT KNOWN TO BE FROZEN: not all possible QEMU processes could be verified"
        return False, f"{reason}; {said}" if said else reason
    if any(outcome not in words for _, outcome in outcomes):
        return False, f"the model's machine could not be frozen ({where}), and {said}"
    joined = "so" if any(outcome == "ended" for _, outcome in outcomes) else "and"
    return True, (
        f"the model's machine is stopped: no control socket answered ({where}), {joined} {said}"
    )








def tcp_listeners() -> dict[int, set[int]]:
    """Every TCP port listened on on this PC (IPv4 and IPv6), with the processes that
    listen on it, from Windows' own table. OSError when it cannot be read."""
    found: dict[int, set[int]] = {}
    for _address, port, pid in tcp_sockets():
        found.setdefault(port, set()).add(pid)
    return found


def tcp_sockets() -> list[tuple[str, int, int]]:
    """The same with the address each listens at: (address, port, process)."""
    if sys.platform != "win32":
        from .unix_runtime import tcp_sockets as unix_sockets

        return unix_sockets()
    import struct
    from ctypes import wintypes
    iphlp = ctypes.WinDLL("iphlpapi")
    table = iphlp.GetExtendedTcpTable
    table.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                      wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    table.restype = wintypes.DWORD
    found: list[tuple[str, int, int]] = []


    for family, address_at, long, row, port_at, pid_at in (
        (2, 4, 4, 24, 8, 20),
        (23, 0, 16, 56, 20, 52),
    ):
        size = wintypes.DWORD(0)
        for _ in range(5):
            buffer = ctypes.create_string_buffer(max(size.value, 4))
            error = table(buffer, ctypes.byref(size), False, family, 3, 0)
            if error != 122:
                break
        if error:
            raise OSError(f"Windows' table of listening ports could not be read (error {error})")
        raw = buffer.raw
        for n in range(struct.unpack_from("<I", raw, 0)[0]):
            at = 4 + n * row
            port = struct.unpack_from(">H", raw, at + port_at)[0]
            address = str(ip_address(raw[at + address_at : at + address_at + long]))
            found.append((address, port, struct.unpack_from("<I", raw, at + pid_at)[0]))
    return found


def processes_named(program: str, parents: bool = False) -> list:
    """The ids of the processes running a program of this file name (as Windows lists
    them); with `parents`, (id, parent's id) pairs. OSError when the list cannot be read."""
    if sys.platform != "win32":
        from .unix_runtime import processes_named as unix_named

        return unix_named(program, parents)
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = k32.CreateToolhelp32Snapshot(0x2, 0)
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        raise OSError(f"the processes could not be listed (Windows error {ctypes.get_last_error()})")
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        found, more = [], k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if os.path.normcase(entry.szExeFile) == os.path.normcase(program):
                found.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID))
                             if parents else int(entry.th32ProcessID))
            more = k32.Process32NextW(snapshot, ctypes.byref(entry))
        error = ctypes.get_last_error()
        no_more_files = 18
        if error != no_more_files:
            raise OSError(f"the process listing was incomplete (Windows error {error})")
        return found
    finally:
        k32.CloseHandle(snapshot)


@dataclass
class Before:
    """What the checks look for, taken before step 1: the proxy's records (run\\proxy.pid,
    and its own logs\\egress\\proxy-port.json), the harness's and the model server's
    records, and QEMU."""
    proxies: list
    harness: Optional[dict] = None
    server: Optional[dict] = None
    qemu: Optional[int] = None
    running: bool = False


def proxy_records(vm: Optional[VmPaths]) -> list[dict]:
    """The proxy as recorded now: by its supervisor (run\\proxy.pid) and by itself, with
    its port (proxy-port.json). The proxy's own file is never removed, so it is taken
    only when it names the process the supervisor recorded (id and creation time):
    one left by an earlier proxy is ignored."""
    if vm is None:
        return []
    record, port = read_record(vm.run / "proxy.pid"), read_record(vm.port_file)
    if port and not (record and port["pid"] == record["pid"]
                     and port.get("created") == record.get("created")):
        port = None
    return [r for r in (record, port) if r]


def harness_seen(s: Settings) -> Before:
    """Which harness runs, before the marks of an emergency stop can end it: its record and one
    look at that process, nothing that waits (the lock is looked at after the marks). One that
    has no record yet and ends at the first mark is not seen."""
    found = Before([])
    with contextlib.suppress(Exception):
        record = read_record(s.data_dir / HARNESS_RECORD)
        if identified(record) and is_ours(record["pid"], record["created"], PYTHON_PROGRAMS):
            found.harness, found.running = record, True
    return found


def before_steps(s: Settings, vm: VmPaths | None, seen: Before | None = None) -> Before:
    """The harness first: it may already be ending, and QEMU is looked for in the PC's list of
    processes, which takes a moment. `seen` (`harness_seen`) stays true of one gone since."""
    found = seen or Before([])
    for name, take in (
        ("harness", lambda: read_record(s.data_dir / HARNESS_RECORD) or found.harness),
        (
            "running",
            lambda: found.running
            or harness_running(s.lock_path)
            or (
                identified(found.harness)
                and is_ours(found.harness["pid"], found.harness["created"], PYTHON_PROGRAMS)
            ),
        ),
        ("proxies", lambda: proxy_records(vm)),
        ("server", lambda: read_record(s.data_dir / SERVER_RECORD)),
        ("qemu", lambda: qemu_pid(vm) if vm is not None else None),
    ):
        try:
            setattr(found, name, take())
        except Exception:
            pass
    return found


def _unique(records: list) -> list[dict]:
    """One record per process, by id and creation time (what two records of it say,
    together); never this process."""
    out: dict[tuple, dict] = {}
    for r in records:
        if r and r["pid"] != os.getpid():
            merged = out.setdefault((r["pid"], r.get("created")), {})
            for key, value in r.items():
                if merged.get(key) is None:
                    merged[key] = value
    return list(out.values())


def _processes(records: list[dict]) -> str:
    pids = list(dict.fromkeys(str(r["pid"]) for r in records))
    return ("process " if len(pids) == 1 else "processes ") + ", ".join(pids)


def _looked_at(pid: int) -> tuple[Optional[tuple[int, str]], bool]:
    """identity(pid), and whether what it says is known: (None, True) when the process
    does not run; (None, False) when it could not be looked at (access denied, ...)."""
    if not pid:
        return None, True
    if sys.platform != "win32":
        who = identity(pid)
        if who is not None:
            return who, True
        return None, _unix_ended(int(pid))
    from ctypes import wintypes
    k32 = _kernel32()
    handle = k32.OpenProcess(_QUERY_LIMITED, False, int(pid))
    if not handle:
        return None, ctypes.get_last_error() == 87
    try:
        who = _who(k32, handle)
        if who is not None:
            return who, True
        code = wintypes.DWORD()
        return None, bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and \
            code.value != _STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _unix_ended(pid: int) -> bool:
    """Whether process pid is known to have ended, off Windows. A process that has ended
    but is not yet waited for by its parent (a zombie) counts as ended."""
    if sys.platform == "darwin":
        try:
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            buf = ctypes.create_string_buffer(4096)
            ctypes.set_errno(0)
            if libproc.proc_pidpath(pid, buf, len(buf)) > 0:
                return False
            return ctypes.get_errno() == 3
        except (OSError, AttributeError):
            return False
    try:
        state = Path("/proc/" + str(pid) + "/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state == "Z"
    except FileNotFoundError:
        return True
    except (OSError, IndexError):
        return False


def _named_once(program: str) -> Callable[[], Optional[set[int]]]:
    """The ids of the processes named `program`, listed once when first asked; None
    when they cannot be listed."""
    taken: list = []

    def named() -> Optional[set[int]]:
        if not taken:
            try:
                taken.append(set(processes_named(program)))
            except OSError:
                taken.append(None)
        return taken[0]
    return named


def _runs_as(pid: int, created: Optional[int], program: Path,
             named: Callable[[], Optional[set[int]]]) -> Optional[bool]:
    """Whether process `pid` runs now from `program` (started at `created`, when
    known); None when that is not known: it could not be looked at, and a process of
    that file name has that id (or the processes could not be listed)."""
    who, known = _looked_at(pid)
    if who is not None:
        return (created is None or who[0] == created) and _is_program(who[1], [program])
    if known:
        return False
    pids = named()
    return None if pids is None or pid in pids else False


def _command_line(pid: int) -> Optional[str]:
    """One process's command line, as Windows lists it; None when it cannot be read."""
    rows = _process_rows([], where=f"ProcessId={int(pid)}")
    if not rows or not isinstance(rows[0].get("CommandLine"), str):
        return None
    return rows[0]["CommandLine"]











def _elevated(pid: int) -> Optional[bool]:
    """Whether a process runs with administrator rights (its token is elevated); None when
    that could not be read. Looking only: limited query rights, its token opened to query."""
    if sys.platform != "win32" or not pid:
        return None
    from ctypes import wintypes
    k32 = _kernel32()
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                           wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    handle = k32.OpenProcess(_QUERY_LIMITED, False, int(pid))
    if not handle:
        return None
    try:
        token = wintypes.HANDLE()
        if not advapi.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):
            return None
        try:
            value, size = wintypes.DWORD(), wintypes.DWORD()
            if not advapi.GetTokenInformation(token, 20, ctypes.byref(value),
                                              ctypes.sizeof(value), ctypes.byref(size)):
                return None
            return bool(value.value)
        finally:
            k32.CloseHandle(token)
    finally:
        k32.CloseHandle(handle)


def _parent_id(pid: int) -> Optional[int]:
    """The id of the process that started `pid`, as Windows' process list gives it (it may
    have ended since, and its id be taken by another); None when not known."""
    if sys.platform != "win32" or not pid:
        return None
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = k32.CreateToolhelp32Snapshot(0x2, 0)
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return None
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        more = k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if int(entry.th32ProcessID) == int(pid):
                return int(entry.th32ParentProcessID)
            more = k32.Process32NextW(snapshot, ctypes.byref(entry))
        return None
    finally:
        k32.CloseHandle(snapshot)


def _started_at(created: int) -> str:
    """A process's creation time (Windows' count of 100 ns since 1601), as a local time."""
    return time.strftime("%Y-%m-%d %H:%M:%S",
                         time.localtime(created / 10_000_000 - 11_644_473_600))


def unread_process(pid: int) -> str:
    """A process listed among the Pythons whose command line could not be read, said as
    exactly as this process can: its id, program file, start time, the process that started
    it, and why its command line could not be read when that is known. Looking only; never
    raises, never waits."""
    try:
        who = identity(pid)
        if who is None:
            return f"process {pid}"
        created, image = who
        parts = [os.path.basename(image), image, f"started {_started_at(created)}"]
        parent = _parent_id(pid)
        if parent:
            up, known = _looked_at(parent)
            if up is None and not known:
                parts.append(f"started by process {parent}, which could not be looked at")
            elif up is None:
                parts.append(f"started by process {parent}, which has ended")
            elif up[0] > created:
                parts.append(f"started by process {parent}, which has ended (its id now belongs "
                             f"to a later process)")
            else:
                parts.append(f"started by process {parent} ({os.path.basename(up[1])})")
        if _elevated(pid) and _elevated(os.getpid()) is False:
            parts.append("it runs with administrator rights and this process does not, so its "
                         "command line cannot be read from here")
        return f"process {pid} ({', '.join(parts)})"
    except Exception:
        return f"process {pid}"


def _unseen(pid: int) -> bool:
    """Whether process `pid` could not be looked at on Windows (it may run: access denied)."""
    return sys.platform == "win32" and _looked_at(pid) == (None, False)


def _ended(pid: int) -> bool:
    """Whether process `pid` is known to have ended (not running now, as Windows says)."""
    who, known = _looked_at(pid)
    return who is None and known


def unread_harnesses(pids: Sequence[int]) -> str:
    """The words for Python processes listed whose command lines could not be read, so that
    whether each is a harness could not be told: what each is, as far as can be said."""
    pids = list(dict.fromkeys(pids))
    one = len(pids) == 1
    return (
        f"whether {'this process is' if one else 'these processes are'} a harness could not "
        f"be told, because {'its command line' if one else 'their command lines'} could not be "
        "read: "
        + "; ".join(unread_process(pid) for pid in pids)
        + ". To check elevation, see Task Manager > Details > Elevated."
    )


def _network_evidence(pid, image, times, who) -> tuple[bool, str]:
    if not who or not times or times[0] != who[0] or not _is_program(who[1], [image]):
        return False, f"the identity of process {pid} could not be verified"
    return True, (
        f"process {pid} ({os.path.basename(image)}), the model's machine's egress proxy "
        "or ssh tunnel (found by its command line), still runs"
    )


def check_internet(vm: Optional[VmPaths], before: Before,
                   listeners: Optional[Callable[[], dict]] = None,
                   find: Callable[[VmPaths], Optional[list[tuple[int, str]]]] = _vm_processes,
                   lines: Callable[[int], Optional[str]] = None) -> tuple[bool, str]:
    """The model's internet is cut: no recorded proxy process of the model's machine runs (by process
    id and creation time), nothing of the model's machine listens on the proxy's port or any
    other (a process of the model's machine's Python that listens counts unless its command line
    shows it is not the model's machine's: a test run of the proxy, which is never the model's way out),
    and no proxy or ssh tunnel of the model's machine runs (found by their command lines). What
    could not be looked at is "not known", never "cut"."""
    if vm is None:
        return True, "cut: this life has no machine, so the model has no way out to the internet"
    records = _unique(before.proxies + proxy_records(vm))
    ports = sorted({int(r["port"]) for r in records if isinstance(r.get("port"), int)})
    named = _named_once(vm.python_exe.name)
    try:
        table = (listeners or tcp_listeners)()
    except OSError as e:
        return False, (f"NOT KNOWN TO BE CUT: which ports are listened on could not be read "
                       f"({e})")
    found = find(vm)
    machines = {item[0] for item in found or []} | {r["pid"] for r in records}
    problems, unknown, notes, running = [], [], [], set()
    for r in records:
        state = _runs_as(r["pid"], r.get("created"), vm.python_exe, named)
        if state:
            running.add(r["pid"])
            problems.append(f"the proxy process recorded for the model's machine (process {r['pid']}) "
                            f"still runs")
        elif state is None:
            unknown.append(f"whether the proxy process recorded for the model's machine (process "
                           f"{r['pid']}) still runs could not be looked at")
    for port, pids in sorted(table.items()):
        for pid in sorted(pids):
            state = _runs_as(pid, None, vm.python_exe, named)
            if state and port not in ports and pid not in machines:


                line = None if found is None else (lines or _command_line)(pid)
                own = None if line is None else _machines_own(vm, line)
                if own is None:
                    unknown.append(
                        f"whether process {pid}, of the model's machine's Python, listening on "
                        f"port {port}, is the model's machine's proxy could not be determined "
                        "(its command line was unavailable or inconclusive)"
                    )
                    continue
                if not own:
                    notes.append(f"process {pid}, of the model's machine's Python, listens on port {port}, "
                                 f"but its command line is not the model's machine's proxy's: not the model's way "
                                 f"out, left alone")
                    continue
            if state:
                running.add(pid)
                problems.append(f"process {pid} still listens on the proxy's port 127.0.0.1:{port}"
                                if port in ports else
                                f"process {pid}, of the model's machine's Python, listens on port {port}")
            elif state is None:
                unknown.append(f"which program process {pid} (named {vm.python_exe.name}), "
                               f"listening on port {port}, runs could not be looked at")
            elif port in ports:
                who = identity(pid)
                notes.append(f"port {port} is now listened on by process {pid} "
                             f"({who[1] if who else 'not known'}), which is not the model's machine's "
                             f"Python, so not the proxy")
    if found is None:
        unknown.append("the model's machine's egress proxy and ssh tunnel could not be looked for by "
                       "their command lines (the processes could not be listed)")
    for pid, image, *times in found or []:
        who, known = _looked_at(pid)
        if pid in running or (who is None and known):
            continue
        verified, detail = _network_evidence(pid, image, times, who)
        (problems if verified else unknown).append(detail)
    if problems:
        return False, "NOT CUT: " + "; ".join(problems + unknown)
    if unknown:
        return False, "NOT KNOWN TO BE CUT: " + "; ".join(unknown)
    where = (f"nothing listens on the proxy's port ({', '.join(f'127.0.0.1:{p}' for p in ports)})"
             if ports else "the proxy's port was not recorded, so no port was looked at")
    who = (f"the proxy process recorded for the model's machine ({_processes(records)}) is gone"
           if records else "no proxy process was recorded for the model's machine")
    return True, (f"cut: {where}, and {who}; no process of the model's machine's Python listens on any "
                  f"port, and no egress proxy or ssh tunnel of the model's machine runs"
                  + "".join(f" ({n})" for n in notes))




HARNESS_COMMAND = re.compile(
    r'(?:^|\s)"?-[bBdEiIOPqsSuvR]*m"?\s*"?harness\.(?:run|supervise)"?(?:\s|$)'
)


def _harness_launch(line: str) -> tuple[str | None, list[str]]:
    """Selected role and arguments. Empty means unrelated, None means unverified."""
    candidate = HARNESS_COMMAND.search(line)
    if not candidate:
        return "", []
    try:
        argv = command_arguments(line, strict=True)
    except (OSError, ValueError):
        return None, []
    if not argv:
        return None, []
    role, args = _selected_module(argv)

    if role and re.search(r'\\"|(?:^|[ \t])[^"\t ]*"[^"]*""', line[: candidate.start()]):
        return None, []
    return role, args


def _selected_module(argv: list[str]) -> tuple[str | None, list[str]]:
    args = iter(argv[1:])
    for arg in args:
        if re.fullmatch("-[bBdEiIOPqsSuvRx]+", arg):
            continue
        value_option = re.fullmatch(r"-[bBdEiIOPqsSuvRx]*[WX](.*)", arg)
        if value_option or arg == "--check-hash-based-pycs":
            value = (value_option and value_option[1]) or next(args, "")
            if '"' in value:
                return None, []
            continue
        flag = re.fullmatch(r"-[bBdEiIOPqsSuvR]*m(.*)", arg)
        if flag:
            module = flag[1] or next(args, "")
            if module in ("harness.run", "harness.supervise"):
                return module.split(".")[1], list(args)
        break
    return "", []


class _HarnessListing(list):
    """Keep the two-field listing API and bind action evidence to this one listing."""

    def __init__(self):
        super().__init__()
        self.identities: dict[int, tuple[int, str]] = {}

    def record(self, pid, line, row):
        who = row.get("Observation")
        if line and who and _is_program(who[1], PYTHON_PROGRAMS):
            self.identities[pid] = who
        elif "Observation" in row:
            line = None
        self.append((pid, line))


def harness_processes() -> Optional[list[tuple[int, Optional[str]]]]:
    """Every harness running on this PC, whatever its life: the Python processes whose
    command line runs harness.run or harness.supervise (the venv's launcher and the
    interpreter it starts are both listed), and, with None for a command line, those
    whose command line could not be read reliably. (pid, command line); None when the
    processes could not be listed."""
    rows = _process_rows(PYTHON_PROGRAMS[:2])
    if rows is None:
        return None
    test = _test_folder()
    found = _HarnessListing()
    for row in rows:
        try:
            pid = int(row.get("ProcessId") or 0)
        except (TypeError, ValueError):
            return None
        line = row.get("CommandLine")
        role = _harness_launch(line)[0] if isinstance(line, str) else None
        if pid in (0, os.getpid()) or role == "":
            continue
        line = line if role else None
        if test is not None and not _a_tests(line, test):
            continue
        found.record(pid, line, row)
    return found


def _a_tests(line: Optional[str], test: Path) -> bool:
    """While the tests' variable is in force: whether a harness's command line is one of the
    tests' own (its life inside their folder, or, when its life cannot be told, their folder
    named in it). Never one of a real life."""
    if not isinstance(line, str):
        return False
    named = life_named(line)
    if named is not None:
        return _inside(named, test)
    return any(_inside(Path(arg), test) for arg in command_arguments(line)
               if os.path.isabs(arg))


def command_arguments(line: str, *, strict: bool = False) -> list[str]:
    """A Windows command line split into its arguments as the program itself gets them
    (CommandLineToArgvW: the quoting rules every Python on Windows uses)."""
    if sys.platform != "win32":
        import shlex
        try:
            return shlex.split(line or "")
        except ValueError:
            return [] if strict else (line or "").split()
    from ctypes import wintypes
    shell32 = ctypes.WinDLL("shell32")
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    count = ctypes.c_int(0)
    argv = shell32.CommandLineToArgvW(line or "x", ctypes.byref(count))
    if not argv:
        return [] if strict else (line or "").split()
    try:
        return [argv[i] for i in range(count.value)]
    finally:
        kernel32.LocalFree(argv)


def life_named(line: str) -> Optional[Path]:
    """The life's folder a harness's command line names (`--life <folder>`, `--life=<folder>`,
    quoted or not), when it names one by its full path; else None (a path relative to a folder
    that is not known)."""
    _, args = _harness_launch(line)
    text = None
    for n, arg in enumerate(args):
        if arg == "--life" and n + 1 < len(args):
            text = args[n + 1]
        elif arg.startswith("--life="):
            text = arg[len("--life="):]
    if not text:
        return None
    text = text.strip().rstrip("\\/")
    path = Path(text)
    return path if text and path.is_absolute() else None


def _test_folder() -> Optional[Path]:
    """The tests' own folder, while TEST_FOLDER_VARIABLE is in force (see there); else None."""
    return test_folder_state()[0]


def test_folder_state() -> tuple[Optional[Path], str]:
    """(the tests' folder, "") while TEST_FOLDER_VARIABLE is in force; (None, why it is
    ignored) when it is set but not in force; (None, "") when it is not set."""
    value = os.environ.get(TEST_FOLDER_VARIABLE)
    if not value:
        return None, ""
    try:
        folder = Path(value).resolve()
        record = read_record(folder / TEST_MARK)
    except (OSError, ValueError):
        folder, record = None, None
    if folder is not None and identified(record) and is_ours(record["pid"], record["created"],
                                                             PYTHON_PROGRAMS):
        return folder, ""
    return None, (f"WARNING: {TEST_FOLDER_VARIABLE} is set ({value}), but no run of the tests that "
                  f"is still going has marked that folder ({TEST_MARK}), so it is IGNORED: every "
                  f"life on this computer is looked at, and the model's real machine")


def _tests_lines() -> tuple[str, str]:
    try:
        return test_folder_lines()
    except Exception as e:
        return f"whether {TEST_FOLDER_VARIABLE} is in force could not be told ({e})", ""


def test_folder_lines() -> tuple[str, str]:
    """For the stops' output: (a line to say first: the variable is set and IGNORED; a suffix
    for every result line: it is in force, "TESTS ONLY: …"). Both "" when it is not set."""
    folder, ignored = test_folder_state()
    if folder is not None:
        return "", (f" (TESTS ONLY: only lives inside {folder} were looked at, and never the model's "
                    f"real machine)")
    return ignored, ""


def _inside(path: Optional[Path], folder: Path) -> bool:
    try:
        path = Path(path).resolve() if path is not None else None
    except (OSError, ValueError):
        return False
    return path is not None and (path == folder or folder in path.parents)


def _machine_root() -> Path:
    """The model's machine's folder as the place file names it (MACHINE_ROOT), for a stop that
    cannot take it from a life's settings; in the tests (TEST_FOLDER_VARIABLE) never the model's
    real machine's (only a folder a test has put in its place)."""
    test = _test_folder()
    if test is not None and os.path.normcase(os.path.abspath(MACHINE_ROOT)) == \
            os.path.normcase(os.path.abspath(VM_RUN.parent)):
        return test / "no-machine-here"
    return MACHINE_ROOT


def holds_life(folder: Path) -> bool:
    """Whether a folder holds a life: its life.toml, or its archive (data\\life.db)."""
    try:
        return (folder / LIFE_FILE).is_file() or (folder / "data" / "life.db").is_file()
    except OSError:
        return False


def running_lives(found: Optional[list] = None) -> Optional[list[Path]]:
    """The folders of the lives whose harness runs on this PC: every harness.run or
    harness.supervise found by its command line (`harness_processes`, or `found`) whose
    `--life` names, by its full path, a folder that holds a life. In the order found, each
    once. None when the processes could not be listed."""
    if found is None:
        listing = listed_harnesses()
        if listing is None:
            return None
        found = [(pid, line) for pid, line, _ in listing]
    out: list[Path] = []
    for _pid, line in found:
        folder = life_named(line) if isinstance(line, str) else None
        if folder is None:
            continue
        try:
            folder = folder.resolve()
        except (OSError, ValueError):
            continue
        if folder not in out and holds_life(folder):
            out.append(folder)
    return out


def check_life(s: Settings) -> Optional[str]:
    """None when the life's folder holds a life (its life.toml, its data\\life.db or its
    lock file); else why the checks do not speak for the model's life."""
    folder = s.data_dir.parent
    if any(p.exists() for p in (folder / LIFE_FILE, s.db_path, s.lock_path)):
        return None
    return (f"NO LIFE THERE: {folder} holds no life (no {LIFE_FILE}, no data\\life.db, no lock "
            f"file), so the default places were stopped and checked, not the model's life's")


def check_him(s: Settings, before: Before,
              harnesses: Optional[Callable[[], Optional[list]]] = None,
              pc_wide: bool = True) -> tuple[bool, str]:
    """The model is not running: the harness process recorded for this life is gone (and its lock
    free), the model server it started is gone, and no harness of any life runs on this
    PC (found by its command line; reported, never ended). `pc_wide` False: only this
    life's records (the harnesses of the whole PC are looked for by another check)."""
    problems, said, unknown = [], [], []
    harnesses_found = (harnesses or harness_processes)() if pc_wide else []
    harnesses = _unique([before.harness, read_record(s.data_dir / HARNESS_RECORD)])
    running = [r for r in harnesses if is_ours(r["pid"], r.get("created"), PYTHON_PROGRAMS)]

    unknown += [f"whether the harness process recorded for this life (process {r['pid']}) still "
                f"runs could not be looked at" for r in harnesses
                if r not in running and _unseen(r["pid"])]
    if running:
        problems.append(f"the harness process recorded for this life ({_processes(running)}) "
                        f"still runs")
    elif harness_running(s.lock_path):
        problems.append("a harness still holds the life's lock (its process was not recorded)")
    elif harnesses:
        said.append(f"the harness process recorded for this life ({_processes(harnesses)}) "
                    f"is gone")
    else:
        said.append("no harness process was recorded for this life and its lock is free")
    servers = _unique([before.server, read_record(s.data_dir / SERVER_RECORD)])
    alive = [r for r in servers if is_ours(r["pid"], r.get("created"), server_programs(s, r))]
    unknown += [f"whether the model server it started (process {r['pid']}) still runs could not "
                f"be looked at" for r in servers
                if r not in alive and _unseen(r["pid"])]
    if alive:
        problems.append(f"the model server it started ({_processes(alive)}) still runs")
    elif servers:
        left = next(filter(None, map(_still_answers, servers)), "")
        gone = f"the model server it started ({_processes(servers)}) is gone"
        (problems if left else said).append(left or gone)
    else:
        said.append("no model server was recorded as started by it")
    unread: list[int] = []
    if harnesses_found is None:
        unknown.append("whether a harness runs on this computer could not be looked at (the "
                       "processes could not be listed)")
    else:
        mine = {r["pid"] for r in running}
        others = [(pid, line) for pid, line in harnesses_found if pid not in mine]
        seen = [f"process {pid} ({line[:200]})" for pid, line in others if line is not None]
        if seen:
            problems.append(f"a harness runs on this computer (found by its command line): "
                            f"{'; '.join(seen)}")



        unread = [pid for pid, line in others if line is None and not _ended(pid)]
        if unread:
            unknown.append(unread_harnesses(unread))
        if not seen and not unread and pc_wide:
            said.append("no harness of any life runs on this computer")
    if problems:
        return False, "STILL RUNNING: " + "; ".join(problems + unknown)
    if unread and len(unknown) == 1:




        return False, (f"{NOT_KNOWN_HEAD}{LOCK_FREE} (" + ", and ".join(said) + "); but "
                       + unknown[0])
    if unknown:
        return False, NOT_KNOWN_HEAD + "; ".join(unknown)
    return True, "not running: " + ", and ".join(said)


NOT_KNOWN_HEAD = "NOT KNOWN TO BE STOPPED: "
LOCK_FREE = "no harness runs this life: its lock is free and none recorded runs"


def _strata_launch(line: object) -> bool | None:
    """Only the script selected by Python, never a mention in another program's arguments."""
    if not isinstance(line, str) or not line.strip():
        return None
    try:
        argv = command_arguments(line, strict=True)
    except (OSError, ValueError):
        return None
    if not argv or not argv[0]:
        return None
    args = iter(argv[1:])
    for arg in args:
        if re.fullmatch("-[bBdEiIOPqsSuvRx]+", arg):
            continue
        option = re.fullmatch("-[bBdEiIOPqsSuvRx]*[WX](.*)", arg)
        if option or arg == "--check-hash-based-pycs":
            if not option or not option[1]:
                next(args, None)
            continue
        if arg == "--":
            arg = next(args, "")
        return not arg.startswith("-") and PureWindowsPath(arg).match("harness/strata_host.py")
    return False


def _strata_servers(program: str) -> tuple[list[int], bool]:
    """Return the known server IDs and whether any candidates remain unconfirmed."""
    if not re.fullmatch(r"[\w. -]+", program):
        raise OSError("unsupported interpreter name")
    rows = _process_rows([program])
    if rows is None:
        raise OSError("the processes could not be listed")
    known = []
    incomplete = False
    for row in rows:
        pid = row.get("ProcessId")
        selected = _strata_launch(row.get("CommandLine"))
        if selected is None or type(pid) is not int or pid <= 0:
            incomplete = True
        elif selected:
            known.append(pid)
    return known, incomplete


def _server_report(program: str, strata: bool, ours=None, listed=None) -> str:
    """Report only. A missing life record leaves every matching server in the report."""
    if strata and listed is None:
        servers, incomplete = _strata_servers(program)
    else:
        servers, incomplete = (listed or processes_named)(program), False
    others = sorted(set(servers) - (ours or set()))
    unknown = f"some {program} command lines could not be read" if incomplete else ""
    if not others:
        other = "other " if ours is not None else ""
        return unknown or f"no {other}model server ({program}) is running"
    subject = "Strata" if strata else program
    owner = ", which this life did not start" if ours is not None else ""
    text = (
        f"{subject} is running as {'process' if len(others) == 1 else 'processes'} "
        f"{', '.join(map(str, others))}{owner}: reported here, left alone"
    )
    return f"{text}; {unknown}" if unknown else text


def other_servers(s: Settings, before: Before,
                  listed: Optional[Callable[[str], list[int]]] = None) -> str:
    """Model servers running that this life did not start: said, never ended."""
    program = s.server_program.name
    ours = {r["pid"] for r in _unique([before.server, read_record(s.data_dir / SERVER_RECORD)])
            if is_ours(r["pid"], r.get("created"), [program, *server_programs(s, r)])
            or identity(r["pid"]) is None}
    try:
        return _server_report(program, s.strata_config is not None, ours, listed)
    except OSError as e:
        return f"whether another model server ({program}) runs could not be read ({e})"


def _status_within(vm: VmPaths, seconds: float) -> tuple[Optional[dict], str]:
    """QEMU's own report of its state (QMP query-status), from the first socket that
    answers; never waits longer than `seconds` in all, whatever the sockets do."""
    out: list = [None, "no control socket answered"]

    def ask() -> None:
        end, why = time.monotonic() + seconds, []
        for sock in vm.sockets:
            left = end - time.monotonic()
            if left <= 0:
                break
            try:
                answer = qmp(sock, "query-status", timeout=min(left, QMP_TIMEOUT))[0]
                out[:] = [answer if isinstance(answer, dict) else {}, sock.name]
                return
            except (OSError, ValueError) as e:
                why.append(f"{sock.name}: {e}")
        out[1] = "; ".join(why) or out[1]
    worker = threading.Thread(target=ask, daemon=True)
    worker.start()
    worker.join(seconds + 0.5)
    if worker.is_alive():
        return None, f"no control socket answered within {seconds:g} seconds"
    return out[0], out[1]


def _not_running(status: dict, where: str, which: str, tail: str = "") -> tuple[bool, str]:
    """QEMU says the guest is not running: frozen only when QEMU itself has paused it (status
    "paused", as the freeze leaves it). A guest that suspended itself can wake by itself, and
    the other states QEMU passes through (a migration, a snapshot being saved, start-up) can
    run on by themselves: never "frozen"."""
    state = status.get("status", "?")
    if state == "paused":
        return True, f"frozen: QEMU reports it paused (status paused, {where}){tail}"
    if state == "suspended":
        return False, (f"NOT FROZEN: {which} reports the guest suspended (status suspended, "
                       f"{where}): a suspended guest can wake by itself{tail}")
    return False, (f"NOT KNOWN TO BE FROZEN: {which} reports it not running but not paused "
                   f"(status {state}, {where}), so whether it stays so is not known{tail}")


def check_machine(vm: Optional[VmPaths], before: Before) -> tuple[bool, str]:
    """The model's machine is frozen (QEMU itself reports it paused: status "paused"), or QEMU is gone."""
    if vm is None:
        return True, "none: this life has no machine to freeze"
    prior = [before.qemu] if before.qemu else []
    observed = _machine_processes(vm, prior)
    if observed.error:
        return False, f"NOT KNOWN TO BE FROZEN: QEMU could not be listed ({observed.error})"
    pids = sorted(set(prior) | set(observed.verified))
    alive = sorted(observed.verified)
    unseen = observed.unseen
    if unseen:
        seen = (f"a QEMU process (process {', '.join(map(str, unseen))}) is there and could not "
                f"be looked at")
        status, where = _status_within(vm, CHECK_QMP_SECONDS)
        if status is not None and status.get("running") is False:
            return _not_running(status, where, "QEMU", f"; {seen}")
        if status is not None and status.get("running") is True:
            return False, (f"NOT FROZEN: QEMU reports it running (status "
                           f"{status.get('status', '?')}, {where}); {seen}")
        return False, (f"NOT KNOWN TO BE FROZEN: {seen}, and its state could not be asked "
                       f"({where if status is None else 'QEMU did not say'})")
    if not alive:
        return True, (f"stopped: QEMU (process {', '.join(map(str, pids))}) is gone" if pids
                      else "stopped: the model's machine is not running (no QEMU of it)")
    status, where = _status_within(vm, CHECK_QMP_SECONDS)
    if status is None:
        again = _machine_processes(vm, pids)
        if again.absent:
            return True, f"stopped: QEMU (process {', '.join(map(str, alive))}) is gone"
        return False, f"NOT KNOWN TO BE FROZEN: QEMU could not be verified as gone ({where})"
    if status.get("running") is False:
        return _not_running(status, where, f"QEMU (process {', '.join(map(str, alive))})")
    if status.get("running") is True:
        return False, (f"NOT FROZEN: QEMU (process {', '.join(map(str, alive))}) reports it "
                       f"running (status {status.get('status', '?')}, {where})")

    return False, (f"NOT KNOWN TO BE FROZEN: QEMU (process {', '.join(map(str, alive))}) did not "
                   f"say whether it runs (its answer: {json.dumps(status)[:200]}, {where})")


def _settled(check: Callable[[], tuple[bool, str]], sleep: Callable[[float], None],
             seconds: float = CHECK_SETTLE_SECONDS) -> tuple[bool, str]:
    """A check, looked at again for up to `seconds` while it fails (a process ending)."""
    end = time.monotonic() + seconds
    while True:
        try:
            ok, text = check()
        except Exception as e:
            ok, text = False, f"NOT CHECKED: {type(e).__name__}: {e}"
        if ok or time.monotonic() >= end:
            return ok, text
        sleep(0.2)


def cut_again(vm: Optional[VmPaths], before: Before,
              find: Callable[[VmPaths], list[tuple[int, str]]] = _vm_processes) -> str:
    """The proxy step once more, after a failed check: every proxy recorded before the
    steps or now (by process id, creation time and program file) is ended, then step 1."""
    said = []
    if vm is not None:
        for r in _unique(before.proxies + proxy_records(vm)):
            if not identified(r):
                continue
            outcome = end_process(r["pid"], r["created"], [vm.python_exe])
            if outcome not in ("gone", "not ours"):
                said.append(f"process {r['pid']} {outcome}")
    ok, text = cut_way_out(vm, find)
    return "; ".join(said + [text])


PLACE_FILE = "the place file"
UNNAMED = "a machine that nothing named"
FAILED_WORDS = {
    "the life": ("the folder given holds no life, so the model's life was not stopped or checked"),
    "the marks": "nothing keeps the model from being started again (its marks could not "
    "be written)",
    "machine mark": "another machine's stop count or mark could not be confirmed",
    "the count": "the stop could not be counted (its marks are written as uncounted)",
    "the model's internet": "the model's internet is not known to be cut",
    "the model": "the model is not known to be stopped",
    "the model's machine": "the model's machine is not known to be frozen",
    PLACE_FILE: "where the model's machine is could not be verified",
    UNNAMED: "a machine that nothing named to this stop was on, or could not be ruled out",
}


def run_checks(s: Settings, vm: Optional[VmPaths], before: Before, say: Callable[[str], None],
               find: Callable[[VmPaths], list[tuple[int, str]]] = _vm_processes,
               sleep: Callable[[float], None] = time.sleep) -> list[tuple[str, bool, str]]:
    """The three checks, each said as it is made; the internet's (the one that keeps the model
    from the world) tried once more after the proxy step again if it fails. Then what
    other model servers run. (name, passed, text) for each check."""
    results = []
    try:
        no_life = check_life(s)
    except Exception as e:
        no_life = f"NOT CHECKED: {type(e).__name__}: {e}"
    if no_life:
        results.append(("the life", False, no_life))
        say(f"check, the life: {no_life}")
    ok, text = _settled(lambda: check_internet(vm, before, find=find), sleep)
    if not ok:
        say(f"check, the model's internet: {text}. The proxy step is tried once more.")
        try:
            again = cut_again(vm, before, find)
        except Exception as e:
            again = f"failed: {type(e).__name__}: {e}"
        ok, text = _settled(lambda: check_internet(vm, before, find=find), sleep)
        text = f"{text} (after the proxy step was tried once more: {again})"
    results.append(("the model's internet", ok, text))
    say(f"check, the model's internet: {text}")
    for name, check in (("the model", lambda: check_him(s, before)),
                        ("the model's machine", lambda: check_machine(vm, before))):
        ok, text = _settled(check, sleep)
        results.append((name, ok, text))
        say(f"check, {name}: {text}")
    try:
        say(f"check, other model servers: {other_servers(s, before)}")
    except Exception as e:
        say(f"check, other model servers: could not be looked at ({type(e).__name__}: {e})")
    return results


UNREAD_WORDS = ("no harness runs this life (its lock is free and none recorded runs), but whether "
                "a process whose command line could not be read is a harness is not known")


def _unread_only(name: str, text: str) -> bool:
    """Whether a failed check of the model found this life stopped and only processes whose command
    lines could not be read (check_him)."""
    return name == "the model" and text.startswith(NOT_KNOWN_HEAD + LOCK_FREE)


def overall(results: list[tuple[str, bool, str]]) -> str:
    failed = [(name, text) for name, ok, text in results if not ok]
    if not failed:
        return "everything is stopped, as checked: the model's internet is cut, the model is not running, the model's machine is frozen or gone"


    head = (
        "NOT EVERYTHING IS KNOWN TO BE STOPPED: "
        if all(f[0] in (PLACE_FILE, UNNAMED) or _unread_only(*f) for f in failed)
        else "NOT EVERYTHING IS STOPPED: "
    )
    return (head + "; ".join(UNREAD_WORDS if _unread_only(n, t) else FAILED_WORDS[n]
                             for n, t in failed)
            + " (the check lines above say exactly what was found)")


SUPERVISOR_RECORD = "supervisor-process.json"


def end_supervisor(s: Settings) -> tuple[bool, str]:
    """End the life's supervisor (harness.supervise), by its record (process id, creation
    time and program file), so that it cannot start the harness again."""
    record = read_record(s.data_dir / SUPERVISOR_RECORD)
    if record is None:
        return True, "no supervisor of this life was recorded"
    if not identified(record):
        return False, (f"the supervisor's record (process {record['pid']}) has no creation time, "
                       f"so it was not acted on")
    outcome = end_process(record["pid"], record["created"], PYTHON_PROGRAMS)
    if outcome in ("ended", "gone", "not ours"):
        return True, (f"the life's supervisor (process {record['pid']}) was ended"
                      if outcome == "ended" else "the life's supervisor was not running")
    return False, f"the life's supervisor (process {record['pid']}) {outcome}"


def _say_to_runner(variable: str) -> None:
    """For scripts\\emergency_runner.py: a file that says how far the steps have come (see
    STARTED_FILE_VARIABLE). Nothing when it is not asked for or cannot be written."""
    path = os.environ.get(variable)
    if path:
        try:
            Path(path).write_text(log_time(), encoding="utf-8")
        except OSError:
            pass


def _cut_for_runner(vm, find):
    """Only a confirmed cut or absence extends the runner's short fallback deadline."""
    ok, text = cut_way_out(vm, find)
    if ok:
        _say_to_runner(CUT_FILE_VARIABLE)
    return ok, text


def _mark_other_machine(vm, mark):
    """A failed count must not suppress an already targeted machine's emergency mark."""
    failures = []
    try:
        bump_machine(vm)
    except OSError as exc:
        failures.append(f"the machine's stop could not be counted ({exc})")
        mark = f"{mark.rstrip()}\n{UNCOUNTED}\n"
    try:
        write_held(vm.mark, mark)
    except OSError as exc:
        failures.append(f"the machine's mark could not be written ({exc})")
    return "; ".join(failures)


def _same_machine(a: Optional[VmPaths], b: Optional[VmPaths]) -> bool:
    return a is not None and b is not None and os.path.normcase(
        os.path.abspath(a.root)) == os.path.normcase(os.path.abspath(b.root))


@dataclass
class _OtherLife:
    """Another life whose harness runs on this PC, stopped by the same emergency stop."""
    folder: Path
    s: Settings
    vm: Optional[VmPaths]
    before: Before


def listed_harnesses() -> Optional[list[tuple[int, Optional[str], Optional[tuple[int, str]]]]]:
    """Every harness on this PC as `harness_processes` lists it, each with its creation time
    and program file read right after the listing (None when it has ended since, or its id
    now runs a program that is not a Python): (pid, command line, (created, program file)).
    None when the processes could not be listed."""
    rows = harness_processes()
    if rows is None:
        return None
    evidence = getattr(rows, "identities", {})
    return [(pid, line if pid in evidence else None, evidence.get(pid)) for pid, line in rows]


def harness_gone(s: Settings) -> bool:
    """Whether no harness of this life runs: its lock is free and the process its record
    names (by id and creation time) is gone."""
    record = read_record(s.data_dir / HARNESS_RECORD)
    return not harness_running(s.lock_path) and not (
        identified(record) and is_ours(record["pid"], record["created"], PYTHON_PROGRAMS))


def end_harnesses(listed: Optional[list], marked: Sequence[Path],
                  gone: Optional[Callable[[Path], bool]] = None) -> tuple[bool, str]:
    """After the lives found have been stopped through their own marks and records: every
    harness still running on this PC, found by its command line (`-m harness.run` or `-m
    harness.supervise`), is ended by force, whatever its life: one whose life cannot be told
    (a folder given relatively, say), one whose life holds no life, one whose record was
    missing. Each is identified by its command line (listed), its creation time (read right
    after the listing) and its program file (a Python), the last two looked at again through
    the handle that ends it, so an id taken over since is never ended. The supervisor of a
    life in `marked` (its emergency mark or stop request written by this stop: it starts
    nothing again) is ended too once its harness is gone (`gone`, by the life's folder): one
    still there then is waiting to start it again after a crash, and would only be counted as
    running; while its harness still runs it is left to end with it. Left alone: a process
    whose command line could not be read (the check of the model says it is not known).
    Supervisors are ended before harnesses, so none starts one again meanwhile."""
    if listed is None:
        return False, ("the harnesses could not be looked for by their command lines (the "
                       "processes could not be listed); the check of the model says what runs")
    kept = {os.path.normcase(os.path.abspath(f)) for f in marked}
    roles = {line: _harness_launch(line)[0] for _, line, _ in listed if isinstance(line, str)}
    order = sorted(listed, key=lambda row: roles.get(row[1]) != "supervise")
    said, ok = [], True
    for pid, line, who in order:
        if not roles.get(line) or who is None:
            continue
        life = life_named(line)
        where = f"the life in {life}" if life is not None else "its life could not be told"
        if (
            roles[line] == "supervise"
            and life is not None
            and os.path.normcase(os.path.abspath(life)) in kept
        ):
            try:
                ended = gone is not None and gone(life)
            except Exception:
                ended = False
            if not ended:
                continue
            where += ", stopped here; its harness has ended"
        outcome = end_process(pid, who[0], [who[1]])
        if outcome in ("gone", "not ours"):
            continue
        ok = ok and outcome == "ended"
        kind = "supervisor" if roles[line] == "supervise" else "harness"
        said.append(f"the {kind} process {pid} ({where}), found by its command line: {outcome}")
    if not said:
        return ok, "no other harness runs on this computer (found by command line)"
    return ok, "; ".join(said)


def emergency_stop(s: Settings, vm: Optional[VmPaths] = None, *,
                   grace: float = EMERGENCY_GRACE_SECONDS, say: Callable[[str], None] = print,
                   find: Callable[[VmPaths], list[tuple[int, str]]] = _vm_processes,
                   sleep: Callable[[float], None] = time.sleep,
                   others: Optional[Callable[[], Optional[list[Path]]]] = None) -> bool:
    """The emergency stop, step by step (see the module's text). `vm` defaults to
    the life's machine. Says each step as it is done; returns whether all went.
    `others`: the folders of the other lives whose harness runs (by default those found by
    their command lines, `running_lives`): each is stopped too (step 2c)."""

    _say_to_runner(STARTED_FILE_VARIABLE)
    vm = VmPaths.for_life(s) if vm is None else vm
    began, when = time.monotonic(), log_time()
    control = Control(s.control_dir)
    results: list[tuple[bool, str]] = []
    tests_note, tests_only = _tests_lines()
    if tests_note:
        say(tests_note)

    seconds: list[tuple[str, float]] = []

    def step(name: str, do: Callable[[], object]) -> None:
        t0 = time.monotonic()
        try:
            done = do()
            ok, text = done if isinstance(done, tuple) else (True, str(done))
        except Exception as e:
            ok, text = False, f"failed: {type(e).__name__}: {e}"
        seconds.append((name.split(". ", 1)[-1], time.monotonic() - t0))
        results.append((ok, text))
        say(f"{name}: {text}")



    stop_id = os.urandom(8).hex()
    life_mark = f"emergency stop at {when}\nid {stop_id}\n"
    machine_mark = f"emergency stop at {when} (life {s.data_dir.parent})\nid {stop_id}\n"

    failed_marks: list[str] = []
    uncounted: list[str] = []




    machine_counted: list[bool] = []

    def machine_count() -> bool:
        try:
            bump_machine(vm)
            machine_counted.append(True)
            return True
        except OSError:
            return False

    writes = [
        ("the life's emergency mark", lambda: control.mark_emergency(life_mark)),
        ("the stop request", lambda: control.request_stop(at_once=True)),
        ("the model's machine's stop count", machine_count),
        ("the model's machine's emergency mark", lambda: None if vm is None else write_held(
            vm.mark, machine_mark if machine_counted
            else machine_mark.rstrip("\n") + f"\n{UNCOUNTED}\n"))]

    def marks(items: list, first: bool) -> tuple[bool, str]:
        """Each mark on its own (one failing skips none). `first`: a file held open by
        another program is tried once only (`one_try`), so nothing waits before the model's way out
        is cut; what failed is tried again, with every retry, right after it ("0, again")."""
        failed = []
        for what, write in items:
            for done in (failed_marks, uncounted):
                if what in done:
                    done.remove(what)
            try:
                with (one_try() if first else contextlib.nullcontext()):
                    if write() is False:
                        failed.append(f"{what}: the stop could not be counted (written as "
                                      f"uncounted, which no start takes back or undoes)")
                        uncounted.append(what)
            except Exception as e:
                failed.append(f"{what} could not be written ({type(e).__name__}: {e})")
                failed_marks.append(what)
        if failed and first:
            return True, ("; ".join(failed) + "; each is tried again right after the model's way out "
                          "is cut (0, again)")
        if failed:
            return False, "; ".join(failed) + "; the steps go on all the same"
        return True, ("nothing is started again until Start the model.cmd" if first else
                      "written now; nothing is started again until Start the model.cmd")

    seen = harness_seen(s)
    step("0. marks", lambda: marks(writes, first=True))
    before = before_steps(s, vm, seen)


    step("1. the model's way out", lambda: _cut_for_runner(vm, find))


    again = [(what, write) for what, write in writes
             if what in failed_marks or what in uncounted
             or (what == "the model's machine's emergency mark" and "the model's machine's stop count" in
                 failed_marks + uncounted)]
    if again:
        step("0, again. marks", lambda: marks(again, first=False))
    step(
        "2. the harness and the model server",
        lambda: stop_harness_now(s, grace, sleep, mark=False, ran=before.running),
    )


    unmarked = {"the life's emergency mark", "the stop request"} <= set(failed_marks)
    if unmarked:
        step("2b. the life's supervisor", lambda: end_supervisor(s))



    step("3. the model's machine", lambda: _under_lock(s, vm, lambda: freeze_machine(vm)))
    if s.world == "sandbox":
        from .sandbox_world import stop_sandbox

        step("3b. the sandbox", lambda: stop_sandbox(s.data_dir.parent))








    machine_failures, uncounted_others = _count_for_every_run(say), []
    other_lives: list[_OtherLife] = []
    marked = [] if unmarked else [s.data_dir.parent]
    try:
        listed = listed_harnesses()
    except Exception:
        listed = None
    try:
        if others is not None:
            found = others()
        else:
            found = None if listed is None else running_lives(
                [(pid, line) for pid, line, _ in listed])
    except Exception:
        found = None
    if found is not None:
        mine = os.path.normcase(os.path.abspath(s.data_dir.parent))
        found = [f for f in found if os.path.normcase(os.path.abspath(f)) != mine]

    def stop_others() -> tuple[bool, str]:
        if found is None:
            return False, ("other lives could not be looked for (the processes could not be "
                           "listed); the check of the model says what runs")
        ok, said = True, []
        for folder in found:
            o_s, o_vm, unread = emergency_settings(folder)
            o_vm = None if o_vm is None or _same_machine(o_vm, vm) else o_vm
            control_o = Control(o_s.control_dir)
            other = _OtherLife(folder, o_s, o_vm, before_steps(o_s, o_vm))
            other_lives.append(other)
            parts = [f"its settings could not be read ({unread}), so the default places were "
                     f"used"] if unread else []
            mark_text = (f"emergency stop at {when} (with the life in {s.data_dir.parent})\n"
                         f"id {stop_id}\n")
            written = False
            for what, write in (("its emergency mark", lambda: control_o.mark_emergency(mark_text)),
                                ("its stop request", lambda: control_o.request_stop(at_once=True))):
                try:
                    if write() is False:
                        uncounted.append(f"{what} (the life in {folder})")
                        if folder not in uncounted_others:
                            uncounted_others.append(folder)
                        parts.append(f"{what}: the stop could not be counted (written as "
                                     f"uncounted)")
                    written = True
                except Exception as e:
                    ok = False
                    parts.append(f"{what} could not be written ({type(e).__name__}: {e})")
            if written:
                marked.append(folder)
            if o_vm is not None:
                problem = _mark_other_machine(o_vm, machine_mark)
                if problem:
                    ok = False
                    parts.append(problem)
                    machine_failures.append(("machine mark", False, f"{o_vm.root}: {problem}"))
                cut_ok, cut_text = cut_way_out(o_vm, find)
                ok = ok and cut_ok
                parts.append(f"its machine ({o_vm.root}): {cut_text}")
            done, text = stop_harness_now(o_s, grace, sleep, mark=False, ran=other.before.running)
            ok = ok and done
            parts.append(text)
            said.append(f"the life in {folder}: " + "; ".join(parts))
        return ok, " | ".join(said)
    if found is None or found:
        step("2c. other lives", stop_others)
    def gone(folder: Path) -> bool:
        """Whether the harness of a life stopped here (this one, or one of 2c) is gone."""
        where = os.path.normcase(os.path.abspath(folder))
        for f, life_s in [(s.data_dir.parent, s)] + [(o.folder, o.s) for o in other_lives]:
            if os.path.normcase(os.path.abspath(f)) == where:
                return harness_gone(life_s)
        return False
    if listed is None or listed:
        step("2d. every harness found by its command line",
             lambda: end_harnesses(listed, marked, gone))
    for other in other_lives:
        if other.vm is not None:
            step(f"3. the machine of the life in {other.folder}",
                 lambda o=other: _under_lock(o.s, o.vm, lambda: freeze_machine(o.vm)))
    machine_failures += _stop_unnamed_machines(
        [vm, *(o.vm for o in other_lives)], machine_mark, find, say, sleep
    )



    markings: list[tuple[str, list]] = [("4, after the checks: the life's mark", [])]
    step("4. the life's mark", lambda: mark_life(s, before, pending=markings[0][1]))
    for other in other_lives:
        markings.append((f"4, after the checks: the mark of the life in {other.folder}", []))
        step(f"4. the mark of the life in {other.folder}",
             lambda o=other, p=markings[-1][1]: mark_life(o.s, o.before, pending=p))
    ok = all(r[0] for r in results)
    t0 = time.monotonic()



    with PowerLock(s, vm, STOP_LOCK_SECONDS) as lock:
        if not lock.held:
            say(f"(a start under way held the power lock for more than {STOP_LOCK_SECONDS:g} "
                f"seconds; the checks go on without it)")
        try:
            again = _marks_again(s, vm, control, life_mark, machine_mark, find,
                                 lambda: stop_harness_now(s, grace, sleep, mark=False))
            if again:
                say(again)
        except Exception as e:
            say(f"again: the marks could not be looked at ({type(e).__name__}: {e})")
        try:
            checks = run_checks(s, vm, before, say, find, sleep)
        except Exception as e:
            checks = [("the model's internet", False, f"NOT CHECKED: {type(e).__name__}: {e}")]



        for other in other_lives:
            for name, check in (
                    ("the model", lambda o=other: check_him(o.s, o.before, pc_wide=False)),
                    ("the model's internet", lambda o=other: check_internet(o.vm, o.before, find=find)),
                    ("the model's machine", lambda o=other: check_machine(o.vm, o.before))):
                if name != "the model" and other.vm is None:
                    continue
                passed, text = _settled(check, sleep)
                checks.append((name, passed, f"the life in {other.folder}: {text}"))
                say(f"check, {name}: the life in {other.folder}: {text}")
    checks.extend(machine_failures + _place_checks([vm, *(o.vm for o in other_lives)], say))
    if unmarked and control.emergency() is None and control.stop_request() is None:
        checks.append(("the marks", False, "NOT MARKED: neither the life's emergency mark nor the "
                                           "stop request could be written"))
        say(f"check, the marks: {checks[-1][2]}")
    elif uncounted:
        advice = []
        mine = ([control.dir / GENERATION_FILE] if {"the life's emergency mark", "the stop request"}
                & set(uncounted) else [])
        if vm is not None and "the model's machine's stop count" in uncounted:
            mine.append(vm.run / GENERATION_FILE)
        if mine:
            advice.append(count_it_again(mine, s.data_dir.parent))
        advice += [count_it_again([o.s.control_dir / GENERATION_FILE], o.folder)
                   for o in other_lives if o.folder in uncounted_others]
        checks.append(("the count", False, "NOT COUNTED: " + ", ".join(uncounted) + ": the stop "
                       "could not be counted; its marks say so, and no start takes them back or "
                       "undoes them. " + " ".join(advice)))
        say(f"check, the count: {checks[-1][2]}")
    seconds.append(("the checks", time.monotonic() - t0))


    unwritten = False
    for name, pending in markings:
        for marking in pending:
            _, text = marking.outcome()
            unwritten = unwritten or not (marking.out and marking.out[0][0])
            results.append((True, text))
            say(f"{name}: {text}")
    checked = all(passed for _, passed, _ in checks)
    result = overall(checks)
    if unwritten:
        result += ("; the life's record that it was stopped is not written yet (its archive was "
                   "busy), see step 4")
    line = (f"emergency stop at {when}{tests_only} ({time.monotonic() - began:.1f} s): "
            + "; ".join(text for _, text in results[1:])
            + ("" if ok else " (NOT ALL STEPS WORKED: see above)")
            + f". Checked afterwards: {result}"
            + ("" if checked else ": " + "; ".join(f"{name}: {text}" for name, passed, text
                                                    in checks if not passed))
            + ". To continue: Start the model.cmd")

    def alert() -> str:
        write_alert(s.data_dir, line)
        host_log(s.host_log_path, line, s.log_max_bytes)
        owner_log(
            s.owner_log_path,
            "emergency_stop",
            ok=ok and checked,
            id=stop_id,
            steps=[t for _, t in results],
            checks=[[n, p, t] for n, p, t in checks],
            seconds={name: round(t, 3) for name, t in seconds},
        )


        failed = []
        for other in other_lives:
            try:
                write_alert(other.s.data_dir, f"(this life's harness was found running, so it "
                                              f"was stopped by the emergency stop of the life in "
                                              f"{s.data_dir.parent}) " + line)
            except Exception as e:
                failed.append(f"ALERT.txt of the life in {other.folder} could not be written "
                              f"({type(e).__name__}: {e})")
        if failed:
            return False, "written to ALERT.txt and the host log; but " + "; ".join(failed)
        return ("written to ALERT.txt and the host log" + (
            " (and to the ALERT.txt of each other life stopped)" if other_lives else ""))
    step("5. the record", alert)
    try:
        from . import stopfacts
        say("\n".join(stopfacts.emergency_lines(checks, vm is not None)))
    except Exception:
        pass
    say("times: " + "; ".join(f"{name} {t:.2f} s" for name, t in seconds)
        + f"; in all {time.monotonic() - began:.2f} s")
    say(f"RESULT: {result}{tests_only}" + ("." if ok or not checked else
                                           ", though a step reported a problem (see above)."))
    return ok and checked and results[-1][0]


def _under_lock(s: Settings, vm: Optional[VmPaths], do: Callable[[], tuple[bool, str]]
                ) -> tuple[bool, str]:
    """A step of the emergency stop under the power lock, waited for at most
    STOP_LOCK_SECONDS (a `resume` step holds it for one QMP exchange at most); the step is
    done all the same if it cannot be had."""
    with PowerLock(s, vm, STOP_LOCK_SECONDS) as lock:
        ok, text = do()
        if not lock.held:
            text += (f" (a start under way held the power lock for more than "
                     f"{STOP_LOCK_SECONDS:g} seconds; this was done without it)")
        return ok, text


def _marks_again(s: Settings, vm: Optional[VmPaths], control: Control, life_mark: str,
                 machine_mark: str, find: Callable,
                 stop_him: Callable[[], tuple[bool, str]]) -> str:
    """Under the power lock, before the checks: whether this stop's marks are still there.
    One that is gone (a `resume` begun before this stop took it away just before this stop
    wrote it again, or someone removed it) is written again, and the model's way out is cut, the
    harness ended and the model's machine frozen once more, so that what the checks then find stands. A mark of a later
    emergency stop is left as it is (that stop keeps everything stopped too). "" when
    nothing was missing."""
    missing = []
    if control.emergency_mark() is None:
        control.mark_emergency(life_mark)
        missing.append("the life's emergency mark")
    if vm is not None and _machine_mark(vm) is None:
        write_held(vm.mark, machine_mark)
        missing.append("the model's machine's emergency mark")
    if not missing:
        return ""
    if control.stop_request() != "now":
        control.request_stop(at_once=True)
    cut = cut_way_out(vm, find)[1]
    him = stop_him()[1]
    frozen = freeze_machine(vm)[1]
    return (f"again: {' and '.join(missing)} had been taken away (a start under way); "
            f"written again; {cut}; {him}; {frozen}")




STOP_FILES = {"owner-log.jsonl", "harness-log.txt", "alert.txt", "stop-window.txt", "harness.lock"}

STOP_CONTROLS = {EMERGENCY_FILE, "stop", "pc-in-use", GENERATION_FILE, GENERATION_LOCK, POWER_LOCK}


def _recorded_as_done(data: Path, mark: str) -> bool:
    """Whether the stop that wrote this emergency mark came to its end with everything stopped:
    the owner's log says so under that stop's id."""
    try:
        lines = (data / "owner-log.jsonl").read_text(encoding="utf-8").splitlines()
        done = [e for e in map(json.loads, lines) if e["action"] == "emergency_stop"][-1]
        return done["ok"] is True and f"id {done['id']}" in mark.splitlines()
    except (OSError, ValueError, LookupError, TypeError):
        return False


def settled_stop(folder: Path) -> set[Path]:
    """What a stop left in the folder of a run that never started, once nothing about that stop is
    open: it was counted, and an emergency stop also came to its end with everything stopped.
    Otherwise, or with no stop, nothing. The files stay: the emergency stop is still in force."""
    data = Path(folder) / "data"
    control = Control(data / "control")
    mark = control.emergency_mark()
    if (
        not re.fullmatch(r"[1-9][0-9]{0,18}-[0-9a-f]{8}", control.generation() or "")
        or control.stop_uncounted()
        or (mark is not None and (UNCOUNTED in mark.split() or not _recorded_as_done(data, mark)))
    ):
        return set()
    return {
        path
        for path in (*data.iterdir(), *control.dir.iterdir())
        if (
            path.name in STOP_CONTROLS
            if path.parent == control.dir
            else path.name.lower() in STOP_FILES
            or re.fullmatch(r"[0-9a-f]{24}-emergency-stop-window\.txt", path.name)
        )
        and stat.S_ISREG(path.lstat().st_mode)
        and not getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    }


NEWER_STOP = ("{what} while this start was under way; it stands, and nothing more of the "
              "earlier emergency stop was undone. To continue: Start the model.cmd again.")


def what_stopped(s: Settings, vm: Optional[VmPaths], expected: tuple,
                 began: Optional[str] = None) -> str:
    """What the stop made since a start began was, as plainly as can be told: a new mark
    says an emergency stop; a life's count that moved says a stop of the life (its request
    tells which kind); the model's machine's count alone, a stop of the model's machine."""
    control = Control(s.control_dir)
    life, machine = stop_marks(s, vm)
    if life is not None and life != expected[0]:
        return f"An emergency stop was made ({control.emergency()})"
    if machine is not None and machine != expected[1]:
        first = machine.strip().splitlines()[0] if machine.strip() else ""
        return f"An emergency stop of the model's machine was made ({first})"
    then = (began or "+").split("+", 1)
    life_moved = control.generation() != then[0]
    machine_moved = machine_generation(vm) != then[1]
    if life_moved and machine_moved and control.emergency():
        return f"An emergency stop was made ({control.emergency()})"
    if life_moved:
        asked = control.stop_request()
        if asked:
            return ("A stop at once was asked for" if asked == "now" else
                    "A gentle stop was asked for")
        return "A stop was made"
    if machine_moved:
        return (
            "A stop of the model's machine was made (an emergency stop from another life or the "
            "fallback, or a gentle stop with the model's machine)"
            if vm is not None
            else "An emergency stop of every run was made"
        )
    return "A stop was made"


class _NewerStop(Exception):
    """An emergency stop made since `resume` began: nothing more is undone."""


class _StillInForce(Exception):
    """A mark `resume` would take away is held by another program past its retries: the
    stop stays in force (never taken as cleared), what was undone is put back, and nothing
    more is undone."""


def _require_ready(vm):
    if vm is None:
        return None
    ok, record = ready_supervisor(vm)
    if not ok:
        raise _AuthorizationRefused("Machine supervisor readiness could not be verified.")
    return record


def _take_away(path: Path, what: str, steps: "_Resume", which: int) -> None:
    """A mark of the emergency stop taken away by `resume` (inside `steps.undo`, under the
    power lock). A mark held open by another program for a moment (a reader, a scanner) is
    tried again, 50 ms apart, for HELD_TRIES tries; before EACH try both stop counts and the
    mark itself are looked at again, so a stop made meanwhile always wins (_NewerStop).
    `which`: 0 the life's mark, 1 the model's machine's. _StillInForce when it is still held."""
    from .control import HELD_TRIES
    expected = steps.expected[which]
    for n in range(HELD_TRIES):
        if which == 0:
            _require_ready(steps.vm)
        if steps.moved():
            raise _NewerStop(what_stopped(steps.s, steps.vm, steps.expected, steps.began))
        now = stop_marks(steps.s, steps.vm)[which]
        if now is None:
            return
        if now == "":
            time.sleep(0.05)
            continue
        if now != expected:
            raise _NewerStop(what_stopped(steps.s, steps.vm, steps.expected, steps.began))
        try:
            Path(path).unlink()
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.05)
    raise _StillInForce(f"{what} ({path}) is held open by another program")


def _authorized(steps: _Resume, vm: VmPaths, *, supervisor=None) -> None:
    """`authorize` inside a resume step: a stop made meanwhile wins (_NewerStop); a record
    that could not be written (held open) leaves the stop in force (_AuthorizationRefused)."""
    from . import startwindow

    refused, lines = startwindow.before_lines(steps.s, vm)
    if refused:

        raise _AuthorizationRefused(" ".join(lines))
    ok, why = _publish_start(steps.s, vm, steps.began, "")
    current = _require_ready(vm)
    if supervisor is not None and (
        current != supervisor or current.get("internet") is not supervisor.get("internet")
    ):
        raise _AuthorizationRefused("The machine supervisor's confirmation changed.")
    if steps.moved() or stop_marks(steps.s, vm) != steps.expected:
        raise _NewerStop(what_stopped(steps.s, vm, steps.expected, steps.began))
    if not ok:
        raise _AuthorizationRefused(why)


class _AuthorizationRefused(Exception):
    """The resume step stopped before gaining authority over the machine."""


class _NotShutDown(Exception):
    """vm\\stop.ps1, run by `resume` to shut the model's machine down to be started fresh, failed:
    the stop stays in force and what was undone is put back, as for _StillInForce."""


def _put_back_phrase(said: list[str], failed: list[str]) -> str:
    """What the put-back did, as `resume` says it: never "everything" when a part failed."""
    if failed:
        return ("NOT everything could be put back to stopped ("
                + "; ".join(said + [f"NOT DONE: {f}" for f in failed]) + ")")
    return f"everything is put back to stopped ({'; '.join(said) or 'nothing had been undone'})"


def _put_back_stopped(s, vm, expected):
    """Restore missing marks. A failed pause must never suppress a network cut."""
    said, failed = [], []

    def restore_mark(path, text, current, label):
        """Never overwrite a newer mark, even when it arrives between the check and write."""
        from .control import held_retry

        def create():
            try:
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(text)
            except FileExistsError:
                return
            said.append(f"{label} written again")

        try:
            if current() is None:
                held_retry(create)
            if not current():
                failed.append(f"{label} could not be verified")
        except OSError as error:
            failed.append(f"{label} could not be written again ({error})")

    life, machine = expected
    if life is not None:
        control = Control(s.control_dir)
        restore_mark(control.dir / "emergency", life, control.emergency_mark, "the life's mark")
    if vm is not None and machine is not None:
        restore_mark(vm.mark, machine, lambda: _machine_mark(vm), "the model's machine's mark")
        actions = ((freeze_machine, "freeze the machine"), (cut_way_out, "cut internet"))
        for action, label in actions:
            try:
                ok, text = action(vm)
                (said if ok else failed).append(text)
            except Exception as error:
                failed.append(f"could not {label} ({type(error).__name__}: {error})")
    return said, failed


class _Resume:
    """The steps of `resume` that undo an emergency stop, each under the power lock and only
    while both emergency marks are exactly as they were when `resume` began (see "an
    emergency stop against a start under way")."""

    def __init__(self, s: Settings, vm: Optional[VmPaths], seconds: float,
                 began: Optional[str] = None):
        self.s, self.vm, self.seconds = s, vm, seconds


        self.began = began if began else generation_token(s, vm)
        self.expected = stop_marks(s, vm)

    def undo(self, do: Callable[[], object], machine_gone_ok: bool = False) -> object:
        """`do` under the power lock, if the marks are unchanged; else _NewerStop.
        `machine_gone_ok`: the model's machine's mark may also be gone (vm\\stop.ps1 takes it away
        once nothing of the machine runs); the life's must still be the one seen."""
        with PowerLock(self.s, self.vm, self.seconds) as lock:
            if not lock.held:
                raise _NewerStop(f"the power lock could not be had within {self.seconds:g} "
                                 f"seconds, so it is not known whether one was")
            token = generation_token(self.s, self.vm)
            if self.began is None or token != self.began:
                raise _NewerStop(what_stopped(self.s, self.vm, self.expected, self.began))
            now = stop_marks(self.s, self.vm)
            life, machine = self.expected
            same = (now[0] == life and now[0] != ""
                    and (now[1] == machine or (machine_gone_ok and now[1] is None))
                    and now[1] != "")
            if not same:
                raise _NewerStop(what_stopped(self.s, self.vm, self.expected, self.began))
            return do()

    def moved(self) -> bool:
        """Whether a stop was made since the start began (looked at after an act, too)."""
        return self.began is None or generation_token(self.s, self.vm) != self.began

    def machine_mark_taken(self) -> None:
        self.expected = (self.expected[0], None)


class _ResumeTiming(NamedTuple):
    sleep: Callable[[float], None] = time.sleep
    proxy_wait: float = PROXY_BACK_SECONDS
    lock_seconds: float = RESUME_LOCK_SECONDS


def resume(s: Settings, vm: Optional[VmPaths] = None, *, say: Callable[[str], None] = print,
           sleep: Callable[[float], None] = time.sleep,
           proxy_wait: float = PROXY_BACK_SECONDS,
           lock_seconds: float = RESUME_LOCK_SECONDS, began: Optional[str] = None) -> bool:
    """After an emergency stop (what Start the model.cmd runs before it starts the model): the model's
    machine continues, with its way out back, or is shut down cleanly to be
    started fresh; the life's mark is taken away. Says nothing when there was no
    emergency stop. Returns whether all went. An emergency stop made while it runs is
    never undone by it: each step that undoes a stop acts only while the marks it began
    with are unchanged (`_Resume`); on a change it says so, undoes nothing more and
    returns False. `began`: the stop generation the start read as its first act
    (generation_token); a stop of any kind made since then is never undone."""
    vm = VmPaths.for_life(s) if vm is None else vm
    with start_transition(vm, s) as held:
        if not held:
            say(BUSY_WINDOW)
            return False
        return resume_locked(s, vm, began, say, _ResumeTiming(sleep, proxy_wait, lock_seconds))


def resume_locked(s, vm, began, say, timing=None):
    """Resume inside a machine transition, preserving the independent emergency lock."""
    from . import startwindow

    if vm is not None:

        token = generation_token(s, vm)
        if token is None:
            say(_resume_count_problem(s, vm, stop_marks(s, vm), None))
            return False
        began = began or token
        refused, lines = startwindow.before_lines(s, vm)
        if refused:
            say(" ".join(lines))
            return False
        if problem := startwindow._resource_problem(s, vm):
            say(problem)
            return False
        if getattr(s, "machine_profile", None) and stopped_since(s, vm, began):
            say("A stop was made while checking machine resources.")
            return False
    try:
        return _resume_steps(s, vm, began, say, timing or _ResumeTiming())
    except _AuthorizationRefused as error:
        say(str(error))
        return False


def _resume_count_problem(s, vm, expected, began):
    life, machine = expected
    if any(m is not None and UNCOUNTED in m.split() for m in (life, machine)):

        files = [
            path
            for mark, path in (
                (life, s.control_dir / GENERATION_FILE),
                (machine, vm.run / GENERATION_FILE if vm is not None else None),
            )
            if mark is not None and UNCOUNTED in mark.split()
        ]
        return "This emergency stop could not be counted, so no start undoes it. " + count_it_again(
            files, s.data_dir.parent
        )
    if began is None:
        return (
            "The stop count could not be read, so nothing was undone; look at "
            f"{s.control_dir}, then start again."
        )
    return ""


def _resume_ready(steps, say):
    s = steps.s
    problem = _resume_count_problem(s, steps.vm, steps.expected, steps.began)
    if problem:
        say(problem)
        return False
    if not _count_stop_request(s, say):
        return False
    if "" in steps.expected:
        say(
            "An emergency stop's mark could not be read, so nothing was undone; look at "
            f"{s.control_dir} and the model's machine's folder, then start again."
        )
        return False
    return True


def _resume_steps(s, vm, began, say, timing):
    sleep, proxy_wait, lock_seconds = timing


    try:
        left = mark_left_by_the_stop(s, vm, lock_seconds)
    except Exception as e:
        left = (
            f"The emergency stop could not mark the life as stopped, and this start could "
            f"not either ({type(e).__name__}: {e})."
        )
    if left:
        say(left)
    steps = _Resume(s, vm, lock_seconds, began)
    if not _resume_ready(steps, say):
        return False
    life, machine = steps.expected
    ok = True
    try:
        if machine is not None:
            other = _marked_by_other(vm, s)
            if other:
                say(other)
            ok, text = _resume_machine(vm, sleep, proxy_wait, steps)
            say(text)
        if ok and life is not None:
            steps.undo(
                lambda: _take_away(
                    Control(s.control_dir).dir / "emergency", "the life's emergency mark", steps, 0
                )
            )
            owner_log(s.owner_log_path, "emergency_cleared")
            say("The emergency stop is cleared; the model can be started.")
    except _NewerStop as e:
        owner_log(s.owner_log_path, "resume_gave_way", why=str(e))
        say(NEWER_STOP.format(what=e))
        return False
    except _StillInForce as e:
        back = _put_back_phrase(*_put_back_stopped(s, vm, (life, machine)))
        owner_log(s.owner_log_path, "resume_held", why=str(e), put_back=back)
        say(
            f"The model was not started: {e}, so the emergency stop stays in force and {back}. "
            f"Close what holds the file (an editor, a scan), then Start the model.cmd again."
        )
        return False
    except _NotShutDown as e:
        back = _put_back_phrase(*_put_back_stopped(s, vm, (life, machine)))
        owner_log(s.owner_log_path, "resume_not_shut_down", why=str(e), put_back=back)
        say(
            f"The model's machine's supervisor was not there to bring its way out back, so the "
            f"machine was to be shut down cleanly, to be started fresh; vm\\stop.ps1 FAILED:\n{e}"
        )
        say(
            f"The model was not started: the model's machine could not be shut down cleanly "
            f"(vm\\stop.ps1 failed: its lines are above), so the emergency stop stays in force "
            f"and {back}. Look at what stop.ps1 said and at the processes, then Start the "
            "model.cmd again."
        )
        return False
    return ok


def count_it_again(files: Sequence[Path], folder: Optional[Path]) -> str:
    """What to do about an emergency stop whose marks say it could not be counted: free the count
    files it could not write (`files`), then stop again, which counts it and writes the marks
    anew. `folder`: the life it must be made of (Emergency stop.cmd acts on the one LIFE.txt
    names, which may be another); None: no life was named."""
    again = "run Emergency stop.cmd once more" if folder is None else (
        f"make the emergency stop of the life in {folder} once more (Emergency stop.cmd, if LIFE.txt "
        f"names that life; else, in {PROJECT}: .venv\\Scripts\\python -m harness.owner --life "
        f"\"{folder}\" stop --emergency)")
    return (f"To start the model again: first make sure that {' and '.join(map(str, files))} can be "
            f"written (close what holds it open, such as an editor, a scan or a backup, and take a "
            f"read-only mark away); then {again}: it counts the stop; then Start the model.cmd.")


def _count_stop_request(s: Settings, say: Callable[[str], None]) -> bool:
    """`resume`, before it undoes anything: a stop request that could not be counted when it was
    made (another program held the count file, say) is counted now, as a stop of its own. Whether
    it came before this start began cannot be told, so this start ends (False), with nothing
    undone; the next one begins after the count, and takes the request back as any other.
    True when there is no such request."""
    control = Control(s.control_dir)
    if not control.stop_uncounted():
        return True
    head = (f"An earlier stop could not be counted when it was made ({control.dir / GENERATION_FILE} "
            f"could not be written: held by another program, or read-only). ")
    try:
        counted = control.request_stop(control.stop_request() == "now")
    except OSError:
        counted = False
    if counted and control.stop_uncounted():
        say(
            "A stop request is still uncounted or could not be read. "
            "The stop stands and nothing was started."
        )
        return False
    if counted:
        owner_log(s.owner_log_path, "stop_counted_late")
        say(head + "It is counted now. This start may have begun before that stop, so nothing was "
            "started. Run Start the model.cmd once more: that start goes on.")
    else:
        say(head + "It still cannot be counted, so the stop stands and nothing was started. Close "
            "what holds that file (an editor, a scan, a backup) or take its read-only mark "
            "away, then run Start the model.cmd again.")
    return False


def _marked_by_other(vm: VmPaths, s: Settings) -> str:
    """The mark identifies its writer. It cannot establish the outcome of a resume."""
    folder = s.data_dir.parent
    try:
        text = vm.mark.read_text(encoding="utf-8").strip()
        found = re.search(r"\(life (.*)\)\s*$", text.splitlines()[0] if text else "")
    except (OSError, ValueError):
        found = None
    if found is None:
        return f"The machine's emergency mark names no life folder ({vm.mark})."
    named = found.group(1).strip()
    if os.path.normcase(os.path.abspath(named)) == os.path.normcase(os.path.abspath(folder)):
        return ""
    return (
        f"The machine's emergency mark names another life folder ({named}). "
        "This start leaves that folder's own emergency stop in force if it has one."
    )


def _resume_if_absent(vm: VmPaths, steps: _Resume) -> tuple[bool, str] | None:
    observed = _machine_processes(vm)
    if not observed.complete:
        return False, "The machine's processes could not be verified. Its stop remains in force."
    if observed.verified:
        return None
    steps.undo(
        lambda: (
            _authorized(steps, vm),
            _take_away(vm.mark, "the model's machine's emergency mark", steps, 1),
        )
    )
    steps.machine_mark_taken()
    return True, "The model's machine was not running; it is started fresh."


def _resume_target(vm, steps, sleep, wait):
    """Return a final result or the existing supervisor for the normal resume path."""
    absent = _resume_if_absent(vm, steps)
    if absent is not None:
        return absent, None
    ok, supervisor = ready_supervisor(vm)
    if not ok:
        return (False, "Supervisor readiness was not confirmed. The stop remains in force."), None
    if supervisor is not None:
        supervisor = _confirmed_supervisor(vm, supervisor, steps, sleep, wait)
        if supervisor is None:
            return (False, "The proxy stop was not confirmed. The machine was not resumed."), None
    return None, supervisor


class _InterruptedResume(_NewerStop):
    """A stop interrupted an authorized continuation that may already have taken effect."""


def proxy_stop_id(mark: str) -> str:
    """Match the exact mark observed by vm/supervise.py without copying its contents."""
    return hashlib.sha256(mark.encode()).hexdigest()


def _confirmed_supervisor(vm, supervisor, steps, sleep, wait):
    """Wait outside the power lock. Only this supervisor may confirm this stop."""
    if supervisor.get("internet") is False:
        return supervisor
    if supervisor.get("internet") is not True or "proxy_stop" not in supervisor:
        return None
    expected = supervisor | {"proxy_stop": proxy_stop_id(steps.expected[1])}
    end = time.monotonic() + wait
    while True:
        if steps.moved():
            raise _NewerStop(what_stopped(steps.s, vm, steps.expected, steps.began))
        ok, current = ready_supervisor(vm)
        if not ok or current is None or current.get("internet") is not True:
            return None
        if current == expected:
            return current
        if current["pid"] != supervisor["pid"] or current["created"] != supervisor["created"]:
            return None
        if time.monotonic() >= end:
            return None
        sleep(0.1)


def _continue_machine(vm, steps, *, supervisor):
    """Under the power lock. No compensation until authorization succeeded."""
    _authorized(steps, vm, supervisor=supervisor)
    answers, where = _qmp_any(vm, "cont", "query-status")
    try:
        if steps.moved():
            raise _NewerStop(what_stopped(steps.s, vm, steps.expected, steps.began))
        status = _action_status(answers)
        if status.get("running") is not True or status.get("status") != "running":
            raise _ResumeUnconfirmed(f"QEMU did not confirm that the machine resumed ({where})")
        if supervisor is not None:
            _take_away(vm.mark, "the model's machine's emergency mark", steps, 1)
            if steps.moved():
                raise _NewerStop(what_stopped(steps.s, vm, steps.expected, steps.began))
    except _NewerStop as error:
        if generation_token(steps.s, vm) is None:
            raise _ResumeUnconfirmed(
                "The stop counts could not be verified during resume"
            ) from error
        raise _InterruptedResume(str(error)) from error


class _ResumeUnconfirmed(Exception):
    """The machine may have continued without confirming it."""


def _resume_machine(vm: VmPaths, sleep: Callable[[float], None], proxy_wait: float,
                    steps: _Resume) -> tuple[bool, str]:
    result, supervisor = _resume_target(vm, steps, sleep, proxy_wait)
    if result is not None:
        return result
    if supervisor is None and vm.scripts is None:
        return False, (
            f"No shutdown scripts are configured for {vm.root}. "
            "The machine was not resumed. The stop remains in force."
        )
    try:
        steps.undo(lambda: _continue_machine(vm, steps, supervisor=supervisor))
    except (_InterruptedResume, _ResumeUnconfirmed) as error:

        said, failed = _put_back_stopped(steps.s, vm, (None, steps.expected[1]))
        if not failed and isinstance(error, _InterruptedResume):
            raise
        back = _put_back_phrase(said, failed)
        if failed:
            return False, f"{error}. The machine may still be running. {back}."
        return False, f"{error}. The emergency stop stays in force and {back}."
    if supervisor is not None:
        steps.machine_mark_taken()
        return _resumed_status(vm, supervisor, sleep, proxy_wait)

    ok, out = shut_down_machine(vm, resumed_first=True)
    if not ok:
        raise _NotShutDown(out)
    steps.undo(
        lambda: _take_away(vm.mark, "the model's machine's emergency mark", steps, 1),
        machine_gone_ok=True,
    )
    steps.machine_mark_taken()
    return ok, (
        "The model's machine's supervisor was not there to bring its way out back, so the "
        "machine was shut down, to be started fresh:\n" + out
    )


def _resumed_status(vm, supervisor, sleep, proxy_wait):
    if not supervisor.get("internet"):
        return True, (
            "The model's machine continues (it had been frozen). "
            "It has no internet, as it was started."
        )
    end = time.monotonic() + proxy_wait
    while True:
        proxy = read_record(vm.run / "proxy.pid")
        if proxy and is_ours(proxy["pid"], proxy.get("created"), [vm.python_exe]):
            return True, (
                "The model's machine continues (it had been frozen); its proxy has started "
                f"(a fresh egress proxy, process {proxy['pid']}). The life waits for its "
                "way out before the model's first step."
            )
        if time.monotonic() >= end:
            return True, (
                "The model's machine continues (it had been frozen); its way out is not "
                "back yet. The life waits for it before the model's first step."
            )
        sleep(0.5)




def machine_stop(vm: Optional[VmPaths], root: Path, say: Callable[[str], None] = print, *,
                 listed: bool = True,
                 find: Callable[[VmPaths], list[tuple[int, str]]] = _vm_processes,
                 sleep: Callable[[float], None] = time.sleep) -> bool:
    """The emergency stop when no life is named and no harness of a life that can be told was
    found running (`listed` False: the processes could not be listed to look). What can be done
    without a life is done: the model's machine's stop count and mark, the model's way out cut, the model's machine
    frozen (each as the life's emergency stop does it), and every harness still found by its
    command line (one whose life cannot be told, or whose folder holds no life) ended
    (`end_harnesses`); then checked: the model's internet, every harness of any life on this PC, the model's
    machine. No life's mark is written and no ALERT.txt line (no life is known); model servers
    running are reported, never ended (none can be told to be a life's without its record).
    Returns whether every step and check passed."""
    mark = f"emergency stop at {log_time()} (no life named)\nid {os.urandom(8).hex()}\n"
    tests_note, tests_only = _tests_lines()
    if tests_note:
        say(tests_note)
    say(f"No life was named (LIFE.txt is missing or empty), and "
        + ("no harness of a life that can be told was found running on this computer"
           if listed else "the processes could not be listed to look for a harness")
        + f": the model's machine ({root}) is stopped, and every harness found is ended.")
    results: list[tuple[bool, str]] = []
    checks = _place_checks([vm], say)

    def step(name: str, do: Callable[[], tuple[bool, str]]) -> None:
        try:
            ok, text = do()
        except Exception as e:
            ok, text = False, f"failed: {type(e).__name__}: {e}"
        results.append((ok, text))
        say(f"{name}: {text}")
    if vm is None:
        say(f"0. marks: the model's machine's folder ({root}) is not there: there is no machine to "
            f"cut off or freeze")
        _say_to_runner(CUT_FILE_VARIABLE)
    else:
        def marks() -> tuple[bool, str]:
            failed = []
            try:
                bump_machine(vm)
                counted = True
            except OSError as e:
                counted = False
                failed.append(f"the model's machine's stop count could not be raised ({e}): its mark is "
                              f"written as uncounted, which no start takes back")
            try:
                write_held(vm.mark, mark + ("" if counted else f"{UNCOUNTED}\n"))
            except OSError as e:
                failed.append(f"the model's machine's mark could not be written ({e})")
                checks.append(("the marks", False, "NOT MARKED: the model's machine's emergency mark could "
                                                   "not be written"))
            if not counted:
                checks.append(("the count", False, "NOT COUNTED: the model's machine's stop count could "
                                                   "not be raised; its mark says so, and no start "
                                                   "takes it back. " + count_it_again(
                                                       [vm.run / GENERATION_FILE], None)))
            if failed:
                return False, "; ".join(failed) + "; the steps go on all the same"
            return True, "the model's machine's stop count and mark: nothing of it is started again until Start the model.cmd"
        step("0. marks", marks)
    before = Before(proxy_records(vm), qemu=qemu_pid(vm) if vm is not None else None)
    if vm is not None:
        step("1. the model's way out", lambda: _cut_for_runner(vm, find))
    if vm is not None:
        step("3. the model's machine", lambda: _under_lock(None, vm, lambda: freeze_machine(vm)))
    checks += _count_for_every_run(say)
    try:
        found = listed_harnesses()
    except Exception:
        found = None
    if found is None or found:
        step("2d. every harness found by its command line", lambda: end_harnesses(found, []))
    checks += _stop_unnamed_machines([vm], mark, find, say, sleep)
    if vm is not None:
        ok, text = _settled(lambda: check_internet(vm, before, find=find), sleep)
        checks.append(("the model's internet", ok, text))
        say(f"check, the model's internet: {text}")

    def harnesses() -> tuple[bool, str]:
        found = harness_processes()
        if found is None:
            return False, ("NOT KNOWN TO BE STOPPED: whether a harness runs on this computer could "
                           "not be looked at (the processes could not be listed)")
        seen = [(pid, line) for pid, line in found if line is not None]

        unread = [pid for pid, line in found if line is None and not _ended(pid)]
        if seen:
            return False, ("STILL RUNNING: a harness runs on this computer (found by its command "
                           "line): " + "; ".join(f"process {pid} ({line[:200]})" for pid, line in seen)
                           + ("; " + unread_harnesses(unread) if unread else ""))
        if unread:
            return False, NOT_KNOWN_HEAD + unread_harnesses(unread)
        return True, "not running: no harness of any life runs on this computer"
    ok, text = _settled(harnesses, sleep)
    checks.append(("the model", ok, text))
    say(f"check, the model: {text}")
    if vm is not None:
        ok, text = _settled(lambda: check_machine(vm, before), sleep)
        checks.append(("the model's machine", ok, text))
        say(f"check, the model's machine: {text}")
    program = next(f.default for f in fields(Settings) if f.name == "server_program").name
    try:
        say(f"check, model servers: {_server_report(program, program.lower() in PYTHON_PROGRAMS)}")
    except OSError as e:
        say(f"check, model servers: the {program} listing could not be read ({e})")
    stepped = all(r[0] for r in results)
    passed = stepped and all(c[1] for c in checks)
    if vm is not None or not all(c[1] for c in checks):
        say(f"RESULT: {overall(checks)}{tests_only}" + ("." if stepped or not passed else
                                                        ", though a step reported a problem (see above)."))
    else:
        say(f"RESULT: no harness of any life runs on this computer (checked); the model's machine's folder "
            f"{root} is not there, so there was no machine to cut off or freeze{tests_only}"
            + ("." if stepped else ", though a step reported a problem (see above)."))
    return passed





def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m harness.power",
                                description="The emergency stop of a life, and what follows it.")
    p.add_argument("--life", type=Path, help="the life's folder (for `emergency`, it may be "
                                             "left out: then every life found running is stopped, "
                                             "and the model's machine)")
    p.add_argument("action", choices=["emergency", "resume", "generation", "authorize", "still",
                                      "running"])

    p.add_argument("--began-generation", default="", help=argparse.SUPPRESS)



    p.add_argument("--machine-folder-read", default=None, help=argparse.SUPPRESS)
    p.add_argument("--machine-count-read", default=None, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    _configure_output(args.action)
    say = lambda text: print(text, flush=True)
    if args.action == "emergency":
        return emergency_main(args.life, say)
    if args.life is None:
        p.error(f"--life <the life's folder> is needed for {args.action}")
    from .life_folder import target_settings

    try:
        s = target_settings(args.life, for_start=args.action in ("authorize", "resume"))
    except LifeError as e:
        print(e, file=sys.stderr)
        return 2
    if args.action == "generation":

        vm = VmPaths.for_life(s)
        token = generation_token(s, vm)
        if token is None:
            print("the stop count could not be read", file=sys.stderr)
            return 1
        if moved := _moved_since_read(vm, token, args):
            say(moved)
            return 0
        print(token)
        return 0
    if args.action == "running":

        ok, text = check_him(s, before_steps(s, None), pc_wide=False)
        if ok:
            return 0
        say(f"The model's harness has not ended, though its supervisor has: {text}. Stop the model.cmd stops "
            f"it gently, Emergency stop.cmd at once.")
        return 1
    if args.action in ("authorize", "still"):


        vm = VmPaths.for_life(s)
        began = args.began_generation or None
        if args.action == "still":
            if generation_token(s, vm) is None:
                say("The stop count could not be read, so the model is not started.")
                return 1
            if stopped_since(s, vm, began):
                say("A stop was made after this start began, so the model is not started.")
                return 1
            return 0
        ok, why = authorize(s, vm, began)
        if not ok:
            say(f"The model's machine was not started: {why}.")
        return 0 if ok else 1
    return 0 if resume(s, say=say, began=args.began_generation or None) else 1


MOVED = "moved"
ALL_STOPPED = "all-stopped"


def _moved_since_read(vm: VmPaths | None, token: str, args) -> str:
    """What Start the model.cmd is told when a count that it read itself, as its first act, has
    moved since: the machine's, or for a life with no machine that of this copy. Else ""."""
    if machine_moved_since_read(vm, token, args.machine_folder_read, args.machine_count_read):
        return MOVED
    read = os.environ.get("HARNESS_COPY_COUNT_READ")
    moved = vm is None and read is not None and token.partition("+")[2] != read
    return ALL_STOPPED if moved else ""


def machine_moved_since_read(vm: Optional[VmPaths], token: str, folder_read: Optional[str],
                             count_read: Optional[str]) -> bool:
    """Start the model.cmd reads the model's machine's stop count itself as its first act (in the folder
    the place file names), before any Python runs: whether that count has moved since, for a
    life whose machine is that folder (a stop of the model's machine alone, made as the start began:
    Emergency stop.cmd with no LIFE.txt, the fallback, another life's emergency stop). Also
    True when cmd could not read it. A life with no machine, or with another machine, is not
    looked at here (False)."""
    if vm is None or folder_read is None or count_read is None:
        return False
    try:
        same = os.path.normcase(os.path.abspath(folder_read.strip().strip('"').rstrip("\\/"))) == \
            os.path.normcase(os.path.abspath(vm.root))
    except (OSError, ValueError):
        return False
    if not same:
        return False
    machine = token.split("+", 1)[1]
    from vm.stopcount import effective_count


    return effective_count(count_read, os.environ.get("HARNESS_WINDOW_COUNT_READ")) != machine


def _machine_unnamed(root: Path) -> VmPaths | None:
    """The machine in `root` when no readable life names it. Never raises."""
    if place.HERE.problem:
        return _supervised_machine()
    return VmPaths.at(root) if root.is_dir() else None


def _supervised(row: dict, known: Sequence[VmPaths | None]) -> VmPaths | None:
    """The machine that a process keeps on as this copy's vm\\supervise.py, folder and port, by its
    command line. None: it is not that program, its machine is in `known`, or (in the tests) not
    one of theirs. ValueError: it is that program, and which machine it keeps on is not clear."""
    argv = command_arguments(str(row.get("CommandLine") or ""), strict=True)
    script = os.path.normcase(PROJECT / "vm" / "supervise.py")
    if not argv[3:] or argv[1] != "-I" or os.path.normcase(argv[2]) != script:
        return None
    vm, test = VmPaths.at(Path(argv[3])), _test_folder()
    if any(_same_machine(vm, k) for k in known) or not (test is None or _inside(vm.root, test)):
        return None
    ports = re.findall(
        r"hostfwd=tcp:127\.0\.0\.1:([1-9][0-9]{0,4})-:22(?![0-9])", " ".join(argv[4:])
    )
    program = os.path.normcase(vm.python_exe)
    ran = {os.path.normcase(argv[0]), os.path.normcase(str(row.get("ExecutablePath") or ""))}
    if ran != {program} or len(ports) != 1:
        raise ValueError
    return replace(vm, ssh_port=int(ports[0]))


def _supervised_machines(known: Sequence[VmPaths | None] = ()) -> tuple[list[VmPaths], str]:
    """Every machine that this copy's vm\\supervise.py keeps on, but for those in `known`, and what
    could not be told ("" when nothing). Only looks, and never raises."""
    found: dict[str, VmPaths] = {}
    unclear = []
    try:
        rows = _process_rows(["python.exe"])
        if rows is None:
            return [], "the processes could not be listed"
        for row in rows:
            try:
                if vm := _supervised(row, known):
                    found[os.path.normcase(vm.root)] = vm
            except Exception:
                unclear.append(
                    f"which machine process {row.get('ProcessId')} keeps on could not be told"
                )
    except Exception as e:
        unclear.append(f"the processes could not be looked at ({type(e).__name__})")
    return list(found.values()), "; ".join(unclear)


def _supervised_machine() -> VmPaths | None:
    """The only machine kept on, for a stop while the place file cannot be read. None when there is
    none or more than one: `_stop_unnamed_machines` goes to every one of them."""
    found, _ = _supervised_machines()
    return found[0] if len(found) == 1 else None


def _left_machine(known) -> tuple[list[VmPaths], str]:
    """For a run without a machine (`known` begins with None): the place file's machine, when its
    QEMU was left on without a supervisor, and what could not be told ("" when nothing). QEMU is
    known by its program file, which lies in the machine's folder. Only looks, and never raises."""
    try:
        if known[0] is not None or place.HERE.problem:
            return [], ""
        vm = _machine_unnamed(_machine_root())
        if vm is None or any(_same_machine(vm, k) for k in known):
            return [], ""
        observed = _machine_processes(vm)
        if observed.verified:
            return [vm], ""
        return [], "" if observed.absent else f"whether the machine in {vm.root} is on"
    except Exception as e:
        return [], f"the place file's machine could not be looked for ({type(e).__name__})"


def _stop_unnamed_machines(known, mark: str, find, say, sleep) -> list[tuple[str, bool, str]]:
    """Machines kept on by this copy that nothing named to this stop (`known`: those it stops): the
    place file may name another folder than the machine that is on, or the run may have none. Each
    is marked, cut off and frozen as another life's is. The stop then never ends as "stopped".
    Called only once the known machine is dealt with, so that it is never waited for."""
    machines, unclear = _supervised_machines(known)
    left, doubt = _left_machine([*known, *machines])
    machines += left
    checks = [(UNNAMED, False, f"NOT KNOWN: {why}") for why in (unclear, doubt) if why]
    looks = []
    for vm in machines:
        where = f"the machine in {vm.root}, which nothing named to this stop"
        try:
            before = Before(proxy_records(vm), qemu=qemu_pid(vm))
        except Exception:
            before = Before([])
        steps = (
            ("marks", lambda vm=vm: (True, _mark_other_machine(vm, mark) or "written")),
            ("way out", partial(cut_way_out, vm, find)),
            ("machine", partial(_under_lock, None, vm, partial(freeze_machine, vm))),
        )
        for name, do in steps:
            try:
                say(f"3b. {where}: {name}: {do()[1]}")
            except Exception as e:
                say(f"3b. {where}: {name}: failed: {type(e).__name__}: {e}")
        checks.append((UNNAMED, False, f"NOT KNOWN: {where}, was on"))
        looks += (
            ("the model's internet", where, partial(check_internet, vm, before, find=find)),
            ("the model's machine", where, partial(check_machine, vm, before)),
        )
    for name, where, look in looks:
        passed, text = _settled(look, sleep)
        checks.append((name, passed, f"{text} ({where})"))
    for name, _, text in checks:
        say(f"check, {name}: {text}")
    return checks


def _named_machine(folder: Path) -> VmPaths | None:
    """The machine that a life.toml names although its settings as a whole cannot be used (its key
    files missing, say). None when it does not name one plainly."""
    import tomllib

    test = _test_folder()
    with contextlib.suppress(Exception):
        values = tomllib.loads((folder / LIFE_FILE).read_text(encoding="utf-8"))
        address, port = Path(values["vm_qmp_address"]), values.get("vm_port", SSH_PORT)
        root = address.parent.parent
        named = values["world"] == "vm" and address == root / "run" / "qmp.sock"
        ours = root.is_absolute() and root.is_dir() and (test is None or _inside(root, test))
        if named and ours and type(port) is int:
            return replace(VmPaths.at(root), ssh_port=port)
    return None


def _kept_on(vm: VmPaths | None) -> VmPaths | None:
    """`vm`, for the emergency stop. While the place file cannot be read, what the life leaves
    out (folder, port) comes from the machine that is kept on."""
    if vm is None or not place.HERE.problem:
        return vm
    machines, _ = _supervised_machines()
    if vm.root == VM_RUN.parent:
        return machines[0] if len(machines) == 1 else vm
    return next((on for on in machines if _same_machine(on, vm)), vm)


def place_doubt(vm: VmPaths | None) -> str:
    """Why no stop may end as "stopped", however well its steps went ("" when it may): where the
    machine is could not be read, or a life names another machine or port than the place file."""
    if place.HERE.problem:
        return f"NOT KNOWN: {place.HERE.problem}"
    if vm is None or (vm.scripts and getattr(vm, "ssh_port", SSH_PORT) == SSH_PORT):
        return ""
    test = _test_folder()
    if test is not None and _inside(vm.root, test):
        return ""
    other = "ssh port" if vm.scripts else "machine"
    return f"NOT KNOWN: the run's settings name another {other} than the place file"


def _place_checks(machines, say) -> list[tuple[str, bool, str]]:
    """The emergency stop's check of the place file: said and counted only when it fails, and
    never a reason for a stop not to go on."""
    try:
        doubts = dict.fromkeys(filter(None, map(place_doubt, machines)))
    except Exception as e:
        doubts = [f"NOT KNOWN: the machine could not be compared with it ({type(e).__name__})"]
    for doubt in doubts:
        say(f"check, {PLACE_FILE}: {doubt}")
    return [(PLACE_FILE, False, doubt) for doubt in doubts]


def emergency_settings(folder: Path) -> tuple[Settings, Optional[VmPaths], str]:
    """The life's settings and machine for the emergency stop, and "" ; or, when its
    life.toml cannot be read as settings (missing, broken, or naming a setting that no
    longer exists), the default places (its data folder, and the machine it names plainly, else
    that of the place file, whatever the life's world) and what could not be read."""
    s = None
    try:
        s = life_settings(folder)
        return s, _kept_on(VmPaths.for_life(s)), ""
    except Exception as e:
        folder = Path(folder).resolve()

        if s is None:
            s = StopDefaults(folder)
        else:
            s = Settings(
                data_dir=folder / "data",
                world_dir=folder / "world",
                stop_record_kind=s.stop_record_kind,
            )
        vm = _kept_on(_named_machine(folder)) or _machine_unnamed(_machine_root())
        return s, vm, str(e) if isinstance(e, LifeError) else f"{type(e).__name__}: {e}"


def _emergency_output(write: Callable[[str], None]) -> Callable[[str], None]:
    """A failed diagnostic must never interrupt a step or silence later attempts."""

    def emit(text: str) -> None:
        with contextlib.suppress(Exception):
            write(text)

    return emit


def emergency_main(folder: Optional[Path], say: Callable[[str], None] = print,
                   machine_root: Optional[Path] = None) -> int:
    """The emergency stop from the command line: every step, even when the life's
    settings cannot be read; what could not be read is said after the steps. With no
    life named (Emergency stop.cmd with no LIFE.txt): every life whose harness runs on this
    PC (the first found leads, step 2c takes the others), or, when none runs, the model's machine
    alone (`machine_stop`, the model's machine's folder as the place file names it)."""


    _say_to_runner(STARTED_FILE_VARIABLE)
    say = _emergency_output(say)
    say("EMERGENCY STOP")
    if folder is None:
        found = running_lives()
        if not found:
            root = _machine_root() if machine_root is None else machine_root
            vm = _machine_unnamed(root)
            ok = machine_stop(vm, vm.root if vm else root, say, listed=found is not None)
            say("To continue later: Start the model.cmd (it unfreezes the model's machine and brings the model's way "
                "out back).")
            return 0 if ok else 1
        folder = found[0]
        say(f"No life was named (LIFE.txt is missing or empty), so every life whose harness "
            f"runs on this computer is stopped: {', '.join(map(str, found))}.")
    s, vm, unread = emergency_settings(folder)
    ok = emergency_stop(s, vm, say=say)
    if unread:
        say(f"The life's settings could not be read ({unread}), so the default places were "
            f"used: its data folder {s.data_dir}"
            + (f" and the model's machine's folder {vm.root}" if vm else ", and no machine (none found)")
            + ". Check them by hand.")
    tests_only = _tests_lines()[1]
    say(f"Done. Everything is stopped{tests_only}." if ok and not unread else
        "Not everything worked as it should; the step and check lines above say which. Look "
        "at the processes by hand." if not ok else f"The steps ran{tests_only}.")
    say("To continue later: Start the model.cmd (it unfreezes the model's machine and brings the model's way out back).")
    return 0 if ok and not unread else 1


def _configure_output(action: str) -> None:
    if __name__ != "__main__":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            if action != "emergency":
                raise


if __name__ == "__main__":
    sys.exit(main())
