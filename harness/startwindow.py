"""The model's window on the PC (the window Start the model.cmd opens, titled "the model: do not
close") and what closing it does: the owner's design. Owner side only:
nothing here is ever shown to the model.

- A gentle stop (Ctrl+C in that window, Stop the model.cmd, `owner stop`, Stop gently in the
  owner's window) ends only the model's thinking. The model's machine stays on, with its internet and
  everything open on it, and the next start goes on with that machine (`found` says so).
- Closing that window shuts the model's machine down as `owner stop --with-machine` does: the model's
  thinking stopped first, then the machine cleanly (vm\\stop.ps1). This holds while the model runs
  (the supervisor's handler, `arm`) and after a stop that left the machine running (`after`, which
  keeps the window open until then). The stop runs as a process of its own, so it outlives the
  window; what it says goes to data\\window-closed-stop.txt.
- The emergency stop is not changed: it stops everything at once. Closing the window never acts
  while an emergency stop is in force, nor while a stop with the machine is under way (its record,
  run\\machine-stopping.json, written by `owner stop --with-machine` before it counts the stop), nor
  once the machine is another start's (run\\start-authorized.json names another life or other
  counts: only one life uses the machine at a time).

    python -m harness.startwindow --life <folder> before  before a start's record (power authorize):
                                                          refuses while a stop with the machine is
                                                          under way or while it runs for another life
    python -m harness.startwindow --life <folder> found   the model's machine runs already: what is found
    run --began-generation <token> --machine-folder-read <path>
        verify settings and ownership, resume and start or reuse the machine, then run
        the supervisor (harness.supervise, the same command as before), then `power running`, then
        `after`, in this one process: no step of cmd's comes between the supervisor's end and the
        armed wait (after a Ctrl+C, cmd asks "Terminate batch job (Y/N)?" at its next step: that
        question now comes only after the wait). Ctrl+C and Ctrl+Break do not end this process.
    python -m harness.startwindow --life <folder> after   the model is not running: what still runs;
                                                          with the machine running, wait for the window
Exit codes of `after` (and `run`): 0 nothing of the model's runs (Start the model.cmd exits);
3 another start has taken the life or its machine up (the window closes); 5 the machine
runs and no one can close this window by hand (no console to type in): said, not waited for; `run`
also 6: the model's harness still runs though its supervisor has ended (power running said so).
`before`: 0 go on; 4 a stop with the machine is under way, or the machine runs for another life:
nothing is started."""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath
from typing import Callable, Optional, Sequence

from .config import Settings, check_guard_window
from .control import Control, host_log, owner_log, write_alert
from .life_folder import LifeError, harness_running
from .life_folder import target_settings as life_settings
from .text import fmt_ts

PROJECT = Path(__file__).resolve().parent.parent
CLOSED_OUTPUT = "window-closed-stop.txt"
CTRL_CLOSE_EVENT = 2
LOOK_SECONDS = 5.0
AFTER_OTHER_START = 3
BEFORE_REFUSED = 4
AFTER_NOT_WAITED = 5
RUN_STILL_RUNS = 6
STOPPING_FILE = "machine-stopping.json"
CLOSED_EXIT = 0xC000013A
CLOSE_ENDS_SECONDS = 2.0
_DETACHED = 0x00000008 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
_BREAKAWAY = 0x01000000
_HANDLERS: list = []


WINDOW_ID = "HARNESS_WINDOW_ID"
START_LOG = "HARNESS_START_LOG"
SYSTEM_RESERVE_MIB = 6 * 1024
SERVED_RESERVE_MIB = 2 * 1024
_OTHER_RESOURCES = "The running machine is not confirmed to have this run's processors and memory."
_NOTHING_STARTED = {
    3: "The machine was not started. The programs running on this PC could not be listed or "
    "identified with certainty, so it is not known whether one of them belongs to the machine. "
    "Start again in a moment.",
    4: "The machine was not started. Part of it is still running from an earlier start. Shut the "
    "machine down first, then start again.",
    5: "The machine was not started. The disk in it is not this run's.",
}


def stop_with_machine(folder: Path, s: Settings, began: str, after_stop: bool) -> subprocess.Popen:
    """Detach a conditional request. A failed log must never prevent dispatch."""
    from . import power

    vm = power.VmPaths.for_life(s)
    argv = [
        sys.executable,
        "-m",
        "harness.owner",
        "--life",
        str(folder),
        "stop",
        "--with-machine",
        "--window-close",
        began,
        os.environ.get(WINDOW_ID, ""),
        str(vm.root),
        "waiting" if after_stop else "running",
    ]
    with contextlib.ExitStack() as files:
        try:
            out = files.enter_context((s.data_dir / CLOSED_OUTPUT).open("wb"))
            out.write(
                time.strftime("%Y-%m-%d %H:%M:%S ").encode() + b"the model's window was closed\n"
            )
            out.flush()
        except OSError:
            out = subprocess.DEVNULL

        def launch(flags):
            return subprocess.Popen(
                argv,
                cwd=PROJECT,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )

        try:
            child = launch(_DETACHED | _BREAKAWAY)
        except OSError:
            child = launch(_DETACHED)
        with contextlib.suppress(OSError):
            files.close()
        return child


def mark_stopping(vm, life: Path) -> bool:
    """`owner stop --with-machine`, before it counts the stop of the model's machine: the record that
    a stop with the machine is under way (this process, by id and creation time, when it began,
    for which life), in the machine's run folder, which every life using that machine shares.
    Whether it was written; never raises (a stop never fails for it)."""
    if vm is None:
        return False
    try:
        from . import power
        power.write_record(vm.run / STOPPING_FILE, life=str(life), began=time.time())
        return True
    except Exception:
        return False


def unmark_stopping(vm) -> bool:
    """The record taken away once that stop has ended, if it is still this process's. Tried again
    while a reader holds it. Whether no record of this process is left; never raises."""
    try:
        from . import power
        from .control import held_retry, remove_held

        path = vm.run / STOPPING_FILE
        record = held_retry(lambda: power.read_record(path, strict=True))
        return record is None or record["pid"] != os.getpid() or remove_held(path)
    except Exception:
        return False


def stopping(vm) -> Optional[dict]:
    """The stop with the model's machine under way now: its record, while the process it names
    (id and creation time) runs; None when there is none (a record left by a stop that has
    ended or was ended is not one)."""
    if vm is None:
        return None
    try:
        from . import power
        record = power.read_record(vm.run / STOPPING_FILE)
        if power.identified(record) and power.is_ours(record["pid"], record["created"],
                                                      power.PYTHON_PROGRAMS):
            return record
    except Exception:
        pass
    return None


def _run_name(folder: object) -> str:
    """Another run as the owner is told of it: by its name, never by its folder."""
    return PureWindowsPath(str(folder)).name or "without a name"


def _gb(mib: float) -> str:
    """Rounded up, so that no less is named than is needed."""
    return f"{math.ceil(mib / 1024 * 10) / 10:g} GB"


def stopping_words(record: dict, s: Settings) -> str:
    """That stop, as the owner is told it."""
    began = record.get("began")
    when = f", begun {fmt_ts(began, s.shown_timezone)}" if isinstance(began, (int, float)) else ""
    life = f", for the run {_run_name(record['life'])}" if record.get("life") else ""
    return f"a stop with the machine, process {record['pid']}{when}{life}"


def _same_folder(a: object, b: Path) -> bool:
    try:
        return os.path.samefile(str(a), str(b))
    except (OSError, TypeError, ValueError):
        return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def last_start(vm) -> Optional[dict]:
    """The record of the last start that took the model's machine up (power.authorize:
    run\\start-authorized.json: the life's folder and the counts it began at), or None."""
    if vm is None:
        return None
    try:
        from vm.stopcount import read_start

        return read_start(vm.run)
    except (OSError, ValueError, ImportError):
        return None


def taken_by(vm, s: Settings, began: str = "") -> str:
    """Whom the model's machine belongs to now, when not to the start of this life that began at
    `began` (its stop counts, "life+machine"): "another life's start (the run X)" or "a
    later start of this life"; "" when it is still this start's, or that cannot be read for sure
    (as vm\\stopcount.py taken_over)."""
    record = last_start(vm)
    if record is None:
        return ""
    folder = record.get("life_folder")
    if folder and not _same_folder(folder, s.data_dir.parent):
        return f"another life's start (the run {_run_name(folder)})"
    if began and "+" in began and f"{record.get('life')}+{record.get('machine')}" != began:
        return "a later start of this life"
    window = os.environ.get(WINDOW_ID)
    if window and _window_replaced(vm, s, record, window):
        return "a later start of this life"
    return ""


def _window_replaced(vm, s, record, window):
    from . import power

    if record.get("window") != window:
        return True

    with power.machine_transition(vm, life=s) as held:
        if not held:
            return False
        try:
            return (s.control_dir / "window-id").read_text(encoding="ascii") != window
        except (OSError, ValueError):
            return False


def _current_window(s, vm, began):
    return vm is not None and owns_machine(
        s, vm, began, os.environ.get(WINDOW_ID), began.partition("+")[2]
    )


def _waiting_close_block(s, vm, began, qemu_runs):
    """Between guests a verified supervisor can restart this same machine."""
    from . import power

    if qemu_runs is None:
        observed = power._machine_processes(vm)


        if observed.verified:
            return ""
        if not observed.complete:
            return "nothing: the machine's guest processes could not be verified"
    elif qemu_runs():
        return ""
    record = power.read_record(vm.run / "supervisor.pid", strict=True)
    if record is None:
        return "nothing: the model's machine no longer runs"


    if not (
        power.identified(record)
        and type(record.get("ready", True)) is bool
        and power.is_ours(record["pid"], record["created"], [vm.python_exe])
        and _current_window(s, vm, began)
    ):
        return "nothing: the machine supervisor or this window could not be verified"
    return ""


def window_closed(folder: Path, s: Settings, *, after_stop: bool, began: str = "",
                  start: Optional[Callable[[Path, Settings], object]] = None,
                  qemu_runs: Optional[Callable[[], bool]] = None) -> str:
    """What closing the model's window does, at once (Windows ends the window's processes about 5
    seconds after it is closed): for a life with the model's machine, the model stopped and the machine
    shut down (`start`: owner stop --with-machine, a process of its own). Nothing while an
    emergency stop is in force (it has done all of it), nor while a stop with the machine is under
    way, nor once the machine is another start's (`taken_by`: another life's, or a later start of
    this life than the one that began at `began`); after a stop nothing when the machine no longer
    runs or another start has taken the life up. Returns what was done, also written to the host
    log; a failure to start the stop goes to ALERT.txt as well. Never raises."""
    try:
        from . import power
        vm = power.VmPaths.for_life(s)
        if vm is None:
            return "nothing: this life has no machine of the model's"
        if Control(s.control_dir).emergency() or vm.mark.exists():
            done = "nothing: an emergency stop is in force (it has stopped everything)"
        elif (under_way := stopping(vm)) is not None:
            done = f"nothing: {stopping_words(under_way, s)} is under way"
        elif taken := taken_by(vm, s, began):
            done = f"nothing: the model's machine has been taken up by {taken}"
        elif after_stop and harness_running(s.lock_path):
            done = "nothing: another start has taken the life up and its machine with it"
        elif after_stop and (blocked := _waiting_close_block(s, vm, began, qemu_runs)):
            done = blocked
        else:
            with contextlib.suppress(Exception):
                owner_log(s.owner_log_path, "window_closed", after_stop=after_stop)
            try:
                if start:
                    start(folder, s)
                else:
                    stop_with_machine(folder, s, began, after_stop)
                done = "a stop with the machine was requested (outcome not yet confirmed)"
            except Exception as e:
                done = (f"the stop with the model's machine could NOT be started ({type(e).__name__}: "
                        f"{e}), so the model's machine may still run")
                write_alert(s.data_dir, f"the model's window was closed, but {done}. Stop the model.cmd "
                                        f"answered Y shuts it down; Emergency stop.cmd stops everything.")
        with contextlib.suppress(Exception):
            phase = "after the model had stopped" if after_stop else "while the model ran"
            host_log(
                s.host_log_path, f"the model's window was closed {phase}: {done}", s.log_max_bytes
            )
        return done
    except Exception as e:
        return f"not known ({type(e).__name__}: {e})"


def arm(action: Callable[[], object]) -> bool:
    """Run `action` when this process's console window is closed (Windows' CTRL_CLOSE_EVENT;
    Ctrl+C and Ctrl+Break go on to Python as before). Whether it could be set up."""
    if sys.platform != "win32":
        return False
    from ctypes import wintypes
    handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def handler(event: int) -> bool:
        if event != CTRL_CLOSE_EVENT:
            return False
        try:
            action()
        except BaseException:
            pass
        return True
    kept = handler_type(handler)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetConsoleCtrlHandler.argtypes = [handler_type, wintypes.BOOL]
    if not k32.SetConsoleCtrlHandler(kept, True):
        return False
    _HANDLERS.append(kept)
    return True


def typed_into() -> bool:
    """Whether this process reads a console the owner can type in (Start the model.cmd's own window);
    not a file, a pipe or NUL (the copy's launcher, a start with no input)."""
    if sys.platform != "win32":
        return sys.stdin is not None and sys.stdin.isatty()
    try:
        import msvcrt
        from ctypes import wintypes
        mode = wintypes.DWORD()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(0), ctypes.byref(mode)))
    except (OSError, ValueError, AttributeError):
        return False


def _machine_now(vm) -> tuple[str, str]:
    """The model's machine as this PC's process list and the emergency stop's marks show it, with no
    QEMU socket opened (an emergency stop must always find its sockets free): ("emergency", why),
    ("running", "QEMU, process N"), ("off", ...) or ("unknown", why)."""
    from . import power
    if vm.mark.exists():
        return "emergency", f"an emergency stop's mark is there ({vm.mark})"
    try:
        pids = power.qemu_pids(vm, strict=True)
    except OSError as e:
        return "unknown", f"whether QEMU runs could not be looked at ({e})"
    if pids:
        return "running", f"QEMU, process {', '.join(map(str, pids))}"
    return "off", "no QEMU of the model's machine runs"


def found_lines(s: Settings) -> list[str]:
    """Start the model.cmd, when the model's machine runs already: that this start goes on with it, and
    what is found of it and of its way out now (no QEMU socket is asked)."""
    from . import machine_start, power, stopfacts
    vm = power.VmPaths.for_life(s)
    state, detail = _machine_now(vm)
    began = machine_start.qemu_started_at(vm)
    since = f", running since {fmt_ts(began, s.shown_timezone)}" if began else ""
    internet = stopfacts.internet(vm, thorough=False)
    lines = [f"The model's machine is already running ({detail}{since}), so this start goes on with it: "
             f"what is open on it stays open."]
    if state != "running":
        lines.append(f"As found now: {state} ({detail}).")
    lines.append(f"Its way out to the internet: {internet.value} ({internet.detail}).")
    return lines


def before_lines(s: Settings, vm=None) -> tuple[int, list[str]]:
    """Start the model.cmd, before its record of this start (power authorize, which writes
    run\\start-authorized.json over the last start's): BEFORE_REFUSED and why while a stop with the
    model's machine is under way (of this life or another using the same machine: the machine is
    being shut down, and a start now would go on with it or start it beside that stop), and while
    the machine runs for another life's start (one life uses it at a time: this start would take
    over that life's running machine; the owner's decision: refuse, and leave
    that machine as it is); else 0. Looks at the process list and the records only (no QEMU
    socket). An existing machine needs a readable owner even when frozen."""
    from . import power

    if vm is None:
        vm = power.VmPaths.for_life(s)
    if vm is None:
        return 0, []
    under_way = stopping(vm)
    if under_way is not None:
        return BEFORE_REFUSED, [
            f"The model's machine is being shut down ({stopping_words(under_way, s)}), "
            f"so the model was not started. Start it once that stop has ended."
        ]
    observed = power._machine_processes(vm)
    if not observed.complete:
        return BEFORE_REFUSED, ["It could not be checked whether the machine is running."]
    return _machine_available(vm, last_start(vm) or {}, s, observed)


def _other_run_words(folder, *, frozen):
    still = "still frozen by an emergency stop" if frozen else "still on"
    how = "Shut that machine down first, then start this run."
    if not Path(folder).is_dir():
        how = (
            "The folder of that run is gone, so stop this run with its machine: that shuts down "
            "the same machine. Then start it."
        )
    return f"The machine of the run {_run_name(folder)} is {still}. {how}"


def machine_of_other_run(s: Settings) -> dict | None:
    """The state of a refusal because of another run's machine: that run's folder and name, and
    whether an emergency stop has frozen the machine. None when no other run's machine is on, or
    when that is not known for sure. Only looks."""
    from . import power

    vm = power.VmPaths.for_life(s)
    if vm is None:
        return None
    folder = (last_start(vm) or {}).get("life_folder")
    if not isinstance(folder, str) or not folder or _same_folder(folder, s.data_dir.parent):
        return None

    seen = power._machine_processes(vm)
    if not (seen.verified or (seen.absent and not power.supervisor_absent(vm))):
        return None
    return {"folder": Path(folder), "name": _run_name(folder), "frozen": vm.mark.exists()}


def stop_of_other_run(s: Settings, expected: Path, registered: Callable[[Path], bool]) -> list[str]:
    """The command that shuts down the machine of the run which keeps `s` from starting: that
    run's own stop with the machine, the same as on its own page, also for a frozen machine.
    `expected` is the run the owner was shown. `registered` is the host's own list of runs, never
    a path from a browser. LifeError when the machine is not (or no longer) that run's."""
    found = machine_of_other_run(s)
    if found is None or not _same_folder(found["folder"], expected):
        raise LifeError("The machine is no longer in use by that run. Try the start again.")
    folder = found["folder"]
    if registered(folder) is not True:
        raise LifeError(f"The run {found['name']} is not one of the runs here.")
    settings = life_settings(folder)
    from . import power

    if power.VmPaths.for_life(settings) != power.VmPaths.for_life(s):
        raise LifeError(f"The run {found['name']} does not name this machine.")
    program = [sys.executable, "-m", "harness.owner", "--life", str(folder)]
    return [*program, "stop", "--with-machine"]


def _used_by_other(vm, folder):
    from . import run_disks

    if not folder or not isinstance(folder, str):
        return "It is not known which run used the machine last."
    if run_disks.separate(vm.root):
        return _other_run_words(folder, frozen=vm.mark.exists())
    if vm.mark.exists():
        return f"The machine still belongs to another run ({_run_name(folder)})."


    how = (
        "Use Stop the model.cmd of that run and answer Y."
        if Path(folder).is_dir()
        else "The folder of that run is gone, so use Stop the model.cmd of this run "
        "and answer Y. It shuts down the same machine."
    )
    return (
        f"The machine is in use by another run ({_run_name(folder)}). "
        f"Shut the machine down before you start this run. {how}"
    )


def _machine_available(vm, record, s, observed):
    from . import power

    known, supervisor = power.ready_supervisor(vm)
    if not known or (not observed.verified and supervisor is not None):
        return BEFORE_REFUSED, ["The program that keeps the machine running could not be checked."]
    folder = record.get("life_folder")
    same = isinstance(folder, str) and bool(folder) and _same_folder(folder, s.data_dir.parent)
    if observed.verified and not same:
        return BEFORE_REFUSED, [_used_by_other(vm, folder)]
    if observed.verified and not _record_matches(s, record):
        return BEFORE_REFUSED, [_OTHER_RESOURCES]
    return 0, []


def _record_matches(s, record):
    from vm.stopcount import resources_match

    profile = getattr(s, "machine_profile", None)
    args = [str(profile.cpus), str(profile.memory_mb)] if profile else []
    return resources_match(record, args)


def _waiting_status(vm):
    """A reboot can leave a live supervisor between two guest processes."""
    from . import power

    state, detail = _machine_now(vm)
    if state == "off" and not power.supervisor_absent(vm):
        return "pending", "the machine supervisor may still be running"
    return state, detail


def _waiting_description(state, vm):
    from . import stopfacts

    if state == "pending":
        return "No guest is visible. The machine supervisor may still be running."
    internet = stopfacts.internet(vm, thorough=False)
    return (
        "The model is stopped. Its machine is still running, with its way out to the internet "
        f"{internet.value}: what is open on it stays open, and the next start goes on with it."
    )


def _close_message(state):
    if state == "pending":
        return "If the machine returns, closing this window requests a clean shutdown."
    return (
        "Closing this window shuts the model's machine down cleanly (as Stop the model.cmd "
        "answered Y). To keep it running, leave this window open; it may be minimised."
    )


def after(folder: Path, s: Settings, *, say: Callable[[str], None] = print,
          sleep: Callable[[float], None] = time.sleep, typed: Optional[bool] = None,
          on_close: Callable[[Callable[[], object]], bool] = arm, began: str = "") -> int:
    """Start the model.cmd once the model is not running (its supervisor has returned): what of the
    model's still runs. With the model's machine running (a gentle stop leaves it so): says that
    closing this window shuts it down, and waits until the window is closed (`window_closed`),
    another start takes the life up or the machine (3: `taken_by`, against the counts this
    start began at, `began`), or the machine no longer runs (0). While a stop with the machine is
    under way it says that the machine is being shut down, and waits for it. Without a console
    to type in, says it and returns 5 at once (nobody could close the window)."""
    from . import power

    vm = power.VmPaths.for_life(s)
    if vm is None:
        return 0
    state, detail = _waiting_status(vm)
    if Control(s.control_dir).emergency() and state in ("running", "pending"):
        state, detail = "emergency", "the life's emergency stop is in force"
    if state not in ("running", "pending"):
        say(f"The model's machine: {state} ({detail}).")
        return 0
    taken = taken_by(vm, s, began)
    if taken:
        say(f"The model is stopped. Its machine has been taken up by {taken}; this window leaves "
            f"the machine to it and closes.")
        return AFTER_OTHER_START
    under_way = stopping(vm)
    if under_way is not None:
        say(f"The model is stopped. Its machine is being shut down ({stopping_words(under_way, s)}).")
    else:
        status = _waiting_description(state, vm)
        say(status)
    if not (typed_into() if typed is None else typed):
        if under_way is None:
            say("To shut it down: Stop the model.cmd answered Y (or owner stop --with-machine).")
        return AFTER_NOT_WAITED
    armed = on_close(lambda: window_closed(folder, s, after_stop=True, began=began))

    def closing() -> None:
        if armed:
            say(_close_message(state))
        else:
            say("Closing this window does NOT shut it down here (the window's closing could not be "
                "watched). To shut it down: Stop the model.cmd answered Y.")
    if under_way is not None:
        say("This window waits until the machine no longer runs.")
    else:
        closing()
    while True:
        sleep(LOOK_SECONDS)
        if harness_running(s.lock_path):
            say("The model was started again (another start has taken it up, with its machine); this "
                "window leaves the machine to it and closes.")
            return AFTER_OTHER_START
        if Control(s.control_dir).emergency() or vm.mark.exists():
            say("An emergency stop was made: the model's machine is frozen. Start the model.cmd continues.")
            return 0
        taken = taken_by(vm, s, began)
        if taken:
            say(f"The model's machine has been taken up by {taken}; this window leaves the machine "
                f"to it and closes.")
            return AFTER_OTHER_START
        try:
            runs = bool(power.qemu_pids(vm, strict=True))
        except OSError:
            continue
        if not runs and power.supervisor_absent(vm):
            say("The model's machine no longer runs.")
            return 0
        now = stopping(vm)
        if now is not None and under_way is None:
            say(f"The model's machine is being shut down now ({stopping_words(now, s)}); this window "
                f"waits until it no longer runs.")
        elif now is None and under_way is not None:
            say("The stop with the model's machine has ended, but the machine still runs.")
            closing()
        under_way = now


def _available_cpus():
    """Count the logical processors available to this launcher, respecting affinity."""
    if sys.platform != "win32":
        return os.cpu_count()
    process, system = ctypes.c_size_t(), ctypes.c_size_t()
    if ctypes.windll.kernel32.GetProcessAffinityMask(
        ctypes.c_void_p(-1), ctypes.byref(process), ctypes.byref(system)
    ):
        return (process.value & system.value).bit_count()
    return None


def this_pc():
    """What this PC has, read anew each time: the most that a run's own computer is offered here.
    None: it could not be read."""
    from .health import PcSampler

    cpus, memory = _available_cpus(), PcSampler().installed_ram_mib()
    return {
        "cpus": cpus if type(cpus) is int and cpus > 0 else None,
        "memory_mb": memory if type(memory) is int and memory > 0 else None,
    }


def kept_free(s):
    """What Windows, the other programs and the model want beside the machine. Said, not enforced. An engine that the harness starts, ours or the
    owner's, loads its model after this look. A server that the owner runs has done so before it,
    and its memory is no longer among the free."""
    from . import own_engine

    served = getattr(s, "external_inference", False) and not own_engine.starts(s)
    return SERVED_RESERVE_MIB if served else SYSTEM_RESERVE_MIB


def _host_room(profile, fresh):
    """Why the machine cannot start at all on this PC now. What is only tight: _host_note."""
    from .health import PcSampler

    cpus = _available_cpus()
    if type(cpus) is not int or cpus < profile.cpus:
        if type(cpus) is not int:
            return "The processors of this PC could not be read."
        return (
            f"The computer of this run asks for {profile.cpus} processors, and this PC has {cpus}. "
            "Choose fewer in the settings of the run."
        )

    needed = profile.memory_mb if fresh else 0
    free = PcSampler().available_ram_mib()
    if type(free) not in (float, int) or not math.isfinite(free):
        return "The free memory of this PC could not be read."
    if free < needed:
        return f"Not enough memory is free on this PC. This start needs {_gb(needed)} free."
    return ""


def _host_note(s):
    """What the owner is told before a machine starts that leaves little for all else."""
    if (profile := getattr(s, "machine_profile", None)) is None:
        return ""
    from .health import PcSampler

    free = PcSampler().available_ram_mib()
    if type(free) not in (float, int) or not math.isfinite(free):
        return ""
    if (left := free - profile.memory_mb) >= kept_free(s):
        return ""
    return (
        f"Once the computer of this run has its memory, {max(0, left) / 1024:.1f} GB stay free for "
        "Windows, your other programs and the model. The PC may become slow."
    )


def _effective_resources(vm, profile):
    """QMP reports base and hot-plugged RAM in bytes. These guests have fixed RAM."""
    from . import power
    from .health import MIB

    try:
        cpus, memory = power.qmp(vm.sockets[0], "query-cpus-fast", "query-memory-size-summary")
        if not isinstance(cpus, list) or len(cpus) != profile.cpus or not isinstance(memory, dict):
            return False
        indices = [cpu.get("cpu-index") for cpu in cpus if isinstance(cpu, dict)]
        plugged = memory.get("plugged-memory", 0)
        return (
            all(type(index) is int for index in indices)
            and set(indices) == set(range(profile.cpus))
            and type(memory.get("base-memory")) is int
            and memory["base-memory"] == profile.memory_mb * MIB
            and type(plugged) is int
            and plugged == 0
        )
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def _resource_problem(s, vm, *, running=None):
    """Read only under the start lock, outside the emergency power lock."""
    from . import power

    profile = getattr(s, "machine_profile", None)
    if profile is None:
        return ""
    seen = power._machine_processes(vm)
    if not seen.complete or (running is not None and bool(seen.verified) != running):
        return "It could not be confirmed whether the machine is running or stopped."
    record = last_start(vm)
    refused, lines = _machine_available(vm, record or {}, s, seen)
    if refused:
        return " ".join(lines)
    problem = _host_room(profile, seen.absent)
    if problem or seen.absent:
        return problem
    return _guest_problem(vm, profile, seen.verified.copy(), record)


def _guest_problem(vm, profile, identity, record):
    from . import power

    known, supervisor = power.ready_supervisor(vm)
    if not known or not supervisor or len(identity) != 1 or stopping(vm) is not None:
        return "The running machine could not be checked."
    if not _effective_resources(vm, profile):
        return _OTHER_RESOURCES
    current = power._machine_processes(vm)
    if (
        not current.complete
        or current.verified != identity
        or power.ready_supervisor(vm) != (True, supervisor)
        or stopping(vm) is not None
        or last_start(vm) != record
    ):
        return "The machine changed while it was being checked."
    return ""


def _own_disk(s, vm):
    """This run's disk into the machine that is off. Why not, or nothing."""
    from . import run_disks

    try:
        run_disks.bring_in(vm, s.data_dir.parent, starting=True)
    except run_disks.DiskError as error:
        return str(error)
    return ""


def _internet(s, vm, say):
    """The machine's switch follows this run's choice before anything of the machine starts."""
    from . import internet_switch

    try:
        said = internet_switch.carry(vm.root, s.data_dir.parent)
    except internet_switch.SwitchError as error:
        say(str(error))
        return False
    if said:
        say(said)
    return True


def _machine_start(s, vm, began, say):
    """The existing machine script and rollback, inside the same lock as authorization."""
    from . import power

    if life_settings(s.data_dir.parent, for_start=True) != s:
        raise LifeError("The settings of this run changed during the start.")
    observed = power._machine_processes(vm)
    if not observed.complete or power.stop_marks(s, vm) != (None, None):
        say("An emergency stop is in force, or the machine could not be checked.")
        return False
    if observed.verified:
        return _prepare_reuse(s, vm, began, say)
    problem = _resource_problem(s, vm, running=False)
    if not problem and not power.supervisor_absent(vm):
        problem = "Part of the machine may still be running from an earlier start."
    if problem := problem or _own_disk(s, vm):
        say(problem)
        return False
    if note := _host_note(s):
        say(note)
    if not _internet(s, vm, say):
        return False
    window = os.urandom(16).hex()
    ok, why = power.authorize_locked(s, vm, began, window)
    if not ok:
        say(why)
        return False
    os.environ[WINDOW_ID] = window
    if power.stopped_since(s, vm, began) or power.stop_marks(s, vm) != (None, None):
        say("A stop was made during startup.")
        return False
    return _start_fresh(s, vm, began, say)


def _prepare_reuse(s, vm, began, say):
    """Leave the old window in control until its replacement reaches the supervisor."""
    from . import power, run_disks

    refused, lines = before_lines(s, vm)
    if refused:
        say(" ".join(lines))
        return False
    if problem := run_disks.not_mine(vm.root, s.data_dir.parent):
        say(problem)
        return False
    if problem := _resource_problem(s, vm, running=True):
        say(problem)
        return False
    record = last_start(vm)
    if (
        not record
        or not _same_folder(record.get("life_folder"), s.data_dir.parent)
        or power.stopped_since(s, vm, began)
        or power.stop_marks(s, vm) != (None, None)
    ):
        say("The last start of the machine could not be checked.")
        return False
    if not _internet(s, vm, say):
        return False
    (vm.run / "shown-timezone.txt").write_text(s.shown_timezone, encoding="ascii")
    for line in found_lines(s):
        say(line)
    say("Reusing the machine leaves its tunnel account unchanged, even if this life names another.")

    os.environ[WINDOW_ID] = record.get("window", "") + ":" + os.urandom(16).hex()
    return True


def _launch_machine(s, vm, began, command, say):
    """vm\\start.ps1 and its exit code. None: it failed, that was said, and it was cleared away.
    A machine with one disk for all its runs is started and left as before."""
    from . import power, run_disks

    if not run_disks.separate(vm.root):
        return subprocess.call(command, cwd=PROJECT)
    from . import start_watch

    def clear(responds):
        count, window = power.machine_generation(vm), os.environ.get(WINDOW_ID)
        if not owns_machine(s, vm, began, window, count):
            return False
        this_start = stop_arguments(s, began, window, count)
        if not responds:
            this_start += ("-WaitSeconds", "5")
        ok, out = power.shut_down_machine(vm, for_start=this_start)
        say(out)
        return ok

    return start_watch.run(
        command,
        vm,
        say,
        stopped=lambda: power.stopped_since(s, vm, began),
        clear=clear,
    )


def _start_fresh(s, vm, began, say):
    from . import power

    say("Starting the model's machine...")
    command = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(vm.scripts / "start.ps1"),
        "-Internet",
        "-ShownTimezone",
        s.shown_timezone,
        "-TunnelUser",
        s.vm_harness_user or "user",
        "-RefuseDuringEmergencyStop",
        "-Authorized",
    ]
    if profile := s.machine_profile:
        command.extend(
            ["-ProfileCpus", str(profile.cpus), "-ProfileMemoryMB", str(profile.memory_mb)]
        )
    code = _launch_machine(s, vm, began, command, say)
    if code is None:
        return False
    if code:
        unconfirmed = "Machine startup was not confirmed. The machine may still be running."
        say(_NOTHING_STARTED.get(code, unconfirmed))
        return False
    problem = ""
    if s.machine_profile is not None and not power.stopped_since(s, vm, began):
        problem = _resource_problem(s, vm, running=True)
    if power.stopped_since(s, vm, began):
        say("A stop was made during startup. Checking shutdown of this start's machine.")
        count = power.machine_generation(vm)
        window = os.environ.get(WINDOW_ID)
        if not owns_machine(s, vm, began, window, count):
            say("The original start could not be verified. The machine was left alone.")
            return False
        ok, out = power.shut_down_machine(vm, for_start=stop_arguments(s, began, window, count))
        say(out)
        if not ok:
            say("Machine shutdown was not confirmed.")
        return False
    if problem:
        say(problem)
        say("The start was refused. The machine may still be running.")
        return False
    return True


def _prepare(folder, began, machine_folder, say):
    """Use validated settings, never a partial text result from a settings helper."""
    from . import power, startguard

    s = life_settings(folder, for_start=True)
    check_guard_window(s.guard_window_words)
    vm = power.VmPaths.for_life(s)
    allowed = ("none", "vm") if sys.platform == "win32" else ("none", "vm", "sandbox")
    if s.world not in allowed or (s.world == "vm") != (vm is not None):
        say("The settings of this run could not be checked.")
        return False
    if vm and (
        not vm.scripts
        or power.place_doubt(vm)
        or not machine_folder
        or not _same_folder(machine_folder, vm.root)
    ):
        say("The machine of this run is not the one this start was made for.")
        return False
    if not folder.is_absolute() or power.stopped_since(s, vm, began):
        say("The run's folder could not be checked, or a stop was made meanwhile.")
        return False
    if refused := startguard.start_refused(folder):
        say(refused)
        return False
    latest = life_settings(folder, for_start=True)
    if latest != s:
        say("The settings of this run changed during the start.")
        return False
    return _activate(latest, vm, began, say)


def _refused_machine_status(vm, say):
    """Report process evidence after a failed start without touching the machine."""
    from . import power

    if vm is None:
        return
    if vm.mark.exists():
        detail = "an emergency stop mark is present. The machine's state is unconfirmed"
    elif not (seen := power._machine_processes(vm)).complete:
        detail = "unknown. The machine may still be running"
    elif seen.verified:
        detail = "QEMU is still running"
    elif not power.supervisor_absent(vm):
        detail = "no guest is visible. The machine supervisor may still be running"
    else:
        detail = "no guest or machine supervisor was found"
    say(f"Machine status after this start attempt: {detail}.")


def _activate(s, vm, began, say):
    from . import power

    folder = s.data_dir.parent
    with power.start_transition(vm, s) as held:
        if not held:
            say(power.BUSY_WINDOW)
            return False
        if vm and harness_running(s.lock_path):
            say("This run is already in use by another start.")
            return False
        if not power.resume_locked(s, vm, began, say):
            _refused_machine_status(vm, say)
            return False
        check = [sys.executable, "-m", "harness.supervise", "--life", str(folder), "--check-ended"]
        if subprocess.call(check, cwd=PROJECT):
            _refused_machine_status(vm, say)
            return False
        if vm is None or _machine_start(s, vm, began, say):
            return True
        _refused_machine_status(vm, say)
        return False


def _say(text):
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _run_window(args, say):
    try:
        if not _prepare(Path(args.life), args.began_generation, args.machine_folder_read, say):
            return BEFORE_REFUSED
    except Exception as error:
        say(f"Startup could not be confirmed ({error}). The machine may still be running.")
        return BEFORE_REFUSED
    say(f'Starting the model (the life in "{args.life}").')
    if typed_into():
        say('Leave this window open. Ctrl+C here, or "Stop the model.cmd", stops the model gently.')
    if sys.platform == "win32":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGBREAK, signal.SIG_IGN)
    return run(args.life, args.began_generation, say=say)


def add_start_arguments(parser):
    """The original stop counts and window carried through supervisor and child startup."""
    parser.add_argument("--began-generation", default="", help=argparse.SUPPRESS)
    parser.add_argument("--window-id", help=argparse.SUPPRESS)


def stop_arguments(s, began, window, count):
    """The guard checked again inside each conditional machine shutdown."""
    return (
        "-ForStart",
        began,
        "-ForLife",
        str(s.data_dir.parent),
        "-ForWindow",
        window,
        "-MachineCount",
        count,
    )


def owns_machine(s, vm, began, window, count):
    """The machine and life must still identify this window."""
    from vm.stopcount import window_status

    return window_status(vm.run, began, str(s.data_dir.parent), window, count) == 0


def _reuse_id(s, vm, began, proposal):
    """Compare both window IDs under the same locks used to publish a start."""
    from vm.stopcount import valid_window

    prior, _, candidate = proposal.partition(":")
    record = last_start(vm)
    if (
        not valid_window(candidate)
        or candidate == prior
        or not record
        or prior != record.get("window", "")
        or not _same_folder(record.get("life_folder"), s.data_dir.parent)
    ):
        raise LifeError(
            "Another start took the machine meanwhile, or the last start could not be checked."
        )
    counts = f"{record['life']}+{record['machine']}"
    if prior and not owns_machine(s, vm, counts, prior, began.partition("+")[2]):
        raise LifeError("The window of the last start could not be checked.")
    return candidate


def _claim(s, vm, began, expected):
    """A direct command claims the existing machine without starting or resuming it."""
    from . import power, run_disks

    if power.stopped_since(s, vm, began) or power.stop_marks(s, vm) != (None, None):
        raise LifeError("A stop was made, or it could not be checked whether one was.")
    if harness_running(s.lock_path):
        raise LifeError("This run is already in use by another start.")
    if problem := run_disks.not_mine(vm.root, s.data_dir.parent):
        raise LifeError(problem)
    if problem := _resource_problem(s, vm, running=True):
        raise LifeError(problem)
    current = life_settings(s.data_dir.parent, for_start=True)
    if (
        current.world != s.world
        or current.vm_qmp_address != s.vm_qmp_address
        or current.machine_profile != s.machine_profile
        or not _record_matches(s, last_start(vm) or {})
    ):
        raise LifeError("The processors, memory or machine of this run changed during the start.")
    if current.machine_profile and (
        power.stopped_since(s, vm, began) or power.stop_marks(s, vm) != (None, None)
    ):
        raise LifeError("A stop was made during the start.")
    if expected is None or ":" in expected:
        expected = os.urandom(16).hex() if expected is None else _reuse_id(s, vm, began, expected)
        ok, why = power.authorize_locked(s, vm, began, expected)
        if not ok:
            raise LifeError(why)
    if not power.ready_supervisor(vm)[0]:
        raise LifeError("The program that keeps the machine running could not be checked.")
    if not owns_machine(s, vm, began, expected, began.partition("+")[2]):
        raise LifeError("This window no longer has the machine.")
    return expected


def _supervisor_matches(s, expected):
    from . import power

    record = power.read_record(s.data_dir / power.SUPERVISOR_RECORD)
    return (
        power.identified(record)
        and record.get("window") == expected
        and power.is_ours(record["pid"], record["created"], power.PYTHON_PROGRAMS)
    )


def _memory_claim(s, began, child_lock, stack):
    """A replacement without a machine also retires the previous VM window."""
    from .control import file_lock
    from .power import BUSY_WINDOW, life_part

    receipt = s.control_dir / "window-id"

    try:
        receipt.stat()
    except FileNotFoundError:
        if child_lock:
            stack.enter_context(child_lock)
        return
    with (
        file_lock(s.control_dir / "supervising.lock", 0) as ready,
        file_lock(s.control_dir / "window.lock", 0) as free,
    ):
        if not ready or not free:
            raise LifeError(BUSY_WINDOW)
        if child_lock:
            stack.enter_context(child_lock)
        if Control(s.control_dir).generation() != life_part(began):
            raise LifeError(
                "A stop was made meanwhile, or it could not be checked whether one was."
            )
        if not child_lock and harness_running(s.lock_path):
            raise LifeError("This run is already in use by another start.")
        pending = receipt.with_suffix(".tmp")
        pending.write_text("no-machine", encoding="ascii")
        os.replace(pending, receipt)


@contextlib.contextmanager
def claim(s, began, expected=None, *, child_lock=None):
    """The supervisor or a direct run owns the machine until it ends."""
    from . import power

    with contextlib.ExitStack() as stack:
        if s.world != "vm":
            if expected is not None:
                raise LifeError("The settings of this run changed during the start.")
            _memory_claim(s, began, child_lock, stack)
            yield None
            return
        vm = power.VmPaths.for_life(s)
        nested = child_lock is not None and expected is not None
        if not nested:
            lock = power.machine_transition(vm, life=s, lock_file="supervising.lock")
            if not stack.enter_context(lock):
                raise LifeError(power.BUSY_WINDOW)
        with power.machine_transition(vm, life=s) as held:
            if not held:
                raise LifeError(power.BUSY_WINDOW)
            if nested and not _supervisor_matches(s, expected):
                raise LifeError("The program that keeps the run going could not be checked.")
            window = _claim(s, vm, began, expected)
            if child_lock:
                stack.enter_context(child_lock)
        yield window


def _stopped_or_changed(s, began: str) -> bool:
    """For a run without a machine, right before its supervisor."""
    from .power import stopped_since

    return stopped_since(s, None, began)


def run(life: str, began: str, *, say: Callable[[str], None] = print,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        call: Callable[..., int] = subprocess.call,
        on_close: Callable[[Callable[[], object]], bool] = arm,
        typed: Optional[bool] = None, sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic) -> int:
    """Start the model.cmd's model step: the supervisor (`python -m harness.supervise --life <life>
    --began-generation <began>`, the same command as before, in this console, so Ctrl+C reaches it
    and its harness as before), then, in this same process, `power running` and `after`. While the
    supervisor runs, its own handler deals with the window's closing; from its end on, this
    process's (armed before the supervisor starts): no step of cmd's comes in between (after a
    Ctrl+C cmd asks "Terminate batch job (Y/N)?" at its next step, and nothing was armed while it
    asked). Ctrl+C and Ctrl+Break do not end this process."""
    try:
        s = life_settings(Path(life))
        folder = Path(life).resolve()
    except Exception as error:
        say(f"The life settings could not be read ({error}).")
        return BEFORE_REFUSED
    proc: list = []
    ended: list = []

    def closed() -> object:






        if not proc or not ended:
            return None
        code = proc[0].poll()
        if (
            code is not None
            and code & 0xFFFFFFFF == CLOSED_EXIT
            and clock() - ended[0] < CLOSE_ENDS_SECONDS
        ):
            from . import power

            if not _current_window(s, power.VmPaths.for_life(s), began):
                return None
        return window_closed(folder, s, after_stop=True, began=began)

    command = [sys.executable, "-m", "harness.supervise", "--life", life]
    if s.world == "vm":
        proposal = os.environ.get(WINDOW_ID, "")
        command.extend(["--window-id", proposal])
        os.environ[WINDOW_ID] = proposal.rpartition(":")[2]
    elif _stopped_or_changed(s, began):
        say("A stop was made, or the settings of this run changed, during the start.")
        return BEFORE_REFUSED
    armed = s.world == "vm" and on_close(closed)
    proc.append(popen([*command, "--began-generation", began], cwd=PROJECT))
    proc[0].wait()
    ended.append(clock())
    say("")

    if call([sys.executable, "-m", "harness.power", "--life", life, "running"], cwd=PROJECT) != 0:
        return RUN_STILL_RUNS
    return after(folder, s, say=say, sleep=sleep, typed=typed, began=began,
                 on_close=lambda action: armed)


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m harness.startwindow",
                                description="The model's window on the PC: what a start finds and what "
                                            "closing the window does.")
    p.add_argument("--life", required=True, help="the life's folder (its full path)")
    p.add_argument("action", choices=["before", "found", "run", "after"])
    p.add_argument("--began-generation", default="",
                   help="the stop counts this start began at (harness.power generation)")
    p.add_argument("--machine-folder-read", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.action == "run":
        try:
            return _run_window(args, _say)
        except OSError as e:
            print(f"The model's supervisor could not be started ({e}).", flush=True)
            return 1
    try:
        s = life_settings(Path(args.life))
    except LifeError as e:
        print(e, file=sys.stderr)
        return 1
    folder = Path(args.life).resolve()
    if args.action == "before":
        try:
            code, lines = before_lines(s)
        except Exception as e:
            code, lines = BEFORE_REFUSED, [f"Whether a stop of the model's machine is under way could "
                                           f"not be looked at ({type(e).__name__}: {e}), so the model "
                                           f"was not started."]
        for line in lines:
            print(line, flush=True)
        return code
    if args.action == "found":
        try:
            lines = found_lines(s)
        except Exception:
            return 1
        for line in lines:
            print(line, flush=True)
        return 0
    if sys.platform == "win32":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    return after(folder, s, say=_say, began=args.began_generation, on_close=lambda _action: False)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
