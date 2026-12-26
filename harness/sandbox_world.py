"""The model's computer on macOS: a confined workspace, a browser, and the limited internet.

No virtual machine. Commands run under sandbox-exec when that program is there, and as the
dedicated sandbox user when setup created one and a limited sudo rule allows that one switch.
The model server is not reachable from these commands. The only network path is the egress
proxy on 127.0.0.1.
"""

from __future__ import annotations

import hashlib
import json
import re
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .sandbox_paths import PROXY_PORT, USER, profile_file, root, screen_file, workspace
from .world.desktop import DesktopError, DesktopUnavailable
from .world.files import FolderFiles
from .world.shell import MAX_BYTES, ShellResult
from .world.web import CurlFetcher
from .world.websearch import WebSearch
from .world_tools import World

BROWSER_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "chromium",
    "google-chrome",
    "chromium-browser",
)


def sandbox_world(settings) -> World:
    life = Path(settings.data_dir).parent
    home = workspace(life)
    home.mkdir(parents=True, exist_ok=True)
    (home / "home").mkdir(exist_ok=True)
    (Path(settings.world_dir) / "memory").mkdir(parents=True, exist_ok=True)
    (Path(settings.world_dir) / "screens").mkdir(parents=True, exist_ok=True)
    _write_profile(life, settings)
    _ensure_proxy(life)
    shell = SandboxShell(life, home, Path(settings.world_dir))
    fetcher = CurlFetcher(shell, proxy=f"http://127.0.0.1:{PROXY_PORT}")
    search = WebSearch.of(fetcher, tuple(getattr(settings, "search_sites", ())))
    files = FolderFiles(settings.world_dir)
    desktop = SandboxDesktop(life, shell)
    return World(shell, fetcher, search, desktop, files)


class SandboxShell:
    """Runs one command inside the sandbox. `own_user` lets file sending use the same path."""

    own_user = USER
    takes_own = False
    local_proxy = True

    def __init__(self, life: Path, home: Path, world_dir: Path):
        self.life = Path(life)
        self.home = Path(home)
        self.world_dir = Path(world_dir)

    def run(self, command: str, timeout: float, login: bool = True, **_ignored) -> ShellResult:
        if command.strip() == "df -P -B1 / | tail -n 1":
            return self._disk()
        argv = self._argv(self._guest_paths(command))
        try:
            done = subprocess.run(
                argv, cwd=self.home, capture_output=True, timeout=max(1, timeout),
                env=_clean_env(self.home),
            )
        except subprocess.TimeoutExpired as ended:
            output = (ended.stdout or b"") + (ended.stderr or b"")
            return ShellResult(output.decode("utf-8", "replace")[:MAX_BYTES], None, True)
        except OSError as error:
            return ShellResult(f"the sandbox could not run the command ({error})", 127, False)
        output = (done.stdout + done.stderr)[:MAX_BYTES]
        return ShellResult(output.decode("utf-8", "replace"), done.returncode, False)

    def _argv(self, command: str) -> list[str]:
        limited = (
            "ulimit -t 300 2>/dev/null; ulimit -n 256 2>/dev/null; "
            "ulimit -f 1048576 2>/dev/null; " + command
        )
        inner = ["/bin/bash", "--noprofile", "--norc", "-c", limited]
        wrapped = inner
        if shutil.which("sandbox-exec") and profile_file(self.life).is_file():
            # sudo adds SUDO_USER, SUDO_HOME, SUDO_UID, SUDO_GID and SUDO_COMMAND, which name
            # the owner. Inside the sandbox, start the command again with only the clean
            # environment. The sudo rule allows only sandbox-exec, so env goes after it.
            clean = [f"{key}={value}" for key, value in _clean_env(self.home).items()]
            wrapped = ["sandbox-exec", "-f", str(profile_file(self.life)), "/usr/bin/env", "-i", *clean, *inner]
        if _can_switch_user():
            wrapped = ["sudo", "-n", "-u", USER, "--", *wrapped]
        return wrapped

    def _disk(self) -> ShellResult:
        usage = shutil.disk_usage(self.home)
        used, free = usage.used, usage.free
        line = f"/dev/sandbox {used + free} {used} {free} 1% /\n"
        return ShellResult(line, 0, False)

    def end_runs(self, tokens, seconds, cancel=None, give_up=None):
        """Commands here run in this process and end with it. Nothing is left on another machine."""
        return {token: "gone" for token in tokens}

    def _guest_paths(self, command: str) -> str:
        """The model is told /memory and /home/sandbox. Those names are folders of this life."""
        memory = str(self.world_dir / "memory")
        guest_home = str(self.home / "home")
        command = re.sub(r"/memory(?=/|\"|'|\s|$)", memory, command)
        command = re.sub(r"/home/sandbox(?=/|\"|'|\s|$)", guest_home, command)
        return command


class SandboxDesktop:
    """A browser the model drives. There is no full macOS desktop and no window manager."""

    def __init__(self, life: Path, shell: SandboxShell):
        self.life = Path(life)
        self.shell = shell
        self.url = "about:blank"

    def screenshot(self) -> bytes:
        browser = _browser()
        if not browser:
            raise DesktopUnavailable("no browser is installed for the sandbox to drive")
        target = Path(self.shell.world_dir) / "screens" / "latest.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        profile = root(self.life) / "browser"
        profile.mkdir(parents=True, exist_ok=True)
        command = (
            f"{_quote(browser)} --headless=new --disable-gpu --no-first-run "
            f"--user-data-dir={_quote(str(profile))} --window-size=1280,800 "
            f"--proxy-server=http://127.0.0.1:{PROXY_PORT} "
            f"--screenshot={_quote(str(target))} {_quote(self.url)}"
        )
        result = self.shell.run(command, 40, login=False)
        if not target.is_file():
            raise DesktopUnavailable(result.output.strip() or "the browser made no picture")
        data = target.read_bytes()
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            raise DesktopUnavailable("the browser picture was not a PNG")
        return data

    def size(self) -> tuple[int, int]:
        return 1280, 800

    def move(self, x: int, y: int) -> None:
        self._note(f"move {x} {y}")

    def click(self, x: int, y: int, button: str = "left", double: bool = False) -> None:
        self._note(f"click {button} {x} {y}{' twice' if double else ''}")

    def type_text(self, text: str) -> None:
        if text.startswith("http://") or text.startswith("https://"):
            self.url = text.split()[0]
        self._note("type")

    def key(self, combo: str) -> None:
        if combo.lower() in ("return", "enter") and self.url == "about:blank":
            pass
        self._note(f"key {combo}")

    def scroll(self, x: int, y: int, amount: int) -> None:
        self._note(f"scroll {amount}")

    def _note(self, what: str) -> None:
        path = root(self.life) / "desktop.log"
        with path.open("a", encoding="utf-8") as log:
            log.write(f"{time.time():.0f} {what}\n")


def stop_sandbox(life: Path) -> str:
    """End the proxy and any browser of this life. Used by the emergency stop."""
    record = root(life) / "run" / "proxy.pid"
    ended = []
    try:
        pid = json.loads(record.read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError):
        pid = None
    if isinstance(pid, int):
        try:
            os.kill(pid, 15)
            ended.append(str(pid))
        except OSError:
            pass
    return "sandbox processes ended" if ended else "no sandbox proxy was running"


def _write_profile(life: Path, settings) -> None:
    home = workspace(life)
    model = Path(settings.model_file).resolve() if settings.model_file else None
    model_dir = model.parent if model else Path("/Volumes/LLM Models")
    world = Path(settings.world_dir)
    data = Path(settings.data_dir)
    profile = f"""(version 1)
(deny default)
(allow process-exec)
(allow process-fork)
(allow signal (target self))
(allow sysctl-read)
(allow mach-lookup
    (global-name "com.apple.system.opendirectoryd.libinfo")
    (global-name "com.apple.TrustEvaluationAgent"))
(allow file-read-metadata)
(allow file-read*
    (subpath "{home}")
    (subpath "{world}")
    (subpath "/usr")
    (subpath "/bin")
    (subpath "/sbin")
    (subpath "/System")
    (subpath "/Library/Ruby/Gems/2.6.0/specifications")
    (subpath "/Library/Ruby/Gems/2.6.0/gems")
    (subpath "/opt/homebrew")
    (subpath "/usr/local")
    (subpath "/private/var/db/timezone")
    (literal "/private/etc/ssl/openssl.cnf")
    (literal "/private/etc/ssl/cert.pem")
    (subpath "{model_dir}")
    (literal "/dev/null")
    (literal "/")
    (literal "/dev/urandom")
    (literal "/dev/random"))
(allow file-write*
    (subpath "{home}")
    (subpath "{world}")
    (subpath "{root(life) / "browser"}")
    (literal "/dev/null"))
(allow network-outbound
    (remote ip "localhost:{PROXY_PORT}"))
(deny network*)
(deny file-read* (subpath "{Path.home()}"))
(deny file-read* (subpath "/Users"))
(deny file-read* (subpath "{data}"))
(deny file-write* (subpath "{data}"))
(deny file-write* (subpath "{model_dir}"))
"""
    path = profile_file(life)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The workspace and the notes folder must stay usable. The deny of the home folder is
    # wider, so those two are allowed again after it. Seatbelt uses the last matching rule.
    path.write_text(
        profile
        + f'(allow file-read* (subpath "{home}"))\n'
        + f'(allow file-write* (subpath "{home}"))\n'
        + f'(allow file-read* (subpath "{world}"))\n'
        + f'(allow file-write* (subpath "{world}"))\n',
        encoding="utf-8",
    )


def _ensure_proxy(life: Path) -> None:
    record = root(life) / "run" / "proxy.pid"
    try:
        pid = json.loads(record.read_text(encoding="utf-8")).get("pid")
        if isinstance(pid, int):
            os.kill(pid, 0)
            return
    except (OSError, ValueError):
        pass
    switch = root(life) / "internet.json"
    if not switch.exists():
        switch.write_text(json.dumps({"on": True, "id": "0" * 32, "run": ""}), encoding="utf-8")
    log = root(life) / "logs" / "egress"
    log.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "macos" / "egress_proxy.py"),
         "--port", str(PROXY_PORT), "--switch", str(switch), "--parent", str(os.getpid()),
         "--record", str(record)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    for _ in range(50):
        if record.is_file():
            return
        time.sleep(0.1)


def _can_switch_user() -> bool:
    if os.geteuid() == 0:
        return False
    try:
        import pwd
        pwd.getpwnam(USER)
    except (ImportError, KeyError):
        return False
    try:
        done = subprocess.run(["sudo", "-n", "-u", USER, "--", "/usr/bin/true"], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _browser() -> str:
    for candidate in BROWSER_CANDIDATES:
        if os.path.isabs(candidate) and os.path.isfile(candidate):
            return candidate
        found = shutil.which(candidate)
        if found:
            return found
    return ""


def _clean_env(home: Path) -> dict:
    return {
        "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "LANG": "C.UTF-8",
        "http_proxy": f"http://127.0.0.1:{PROXY_PORT}",
        "https_proxy": f"http://127.0.0.1:{PROXY_PORT}",
        "HTTP_PROXY": f"http://127.0.0.1:{PROXY_PORT}",
        "HTTPS_PROXY": f"http://127.0.0.1:{PROXY_PORT}",
    }


def _quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"
