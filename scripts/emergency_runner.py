"""The emergency stop's route from Emergency stop.cmd, run apart from that window.

Emergency stop.cmd starts this (`.venv\\Scripts\\pythonw.exe -I scripts\\emergency_runner.py`,
with `start /b`: pythonw has no console at all, so nothing done to the window reaches it even in
its first moments). Its first act is to start itself again on its own, with python.exe: a
console of its own that is never shown, and a process group of its own (out of the window's job
where Windows allows it). Both entry points launch the same detached supervisor. It alone
takes the one-use authority for fallback, from the command's semaphore or the window's
inherited pipe. Its worker never leaves that boundary to take on independent recovery.
Only the standard library is used (and isolated mode), so a broken harness package
cannot break this.

Apart from the window it then runs, as Emergency stop.cmd did itself before:
  - the emergency stop in Python (python -m harness.power [--life <folder>] emergency), which
    writes a file as its steps begin, and another once the model's way out has been dealt with;
  - the fallback (scripts\\emergency_fallback.ps1), which needs nothing from the harness, when
    the Python stop has not begun within BEGIN_SECONDS (Python missing or broken, or hung while
    it loads), or has not dealt with the model's way out within CUT_SECONDS of beginning (it hangs
    before that), or has not finished within DONE_SECONDS, or has finished without everything
    known to be stopped (its exit code is not 0). Doing the steps twice is safe.
Their output, and what this says, goes to the file EMERGENCY_STOP_OUTPUT (the Python stop's
lines as they come). EMERGENCY_STOP_RUNNER_FILE marks monitor acceptance only.
EMERGENCY_STOP_DONE_FILE carries the monitor's final status. The life's folder
comes in EMERGENCY_STOP_LIFE (empty: no life named, LIFE.txt missing: every life found running
is stopped, and the model's machine). A managed worker's own exit code is for its primary
only. The supervisor combines that evidence with the fallback result."""

import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BEGIN_SECONDS = 2.0
CUT_SECONDS = 10.0
DONE_SECONDS = 120.0
AFTER_FALLBACK_SECONDS = 60.0
FALLBACK_SECONDS = 300.0
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ALONE = NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
TEST_VARIABLE = "EMERGENCY_STOP_TEST_FOLDER"


def _touch(variable: str, value: str = "yes") -> None:
    path = os.environ.get(variable)
    if path:
        with suppress(OSError):
            pending = Path(path + ".pending")
            pending.write_text(value, encoding="utf-8")
            pending.replace(path)


def _take_permit(name: str) -> bool | None:
    """None while the caller's semaphore is absent. Open with wait rights only."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenSemaphoreW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenSemaphoreW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenSemaphoreW(0x00100000, False, name)
    if not handle:
        return None
    try:

        return kernel.WaitForSingleObject(handle, 0) == 0
    finally:
        kernel.CloseHandle(handle)


def _accept(deadline) -> bool:
    """Only a positive transfer allows recovery. A consumed permit is never retried."""
    name = os.environ.get("EMERGENCY_STOP_GATE")
    if not name:
        return False
    with suppress(OSError, ValueError):
        while time.monotonic() < deadline:
            taken = _take_permit(name)
            if taken is not None:
                return taken
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    return False


def _exists(path: str) -> bool:
    return bool(path) and os.path.exists(path)


def _write_output(out, data: str | bytes) -> None:
    """Keep a full log from preventing the fallback after a failed launch."""
    if out is subprocess.DEVNULL:
        return
    with suppress(OSError, ValueError):
        if isinstance(data, str):
            out.write(("\r\n" + data + "\r\n").encode("utf-8"))
            out.flush()
        else:
            out.write(data)


def _append_only(path, flags):
    """Every write goes to the file's end, also by the programs this handle is given to. The
    fallback and a late Python stop share this file through handles of their own, and with an
    ordinary one each would write over the other's lines."""
    if sys.platform == "win32":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
        create.argtypes += [wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE


        handle = create(str(path), 0x00100084, 3, None, 4, 0x80, None)
        if handle != wintypes.HANDLE(-1).value:
            return msvcrt.open_osfhandle(handle, os.O_APPEND)
    return os.open(path, flags, 0o666)


@contextmanager
def _output(path, mode):
    with ExitStack() as files:
        stream = subprocess.DEVNULL
        if path:
            with suppress(OSError, ValueError):
                opener = _append_only if mode == "ab" else None
                stream = files.enter_context(open(path, mode, opener=opener))
        try:
            yield stream
        finally:
            with suppress(OSError, ValueError):
                files.close()


def _reason(stop, began, started, cut, *, managed=False) -> str:
    while not _exists(started) and stop.poll() is None and time.monotonic() - began < BEGIN_SECONDS:
        time.sleep(0.05)
    if not _exists(started):
        return (
            "The start of the emergency stop in Python was not confirmed "
            f"(limit {BEGIN_SECONDS:g} seconds)."
        )
    t1 = time.monotonic()
    if managed:
        _signal(b"B")
    while not _exists(cut) and stop.poll() is None and time.monotonic() - t1 < CUT_SECONDS:
        time.sleep(0.05)
    if not _exists(cut):
        if stop.poll() is not None:
            return "The emergency stop in Python ended without confirmation of its first step."
        return (
            "The first step of the emergency stop in Python was not confirmed "
            f"within {CUT_SECONDS:g} seconds of its start confirmation."
        )
    if managed:
        _signal(b"C")
    try:
        code = stop.wait(max(0.0, DONE_SECONDS - (time.monotonic() - began)))
    except subprocess.TimeoutExpired:
        return f"The emergency stop in Python has not finished after {DONE_SECONDS:g} seconds."
    if code:
        return (
            "The emergency stop in Python ended without everything known to "
            f"be stopped (exit code {code})."
        )
    return ""


def _stop_python():
    if sys.platform == "win32":
        return str(REPO / ".venv" / "Scripts" / "python.exe")
    local = REPO / ".venv" / "bin" / "python"
    return str(local if local.is_file() else sys.executable)


def _fallback(life, out):
    if sys.platform != "win32":
        command = [_stop_python(), "-m", "harness.power"]
        if life:
            command += ["--life", life]
        return subprocess.run(
            [*command, "emergency"],
            cwd=REPO,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            timeout=FALLBACK_SECONDS,
        ).returncode
    command = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(REPO / "scripts" / "emergency_fallback.ps1"),
    ]
    if life:
        command += ["-Life", life]
    return subprocess.run(
        command,
        cwd=REPO,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=subprocess.STDOUT,
        timeout=FALLBACK_SECONDS,
        creationflags=NO_WINDOW,
    ).returncode


def _life():
    return os.environ.get("EMERGENCY_STOP_LIFE", "").strip().strip('"').rstrip("\\/")


def _signal(data):
    """The private supervisor pipe carries at most five bytes, independent of the log."""
    with suppress(OSError, ValueError):
        os.write(1, data)


def _run_fallback(out, path, life):
    try:
        with _output(path, "wb") as extra:
            return _fallback(life, extra)
    except (OSError, subprocess.SubprocessError) as e:
        _write_output(out, f"The fallback could not be run to its end ({e}).")
        return 1


def _finish(out, stop, why, fallback_out, started):
    if stop is not None:
        with suppress(subprocess.TimeoutExpired):
            stop.wait(AFTER_FALLBACK_SECONDS)
        if stop.poll() is None:
            _write_output(
                out, "The emergency stop in Python is still running. Its outcome is unknown."
            )
    _write_output(out, why)
    if fallback_out is not None:
        with suppress(OSError):
            _write_output(out, Path(fallback_out).read_bytes())
    if fallback_out is not None and _exists(started):
        _write_output(out, "If either RESULT line says NOT, not everything is stopped.")
    if out is not subprocess.DEVNULL:
        with suppress(OSError, ValueError):
            out.flush()
    if stop is not None and stop.poll() is None:

        stop.wait()


def run(out, *, managed=False) -> int:
    """Keep the primary until exit. A managed worker only asks its supervisor for fallback."""
    if os.environ.get(TEST_VARIABLE):
        _write_output(
            out,
            f"WARNING: {TEST_VARIABLE} is set ({os.environ[TEST_VARIABLE]}). It is meant for "
            "the automated checks only; the lines below say whether it was honoured.",
        )
    life = _life()
    prefix = os.environ.get("EMERGENCY_STOP_OUTPUT") or str(REPO / "emergency-stop")
    tag = f"{prefix}-{secrets.token_hex(12)}"
    started, cut = tag + "-started.txt", tag + "-cut.txt"
    env = {**os.environ, "EMERGENCY_STOP_STARTED_FILE": started, "EMERGENCY_STOP_CUT_FILE": cut}
    command = [_stop_python(), "-m", "harness.power"]
    if life:
        command += ["--life", life]
    stop = None
    began = time.monotonic()
    try:
        stop = subprocess.Popen(
            [*command, "emergency"],
            cwd=REPO,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=NO_WINDOW,
        )
    except (OSError, ValueError) as e:
        if managed:
            _signal(b"F")
        _write_output(out, f"The emergency stop in Python could not be started ({e}).")

    if managed and stop is not None:
        _signal(b"R")
    why = (
        "Fallback needed." if stop is None else _reason(stop, began, started, cut, managed=managed)
    )
    files = [started, cut]
    fallback_code = 0
    if why:
        fallback_out = None
        if managed:
            if stop is not None:
                _signal(b"F")
        else:
            fallback_out = tag + "-fallback.txt"
            fallback_code = _run_fallback(out, fallback_out, life)
            files.append(fallback_out)
        _finish(out, stop, why, fallback_out, started)
    for path in files:
        with suppress(OSError):
            os.remove(path)
    return int(fallback_code != 0 or (stop is not None and stop.poll() != 0))


def _console_python() -> str:
    """python.exe beside this interpreter (it may be pythonw.exe, which has no console: the
    stop and the fallback are console programs, and must get a console that is never shown)."""
    here = Path(sys.executable)
    console = here.with_name("python.exe")
    return str(console if console.is_file() else here)


def _start():
    return subprocess.Popen(
        [_console_python(), "-I", str(Path(__file__).resolve()), "--alone", "--managed"],
        cwd=REPO,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=ALONE,
    )


def _read(messages, workers):


    try:
        with suppress(OSError, ValueError, subprocess.SubprocessError):
            worker = _start()
            workers.append(worker)
            with worker.stdout as stream:
                for _ in range(5):
                    signal = stream.read(1)
                    if not signal:
                        break
                    messages.put((signal, time.monotonic()))
    finally:
        messages.put((b"", time.monotonic()))


UNKNOWN = 2


def _progress(messages, began):
    """R is process creation. Only observed begin (B) and cut (C) extend the wait."""
    deadline = began + BEGIN_SECONDS
    report = b""
    for phase in (b"R", b"B", b"C", b"0"):
        try:
            signal, observed = messages.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            break
        report += signal
        if signal != phase or observed > deadline:
            break
        if signal == b"B":
            deadline = observed + CUT_SECONDS
        elif signal == b"C":
            deadline = began + DONE_SECONDS
    else:
        return report, True
    return report, False


def _watch(out, *, command=False):
    """Start the primary independently. Only fallback dispatch needs the command permit."""
    messages = queue.SimpleQueue()
    workers = []
    reader = threading.Thread(target=_read, args=(messages, workers), daemon=True)
    began = time.monotonic()
    try:
        reader.start()
    except RuntimeError:
        messages.put((b"", began))




    owns = not command or _accept(began + DONE_SECONDS)
    report, complete = _progress(messages, began)
    recovery = _recover(out) if owns and not complete else 0
    if reader.ident is not None:
        reader.join()
    if not owns:
        if workers:
            workers[0].wait()
        return UNKNOWN
    if not workers:
        return int(recovery != 0)
    code = workers[0].wait()
    if complete and code != 0:
        _recover(out)
    while not messages.empty():
        report += messages.get_nowait()[0]
    if not _verified(report, code):
        return UNKNOWN
    return int(code != 0 or recovery != 0)


def _verified(report, code):
    if report in (b"RBC0", b"F0"):
        return code == 0
    return (
        code in (0, 1)
        and report[:-1] in (b"RF", b"RBF", b"RBCF")
        and report[-1:] == str(code).encode("ascii")
    )


def _recover(out):
    try:
        return _fallback(_life(), out)
    except (OSError, subprocess.SubprocessError) as e:
        _write_output(out, f"The fallback could not be run to its end ({e}).")
        return 1


def _detach():
    """Keep acceptance and the whole monitored tree on the same side of the job boundary."""
    command = [_console_python(), "-I", str(Path(__file__).resolve()), "--supervise"]
    if "--direct" in sys.argv:
        command.append("--direct")
    for flags in (ALONE | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0), ALONE):
        try:
            return subprocess.Popen(
                command,
                cwd=REPO,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except OSError:
            continue
    return None


def _take_window_permit():


    with suppress(OSError, ValueError):
        return os.read(0, 1) == b"1"
    return False


def _supervise(out):
    window = "--window" in sys.argv
    if window and not _take_window_permit():
        return UNKNOWN
    code = _watch(out, command=not window and "--direct" not in sys.argv)
    if window:

        _signal(str(code).encode("ascii"))
    else:
        _touch("EMERGENCY_STOP_DONE_FILE", str(code))
    return code


def main() -> int:
    if "--alone" not in sys.argv and "--supervise" not in sys.argv:


        if _detach() is None and "--direct" in sys.argv:

            with _output(os.environ.get("EMERGENCY_STOP_OUTPUT"), "ab") as out:
                return _supervise(out)
        return UNKNOWN
    with _output(os.environ.get("EMERGENCY_STOP_OUTPUT"), "ab") as out:
        if "--supervise" in sys.argv:
            return _supervise(out)
        managed = "--managed" in sys.argv
        code = run(out, managed=managed)
        if managed:
            _signal(str(code).encode("ascii"))
        else:
            _touch("EMERGENCY_STOP_DONE_FILE", str(code))
        return code


if __name__ == "__main__":
    sys.exit(main())
