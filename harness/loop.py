"""The wake loop. No task is ever given: the only input is what happened
(time passing, mail, alarms, the results of what it did).

Each call of `step` does the one next thing and records it, so the loop can be
killed at any point and carry on from the record."""
from __future__ import annotations

import _thread
import contextlib
import json
import os
import signal
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Protocol

from . import archive as A
from . import (
    background,
    checkpoint_load,
    clear_stop,
    context_takeup,
    machine_start,
    mailbox,
    model_takeup,
)
from . import naming, save_hold, wake
from .file_carrier import Carrier, clear_unnamed
from .indexer import OUTSIDE_CALLS, STATE_FILE as INDEXING_FILE, Indexer
from .archive import Archive
from .config import Settings
from .control import (
    GENTLE_STOP_SECONDS,
    AlertSnapshot,
    clear_alerts,
    Control,
    held_retry,
    host_log,
    write_alert,
)
from .journal import Journal
from .life_folder import report_end
from .live import LIVE_FILE, Live
from .health import Health, PcSampler
from .pressure import Pressure
from .mirror import Mirror
from .model import ModelClient, ModelFatal, ModelUnavailable, NeedsOwner
from .model_state import ModelState
from .notes import UNREADABLE_NOTES, VIA_OUTSIDE, NotesFile
from .search import Searcher
from .store import Store
from .tools import ToolBox, ToolResult
from .usage import UsageLog
from .world.files import FilesUnavailable, FilesUnreadable

from .actions import CUT_CALLS_KEY, ENDED_UNSEEN, INTERRUPTED, Actions
from .world import runs as machine_runs
from .world.runs import START_ACT_SECONDS, STOP_ACT_SECONDS
from .cloud_hold import CloudHold
from .outages import CANNOT_RUN, OUTAGE, Outages
from .replies import Replies
from .stops import EndedByHim, HarnessStopped, StopRequested
from .turnover import ENDING_CALLS, RECAP_NO_TEXT, RECAP_WITH_ACTIONS, Turnover
from .waiting import (
    MACHINE_REPLACED_KEY,
    MACHINE_STARTED_AGAIN,
    PC_HELD,
    PC_HOLD_KEY,
    Waiting,
    pc_note,
)
from .post import Posting
from .state_keeping import StateKeeping
from . import stop_records as SR


__all__ = ["Harness", "ModelServer", "HarnessStopped", "StopRequested", "EndedByHim",
           "INTERRUPTED",
           "OUTAGE", "PC_HELD", "SELF_STOP", "STOPPED_AT_ONCE", "STOPPED_BY_HAND",
           "UNCLEAN_RESTART", "STEP_WORDS"]

NOTES_OUTSIDE = "{path} was changed outside {add} and {replace}"
NOTES_UNREADABLE_KEY = "notes_unreadable"



PC_WATCH_SECONDS = 0.25
REPLY_GRACE_SECONDS = 5.0

EMERGENCY_REPLY_GRACE_SECONDS = 0.5
EMERGENCY_WHY = "an emergency stop is in force"
SELF_STOP = ("the harness stopped itself at {stopped} because {fact}, and was started again "
             "at {started}")


STOPPED = "you were stopped"



STOPPED_BY_HAND = "the harness was stopped"
STOPPED_AT_ONCE = naming.STOPPED_AT_ONCE
STARTED_AGAIN = ("the harness was started again from outside after "
                 "terminate_execution_permanently was called")

OLD_STOP_RECORDS = ("the harness was stopped by hand",
                    "the harness was stopped at once by hand; what was under way was cut off")
UNCLEAN_RESTART = SR.UNCLEAN_RESTART




BEAT_FILE = "beat.txt"


OWED_RECORD_KEY = "continued_owed"
BEAT_SECONDS = 0.25




FINAL_ROUND_SECONDS = 20.0
FIRST_ROUND_SECONDS = 30.0
ROUND_WAIT_SLICE = 0.1


def is_at_once_record(text: str) -> bool:
    """Whether an archive record is one of a stop at once (any wording: naming.AT_ONCE,
    STOPPED_AT_ONCE, OLD_STOP_RECORDS[1])."""
    return isinstance(text, str) and text.startswith(naming.AT_ONCE_BEGINS)

STEP_WORDS = {
    "opened": "a new context began", "model": "the model replied",
    "tools": "the model's actions were carried out", "wake": "the model was shown the time",
    "closed": "the context ended", "recap_retry": "the model's journal entry was not usable; asked again",
    "full": "the context filled up; the model's journal entry was asked for",
    "held": "waited for the PC, or a reply was cut off",
    "stored": "waited for room on the disk of the archive",
    "unreachable": "the model's machine could not be reached", "unavailable": "the model server did not answer",
}


class ModelServer(Protocol):
    """The model's server process, when the harness is the one that runs it.
    `start` raises `server.ServerFailed` when the server cannot be started.
    `stop(at_once=True)` ends it by force at once (a server judged hung)."""
    def start(self) -> None: ...
    def stop(self, at_once: bool = False) -> None: ...
    def running(self) -> bool: ...


STORAGE_NOTE_SECONDS = 5.0
IMMEDIATE_RESTART_SECONDS = 60


def _known_time(s: Settings, now: float, *previous: float | None) -> float | None:
    """A reversed clock cannot give a duration. Preserve earlier wording."""
    if naming.second(s) and any(ts is not None and ts > now for ts in previous):
        return None
    return now


def _restart_notice(ended_ts: float | None, now: float | None) -> str:
    """A damaged marker can establish the end without establishing its time."""
    gap = "" if ended_ts is None or now is None else f", {wake.fmt_span(now - ended_ts)}"
    return f"this was started again from outside{gap} after you ended it"


def _stop_text(began: float, now: float | None, reasons: bool = False) -> str:
    """An observed clock reversal leaves the duration unknown."""
    return STOPPED if now is None else pc_note(wake.fmt_span(now - began), reasons)


def _disk_held(harness) -> bool:
    """Whether the archive's disk is so full that the model's actions are held (pressure.py). Never
    raises (not known: not held, as `_storage_hold` takes it)."""
    try:
        pressure = getattr(harness, "pressure", None)
        return pressure is not None and pressure.actions_held()
    except Exception:
        return False


class Harness(Turnover, Replies, CloudHold, Outages, Actions, Waiting, StateKeeping, Posting):
    """One life's loop. Its parts are in turnover, replies, outages, actions,
    waiting and state_keeping; what is here runs the steps and holds what they share."""

    carrier: Optional[Carrier] = None

    connect: Optional[Callable[[Settings], tuple]] = None
    takes_over = None

    def __init__(self, settings: Settings, store: Store, archive: Archive, searcher: Searcher,
                 notes: NotesFile, journal: Journal, usage: UsageLog, model: ModelClient,
                 toolbox: ToolBox, description: str,
                 sleeper: Callable[[float], None] = time.sleep,
                 server: Optional[ModelServer] = None,
                 stopping: Optional[threading.Event] = None,
                 progress: Optional[Callable[[str], None]] = None,
                 health: Optional[Health] = None,
                 switched: Optional[threading.Event] = None):
        self.s = settings
        self.store = store
        self.db = store.db
        self.archive = archive
        self.searcher = searcher
        self.notes = notes
        self.journal = journal
        self.usage = usage
        self.model = model
        self.toolbox, self.background = toolbox, background.Background(self)
        self.description = description
        self.sleeper = sleeper
        self.server = server


        self.stopping = stopping or threading.Event()



        self.switched = switched or threading.Event()
        self._pc_was_on = False
        self._mail_names: set[str] = set()
        self.report = progress or (lambda text: None)
        self.clock = store.clock
        self.control = Control(settings.control_dir)
        self.mirror = Mirror(store, settings.mirror_dir, self._no_new_reply)

        self.health = health or Health(settings, store, server)

        self.pressure = Pressure(settings.data_dir, getattr(self.health, "sampler", None)
                                 or PcSampler(), log=self._log) if settings.resource_watch else None
        self._model_checked = False
        self._stamp: Optional[tuple[str, int]] = None
        self._reply_watcher = None

        self.live = Live(settings.data_dir / LIVE_FILE, self.clock, context=self._live_context,
                         log=self._log)
        self._pc_watch: Optional[threading.Thread] = None
        self._pc_watch_done = threading.Event()
        self._interrupted = False


        self._stop_seen: Optional[float] = None
        self._cut_now = False
        self._emergency_now = False
        self._interrupt_at: Optional[float] = None
        self._steps_lock = threading.Lock()
        self._in_steps = False
        self._held_signal: Optional[tuple] = None




        self.model_state = ModelState(settings, self._log,
                                      tools=lambda: self.toolbox.definitions())
        self._keeper: Optional[threading.Thread] = None
        self._keeper_lock = threading.Lock()
        self._server_busy = 0
        self._server_busy_lock = threading.Lock()
        self._busy_server_ended = False
        self._shutting_down = False
        self._after_start: Optional[dict] = None

        index_state = settings.data_dir / INDEXING_FILE
        self.indexer = (
            Indexer(searcher, settings.db_path, self._log, state_path=index_state)
            if settings.embed_background
            else None
        )


        self.watches = None
        self.watch_checks = None


        self.cut_runs = None
        self.cut_shell = None


        self._doing = None
        self._beat: Optional[threading.Thread] = None
        self._round_owed = False
        self._final_given_up = False
        self._at_once_seen = False
        self._reply_cut_at_once = False

    @contextlib.contextmanager
    def _under_way(self, what):
        """While the block runs, `what` is what is under way. A stop at once (the interrupt)
        leaves it as it is, for run() to record; any other end puts back what was before."""
        before = self._doing
        self._doing = what
        try:
            yield
        except KeyboardInterrupt:
            raise
        except BaseException:
            self._doing = before
            raise
        self._doing = before

    def _at_once_record(self) -> str:
        if not self.s.stop_record_what:
            return naming.AT_ONCE[None] if self.s.stop_record_kind else STOPPED_AT_ONCE
        if self.s.stop_record_kind:
            if self._reply_cut_at_once:
                return naming.AT_ONCE["reply"]
            if self._doing == "reply":

                return naming.AT_ONCE[None]
        return naming.at_once_record(self._doing)

    def _asked_stop_record(self) -> str:
        """The archive's record of a stop asked for whose steps ended by themselves (no
        interrupt): a gentle stop's, unless a stop at once had come (`_cut_now`) and the
        record says which kind (Settings.stop_record_kind): then a stop at once's, with "the
        reply under way" when it cut a reply (`_reply_cut_at_once`)."""
        if not (self.s.stop_record_kind and self._cut_now):
            return STOPPED_BY_HAND
        return self._at_once_record()



    def _start_beat(self) -> None:
        """Start the beat's thread (once the model's start is done). It never holds anything up."""
        if not self.s.stop_length_exact or self._beat is not None:
            return
        self._beat = threading.Thread(target=self._beating, name="beat", daemon=True)
        self._beat.start()

    def _beat_ended(self) -> bool:
        return self._cut_now or self._shutting_down

    def _beating(self) -> None:
        """Write the time into BEAT_FILE now and every BEAT_SECONDS (in place, one handle,
        fixed width), until a stop at once is seen or the shutdown begins. A blocked main
        thread can still have a fresh beat. A failed write is tried at the next beat."""
        try:
            fd = os.open(self.s.data_dir / BEAT_FILE, os.O_RDWR | os.O_CREAT
                         | getattr(os, "O_BINARY", 0), 0o644)
        except OSError as e:
            self._log(f"the beat file could not be opened ({e}); stops are counted from the "
                      f"heartbeat")
            return
        try:
            while not self._beat_ended():
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, f"{self.clock():20.3f}".encode("ascii"))
                except OSError:
                    pass
                time.sleep(BEAT_SECONDS)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def _read_beat(self) -> Optional[float]:
        try:
            return float((self.s.data_dir / BEAT_FILE).read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None



    def run(self, max_steps: Optional[int] = None) -> None:
        """Run until `max_steps`, until stopping is asked for, or until the
        harness stops itself (then HarnessStopped is raised, after the shutdown).
        An error nobody planned for is raised as it is, and the life is left
        marked as stopped uncleanly, so its next start says so."""
        clean = True
        self._in_steps = True
        try:


            self.watch_pc_switch()
            self.start()
            self._start_beat()
            if self.watch_checks is not None:
                self.watch_checks.start()
            self._post_service_start()
            if self.carrier is not None:
                clear_unnamed(self.s, self.db)
                self.carrier.start()
            if self.indexer is not None:

                self.indexer.disk_held = self.pressure.index_disk_held if self.pressure else None
                self.indexer.start()
            steps = 0
            while (max_steps is None or steps < max_steps) and not self.stopping.is_set():
                done = self.step()
                self.report(STEP_WORDS.get(done, done))
                steps += 1
            if self.stopping.is_set() and not self.store.failed:
                self._system_item(self._asked_stop_record())
        except StopRequested:
            if not self.store.failed:
                self._system_item(self._asked_stop_record())
        except KeyboardInterrupt:
            self._at_once_seen = True


            if not self.store.failed:
                self._settle_open_transaction()
                self._system_item(self._at_once_record())
            raise
        except (HarnessStopped, EndedByHim):
            raise
        except Exception:
            clean = False
            raise
        finally:
            self._end_steps()
            self.shutdown(clean=clean)

    def _end_steps(self) -> None:
        """From here the main thread is never interrupted (`_interrupt_if_due`), and a
        Ctrl+C (or an interrupt already on its way, delivered late) is held until the
        shutdown has written its records (`_hold_interrupts`)."""
        try:
            with self._steps_lock:
                self._in_steps = False
                self._hold_interrupts()
        except KeyboardInterrupt:
            self._in_steps = False
            self._hold_interrupts()

    def _hold_interrupts(self) -> None:
        """While the shutdown runs, Ctrl+C (SIGINT, also what `_thread.interrupt_main`
        delivers) is held, not raised: a KeyboardInterrupt in the middle of the shutdown
        would leave the life marked as running though the harness has stopped. One held
        is raised once the shutdown is done (`_release_interrupts`). Only in the main
        thread, where Python runs signal handlers; elsewhere there is nothing to hold."""
        if self._held_signal is not None or \
                threading.current_thread() is not threading.main_thread():
            return
        held: list = []

        def hold(signum: int, frame: object) -> None:
            held.append(signum)
            self._cut_now = True
        try:
            self._held_signal = (signal.signal(signal.SIGINT, hold), held)
        except (ValueError, OSError, TypeError):
            self._held_signal = None

    def _release_interrupts(self) -> None:
        """The shutdown is done: Ctrl+C is taken as before; one held meanwhile is raised."""
        if self._held_signal is None:
            return
        previous, held = self._held_signal
        self._held_signal = None
        try:
            signal.signal(signal.SIGINT, previous)
        except (ValueError, OSError, TypeError):
            pass
        if held:
            raise KeyboardInterrupt

    def _settle_open_transaction(self) -> None:
        """A transaction that a stop at once left open, rolled back. The interrupt from
        the switches' watcher (`_thread.interrupt_main`) is delivered at the first check
        after a call returns; one such check comes right after `BEGIN IMMEDIATE` in
        Store.tx, before the block that rolls back is entered. That transaction then stays
        open: nothing written after it (the record of the stop, the life marked as stopped)
        is ever committed, and when the process ends SQLite throws it away, leaving the
        life marked as running. The same holds for an interrupt in contextlib's own
        __enter__, after the block's generator has yielded (the block's flag is then still
        set). What it held was never finished, so it is rolled back, as that block would
        have done, and the flag reset (Store.settle). Only outside every block of Store.tx
        (here: the end of run and the shutdown), where no transaction may be open."""
        try:
            if self.store.settle():
                self._log("a transaction left open by the stop at once was rolled back")
        except sqlite3.Error as e:
            self._log(f"a transaction left open could not be rolled back: {e}")

    def request_stop(self) -> None:
        """Ask the loop to stop gently: a reply being written, or a tool call running,
        finishes first (for at most GENTLE_STOP_SECONDS); a wait ends at once.
        Safe to call from a signal handler."""
        if self._stop_seen is None:
            self._stop_seen = time.monotonic()
        self.stopping.set()

    def start(self) -> None:
        """Called once when the harness process starts: notes the gap since it
        last ran, starts the model server (unless the owner is using the PC) and
        checks the model."""
        with self._under_way("starting"):
            self._start()

    def _last_run(self, now: float) -> Optional[float]:
        """A committed PC interruption can be later than the preceding step's
        heartbeat. Count a later process beat only with Settings.stop_length_exact."""
        last = self.store.get("heartbeat")
        pending = self.store.get("pc_stop_began")
        if pending is not None and pending <= now and (last is None or pending > last):
            last = pending
        if self.s.stop_length_exact:
            beat = self._read_beat()
            if beat is not None and beat <= now and (last is None or beat > last):
                last = beat
        return last

    def _held_note(self, now: float | None) -> bool:
        """The last run ended while the PC switch held the model (Settings.stop_length_exact): the
        hold's line is made one line for the whole stretch, from the hold's start to now, and
        no other line is added for how that run ended. Whether it was. Call inside a
        transaction."""
        held = self.store.get(PC_HOLD_KEY) if self.s.stop_length_exact else None
        if not isinstance(held, dict) or not isinstance(held.get("began"), (int, float)):
            return False
        line = _stop_text(held["began"], now, self.s.stop_reasons)
        notices = self.store.get("notices", [])
        slot = held.get("slot")
        if isinstance(slot, int) and 0 <= slot < len(notices):
            notices[slot] = line
        else:
            notices.append(line)
        self.store.set("notices", notices)
        self.store.set(PC_HOLD_KEY, None)
        return True

    def _prior_outages(self, last: float | None, began: float | None) -> None:
        """Split outstanding outages in the restart transaction. A reply interrupted
        by the PC switch can leave its start pending before the hold is recorded.
        Only its part before the restart gap needs a separate notice."""
        if self.store.get("pc_held"):
            self.store.set("pc_held", False)
        self._close_unreachable(last, "the harness's last run ended")
        pending = self.store.get("pc_stop_began")
        if pending is not None:
            self.store.set("pc_stop_began", None)
            if began is not None and pending < began:
                if not self.s.quiet_pc_hold:
                    self._notice(pc_note(wake.fmt_span(began - pending), self.s.stop_reasons))
                began = pending
        self._pause_outage(began)
        self._write_owed_record()

    def _start(self) -> None:
        self.live.state("starting")
        stopped = self.store.get("stopped")
        if stopped:
            raise HarnessStopped(stopped)
        now = self.clock()
        last = self._last_run(now)
        self_stop = self.store.get("self_stop")
        ended = self.store.get("ended_by_him")
        if ended:

            report_end(self.s, self.store)
            raise EndedByHim(wake.fmt_ts(ended["ts"], self.s.shown_timezone))
        again = self.store.get("started_again")


        went_back = self.s.data_dir / Path(checkpoint_load.WENT_BACK).name
        loaded = not again and went_back.is_file()


        told = len(self.store.get("notices", []))
        held = self.store.get(PC_HOLD_KEY) if self.s.stop_length_exact else None
        began = (
            self_stop.get("ts")
            if self_stop and not self.store.get("alive")
            else held["began"]
            if isinstance(held, dict) and isinstance(held.get("began"), (int, float))
            else last
        )

        shown_at = _known_time(
            self.s,
            now,
            last,
            began,
            self.store.get("pc_stop_began"),
            again.get("ended_ts") if again else None,
        )

        machine = self._machine_start()
        prior = self.store.get("machine_at_start")
        restarted = (
            self._machine_restarted(machine, prior, last, now)
            if not again and not loaded and shown_at is not None
            else None
        )
        if self.s.cloud:
            self._cloud_started()


        with self.store.tx():
            self._prior_outages(last, began)
            if again:

                self._notice(_restart_notice(again.get("ended_ts"), shown_at))
                self.store.set("started_again", None)
                self._system_item(STARTED_AGAIN)
            elif loaded:
                self._end_calls_of_before()
            elif self.store.get("alive"):
                if self._held_note(shown_at):
                    pass
                elif self.s.stop_reasons:
                    down = (
                        ""
                        if not last or shown_at is None
                        else " at once"
                        if now - last < IMMEDIATE_RESTART_SECONDS
                        else f" after {wake.fmt_span(now - last)}"
                    )
                    self._notice(f"the harness stopped unexpectedly and was restarted{down}")
                else:


                    self._notice(_stop_text(last, shown_at) if last is not None else STOPPED)
                gap = (
                    wake.fmt_span(now - last) if last is not None and shown_at is not None else None
                )
                if gap and self.s.stop_length_to_ready and not self.s.stop_reasons:


                    self.store.set(OWED_RECORD_KEY, {"from": last, "gap": gap})
                else:
                    self._system_item(*SR.record(
                        SR.CRASH, SR.RESTARTED, reasons=self.s.stop_reasons,
                        with_reason=UNCLEAN_RESTART,
                        plain=SR.CONTINUED.format(gap=gap) if gap else "harness started"))
            elif self_stop:
                self._notice(
                    SELF_STOP.format(
                        stopped=wake.fmt_ts(self_stop["ts"], self.s.shown_timezone),
                        fact=self_stop["fact"],
                        started=wake.fmt_ts(now, self.s.shown_timezone),
                    )
                    if self.s.stop_reasons
                    else _stop_text(self_stop["ts"], shown_at)
                )
                self._system_item("harness started")
            elif last is not None:




                if not self._held_note(shown_at):
                    self._notice(_stop_text(last, shown_at, self.s.stop_reasons))
                self._system_item("harness started")
            self._machine_note(machine, prior, now, restarted)
            self.store.set("self_stop", None)
            if self.store.get(PC_HOLD_KEY) is not None:
                self.store.set(PC_HOLD_KEY, None)
            self.store.set("alive", True)


            self.store.set("run_by", self._own_record())
            self.store.set("heartbeat", now)


            self._stop_line = None
            if self.s.stop_length_to_ready and not again and not loaded and not self.s.stop_reasons \
                    and isinstance(began, (int, float)):
                self._stop_line = self._stop_line_at(told, held, began, shown_at)
        with contextlib.suppress(OSError):
            held_retry(lambda: went_back.unlink(missing_ok=True))

        self._round_owed = bool(self.s.files_record)


        self._drop_pending_mark()


        self._end_cut_runs("start")
        background.start(self)
        self.model_state.tidy()
        posted = mailbox.post_unposted(self.s, self.store, self.archive)
        if posted:
            self._log(f"messages of the model's recorded before the stop were put in the outbox: "
                      f"items {', '.join(map(str, posted))}")
        self.health.tick(force=True)
        context_takeup.begin(self)
        if self.server and not self.control.pc_in_use():
            self.report(f"starting the model server (its log: {self.s.server_log_path})")
            failed = self._start_server()
            if failed is not None and context_takeup.give_up(self):
                failed = self._start_server() if self.server else None
            if failed is None:
                self._ready_note()
        self._resume_outage(now)
        self._stop_line = self._pending_machine_note = None
        if self.store.get(OWED_RECORD_KEY) is not None:

            with self.store.tx():
                self._write_owed_record()
        try:
            stamp = self.model.check()
        except ModelFatal as e:
            self._fatal("the model server is not usable", str(e), told=CANNOT_RUN)
        except NeedsOwner as e:
            self._owner_needed(e)
        except ModelUnavailable as e:
            self.report(f"the model could not be checked yet ({e}); the loop tries again")
        else:
            self._model_checked = True
            self.report(f"model checked: {json.dumps(stamp, ensure_ascii=False)}")

    def _end_calls_of_before(self) -> None:
        """After a checkpoint was loaded: what was still running at that moment does not run any more.
        Its result says so, and nothing of why. Call inside a transaction."""
        ended = ToolResult(ENDED_UNSEEN, is_error=True)
        self.db.execute(
            "UPDATE tool_runs SET status='interrupted', finished_ts=?, result=? "
            "WHERE status='started'",
            (self.clock(), json.dumps(vars(ended))),
        )
        self.store.set(CUT_CALLS_KEY, None)

    def _machine_start(self) -> machine_start.Qemu | None:
        """Read the recorded process for the restart line. A failed look never blocks startup."""
        look = getattr(self, "machine_started_at", None)
        if look is None or not self.s.machine_restart_line or self.s.world != "vm":
            return None
        try:
            process = look()
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
        else:
            if isinstance(process, machine_start.Qemu):
                return process
            why = "its process could not be found or looked at"
        self._log(f"when the model's machine was last started is not known ({why}): no note of it")
        return None

    def _machine_restarted(
        self, machine: machine_start.Qemu | None, prior: object, last: float | None, now: float
    ) -> str | None:
        """Compare adjacent known starts. The replacement can predate the last heartbeat."""
        if machine is None or last is None or not machine.replaced(prior, last, now):
            return None
        when = wake.fmt_ts(machine.started_at, self.s.shown_timezone)
        self._log(f"the model's machine was started at {when}: restart notice pending")
        return MACHINE_STARTED_AGAIN.format(time=when)

    def _machine_note(
        self, machine: machine_start.Qemu | None, prior: object, now: float, note: str | None
    ) -> None:
        """Commit the observation and any notice together. A missing look breaks the chain."""
        self._pending_machine_note = None
        if note and machine is not None:
            notices = self.store.get("notices", [])
            self._pending_machine_note = (machine.started_at, len(notices), note)
            self.store.set("notices", [*notices, note])
        if machine is not None or prior is not None:
            record = {**machine._asdict(), "seen": now} if machine else None
            self.store.set("machine_at_start", record)
        if replaced := self.store.get(MACHINE_REPLACED_KEY):
            self._notice(replaced)
            self.store.set(MACHINE_REPLACED_KEY, None)

    def _stop_line_at(
        self, told: int, held: dict | None, began: float, now: float | None
    ) -> dict | None:
        """Where the line of the stop that `_start` just made is among the notices: added
        after the `told` there were (or put in the place a hold of the last run kept for its
        own line), as it reads counted from `began`. None when there is no such line."""
        line = _stop_text(began, now)
        notices = self.store.get("notices", [])
        slot = held.get("slot") if isinstance(held, dict) else None
        if not (isinstance(slot, int) and 0 <= slot < len(notices) and notices[slot] == line):
            found = [i for i in range(told, len(notices)) if notices[i] == line]
            if not found:
                return None
            slot = found[-1]
        return {"slot": slot, "line": line, "began": began}

    def _check_machine_note(self, now: float) -> None:
        """A clock correction during loading can put the reported restart in the future."""
        pending = self.__dict__.pop("_pending_machine_note", None)
        if pending is None:
            return
        started, slot, note = pending
        if started > now:
            notices = self.store.get("notices", [])
            if slot < len(notices) and notices[slot] == note:
                del notices[slot]
                self.store.set("notices", notices)

    def _ready_note(self) -> None:
        """The model server is ready again (started, its saved state loaded or not): the line
        of how long the model was stopped, added at this start, is counted on to now, so the time the
        server took to start is in it, as the PC switch's line counts to the server being
        ready (Settings.stop_length_to_ready). Changed only while the line is still waiting to
        be shown, as it was made; the heartbeat moves with it, so a later crash never tells
        the same time twice."""
        told, self._stop_line = self.__dict__.get("_stop_line"), None
        with self.store.tx():
            now = self.clock()
            shown_at = _known_time(self.s, now, self.store.get("heartbeat"))
            self._check_machine_note(now)
            self._write_owed_record(now, reversed_clock=shown_at is None)
            if not told:
                return
            notices = self.store.get("notices", [])
            slot = told["slot"]
            if not (0 <= slot < len(notices) and notices[slot] == told["line"]):
                return
            if told["line"] != STOPPED:
                notices[slot] = _stop_text(told["began"], shown_at)
            self.store.set("notices", notices)
            self.store.set("heartbeat", now)
            self._resume_outage(now)
        if notices[slot] != told["line"]:
            self._log(f"the line of the stop before this start counts to the model server being "
                      f"ready: \"{notices[slot]}\" (it said \"{told['line']}\" at the start)")

    def _write_owed_record(
        self, ready: float | None = None, *, reversed_clock: bool = False
    ) -> None:
        """The archive's record that the model continued after a crash ("continued after {gap}"),
        owed since the start (Settings.stop_length_to_ready): written now, with the gap counted
        to `ready`, the moment the model server is ready, as the model's line is; without `ready` (no
        server was made ready: none of its own, the PC switch on, a server that did not start,
        or a run that ended first), with the gap as counted at the start, as the line then is.
        Nothing of it was written before, so nothing the model could have read changes. Call inside a
        transaction."""
        owed = self.store.get(OWED_RECORD_KEY)
        if not isinstance(owed, dict):
            return
        self.store.set(OWED_RECORD_KEY, None)
        gap = owed.get("gap")
        if ready is not None and isinstance(owed.get("from"), (int, float)):
            gap = wake.fmt_span(max(0.0, ready - owed["from"]))
        plain = "harness started" if reversed_clock else SR.CONTINUED.format(gap=gap)
        self._system_item(
            *SR.record(
                SR.CRASH, SR.RESTARTED, reasons=False, with_reason=UNCLEAN_RESTART, plain=plain
            )
        )

    def _own_record(self) -> Optional[dict]:
        try:
            from .power import HARNESS_RECORD, read_record
            record = read_record(self.s.data_dir / HARNESS_RECORD)
        except Exception:
            return None
        if record is None or record.get("pid") != os.getpid():
            return None
        return {"pid": record["pid"], "created": record.get("created")}

    def watch_pc_switch(self) -> None:
        """Start the thread that looks at the owner's switches every second,
        whatever the loop is doing. A stop asked for with `owner … stop` is taken
        as Ctrl+C is (`_stop_asked`). The PC switch stops the model server within
        about a second, whatever the loop is doing (a tool on the model's machine, which
        goes on running there, a server start, a long read of the request, a wait
        after a failure, embedding); the server process ends about 2 seconds
        after the switch, and Windows frees the graphics card 10 to 15 seconds
        after that (measured; outside the harness). A reply being written cuts
        itself at its next check, as before, and is given REPLY_GRACE_SECONDS to
        do so. A wait of the loop (a pause, the tick after a reply) is woken
        (`switched`) and holds at once (`_hold`); otherwise the loop holds at its
        own next check."""
        if self._pc_watch is not None:
            return
        self._pc_watch_done.clear()
        self._pc_watch = threading.Thread(target=self._watch_pc, name="switches", daemon=True)
        self._pc_watch.start()

    def _stop_notice(self, log: str, report: str) -> None:
        """A broken log or console must not cancel a stop or disable the watcher."""
        with contextlib.suppress(Exception):
            self._log(log)
        with contextlib.suppress(Exception):
            self.report(report)

    def _stop_asked(self) -> bool:
        """Whether stopping is asked for. A stop request from the owner's command
        (a file in the control folder) is taken as one Ctrl+C: a gentle stop.
        Stopping is set, so every wait ends and nothing new begins, but a reply
        being written, or a tool call running, finishes. Past GENTLE_STOP_SECONDS
        it becomes a stop at once, as `stop --now` is (`_at_once`)."""
        asked = self.control.stop_request()
        if self.control.emergency() and not self._cut_now:

            self._at_once(EMERGENCY_WHY)
        elif asked == "now" and not self._cut_now:
            self._at_once("asked with the owner's stop command (at once)")
        elif asked and not self.stopping.is_set():
            self.request_stop()
            self._stop_notice(
                "a stop was asked for with the owner's stop command",
                "stopping, as asked with the owner's stop command (a reply being "
                "written or a tool call running finishes first, for at most "
                f"{GENTLE_STOP_SECONDS:.0f} seconds)",
            )
        elif not self._cut_now and self._stop_seen is not None \
                and time.monotonic() - self._stop_seen >= GENTLE_STOP_SECONDS:
            self._at_once(f"what was under way had not finished {GENTLE_STOP_SECONDS:.0f} "
                          f"seconds after the stop was asked for")
        if threading.current_thread() is not threading.main_thread():
            self._interrupt_if_due()
        return self.stopping.is_set()

    def _stop_if_requested(self) -> None:
        """Check the controls and the cut flag, which can precede the stopping event."""
        if self._stop_asked() or self._cut_now:
            raise StopRequested()

    def _at_once(self, why: str) -> None:
        """Stop at once (`stop --now`, the emergency stop, or a gentle stop past its
        bound), as a second Ctrl+C does: a reply being written is cut off and kept
        as a cut item (it is given REPLY_GRACE_SECONDS to cut itself, in an emergency stop
        EMERGENCY_REPLY_GRACE_SECONDS; one that does not manage it is lost), then the
        main thread is interrupted; the model server is ended at once."""
        if why == EMERGENCY_WHY:
            self._emergency_now = True
        if self._stop_seen is None:
            self._stop_seen = time.monotonic()
        main = threading.current_thread() is threading.main_thread()
        grace = EMERGENCY_REPLY_GRACE_SECONDS if why == EMERGENCY_WHY else REPLY_GRACE_SECONDS
        with self._steps_lock:
            self._cut_now = True
            self.stopping.set()
            interrupt_here = main and not self._interrupted
            if interrupt_here:
                self._interrupted = True
            elif not main:
                self._interrupt_at = time.monotonic() + (
                    grace if self._reply_watcher is not None else 0
                )
        self._stop_notice(
            f"stopping at once: {why}",
            f"stopping at once ({why}); a reply being written is cut off, and kept only "
            "if there is time",
        )
        if interrupt_here:
            raise KeyboardInterrupt

    def _interrupt_if_due(self) -> None:
        """From the switches' watcher: interrupt the main thread once a stop at once
        is due (a reply that cut itself, or ended, in the meantime takes it back:
        `_reply_done`). A reply still not cut by then has its server ended."""
        due = self._interrupt_at
        if due is None or self._interrupted or time.monotonic() < due:
            return
        server = None
        try:
            with self._steps_lock:
                if not self._in_steps or self._interrupt_at is None or self._interrupted:
                    return
                server = self.server if self._reply_watcher is not None else None
                _thread.interrupt_main()
                self._interrupted = True
        finally:

            if self.s.external_inference:
                self.model.cancel(self._interruption())
            if server is not None:
                server.stop(at_once=True)

    def _reply_done(self) -> None:
        """A reply being asked for has ended (written, cut off, or failed). If a stop
        at once is pending, the loop now stops at its own next check, so the main
        thread is not interrupted (that could lose the cut reply being recorded)."""
        with self._steps_lock:
            self._reply_watcher = None
            if self._cut_now and not self._interrupted:
                self._interrupt_at = None

    def _may_keep_state(self) -> bool:
        """Never replace a saved slot with the contents of an unfinished start."""
        return not self._server_starting and super()._may_keep_state()

    def _hold_server(self, on: bool) -> bool:
        """Disconnect an external request or signal a server of ours needs to be stopped."""
        if self.s.external_inference:
            if (on or self._cut_now) and (reason := self._interruption()):
                self.model.cancel(reason)
            if self.server is None:
                return False
        return bool(self.server is not None and on and self.server.running())

    def _watch_pc(self) -> None:
        seen_writing: Optional[float] = None
        failed = False
        while not self._pc_watch_done.wait(PC_WATCH_SECONDS):
            try:
                self._stop_asked()
                if self._cut_now:
                    self._end_busy_server()
                if self._shutting_down:
                    continue
                on = self.control.pc_in_use()
                if on and not self._pc_was_on:
                    self.switched.set()
                self._pc_was_on = on
                self._mail_seen_outside()
                if self.indexer is not None and not self._worker_allowed():
                    self.indexer.loop_busy(True)
                if self.watch_checks is not None:

                    self.watch_checks.allow(self._watches_allowed())
                if not self._hold_server(on):
                    seen_writing = None
                    continue
                if self._keeper_busy():




                    if self._cut_now:
                        self.server.stop(at_once=True)
                    continue
                watcher = self._reply_watcher
                now = time.monotonic()
                writing = (watcher is not None and watcher.last_piece is not None
                           and now - watcher.last_piece < REPLY_GRACE_SECONDS)
                if writing:
                    seen_writing = seen_writing or now
                    if now - seen_writing < REPLY_GRACE_SECONDS:
                        continue
                seen_writing = None



                with self._server_busy_lock:
                    if not self._server_busy and not self._shutting_down and self.server.running():
                        self._start_keeper("the PC switch")
            except Exception as e:
                if not failed:
                    failed = True
                    with contextlib.suppress(Exception):
                        self._log(f"the PC switch's watcher failed once: {type(e).__name__}: {e}")

    def _mail_seen_outside(self) -> None:
        """From the switches' watcher: a message put in the outside mailbox since its last look
        ends the sleep of a wait (`switched`), so the wait looks at the mailbox now and not at
        its next poll. It only wakes: the loop itself takes the message in, or leaves it, by the
        same rules as at a poll. Never raises (the watcher's work is the stops)."""
        try:
            names = {p.name for p in mailbox.inbox_files(self.s)}
        except OSError:
            return
        new, self._mail_names = names - self._mail_names, names
        if new:
            self.switched.set()

    def _stop_watching_pc(self) -> None:
        self._pc_watch_done.set()
        if self._pc_watch is not None:
            self._pc_watch.join(5)
            self._pc_watch = None

    def _prepare_shutdown(self, clean: bool) -> None:
        """Stop background work and write the stop records while the server is still up."""
        self._post_service_end()
        if self.carrier is not None:
            self.carrier.end()
        if self.indexer is not None:
            self.indexer.close(wait=0)
        if not self.store.failed:
            self._settle_open_transaction()
        if self.watch_checks is not None:

            from .watches import STOP_WAIT_SECONDS

            self.watch_checks.stop(wait=0.0 if self._cut_now else STOP_WAIT_SECONDS)

        self._shutting_down = True
        if self.store.failed:
            return
        self._short_stop_ended(continuing=False)
        if self.store.get("pc_held"):
            self.store.set("pc_held", False)


        self.store.set("heartbeat", self.clock())
        if clean:
            self.store.set("alive", False)

    def _shutdown_server(self, clean: bool) -> None:
        """Stop the server even if records or a save fail. Keep the original error visible."""
        prepared = False
        try:
            self._prepare_shutdown(clean)
            prepared = not self.store.failed
        finally:
            with self._server_busy_with("ending"):
                try:
                    if prepared:
                        self._keep_at_shutdown(clean)
                finally:
                    self._stop_server(at_once=self._cut_now)

    def shutdown(self, clean: bool = True) -> None:
        """Called once when the harness process ends, however it ends. After an
        error nobody planned for, the life stays marked as running, which is how
        its next start knows it stopped uncleanly. Ctrl+C is held while it runs
        (`_hold_interrupts`), so it always runs to its end."""
        self._hold_interrupts()
        try:
            try:
                background.shutdown(self, clean)
            finally:


                self._end_cut_runs("stop")
            clean = clean and not self.store.failed
            if clean and self.s.files_record and self._gentle_stop_only():


                self._final_round()
            self._stop_watching_pc()
            if clean:
                self.live.state("ended" if self.store.get("ended_by_him") else "stopped")
            if not self.store.failed:
                self._sync_copy()
        finally:
            self._stop_watching_pc()
            self._release_interrupts()

    def _end_cut_runs(self, at: str) -> None:
        """End on the model's machine the runs a stop cut off that are still recorded (world/runs.py;
        Settings.stop_cut_runs). `at` "stop" (the shutdown, after the model server is stopped):
        at most runs.STOP_ACT_SECONDS, never while an emergency stop is in force, given up the
        moment one is; "start" (before the model's first step): at most runs.START_ACT_SECONDS, given
        up the moment any stop is asked for. What it found of a shell call is kept for the
        call's line (actions.CUT_CALLS_KEY); a run not dealt with stays recorded for the next
        act. Never raises (a stop at once at a start, held nowhere else, is raised as it is)."""
        runs, shell = self.cut_runs, self.cut_shell
        if runs is None or shell is None or not self.s.stop_cut_runs:
            return
        try:
            if at == "stop" and self.control.emergency():
                return
            entries = runs.entries()
            tokens = runs.claim([e["token"] for e in entries]) if entries else []
            if not tokens:
                return
        except Exception as e:
            self._log(f"the runs a stop cut off could not be read: {type(e).__name__}: {e}")
            return
        try:
            if at == "stop":
                found = shell.end_runs(tokens, STOP_ACT_SECONDS, give_up=self.control.emergency)
            else:
                found = shell.end_runs(tokens, START_ACT_SECONDS, give_up=lambda: (
                    self.stopping.is_set() or self._cut_now or self.control.emergency()
                    or bool(self.control.stop_request())))
        except Exception as e:
            self._log(f"the runs a stop cut off could not be ended: {type(e).__name__}: {e}")
            found = None
        finally:
            runs.release(tokens)
        when = "at the stop" if at == "stop" else "at the start"
        if found is None:
            self._log(f"{len(tokens)} run(s) on the model's machine cut off by a stop could not be "
                      f"ended {when}; left for the next start")
            return
        try:
            calls = machine_runs.call_results(entries, found, at)
            recorded = self._record_cut_calls(calls)
        except Exception as e:
            self._log(f"what became of the runs a stop cut off could not be written: "
                      f"{type(e).__name__}: {e}")
            recorded = False
        if recorded:
            machine_runs.finish(entries, found, at, runs.end, self._log)

    def _record_cut_calls(self, calls: dict[str, str | int]) -> bool:
        """Keep earlier results when a run ended on one check is gone on the next."""
        if not calls:
            return True
        if self.store.failed:
            return False
        with self.store.tx():
            known = self.store.get(CUT_CALLS_KEY) or {}
            self.store.set(CUT_CALLS_KEY, {**calls, **known})
        return True

    def clear_stop(self, alerts: AlertSnapshot | None = None) -> None:
        """The owner has dealt with what stopped the harness; let it run again (clear_stop.record,
        which the page uses too)."""
        clear_stop.record(self.s, self.store, self._system_item, alerts, clear_alerts)

    def step(self) -> str:
        """Do the one next thing. Safe to call again after a crash at any point."""
        if self.indexer is None:
            return self._step()
        self.indexer.loop_busy(True)
        try:
            return self._step()
        finally:
            self._worker_may_run(True)

    @contextlib.contextmanager
    def _index_while_outside(self, name: str):
        """Allow indexing only while waiting for an external call.

        The switches watcher holds the indexer during a stop or PC switch. Always
        hold it again on return, including when the call fails.
        """
        if self.indexer is None or not self.s.embed_during_calls \
                or naming.canonical(name) not in OUTSIDE_CALLS:
            yield
            return
        try:


            self._stop_if_requested()
            try:
                allowed = not self.control.pc_in_use() and not _disk_held(self)
            except Exception:
                allowed = False
            if allowed:
                self.indexer.loop_busy(False)
            yield
        finally:
            self.indexer.loop_busy(True)

    def _worker_may_run(self, waiting: bool) -> None:
        """Yield the indexer to a busy loop, a stop, the PC switch or an archive disk hold."""
        if self.indexer is not None:
            allowed = waiting and self._worker_allowed() and not _disk_held(self)
            self.indexer.loop_busy(not allowed)

    def _storage_hold(self) -> bool:
        """The archive's disk is so full that recording cannot be guaranteed (pressure.py): no
        new step is begun. Waits in slices of a second through `_sleep`, which a stop ends at
        once (as every wait of the loop), and looks again; returns when room is back (True), or
        when the PC switch is turned on or a stop is asked for (the step then goes on to its
        own PC branch or its stop). A hold of STORAGE_NOTE_SECONDS or more is recorded and told
        to the model as an outage of that length is (`_told_hold`), so the time line the model is shown is
        made again before the model's next reply."""
        try:
            if self.pressure is None or not self.pressure.actions_held():
                return False
        except Exception:
            return False
        self.live.state("waiting")
        began = self.clock()
        while not self.stopping.is_set() and self.pressure.actions_held() \
                and not self.control.pc_in_use():
            try:
                self.store.set("heartbeat", self.clock())
            except Exception:
                pass
            self._sleep(1.0)
        if not self.stopping.is_set() and not self.control.pc_in_use():
            self._told_hold(began)
        return True

    def _told_hold(self, began: float) -> None:
        """A hold for room: told as an outage that ended (`_available_again`): the record that the model
        could be run again and the note "you were stopped for {gap}", so `_refresh_now` makes the
        time line again. (A hold the PC switch ended is told by the switch's own note.) Never
        raises: a record that cannot be written is not a reason to stop."""
        gap_s = self.clock() - began
        if gap_s < STORAGE_NOTE_SECONDS:
            return
        gap = wake.fmt_span(gap_s)
        try:
            with self.store.tx():
                self._system_item(*SR.record(SR.OUTAGE, SR.ENDED, reasons=self.s.stop_reasons,
                                             with_reason=SR.CAN_RUN_AGAIN.format(gap=gap),
                                             plain=SR.CONTINUED.format(gap=gap)))
                self._notice(self._outage_note(gap))
        except Exception as e:
            self._log(f"a hold of {gap} for room on the disk could not be recorded: {e}")
        else:
            self._log(f"the model's actions were held {gap} for room on the disk of the archive")

    def _worker_allowed(self) -> bool:
        if self.stopping.is_set() or self._cut_now:
            return False
        try:
            return not self.control.pc_in_use() and not self.control.emergency()
        except Exception:
            return False

    def _watches_allowed(self) -> bool:
        """The watches' gate (watches.Checks `allowed`, and the switches' watcher): as the
        worker's, and the stop request read here too, so that no run begins between a stop
        asked for (gentle or at once) and the watcher's next look."""
        if not self._worker_allowed():
            return False
        try:
            return self.control.stop_request() is None
        except Exception:
            return False

    def _step(self) -> str:
        stopped = self.store.get("stopped")
        if stopped:
            raise HarnessStopped(stopped)
        if self.control.pc_in_use():
            self._hold()
            return "held"
        if self._storage_hold():
            return "stored"
        save_hold.hold(self)
        self._short_stop_ended()
        if not self.store.get("unreachable_since") and not self.store.get("outage_since"):
            self.live.state("processing")
        mailbox.file_delivered(self.s, self.store)
        self._run_watches_here()
        began = self.clock()
        self.store.set("heartbeat", began)
        self.health.tick()



        self._post_sync()
        try:
            done = self._advance(began)
        except FilesUnavailable as e:
            return self._unreachable(began, e)
        self._reachable_again(began)
        return done

    def _advance(self, began: float) -> str:
        ctx = self.store.get("context_no")
        try:
            return self._advance_looked(began, ctx)
        finally:
            forget = getattr(self.notes.files, "forget_look", None)
            if forget is not None:
                forget()

    def _sync_files(self, ctx: int | None) -> None:
        """Look at notes and journal copies in one login when they share a machine."""
        look = getattr(self.notes.files, "look_both", None)
        if look is not None and self.journal.his_edits and self.journal.files is self.notes.files:
            self._look_files(look, ctx)
        try:
            changed = self.notes.sync(ctx)
        except FilesUnreadable as e:

            self._notes_unreadable(e)
        else:
            self._notes_readable()
            if changed is not None and changed.via == VIA_OUTSIDE:
                self._notice(
                    NOTES_OUTSIDE.format(
                        path=self.notes.path,
                        add=self.toolbox.name("notes_add"),
                        replace=self.toolbox.name("notes_replace"),
                    )
                )
        self.journal.sync(ctx)
        if look is not None:
            self.notes.files.forget_look()

    def _advance_looked(self, began: float, ctx: Optional[int]) -> str:
        background.sync_files(self, ctx)
        self._sync_copy()
        if ctx is None:
            if self.store.get("stop_after_context"):
                self.store.set("stop_after_context", None)
                if self.s.stop_after_context and self.control.stop_request():
                    self._stop_if_requested()
            pending = self.store.get("pending_sleep")
            if pending:
                self._wait(pending["until"], since=pending.get("from"), kind="paused")
                self.store.set("pending_sleep", None)
            self._open_context()
            return "opened"

        last = self._last_message(ctx)
        if last["role"] == "user":


            self._reachable_again(began)
            return background.next_reply(self, ctx)
        uses = [b for b in last["content"] if b.get("type") == "tool_use"]
        stopped = self.store.get("stopped_reply") == ctx
        last_step = self.s.handover == "staged" and self.store.get("turnover_asked") == ctx
        if any(self._valid_end(b) for b in uses) and not self.store.get("cut_off") \
                and not stopped and not last_step and self._end_due(ctx, uses):







            self._run_tools(ctx, uses)
            return "tools"
        if self.store.get("turnover_asked") == ctx and self.s.handover == "staged":

            return self._close_context(ctx, last)
        if self.store.get("turnover_asked") == ctx:



            has_text = any(b.get("type") == "text" and b.get("text", "").strip()
                           for b in last["content"])
            acting = [b for b in uses if b["name"] not in ENDING_CALLS]
            if (acting or (uses and not has_text)) \
                    and int(self.store.get("ending_rounds") or 0) < self.s.ending_tool_rounds:
                self._run_tools(ctx, uses, cut_off=bool(self.store.get("cut_off")),
                                not_saved=RECAP_WITH_ACTIONS if acting else RECAP_NO_TEXT,
                                stopped=stopped)
                return "tools"
            return self._close_context(ctx, last)
        if uses:

            return self._run_tools(ctx, uses, cut_off=bool(self.store.get("cut_off"))) or "tools"
        self._idle_wake(ctx)
        return "wake"

    def _look_files(self, look, ctx: int | None) -> None:
        rider = getattr(self.notes.files, "rider", None) if self._round_owed else None
        before = getattr(rider, "thread", None)
        ride = self._first_ride() if rider is not None else self._may_ride(ctx)
        try:
            look(self.notes.path, self.notes.look_bytes, self.journal.dir, ".md", ride=ride)
        except FilesUnavailable:


            if rider is not None:
                self._round_owed = not ride.launched
                self._wait_first_round(rider, before)
            raise
        self._round_owed = False
        if rider is not None:
            self._wait_first_round(rider, before)

    def _wait_first_round(self, rider, before) -> None:
        self._wait_round(
            rider, before, FIRST_ROUND_SECONDS, lambda: self.stopping.is_set() or self._cut_now
        )

    def _first_ride(self):
        """The ride of the first look after a start (Settings.files_record): a round is made
        whatever the time since the last one and whatever the model's next act, and waited for
        (`_wait_round`) before the model does anything; a stop of any kind ends it."""
        from .ownerview import Ride
        return Ride(lambda: not self.stopping.is_set() and not self._cut_now, force=True)

    def _wait_round(self, rider, before, seconds: float, give_up) -> str:
        """Wait for the round the last look began (the rider's thread, if it is a new one) to
        end, at most `seconds`, looking at `give_up` every ROUND_WAIT_SLICE. What became of it."""
        thread = getattr(rider, "thread", None)
        if thread is None or thread is before:
            return "no round was made"
        end = time.monotonic() + seconds
        while thread.is_alive():
            if give_up():
                return "a stop came: not waited for"
            if time.monotonic() >= end:
                return f"not done within {seconds:.0f} s: not waited for"
            thread.join(ROUND_WAIT_SLICE)
        return "made" if not give_up() else "ended as a stop came (the line above says if it was kept)"

    def _gentle_stop_only(self) -> bool:
        """Whether the run is ending by a gentle stop and nothing more: stopping asked for, and
        no stop at once (seen by the switches' watcher or the interrupt, or asked for) and no
        emergency stop. Never raises: anything not known is taken as more than gentle."""
        try:
            return (self.stopping.is_set() and not self._cut_now and not self._at_once_seen
                    and self.control.stop_request() != "now" and not self.control.emergency())
        except Exception:
            return False

    def _final_round(self) -> None:
        """A gentle stop (Settings.files_record): the owner's record makes one last round of the model's
        files, before the model's machine is shut down or frozen, so what the model did in the minutes before
        the stop is in it. Never at a stop at once or an emergency stop. Bounded: it is waited
        for at most FINAL_ROUND_SECONDS, in a thread of its own (a machine that does not answer
        never holds the stop longer), and the moment a stop at once or an emergency stop is seen
        (`_cut_now`, set by the switches' watcher, still running) it is given up and its round
        ended. Never raises."""
        files = self.notes.files
        rider = getattr(files, "rider", None)
        if rider is None or self._cut_now or not getattr(files, "look_both", None) \
                or not self.journal.his_edits or self.journal.files is not files:
            return
        from .ownerview import Ride
        self._final_given_up = False
        ride = Ride(lambda: not self._cut_now and not self._final_given_up, final=True)
        done = threading.Event()
        outcome: list[str] = []

        def make() -> None:
            try:
                before = rider.thread
                if before is not None:
                    before.join(1.0)
                files.look_both(self.notes.path, self.notes.look_bytes, self.journal.dir, ".md",
                                ride=ride)
                files.forget_look()
                outcome.append(self._wait_round(rider, before, FINAL_ROUND_SECONDS,
                                                lambda: not ride()))
            except Exception as e:
                outcome.append(f"failed: {type(e).__name__}: {e}")
            finally:
                done.set()
        threading.Thread(target=make, name="files-record-final", daemon=True).start()
        end = time.monotonic() + FINAL_ROUND_SECONDS
        while not done.wait(ROUND_WAIT_SLICE):
            if self._cut_now or time.monotonic() >= end:
                self._final_given_up = True
                outcome.append("given up: a stop at once came" if self._cut_now else
                               f"given up after {FINAL_ROUND_SECONDS:.0f} s")
                break
        self._log(f"files record: the last round at the gentle stop: "
                  f"{outcome[-1] if outcome else 'not known'}")

    def _may_ride(self, ctx: Optional[int]):
        """For the owner's record of the model's files (ownerview.Rider): when this step's next act
        is a model call (no command of the model's runs then), a check, asked again while a round
        runs, that the harness is not stopping; else None. Never raises."""
        try:
            if ctx is None or self._last_message(ctx)["role"] != "user":
                return None
        except Exception:
            return None
        return lambda: not self.stopping.is_set() and not self._cut_now

    def _notes_unreadable(self, e: Exception) -> None:
        """What is at the model's notes file's path is no ordinary, readable file of the size
        the harness reads (a pipe, a folder, a link leading out, a huge file). Once,
        when it is first found: a record, a note at the next thing the model is shown, a
        line in ALERT.txt and the host log. At each context start the model is shown one
        line in place of the notes (turnover); the notes tools refuse (tools)."""
        if self.store.get(NOTES_UNREADABLE_KEY):
            return
        line = UNREADABLE_NOTES.format(path=self.notes.path)
        with self.store.tx():
            self.store.set(NOTES_UNREADABLE_KEY, True)
            self._system_item(line)
            self._notice(line)
        write_alert(self.s.data_dir, f"{line} on the model's machine; the model goes on, shown that line in "
                                     f"place of the model's notes ({e})")
        self._log(f"{line}: {e}")
        self.report(line)

    def _notes_readable(self) -> None:
        """The model's notes file could be read again after it could not."""
        if self.store.get(NOTES_UNREADABLE_KEY):
            with self.store.tx():
                self.store.set(NOTES_UNREADABLE_KEY, None)
                self._system_item(f"{self.notes.path} could be read again")
            self._log(f"{self.notes.path} could be read again")



    def _messages(self, ctx: int) -> list[dict]:
        from .pause_history import present

        rows = self.db.execute(
            "SELECT role, content FROM messages WHERE context_no=? ORDER BY seq", (ctx,))
        messages = [{"role": r["role"], "content": json.loads(r["content"])} for r in rows]
        messages = model_takeup.shown(self, messages)
        if getattr(self.s, "quiet_rollover", False) and not self.s.history_as_sent:
            return present(self.db, ctx, messages, self.s.shown_timezone)
        return messages

    def _last_message(self, ctx: int) -> dict:
        """The last stored message, before any request-only changes to its time line."""
        row = self.db.execute("SELECT role, content FROM messages WHERE context_no=? "
                              "ORDER BY seq DESC LIMIT 1", (ctx,)).fetchone()
        if row is None:
            raise IndexError("list index out of range")
        return {"role": row["role"], "content": json.loads(row["content"])}

    def _message_count(self, ctx: int) -> int:
        return self.db.execute("SELECT COUNT(*) FROM messages WHERE context_no=?",
                               (ctx,)).fetchone()[0]

    def _append_message(self, ctx: int, role: str, content: list[dict]) -> None:
        row = self.db.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM messages WHERE context_no=?", (ctx,)).fetchone()
        self.db.execute(
            "INSERT INTO messages(context_no, seq, role, content) VALUES(?,?,?,?)",
            (ctx, int(row["m"]) + 1, role, json.dumps(content, ensure_ascii=False)))

    def _notice(self, text: str) -> None:
        self.store.set("notices", self.store.get("notices", []) + [text])

    def _late_cut_notice(self) -> str | None:
        """Consume late group confirmations with the next message, never replaying a call.

        An earlier check may have failed, leaving an interrupted or unconfirmed
        result already saved. Started calls still take their own line in _run_one.
        """
        calls = self.store.get(CUT_CALLS_KEY) or {}
        ended = []
        for call, outcome in calls.items():
            if outcome not in ("stop", "start"):
                continue
            row = self.db.execute(
                "SELECT name FROM tool_runs WHERE tool_use_id=? "
                "AND status IN ('interrupted', 'done')",
                (call,),
            ).fetchone()
            if row and naming.canonical(row["name"]) == "shell":
                ended.append(call)
        if not ended:
            return None
        for call in ended:
            del calls[call]
        self.store.set(CUT_CALLS_KEY, calls)
        if len(ended) == 1:
            return "the harness ended the process group of an earlier command"
        return f"the harness ended process groups for {len(ended):,} earlier commands"

    def _take_notices(self, counted: bool = True) -> list[str]:



        notices = self.store.get("notices", []) + self._post_notes(counted)
        if naming.second(self.s) and self.s.stop_cut_runs and (late := self._late_cut_notice()):
            notices.append(late)
        self.store.set("notices", [])
        return notices

    def _system_item(self, text: str, meta: Optional[dict] = None) -> None:
        self.archive.append(A.SYSTEM, A.HARNESS, text, context_no=self.store.get("context_no"),
                            searchable=False, meta=meta)

    def _sleep(self, seconds: float, on_switch: bool = False) -> None:
        """Every wait of the loop goes through here. A stop asked for by hand ends it.
        `on_switch` (a wait of `Waiting._wait`, which cleared `switched` before it looked at
        anything): whatever sets `switched` ends it too (the PC switch turned on, a new message in
        the outside mailbox, a watch that succeeded). Any other wait clears `switched` first, so
        one set earlier never cuts it short; one set during it ends that one sleep early."""
        if not on_switch:
            self.switched.clear()
        self.health.tick()
        if not self._stop_asked():
            self._worker_may_run(True)
            try:
                self.sleeper(seconds)
            finally:
                self._worker_may_run(False)
        self._stop_if_requested()

    def _drop_pending_mark(self) -> None:
        """Remove the note an emergency stop may have left for Start the model.cmd's `resume`
        (power.PENDING_MARK); one that cannot be removed is said in the host log."""
        from .power import PENDING_MARK
        path = self.s.data_dir / PENDING_MARK
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError as e:
            self._log(f"the note {path} of an emergency stop could not be removed ({e})")
            return
        self._log(f"the note {path} of an emergency stop was removed: this run took the life up")

    def _run_watches_here(self) -> None:
        """Where no thread makes the watches' runs (a trial life on a virtual clock, a test),
        the loop makes those that are due itself, between steps and inside its waits."""
        checks = self.watch_checks
        if checks is not None and not checks.threaded and not self.store._in_tx \
                and not self.stopping.is_set():
            checks.run_due()

    def _sync_copy(self) -> None:
        """Bring the archive copy up to date. If that fails (a full disk, a file
        held open), it is logged once and the life goes on; the copy catches up
        at the next sync that works. Only the host log hears of it: the copy is
        on the host's side and not part of the model's world."""
        try:
            self.mirror.sync()
            if self.store.get("copy_failing"):
                self.store.set("copy_failing", False)
                self._log(f"the archive copy in {self.s.mirror_dir} is up to date again")
        except OSError as e:
            if not self.store.get("copy_failing"):
                self.store.set("copy_failing", True)
                why = f"the archive copy in {self.s.mirror_dir} could not be brought up to date: {e}"
                self._log(why)
                self.report(why)

    def _record_stop(self, fact: str, detail: str = "", told: str | None = None) -> str:
        """Record the stop inside the caller's transaction. The archive gets the plain fact (`told`,
        when what the model may read differs from the owner's `fact`); the detail (a host
        path, a program's own words) goes to ALERT.txt and the host log."""
        reason = f"{fact}: {detail}" if detail else fact
        told = told or fact
        self._system_item(
            *SR.record(
                SR.SELF,
                SR.BEGAN,
                reasons=self.s.stop_reasons,
                with_reason=SR.SELF_STOPPED.format(fact=told),
                plain=SR.STOPPED,
                reason=told,
            )
        )
        self.store.set("stopped", reason)
        self.store.set("stopped_fact", told)
        self.store.set("self_stop", {"ts": self.clock(), "fact": told})
        self.store.set("alive", False)
        return reason

    def _finish_stop(self, reason: str) -> None:
        """Notify and stop the server only after the stop is committed."""
        try:
            write_alert(self.s.data_dir, f"the life is stopped: {reason}")
            self._stop_notice(f"stopped: {reason}", f"STOPPED: {reason}")
        finally:
            self._stop_server()
        self._sync_copy()

    def _live_context(self) -> tuple[Optional[int], Optional[int]]:
        ctx = self.store.get("context_no")
        size = self.store.get("context_size")
        return ctx, (size["tokens"] if size and size.get("ctx") == ctx else None)

    def _log(self, text: str) -> None:
        host_log(self.s.host_log_path, text, self.s.log_max_bytes)
