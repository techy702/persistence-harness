"""The four tools for the model's machine: shell, web_search, read_page and desktop.

They are added to the toolbox after the memory tools, always in the same order
and with the same wording, so the tool list never changes during a life. What
a page or a search says is site-chosen text: it is cleaned of control markers
and quoted line by line, so nothing in it can pass for a line of the harness."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from . import archive as A
from . import proxy_limits
from .config import Settings, has_messages
from .control import host_log, write_alert
from .naming import canonical, saved, second, shorter, tool, unsaid
from .text import in_words, one_line, utc_stamp
from .toolcheck import echo
from .tools import (MAX_ITEM_NUMBER, ToolBox, ToolResult, own_texts, search_description,
                    with_texts)
from .wake import fmt_ts
from .world.clean import quote_web, strip_control_markers
from .world.desktop import (
    BUTTONS,
    MAX_SCROLL,
    Desktop,
    DesktopError,
    DesktopUnavailable,
    InputUnconfirmed,
    QmpDesktop,
    png_size,
)
from .world.files import Files, ShellFiles
from .world.runs import FOLDER as RUNS_FOLDER, Ledger
from .world.shell import (
    MAX_BYTES,
    RELAY_CAP,
    RELAY_DIR,
    RELAY_MAX_ENTRIES,
    TIMEOUT_UNKNOWN,
    CommandTooLong,
    CommandUnconfirmed,
    MachineUnreachable,
    Shell,
    SshShell,
    measure,
)
from .world.outline import page_item
from .world.web import (MAX_PAGE_BYTES, SHELL_BYTES_FOR_PAGES, CurlFetcher, FetchError, Fetcher,
                        NotTheTunnel, Page, PageParts, SearchEngine, SearchHit, SiteResults, decoded_address,
                        encoded_address, origin_of, page_parts, page_text)
from .world.websearch import RESULTS_PER_SITE, WebSearch



NO_TEXT = "[no text was found on this page; read_page does not run a page's scripts]"

SHORT_LINKS = ("[links to pages at {site} are followed by the rest of their address, which "
               "begins with /; read_page takes that with from_item, the number of this "
               "archive item]")



TOO_LONG = "{tool} was not run: {what} is too long to be sent to your machine ({n:,} characters{sent})."
TOO_LONG_ROOM = "; at most {room:,} fit"
TOO_LONG_SENT = ", {share:,} once {why}"
QUOTES_ESCAPED = "its quotation marks are escaped"
BEYOND_FFFF = "each character beyond U+FFFF is counted as two"
IN_AN_ADDRESS = "written into a web address"


def too_long(tool: str, what: str, value: str, e: CommandTooLong, address: bool = False
             ) -> ToolResult:
    """The refusal of a call whose `value` was too long to be sent (nothing was started). Where
    what it takes as sent differs from its length, the clause says why, naming only what applies:
    put into a web address (`address`, a query: percent-encoded, ASCII); else its quotation marks
    escaped, and characters beyond U+FFFF counted as two UTF-16 units (shell.line_units)."""
    sent = ""
    if e.share is not None and e.room is not None:
        if e.share != len(value):
            why = [IN_AN_ADDRESS] if address else (
                ([QUOTES_ESCAPED] if "'" in value or '"' in value else [])
                + ([BEYOND_FFFF] if any(ord(c) > 0xFFFF for c in value) else []))
            sent = TOO_LONG_SENT.format(share=e.share, why=" and ".join(why) or "sent")
        sent += TOO_LONG_ROOM.format(room=e.room)
    return ToolResult(TOO_LONG.format(tool=tool, what=what, n=len(value), sent=sent),
                      is_error=True)


_SITE = re.compile(r"[\w.:-]+")

FOUND_OUTSIDE = "shell output, and what web_search and read_page returned"



_NEEDS = {"screenshot": (), "click": ("x", "y"), "double": ("x", "y"), "move": ("x", "y"),
          "scroll": ("x", "y", "amount"), "type": ("text",), "key": ("keys",)}

_MAY = {"click": ("button", "double"), "double": ("button",)}



CLICK_WORDS = {"leftclick": ("click", "left"), "rightclick": ("click", "right"),
               "middleclick": ("click", "middle"), "left": ("click", "left"),
               "right": ("click", "right"), "middle": ("click", "middle"),
               "singleclick": ("click", None), "doubleclick": ("double", None)}
TRIPLE_WORDS = ("triple", "tripleclick")


def _word(value: object) -> str:
    return re.sub(r"[-_\s]", "", value.lower()) if isinstance(value, str) else ""


def desktop_words(i: object, double: bool, strict: bool = False) -> tuple[object, str]:
    """(Settings.desktop_action_words) A desktop call whose action is a word for a click that is
    not one of desktop's actions (CLICK_WORDS), as the action it is taken as, with a note for its
    result; one for a triple click as it is (refused), with a note that says there is none; any
    other call as it is, with no note. Not taken so when it names a button other than
    its word's, or has "double" (the word says how many clicks): then refused as written.
    `double`: whether "double" is an action (Settings.desktop_double_action); else a double
    click is a click with double true."""
    if not isinstance(i, dict) or not isinstance(i.get("action"), str) \
            or i["action"] in _NEEDS:
        return i, ""
    word = _word(i["action"])
    if word in TRIPLE_WORDS:
        return i, "a click is single or double; there is no triple click"
    if word not in CLICK_WORDS:
        return i, ""
    action, button = CLICK_WORDS[word]
    if button is not None and i.get("button", button) != button:
        return i, ""
    if "double" in i:
        return i, ""
    out = {k: v for k, v in i.items() if k != "action"}
    if action == "double" and not double:
        action = "click"
        out["double"] = True
    out = {"action": action, **out}
    if button is not None and button != "left":
        out["button"] = button
    return out, f"{echo(i['action'], strict=strict)} was taken as {action}" + (
        f" with the {button} button" if button not in (None, "left") else "")



MAX_TYPED = 2_000

MAX_SEARCH_PAGE = 20

MAX_POSITION = 100_000


@dataclass
class World:
    """The backends behind the four tools, and the way to the model's notes file and
    journal copies on the same machine (so the two can never belong to
    different machines)."""
    shell: Shell
    fetcher: Fetcher
    search: SearchEngine
    desktop: Desktop
    files: Files

    runs: Optional[Ledger] = None


def vm_world(s: Settings) -> World:
    """The backends for the model's virtual machine, as the settings set it out:
    commands and page fetches go in through ssh (the fetches then out through
    the proxy in the model's machine), the screen is worked through QEMU's control
    socket, a Unix socket file on the host. Nothing connects here."""
    ssh = dict(host=s.vm_host, user=s.vm_user, key_path=s.vm_key_file, port=s.vm_port,
               known_hosts=s.vm_known_hosts, program=str(s.ssh_program))


    if s.vm_harness_user:
        ssh.update(own_user=s.vm_harness_user, own_key=s.vm_harness_key_file)




    runs = (Ledger(s.data_dir / RUNS_FOLDER,
                   log=lambda text: host_log(s.host_log_path, text, s.log_max_bytes))
            if s.stop_cut_runs else None)
    mark = runs is not None

    fetcher = CurlFetcher(SshShell(**ssh, max_bytes=SHELL_BYTES_FOR_PAGES, mark=mark),
                          proxy=s.vm_proxy, tell_owner=lambda text: _tell_owner(s, text))
    fetcher.agent = getattr(s, "web_user_agent", "")
    shell = SshShell(**ssh, mark=mark, ledger=runs)
    desktop = QmpDesktop(s.vm_qmp_address, screens_dir=s.vm_screens_dir)
    files = ShellFiles(shell)
    if s.files_record:


        from . import machine_start
        from .ownerview import Rider
        from .power import VmPaths

        files.rider = Rider(
            s,
            shell.launch,
            runs=runs,
            as_user=s.vm_user if shell.own_user else None,
            machine_started=lambda: machine_start.qemu_started_at(VmPaths.for_life(s)),
        )
    search = WebSearch.of(fetcher, tuple(getattr(s, "search_sites", ())))
    return World(shell, fetcher, search, desktop, files, runs)


def _told(way: Callable, *what) -> bool:
    """Whether one way of telling the owner took the line. Never raises: a host log that cannot
    be written must not keep the line out of ALERT.txt or off the console, nor the reverse."""
    try:
        way(*what)
        return True
    except Exception:
        return False


def _tell_owner(s: Settings, text: str) -> bool:
    """A line for the owner, in the host log and ALERT.txt. Never raises. Whether ALERT.txt (what
    `owner status` shows) has it."""
    _told(host_log, s.host_log_path, text, s.log_max_bytes)
    return _told(write_alert, s.data_dir, text)


class AccountRefused(ValueError):
    """The model's machine refused the harness's own account (Settings.vm_harness_user): the
    life does not start, never falling back to the model's account. Says why, in plain words."""


def refused_account(world: World, e: MachineUnreachable) -> Optional[AccountRefused]:
    """AccountRefused when `e` is the model's machine refusing the harness's own account's
    login (ssh: "Permission denied"); else None."""
    shell = getattr(world.fetcher, "shell", None)
    own = getattr(shell, "own_user", None)
    if not own or "Permission denied" not in str(e):
        return None
    return AccountRefused(
        f"the model's machine refused the login of the harness's own account {own!r} ({e}). "
        f"The account is made once on a machine built without it with "
        f"vm\\build\\add_harness_account.sh (vm\\README.txt); or set vm_harness_user = \"\" in "
        f"life.toml to log in only as the model's account, as before (its ~/.bashrc then runs "
        f"before every command of the harness's)")


def account_check(world: World, s: Settings, report: Callable[[str], None] = lambda text: None
                  ) -> Optional[list[str]]:
    """(Settings.vm_harness_user) At a start, once the model's machine answers: the harness's own
    account is checked through itself (world/account.py: its account line, its home's owner and
    mode, that it acts as the model's account and as root, its key file and sudo rule exactly as
    vm/build/add_harness_account.sh writes them). As built: one line in the host log. Not as
    built (root on the model's machine may have changed it), or the check could not be made: the
    host log, ALERT.txt and `report` (the console) say so; the start goes on (the owner
    decides). What differs is never hidden; what matches proves only what the machine answered.
    Never raises. The differences, or None when there is no such account."""
    shell = world.shell
    own = getattr(shell, "own_user", None)
    if not own:
        return None
    from .world.account import check, check_command
    try:
        key = Path(str(s.vm_harness_key_file) + ".pub").read_text(encoding="ascii").strip()
        result = shell.run(check_command(own, s.vm_user), ACCOUNT_CHECK_SECONDS, login=False,
                           own=True)
        if (
            result.exit_code != 0
            or result.timed_out
            or result.timeout_unknown
            or result.output_incomplete
            or result.held_open
            or result.dropped_bytes
        ):
            wrong = ["no complete, successful check reply"]
        else:
            wrong = check(result.output, key, own, s.vm_user)
    except Exception as e:
        wrong = [f"the check could not be made ({type(e).__name__})"]
    text = f"the harness's own account {own!r} on the model's machine: " + (
        "checks match setup as built, according to the machine (root can change the answers)"
        if not wrong
        else "NOT as built or not verified: "
        + "; ".join(wrong)
        + " (root on the model's machine can change it; the harness's own commands are "
        "then only as true as the machine)"
    )
    _told(host_log, s.host_log_path, text, s.log_max_bytes)
    if wrong:
        _told(write_alert, s.data_dir, text)
        _told(report, text)
    return wrong


def _other_tunnel(e: NotTheTunnel) -> str:
    """Explain a refusal without inferring an account mismatch from missing evidence."""
    if e.holder == "unread":
        return e.owner
    return (f"{e.owner}. If the model's machine was started without the life's vm_harness_user, its "
            f"tunnel logs in as the model's account: stop the machine (vm\\stop.ps1) and start the "
            f"life again with \"Start the model.cmd\" (or vm\\start.ps1 -Internet -TunnelUser harness)")


def check_way_out(world: World) -> None:
    """Raise ValueError, with a plain line for the person at the console, unless
    the proxy answers inside the model's machine. The description tells the model the model's machine
    reaches the internet through it, so no life with the model's machine starts without it."""
    if not isinstance(world.fetcher, CurlFetcher):
        return
    try:
        answers = world.fetcher.proxy_answers()
    except MachineUnreachable as e:
        refused = refused_account(world, e)
        if refused is not None:
            raise refused from None
        raise ValueError(f"the model's machine could not be reached ({e}). Start it with "
                         f"vm\\start.ps1 -Internet, then start the life again.") from None
    except NotTheTunnel as e:
        raise ValueError(_other_tunnel(e)) from None
    if not answers:
        raise ValueError(f"nothing answers on the proxy {world.fetcher.proxy} inside the model's machine, "
                         f"so it has no way to the internet and the model's description would not be "
                         f"true. Start the machine with vm\\start.ps1 -Internet (stop.ps1 first), "
                         f"then start the life again.")


START_POLL_SECONDS = 5


ACCOUNT_REFUSED_SECONDS = 60
ACCOUNT_CHECK_SECONDS = 30
LONGEST_START_POLL = 300


def wait_for_way_out(world: World, s: Settings, *, sleep: Callable[[float], None] = time.sleep,
                     clock: Callable[[], float] = time.monotonic,
                     report: Callable[[str], None] = lambda text: None,
                     on_wait: Callable[[], None] = lambda: None) -> None:
    """Wait until the model's machine answers and the proxy inside it does too (its
    description says it reaches the internet through it, so no first step is
    taken before). A machine that is starting, or rebooting with its proxy, is
    not a fault of the set-up: it is tried again every few seconds, written
    once to the host log (and `on_wait` called once); past
    `vm_start_wait_seconds` ALERT.txt gets one line and the gaps grow. This
    never gives up; Ctrl+C ends it, or a `sleep` that raises."""
    if not isinstance(world.fetcher, CurlFetcher):
        return
    began = clock()
    gap = START_POLL_SECONDS
    told = alerted = False
    refused_since: Optional[float] = None
    while True:
        try:
            if world.fetcher.proxy_answers():
                if told:
                    text = f"the model's machine and its proxy answer, after {clock() - began:.0f} seconds"
                    _told(host_log, s.host_log_path, text, s.log_max_bytes)
                    _told(report, text)
                return
            refused_since = None
            why = (f"nothing answers on the proxy {world.fetcher.proxy} inside the model's machine "
                   f"(it starts with the machine: vm\\start.ps1 -Internet)")
        except NotTheTunnel as e:
            refused_since = None
            why = _other_tunnel(e)
        except MachineUnreachable as e:
            refused = refused_account(world, e)
            if refused is None:
                refused_since = None
            else:



                refused_since = clock() if refused_since is None else refused_since
                if clock() - refused_since >= ACCOUNT_REFUSED_SECONDS:
                    _told(host_log, s.host_log_path, f"not started: {refused}", s.log_max_bytes)
                    raise refused from None
            why = f"the model's machine could not be reached ({e}; it starts with vm\\start.ps1 -Internet)"
        waited = clock() - began
        if not told:
            told = True
            text = f"waiting before the first step: {why}"
            _told(host_log, s.host_log_path, text, s.log_max_bytes)
            _told(report, text)
            on_wait()
        if waited >= s.vm_start_wait_seconds:
            if not alerted:
                alerted = _told(write_alert, s.data_dir,
                                f"the harness has waited {waited:.0f} seconds at start: "
                                f"{why}; it keeps waiting")
            gap = min(gap * 2, LONGEST_START_POLL)
        sleep(gap)


def register(toolbox: ToolBox, world: World) -> None:
    """Add shell, web_search, read_page and desktop to the toolbox. A web search
    that counts its requests keeps the count (and the sites that refused it) in
    the life's store, and reads the life's own clock and shows times in its
    time zone."""
    store = toolbox.archive.store
    if isinstance(world.search, WebSearch):
        world.search.keep_counts_in(store)
        world.search.clock = store.clock
        world.search.tz = toolbox.s.shown_timezone

    toolbox._search_outside = FOUND_OUTSIDE.replace("read_page", toolbox.name("read_page"))
    toolbox.describe("search", search_description(
        toolbox._search_outside, toolbox.s.notes_path,
                                                  notice=toolbox.s.mail_delivery == "notice",
                                                  renamed=saved(toolbox.s),
                                                  read=toolbox.name("read"),
                                                  mailbox=has_messages(toolbox.s),
                                                  app=toolbox.s.post_program,
                                                  second=second(toolbox.s)))
    _WorldTools(toolbox.s, world, store.clock, toolbox.archive).add_to(toolbox)


def for_life(s: Settings) -> Optional[World]:
    """The world the settings name: none, or the model's virtual machine (whose files,
    the model's notes file and journal copies, are on its own disk). Nothing here
    connects yet. No setting leads to a shell on the host."""
    if s.world == "none":
        return None
    if s.world == "sandbox":
        from .sandbox_world import sandbox_world

        return sandbox_world(s)
    problem = s.vm_problem() or s.harness_account_problem()
    if problem:
        raise ValueError(f"the model's machine cannot be reached as set out: {problem}")
    return vm_world(s)


def _site(url: str) -> Optional[str]:
    """The site of an address, when its name is plain enough to show."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host if host and _SITE.fullmatch(host) else None


def _web_text(lines: list[str]) -> str:
    """Site-chosen lines, cleaned of control markers and quoted."""
    return quote_web(strip_control_markers("\n".join(lines))[0])


def _fact(text: str) -> str:
    """A fact that holds text from outside (a site, the model's machine), as one clean line."""
    return one_line(strip_control_markers(text)[0])


def _or(names: list[str]) -> str:
    """"a", "a or b", "a, b or c"."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"


def _listed(names: list[str]) -> str:
    """Names in a refusal, each written as JSON: a name the model made up (an argument that
    is not used) can never start a line of its own."""
    return in_words([echo(str(n)) for n in names])


class _WorldTools:
    def __init__(self, settings: Settings, world: World, clock: Callable[[], float],
                 archive: Optional[A.Archive] = None):
        if settings.page_text not in (1, 2):
            raise ValueError(f"page_text must be 1 or 2; it is {settings.page_text!r}")
        self.s = settings
        self.world = world
        self.clock = clock
        self.archive = archive
        self.toolbox: Optional[ToolBox] = None

        self.name = lambda known_as: tool(known_as, settings.new_names)

    def add_to(self, toolbox: ToolBox) -> None:
        self.toolbox = toolbox
        search = self.world.search
        short = shorter(self.s)
        d2 = second(self.s)

        def params(properties: dict, texts: dict[str, str]) -> dict:

            return with_texts(properties, texts) if d2 else properties

        toolbox.register({
            "name": "shell",
            "description": shell_tool_description(self.s, self.world),
            "input_schema": {"type": "object", "properties": params({
                "command": {"type": "string", "not_empty": True, "example": "the command"},
                "timeout": {"type": "integer", "minimum": 1,
                            "maximum": self.s.shell_max_timeout_seconds}},
                {"timeout": f"seconds; {self.s.shell_timeout_seconds:,} if not given"}),
                "required": ["command"]},
        }, self._shell)




        rider = getattr(getattr(self.world, "files", None), "rider", None)
        for held in (self.s, getattr(rider, "s", None)):
            if isinstance(held, Settings) and all(held is not h for h in toolbox.held_settings):
                toolbox.held_settings.append(held)
        toolbox.remakers["shell_relay"] = lambda: toolbox.describe(
            "shell", shell_tool_description(self.s, self.world))
        asked = "are" if " and " in search.site else "is"
        toolbox.register(
            {
                "name": "web_search",



                "description": f"Searches {search.site} by default. The site argument selects one "
                f"provider. Each page has up to {search.per_site} results "
                f"per provider. {search.limits}".rstrip()
                if d2
                else f"Searches the web: {search.site}, or only site when given. Up to "
                f"{search.per_site} results come back from each site, each line with "
                f"> in front; page 2 and on give the next {search.per_site} from each. "
                f"{search.limits}".rstrip()
                if short
                else f"Searches the web. Without site, {search.site} {asked} asked; with "
                f"site, only that site is asked. Up to {search.per_site} results "
                f"come back from each site asked, under its name, each with its "
                f"title, its address and, where the site gives one, a short "
                f"passage of text. Each line of the results is shown with > in "
                f"front. page is 1 if not given; each page holds the next "
                f"{search.per_site} results of each site asked, where the site "
                f"gives that many. {search.limits}".rstrip(),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "not_empty": True,
                            "example": "words to look for",
                        },
                        "site": {"type": "string", "enum": list(search.sites)},
                        "page": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_PAGE},
                    },
                    "required": ["query"],
                },
            },
            self._web_search,
        )
        page_properties = {
            "url": {"type": "string", "not_empty": True, "example": "https://en.wikipedia.org/"}}
        if self._short_links():
            page_properties["from_item"] = {
                "type": "integer", "minimum": 1, "maximum": MAX_ITEM_NUMBER,
                "description": "with a url that begins with /: the archive item of the page "
                               "it was shown in"}
        toolbox.register({
            "name": self.name("read_page"),
            "description": read_page_description(self.s),
            "input_schema": {"type": "object", "properties": page_properties,
                             "required": ["url"]},
        }, self._read_page)
        double = self.s.desktop_double_action
        desktop = {
            "name": self.name("desktop"),

            "description": desktop_description(self.s),
            "input_schema": {
                "type": "object",
                "properties": params(
                    desktop_properties := {
                        "action": {
                            "type": "string",
                            "enum": [a for a in _NEEDS if double or a != "double"],
                            "description": (
                                "screenshot needs nothing else; click, double (a "
                                "double click) and move need x and y; scroll needs "
                                "x, y and amount; type needs text; key needs keys"
                                if double
                                else "screenshot needs nothing else; click and move need "
                                "x and y; scroll needs x, y and amount; type needs "
                                "text; key needs keys"
                            ),
                        },
                        "x": {"type": "integer", "minimum": 0, "maximum": MAX_POSITION},
                        "y": {"type": "integer", "minimum": 0, "maximum": MAX_POSITION},
                        "button": {
                            "type": "string",
                            "enum": list(BUTTONS),
                            "description": (
                                "with click or double; left if not given"
                                if double
                                else "with click; left if not given"
                            ),
                        },
                        "double": {
                            "type": "boolean",
                            "description": "with click: true for a double click",
                        },
                        "amount": {
                            "type": "integer",
                            "minimum": -MAX_SCROLL,
                            "maximum": MAX_SCROLL,
                            "description": "with scroll: wheel notches; positive scrolls down",
                        },
                        "text": {
                            "type": "string",
                            "max_length": MAX_TYPED,
                            "description": f"with type: at most {MAX_TYPED:,} of the letters, "
                            f"digits and signs of a US keyboard, space, tab and "
                            f"new line",
                        },
                        "keys": {
                            "type": "string",
                            "not_empty": True,
                            "description": "with key: one key, or keys joined with +, such as "
                            "Return or shift+a",
                        },
                    },
                    {
                        **own_texts(desktop_properties),
                        "action": (
                            "screenshot: needs nothing else\n"
                            + (
                                "click, double (a double click), move: need x and y\n"
                                if double
                                else "click, move: need x and y\n"
                            )
                            + "scroll: needs x, y and amount\ntype: needs text\nkey: needs keys"
                        ),
                    },
                ),
                "required": ["action"],
            },
        }
        if self.s.external_inference and not self.s.supports_images:
            desktop["description"] = (
                "Controls the pointer and keyboard. Positions are in pixels from the top left."
            )
            action = desktop["input_schema"]["properties"]["action"]
            action["enum"].remove("screenshot")
            action["description"] = (
                action["description"]
                .removeprefix("screenshot: needs nothing else\n")
                .removeprefix("screenshot needs nothing else; ")
            )
        toolbox.register(desktop, self._desktop)
        if self.s.desktop_action_words:
            toolbox.readers[self.name("desktop")] = lambda i: desktop_words(
                i, self.s.desktop_double_action, strict=self.s.quoted_in_lines
            )



    def _failure(self, tool: str, e: Exception) -> ToolResult:
        """A tool that could not be run. When the cause is on the host's side (the model's
        machine not reached, the screen's control socket), the details may hold
        host paths: they go to the host log, and the model is told the plain fact."""
        if isinstance(e, (MachineUnreachable, DesktopUnavailable)):
            if isinstance(e, InputUnconfirmed):
                _told(host_log, self.s.host_log_path, f"{tool} failed: {e}")
                return ToolResult(
                    f"{tool}: the action was not confirmed. Some or all of the input "
                    "may have reached your machine.",
                    is_error=True,
                )
            host_log(self.s.host_log_path, f"{tool} failed: {e}")
            why = ("your machine could not be reached" if isinstance(e, MachineUnreachable)
                   else "the screen, pointer and keyboard of your machine could not be reached")
        elif getattr(self.s, "quoted_in_lines", False) and isinstance(e, FetchError) \
                and e.quoted is not None:



            why = one_line(e.quoted)
        else:
            why = _fact(str(e))
        return ToolResult(f"{tool} failed: {why}", is_error=True)

    def _shell(self, i: dict, ctx: Optional[int]) -> ToolResult:
        seconds = int(i.get("timeout") or self.s.shell_timeout_seconds)
        runs = getattr(self.world, "runs", None)


        relay = ({"relay": True} if self.s.shell_relay
                 and getattr(self.world.shell, "takes_relay", False) else {})
        report_expected = bool(relay) and second(self.s)
        began = time.time()
        try:
            if runs is not None:


                with runs.labelled("shell", getattr(self.toolbox, "calling", None)):
                    result = self.world.shell.run(i["command"], seconds, **relay)
            else:
                result = self.world.shell.run(i["command"], seconds, **relay)
        except MachineUnreachable as e:
            return self._failure("shell", e)
        except CommandUnconfirmed as e:
            note = f"; {RELAY_UNCONFIRMED}" if report_expected else ""
            return ToolResult(f"shell: {e}{note}", is_error=True)
        except CommandTooLong as e:

            if e.share is None and hasattr(self.world.shell, "line_length"):
                e.share, e.room = measure(
                    lambda c: self.world.shell.line_length(c, seconds, **relay), i["command"])
            return too_long("shell", "the command", i["command"], e)
        limit = proxy_limits.met(self.s, began, result.output)
        return self._shell_output(result, seconds, report_expected=report_expected, limit=limit)

    def _shell_output(
        self, result, seconds: int, *, report_expected: bool = False, limit: str | None = None
    ) -> ToolResult:
        output = strip_control_markers(result.output)[0]
        incomplete = getattr(result, "output_incomplete", False)
        relayed = getattr(result, "relayed", None)
        missing = report_expected and relayed is None
        if result.timed_out:
            facts = [f"stopped after {seconds:,} seconds"]
        else:
            facts = [] if result.exit_code is None else [f"exit code {result.exit_code}"]
            if getattr(result, "timeout_unknown", False):
                facts.append(TIMEOUT_UNKNOWN)
            if incomplete:
                facts.append("some output may be missing")
            elif result.held_open and missing and result.exit_code is None:
                facts.extend(("the wait for output ended", "exit code unknown"))
            elif result.held_open:
                facts.append(
                    HELD_OPEN
                    if shorter(self.s)
                    else "the output was still open after the time limit, so the rest was not read"
                )
        if relayed == "f":
            facts.append(relay_kept(result.relay_path))
        elif relayed == "n":
            facts.append(RELAY_NOT_KEPT)
        elif missing:
            facts.append(RELAY_UNCONFIRMED)
        if not output and not incomplete:
            facts.append("no output shown" if missing else "no output")
        if result.dropped_bytes:
            facts.append(f"{result.dropped_bytes:,} more bytes of output were not kept")
        if limit:
            facts.append(limit)
        head = f"[output on your machine; {'; '.join(facts)}]"


        return ToolResult(
            f"{head}\n{quote_web(output)}" if output else head,
            source=A.MACHINE,
            searchable=True,
            cap=self.s.result_cap_chars,
        )



    def _web_search(self, i: dict, ctx: Optional[int]) -> ToolResult:
        """The results of each site under its own heading; a site that gave none
        is named with the plain fact of why."""
        try:
            page = int(i.get("page") or 1)
            groups = (self.world.search.search(i["query"], i.get("site"), page) if page > 1
                      else self.world.search.search(i["query"], i.get("site")))
        except MachineUnreachable as e:
            return self._failure("web_search", e)
        except CommandTooLong as e:

            return too_long("web_search", "the query", i["query"], e, address=True)
        per_site = getattr(self.world.search, "per_site", RESULTS_PER_SITE)
        parts = [_site_part(g, self.s.shown_timezone, per_site,
                            bool(getattr(self.s, "quoted_in_lines", False))) for g in groups]
        answered = [g.site for g in groups if not g.failure]

        return ToolResult("\n".join(parts), source=A.WEB if answered else A.HARNESS,
                          origin=in_words(answered) if answered else None,
                          is_error=not answered, searchable=bool(answered),
                          cap=self.s.result_cap_chars)

    def _read_page(self, i: dict, ctx: Optional[int]) -> ToolResult:
        url = i["url"]
        short = self._short_links()
        if short:
            url, problem = self._page_address(url, i.get("from_item"))
            if problem:
                return ToolResult(problem, is_error=True)
        try:
            page = self.world.fetcher.fetch(url)
            if self.s.page_text < 2:
                parts = PageParts(*page_text(page))
            else:
                parts = page_parts(page, self.s.page_text, decode=short,
                                   fixed=self.s.review_fixes)
        except (FetchError, MachineUnreachable) as e:
            return self._failure(self.name("read_page"), e)
        except CommandTooLong as e:

            return too_long(self.name("read_page"), "the address", url, e)
        site = _site(page.final_url) or _site(page.url)
        address = decoded_address(page.final_url) if short else page.final_url
        where = f"you read this at {site}" if site else "you read this on a web page"
        head = [f"[{where}{_cut_note(page, self.s.quoted_in_lines)}]"]
        if self.s.page_text >= 2 and parts.html and not parts.text.strip():
            head.append(NO_TEXT.replace("read_page", self.name("read_page")))
        lines = [f"address: {address}"] + ([f"title: {parts.title}"] if parts.title else [])
        cap = self.s.result_cap_chars
        marks = parts.marks if self.s.page_outline else None
        item = page_item(head, lines, parts.text, marks, cap, self.s.review_fixes,
                         self.name("read"))
        own = origin_of(page.final_url) if short and site and parts.html else ""
        if own and len(item.text) > cap:



            try:
                again = page_parts(page, self.s.page_text, short=True, decode=True,
                                   fixed=self.s.review_fixes)
            except FetchError:
                again = None
            if again is not None:
                marks = again.marks if self.s.page_outline else None
                short_line = SHORT_LINKS.format(site=own).replace("read_page",
                                                                  self.name("read_page"))
                shorter = page_item(head + [short_line], lines, again.text,
                                    marks, cap, self.s.review_fixes, self.name("read"))
                if len(shorter.text) > cap:
                    item = shorter
        return ToolResult(item.text, source=A.WEB, origin=site, searchable=True, cap=cap)

    def _short_links(self) -> bool:
        return self.s.page_short_links and self.s.page_text >= 2

    def _page_address(self, url: str, from_item: Optional[int]) -> tuple[str, str]:
        """The address to fetch (page_short_links): a path beginning with / read against
        the address of the page in archive item `from_item` (a result of read_page);
        letters that are not ASCII percent-encoded. Else ("", the plain fact why not)."""
        if url.startswith("/") and not url.startswith("//"):
            if from_item is None:
                page = self.name("read_page")
                return "", (f"{page} was not run: {echo(url, strict=self.s.quoted_in_lines)} is the rest of an address; "
                            f"{page} reads it with from_item, the number of the archive "
                            f"item of the page it was shown in")
            item = self.archive.get(int(from_item)) if self.archive is not None else None
            found = None
            if item is not None and item.kind == A.OBSERVATION \
                    and canonical(str((item.meta or {}).get("tool"))) == "read_page" \
                    and not (item.meta or {}).get("is_error"):
                found = next((line[len("> address: "):] for line in item.text.split("\n")
                              if line.startswith("> address: ")), None)
            if not found or not origin_of(found):
                page = self.name("read_page")
                return "", (f"{page} was not run: item {from_item} is not a page that "
                            f"{page} showed")
            url = origin_of(found) + url
        return encoded_address(url, self.s.review_fixes), ""



    def _desktop(self, i: dict, ctx: Optional[int]) -> ToolResult:
        problem = _desktop_problem(i, self.name("desktop"))
        if problem:
            return ToolResult(problem, is_error=True)
        action, desktop = i["action"], self.world.desktop
        try:
            if action == "screenshot":
                return self._screenshot()
            x, y = int(i.get("x", 0)), int(i.get("y", 0))
            if action in ("click", "double"):
                button = i.get("button", "left")
                double = action == "double" or bool(i.get("double", False))
                desktop.click(x, y, button, double)
                done = f"{'double-clicked' if double else 'clicked'} the {button} button at ({x}, {y})"
            elif action == "move":
                desktop.move(x, y)
                done = f"moved the pointer to ({x}, {y})"
            elif action == "scroll":
                amount = int(i["amount"])
                desktop.scroll(x, y, amount)
                done = (f"scrolled {abs(amount)} notches {'down' if amount > 0 else 'up'} "
                        f"at ({x}, {y})")
            elif action == "type":
                desktop.type_text(i["text"])
                done = f"typed {len(i['text'])} characters"
            else:
                desktop.key(i["keys"])

                done = f"pressed {one_line(i['keys'])}"
        except DesktopError as e:
            return self._failure(self.name("desktop"), e)
        return ToolResult(done)

    def _screenshot(self) -> ToolResult:
        png = self.world.desktop.screenshot()
        width, height = png_size(png)
        folder = self.s.screens_dir
        folder.mkdir(parents=True, exist_ok=True)
        stamp = utc_stamp(self.clock())
        n = 1
        while (folder / f"{stamp}_{n}.png").exists():
            n += 1
        path = folder / f"{stamp}_{n}.png"
        path.write_bytes(png)
        return ToolResult(f"screenshot of your screen, {width} x {height} pixels",
                          source=A.MACHINE, images=[str(path)])


def desktop_description(s: Settings) -> str:
    opening = "Works the screen, pointer and keyboard of your machine, one action per call"
    positions = "Positions are in pixels of the screen, with (0, 0) at the top left corner."
    picture = "A screenshot is taken only when asked for"
    cost = f"stays in the context and takes about {s.screenshot_tokens:,} tokens of it."
    if second(s):
        cost_line = "." if s.quiet_rollover else f"; each {cost}"
        return f"{opening}. {positions} {picture}{cost_line}"
    if s.new_names:
        actions = _or([a for a in _NEEDS if s.desktop_double_action or a != "double"])
        return f"{opening}: {actions}. {picture}; each {cost} {positions}"
    return (
        f"{opening}. A screenshot is taken only with the action screenshot; "
        f"each one {cost} {positions}"
    )


def read_page_description(s: Settings) -> str:
    """read_page's description, true of the settings given (page_text, page_outline,
    page_short_links), each tool named as the life names it (naming.tool)."""
    kept = f"{s.result_cap_chars:,}"
    page, read = tool("read_page", s.new_names), tool("read", s.new_names)
    if shorter(s) and s.page_text >= 2:




        opening = (
            "Fetches a web page from your machine without opening the browser or using its "
            "cookies. Shows the page as text"
            if second(s)
            else "Fetches the page at a web address from your machine and shows it as text, "
            "each line with > in front"
        )
        return (
            f"{opening}: its title and words, the text it gives for a picture as "
            f"[image: ...], each row of a table on one line with | between its cells, and "
            f"each link followed by its address in parentheses; not its scripts or layout. A "
            f"file that is not text is only named, with its size. What is read of it (up to "
            f"{MAX_PAGE_BYTES:,} bytes) is kept in an archive item; at most its first {kept} "
            f"characters {'are shown' if unsaid(s) else 'stay in the context'}."
        )
    if s.page_text < 2:
        return (f"Fetches the page at a web address and shows it as text: its title and "
                f"words, without pictures, scripts or layout. The text of each link "
                f"to a web page is followed by the page's full address in "
                f"parentheses. A file that is not text is only named, with its "
                f"size. Each line of what it shows is shown with > in front. A page "
                f"longer than {MAX_PAGE_BYTES:,} bytes is read up to there, and the "
                f"result says how much of it was read. The first {kept} characters "
                f"stay in the context and all of it is kept in the archive.")
    links = ("The text of each link to a web page is followed by the page's full address in "
             "parentheses.")
    if s.plainer_wording:
        return _read_page_plain(s, kept)
    if s.wording_fixes:
        return _read_page_paragraph(s, kept)
    if s.page_short_links:
        links = ("The text of each link to a web page is followed by the page's address in "
                 "parentheses; in a result that is cut, an address on the page's own site is "
                 "given as the rest of it, which begins with /, and the result says so. "
                 f"{page} takes such a rest as url, with from_item: the number of the "
                 "archive item of the page it was shown in.")
    outline = (" A result that is cut begins with the headings the page marks itself, where "
               "it has any, each after the offset in that item where its line begins, and with "
               "the offsets where the part the page marks as its main part begins and ends, "
               "where it marks one."
               if s.page_outline else "")
    return (f"Fetches the page at a web address and shows it as text: its title and words, "
            f"and the text the page gives for a picture, as [image: ...]; not its scripts or "
            f"layout. A table is shown one row on each line, with | between its cells. "
            f"{links} A file that is not text is only named, with its size. Each line of what "
            f"it shows is shown with > in front. A page longer than {MAX_PAGE_BYTES:,} bytes "
            f"is read up to there, and the result says how much of it was read. All of it is "
            f"kept in an archive item. At most its first {kept} characters stay in the "
            f"context, {cut_where(read)}{outline}")


def _read_page_plain(s: Settings, kept: str) -> str:
    """read_page's description in the plainer wording (Settings.plainer_wording; page_text 2),
    each sentence true of _read_page as built, as _read_page_paragraph's are, losing none of
    them: what it shows and how, the short links only where the result's own line says so,
    what stays in the context and where the rest is, and the outline."""
    page, read = tool("read_page", s.new_names), tool("read", s.new_names)
    links = ("Each link to a web page is followed by its address in parentheses" +
             ("; where a line at the top of the result says so, an address on the page's own "
              f"site is given as its part after the site, which begins with /, and {page} "
              "takes that part as url with from_item, the archive item of the page it was shown "
              "in." if s.page_short_links else "."))
    outline = (f" When all of it is longer than {kept} characters, the lines before the page's "
               f"address list the headings the page marks, if any, each after the offset in that "
               f"item where its line begins, and the offsets where the part the page marks as its "
               f"main part begins and ends, if it marks one." if s.page_outline else "")
    machine = " from your machine" if s.new_names else ""
    return (f"Fetches the page at a web address{machine} and shows it as text, each line with > in front: "
            f"its title and words, the text it gives for a picture as [image: ...], and each row "
            f"of a table on one line with | between its cells; not its scripts or layout. A file "
            f"that is not text is only named, with its size. {links} A page longer than "
            f"{MAX_PAGE_BYTES:,} bytes is read up to there, and the result says how much was "
            f"read. All of it is kept in an archive item; at most its first {kept} characters "
            f"stay in the context, ending at the end of a line or a sentence, or else of a word, "
            f"where one is near. A cut result says how many characters it shows, which is also "
            f"the offset where {read} finds the rest in that item.{outline}")


def _read_page_paragraph(s: Settings, kept: str) -> str:
    """read_page's description (page_text 2, Settings.wording_fixes), each sentence true of
    _read_page as built: the short links only where the result's own line says so (a page
    whose short form would fit keeps its full addresses, and a page cut only for the room
    kept for a context's last reply is not shortened); the outline only for a page whose
    item is longer than what stays (page_item), never for one cut only for that room."""
    page, read = tool("read_page", s.new_names), tool("read", s.new_names)
    links = ("The text of each link to a web page is followed by the page's full address in "
             "parentheses.")
    if s.page_short_links:
        links = ("The text of each link to a web page is followed by the page's address in "
                 "parentheses; where a line at the top of the result says so, an address on "
                 "the page's own site is given as the rest of it, which begins with /. "
                 f"{page} takes such a rest as url, with from_item: the number of the archive "
                 "item of the page it was shown in.")
    outline = (f" When all of it is longer than {kept} characters, the lines before the "
               f"page's address list the headings the page marks itself, each after the "
               f"offset in that item where its line begins, and the offsets where the part "
               f"the page marks as its main part begins and ends, where the page has them."
               if s.page_outline else "")
    return (f"Fetches the page at a web address and shows it as text: its title and words, "
            f"and the text the page gives for a picture, as [image: ...]; not its scripts or "
            f"layout. A table is shown one row on each line, with | between its cells. "
            f"{links} A file that is not text is only named, with its size. Each line of what "
            f"it shows is shown with > in front. A page longer than {MAX_PAGE_BYTES:,} bytes "
            f"is read up to there, and the result says how much of it was read. All of it is "
            f"kept in an archive item. At most its first {kept} characters stay in the "
            f"context, {cut_where(read)}{outline}")





CUT_WHERE = ("cut at the end of a line or a sentence, or else of a word, where one is near; a "
             "result that is cut says how many characters it shows, which is also the offset at "
             "which read finds the rest in that item.")


def cut_where(read: str = "read") -> str:
    """CUT_WHERE with read named as the life names it (naming.tool)."""
    return CUT_WHERE.replace("which read finds", f"which {read} finds")






HELD_OPEN = ("the output was still open about 20 seconds past the time limit, so the rest was not "
             "read; whatever held it open was not stopped")


RELAY_UNCONFIRMED = "no confirmed final report from the output relay"









RELAY_KEPT = ("the output was still open after the command ended; what is written to it after what "
              f"came back here goes to {{path}}, up to {RELAY_CAP:,} bytes, and the rest is read "
              f"and not kept")


RELAY_NOT_KEPT = ("the output was still open after the command ended; what is written to it after "
                  "what came back here is read and not kept")


RELAY_RETURNS = (f"The call returns once the command has ended. Anything still holding its output "
                 f"open then is not waited for and goes on running: a program of the harness on "
                 f"your machine reads that output until it is closed, putting the first "
                 f"{RELAY_CAP:,} bytes in a file in {RELAY_DIR} that the result names (none when "
                 f"that folder already holds {RELAY_MAX_ENTRIES} entries or the file cannot be "
                 f"made), and removes the file if it is still empty then.")
RELAY_RETURNS_LONG = RELAY_RETURNS

BACKGROUND_RESULTS = (
    " After about 10 seconds in total for a reply, unfinished calls can continue in the "
    "background. Their results are reported later."
)


def relay_kept(path: str) -> str:
    """RELAY_KEPT with the file's path (the one chosen on the PC)."""
    return RELAY_KEPT.replace("{path}", path)


def shell_description(s: Settings, max_bytes: int) -> str:
    """shell's description in the shorter wording (naming.shorter). Each sentence as
    shell.remote_command and SshShell.run have it: `timeout -k 5 N bash -lc` on the model's machine
    stops the command at its limit and sends the same signal to its process group (GNU
    timeout; a process that left the group is not reached); the call returns when the output
    closes, or at SshShell's backstop, about 20 seconds past the limit, and nothing is stopped
    then. With Settings.shell_relay, RELAY_RETURNS instead (shell.RELAY: the call returns once
    the command has ended; without /usr/bin/perl on the model's machine it is run as before)."""
    returns = (RELAY_RETURNS if s.shell_relay else
               f"The call returns once the command has ended and nothing it started still has "
               f"its output open; anything that does holds the call until it closes that output, "
               f"or until about 20 seconds past the time limit, and is not stopped by it.")
    return (
        f"Runs a command with bash on your machine, each time in a new login shell, so the "
        f"working directory and variables do not carry over. timeout: the seconds it may "
        f"take, {s.shell_timeout_seconds:,} if not given, at most "
        f"{s.shell_max_timeout_seconds:,}. A command still running at its time limit is "
        f"stopped, and what it started is sent the same signal to stop unless it has left "
        f"the command's process group. {returns}"
        f"{BACKGROUND_RESULTS if s.background_tools else ''} The output is kept in an "
        f"archive item, up "
        f"to {max_bytes:,} bytes; the output and the exit code come back, each line of "
        f"output with > in front."
    )


def shell_description_2(s: Settings, max_bytes: int) -> str:
    """shell's description in the second description (naming.second), true of the same code as
    shell_description: the time limit's default said with timeout, the mark in the description's
    paragraph on the marks; with Settings.shell_relay, what becomes of output still held open in
    a second paragraph."""
    if s.shell_relay:
        returns = "once the command has ended"
        relay = (f"\nAnything still holding the output open when the command ends is not waited "
                 f"for and goes on running. A program of the harness on your machine reads that "
                 f"output until it is closed and puts the first {RELAY_CAP:,} bytes in a file in "
                 f"{RELAY_DIR}, which the result names. No file is made when that folder already "
                 f"holds {RELAY_MAX_ENTRIES} entries or the file cannot be made; a file still "
                 f"empty at the end is removed.")
    else:
        returns = ("once the command has ended and nothing it started still has its output open; "
                   "anything that does holds the call until it closes that output, or until about "
                   "20 seconds past the time limit, and is not stopped by it")
        relay = ""
    return (
        f"Runs a command with bash on your machine, each time in a new login shell, so the "
        f"working directory and variables do not carry over. The output and the exit code "
        f"come back {returns}. A command still running at its time limit is stopped, and what "
        f"it started is sent the same signal to stop unless it has left the command's process "
        f"group. The archive item keeps up to {max_bytes:,} bytes of the output."
        f"{BACKGROUND_RESULTS if s.background_tools else ''}{relay}"
    )


def shell_tool_description(s: Settings, world: World) -> str:
    """shell's description as the life is given it, from `s` and the model's machine's shell (its
    byte cap): the shorter wording (naming.shorter, shell_description) or the longer one. Made
    when the tools are registered, and again at a context's opening when shell_relay is
    switched there (config.CONTEXT_BOUND)."""
    max_bytes = getattr(world.shell, 'max_bytes', MAX_BYTES)
    if second(s):
        return shell_description_2(s, max_bytes)
    if shorter(s):
        return shell_description(s, max_bytes)
    return (
        f"Runs a command with bash on your machine. Each command runs in a "
        f"new login shell, so the working directory and variables do not "
        f"carry over to the next command. timeout is the seconds the "
        f"command may take: {s.shell_timeout_seconds:,} if not given, "
        f"at most {s.shell_max_timeout_seconds:,}. When the time is up, "
        f"a command still running is stopped, with everything it started. "
        + (
            f"{RELAY_RETURNS_LONG} "
            if s.shell_relay
            else "A job started in the background with its output sent to a file "
            "keeps running after the command returns; one that keeps the "
            "output open holds the command until it ends or shortly after "
            "the time is up. "
        )
        + (BACKGROUND_RESULTS.strip() + " " if s.background_tools else "")
        + "The output and the exit code come back, the output "
        "with > in front of each line; " + shell_kept(s, max_bytes)
    )


def shell_kept(s: Settings, max_bytes: int) -> str:
    """The end of shell's description: what of a result is kept, and where (page_text 2:
    as read_page's says it; 1: as before, EARLIER_DEFAULTS)."""
    kept = f"{s.result_cap_chars:,}"
    if s.page_text < 2:
        return (f"the first {kept} characters stay in the context and all of it is kept in "
                f"the archive, up to {max_bytes:,} bytes.")
    return (f"all of it is kept in an archive item, up to {max_bytes:,} bytes. At most the "
            f"first {kept} characters of the result stay in the context, "
            f"{cut_where(tool('read', s.new_names))}")


def _cut_note(page: Page, sites_figure: bool = False) -> str:
    """For a page longer than is read: how much of it was read, of how much. The whole size is
    the site's own figure (its Content-Length), which can be any number: `sites_figure`
    (Settings.quoted_in_lines) says it as the site's; before, as a fact."""
    if not page.cut:
        return ""
    read = len(page.body)
    if page.total_bytes is not None and page.total_bytes > read:
        if sites_figure:
            return (f"; only its first {read:,} bytes were read, of {page.total_bytes:,} by the "
                    f"site's own count")
        return f"; only its first {read:,} of {page.total_bytes:,} bytes were read"
    return f"; only its first {read:,} bytes were read, and it is longer"


def _site_part(group: SiteResults, tz: str = "UTC", per_site: int = RESULTS_PER_SITE,
               quote: bool = False) -> str:
    """One site's part of a search: its heading, then its results, quoted. Results
    kept from the same search made earlier say when they were read. `quote`
    (Settings.quoted_in_lines): a failure with what the model's machine or the site said in it
    quoted (SiteResults.failure_quoted)."""
    if group.failure:
        if quote and group.failure_quoted:

            return f"[{group.site}: {one_line(group.failure_quoted)}]"
        return f"[{group.site}: {_fact(group.failure)}]"
    read_at = getattr(group, "read_at", None)
    kept = "" if read_at is None else f"; kept from the same search at {fmt_ts(read_at, tz)}"
    page = getattr(group, "page", 1)
    on = f", page {page}" if page > 1 else ""
    note = f"\n[{group.note}]" if group.note else ""
    if not group.hits:
        return f"[you read this at {group.site}: no results{on}{kept}]{note}"
    lines: list[str] = []
    first = (page - 1) * per_site + 1
    for n, hit in enumerate(group.hits, first):
        lines += _hit_lines(n, hit)
    return (
        f"[you read this at {group.site}: {len(group.hits)} results{on}{kept}]\n"
        f"{_web_text(lines[:-1])}{note}"
    )


def _hit_lines(n: int, hit: SearchHit) -> list[str]:
    """One search result as lines, with an empty line after it."""
    return [f"{n}. {hit.title}", hit.url] + ([hit.snippet] if hit.snippet else []) + [""]


def _desktop_problem(i: dict, name: str = "desktop") -> Optional[str]:
    """None if the arguments fit the action, else what to fix."""
    action = i["action"]
    needs = _NEEDS[action]
    may = _MAY.get(action, ())
    allowed = {"action", *needs, *may}
    missing = [k for k in needs if k not in i]
    extra = [k for k in i if k not in allowed]
    problems = []
    if missing:
        problems.append(f"{action} needs {_listed(missing)}")
    if extra:
        problems.append(f"{_listed(extra)} {'is' if len(extra) == 1 else 'are'} not used "
                        f"with {action}")
    if not problems:
        return None
    takes = f"{action} takes " + (_listed(["action", *needs]) if needs else 'only "action"')
    if may:
        takes += f", and may take {_listed(list(may))}"
    return f"{name} was not run: {'; '.join(problems)}. {takes}."
