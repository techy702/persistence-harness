"""The window's web server: 127.0.0.1 only, one random token per start.

Guards against other web pages in the same browser (and against other programs
that might reach the port):
  - binds to 127.0.0.1 and nothing else; any other address is refused at start;
  - a random token, made at start, is needed on every request: given once in
    the start address, then kept in a cookie (HttpOnly, SameSite=Strict);
  - the Host header must be 127.0.0.1:<port> (no other name can be pointed at it);
  - a request whose Origin or Sec-Fetch-Site says it comes from another site is refused;
  - anything that changes the life is a POST with a JSON body, the same Origin,
    and the token in a header of its own (no plain form from another site can do that);
  - a request that changes something names the run its page was loaded with (identity.py):
    one for another run is refused, except a stop;
  - the owner's key opens everything; a view-only key, made by the owner, only what access.py
    lists for it, and it never changes anything;
  - no CORS headers at all, a strict Content-Security-Policy, nothing loaded from
    outside: every file of the page is served from this package."""
from __future__ import annotations

import base64
import hashlib
import hmac
import html as markup
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import traceback
from contextlib import suppress
from dataclasses import asdict
from functools import partial
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, quote, unquote, urlsplit

from harness.approval_session import ApprovalSession
from harness.backup_places import PlaceUnknown
from harness.backup_return import ReturnRefused
from harness.control import host_log
from harness.mail_files import FilesRefused
from harness.owner_checkpoints import (
    CheckpointConflict,
    CheckpointError,
    CheckpointIncompatible,
    CheckpointNotHere,
    CheckpointNeeded,
    CheckpointUnavailable,
)
from harness.owner_marks import MarkConflict, MarkError, MarksUnavailable
from harness.prompt_library import PromptConflict, PromptError, PromptLibrary, PromptUnavailable
from harness.run_draft import (
    PORTABLE_COMMUNICATION,
    DraftConflict,
    DraftError,
    DraftStore,
    DraftUnavailable,
)
from harness.run_library import RunLibrary, RunSource
from harness.run_prepare import (
    LimitsRefused,
    MachineRefused,
    ModelNeeded,
    PreparationError,
    RunPreparer,
)
from harness.run_selection import (
    SelectionConflict,
    SelectionError,
    SelectionIncompatible,
    SelectionUnavailable,
    model_of,
)

from . import (
    access,
    application,
    automation,
    bookmarks,
    checkpoints,
    copies,
    identity,
    internet,
    machine,
    message_files,
    prompts,
    run_choices,
    run_drafts,
    runs,
    statistics,
    storage,
)
from .life import Life, WindowError
from .screen import ScreenUnavailable
from .text import to_json
from .transition import STOP_MODEL, Transition

HOST = "127.0.0.1"
DEFAULT_PORT = 8770
STATIC = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    **{f"{name}.js": "text/javascript; charset=utf-8" for name in access.PAGE_SCRIPTS},
    "whole.js": "text/javascript; charset=utf-8",
    "theme.js": "text/javascript; charset=utf-8",
    "change.js": "text/javascript; charset=utf-8",
    "connection.js": "text/javascript; charset=utf-8",
    "phone.js": "text/javascript; charset=utf-8",
    "dictation-worklet.js": "text/javascript; charset=utf-8",
    "view.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",

    "app.webmanifest": "application/manifest+json; charset=utf-8",
    "view.webmanifest": "application/manifest+json; charset=utf-8",
    "icon-180.png": "image/png",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "icon-maskable.png": "image/png",
}
LIVE_HOLD_MAX = 60
LIVE_LOOK = 0.03
LIVE_IDLE_LOOK = 0.15
LIVE_STATE_LOOK = 1.0
LIVE_BEAT = 5.0
MAX_BODY = 64 * 1024 * 1024
DROP_SECONDS = 5.0
TOKEN_HEADER = "X-Window-Token"
REASON_HEADER = "X-Window-Reason"
LOOK_HEADER = "X-Window-Look"
LIBRARY_ROUTE = "/api/run-library"
OBSERVATION_ROUTE = "/api/observation"
ALLOW_ROUTE = "/api/run/allow-start"
EXPORT_ROUTE = "/api/private-export"
EXPORT_PIECE = 64 * 1024
FAULT_AGAIN = 3600.0
APPROVAL_ROUTE = "/api/approval"
_INTERVENTIONS = {
    "/api/send",
    "/api/mail/change",
    "/api/mail/withdraw",
    "/api/mail/now",
    "/api/files/begin",
    "/api/files/piece",
    "/api/files/drop",
    "/api/files/forget",
    "/api/pc",
    internet.ROUTE,
    "/api/power/start",
    ALLOW_ROUTE,
    runs.START,
    runs.DELETE,
    run_choices.ROUTE,
    checkpoints.RESTORE_ROUTE,
    checkpoints.DELETE_ROUTE,
    checkpoints.LOAD_ROUTE,
    checkpoints.LEFTOVERS_ROUTE,
    APPROVAL_ROUTE,
    application.OFF,
    *automation.SENDS,
}
_CHECKPOINT_STATUS = (
    (CheckpointConflict, 409),
    (CheckpointNeeded, 422),
    (CheckpointUnavailable, 503),
    (CheckpointError, 400),
)
OWNER_POST_LIMITS = {
    APPROVAL_ROUTE: 256,
    OBSERVATION_ROUTE: 256,
    run_choices.ROUTE: 1024,
    run_choices.COPY: 1024,
    run_choices.TRASH: 1024,
    run_choices.METADATA: run_drafts.BODY_LIMIT,
    run_drafts.ROUTE: run_drafts.BODY_LIMIT,
    run_drafts.MODEL_ROUTE: 1024,
    run_drafts.PREFERENCES_ROUTE: 8192,
    run_drafts.CHECK_ROUTE: 1024,
    run_drafts.OPTIONS_ROUTE: 2048,
    run_drafts.PREVIEW_ROUTE: 2048,
    run_drafts.POLICY_ROUTE: 1024,
    run_drafts.PREPARE_ROUTE: run_drafts.BODY_LIMIT,
    run_drafts.OPENING_ROUTE: run_drafts.BODY_LIMIT,
    prompts.ROUTE: prompts.BODY_LIMIT,
    **dict.fromkeys(prompts.CHANGES, prompts.BODY_LIMIT),
    **dict.fromkeys(runs.WRITES, runs.BODY_LIMIT),
    checkpoints.ROUTE: checkpoints.BODY_LIMIT,
    checkpoints.BRANCH_ROUTE: checkpoints.BODY_LIMIT,
    checkpoints.RESTORE_ROUTE: checkpoints.BODY_LIMIT,
    **dict.fromkeys(checkpoints.CHANGES, checkpoints.BODY_LIMIT),
    bookmarks.ROUTE: bookmarks.BODY_LIMIT,
    bookmarks.REMOVE_ROUTE: 256,
    storage.VERIFY_ROUTE: 256,
    **dict.fromkeys(access.WRITES, access.BODY_LIMIT),
    **dict.fromkeys(automation.WRITES, automation.BODY_LIMIT),
    machine.ROUTE: machine.BODY_LIMIT,
    application.OFF: 256,
    application.OFF_PROGRESS: 256,
    ALLOW_ROUTE: 256,
    **dict.fromkeys(copies.WRITES, copies.BODY_LIMIT),
}
def _product() -> tuple[str, str]:
    """The name the page is added under, and its short form: the application's product name where there
    is one, else the project's public name."""
    try:
        found = json.loads((STATIC.parents[1] / "app" / "product.json").read_text("utf-8"))
        return found["name"], found.get("short") or found["name"]
    except (OSError, ValueError, KeyError, TypeError):
        return "Persistence Harness", "Harness"


def _named(text: str, quoted) -> str:
    """A page or manifest with the program's name in its places."""
    name, short = _product()
    for mark, value in (("NAME", name), ("SHORT", short)):
        text = text.replace("{{" + mark + "}}", quoted(value))
    return text


CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; "
       "connect-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
SAFETY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

LISTENS = SAFETY_HEADERS["Permissions-Policy"].replace("microphone=()", "microphone=(self)")

CLOSED_STYLE = (
    ":root{color-scheme:light dark}body{font:17px/1.5 system-ui,sans-serif;max-width:32em;"
    "margin:12vh auto;padding:0 20px}h1{font-size:22px}"
)
CLOSED_PAGE = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1"><title>{{NAME}}</title>'
    f"<style>{CLOSED_STYLE}</style></head><body><h1>%s</h1><p>%s</p></body></html>"
)
CLOSED_PAGE = _named(CLOSED_PAGE, markup.escape)
_STYLE_DIGEST = base64.b64encode(hashlib.sha256(CLOSED_STYLE.encode()).digest()).decode()
CLOSED_CSP = CSP.replace("style-src 'self'", f"style-src 'sha256-{_STYLE_DIGEST}'")


WORKER_ROUTE = "/sw.js"
OFFLINE_STYLE = CLOSED_STYLE + "a{display:inline-block;padding:10px 18px;border:1px solid;border-radius:8px}"
OFFLINE_PAGE = (CLOSED_PAGE % (
    "The PC cannot be reached",
    "It may be off or asleep, the program on it may be closed, or this device may not be connected. "
    "A run that is working there goes on. To stop it now, use the PC itself.</p>"
    "<p>Check that the PC is on and that Tailscale is on, here and there.</p>"
    '<p><a href="/">Try again</a>',
)).replace(CLOSED_STYLE, OFFLINE_STYLE).replace("<title>", '<meta http-equiv="refresh" content="15"><title>')
OFFLINE_CSP = CSP.replace("style-src 'self'", "style-src 'sha256-"
                          + base64.b64encode(hashlib.sha256(OFFLINE_STYLE.encode()).digest()).decode() + "'")


FOREIGN_PAGE = CLOSED_PAGE % ("This page was not opened",
                              "Open this page by typing its address or from a bookmark.")
CLOSED = {
    "key": (
        "This page is closed",
        "The viewer was started again, or this browser never had its address. Open the viewer the "
        "way you usually do, in this browser. On another device, load the page again.",
    ),
    "link": (
        "This address does not work",
        "It is not complete, or it is from an earlier start of the viewer. Open the viewer the way "
        "you usually do. For a view-only link, ask the owner for a new one.",
    ),
    "view-ended": (
        "Your view-only access has ended",
        "The owner ended it. Ask the owner for a new link if you still need one.",
    ),
    "view-expired": (
        "Your view-only access has ended",
        "Its end date has passed. Ask the owner for a new link if you still need one.",
    ),
    "view-unknown": (
        "Your access could not be checked",
        "The access list on the PC could not be read. Try again in a moment.",
    ),
}
VIEW_CHANGES_NOTHING = "View-only access cannot do this. Nothing was changed."


class _Observation:
    """One managed listener, across all its tabs. Never wait on I/O under the lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"enabled": False, "revision": 0}
        self.busy = 0

    def change(self, enabled, revision):
        with self.lock:
            if self.busy or revision != self.state["revision"]:
                return None
            self.state = {"enabled": enabled, "revision": revision + 1}
            return self.state

    def admit(self, handler, url, body):
        with self.lock:
            blocked = self.state["enabled"]
            if not blocked:
                self.busy += 1
        if blocked:
            return handler._refuse(409, "Observation mode is on for this viewer.")
        try:
            return handler._dispatch(url, body)
        finally:
            with self.lock:
                self.busy -= 1


class WindowServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    closing = False
    _drafts: tuple[DraftStore, Callable[[Handler], bool], Path] | None = None
    _catalog: run_drafts.ModelCatalog | None = None
    _preparer: tuple[DraftStore, RunPreparer, Path] | None = None
    _prompts: tuple[PromptLibrary, Callable[[Handler], bool], Path] | None = None
    _library: tuple[RunLibrary, Callable[[Handler], bool]] | None = None
    _choices: run_choices.RunChoices | None = None
    _policy_binding = None
    _observation: _Observation | None = None
    _needed: Callable[[str], bool] | None = None
    moves = False
    automation: automation.Automation | None = None
    machine: machine.Machine | None = None
    runs: runs.Runs | None = None
    _checkpoints: tuple[checkpoints.CheckpointView, Callable[[Handler], bool], Path] | None = None

    def __init__(
        self,
        life: Life,
        port: int = DEFAULT_PORT,
        host: str = HOST,
        token: str | None = None,
        *,
        handover: str | None = None,
    ):
        if host != HOST:
            raise ValueError(
                f"the window listens on {HOST} only, never on {host!r}: the harness's "
                f"control is never on a network"
            )
        if handover not in (None, "active", "staged"):
            raise ValueError("Expected an active or staged viewer.")
        if handover == "staged" and token is not None:
            raise ValueError("A staged viewer needs a fresh key.")
        if handover and getattr(life, "_track_command", None) is not None:
            raise ValueError("A managed viewer needs its own life object.")
        self._life = life
        self.backup_check = storage.BackupCheck(life)
        self._begun = False
        self.preparing: set[Handler] = set()
        self._faults: dict[str, float] = {}
        self.transition = Transition(handover == "staged") if handover else None
        self.identity = identity.RunIdentity(life)
        self.access = access.Access()
        self.view_page = access.ViewPage(life)
        self.look_key = secrets.token_urlsafe(32)
        self.opened_ts = time.time()
        self._start = secrets.token_hex(8)
        self._files = 0
        self.token = token or secrets.token_urlsafe(32)
        super().__init__((HOST, port), _GuardedHandler if self.transition else Handler)
        bound = self.server_address[0]
        if bound != HOST:
            self.server_close()
            raise ValueError(f"the window ended up on {bound}; it listens on {HOST} only")
        self.port = self.server_address[1]
        self.origin = f"http://{HOST}:{self.port}"
        self.cookie_name = f"window_{self.port}"
        if self.transition:
            self._model_check = threading.Lock()
            self.life._track_command = self.transition.track

    @property
    def started(self) -> str:
        """The mark of this start and of the folder with the page's files. Another folder can be
        put in its place at any time: the pages open then load themselves again."""
        with suppress(OSError):
            self._files = STATIC.stat().st_ino
        return f"{self._start}{self._files:x}"

    @property
    def life(self) -> Life:
        return self._life

    def handover_to(self, replacement, commit, *, owner=None, timeout=5.0) -> bool | None:
        """Host only. Supply an already listening staged viewer with its own key.

        commit(old_life, new_life, before_commit) must verify both routes and call
        before_commit as the last check of the durable transaction. Return True only
        on success, False on known rollback. A missing outcome or exception after
        final approval requires resolve_handover. Only an authenticated switch POST
        may pass itself as owner, on the handling thread.
        The host keeps both listeners alive throughout and disposes of the unused one.
        """
        if (
            not self.transition
            or self.token == replacement.token
            or self.life.folder == replacement.life.folder
        ):
            return False
        return self.transition.handover(self, replacement, commit, owner, timeout)

    def resolve_handover(self, replacement, *, committed: bool) -> bool:
        """Host only, after independently confirming the durable selection."""
        return bool(self.transition and self.transition.resolve(replacement.transition, committed))

    def _separate_storage(self, directory: Path, *, siblings: bool = False) -> bool:
        roots = [] if siblings else [self.life.folder]
        for binding in (self._drafts, self._preparer, self._prompts, self._checkpoints):
            if binding:
                roots.append(binding[2])
        if self._checkpoints and self._checkpoints[0].branch_directory is not None:
            roots.append(self._checkpoints[0].branch_directory)
        return not any(directory.is_relative_to(p) or p.is_relative_to(directory) for p in roots)

    def enable_siblings(self, parent: Path, registry) -> bool:
        """Only a managed, registered child can publish siblings in its own parent."""
        if (
            not self.transition
            or not self._checkpoints
            or not self._drafts
            or self.life.folder.parent != parent
            or not self._separate_storage(parent, siblings=True)
        ):
            return False
        kind, _, key = self.life.folder.name.partition("-")
        if registry.resolve(key) != self.life.folder:
            return False
        if kind == "branch":
            if self.life.s.world == "none":
                self._checkpoints[0].enable_siblings(parent)
        elif kind == "run":
            store = self._drafts[0]
            machine_ = application.machine_of(self.life)
            preparer = run_drafts.preparer(parent, store, self._catalog, machine_)
            self._preparer = store, preparer, parent
        else:
            return False
        return True

    def enable_run_choices(self, host, *, direct_owner: Callable[[Handler], bool]) -> bool:
        """For local-only listeners. The host must attest a direct owner, never a bridge."""
        self._choices = None
        self.copies = None
        if not self.transition or not self._checkpoints:
            return False
        if self.life.s.world != "none" and application.of(self.life) is None:
            return False
        try:
            self._choices = run_choices.RunChoices(host, direct_owner)
        except ValueError:
            return False
        if self._observation is None:
            self._observation = _Observation()
        return True

    def run_choices(self, request: Handler) -> run_choices.RunChoices | None:
        binding = self._choices
        if binding and binding.allowed(request) and binding is self._choices:
            return binding
        return None

    def enable_checkpoints(
        self,
        directory: Path,
        authorized: Callable[[Handler], bool],
        *,
        backend,
        branch_directory: Path | None = None,
        snapshot=None,
        profiles=None,
    ) -> bool:
        """Only a trusted host supplies the backend, private storage and VM registration.
        `profiles`: only for the installed application (OwnerCheckpoints.of_application)."""
        self._close_checkpoints()
        if backend is None or not callable(authorized) or not self._separate_storage(directory):
            return False
        if branch_directory is not None and not self._separate_storage(branch_directory):
            return False
        try:
            if not run_drafts.eligible(self.life):
                return False
            view = checkpoints.CheckpointView(
                self.life,
                directory,
                backend,
                branch_directory,
                snapshot=snapshot,
            )
            if profiles:
                view.of_application(profiles)
        except (CheckpointError, OSError, RuntimeError, ValueError):
            return False
        self._checkpoints = view, authorized, directory
        view.schedule.serve(self._serving)
        return True

    def enable_access(self, directory: Path) -> bool:
        """Host opt-in before serving: keeps view-only access and the access history in an
        existing private folder outside all runs. Without it they last as long as this viewer."""
        if not self._separate_storage(directory):
            return False
        try:
            self.access = access.Access(directory)
        except access.AccessError:
            self.access = access.stand_in()
            return False
        return True

    def enable_automation(self, directory: Path, authorized: Callable[[Handler], bool]) -> bool:
        """Host opt-in before serving: planned messages and the automatic backup check, kept in an
        existing private folder outside all runs. It may be the one of the drafts."""
        try:
            if not callable(authorized) or not automation.allowed(self, directory):
                return False
        except (OSError, RuntimeError, ValueError):
            return False
        self.automation = automation.Automation(self, directory, authorized)
        return True

    def enable_machine(
        self, service: machine.MachineSettings, authorized: Callable[[Handler], bool]
    ) -> bool:
        """Host opt-in before serving: the owner may choose this run's processors and memory until
        its first start. The host enrolls the run's machine and makes the service for it."""
        if not callable(authorized) or not machine.allowed(self, service):
            return False
        self.machine = machine.Machine(service, authorized)
        return True

    def service_actions(self) -> None:
        """At every turn of the loop that serves this window."""
        if not self._begun and self._serving():
            self._begun = True
            if self._owners_run():
                self.backup_check.carry_over()
        if self.automation:
            self.automation.step()

    def enable_checkpoint_deletion(self, needed: Callable[[str], bool]) -> None:
        """For a host without run choices, after enable_checkpoints. `needed(checkpoint_id)`:
        whether another run needs it. Without either, no checkpoint can be deleted here."""
        self._needed = needed
        if self._checkpoints:
            self._checkpoints[0].deletes_with(needed)

    def enable_prompt_library(self, directory: Path, authorized: Callable[[Handler], bool]) -> bool:
        """Host opt-in before serving, with a dedicated private folder outside all runs."""
        self._prompts = None
        if not callable(authorized) or not self._separate_storage(directory):
            return False
        try:
            if not run_drafts.eligible(self.life):
                return False
            library = PromptLibrary(directory)
        except (PromptError, OSError, RuntimeError, ValueError):
            return False
        self._prompts = library, authorized, directory
        return True

    def enable_run_drafts(
        self, directory: Path, authorized: Callable[[Handler], bool], *, catalog=None
    ) -> bool:
        """Host opt-in before serving. Check owner permission on each authenticated request."""
        self._preparer = self._drafts = self._catalog = None
        if catalog is not None and (
            not self.transition or type(catalog) is not run_drafts.ModelCatalog
        ):
            return False
        if not callable(authorized) or not self._separate_storage(directory):
            return False
        try:
            store = run_drafts.open_store(self.life, directory)
        except (DraftError, OSError, RuntimeError, ValueError):
            return False
        if store is None:
            return False
        self._drafts = store, authorized, directory
        self._catalog = catalog
        return True

    def enable_run_prepare(self, directory: Path) -> bool:
        """Bind a detached preparation folder to this window's existing owner draft store."""
        self._preparer = None
        if not self._drafts or not self._separate_storage(directory):
            return False
        store = self._drafts[0]
        try:
            preparer = run_drafts.open_preparer(self.life, directory, store, self._catalog)
        except (DraftError, OSError, RuntimeError, ValueError):
            return False
        if preparer is None:
            return False
        self._preparer = store, preparer, directory
        return True

    def enable_run_library(
        self, authorized: Callable[[Handler], bool], *, archives: tuple[RunSource, ...] = ()
    ) -> bool:
        """Call from ready(server) with an owner check and approved frozen RunSource entries.

        The viewer supplies its current run. Never construct registrations from HTTP input.
        """
        self._library = None
        if not callable(authorized):
            return False
        try:
            current = RunSource(self.life.folder, "Current run", "current")
            if not run_drafts.eligible(self.life):
                return False
            archives = tuple(archives)
            for entry in archives:
                if (
                    type(entry) is not RunSource
                    or entry.kind != "archived"
                    or entry.folder.is_relative_to(current.folder)
                    or current.folder.is_relative_to(entry.folder)
                ):
                    return False
            self._library = RunLibrary((current, *archives)), authorized
        except (OSError, RuntimeError, TypeError, ValueError):
            return False
        return True

    def _serving(self) -> bool:
        """Neither this window nor its run is being left."""
        return not self.closing and (not self.transition or self.transition.state == "open")

    def _close_checkpoints(self) -> None:
        if self._checkpoints:
            self._checkpoints[0].close()
        self._checkpoints = self._needed = None

    def _owners_run(self) -> bool:
        try:
            return run_drafts.eligible(self.life)
        except Exception:
            return False

    def handle_error(self, _request, _client_address) -> None:
        """A request ended with a fault. A browser that hangs up is none (a reload does it)."""
        error = sys.exception()
        if error is not None and not isinstance(error, HungUp):
            self.note_fault(error)

    def note_fault(self, error: BaseException) -> None:
        """Details in the run's own log, which the page shows, and one line without folders here."""
        last = traceback.extract_tb(error.__traceback__)[-1:]
        place = f"{Path(last[0].filename).name}:{last[0].lineno}" if last else "unknown place"
        what, now = f"{type(error).__name__} at {place}", time.monotonic()
        before = self._faults.get(what)
        if before is not None and now - before < FAULT_AGAIN:
            return
        self._faults[what] = now
        where = ""
        try:

            if self._owners_run() and not self.life.db.waiting:
                detail = "".join(traceback.format_exception(error))

                host_log(
                    self.life.s.host_log_path,
                    f"the window: a request failed ({what})",
                    max_bytes=sys.maxsize,
                    detail=detail,
                )
                where = " The details are in the run's own log, harness-log.txt."
        except Exception:
            where = " The details could not be written to the run's own log."
        with suppress(OSError, ValueError, AttributeError):
            sys.stderr.write(f"A request of this window failed: {what}.{where}\n")

    def note_line(self, line: str) -> None:
        """One line without folders, here and in the log of the run that is shown."""
        with suppress(Exception):
            if self._owners_run() and not self.life.db.waiting:
                host_log(self.life.s.host_log_path, f"the window: {line}", max_bytes=sys.maxsize)
        with suppress(OSError, ValueError, AttributeError):
            sys.stderr.write(line + "\n")

    def _authorized(self, request: Handler, check: Callable[[Handler], bool]) -> bool:
        try:
            return run_drafts.eligible(self.life) and check(request) is True
        except Exception:
            return False

    def checkpoint_view(self, request: Handler) -> checkpoints.CheckpointView | None:
        binding = self._checkpoints
        if (
            binding
            and self._authorized(request, binding[1])
            and binding is self._checkpoints
            and binding[0].folder == self.life.folder
            and binding[0].world == self.life.s.world
        ):
            return binding[0]
        return None

    def owner_run(self, request: Handler) -> bool:
        """For what the owner may write beside a run (bookmarks, the last backup check): only a
        run of the owner's, never a finished test life or a stand-in. No host set up is needed."""
        return self._authorized(request, lambda _request: True)

    def prompt_library(self, request: Handler) -> PromptLibrary | None:
        binding = self._prompts
        if binding and self._authorized(request, binding[1]) and binding is self._prompts:
            return binding[0]
        return None

    def draft_store(self, request: Handler) -> DraftStore | None:
        binding = self._drafts
        if binding and self._authorized(request, binding[1]) and binding is self._drafts:
            return binding[0]
        return None

    def run_preparer(self, store: DraftStore | None) -> RunPreparer | None:
        binding = self._preparer
        if binding and store is binding[0]:
            return binding[1]
        return None

    def run_library(self, request: Handler) -> RunLibrary | None:
        if self._library and self._authorized(request, self._library[1]):
            return self._library[0]
        return None

    def server_close(self) -> None:
        self.closing = True
        super().server_close()
        self._close_checkpoints()
        self.access.close()
        if self.automation:
            self.automation.close()

    @property
    def start_url(self) -> str:
        return f"{self.origin}/?t={self.token}"


class HungUp(ConnectionError):
    """The browser closed the connection. Any other connection that fails is a fault."""


class _Browser:
    """What is read from the browser or written to it."""

    def __init__(self, stream):
        self._stream = stream

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    def _do(self, action: Callable, *args) -> Any:
        try:
            return action(*args)
        except ConnectionError as error:
            raise HungUp from error

    def read(self, *size) -> bytes:
        return self._do(self._stream.read, *size)

    def readline(self, *size) -> bytes:
        return self._do(self._stream.readline, *size)

    def write(self, data) -> int:
        return self._do(self._stream.write, data)


class Handler(BaseHTTPRequestHandler):
    server: WindowServer
    protocol_version = "HTTP/1.1"
    server_version = "window"
    sys_version = ""
    _known = False
    _view: access.View | None = None
    _closed = ""
    _page_id = ""
    _status = 0

    def setup(self) -> None:
        super().setup()
        self.rfile, self.wfile = _Browser(self.rfile), _Browser(self.wfile)

    def log_message(self, format: str, *args: Any) -> None:
        pass



    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") == f"{HOST}:{self.server.port}"

    def _site_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.server.origin:
            return False
        site = self.headers.get("Sec-Fetch-Site")
        return site in (None, "same-origin", "none")

    def _cookie_token(self, name: str = "") -> str:
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except Exception:
            return ""
        morsel = jar.get(name or self.server.cookie_name)
        return morsel.value if morsel else ""

    def _same(self, given: str) -> bool:
        return bool(given) and hmac.compare_digest(given.encode(), self.server.token.encode())

    def _enter(self) -> str | None:
        """The role of this request, from its key alone. The owner's key always goes first."""
        self._view, self._closed, self._page_id = None, "", ""
        if self._same(self._cookie_token()):
            self._known = True
            return access.OWNER
        self._known = False
        self._closed = "key"
        if key := self._cookie_token(self.view_cookie):
            self._view = self._view_of(key)
            self._known = self._view is not None
        return access.VIEW if self._view else None

    def _view_of(self, key: str) -> access.View | None:
        """The access this key opens now. If none, _closed says why."""
        try:
            view = self.server.access.view_of(key)
        except access.AccessError:
            self._closed = "view-unknown"
            return None
        state = view.state(time.time()) if view else ""
        self._closed = {"": "link", "open": ""}.get(state, f"view-{state}")
        return view if state == "open" else None

    @property
    def view_cookie(self) -> str:
        return f"{self.server.cookie_name}_view"

    def _caller(self) -> access.Caller:
        """The bridge passes no Sec-Fetch-Site on, and every browser of today sends it to this
        address: without it the request came by the bridge, or from a program. The application's
        entry for added devices names the device."""
        here = self.headers.get("Sec-Fetch-Site") and not self._from_afar()
        entry = "This PC" if here else "Remote entry"
        device = access.device_of(self.headers.get("User-Agent", ""))
        if self._view:
            return access.Caller(access.VIEW, self._view.name, entry, device, view=self._view.id)
        if self._known:
            if name := self._from_afar():
                device = f"{name}: {device}"
            return access.Caller(access.OWNER, "Owner", entry, device, page=self._page_id)
        return access.Caller("none", "Unknown", entry, device)

    def _from_afar(self) -> str:
        """The name of the added device that asks, if one does. The application's entry says so,
        and only with the owner's key (app/entry.py)."""
        if not self._known or self._view or application.of(self.server.life) is None:
            return ""
        return unquote(self.headers.get(application.DEVICE_HEADER, ""))[:40]

    def _run_name(self) -> str:
        return str(getattr(self.server.life, "name", ""))

    def _turn_away(self, path: str, status: int = 403) -> None:
        """Whoever has no key, or not one that works any more."""
        look = self.headers.get(LOOK_HEADER, "")
        if not hmac.compare_digest(look.encode(), self.server.look_key.encode()):
            self._note_refused()
        title, words = CLOSED[self._closed]
        extra = {access.STATE_HEADER: self._closed}
        if path != "/":
            return self._json({"error": f"{title}. {words}"}, status, extra)
        body = CLOSED_PAGE % (markup.escape(title), markup.escape(words))
        extra["Content-Security-Policy"] = CLOSED_CSP
        return self._send(status, body.encode("utf-8"), "text/html; charset=utf-8", extra)

    def _note_refused(self) -> None:
        what = "Refused: view-only access ended" if "view-" in self._closed else "Refused: no key"
        self.server.access.note_once(self._caller(), what)

    def _let_in(self, path: str) -> bool:
        """Every GET comes through here. Answers one that may not go on."""
        role = self._enter()
        if role is None:
            self._turn_away(path)
        elif not access.may(role, path):
            self._not_for_view()
        else:
            return True
        return False

    def _not_for_view(self) -> None:
        self.close_connection = True
        self.server.access.note_once(
            self._caller(), "Refused: not for view-only access", run=self._run_name()
        )
        extra = {access.STATE_HEADER: "view-only"}
        return self._json({"error": VIEW_CHANGES_NOTHING}, 403, extra)

    def _read_refused(self, query: dict[str, list[str]]) -> bool:
        """For what is read all the time: the page and its run are named in the address."""
        self._page_id = access.page_number(query.pop(access.PAGE_PARAMETER, [""])[0])
        return self._page_refused(query.pop(identity.PARAMETER, [""])[0])

    def _page_refused(self, named) -> bool:
        """For all but a stop. Takes note of the owner's page, and answers one of another run."""
        self.server.access.seen(self._caller(), self._run_name())
        refused = self.server.identity.refusal(named)
        if refused:
            self._refuse(*refused)
        return bool(refused)

    def _note_action(self, path: str) -> None:
        """After the answer is out, so nothing waits for it."""
        what = access.ACTIONS.get(path)
        if not what or not self._known or self._view:
            return
        outcome = {0: "not known", 4: "refused", 5: "failed"}.get(self._status // 100, "")
        self.server.access.note(self._caller(), what, outcome, self._run_name())



    def _send(self, status: int, body: bytes, content_type: str,
              extra: Optional[dict[str, str]] = None) -> None:
        self._head(status, len(body), content_type, extra)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _head(
        self, status: int, length: int, content_type: str, extra: dict[str, str] | None = None
    ) -> None:
        self._status = status
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        for k, v in {**SAFETY_HEADERS, **self._marks(), **(extra or {})}.items():
            self.send_header(k, v)
        self.end_headers()

    def _marks(self) -> dict[str, str]:
        """Which run and page this answer is of. A stop never waits for it."""
        if not self._known or urlsplit(self.path).path in identity.ALWAYS:
            return {}
        server = self.server
        try:
            run = server.identity.value()
        except Exception:
            return {}
        marks = {
            identity.RUN_HEADER: run,
            identity.START_HEADER: server.started,
        }
        if not self._view:
            marks[identity.NAME_HEADER] = quote(getattr(server.life, "name", ""), safe="")
        return marks

    def _json(self, value: Any, status: int = 200, extra: Optional[dict[str, str]] = None) -> None:
        self._send(status, to_json(value), "application/json; charset=utf-8", extra)

    def _refuse(self, status: int, why: str, **more) -> None:
        self._json({"error": why, **more}, status)

    def _refuse_foreign(self, why: str) -> None:
        """Refused either way. Whoever would see it as a page is told what to do."""
        if self.headers.get("Sec-Fetch-Mode") != "navigate":
            return self._refuse(403, why)
        self._send(403, FOREIGN_PAGE.encode(), "text/html; charset=utf-8",
                   {"Content-Security-Policy": CLOSED_CSP})



    def do_GET(self) -> None:
        try:
            self._get()
        except HungUp:
            self.close_connection = True

    def _get(self) -> None:
        self._known = False
        if not self._host_ok():
            return self._refuse(421, f"open the window at {self.server.origin}")
        if not self._site_ok():
            return self._refuse_foreign("refused: this request came from another site")
        url = urlsplit(self.path)
        keep_blank = url.path in (
            APPROVAL_ROUTE,
            run_choices.ROUTE,
            run_choices.METADATA,
            run_choices.TRASH,
            checkpoints.ROUTE,
            run_drafts.ROUTE,
            run_drafts.MODELS_ROUTE,
            run_drafts.PREFERENCES_ROUTE,
            run_drafts.OPTIONS_ROUTE,
            run_drafts.POLICY_ROUTE,
            run_drafts.OPENING_ROUTE,
            LIBRARY_ROUTE,
            prompts.ROUTE,
            *bookmarks.READS,
            *storage.READS,
            *copies.READS,
            *access.READS,
            *automation.READS,
            *runs.READS,
            machine.ROUTE,
        )
        q = parse_qs(url.query, keep_blank_values=keep_blank)
        if url.path == "/" and q.keys() & {"t", "v"}:
            return self._open_page(q["t"][0]) if "t" in q else self._open_view(q["v"][0])
        if not self._let_in(url.path):
            return None
        try:
            if not identity.bound_read(url.path) or not self._read_refused(q):
                self._get_page(url.path, q)
        except Exception as e:
            if self._view:
                self._refuse(500, "This could not be read now.")
            elif isinstance(e, WindowError):
                self._refuse(400, str(e))
            else:
                self._refuse(500, f"the window could not answer that: {type(e).__name__}: {e}")
        return None

    def _open_page(self, token: str) -> None:
        if not self._same(token):
            self._view, self._closed = None, "link"
            return self._turn_away("/")
        return self._send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": self._cookie()})

    def _open_view(self, key: str) -> None:
        """Its cookie has a name of its own: a browser of the owner's stays the owner's."""
        self._view = self._view_of(key)
        if self._view is None:
            return self._turn_away("/")
        cookie = f"{self.view_cookie}={key}; Path=/; HttpOnly; SameSite=Strict"
        return self._send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": cookie})

    def _cookie(self) -> str:
        return f"{self.server.cookie_name}={self.server.token}; Path=/; HttpOnly; SameSite=Strict"

    def _get_page(self, path: str, query: dict[str, list[str]]) -> None:
        if path == "/":
            return self._page()
        if path == WORKER_ROUTE:
            return self._worker()
        if path.startswith("/static/"):
            return self._static(path[len("/static/") :])
        if path == "/api/screen":
            return self._screen()
        if path == "/api/live" and _Query(query).int("hold", 0) > 0:
            return self._live(_Query(query))
        if path.startswith(identity.PICTURES):
            return self._picture(path[len(identity.PICTURES) :])
        if path.startswith(identity.FILES):
            return self._message_file(path)
        reads = {
            access.VIEW_ROUTE: self._view_status,
            **dict.fromkeys(access.READS, self._access_read),
            **dict.fromkeys(storage.READS, self._storage_request),
            **dict.fromkeys(copies.READS, self._copies_request),
            **dict.fromkeys(automation.READS, self._automation_request),
            **dict.fromkeys(runs.READS, self._runs_request),
            **dict.fromkeys(statistics.READS, self._statistics),
            machine.ROUTE: self._machine_request,
        }
        return reads.get(path, self._get_api)(path, query)

    def _view_status(self, _path: str, _query: dict[str, list[str]]) -> None:
        if self._view:
            self.server.access.seen(self._caller(), self._run_name())
        page = self.server.view_page.read(activity=self._view is None or self._view.activity)
        until = self._view.until if self._view else None
        self._json({**page, "who": self._caller().who, "until": until})

    def _access_read(self, path: str, query: dict[str, list[str]]) -> None:
        store = self.server.access
        given = query.pop("page" if path == access.ROUTE else "before", [""])
        if query or len(given) != 1:
            return self._refuse(400, "Unexpected access parameters.")
        try:
            if path == access.ROUTE:
                self._page_id = access.page_number(given[0])
                found = store.overview(self._caller())
                if self.server.moves and self._home() == self.server.origin:
                    found["address"] = f"{self.server.origin}/?v="
                    found["address_since"] = self.server.opened_ts
                return self._json(found)
            if not re.fullmatch("[0-9]{0,16}", given[0]):
                return self._refuse(400, "Unexpected access parameters.")
            return self._json(store.history(int(given[0]) if given[0] else None))
        except access.AccessError:
            return self._refuse(503, access.HELP)

    def _home(self) -> str:
        """Where this page is opened. In the application that is one address for all its runs."""
        app = application.of(self.server.life)
        return (app and app.address) or self.server.origin

    def _access_change(self, path: str, body: dict) -> None:
        store, caller = self.server.access, self._caller()
        link = None
        try:
            if path == access.CREATE_ROUTE:
                _, key = store.create(caller, body)
                link = f"{self._home()}/?v={key}"
            elif path == access.END_ROUTE:
                store.end(caller, body)
            elif body == {"confirm": True}:
                store.clear(caller)
            else:
                return self._refuse(400, "Confirm that the access history is to be deleted.")
        except access.AccessUnavailable:
            return self._refuse(503, access.HELP)
        except access.AccessError as error:
            return self._refuse(400, str(error))
        return self._json({"done": True, **({"link": link} if link else {})})

    def _get_api(self, path: str, query: dict[str, list[str]]) -> None:
        if path == APPROVAL_ROUTE:
            self._approval(query)
        elif path == checkpoints.ROUTE:
            self._checkpoint_request(query)
        elif path in (run_choices.ROUTE, run_choices.METADATA, run_choices.TRASH):
            self._choice_request(query)
        elif path == prompts.ROUTE:
            self._prompt_request(prompts.read, query)
        elif path in bookmarks.READS:
            self._bookmark_request(bookmarks.READS[path], query)
        elif path == run_drafts.OPENING_ROUTE:
            self._opening_request(run_drafts.opening, query)
        elif path == run_drafts.ROUTE:
            self._draft_request(run_drafts.page, query)
        elif path in (run_drafts.MODELS_ROUTE, run_drafts.PREFERENCES_ROUTE):
            self._model_request(path, query)
        elif path in (run_drafts.OPTIONS_ROUTE, run_drafts.POLICY_ROUTE):
            self._options_request(path, query)
        elif path == LIBRARY_ROUTE:
            self._library_page(query)
        elif path == EXPORT_ROUTE:
            self._private_export()
            self._note_action(EXPORT_ROUTE)
        else:
            self._read_run(path, query)

    def _read_run(self, path: str, query: dict[str, list[str]]) -> None:
        route = GET_ROUTES.get(path)
        if route is None:
            return self._refuse(404, "there is nothing here")
        result = route(self.server.life, _Query(query))
        if path in ("/api/life", "/api/poll"):
            if planned := automation.of(self.server, self):
                result = {**result, "automation": planned.state()}
            choices = self.server.run_choices(self)
            if choices is not None:
                result = {**result, "observation": self.server._observation.state}
                self._other_machine(result, choices)
                session = self._approval_session()
                if session and (pending := self._pending_approval(session, choices)):
                    result["approval_pending"] = pending.request_id
        if path == "/api/life":
            drafts = self.server.draft_store(self)
            library = self.server.prompt_library(self)
            preparer = self.server.run_preparer(drafts)
            models = bool(choices and drafts and self.server._catalog)
            options = choices is not None and preparer is not None
            result = {
                **result,
                "run_drafts": drafts is not None,
                "draft_models": models,
                "model_check": models,
                "model_preferences": bool(choices and drafts),
                "draft_options": options,
                "draft_options_preview": options,
                "draft_policy": options and self._policy_selection(choices) is not None,
                "draft_communication": self._communication() if drafts is not None else (),
                "run_prepare": preparer is not None,
                "run_library": self.server.run_library(self) is not None,
                "prompt_library": library is not None,
                "draft_openings": drafts is not None and library is not None,
                "checkpoints": self.server.checkpoint_view(self) is not None,
                "bookmarks": self.server.owner_run(self),
                "run_choices": choices is not None,
                "run_copy": choices is not None and drafts is not None and library is not None,
            }
            if choices is not None and (app := application.of(self.server.life)):
                result["app"] = app.info(self.server.life)
            if application.of(self.server.life):
                result["help"] = True
            if device := self._from_afar():
                result |= {"afar": True, "device": device}
                if app := application.of(self.server.life):
                    result["app_version"] = app.version
        return self._json(result)

    def _communication(self) -> tuple[str, ...]:
        """Only the application gives a run a machine, and one choice needs it."""
        with_machine = application.of(self.server.life) is not None
        return tuple(k for k in PORTABLE_COMMUNICATION if with_machine or k != "first_message")

    def _other_machine(self, result: dict, choices) -> None:
        app = application.of(self.server.life)
        if app and "status" in result:
            other = app.other_machine(self.server.life, choices.host.folders)
            result["status"] = {**result["status"], "other_machine": other}

    def _allow_start(self) -> None:
        try:
            return self._json(self.server.life.allow_start())
        except WindowError as error:
            return self._refuse(409, str(error))

    def _application_request(self, path: str, body: dict) -> None:
        """Another run's machine keeps this one from starting: shut it down."""
        life = self.server.life
        app, choices = application.of(life), self.server.run_choices(self)
        if app is None or choices is None:
            return self._refuse(404, "there is nothing here")
        try:
            if path == application.OFF:
                return self._json(app.machine_off(life, body, choices.host.folders()))
            return self._json(application.machine_off_progress(life, body))
        except WindowError as error:
            return self._refuse(409, str(error))

    def _copies_request(self, path: str, body: dict) -> None:
        """Where the copies of the runs go. With paths, so only for the owner at this PC."""
        server, posted = self.server, self.command == "POST"
        found, choices = server.copies, server.run_choices(self)
        if found is None or choices is None:
            return self._refuse(404, "there is nothing here")
        try:
            if not posted:
                return self._refuse(400, "Unexpected fields.") if body else self._json(found.look())
            if path == copies.RETURN_ROUTE:
                return self._json(
                    found.bring_back(body, lambda: server.run_choices(self) is choices)
                )
            return self._json((found.move if path == copies.RUN_ROUTE else found.choose)(body))
        except (copies.CopiesRefused, PlaceUnknown, ReturnRefused) as error:
            return self._refuse(409, str(error))
        except Exception:
            return self._refuse(503, "Not confirmed. Load the page again to see how it stands.")

    def _runs_request(self, path: str, body: dict) -> None:
        """The one list of runs. The same for the owner at this PC and on an added device: who has
        no key of the owner's never comes here."""
        found = self.server.runs
        if found is None or not self.server.owner_run(self):
            return self._refuse(404, "there is nothing here")
        try:
            if self.command != "POST":
                if any(len(values) != 1 for values in body.values()):
                    raise runs.Refused(400, "Choose one run.")
                given = {name: values[0] for name, values in body.items()}
                return self._json(found.read(path, given))
            return self._json(found.write(path, body), 202 if path == runs.START else 200)
        except runs.Refused as refused:
            return self._json(refused.answer, refused.status)
        except SelectionConflict:
            return self._refuse(409, runs.CHANGED, calm=True)
        except (SelectionError, DraftError, PromptError):
            return self._refuse(503, "The runs of this program could not be read now. Try again.")

    def _statistics(self, path: str, query: dict[str, list[str]]) -> None:
        if path == statistics.RUNS and (self.server.runs is None or not self.server.owner_run(self)):
            return self._refuse(404, "there is nothing here")
        self._json(statistics.read(self.server, path, query))

    def _approval_session(self) -> ApprovalSession | None:
        server = self.server
        session = server.life.approval_session
        if (
            type(session) is ApprovalSession
            and not server.closing
            and server.transition
            and server.transition.state == "open"
            and session.is_bound_to(server)
        ):
            return session
        return None

    def _pending_approval(self, session, choices):
        try:
            pending = session.pending()
            if (
                pending is not None
                and self.server.run_choices(self) is choices
                and self._approval_session() is session
            ):
                return pending
        except Exception:
            pass
        return None

    def _approval(self, payload: dict) -> None:
        choices = self.server.run_choices(self)
        session = self._approval_session() if choices else None
        if session is None:
            return self._refuse(403, "Approvals are unavailable for this window.")
        if self.command == "GET":
            if payload:
                return self._refuse(400, "Unexpected approval parameters.")
            pending = self._pending_approval(session, choices)
            return self._json({"pending": asdict(pending) if pending else None})
        if (
            payload.keys() != {"request_id", "allow"}
            or type(payload["request_id"]) is not str
            or not re.fullmatch("[0-9a-f]{64}", payload["request_id"])
            or type(payload["allow"]) is not bool
        ):
            return self._refuse(400, "Invalid approval decision.")

        def authorize():
            return (
                self.server.run_choices(self) is choices
                and self._approval_session() is session
                and not self.server._observation.state["enabled"]
            )

        try:
            recorded = session.decide(**payload, authorize=authorize)
        except Exception:
            return self._refuse(503, "The decision could not be confirmed.")
        return (
            self._json({"recorded": True})
            if recorded is True
            else self._refuse(409, "This request is no longer available.")
        )

    _restore_check = None

    def approves_switch(self, host, target: WindowServer) -> bool:
        """Recheck the submitting session and staged owner binding at the commit boundary."""
        return (
            self.server.run_choices(self) is self._switch_choices
            and self._switch_choices.host is host
            and target._choices is not None
            and target._choices.host is host
            and (self._restore_check is None or self._restore_check())
        )

    def _choice_request(self, payload: dict) -> None:
        choices = self.server.run_choices(self)
        if choices is None:
            return self._refuse(403, "Run selection is unavailable for this window.")
        path = urlsplit(self.path).path
        failure = "The active run could not be confirmed."
        status = 201 if path == run_choices.COPY else 200
        try:
            if path == run_choices.COPY:
                failure = "Draft creation could not be confirmed."
                drafts = self.server.draft_store(self)
                library = self.server.prompt_library(self)
                if drafts is None or library is None:
                    return self._refuse(403, "Copying settings is unavailable for this window.")
                result = run_drafts._public(choices.copy_settings(self, payload, drafts, library))
            elif path in (run_choices.METADATA, run_choices.TRASH):
                failure = "Run details could not be confirmed."
                result = (
                    choices.trash(self, payload)
                    if path == run_choices.TRASH
                    else choices.metadata(self.server, payload, write=self.command == "POST")
                )
            elif self.command == "POST":
                self._switch_choices = choices
                status, result = choices.switch(
                    self, payload, restore=path == checkpoints.RESTORE_ROUTE
                )
            else:
                result = choices.page(self.server, payload)
        except SelectionConflict as error:
            if type(error) is run_choices.SwitchRefused:

                self._json({"error": str(error)}, 409, {REASON_HEADER: "switch"})
            else:
                self._refuse(409, "The run changed, is missing or is busy.")
        except SelectionIncompatible as error:
            self._refuse(422, str(error))
        except SelectionUnavailable:
            self._refuse(503, failure)
        except SelectionError:
            self._refuse(
                400,
                "Invalid run details."
                if path == run_choices.METADATA
                else "Invalid run selection.",
            )
        except Exception:
            self._refuse(503, failure)
        else:
            self._json(result, status)

    def _checkpoint_request(self, payload: dict, *, branch: bool = False) -> None:
        view = self.server.checkpoint_view(self)
        if view is None or (branch and view.branch_directory is None):
            return self._refuse(403, "This checkpoint action is disabled for this window.")
        write = self.command == "POST"
        try:
            result = view.submit(payload, branch=branch) if write else view.page(payload)
        except CheckpointConflict:
            self._refuse(409, "The selected run or checkpoint changed or is busy.")
        except CheckpointNotHere as error:
            self._refuse(422, str(error))
        except CheckpointIncompatible:
            self._refuse(422, "This checkpoint cannot be used for a separate branch.")
        except CheckpointUnavailable:
            self._refuse(503, "The checkpoint request could not be confirmed.")
        except CheckpointError:
            self._refuse(400, "Invalid checkpoint request.")
        except Exception:
            self._refuse(503, "The checkpoint request could not be confirmed.")
        else:
            if branch and (choices := self.server.run_choices(self)):
                choices.register(self.server, result, view.branch_directory)
            if not write and view.branch_directory and (choices := self.server.run_choices(self)):
                choices.offer_restore(self.server, view, result)
            if not write:
                result["delete_available"] = bool(
                    self.server._needed or self.server.run_choices(self)
                )
            self._json(result, 200 if not write else 202 if "work" in result else 201)

    def _checkpoint_change(self, path: str, body: dict) -> None:
        """Rename, delete or schedule. Every reason given here is a fixed sentence."""
        server = self.server
        view = server.checkpoint_view(self)
        if view is None:
            return self._refuse(403, "This checkpoint action is disabled for this window.")

        def needed(key: str) -> bool:
            try:
                if choices := server.run_choices(self):
                    return choices.needs(server, key)
                if server._needed:
                    return server._needed(key)
            except Exception:
                pass
            raise CheckpointNeeded(
                "It cannot be told whether another run needs this checkpoint. It is kept."
            )

        try:
            result = view.change(path, body, needed=needed)
            return self._json(result, 202 if "work" in result else 200)
        except CheckpointError as error:
            status = next(code for kind, code in _CHECKPOINT_STATUS if isinstance(error, kind))
            return self._refuse(status, str(error))
        except Exception:
            return self._refuse(503, "The checkpoint request could not be confirmed.")

    def _library_page(self, query: dict[str, list[str]]) -> None:
        library = self.server.run_library(self)
        if library is None:
            return self._refuse(403, "Run library is disabled for this window.")
        offsets = query.get("offset", ["0"])
        if (
            query.keys() - {"offset"}
            or len(offsets) != 1
            or not re.fullmatch("[0-9]{1,9}", offsets[0])
        ):
            return self._refuse(400, "Invalid run library page.")
        offset = int(offsets[0])
        try:
            rows = library.page(offset=offset)
        except Exception:
            return self._refuse(503, "Run library is unavailable.")
        end = offset + len(rows)
        return self._json(
            {
                "runs": [
                    {
                        "run_id": row.run_id,
                        "name": row.name,
                        "kind": row.kind,
                        "evidence": row.evidence,
                        "model": row.model,
                        "context_tokens": row.context_tokens,
                    }
                    for row in rows
                ],
                "next_offset": end if end < len(library) else None,
            }
        )

    def _prompt_request(self, action: Callable, payload: dict) -> None:
        library = self.server.prompt_library(self)
        if library is None:
            return self._refuse(403, "Prompt library is disabled for this window.")
        try:
            result = action(library, payload)
            if (
                action is prompts.read
                and "prompt_id" in payload
                and result is not None
                and self.server.draft_store(self) is not None
            ):
                result = prompts.reviewed(result)
        except PromptConflict:
            self._refuse(409, "The prompt changed or was hidden.")
        except PromptUnavailable:
            self._refuse(503, "Prompt storage is unavailable.")
        except PromptError:
            self._refuse(400, "Invalid prompt request.")
        except Exception:
            self._refuse(503, "Prompt storage is unavailable.")
        else:
            if result is None:
                self._refuse(404, "Prompt not found.")
            else:
                self._json(result)

    def _bookmark_request(self, action: Callable, payload: dict) -> None:
        if not self.server.owner_run(self):
            return self._refuse(403, "Bookmarks are not available for this run.")
        try:
            return self._json(action(self.server.life, payload))
        except MarkConflict as error:
            return self._refuse(409, str(error))
        except MarksUnavailable:
            return self._refuse(
                503, "The bookmarks file on the PC could not be used. It was left as it was."
            )
        except MarkError as error:
            return self._refuse(400, str(error))
        except Exception:
            return self._refuse(503, "The bookmark request could not be confirmed.")

    def _storage_request(self, path: str, payload: dict) -> None:
        """Sizes and backups for every window. A check only for a run of the owner's."""
        server, can_check = self.server, self.server.owner_run(self)
        if payload:
            return self._refuse(400, "Unexpected storage parameters.")
        try:
            if path == storage.ROUTE:
                view = server.checkpoint_view(self)
                return self._json(storage.overview(server.life, view and view._service))
            if path == storage.VERIFY_ROUTE:
                if not can_check:
                    return self._refuse(403, "Backups cannot be checked from this window.")
                if server.life.db.waiting:
                    return self._refuse(409, "There is no backup before the first start.")
                server.backup_check.start()
            return self._json(
                storage.backups(server.life, server.backup_check, can_check=can_check)
            )
        except Exception:
            return self._refuse(503, "The storage information could not be read.")

    def _automation_request(self, path: str, payload: dict) -> None:
        status, result = automation.answer(self, path, payload)
        self._json(result, status)

    def _machine_request(self, _path: str, payload: dict) -> None:
        status, result = machine.answer(self, payload)
        self._json(result, status)

    def _opening_request(self, action: Callable, payload: dict) -> None:
        store = self.server.draft_store(self)
        library = self.server.prompt_library(self)
        if store is None or library is None:
            return self._refuse(403, "Draft openings are disabled for this window.")
        try:
            result = action(store, library, payload)
        except (DraftConflict, PromptConflict):
            return self._refuse(409, "The selected draft or opening changed or is missing.")
        except (DraftUnavailable, PromptUnavailable):
            return self._refuse(503, "Draft opening storage is unavailable.")
        except (DraftError, PromptError):
            return self._refuse(400, "Invalid draft opening request.")
        except Exception:
            return self._refuse(503, "Draft opening storage is unavailable.")
        return self._json(result)

    def _model_request(self, path: str, payload: dict) -> None:
        catalog = self.server._catalog
        choices = self.server.run_choices(self)
        preferences = path == run_drafts.PREFERENCES_ROUTE
        if choices is None or (not preferences and catalog is None):
            return self._refuse(403, "Model choices are disabled for this window.")
        write = self.command == "POST"
        if preferences:
            action = partial(run_drafts.preferences, catalog=catalog, write=write)
        elif path == run_drafts.CHECK_ROUTE:
            action = partial(self._check_model, choices, catalog)
        else:
            action = catalog.select if write else catalog.page
        return self._draft_request(action, payload)

    def _check_model(self, choices, catalog, store, payload):
        def require_access():
            if (
                self.server.draft_store(self) is not store
                or self.server.run_choices(self) is not choices
                or self.server._catalog is not catalog
            ):
                raise DraftConflict("Model check access changed.")

        if not self.server._model_check.acquire(blocking=False):
            raise DraftConflict("A model check is already in progress.")
        try:
            require_access()
            report = catalog.check(payload)
            require_access()
            return report
        finally:
            self.server._model_check.release()

    def _policy_selection(self, choices):
        """Only a host that provisions approvals for future runs may offer Ask."""
        server = self.server
        session = server.life.approval_session
        if (
            choices is None
            or server.closing
            or server._policy_binding != (choices, server._preparer, server._catalog, session)
            or (session is not None and self._approval_session() is not session)
        ):
            return None
        try:
            return choices._current(server)[1]
        except SelectionError:
            return None

    def _options_request(self, path: str, payload: dict) -> None:
        choices = self.server.run_choices(self)
        policy = path == run_drafts.POLICY_ROUTE
        current = self._policy_selection(choices) if policy else None
        if choices is None or not self.server._preparer or (policy and current is None):
            why = choices.refusal(self.server) if choices and policy else ""
            return self._json(
                {"error": why or "Draft options are disabled for this window."},
                403,
                {REASON_HEADER: "run"} if why else None,
            )

        def options(store, fields):
            preparer = self.server.run_preparer(store)
            if preparer is None:
                raise DraftConflict("The draft store changed.")
            if policy:
                edit = run_drafts.save_policy if self.command == "POST" else run_drafts.read_policy
                return edit(
                    store,
                    preparer,
                    self.server._catalog,
                    fields,
                    authorize=lambda: (
                        self.server.draft_store(self) is store
                        and self.server.run_choices(self) is choices
                        and self._policy_selection(choices) == current
                    ),
                )
            action = "read" if self.command == "GET" else "save"
            if path == run_drafts.PREVIEW_ROUTE:
                action = "preview"
            return run_drafts.options(store, preparer, self.server._catalog, fields, action=action)

        return self._draft_request(options, payload)

    def _draft_request(self, action: Callable, payload: dict) -> None:
        store = self.server.draft_store(self)
        if store is None:
            return self._refuse(403, "Run drafts are disabled for this window.")
        try:
            result = action(store, payload)
        except (DraftConflict, MachineRefused) as error:
            return self._refuse(409, str(error))
        except (DraftUnavailable, PreparationError):
            return self._refuse(503, "Draft storage is unavailable.")
        except DraftError as error:
            fits = {"fits": error.fits} if isinstance(error, LimitsRefused) else {}
            return self._json({"error": str(error), **fits}, 400)
        except Exception:
            return self._refuse(503, "Draft storage is unavailable.")
        return self._json(result)

    def _prepare_request(self, body: dict) -> None:
        store = self.server.draft_store(self)
        binding = self.server._preparer
        preparer = self.server.run_preparer(store)
        choices = self.server.run_choices(self)
        catalog = self.server._catalog
        selected = "model_id" in body or "model_revision" in body
        current = self._policy_selection(choices) if "tool_policy" in body else None
        library = self.server.prompt_library(self) if "opening_sha256" in body else None
        if (
            preparer is None
            or ("opening_sha256" in body and library is None)
            or (selected and (catalog is None or choices is None))
            or ("options" in body and choices is None)
            or ("tool_policy" in body and current is None)
        ):
            return self._refuse(403, "Run preparation is disabled for this window.")
        try:

            if choices:
                version = run_drafts._version(body.get("version"))
                draft = store.get(body.get("draft_id"))
                if not draft or draft.version != version:
                    raise DraftConflict
            models = catalog.current() if selected else None
            self.server.preparing.add(self)
            result = run_drafts.prepare(
                preparer,
                body,
                authorize=lambda: (
                    self.server._preparer is binding
                    and self.server.draft_store(self) is store
                    and self.server.run_choices(self) is choices
                    and (library is None or self.server.prompt_library(self) is library)
                    and self.server._catalog is catalog
                    and (not selected or catalog.current() is models)
                    and (current is None or self._policy_selection(choices) == current)
                ),
            )
        except (DraftConflict, MachineRefused) as error:
            changed = "The draft changed, is missing or was already prepared."
            words = str(error) if type(error) in (MachineRefused, ModelNeeded) else changed
            return self._refuse(409, words)
        except (DraftUnavailable, PreparationError):
            return self._refuse(503, "Run preparation could not be confirmed.")
        except DraftError:
            return self._refuse(400, "Invalid draft selection.")
        except Exception:
            return self._refuse(503, "Run preparation could not be confirmed.")
        finally:
            self.server.preparing.discard(self)
        if (
            choices
            and binding
            and binding[1] is preparer
            and self.server.run_choices(self) is choices
            and self.server._preparer is binding
        ):
            choices.register(
                self.server,
                result,
                binding[2],
                draft,
                approved_preparer=preparer,
                approved_opening_sha256=body.get("opening_sha256"),
            )
        return self._json(result, 201)

    def _page(self) -> None:
        name = "view.html" if self._view else "index.html"
        html = (STATIC / name).read_text(encoding="utf-8")
        server = self.server
        for mark, value in (
            ("TOKEN", "" if self._view else server.token),
            ("RUN", self._marks().get(identity.RUN_HEADER, "")),
            ("START", server.started),
            ("APP", "yes" if application.of(server.life) else ""),
        ):
            html = html.replace("{{" + mark + "}}", value)
        html = _named(html, markup.escape)
        extra = {} if self._view else {"Permissions-Policy": LISTENS}
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8", extra)

    def _worker(self) -> None:
        body = (STATIC / "sw.js").read_text(encoding="utf-8")
        body = body.replace('"{{PAGE}}"', json.dumps(OFFLINE_PAGE)).replace('"{{CSP}}"', json.dumps(OFFLINE_CSP))
        self._send(200, body.encode("utf-8"), "text/javascript; charset=utf-8")

    def _static(self, name: str) -> None:
        if name not in STATIC_FILES:
            return self._refuse(404, "there is nothing here")
        body = (STATIC / name).read_bytes()
        if name.endswith(".webmanifest"):
            body = _named(body.decode("utf-8"), lambda value: json.dumps(value)[1:-1]).encode("utf-8")
        self._send(200, body, STATIC_FILES[name])

    def _live(self, q: "_Query") -> None:
        """The reply being written, as it comes: one line of JSON for each look that found something
        new, for at most `hold` seconds. The first line is sent at once, whatever it holds."""
        life = self.server.life
        reply, at = q.text("reply"), q.int("from", 0)
        end = time.monotonic() + min(q.int("hold", 0), LIVE_HOLD_MAX)
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Connection", "close")
        for k, v in {**SAFETY_HEADERS, **self._marks()}.items():
            self.send_header(k, v)
        try:
            self.end_headers()
            live, looked, said, sent = None, -LIVE_STATE_LOOK, None, 0.0
            while self._serving():
                now = time.monotonic()
                if now - looked >= LIVE_STATE_LOOK:
                    live, looked = life.live_state() if life.mode.live else None, now
                out = life.live_reply(reply, at, live, looked=True)
                if out.get("next") is not None:
                    reply, at = out["reply"], out["next"]
                state = (out["reply"], out["live"], out["state"], out.get("tail"))
                if out.get("pieces") or state != said or now - sent >= LIVE_BEAT:
                    self.wfile.write(to_json(out) + b"\n")
                    said, sent = state, now
                if now >= end:
                    return
                time.sleep(LIVE_LOOK if out["live"] else LIVE_IDLE_LOOK)
        except HungUp:
            return
        except Exception as error:
            self.server.note_fault(error)

    def _serving(self) -> bool:
        """Whether a long answer may go on."""
        return self.server._serving()

    def _private_export(self) -> None:
        """The owner's private export as a download, a piece at a time. One cut short is shorter
        than the length it was announced with, so the browser reports it as failed."""
        name = time.strftime("private-export-%Y-%m-%d-%H%M.json")
        with self.server.life.private_export() as file:
            size = file.seek(0, 2)
            file.seek(0)
            self.close_connection = True
            try:
                self._head(
                    200,
                    size,
                    "application/json; charset=utf-8",
                    {"Content-Disposition": f'attachment; filename="{name}"'},
                )
                while self._serving() and (piece := file.read(EXPORT_PIECE)):
                    self.wfile.write(piece)
            except OSError:
                return

    def _screen(self) -> None:
        life = self.server.life
        if life.screen is None:
            return self._json({"screen": "none", "words": "this life has no machine"}, 200)
        if words := application.another_runs(life):
            return self._json({"screen": "off", "words": words}, 503)
        try:
            pic = life.screen.picture()
        except ScreenUnavailable as e:


            return self._json({"screen": "off" if e.off else "unavailable", "words": str(e)}, 503)
        self._send(200, pic.png, "image/png", {"X-Screen-Time": f"{pic.ts:.3f}",
                                               "X-Screen-Size": f"{pic.width}x{pic.height}"})

    def _picture(self, rest: str) -> None:
        item, _, n = rest.partition("/")
        if not item.isdigit() or (n and not n.isdigit()):
            return self._refuse(400, "a picture is asked for by item number only")
        data, media = self.server.life.picture(int(item), int(n or 0))
        self._send(200, data, media)

    def _message_file(self, path: str) -> None:
        """A file that came with a message: a small picture to be shown, or a download."""
        life = self.server.life
        try:
            if path.startswith(message_files.SHOW):
                file, media = message_files.to_show(life, path[len(message_files.SHOW) :])
                return self._send(200, file.read_bytes(), media, message_files.LOCKED)
            file, head = message_files.to_save(life, path[len(message_files.GET) :])
            source = file.open("rb")
        except (FilesRefused, OSError) as e:
            words = str(e) if isinstance(e, FilesRefused) else "The file could not be read."
            return self._refuse(404, words)
        with source:
            size = os.fstat(source.fileno()).st_size
            self.close_connection = True
            with suppress(OSError):
                self._head(200, size, "application/octet-stream", head)
                while self._serving() and (piece := source.read(message_files.PIECE)):
                    self.wfile.write(piece)



    def do_POST(self) -> None:
        self._with_body(self._post)

    def _with_body(self, answer: Callable[[], Any]) -> None:
        sizes = self.headers.get_all("Content-Length") or ["0"]
        known = len(sizes) == 1 and sizes[0].isdecimal() and "Transfer-Encoding" not in self.headers
        self._unread = int(sizes[0]) if known else None
        try:
            answer()
            self._drop_body()
        except HungUp:
            self.close_connection = True

    def _drop_body(self) -> None:
        """A request can be refused before its body is read. What is left of it would be taken for
        the next request on this connection. Closing the connection over it resets it, and the
        browser can lose the answer with it. So it is read and thrown away, within limits."""
        if self._unread == 0:
            return
        end, room = time.monotonic() + DROP_SECONDS, MAX_BODY
        before = self.connection.gettimeout()
        try:
            if self._unread is None:
                self.connection.shutdown(socket.SHUT_WR)
            while self._unread != 0 and room > 0 and (wait := end - time.monotonic()) > 0:
                self.connection.settimeout(wait)
                piece = self.rfile.read1(min(room, self._unread or room, 65536))
                if not piece:
                    break
                room -= len(piece)
                if self._unread is not None:
                    self._unread -= len(piece)
            self.connection.settimeout(before)
        except OSError:
            pass
        if self._unread != 0:
            self.close_connection = True

    def _post(self) -> None:
        self._known = False
        if not self._host_ok():
            return self._refuse(421, f"open the window at {self.server.origin}")
        if self.headers.get("Origin") != self.server.origin or not self._site_ok():
            return self._refuse_foreign("refused: this request did not come from the window's own page")
        path = urlsplit(self.path).path
        role = self._enter()
        if role == access.VIEW and not access.may(role, path):
            return self._not_for_view()
        if role != access.OWNER or not self._same(self.headers.get(TOKEN_HEADER, "")):
            if role is None:
                self._note_refused()
            extra = {access.STATE_HEADER: self._closed or "key"}
            return self._json(
                {"error": "refused: the window's token is missing or wrong"}, 403, extra
            )
        kind = self.headers.get("Content-Type", "").split(";")[0].strip()
        if sys.platform != "win32" and path.startswith("/api/dictation"):
            return self._macos_dictation(path, kind)
        if kind != "application/json":
            return self._refuse(415, "refused: the window's own page sends JSON only")
        self._status = 0
        try:
            return self._post_body()
        finally:
            self._note_action(path)

    def _macos_dictation(self, path: str, kind: str) -> None:
        from urllib.parse import parse_qs

        from . import macos_dictation

        length = int(self.headers.get("Content-Length") or 0)
        if length > macos_dictation.MOST:
            return self._refuse(413, "that is too large to send")
        raw = self.rfile.read(length) if length else b""
        self._unread = 0
        query = parse_qs(urlsplit(self.path).query)
        body = None
        sound = b""
        if path == macos_dictation.SOUND:
            if kind != "application/octet-stream":
                return self._refuse(415, "the sound is sent as bytes")
            sound = raw
        elif raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeError):
                return self._refuse(400, "that request was not understood")
        status, said = macos_dictation.answer(path, body, sound, query)
        return self._json(said, status)

    def _post_body(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._refuse(400, "a request with no length")
        url = urlsplit(self.path)
        limit = OWNER_POST_LIMITS.get(url.path, MAX_BODY)
        if not 0 <= length <= limit:
            self.close_connection = True
            return self._refuse(413, "that is too large to send")
        try:
            data = self.rfile.read(length)
            self._unread = self._unread and 0
            body = _command(data, length)
        except (ValueError, RecursionError):
            return self._refuse(400, "that request was not understood")
        named = body.pop(identity.FIELD, None)
        self._page_id = access.page_number(body.pop(access.PAGE_FIELD, None))
        if url.path not in identity.ALWAYS and self._page_refused(named):
            return None
        guard = self.server._observation
        if guard is not None and url.path in _INTERVENTIONS:
            return guard.admit(self, url, body)
        return self._dispatch(url, body)

    def _dispatch(self, url, body: dict) -> None:
        if url.path in OWNER_POST_LIMITS:
            if url.query:
                return self._refuse(400, "Use only the submitted fields.")
            if url.path in bookmarks.WRITES:
                return self._bookmark_request(bookmarks.WRITES[url.path], body)
            for writes, change in (
                (checkpoints.CHANGES, self._checkpoint_change),
                (access.WRITES, self._access_change),
                (automation.WRITES, self._automation_request),
                ((machine.ROUTE,), self._machine_request),
                ((application.OFF, application.OFF_PROGRESS), self._application_request),
                (copies.WRITES, self._copies_request),
                (runs.WRITES, self._runs_request),
            ):
                if url.path in writes:
                    return change(url.path, body)
            if url.path == storage.VERIFY_ROUTE:
                return self._storage_request(url.path, body)
            if url.path == ALLOW_ROUTE:
                return self._allow_start()
            return self._owner_post(url, body)
        return self._post_api(url.path, body)

    def _owner_post(self, url, body: dict) -> None:
        if url.path == OBSERVATION_ROUTE:
            self._set_observation(body)
        elif url.path == APPROVAL_ROUTE:
            self._approval(body)
        elif url.path in (checkpoints.ROUTE, checkpoints.BRANCH_ROUTE):
            self._checkpoint_request(body, branch=url.path == checkpoints.BRANCH_ROUTE)
        elif url.path in (
            checkpoints.RESTORE_ROUTE,
            run_choices.ROUTE,
            run_choices.METADATA,
            run_choices.COPY,
            run_choices.TRASH,
        ):
            self._choice_request(body)
        elif url.path == prompts.ROUTE:
            self._prompt_request(prompts.save, body)
        elif url.path in prompts.CHANGES:
            self._prompt_request(prompts.CHANGES[url.path], body)
        elif url.path == run_drafts.OPENING_ROUTE:
            self._opening_request(run_drafts.choose, body)
        elif url.path in (
            run_drafts.MODEL_ROUTE,
            run_drafts.PREFERENCES_ROUTE,
            run_drafts.CHECK_ROUTE,
        ):
            self._model_request(url.path, body)
        elif url.path in (
            run_drafts.OPTIONS_ROUTE,
            run_drafts.PREVIEW_ROUTE,
            run_drafts.POLICY_ROUTE,
        ):
            self._options_request(url.path, body)
        elif url.path == run_drafts.PREPARE_ROUTE:
            self._prepare_request(body)
        else:
            catalog = self.server._catalog
            if catalog and "draft_id" not in body and self.server.run_choices(self) is None:
                catalog = None
            life = self.server.life
            save = partial(
                run_drafts.save,
                catalog=catalog,
                machine=application.machine_of(life),
                shown=model_of(life.folder) if catalog and catalog.named else None,
            )
            self._draft_request(save, body)

    def _set_observation(self, body: dict) -> None:
        if self.server.run_choices(self) is None:
            return self._refuse(403, "Observation mode is unavailable for this viewer.")
        if (
            body.keys() != {"enabled", "revision"}
            or type(body["enabled"]) is not bool
            or type(body["revision"]) is not int
            or not 0 <= body["revision"] < 2**53
        ):
            return self._refuse(400, "Invalid observation mode settings.")
        result = self.server._observation.change(body["enabled"], body["revision"])
        if result is None:
            return self._refuse(409, "Observation mode changed or an action is in progress.")
        return self._json(result)

    def _post_api(self, path: str, body: dict) -> None:
        route = POST_ROUTES.get(path)
        if route is None:
            return self._refuse(404, "there is nothing here")
        try:
            at_any_time = path == internet.ROUTE or path.startswith("/api/power/")
            if not at_any_time and self.server.life.db.waiting:
                raise WindowError("Start the run first.")
            life = self.server.life
            if path == "/api/power/start":
                runs.startable(self.server)
            result = route(life, body)
            if path in identity.ALWAYS:
                run_id = self.server.identity.known()
                result = {**result, "run": getattr(life, "name", ""), "run_id": run_id}
            return self._json(result)
        except WindowError as e:
            return self._refuse(e.status, str(e), **e.more)
        except Exception as e:
            return self._refuse(500, f"the window could not do that: {type(e).__name__}: {e}")

    def do_PUT(self) -> None:
        self._with_body(partial(self._refuse, 405, "not here"))

    do_DELETE = do_PATCH = do_OPTIONS = do_PUT


class _GuardedHandler(Handler):
    """Only the opt-in viewer adds admission around the existing request handlers."""

    def _site_ok(self):
        if self.headers.get("Sec-Fetch-Site") != "same-site":
            return super()._site_ok()
        return (
            self.command == "GET"
            and self.server._choices is not None
            and re.fullmatch(r"/\?t=[A-Za-z0-9_-]{43}", self.path) is not None
            and self.headers.get_all("Sec-Fetch-Mode") == ["navigate"]
            and self.headers.get_all("Sec-Fetch-Dest") == ["document"]
            and "Origin" not in self.headers
        )

    def _admit(self, action, *args, post_path=None):
        with self.server.transition.request(self, post_path) as admitted:
            if not admitted:
                self.close_connection = True
                return self._refuse(409, "This viewer is switching runs or has retired.")
            return action(*args)

    def _open_page(self, token):
        if self.headers.get("Sec-Fetch-Site") == "same-site":
            return self._admit(self._switch_entry, token)
        if not self._same(token):
            return super()._open_page(token)
        return self._admit(super()._open_page, token)

    def _switch_entry(self, token):
        choices = self.server._choices
        if not choices or not choices.redeem(self, token):
            return self._refuse(403, "This run switch link is unavailable.")

        body = b'<!doctype html><meta http-equiv="refresh" content="0;url=/">'
        return self._send(200, body, "text/html; charset=utf-8", {"Set-Cookie": self._cookie()})

    def _get_page(self, path, query):


        if path in (runs.START, runs.SIZE):
            return super()._get_page(path, query)
        return self._admit(super()._get_page, path, query)

    def _post_body(self):
        return self._admit(super()._post_body, post_path=urlsplit(self.path).path)


def _command(data: bytes, length: int) -> dict:
    if len(data) != length:
        raise ValueError
    body = json.loads(data, object_pairs_hook=_unique_keys)
    if not isinstance(body, dict):
        raise ValueError
    return body


def _unique_keys(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


class _Query:
    def __init__(self, q: dict[str, list[str]]):
        self.q = q

    def text(self, key: str, default: str = "") -> str:
        return self.q.get(key, [default])[0]

    def int(self, key: str, default: Optional[int] = None) -> Optional[int]:
        value = self.text(key)
        try:
            return int(value) if value else default
        except ValueError:
            raise WindowError(f"{key} must be a whole number") from None

    def groups(self) -> Optional[list[str]]:
        value = self.text("groups")
        return [g for g in value.split(",") if g] if value else None


def _items(life: Life, q: _Query) -> dict:
    groups = q.groups()
    if q.int("around") is not None:
        return {"items": life.items_around(q.int("around"), groups)}
    if q.int("after") is not None:
        return {"items": life.items_after(q.int("after"), groups)}
    before = q.int("before")
    return {"items": life.items_before(before if before is not None else life.last_id() + 1, groups)}


GET_ROUTES: dict[str, Callable[[Life, _Query], Any]] = {
    "/api/life": lambda life, q: life.info(),
    "/api/stop-work": lambda life, _q: life.stop_work(),
    "/api/poll": lambda life, q: life.poll(q.int("after", 0), q.groups()),
    "/api/live": lambda life, q: life.live_reply(q.text("reply"), q.int("from", 0)),
    "/api/items": _items,
    "/api/item": lambda life, q: life.item(q.int("id", 0)),
    "/api/search": lambda life, q: life.search_page(q.text("q"), q.groups(), q.int("before")),
    "/api/mail": lambda life, q: life.conversation(q.int("before")),
    "/api/files": lambda life, _q: {"batches": message_files.begun(life)},
    "/api/notes": lambda life, q: {"versions": life.notes_versions()},
    "/api/notes/text": lambda life, q: life.notes_text(q.int("id", 0)),
    "/api/notes/diff": lambda life, q: {"lines": life.notes_diff(q.int("a", 0), q.int("b", 0))},
    "/api/journal": lambda life, q: {"entries": life.journal()},
    "/api/alarms": lambda life, q: {"alarms": life.alarms()},
    "/api/health": lambda life, q: life.health(),
    "/api/stats": lambda life, q: life.stats(fresh=q.text("fresh") == "1"),
    "/api/hostlog": lambda life, q: {"lines": life.host_log()},
    internet.ROUTE: lambda life, _q: internet.read(life),
    "/api/egress": lambda life, q: life.egress(
        q.text("host"), paged=q.text("paged") == "1", before=q.text("before")
    ),
    "/api/contexts": lambda life, q: life.contexts(q.int("before")),
    "/api/contexts/handover": lambda life, q: life.handover(q.int("no", 0)),
    "/api/timeline": lambda life, q: life.timeline(q.int("after", 0), q.int("before")),
    "/api/timeline/since": lambda life, q: life.events_since(q.int("item", 0)),
    "/api/diagnostics": lambda life, _: life.diagnostics(),
    "/api/diagnostics/runs": lambda life, q: life.runs(q.int("before")),
    "/api/diagnostics/setups": lambda life, q: life.setups(q.int("before")),
    "/api/away": lambda life, q: life.away(q.int("since", 0), q.int("before")),
    "/api/alerts": lambda life, q: life.alert_history(q.int("since", 0), q.int("before")),
}

if sys.platform != "win32":
    from . import macos_dictation

    GET_ROUTES["/api/dictation"] = lambda life, _q: macos_dictation.shown()



COMMANDS = frozenset(
    ("/help", "/status", "/stop", "/start", "/find", "/rename", "/save", "/switch", "/new")
)


def _no_command(body: dict) -> None:
    first = str(body.get("text", "")).split(maxsplit=1)[:1]
    if first and first[0].lower() in COMMANDS and body.get("as_message") is not True:
        raise WindowError("This is a command, not a message.", status=409, reason="command")


def _send_mail(life: Life, body: dict) -> dict:
    _no_command(body)
    return life.send(str(body.get("text", "")), _attachment(body), body.get("pictures") or None,
                     message_id=body.get("message_id"), at_once=body.get("now") is True,
                     files=body.get("files"))


def _for_files(act: Callable[[Life, dict], dict]) -> Callable[[Life, dict], dict]:
    def answer(life: Life, body: dict) -> dict:
        try:
            return act(life, body)
        except FilesRefused as e:
            status = 409 if e.reason == "at" else 400
            raise WindowError(str(e), status=status, reason=e.reason, **e.more) from None

    return answer


def _piece(life: Life, body: dict) -> dict:
    try:
        data = base64.b64decode(str(body.get("data", "")), validate=True)
    except ValueError:
        raise FilesRefused("The piece could not be read.") from None
    return message_files.uploads(life).piece(body.get("batch"), body.get("n"), body.get("at"), data)


def _drop_files(life: Life, body: dict) -> dict:
    numbers = body.get("n")
    if numbers is not None and type(numbers) is not list:
        raise FilesRefused("Name the files by their numbers.")
    return message_files.uploads(life).drop(body.get("batch"), numbers)


def _of_waiting(body: dict) -> tuple[str, str]:
    """Which waiting message, and the mark of the text that the page showed."""
    name, mark = body.get("file"), body.get("revision")
    if type(name) is not str or type(mark) is not str:
        raise WindowError("Name the waiting message and its revision.")
    return name, mark


def _change_mail(life: Life, body: dict) -> dict:
    if type(body.get("text")) is not str:
        raise WindowError("Write the message as text.")
    _no_command(body)
    return life.change_mail(*_of_waiting(body), body["text"])


def _attachment(body: dict) -> Optional[dict]:
    att = body.get("attachment")
    return att if isinstance(att, dict) else None


def _compose(life: Life, body: dict) -> dict:
    out = life.compose(str(body.get("text", "")), _attachment(body))
    out.pop("_raw")
    return out


def _pc(life: Life, body: dict) -> dict:
    if not isinstance(body.get("on"), bool):
        raise WindowError("The PC switch needs an explicit on or off choice.")
    return life.set_pc(body["on"])


def _start(life: Life, _body: dict) -> dict:
    app = application.of(life)
    return app.launch(life.power_start) if app else life.power_start()


POST_ROUTES: dict[str, Callable[[Life, dict], Any]] = {
    "/api/send": _send_mail,
    "/api/files/begin": _for_files(
        lambda life, body: message_files.uploads(life).begin(body.get("batch"), body.get("files"))
    ),
    "/api/files/piece": _for_files(_piece),
    "/api/files/drop": _for_files(_drop_files),
    "/api/files/forget": _for_files(message_files.forget),
    "/api/compose": _compose,
    "/api/mail/change": _change_mail,
    "/api/mail/withdraw": lambda life, body: life.withdraw_mail(*_of_waiting(body)),
    "/api/mail/now": lambda life, body: life.deliver_now(*_of_waiting(body)),
    "/api/mail/read": lambda life, body: {"marked": life.mark_seen(body.get("items"))},
    "/api/pc": _pc,
    internet.ROUTE: internet.change,
    "/api/power/start": _start,
    STOP_MODEL: lambda life, _body: life.stop_model(),
    "/api/power/stop": lambda life, body: life.power_stop(body.get("machine") is True),
    "/api/power/emergency": lambda life, body: life.power_emergency(),
    "/api/power/emergency-progress": lambda life, body: life.power_emergency_progress(),
    "/api/power/stop-progress": lambda life, body: life.power_stop_progress(),
    "/api/power/start-progress": lambda life, body: life.power_start_progress(),
}


def serve(life: Life, port: int = DEFAULT_PORT, host: str = HOST,
          ready: Optional[Callable[[WindowServer], None]] = None) -> None:
    server = WindowServer(life, port, host)
    if ready:
        ready(server)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()


def start_in_thread(life: Life, port: int = 0) -> tuple[WindowServer, threading.Thread]:
    """For tests: a window on a free port, served from a thread."""
    server = WindowServer(life, port)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1},
                              daemon=True)
    thread.start()
    return server, thread


__all__ = ["WindowServer", "serve", "start_in_thread", "HOST", "DEFAULT_PORT"]
