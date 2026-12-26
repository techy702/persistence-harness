"""Health lines for the owner, to watch a long life for slow degradation:
speed, memory and file growth. Host side only: nothing here is ever shown to
the model or put in the model's archive.

While a life runs, one JSON line goes to data_dir/health.jsonl (rotated like
the other logs) at each start and every `health_every_seconds`, taken at the
moments the loop already waits or begins a step. Sampling never breaks the
loop: a number that cannot be read is left out of its line, and a line that
cannot be written is skipped. Only the look at the model's machine's disk can
hold the loop, while a machine that hangs does not answer. `summary` is what
`python -m harness.owner --life <folder> health` prints. In a life with the model's machine it
also starts, every minute, a look at the egress proxy's logs (contacts.watch: the first
mail-port connection alerted, the daily list of contacts written), and in the same thread a
look at the model's new notes versions for text the web showed the model (webnotes.watch)."""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from . import archive as A
from . import backup, contacts, growth, webnotes
from . import stop_records as SR
from .config import Settings
from .control import rotate, write_alert
from .store import Store
from .world.shell import as_own

MIB = 1024 * 1024
NVIDIA_SMI_SECONDS = 5
_REFUSED = "is not a valid field"

SLOW_TOKENS_PER_SECOND = 35
SLOW_LINES_SHOWN = 8
OWN_SLOW_SHARE = 0.7
LAST_LINE_BYTES = 16_384

MACHINE_DISK_COMMAND = "df -P -B1 / | tail -n 1"
MACHINE_DISK_SECONDS = 15
MACHINE_DISK_ALERTS = (85.0, 95.0)
MACHINE_DISK_REARM = 5.0
CHANGE_WORTH_A_LINE = 0.20



CONTACTS_EVERY_SECONDS = 60.0
REAL_CLOCK_WITHIN = 300.0


class Sampler(Protocol):
    """The numbers of this PC; each returns None when it cannot be read."""
    def process_memory(self, pid: int) -> Optional[dict]: ...
    def available_ram_mib(self) -> Optional[float]: ...
    def gpu_used_mib(self) -> Optional[float]: ...

    def processor_seconds(self, pid: Optional[int]) -> Optional[dict]: ...


class PcSampler:
    """The numbers of this PC, from Windows itself (or /proc elsewhere), and
    nvidia-smi for the graphics card when it is there."""


    gpu_sensors: dict[str, float | None] = {}
    _card_fields = "memory.used,power.draw,temperature.gpu"

    def process_memory(self, pid: int) -> Optional[dict]:
        if sys.platform == "win32":
            return _windows_process_memory(pid)
        if sys.platform == "darwin":
            from .unix_runtime import process_memory

            return process_memory(pid)
        try:
            fields = dict(line.split(":", 1) for line in
                          Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
            return {"private_mib": int(fields["RssAnon"].split()[0]) / 1024,
                    "working_set_mib": int(fields["VmRSS"].split()[0]) / 1024}
        except (OSError, KeyError, ValueError):
            return None

    def available_ram_mib(self) -> Optional[float]:
        if sys.platform == "win32":
            return _windows_available_ram()
        if sys.platform == "darwin":
            from .unix_runtime import available_ram_mib

            return available_ram_mib()
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024
        except (OSError, ValueError):
            pass
        return None

    def installed_ram_mib(self) -> Optional[int]:
        """What is built into this PC. Where that is not told, what the system can use of it."""
        if sys.platform == "win32":
            return _windows_installed_ram()
        if sys.platform == "darwin":
            from .unix_runtime import installed_ram_mib

            return installed_ram_mib()
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
        except (OSError, ValueError):
            pass
        return None

    def gpu_used_mib(self) -> Optional[float]:
        """Memory in use on all cards. Their power and temperature come with the same answer. A
        tool that knows no such fields is asked for the memory alone, now and from then on."""
        self.gpu_sensors = {}
        until = time.monotonic() + NVIDIA_SMI_SECONDS
        try:
            out = self._ask_cards(NVIDIA_SMI_SECONDS)
            if self._card_fields != "memory.used" and _REFUSED in out.stdout + out.stderr:
                self._card_fields = "memory.used"
                if (left := until - time.monotonic()) <= 0:
                    return None
                out = self._ask_cards(left)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        if out.returncode != 0:
            return None
        used, power, temperature = _card_columns(out.stdout)
        self.gpu_sensors = {
            "gpu_power_w": round(sum(power), 1) if power else None,
            "gpu_temperature_c": max(temperature) if temperature else None,
        }
        return sum(used) if used else None

    def _ask_cards(self, seconds: float) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "nvidia-smi",
                f"--query-gpu={self._card_fields}",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=seconds,
        )

    def processor_seconds(self, pid: Optional[int]) -> Optional[dict]:
        return _windows_processor_seconds(pid) if sys.platform == "win32" else None


def _card_columns(answer: str) -> list[list[float]]:
    """Each number nvidia-smi was asked for, over all cards; none of one that any card did not give
    (an older card says "[N/A]"), as a total without that card would be too low."""
    lines = [line for line in answer.splitlines() if line.strip()]
    rows = [[_reading(cell) for cell in line.split(",")] for line in lines]
    columns = [[row[n] if n < len(row) else None for row in rows] for n in range(3)]
    return [column if None not in column else [] for column in columns]


def _reading(cell: str) -> float | None:
    try:
        value = float(cell)
    except ValueError:
        return None
    return value if is_number(value) else None


class Health:
    """Writes the health lines of one running life. `server` is the model's server
    (for its process and uptime), when the harness runs one."""

    def __init__(self, s: Settings, store: Store, server: Any = None,
                 sampler: Optional[Sampler] = None, clock: Optional[Callable[[], float]] = None,
                 machine: Any = None):
        """`machine`: the model's machine's shell (`world.Shell`), when the life has one."""
        self.s = s
        self.store = store
        self.server = server
        self.machine = machine
        self.sampler = sampler or PcSampler()
        self.clock = clock or store.clock
        self.path = s.data_dir / "health.jsonl"
        self.started = self.clock()

        try:
            self._start_calls = self._settled_through()
        except Exception:
            self._start_calls = None
        self._uncertain_start = self._start_calls is None
        self._attempt: float | None = None
        self._saved: dict | None = None
        self._gap = False
        self.prompt_speeds: list[float] = []
        self._processor_before: Optional[tuple[Optional[int], dict]] = None
        self._contacts_at: Optional[float] = None
        self._contacts_thread: Optional[threading.Thread] = None

        self._growth = growth.Sampler(s) if getattr(s, "resource_watch", False) else None

    def note_reply(self, usage: dict) -> None:
        """Keep the prompt-processing speed the server reported for a reply."""
        speed = usage.get("prompt_per_second")
        if isinstance(speed, (int, float)) and speed > 0:
            self.prompt_speeds.append(float(speed))

    def tick(self, force: bool = False) -> None:
        """Write a line if one is due (or `force`). Never raises."""
        now = self.clock()
        self._contacts(now)
        self._measure_growth(now)
        if (
            not force
            and self._attempt is not None
            and now - self._attempt < self.s.health_every_seconds
        ):
            return
        self._attempt = now
        try:
            line = self.line(now)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            rotate(self.path, self.s.log_max_bytes)
            with self.path.open("a+b") as f:

                prefix = b""
                if f.tell():
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        prefix = b"\n"
                f.write(prefix + json.dumps(line).encode() + b"\n")
        except Exception:
            self._gap = True
            self._saved = None
            self.prompt_speeds = []
            return
        self._saved = line
        self._gap = False
        self.prompt_speeds = []

    def _contacts(self, now: float) -> None:
        """The model's machine's contacts looked at (contacts.watch) in a thread of its own, so the
        loop never waits for it; at most every CONTACTS_EVERY_SECONDS. Never raises."""
        try:
            if self.s.world != "vm" or abs(now - time.time()) > REAL_CLOCK_WITHIN:
                return
            if self._contacts_at is not None and now - self._contacts_at < CONTACTS_EVERY_SECONDS:
                return
            if self._contacts_thread is not None and self._contacts_thread.is_alive():
                return
            self._contacts_at = now
            self._contacts_thread = threading.Thread(target=_look, args=(self.s,),
                                                     name="contacts", daemon=True)
            self._contacts_thread.start()
        except Exception:
            pass

    def _measure_growth(self, now: float) -> None:
        """A look at how fast the life's files grow, at most every growth.EVERY_SECONDS, in a
        thread of its own (and only in a life on the real clock). Never raises or waits."""
        try:
            if self._growth is not None and abs(now - time.time()) <= REAL_CLOCK_WITHIN:
                self._growth.poke()
        except Exception:
            pass

    def line(self, now: float) -> dict:
        """One health line: every number that could be read.

        (After the class: `_look`, the owner-side look its thread runs.)"""
        out: dict[str, Any] = {"ts": round(now, 1), "harness_uptime_s": round(now - self.started)}
        previous = self._saved or self._previous()
        since = previous.get("sample_time", previous.get("ts", self.started))
        out["sample_time"] = now
        if self._gap or previous.get("gap_before") or since > now:
            out["sample_gap"] = True
        for part in (
            self._harness,
            self._server,
            self._pc,
            self._qemu,
            self._machine_disk,
            self._processor,
            lambda: self._replies(previous),
            self._context,
            self._notes,
            self._files,
            lambda: self._counts(previous, now),
            lambda: backup.health_fields(self.s, now),
        ):
            try:
                out.update(part())
            except Exception:
                pass
        if "replies" not in out:
            out["sample_gap"] = True
            out.update(self._reply_boundary(previous))
        if "counts_through" not in out:
            out["counts_through"] = previous.get(
                "counts_through", {"ts": previous.get("ts", self.started)}
            )
            out["sample_gap"] = True
        return {k: v for k, v in out.items() if v is not None}



    def _harness(self) -> dict:
        """The harness's own process: its search vectors and archive grow with the life."""
        memory = self.sampler.process_memory(os.getpid()) or {}
        return {f"harness_{k}": round(v) for k, v in memory.items()}

    def _server(self) -> dict:
        out: dict[str, Any] = {}
        started = getattr(self.server, "started_at", None)
        if started is not None and self.server.running():
            out["server_uptime_s"] = round(time.time() - started)
        pid = self.server.process_id() if self.server is not None else None
        if pid:
            memory = self.sampler.process_memory(pid) or {}
            out.update({f"server_{k}": round(v) for k, v in memory.items()})
        return out

    def _pc(self) -> dict:
        ram, gpu = self.sampler.available_ram_mib(), self.sampler.gpu_used_mib()
        free = None
        try:
            free = round(shutil.disk_usage(self.s.data_dir).free / MIB)
        except OSError:
            pass
        return {
            "ram_available_mib": None if ram is None else round(ram),
            "gpu_used_mib": None if gpu is None else round(gpu),
            **getattr(self.sampler, "gpu_sensors", {}),
            "data_disk_free_mib": free,
        }

    def _qemu(self) -> dict:
        if self.s.world != "vm":
            return {}
        pid = int((Path(self.s.vm_qmp_address).parent / "qemu.pid").read_text().strip())
        memory = self.sampler.process_memory(pid) or {}
        return {f"qemu_{k}": round(v) for k, v in memory.items()}

    def _machine_disk(self) -> dict:
        """How full the model's machine's disk is (its /), and a line in ALERT.txt once when it
        passes each of MACHINE_DISK_ALERTS. Left out when the model's machine does not answer."""
        if self.machine is None:
            return {}
        result = self.machine.run(MACHINE_DISK_COMMAND, MACHINE_DISK_SECONDS, login=False,
                                  **as_own(self.machine))
        fields = result.output.split()
        used, free = int(fields[-4]), int(fields[-3])
        percent = round(100 * used / max(1, used + free), 1)
        self._disk_alert(percent, free)
        return {"machine_disk_used_pct": percent, "machine_disk_free_bytes": free}

    def _disk_alert(self, percent: float, free: int) -> None:
        alerted = float(self.store.get("machine_disk_alerted") or 0)
        due = [level for level in MACHINE_DISK_ALERTS if percent >= level > alerted]
        if due:
            write_alert(self.s.data_dir, f"the model's machine's disk is {percent:g}% full "
                                         f"({free / 2**30:,.1f} GB free); past {due[-1]:g}% "
                                         f"the model may soon be unable to write files there")
            self.store.set("machine_disk_alerted", due[-1])
        elif alerted and percent < alerted - MACHINE_DISK_REARM:
            lower = [level for level in MACHINE_DISK_ALERTS if level <= percent]
            self.store.set("machine_disk_alerted", lower[-1] if lower else 0)

    def _processor(self) -> dict:
        """How busy the PC's processors were since the last line (the share of all of them, %),
        and the model server's part of that: the rest is what ran beside the model. Left out of
        a harness start's line, and the server's part when its process changed."""
        pid = self.server.process_id() if self.server is not None else None
        now = self.sampler.processor_seconds(pid)
        before, self._processor_before = self._processor_before, (pid, now) if now else None
        if not now or before is None or now["total"] <= before[1]["total"]:
            return {}
        total = now["total"] - before[1]["total"]
        out = {"cpu_busy_pct": round(100 * (now["busy"] - before[1]["busy"]) / total, 1)}
        mine = now.get("process"), before[1].get("process")
        if pid == before[0] and None not in mine:
            out["server_cpu_pct"] = round(100 * (mine[0] - mine[1]) / total, 1)
        return out

    def _previous(self) -> dict:
        """Recover the last whole line. On read errors tick must defer the append.

        A failed write may have landed, so neither a cached boundary nor the
        beginning of this run is a safe substitute for an unreadable tail.
        """
        gap = False
        for path in (self.path, self.path.with_name(self.path.name + ".1")):
            try:
                stream = path.open("rb")
            except FileNotFoundError:
                continue
            with stream:
                size = stream.seek(0, os.SEEK_END)
                length = min(size, LAST_LINE_BYTES)
                stream.seek(size - length)
                tail = stream.read(length)
            if len(tail) != length:
                raise OSError("incomplete health log read")
            for raw in reversed(tail.splitlines()):
                try:
                    line = json.loads(raw)
                    if isinstance(line["ts"], (int, float)):
                        return {**line, "gap_before": gap}
                except (ValueError, KeyError, TypeError):
                    pass
                gap = True
            if size > length:
                raise OSError("health boundary outside the readable tail")
        return {"gap_before": gap}

    def _notes(self) -> dict:
        """The size of the model's notes as their newest version has it (notes.py), in
        characters and, where the model's server has counted that very text, tokens."""
        version = notes_size(self.store.db)
        return {} if version is None else {"notes_chars": version[1], "notes_tokens": version[2]}

    def _settled_through(self) -> int:
        return self.store.db.execute(
            "SELECT coalesce(max(id), 0) FROM calls WHERE status='settled'"
        ).fetchone()[0]

    def _reply_boundary(self, previous: dict) -> dict:
        """Preserve the last acknowledged starting point, also after a failed query."""
        if "calls_through" in previous:
            return {"calls_through": previous["calls_through"]}
        if "ts" in previous and not previous.get("no_reply_boundary"):
            since = previous.get("replies_since", previous.get("sample_time", previous["ts"]))
            return {"replies_since": since}
        if self._start_calls is None:
            return {"no_reply_boundary": True}
        return {"calls_through": self._start_calls}

    def _replies(self, previous: dict) -> dict:
        """Use settled IDs after the first sample. Consecutive calls can share a timestamp."""
        speeds, seconds = [], []
        count = 0
        db = self.store.db
        through = self._settled_through()
        first_read = self._start_calls is None
        if first_read:

            self._start_calls = through
        boundary = self._reply_boundary(previous)
        last = boundary.get("calls_through")
        before_stop = False
        for call_id, speed, elapsed in db.execute(
            "SELECT id, tokens_per_second, seconds FROM calls WHERE status='settled' AND id <= ? "
            + ("AND id > ?" if last is not None else "AND (id > ? OR ts > ?)"),
            (through, last)
            if last is not None
            else (through, self._start_calls, boundary["replies_since"]),
        ):
            count += 1
            before_stop |= call_id <= self._start_calls
            if type(speed) in (int, float) and math.isfinite(speed) and speed > 0:
                speeds.append(speed)
            if elapsed is not None:
                seconds.append(elapsed)
        unknown = before_stop and self._uncertain_start
        return {
            "calls_through": through,
            "replies_before_stop": before_stop and not unknown,
            **({"reply_origin_unknown": True} if unknown else {}),
            **({"sample_gap": True} if first_read or unknown else {}),
            "replies": count,
            "measured_replies": len(speeds),
            "tokens_per_second": statistics.median(speeds) if speeds else None,
            SLOWEST: min(speeds) if speeds else None,
            SLOW: sum(v < SLOW_TOKENS_PER_SECOND for v in speeds),
            "seconds_per_reply": round(statistics.median(seconds), 1) if seconds else None,
            "prompt_per_second": (
                round(statistics.median(self.prompt_speeds)) if self.prompt_speeds else None
            ),
        }

    def _context(self) -> dict:
        ctx = self.store.get("context_no")
        size = self.store.get("context_size")
        return {"context": ctx,
                "context_tokens": size["tokens"] if size and size.get("ctx") == ctx else None}

    def _files(self) -> dict:
        db = self.s.db_path
        sizes = {"db_mib": [db, db.with_name(db.name + "-wal")],
                 "logs_mib": [self.s.host_log_path, self.s.server_log_path, self.path]}
        out: dict[str, Any] = {}
        for name, paths in sizes.items():
            out[name] = round(sum(p.stat().st_size for p in paths if p.exists()) / MIB, 2)


        wal = db.with_name(db.name + "-wal")
        out["wal_mib"] = round(wal.stat().st_size / MIB, 2) if wal.exists() else 0


        out["chunks"] = self.store.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        vectors = self.s.vectors_path
        out["vectors_mib"] = round(vectors.stat().st_size / MIB, 2) if vectors.exists() else 0
        return out

    def _counts(self, previous: dict, now: float) -> dict:
        """Advance these counts only with a saved line. Older logs only have a time."""
        db = self.store.db
        cursor = previous.get("counts_through", {"ts": previous.get("ts", self.started)})
        since = cursor["ts"]
        through = {"ts": now}
        for table in ("items", "guard_log"):
            through[table] = db.execute(f"SELECT coalesce(max(rowid),0) FROM {table}").fetchone()[0]

        rows = db.execute(
            "SELECT text, meta FROM items WHERE kind=? AND source=? AND "
            + ("id > ?" if "items" in cursor else "ts > ?")
            + " AND id <= ?",
            (A.SYSTEM, A.HARNESS, cursor.get("items", since), through["items"]),
        )
        outages = restarts = 0
        incomplete = False
        for text, meta in rows:
            detail = _record_fields(meta) if meta is not None else {}
            incomplete |= detail is None
            kind = SR.kind_of(text, detail)
            outages += kind in ((SR.OUTAGE, SR.BEGAN), (SR.MACHINE, SR.BEGAN), (SR.FILES, SR.BEGAN))
            restarts += (text == "harness started" and kind is None) or kind == (
                SR.CRASH,
                SR.RESTARTED,
            )
        guard = db.execute(
            "SELECT COUNT(*) FROM guard_log WHERE "
            + ("id > ?" if "guard_log" in cursor else "ts > ?")
            + " AND id <= ?",
            (cursor.get("guard_log", since), through["guard_log"]),
        ).fetchone()[0]


        refused = -cursor.get("at_boundary", 0)
        through["at_boundary"] = 0
        for finished, result in db.execute(
            "SELECT finished_ts, result FROM tool_runs WHERE finished_ts <= ? AND "
            + ("finished_ts >= ?" if "at_boundary" in cursor else "finished_ts > ?"),
            (now, since),
        ):
            fields = _record_fields(result)
            if fields is None or not isinstance(fields.get("refused", False), bool):
                incomplete = True
                continue
            if fields.get("refused"):
                refused += 1
                through["at_boundary"] += finished == now
        if refused < 0 or now < since:
            raise ValueError("health counts moved backwards")
        return {
            **({"sample_gap": True} if incomplete else {}),
            "outages": outages,
            "restarts": restarts,
            "guard": guard,
            "refused_calls": refused,
            "counts_through": through,
        }


def _record_fields(raw: str | None) -> dict | None:
    """A damaged row is a gap in this sample, not a reason to lose future samples."""
    try:
        fields = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return fields if isinstance(fields, dict) else None


def _look(s: Settings) -> None:
    """The owner-side look of the contacts thread: the model's machine's contacts, then the model's new
    notes versions against what the web showed the model. Neither ever raises."""
    contacts.watch(s)
    webnotes.watch(s)




class _ProcessMemory(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t), ("PrivateUsage", ctypes.c_size_t)]


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def _windows_process_memory(pid: int) -> Optional[dict]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        counters = _ProcessMemory()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return {"private_mib": counters.PrivateUsage / MIB,
                "working_set_mib": counters.WorkingSetSize / MIB}
    finally:
        kernel32.CloseHandle(handle)


def _windows_processor_seconds(pid: Optional[int]) -> Optional[dict]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.c_void_p] * 4

    def seconds(*times) -> float:
        return sum(t.value for t in times) / 1e7
    idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
    if not kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    total = seconds(kernel, user)
    out = {"total": total, "busy": total - seconds(idle), "process": None}
    handle = kernel32.OpenProcess(0x1000, False, pid) if pid else None
    if handle:
        try:
            made, ended, kernel, user = (ctypes.c_ulonglong() for _ in range(4))
            if kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in
                                                  (made, ended, kernel, user))):
                out["process"] = seconds(kernel, user)
        finally:
            kernel32.CloseHandle(handle)
    return out


def _windows_available_ram() -> Optional[float]:
    status = _MemoryStatus()
    status.dwLength = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return status.ullAvailPhys / MIB


def _windows_installed_ram() -> Optional[int]:
    kilobytes = ctypes.c_ulonglong()
    if ctypes.windll.kernel32.GetPhysicallyInstalledSystemMemory(ctypes.byref(kilobytes)):
        return kilobytes.value // 1024
    status = _MemoryStatus()
    status.dwLength = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return int(status.ullTotalPhys / MIB)




SPEED = ("tokens_per_second", "seconds_per_reply", "prompt_per_second", "cpu_busy_pct",
         "server_cpu_pct")
SLOWEST, SLOW = "slowest_tokens_per_second", f"replies_under_{SLOW_TOKENS_PER_SECOND}"
MEMORY = ("harness_private_mib", "harness_working_set_mib", "server_private_mib", "server_working_set_mib", "ram_available_mib", "gpu_used_mib",
          "qemu_private_mib", "qemu_working_set_mib")
FILES = ("db_mib", "wal_mib", "logs_mib", "vectors_mib", "chunks", "machine_disk_used_pct")
WORDS = {"tokens_per_second": "writing speed (tokens/s)", "seconds_per_reply": "seconds per reply",
         "prompt_per_second": "prompt reading speed (tokens/s)",
         "cpu_busy_pct": "the PC's processors busy (%)",
         "server_cpu_pct": "of that, the model server (%)",
         SLOWEST: "slowest reply (tokens/s)",
         SLOW: f"replies under {SLOW_TOKENS_PER_SECOND} tokens/s",
         "harness_private_mib": "harness private memory (MiB)",
         "harness_working_set_mib": "harness working set (MiB)",
         "server_private_mib": "model server private memory (MiB)",
         "server_working_set_mib": "model server working set (MiB)",
         "ram_available_mib": "RAM available on the PC (MiB)",
         "gpu_used_mib": "graphics card memory used (MiB)",
         "qemu_private_mib": "the model's machine's QEMU private memory (MiB)",
         "qemu_working_set_mib": "the model's machine's QEMU working set (MiB)",
         "db_mib": "life.db (MiB)", "logs_mib": "host logs (MiB)",
         "wal_mib": "life.db's write-ahead log (MiB)",
         "machine_disk_used_pct": "the model's machine's disk used (%)",
         "vectors_mib": "search vector file (MiB)",
         "chunks": "searchable passages (vectors are made from these)"}

COUNTS = ("outages", "restarts", "guard", "refused_calls")

SUMMARY_FIELDS = (
    *("ts", "sample_time", "harness_uptime_s", "sample_gap", "replies", "measured_replies"),
    *("replies_before_stop", "reply_origin_unknown", SLOWEST, SLOW),
    *SPEED,
    *MEMORY,
    *FILES,
    *COUNTS,
)




LARGEST, LATEST_TS = 1e18, 3e10
KINDS = frozenset((int, float))
_NOT_NUMBERS = {"sample_gap", "replies_before_stop", "reply_origin_unknown"}
NUMBERS = frozenset(SUMMARY_FIELDS) - _NOT_NUMBERS


def is_number(value: Any) -> bool:
    """A usable reading. Every recorded one is zero or more (NaN fails the comparison)."""
    return type(value) in KINDS and 0 <= value < LARGEST


def read_history(path: Path, fields: Collection[str] | None = None) -> tuple[list[dict], dict]:
    """The health lines in time order, the rotated file's first, and what was wrong with the log:
    `damaged` lines left out (broken, or with no usable time), exact `copies` left out, and
    `incomplete` lines kept without a field that held no usable number: unknown, never zero.
    `fields`: keep only these, so a long log is read a line at a time and never held whole."""
    out: list[dict] = []
    damaged = incomplete = 0
    for p in (path.with_name(path.name + ".1"), path):
        if not p.exists():
            continue
        with p.open(encoding="utf-8", errors="replace") as stream:
            for raw in stream:
                try:
                    line = json.loads(raw)
                except (ValueError, RecursionError):
                    damaged += bool(raw.strip())
                    continue
                if not isinstance(line, dict) or not (
                    is_number(line.get("ts")) and line["ts"] < LATEST_TS
                ):
                    damaged += 1
                    continue

                if unusable := [
                    k
                    for k, v in line.items()
                    if k in NUMBERS and not (type(v) in KINDS and 0 <= v < LARGEST)
                ]:
                    incomplete += 1
                    line = {k: v for k, v in line.items() if k not in unusable}
                out.append(line if fields is None else {k: line[k] for k in fields if k in line})
    out.sort(key=lambda line: line["ts"])
    kept = [line for n, line in enumerate(out) if not n or line != out[n - 1]]
    return kept, {
        "damaged": damaged,
        "copies": len(out) - len(kept),
        "incomplete": incomplete,
    }


def read_lines(path: Path) -> list[dict]:
    """Every usable health line, whole."""
    return read_history(path)[0]


def _median(lines: list[dict], key: str) -> Optional[float]:
    values = [line[key] for line in lines if is_number(line.get(key))]
    return statistics.median(values) if values else None


def _shown(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:,.1f}" if abs(value) < 100 else f"{value:,.0f}"


def _before_stop(line: dict) -> bool:

    legacy = line.get("harness_uptime_s") == 0 and line.get("replies")
    return bool(line.get("replies_before_stop", legacy))


def window_sample(line: dict) -> dict:
    """A start may report earlier replies. Keep its current PC readings in the time windows."""
    if not _before_stop(line) and not line.get("reply_origin_unknown"):
        return line
    return {
        key: value
        for key, value in line.items()
        if key not in ("tokens_per_second", "seconds_per_reply", SLOWEST, SLOW)
    }


def _speed_shown(value: float | None) -> str:
    if value is not None and value < SLOW_TOKENS_PER_SECOND == round(value, 1):
        return (
            f"<{SLOW_TOKENS_PER_SECOND}"
            if round(value, 6) == SLOW_TOKENS_PER_SECOND
            else str(round(value, 6))
        )
    return _shown(value)


def _slow_cell(lines: list[dict], key: str) -> str:
    values = [x[key] for x in lines if isinstance(x.get(key), (int, float))]
    if not values:
        return "-"
    if key == SLOW:
        return f"{sum(values):,}"
    least = min(values)
    if least == SLOW_TOKENS_PER_SECOND and any(x.get(SLOW) for x in lines):
        return f"<{SLOW_TOKENS_PER_SECOND}"
    return _speed_shown(least)


def _slow_detail(line: dict, zone: str) -> str:
    from .text import fmt_ts

    stamp = fmt_ts(line["ts"], zone)
    when = f"line of {stamp}"
    if _before_stop(line):
        when = f"replies from before the stop included in the line of {stamp}"
    elif line.get("reply_origin_unknown"):
        when = f"run unknown for the line of {stamp}"
    minimum = line.get(SLOWEST)
    speed = _speed_shown(minimum)
    if minimum == SLOW_TOKENS_PER_SECOND:

        speed = f"under {SLOW_TOKENS_PER_SECOND}"
    slowest = "not known" if minimum is None else f"{speed} tokens/s"
    return f"  {when}: {line[SLOW]:,} of {_base_count([line])}, the slowest {slowest}"


def _base_count(lines: list[dict]) -> str:
    if any("replies" not in x for x in lines):
        return "an unknown number"
    total = sum(x["replies"] for x in lines)
    if "measured_replies" not in lines[0]:
        return f"{total:,}"
    measured = sum(x["measured_replies"] for x in lines)
    return f"{measured:,} measured ({total - measured:,} without a speed)"


def _slow_lines(lines: list[dict], zone: str) -> list[str]:
    counted = [x for x in lines if type(x.get(SLOW)) is int]
    if not counted:
        return []
    slow = [x for x in counted if x[SLOW]]
    legacy = [x for x in counted if "measured_replies" not in x]
    current = [x for x in counted if "measured_replies" in x]
    out = []
    if any(_before_stop(line) for line in counted):
        out.append("Time windows exclude reply samples that include replies from before the stop.")
    if any(line.get("reply_origin_unknown") for line in counted):
        out.append("Time windows exclude reply samples whose run is unknown.")
    if legacy:
        out.append("Older lines use total replies (measured count unknown).")
    for group in (legacy, current):
        if group:
            out.append(
                f"Replies under {SLOW_TOKENS_PER_SECOND} tokens/s: "
                f"{sum(x[SLOW] for x in group):,} of {_base_count(group)}"
            )
    if current and legacy:
        out.append(f"Both groups combined: {sum(x[SLOW] for x in slow):,} slow replies")
    uncounted = len(lines) - len(counted)
    if uncounted:
        out[-1] += f" (not known for {uncounted:,} of the {len(lines):,} lines)"
    if len(slow) > SLOW_LINES_SHOWN:
        out[-1] += f", in {len(slow):,} lines; the newest {SLOW_LINES_SHOWN}"
    out[-1] += ":" if slow else "."
    return out + [_slow_detail(line, zone) for line in slow[-SLOW_LINES_SHOWN:]]


def _own_slow_lines(lines: list[dict], samples: list[dict], zone: str) -> list[str]:
    """Slow replies measured against what this run itself usually does, for a PC whose speed is
    not the one the fixed number stands for."""
    from .text import fmt_ts

    usual = _median(samples, "tokens_per_second")
    if not usual:
        return []
    limit = round(usual * OWN_SLOW_SHARE)
    slow = [x for x in lines if is_number(x.get(SLOWEST)) and x[SLOWEST] < limit]
    head = (f"The usual writing speed here is {usual:.0f} tokens/s. Lines with a reply under "
            f"{limit} tokens/s: {len(slow):,} of {len(lines):,}")
    head += f"; the newest {SLOW_LINES_SHOWN}:" if len(slow) > SLOW_LINES_SHOWN else ":" if slow else "."
    return [head] + [f"  line of {fmt_ts(x['ts'], zone)}: the slowest {_shown(x[SLOWEST])} tokens/s"
                     for x in slow[-SLOW_LINES_SHOWN:]]


def summary(lines: list[dict], zone: str = "UTC", own: bool = False) -> str:
    """The first hour against the last hour and the last 24 hours (medians; the slowest
    reply and the count of slow ones as they are), the slow replies, the growth of the files
    per day, and a line for each number that moved by more than CHANGE_WORTH_A_LINE between
    the first hour and the last. `zone`: the zone the lines' times are shown in. `own`: slow
    replies are measured against the run's usual speed, not SLOW_TOKENS_PER_SECOND."""
    if not lines:
        return "No health lines yet: they are written while the life runs."
    first_ts, last_ts = lines[0]["ts"], lines[-1]["ts"]
    samples = [window_sample(x) for x in lines]
    first = [x for x in samples if x["ts"] < first_ts + 3600]
    hour = [x for x in samples if x["ts"] > last_ts - 3600]
    day = [x for x in samples if x["ts"] > last_ts - 86400]
    days = (last_ts - first_ts) / 86400
    out = [f"{len(lines)} health lines over {days * 24:,.1f} hours",
           f"{'':48}{'first hour':>12}{'last hour':>12}{'last 24 h':>12}"]
    moved = []
    for key in SPEED + MEMORY:
        a, b, c = _median(first, key), _median(hour, key), _median(day, key)
        if a is None and b is None:
            continue
        shown = _speed_shown if key == "tokens_per_second" else _shown
        out.append(f"{WORDS[key]:48}{shown(a):>12}{shown(b):>12}{shown(c):>12}")
        if a and b is not None and abs(b - a) / abs(a) > CHANGE_WORTH_A_LINE:
            moved.append(
                f"{WORDS[key]}: {shown(a)} in the first hour, {shown(b)} in the "
                f"last hour ({(b - a) / abs(a):+.0%})"
            )
    for key in (SLOWEST,) if own else (SLOWEST, SLOW):
        cells = [_slow_cell(part, key) for part in (first, hour, day)]
        if cells != ["-", "-", "-"]:
            out.append(f"{WORDS[key]:48}" + "".join(f"{cell:>12}" for cell in cells))
    out += _own_slow_lines(lines, samples, zone) if own else _slow_lines(lines, zone)
    if days > 0:
        out.append("Growth per day:")
        for key in FILES:
            a, b = lines[0].get(key), lines[-1].get(key)
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                out.append(f"  {WORDS[key]}: {_shown(a)} to {_shown(b)}, "
                           f"{_shown((b - a) / days)} a day")
    totals = {k: sum(x.get(k, 0) for x in lines) for k in COUNTS}
    out.append(f"In all: {totals['outages']} outages, {totals['restarts']} restarts, "
               f"{totals['guard']} loop guard acts, {totals['refused_calls']} calls refused as not "
               f"fitting the tools' definitions")
    if any(x.get("sample_gap") or not totals.keys() <= x.keys() for x in lines):
        out.append("Health sampling has gaps. Totals include readable records only.")
    out += ["Moved by more than 20%:"] + [f"  {m}" for m in moved] if moved else \
        ["Nothing moved by more than 20% between the first hour and the last."]
    return "\n".join(out)





NOTES_RATE_HOURS = 24.0
NOTES_RATE_MIN_HOURS = 1.0
RUN_START_WITHIN = 60.0


def notes_size(db, before: Optional[float] = None) -> Optional[tuple[float, int, Optional[int]]]:
    """(when, characters, tokens or None) of the newest version of the model's notes, or of the
    newest one at `before` (the first one, when there was none yet). One version is read."""
    row = None
    if before is not None:
        row = db.execute("SELECT ts, text FROM notes_versions WHERE ts <= ? "
                         "ORDER BY id DESC LIMIT 1", (before,)).fetchone()
    if row is None:
        row = db.execute("SELECT ts, text FROM notes_versions ORDER BY id "
                         + ("DESC " if before is None else "") + "LIMIT 1").fetchone()
    if row is None:
        return None
    tokens = db.execute("SELECT tokens FROM notes_tokens WHERE sha256=?",
                        (hashlib.sha256(row[1].encode("utf-8")).hexdigest(),)).fetchone()
    return float(row[0]), len(row[1]), int(tokens[0]) if tokens else None


def run_start(line: dict) -> float | None:
    """When the harness run a line is from began, to about a second (its uptime is rounded)."""
    uptime = line.get("harness_uptime_s")
    return line["ts"] - uptime if is_number(uptime) else None


def runs(lines: list[dict]) -> list[list[float]]:
    """[start, last line] of each run of the harness the health lines tell of."""
    out: list[list[float]] = []
    for x in lines:
        start = run_start(x)
        if start is None:
            continue
        if out and abs(start - out[-1][0]) < RUN_START_WITHIN:
            out[-1][1] = x["ts"]
        else:
            out.append([start, x["ts"]])
    return out


def notes_line(s: Settings, db, lines: list[dict]) -> str:
    """The size of the model's notes against their caps, how fast they grew per hour the harness
    ran (NOTES_RATE_HOURS at most, from the health lines' runs: the minutes between a run's
    last line and its stop are not in it), and the running hours left to the first cap."""
    newest = notes_size(db)
    if newest is None:
        return "The model's notes: none saved yet."
    at, chars, tokens = newest
    out = f"The model's notes: {chars:,} of {s.notes_cap_chars:,} characters"
    if tokens is not None:
        out += f", {tokens:,} of {s.notes_max_tokens:,} tokens"
    if chars >= s.notes_cap_chars or (tokens or 0) >= s.notes_max_tokens:
        return out + ". A cap is reached."
    ran = runs(lines)
    if ran:
        ran[-1][1] = max(ran[-1][1], at)
    left, begin = NOTES_RATE_HOURS * 3600, None
    for start, end in reversed(ran):
        begin = max(start, end - left)
        left -= end - begin
        if left <= 0:
            break
    if begin is None:
        return out + ". How fast they grow: not known (no health lines)."
    then = notes_size(db, begin)
    begin = max(begin, then[0])
    hours = sum(max(0.0, end - max(start, begin)) for start, end in ran) / 3600
    if hours < NOTES_RATE_MIN_HOURS:
        return out + f". How fast they grow: too early to say ({hours:.1f} running hours)."
    grown = [(chars - then[1], s.notes_cap_chars - chars, "characters")]
    if tokens is not None and then[2] is not None:
        grown.append((tokens - then[2], s.notes_max_tokens - tokens, "tokens"))
    out += (". Growth over the last " + f"{hours:,.1f} running hours: "
            + ", ".join(f"{n / hours:+,.0f} {unit}" for n, _, unit in grown) + " an hour")
    if len(grown) < 2:
        return out + "; the hours left to a cap are not known (a size has no token count)."
    to_cap = [(room / (n / hours), unit) for n, room, unit in grown if n > 0]
    if not to_cap:
        return out + "; at that rate no cap is reached."
    first, unit = min(to_cap)
    return out + f"; at that rate the cap in {unit} is reached after {first:,.0f} more running hours."




REFUSALS_DAYS = 7



_NOT_RUN = (
    ("[not run: this context is ending", "not run: past the gate of the handover"),
    (
        "[not run: this call came after",
        "not run: past the first calls of the reply that reached the gate",
    ),
    ("[not run]", "not run: past the first calls of the reply that reached the gate"),
    ("[not run: the context had ended]", "not run: the context had ended"),
    ("[not run: this exact call", "not run: the same call again (loop guard)"),
    ("[not run: the reply was stopped]", "not run: the reply was stopped"),
    ("[not run: the reply was cut off", "not run: the reply was cut off at the room's end"),
    ("[not run: permission not granted]", "not run: permission not granted"),
    ("[not run: the running was ended", "not run: after the model's end tool"),
    ("end_context was not run: this context holds", "end_context: before the context may be ended"),
    ("end_context was not run: its text has", "end_context: text too long"),
)
_PROBLEM = (("is missing", "{arg} missing"), ("must", "{arg} not as defined"))


def refusal_kind(name: str, result: dict) -> Optional[str]:
    """What kind of call not run a tool run's recorded result was, in the owner's words, or
    None when it was carried out (or failed only as a tool can, such as a page not found),
    or was not run only because the model's machine (or the model's files) could not be reached: no rule
    the model ran into. Never the model's own words: an argument's value, or a tool name the model made up, is
    not repeated."""
    from .tools import UNREACHABLE, UNREACHABLE_FILES
    text = str(result.get("text") or "")
    if text in (UNREACHABLE.format(tool=name), UNREACHABLE_FILES.format(tool=name)):
        return None
    for start, kind in _NOT_RUN:
        if text.startswith(start):
            return kind
    if result.get("refused"):
        if text.startswith("there is no tool named"):
            return "a tool that does not exist"
        problem = text.split(" was not run: ", 1)[1] if " was not run: " in text else ""
        if problem.startswith("the arguments could not be read"):
            return f"{name}: arguments that could not be read"
        if problem.startswith("the arguments hold "):
            return f"{name}: arguments holding half of a character pair"
        if problem.startswith("there is no argument"):
            return f"{name}: an argument it does not take"
        if problem.startswith("the arguments must be"):
            return f"{name}: arguments not given as named values"
        if problem.startswith('"') and '"' in problem[1:]:
            arg = problem[1:problem.index('"', 1)]
            for word, said in _PROBLEM:
                if problem[len(arg) + 3:].startswith(word):
                    return f"{name}: " + said.format(arg=f'"{arg}"')
        return f"{name}: did not fit its definition"
    if result.get("is_error") and " was not run" in text.split(":", 1)[0]:


        return f"{name}: refused by the tool"
    return None


def refusals_by_day(s: Settings, days: int = REFUSALS_DAYS) -> str:
    """Calls not run, by kind, for each of the last `days` days that had any, in the zone the model's
    times are shown in, most first: a rule the model keeps running into stands out. Read from the
    life's own database, read only; "" when it cannot be read."""
    import sqlite3
    from .text import shown_day
    db_path = s.db_path
    if not db_path.is_file():
        return ""
    try:
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            rows = db.execute(
                "SELECT name, finished_ts, result FROM tool_runs WHERE "
                "finished_ts IS NOT NULL AND result IS NOT NULL"
            )
            by_day: dict[str, dict[str, int]] = {}
            for name, ts, result in rows:
                try:
                    kind = refusal_kind(name, json.loads(result))
                except (ValueError, TypeError, AttributeError):
                    continue
                if kind:
                    day = by_day.setdefault(shown_day(ts, s.shown_timezone), {})
                    day[kind] = day.get(kind, 0) + 1
                    if len(by_day) > days:
                        del by_day[min(by_day)]
        finally:
            db.close()
    except sqlite3.Error:
        return ""
    if not by_day:
        return "Calls not run: none."
    out = [f"Calls not run, by kind, for the last {min(days, len(by_day))} days that had any "
           f"(days in the zone the model's times are shown in; calls not run because the model's machine or "
           f"the model's files could not be reached are left out):"]
    for day in sorted(by_day)[-days:]:
        kinds = by_day[day]
        listed = "; ".join(f"{n} {kind}" for kind, n in
                           sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0])))
        out.append(f"  {day}: {sum(kinds.values())} in all: {listed}")
    return "\n".join(out)
