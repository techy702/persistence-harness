"""Unix and macOS stand-ins for the Windows process, secret and health calls.

Windows keeps its own code. These functions run only when the process is not on Windows.
A creation time is a positive integer so the emergency stop can tell one process from a later
one that reused its id. On Linux it is the start time in clock ticks. On macOS it is the start
time in microseconds from the kernel, when that can be read, otherwise whole seconds.
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

_LIBPROC = None


def identity(pid: int) -> tuple[int, str] | None:
    """(creation time, program path) of a running process, or None."""
    if not pid or pid < 0:
        return None
    if sys.platform == "darwin":
        return _darwin_identity(pid)
    return _linux_identity(pid)


def end_process(pid: int, created: int | None, programs, wait: float = 10.0) -> str:
    """End pid only while it is still the process started at created, running one of programs."""
    if not created:
        return "not ours"
    who = identity(pid)
    if who is None:
        return "gone"
    if who[0] != created or not _is_program(who[1], programs):
        return "not ours"
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return "gone"
    except OSError as error:
        return f"could not be ended ({error})"
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if identity(pid) is None:
            return "ended"
        time.sleep(0.05)
    return "NOT KNOWN: the process did not end"


def listening_pid(port: int) -> int | None:
    """The process listening on 127.0.0.1:port, or None."""
    found: set[int] = set()
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
                capture_output=True, text=True, timeout=10,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit() and f":{port}" in line:
                found.add(int(parts[1]))
    else:
        for pid, ports in _linux_listeners():
            if port in ports:
                found.add(pid)
    return found.pop() if len(found) == 1 else None


def tcp_sockets() -> list[tuple[str, int, int]]:
    """(address, port, pid) for listening TCP sockets."""
    rows: list[tuple[str, int, int]] = []
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
                capture_output=True, text=True, timeout=15,
            ).stdout
        except (OSError, subprocess.SubprocessError) as error:
            raise OSError(str(error)) from error
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 9 or not parts[1].isdigit():
                continue
            host, _, port = parts[8].rpartition(":")
            if port.isdigit():
                rows.append((host or "127.0.0.1", int(port), int(parts[1])))
        return rows
    for pid, ports in _linux_listeners(with_host=True):
        rows.extend(ports)
    return rows


def processes_named(program: str, parents: bool = False) -> list:
    """Ids of processes whose program file name is `program`."""
    name = os.path.basename(program)
    found = []
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,comm="],
            capture_output=True, text=True, timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise OSError(str(error)) from error
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        if os.path.basename(parts[2]) != name and parts[2] != name:
            continue
        pid = int(parts[0])
        found.append((pid, int(parts[1])) if parents and parts[1].isdigit() else pid)
    return found


def protect(data: bytes) -> bytes:
    """Seal bytes with a key only this account can read. Not Windows DPAPI."""
    key = _secret_key()
    nonce = os.urandom(16)
    stream = _stream(key, nonce, len(data))
    sealed = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(key, nonce + sealed, hashlib.sha256).digest()
    return b"PH1" + nonce + tag + sealed


def unprotect(data: bytes) -> bytes:
    if len(data) < 3 + 16 + 32 or not data.startswith(b"PH1"):
        raise OSError("the sealed bytes could not be read")
    key = _secret_key()
    nonce, tag, sealed = data[3:19], data[19:51], data[51:]
    expect = hmac.new(key, nonce + sealed, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expect):
        raise OSError("the sealed bytes were changed, or belong to another account")
    stream = _stream(key, nonce, len(sealed))
    return bytes(a ^ b for a, b in zip(sealed, stream))


def process_memory(pid: int) -> dict | None:
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["ps", "-o", "rss=", "-p", str(pid)],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip()
            kib = int(out)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        mib = kib / 1024
        return {"private_mib": mib, "working_set_mib": mib}
    return None


def available_ram_mib() -> float | None:
    if sys.platform != "darwin":
        return None
    try:
        page = int(subprocess.run(["sysctl", "-n", "hw.pagesize"], capture_output=True, text=True, timeout=5).stdout)
        text = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    free = 0
    for line in text.splitlines():
        if line.startswith(("Pages free:", "Pages speculative:", "Pages purgeable:")):
            free += int(line.split(":")[1].strip().rstrip("."))
    return free * page / (1024 * 1024)


def installed_ram_mib() -> int | None:
    if sys.platform != "darwin":
        return None
    try:
        raw = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return raw // (1024 * 1024)


def boot_stamp() -> tuple[int, float] | None:
    """A boot id and seconds since boot, for the cloud daily limit."""
    try:
        if sys.platform == "darwin":
            raw = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5).stdout
            # { sec = 123, usec = 0 } ...
            sec = int(raw.split("sec =", 1)[1].split(",", 1)[0])
            return sec, max(0.0, time.time() - sec)
        up = float(Path("/proc/uptime").read_text().split()[0])
        boot = int(time.time() - up)
        return boot, up
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _is_program(image: str, programs) -> bool:
    for program in programs:
        text = str(program)
        if os.path.dirname(text):
            if os.path.realpath(text) == os.path.realpath(image) or os.path.abspath(text) == os.path.abspath(image):
                return True
        elif os.path.basename(image) == text:
            return True
    return False


def _linux_identity(pid: int) -> tuple[int, str] | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        start = int(stat.rsplit(")", 1)[1].split()[19])
        program = os.readlink(f"/proc/{pid}/exe")
    except (OSError, IndexError, ValueError):
        return None
    if start <= 0:
        return None
    return start, program


def _darwin_identity(pid: int) -> tuple[int, str] | None:
    global _LIBPROC
    try:
        if _LIBPROC is None:
            _LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        buf = ctypes.create_string_buffer(4096)
        if _LIBPROC.proc_pidpath(int(pid), buf, len(buf)) <= 0:
            return None
        program = buf.value.decode("utf-8", "replace")
    except (OSError, AttributeError):
        return None
    created = _darwin_start(pid)
    if not created or not program:
        return None
    return created, program


def _darwin_start(pid: int) -> int | None:
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        started = time.strptime(out, "%a %b %d %H:%M:%S %Y")
        created = int(time.mktime(started))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return created if created > 0 else None


def _linux_listeners(with_host: bool = False):
    inodes: dict[str, tuple[str, int]] = {}
    try:
        lines = Path("/proc/net/tcp").read_text().splitlines()[1:]
    except OSError:
        return
    for line in lines:
        parts = line.split()
        if len(parts) < 10 or parts[3] != "0A":
            continue
        host_hex, port_hex = parts[1].split(":")
        host = ".".join(str(int(host_hex[i:i + 2], 16)) for i in (6, 4, 2, 0))
        inodes[parts[9]] = (host, int(port_hex, 16))
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        fd_dir = proc / "fd"
        try:
            names = list(fd_dir.iterdir())
        except OSError:
            continue
        ports = []
        for fd in names:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith("socket:[") and target[8:-1] in inodes:
                host, port = inodes[target[8:-1]]
                ports.append((host, port, int(proc.name)) if with_host else port)
        if ports:
            yield int(proc.name), ports


def _secret_key() -> bytes:
    folder = _support()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "secret.key"
    if not path.is_file():
        path.write_bytes(os.urandom(32))
        os.chmod(path, 0o600)
    key = path.read_bytes()
    if len(key) != 32:
        raise OSError("the local secret key could not be read")
    return key


def _support() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Persistence Harness"
    return Path.home() / ".local" / "share" / "persistence-harness"


def _stream(key: bytes, nonce: bytes, size: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < size:
        out.extend(hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(out[:size])
