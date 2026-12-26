"""Starts and stops the local server, so the model can be unloaded while the owner
uses the PC. Fits the loop's `ModelServer` protocol.

The server only ever listens on 127.0.0.1, and only answers requests that carry
a key made at random for each start (the client gets it from `api_key`; it is
passed to the server through its environment, so it is never on a command
line, in a log or in the archive). On Windows the server is put in a job object
that ends it when the harness ends, however the harness ends, so a harness that
was killed never leaves a server holding the graphics card. Its output goes to
a log file on the host; when it fails to start, the error carries the end of
that log.

The server it starts is recorded in the life's data folder (process id and
creation time). Something already answering at the port is ended only when it
is that recorded process, still running our program: a leftover of this life.
Any other server there (another life's, a test's) is never touched, and the
start is refused (`ServerBusy`)."""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import httpx

from . import power
from .config import Settings
from .control import log_time, rotate

HOST = "127.0.0.1"
POLL_SECONDS = 0.5


HEALTH_TIMEOUT = httpx.Timeout(5.0, connect=0.5)
LOG_TAIL_LINES = 20
STALE_GONE_SECONDS = 15
NETSTAT_FIELDS = 5
MAX_PID = 0xFFFFFFFF
RECORD_FILE = "model-server.json"

OWN_FLAGS = {"--host", "--port", "-m", "--model", "--mmproj", "-c", "--ctx-size",
             "-np", "--parallel", "--context-shift", "--no-context-shift", "--jinja",
             "--chat-template", "--chat-template-file", "--api-key", "--api-key-file",
             "--image-max-tokens", "-ncmoe", "--n-cpu-moe", "-cmoe", "--cpu-moe",
             "--slot-save-path",


             "--lora", "--lora-scaled", "--lora-init-without-apply"}
API_KEY_VARIABLE = "LLAMA_API_KEY"


_NOT_STATE = {"--host", "--port", "--slot-save-path"}


class SlotFailed(RuntimeError):
    """The server refused or failed a slot request (save, restore, erase)."""




if sys.platform == "win32":
    _NEW_GROUP = subprocess.CREATE_NEW_PROCESS_GROUP
    _POLITE = signal.CTRL_BREAK_EVENT
else:
    _NEW_GROUP = 0
    _POLITE = signal.SIGTERM


class ServerFailed(RuntimeError):
    """The model server could not be started."""


class ServerBusy(ServerFailed):
    """Another model server, not one this life started, answers at the port."""


class LlamaServer:
    label = "llama-server"

    @property
    def whole_job(self) -> bool:
        """Whether everything the program started is ended with it, through its job."""
        return bool(self.s.strata_config)

    def __init__(self, settings: Settings):
        self.s = settings
        url = urlsplit(settings.server_url)
        if url.hostname != HOST:
            raise ValueError(f"server_url must use {HOST}; the server never listens elsewhere "
                             f"(it is {settings.server_url})")
        self.port = url.port or 80
        self.base_url = f"http://{HOST}:{self.port}"
        self.health_url = f"{self.base_url}/health"
        self.api_key: Optional[str] = None
        self._process_lock = threading.Lock()
        self._record_lock = threading.Lock()
        self._unresolved: tuple[int, int] | None = None
        self._proc: Optional[subprocess.Popen] = None
        self._winding: Optional[subprocess.Popen] = None
        self.started_at: Optional[float] = None


        self.lora_facts: Optional[dict] = None
        self.template_bytes: bytes | None = None
        self.model_facts: dict | None = None
        self._profile_digest: str | None = None
        self.locked_profile_digest: str | None = None
        self._log_start = 0
        self.record_path = settings.data_dir / RECORD_FILE

    def command(self) -> list[str]:
        """The command line, built from the settings. It never holds the key."""
        s = self.s
        clash = sorted({a.split("=")[0] for a in s.server_args} & OWN_FLAGS)
        if clash:
            raise ServerFailed(f"server_args must not contain {', '.join(clash)}: "
                               f"the harness sets those itself")
        for what, path in (("server_program", s.server_program), ("model_file", s.model_file),
                           ("vision_file", s.vision_file), ("lora_file", s.lora_file),
                           ("chat_template_file", s.chat_template_file)):
            if path is not None and not path.is_file():
                raise ServerFailed(f"{what}: no file at {path}")
        if s.strata_config is not None:
            if (
                s.server_args
                or s.lora_file
                or not s.chat_template_file
                or not s.strata_config.is_file()
            ):
                raise ServerFailed(
                    "Strata needs a profile and chat template, without llama-server flags or LoRA"
                )
            from .model_state import state_dir

            return [
                str(s.server_program),
                "-I",
                "-B",
                "-S",
                str(Path(__file__).with_name("strata_host.py")),
                str(s.strata_config),
                str(s.chat_template_file),
                str(s.model_file),
                str(s.vision_file or ""),
                s.model,
                str(s.context_tokens),
                str(s.image_max_tokens or 0),
                s.thinking_stop_line,
                "--port",
                str(self.port),
            ] + (["--slot-save-path", str(state_dir(s))] if s.save_model_state else [])
        cmd = [str(s.server_program), "-m", str(s.model_file)]
        if s.vision_file is not None:
            cmd += ["--mmproj", str(s.vision_file)]
        cmd += self.lora()[0]
        cmd += ["-c", str(s.context_tokens), "--host", HOST, "--port", str(self.port),
                "--jinja", "--no-context-shift", "-np", "1"]

        if s.chat_template_file is not None:
            cmd += ["--chat-template-file", str(s.chat_template_file)]
        if s.image_max_tokens is not None and s.vision_file is not None:
            cmd += ["--image-max-tokens", str(s.image_max_tokens)]
        if s.save_model_state:


            from .model_state import state_dir
            cmd += ["--slot-save-path", str(state_dir(s))]
        if sys.platform == "win32":
            cmd += ["-ncmoe", str(s.moe_layers_in_ram)]
        return cmd + list(s.server_args)

    def lora(self) -> tuple[list[str], Optional[str]]:
        """The add-on's arguments (Settings.lora_file, lora_scale), and the folder the server
        must be started in for them (None: the harness's own, as always). No lora_file: none.
        At scale 1 it is `--lora <file>`. Any other scale is `--lora-scaled FILE:SCALE`, which
        llama-server reads by splitting at ":" (and a list at ","), so a drive's colon cannot
        be in it: the file is named from its drive's root folder (\\llm\\...), and the server
        is started in that root folder. Raises ServerFailed for what cannot be passed."""
        s = self.s
        if s.lora_file is None:
            if s.lora_scale != 1.0:
                raise ServerFailed(f"lora_scale is {s.lora_scale:g} but there is no lora_file; "
                                   f"take lora_scale out, or name the add-on in lora_file")
            return [], None
        scale = float(s.lora_scale)
        if not math.isfinite(scale):
            raise ServerFailed(f"lora_scale must be a number; it is {s.lora_scale!r}")
        path = str(s.lora_file)
        if "," in path:
            raise ServerFailed(f"lora_file: llama-server reads a list of add-ons split at commas, "
                               f"so a file whose path holds one cannot be given to it ({path})")
        if scale == 1.0:
            return ["--lora", path], None
        drive, rest = os.path.splitdrive(path)
        if ":" in rest or drive.startswith(("\\\\", "//")) or not rest.startswith(("\\", "/")):
            raise ServerFailed(f"lora_file: with lora_scale {scale:g} the add-on must be named by "
                               f"a whole path on a drive, with no other colon ({path})")
        return ["--lora-scaled", f"{rest}:{scale:g}"], (drive + os.sep if drive else None)

    def take_model_facts(self) -> None:
        """A missing start sample rules out saved states, without blocking the server."""
        from .model_state import NotKept, model_facts

        try:
            self.model_facts = model_facts(self.s)
        except (OSError, NotKept):
            self.model_facts = {}

    def take_template_facts(self) -> None:
        """Keep the exact bytes for saved states, including the file's line endings."""
        self.template_bytes = None
        if self.s.chat_template_file is not None:
            try:
                self.template_bytes = self.s.chat_template_file.read_bytes()
            except OSError as e:
                raise ServerFailed(f"chat_template_file could not be read: {e}") from e

    def take_lora_facts(self) -> None:
        """(Settings.lora_file) The add-on's name, size, modification time and sha256, read
        once just before the server is started, so that they are what it loads. The saved
        state's record (model_state) and each reply's stamp (local_client) use these, never
        the file as it is later: llama-server reads the add-on whole at its start and lets go
        of the file, which can then be written again while the server runs. None without
        lora_file. Raises ServerFailed when the file cannot be read, or changes as it is."""
        self.lora_facts = None
        path = self.s.lora_file
        if path is None:
            return
        from .model_state import checksum
        try:
            st = path.stat()
            digest = checksum(path)
            after = path.stat()
        except OSError as e:
            raise ServerFailed(f"lora_file could not be read: {e}") from e
        if (st.st_size, st.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ServerFailed(f"lora_file changed while it was read ({path})")
        self.lora_facts = {"lora_file": path.name, "lora_bytes": st.st_size,
                           "lora_mtime_ns": st.st_mtime_ns, "lora_sha256": digest}

    def lora_unchanged(self) -> bool:
        """The add-on file still has the size and time it had when its facts were taken
        (True without one)."""
        facts, path = self.lora_facts, self.s.lora_file
        if facts is None or path is None:
            return True
        try:
            st = path.stat()
        except OSError:
            return False
        return (st.st_size, st.st_mtime_ns) == (facts["lora_bytes"], facts["lora_mtime_ns"])

    def state_args(self) -> list[str]:
        """The command line as far as it shapes the computed state the server holds:
        without the program (its build is matched instead), the host, the port and the
        folder of saved states."""
        cmd, out, skip = self.command()[1:], [], False
        if self.s.strata_config is not None:
            digest = hashlib.sha256(self.s.strata_config.read_bytes()).hexdigest()
            if digest != self._profile_digest:
                raise SlotFailed("Strata profile changed since the server started")
            out.append(digest)
        for a in cmd:
            if skip:
                skip = False
                continue
            if a.split("=")[0] in _NOT_STATE:
                skip = "=" not in a
                continue
            out.append(a)
        return out

    def build_info(self, timeout: float) -> Optional[str]:
        """Read the build and confirm the template before saving or loading a slot."""
        try:
            r = httpx.get(
                f"{self.base_url}/props",
                headers=self._key_header(),
                timeout=httpx.Timeout(timeout, connect=min(timeout, 0.5)),
            )
            if r.status_code != 200:
                return None
            props = r.json()
            template = getattr(self, "template_bytes", None)
            if template is not None:
                from .local_client import same_template

                if not same_template(props.get("chat_template"), template.decode("utf-8")):
                    raise SlotFailed("the server did not confirm its chat template")
            return str(props.get("build_info") or "") or None
        except (httpx.HTTPError, ValueError, AttributeError):
            return None

    def slot(self, action: str, timeout: float, filename: Optional[str] = None) -> dict:
        """One slot request (save, restore or erase) to the running server, waited for
        at most `timeout` seconds. Raises SlotFailed with the server's own words, or
        httpx's error (a timeout among them)."""
        r = httpx.post(
            f"{self.base_url}/slots/0",
            params={"action": action},
            json={"filename": filename} if filename else {},
            headers=self._key_header(),
            timeout=httpx.Timeout(timeout, connect=min(timeout, 0.5)),
        )
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code != 200 or not isinstance(body, dict):
            error = body.get("error") if isinstance(body, dict) else None
            words = error.get("message") if isinstance(error, dict) else error
            raise SlotFailed(f"the server answered {action} with {r.status_code}"
                             + (f": {words}" if words else ""))
        return body

    def slot_takes_lora(self, timeout: float) -> None:
        """(Settings.lora_file) One request of one token, made just before a saved state is
        loaded into a server just started with an add-on (model_state.restore). llama-server
        (b13171) marks each slot with the add-ons of the last request it ran; a slot just
        started is marked with none, and the first request (which carries the server's own
        add-on) then finds the marks different and throws away what the slot holds: a state
        loaded at that moment was never reused (measured: 0 of
        7,140 tokens reused without this request, 7,119 with it). The add-on is the server's
        own (no add-on is named in the request), so the slot is marked with exactly what the
        server was started with. Its context is replaced by the load that follows. Raises
        SlotFailed, or httpx's error."""
        r = httpx.post(f"{self.base_url}/completion",
                       json={"prompt": "\n", "n_predict": 1, "temperature": 0.0},
                       headers=self._key_header(), timeout=httpx.Timeout(timeout, connect=0.5))
        if r.status_code != 200:
            raise SlotFailed(f"the server answered the add-on's request with {r.status_code}")

    def _key_header(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}



    def check_port(self) -> None:
        """Require a free port and a resolved previous owner before launching."""
        answering = self._health() is not None
        owner = self._recorded_owner()


        if self._unresolved is not None and self._unresolved != owner:
            self._require_exit(*self._unresolved)
        self._unresolved = owner
        if answering:
            if owner is None:
                raise ServerBusy(
                    f"another model server is already running on port {self.port}; "
                    f"stop it first, or stop the other life. (Nothing was ended.)"
                )
            self._end_own_leftover(*owner)
        elif owner is not None:
            self._require_exit(*owner)
        self._unresolved = None

    def _start_profile_digest(self) -> str:
        try:
            digest = hashlib.sha256(self.s.strata_config.read_bytes()).hexdigest()
        except OSError:
            if self.s.lock_settings:
                raise ServerFailed("Cannot read the locked Strata profile.") from None
            raise
        if self.s.lock_settings and digest != self.locked_profile_digest:
            raise ServerFailed("The Strata profile differs from the locked settings.")
        return digest

    def new_key(self) -> str:
        return secrets.token_hex(32)

    def start_seconds(self) -> float:
        return self.s.server_start_timeout_seconds

    def _tied(self) -> dict:
        """What else start_tied is told."""
        return {}

    def _programs(self) -> list:
        return [self.s.server_program.absolute()]

    def _launch_environment(self, key: str) -> dict[str, str]:
        if self.s.strata_config is None:
            return dict(os.environ, **{API_KEY_VARIABLE: key})
        self._profile_digest = self._start_profile_digest()
        env = {
            k: v for k, v in os.environ.items() if not k.upper().startswith(("STRATA_", "LLAMA_"))
        }
        env["STRATA_API_KEY"] = key
        env["STRATA_OWNER_ATTEST_KEY"] = secrets.token_hex(32)
        env["HARNESS_STRATA_DIGEST"] = self._profile_digest
        env["STRATA_KEEP_LEFTOVERS"] = "1"
        env["STRATA_TOOL_MARKUP_RETRY"] = "0"
        env["STRATA_KEEP_EMPTY_TURNS"] = "1"
        return env

    def start(self) -> None:
        """Launch the server and wait until it says it is ready. A server this
        life started and left from an earlier run is ended first; any other
        server at the port is left alone, and the start is refused."""
        if self.running():
            return
        cmd = self.command()
        label = "Strata" if self.s.strata_config else self.label
        cwd = self.lora()[1]
        self.check_port()
        log_path = self.s.server_log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if self.s.save_model_state:
            from .model_state import state_dir
            state_dir(self.s).mkdir(parents=True, exist_ok=True)
            self.take_model_facts()
        rotate(log_path, self.s.log_max_bytes)
        self.take_lora_facts()
        self.take_template_facts()
        key = self.new_key()
        env = self._launch_environment(key)
        with open(log_path, "ab") as log:
            log.write(f"\n=== started {log_time()}: "
                      f"{subprocess.list2cmdline(cmd)}"
                      f"{f' (in {cwd})' if cwd else ''}\n".encode())
            log.flush()
            self._log_start = log.tell()







            from .world.shell import start_tied
            try:
                stdin = subprocess.PIPE if self.s.strata_config else subprocess.DEVNULL
                proc = start_tied(
                    cmd,
                    stdin=stdin,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=_NEW_GROUP
                    | (getattr(subprocess, "CREATE_NO_WINDOW", 0) if self.s.strata_config else 0),
                    env=env,
                    **({"cwd": cwd} if cwd else {}),
                    **self._tied(),
                )
            except OSError as e:
                raise ServerFailed(f"{label} could not be started: {e}") from e
        with self._process_lock:
            self._proc = proc
        self.api_key = key
        self.started_at = time.time()
        with self._record_lock:
            if self._proc is not proc:
                raise ServerFailed(f"{label} was stopped while it was starting")
            self._write_record(proc.pid)
        deadline = time.monotonic() + self.start_seconds()
        while self._health() != 200:
            if self._proc is not proc:

                raise ServerFailed(f"{label} was stopped while it was starting")
            code = proc.poll()
            if code is not None:
                self._retire(proc)
                raise ServerFailed(
                    f"{label} ended while starting (exit code {code}).{self._tail()}"
                )
            if time.monotonic() > deadline:
                self.stop()
                raise ServerFailed(
                    f"{label} was not ready after "
                    f"{self.start_seconds():g} seconds."
                    f"{self._tail()}"
                )
            time.sleep(POLL_SECONDS)
        if not self.lora_unchanged():

            self.stop()
            raise ServerFailed(f"lora_file was written again while the server started "
                               f"({self.s.lora_file})")

    def stop(self, at_once: bool = False) -> None:
        """Ask the server to end, wait, then end it by force; `at_once` (a server
        already judged hung, or suspended): by force at once. Safe to call twice,
        and from another thread while it starts (the start then fails)."""


        with self._process_lock:
            proc = self._proc
            if proc is not None:
                self._winding = proc
                self._proc = None
            elif at_once:
                proc = self._winding
        if proc is None:
            return

        def force_exit():
            if self.whole_job and sys.platform == "win32":
                from .world.shell import _kill

                _kill(proc)
            else:
                proc.kill()

        if proc.poll() is None:
            if at_once:
                force_exit()
                proc.wait()
            else:
                try:
                    if self.s.strata_config and proc.stdin is not None:
                        proc.stdin.close()
                    else:
                        proc.send_signal(_POLITE)
                except OSError:
                    force_exit()
                try:
                    proc.wait(self.s.server_stop_timeout_seconds)
                except subprocess.TimeoutExpired:
                    force_exit()
                    proc.wait()

        self._retire(proc)

    def running(self) -> bool:
        return self.process_id() is not None

    def process_id(self) -> Optional[int]:
        """The running server's process, for the health lines."""
        proc = self._proc
        return proc.pid if proc is not None and proc.poll() is None else None



    def _retire(self, proc: subprocess.Popen) -> None:
        """Forget an exited process without deleting its successor's record."""
        if self.whole_job and sys.platform == "win32":
            from .world.shell import _kill

            _kill(proc)
            if proc.stdin is not None:
                proc.stdin.close()


        with self._record_lock:
            with self._process_lock:
                if self._winding is proc:
                    self._winding = None
                elif self._proc is proc:
                    self._proc = None
                else:
                    return
                if self._proc is not None:
                    return
            self.record_path.unlink(missing_ok=True)

    def _health(self) -> Optional[int]:
        """The status /health answers with, or None if nothing answers. llama-server
        answers 503 while it loads the model and 200 once it is ready."""
        try:
            return httpx.get(self.health_url, timeout=HEALTH_TIMEOUT).status_code
        except httpx.HTTPError:
            return None

    def _write_record(self, pid: int) -> None:
        """The record, written whole (a temporary file, then replaced, as
        power.write_record does): a crash mid-write never leaves half a record."""
        power.write_record(self.record_path, pid)

    def _recorded_owner(self) -> tuple[int, int] | None:
        try:
            record = json.loads(self.record_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            record = None
        pid = record.get("pid") if isinstance(record, dict) else None
        if type(pid) is not int or not 0 < pid <= MAX_PID or not power.identified(record):
            raise ServerBusy("The previous model server's record could not be verified.")
        return pid, record["created"]

    @staticmethod
    def _require_exit(pid: int, created: int) -> None:
        """A silent port proves nothing. Check for exit or a verified reuse of the id."""
        who, known = power._looked_at(pid)
        if not known or (who is not None and (not who[0] or who[0] == created)):
            raise ServerFailed(f"Exit of the previous model server (process {pid}) is unconfirmed.")

    def _end_own_leftover(self, pid: int, created: int) -> None:
        """End only the recorded process, still running our program and listening."""
        programs = self._programs()
        if not power.is_ours(pid, created, programs) or _listening_pid(self.port) != pid:
            raise ServerBusy(
                f"The server on port {self.port} could not be verified. Nothing was ended."
            )


        outcome = power.end_process(pid, created, programs)
        if outcome in ("gone", "not ours"):
            raise ServerBusy(f"The server on port {self.port} changed. Nothing was ended.")
        if outcome != "ended":
            raise ServerFailed(f"The server on port {self.port} (process {pid}): {outcome}")
        deadline = time.monotonic() + STALE_GONE_SECONDS
        while self._health() is not None:
            if time.monotonic() > deadline:
                raise ServerFailed(f"a server this life left running (process {pid}) still "
                                   f"answers at {self.health_url}")
            time.sleep(POLL_SECONDS)
        self.record_path.unlink(missing_ok=True)

    def _tail(self) -> str:
        """The end of what the server wrote since this start."""
        try:
            with open(self.s.server_log_path, "rb") as f:
                f.seek(self._log_start)
                text = f.read().decode("utf-8", "replace")
        except OSError:
            return ""
        lines = text.strip().splitlines()[-LOG_TAIL_LINES:]
        if not lines:
            return f" It wrote nothing to {self.s.server_log_path}."
        return f" The end of its log ({self.s.server_log_path}):\n" + "\n".join(lines)


def _listening_pid(port: int) -> Optional[int]:
    """The process listening on 127.0.0.1:port (Windows: read from netstat)."""
    if sys.platform != "win32":
        from .unix_runtime import listening_pid

        return listening_pid(port)
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    listeners = set()
    for line in result.stdout.splitlines():
        parts = line.split()
        if (
            len(parts) >= NETSTAT_FIELDS - 1
            and parts[0] == "TCP"
            and parts[1] in (f"{HOST}:{port}", f"0.0.0.0:{port}")
            and parts[3] == "LISTENING"
        ):
            if len(parts) != NETSTAT_FIELDS or not parts[4].isdecimal():
                return None
            listeners.add(int(parts[4]))
    return listeners.pop() if len(listeners) == 1 else None


class _KillOnClose:
    """A Windows job object that ends every process in it when its last handle
    closes, which happens when the harness process ends in any way. With a name another
    program of this user can end it too (power.end_job)."""

    def __init__(self, name: str | None = None) -> None:
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic),
                        ("IoInfo", ctypes.c_uint64 * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                     ctypes.c_void_p, wintypes.DWORD]
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self._kernel32 = kernel32
        self.handle = kernel32.CreateJobObjectW(None, name)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObject failed")
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel32.SetInformationJobObject(self.handle, 9,
                                                ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")

    def add(self, proc: subprocess.Popen) -> None:
        import ctypes
        if not self._kernel32.AssignProcessToJobObject(self.handle, int(proc._handle)):
            raise ServerFailed(f"the server could not be tied to the harness "
                               f"(AssignProcessToJobObject: error {ctypes.get_last_error()})")
