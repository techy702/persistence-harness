"""The web: pages fetched with curl through the model's own machine's shell (and out
through its proxy) and turned into text. Searching is in `websearch`."""
from __future__ import annotations

import base64
import codecs
import ipaddress
import json
import math
import re
import secrets
import shlex
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from http import HTTPStatus
from pathlib import Path
from typing import Callable, Optional, Protocol
from urllib.parse import urlunsplit, urljoin, urlsplit

from vm.egress_proxy import NO_CONNECTION, NO_CONNECTION_STATUS

from ..text import clip, held, one_line
from .clean import strip_control_markers
from .shell import (WAIT_SLICE, CommandTooLong, MachineUnreachable, Shell, ShellResult, as_own,
                    measure, start_tied)

MAX_REDIRECTS = 10
MAX_PAGE_BYTES = 3_000_000


SHELL_BYTES_FOR_PAGES = 4_300_000

USER_AGENT = "automated-client/1.0"




PROXY_REASON_SECONDS = 5
PROXY_REASON_BYTES = 4_000
PROXY_REASON_CHARS = 300






MAX_HTML_CHARS = MAX_PAGE_BYTES


MAX_TEXT_CHARS = 2 * MAX_HTML_CHARS
MAX_PAGE_MARKS = 16_384
MAX_PARSE_BYTES = 4 * MAX_TEXT_CHARS
INLINE_HTML_CHARS = 2_000
PARSE_SECONDS = 20.0
TOO_LONG = "the page is longer than {n:,} characters and was not turned into text"
TOO_SLOW = "the page could not be turned into text within the time allowed"
NOT_PARSED = "the page could not be turned into text"
_PROJECT = Path(__file__).resolve().parents[2]
_CHILD = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from harness.world.web import _child_output; "
    "sys.stdout.write(_child_output(sys.stdin.buffer.read()))"
)




_TEXT_ENCODINGS = frozenset(codecs.lookup(name).name for name in (
    "utf-8", "utf-16", "utf-16-le", "utf-16-be", "ascii", "latin-1", "ibm866",
    "iso-8859-2", "iso-8859-3", "iso-8859-4", "iso-8859-5", "iso-8859-6", "iso-8859-7",
    "iso-8859-8", "iso-8859-10", "iso-8859-13", "iso-8859-14", "iso-8859-15", "iso-8859-16",
    "koi8-r", "koi8-u", "mac-roman", "mac-cyrillic", "cp874", "cp1250", "cp1251", "cp1252",
    "cp1253", "cp1254", "cp1255", "cp1256", "cp1257", "cp1258", "gbk", "gb2312", "gb18030",
    "big5", "euc-jp", "iso-2022-jp", "shift_jis", "euc-kr"))

_ABSOLUTE = re.compile(r"https?://\S+", re.IGNORECASE)
_KIND = re.compile(r"[a-z0-9.+_-]+/[a-z0-9.+_-]+")
_CHARSET = re.compile(r"charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)", re.IGNORECASE)
_META_CHARSET = re.compile(rb"<meta[^>]{0,200}?charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)",
                           re.IGNORECASE)
_SPACES = re.compile(r"\s+")

_SKIPPED = {"script", "style", "noscript", "template", "svg", "head"}

_PARAGRAPHS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "table",
               "ul", "ol", "dl", "hr", "section", "article", "figure", "form"}
_BLOCKS = _PARAGRAPHS | {"br", "div", "li", "tr", "dt", "dd", "header", "footer", "nav",
                         "aside", "main", "address", "fieldset", "figcaption", "details",
                         "summary", "caption", "body"}









_SKIPPED_2 = _SKIPPED - {"noscript"}
_BLOCKS_2 = (_BLOCKS | {"noscript"}) - {"tr"}
_OWN_WORDS = {"button", "select", "option", "label", "input", "textarea"}
IMAGE = "[image: {}]"
MAX_SPAN = 20
_LINE_BREAK = re.compile("\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85  ]")

_PART_TAGS = {"main", "article", "nav", "header", "footer", "aside"}
_PART_ROLES = {"main": "main", "navigation": "nav", "banner": "header",
               "contentinfo": "footer", "complementary": "aside", "article": "article"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_CLOSING = ".,;:!?)]}'\"’”»…|-–—/"
_FILE_NAMES = {"application/pdf": "a PDF file", "application/zip": "a ZIP archive",
               "application/octet-stream": "a binary file"}
_FAMILY_NAMES = {"image": "an image", "audio": "a sound file", "video": "a video",
                 "font": "a font file"}


class FetchError(Exception):
    """A page or a search could not be had. The message says why, in plain words.
    `status` is the site's own HTTP answer (400 or more) when that was the reason,
    else 0 (never a refusal of the proxy in the model's machine)."""

    def __init__(self, message: str = "", status: int = 0, quoted: Optional[str] = None):
        super().__init__(message)
        self.status = status





        self.quoted = quoted


def _clean(text: str) -> str:
    """A piece of a failure's line with control markers replaced (as world_tools._fact does
    for the whole line), before any of it is quoted."""
    return strip_control_markers(text)[0]


class NotTheTunnel(Exception):
    """(Settings.vm_harness_user) The proxy's port inside the model's machine was not held by the
    harness's tunnel (`through_tunnel`), or what holds it could not be read. The message says it
    in words for the model, `owner` in words for the owner. `holder`: the user id that holds it,
    "own" (the tunnel's account, by another connection), "" (nobody) or "unread"; `sent`: whether
    the request had been made (what came back is then left out)."""

    def __init__(self, address: str, holder: str, sent: bool):
        self.holder, self.sent = holder, sent
        if holder == "unread":
            when, then = (" after the request", "what came back was left out") if sent else \
                ("", "no request was sent")
            super().__init__(f"what holds the port {address} on your machine could not be read"
                             f"{when}, so {then}")
            self.owner = (f"what holds the web proxy's port {address} inside the model's machine "
                          f"could not be read" + (" after a request: what came back was left out"
                                                  if sent else ": no request is sent through it"))
            return
        who = {"": "nobody", "own": "a new connection of the tunnel's account"}.get(
            holder, f"user id {holder}")
        if holder in ("", "own"):
            super().__init__("the connection was lost during the request, so what came back was "
                             "left out" if sent else NO_CONNECTION)
        else:
            super().__init__(f"the port {address} on your machine " + (
                "changed hands during the request, so what came back was left out" if sent else
                "is held by another program, so no request was sent"))
        if sent and not holder:
            changed = "was let go by the tunnel during a request (held by nobody after it)"
        else:
            changed = f"changed hands during a request (held by {who} after it)"
        self.owner = (f"the web proxy's port {address} inside the model's machine " + (
            f"{changed}: what came back was left out"
            if sent else f"is held by {who}, not by the harness's tunnel: no request is sent "
                         f"through it"))


class NotText(FetchError):
    """A page was fetched but could not be turned into text. The message says why."""


@dataclass
class Page:
    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes


    cut: bool = False
    total_bytes: Optional[int] = None


class Fetcher(Protocol):
    def fetch(self, url: str) -> Page: ...


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str


@dataclass
class SiteResults:
    """What one site gave for a search: its results, or the plain fact of why
    there are none from it (then `failure` says so)."""
    site: str
    hits: list[SearchHit]
    failure: str = ""
    page: int = 1


    failure_quoted: str = ""

    note: str = ""


class SearchEngine(Protocol):
    site: str
    sites: tuple[str, ...]
    per_site: int
    limits: str

    def search(self, query: str, site: Optional[str] = None,
               page: int = 1) -> list[SiteResults]: ...




def check_url(url: str) -> None:
    """Raise FetchError unless this is a plain http or https address."""
    if not url or any(c.isspace() or not c.isprintable() for c in url):
        raise FetchError("the address must be one unbroken piece of text, "
                         "without spaces or control characters")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        raise FetchError(f"{url} is not a well-formed address") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise FetchError("only addresses that start with http:// or https:// can be fetched")
    if not host:
        raise FetchError(f"{url} names no site")


def curl_command(url: str, token: str, max_bytes: int, timeout: float, proxy: str = "") -> str:
    """The shell command for one fetch. `token` marks the lines the harness reads.
    With `proxy` (http://host:port), curl goes only through it, whatever the model's
    machine's own settings say, and asks it for a tunnel (CONNECT) for http://
    addresses too: so a refusal is always the proxy's, never a site's page."""








    via = f"--proxy {shlex.quote(proxy)} --noproxy '' --proxytunnel " if proxy else ""
    curl = (f"curl -q -sS -g -L --max-redirs {MAX_REDIRECTS} --compressed "
            f"-A {shlex.quote(USER_AGENT)} --proto =http,https --proto-redir =http,https "
            f"{via}--max-time {math.ceil(timeout)} -o - "
            f"-w '%{{stderr}}{token} %{{json}}\\n{token} length %header{{content-length}}\\n"
            f"{token} encoding %header{{content-encoding}}\\n' -- {shlex.quote(url)}")
    return (f"f=$(mktemp) && e=$(mktemp) || exit 1; trap 'rm -f \"$f\" \"$e\"' EXIT; "
            f"{curl} 2>\"$e\" | head -c {max_bytes + 1} > \"$f\"; rc=${{PIPESTATUS[0]}}; "
            f"cat \"$e\"; echo; echo \"{token} body\"; "
            f"head -c {max_bytes + 1} \"$f\" | base64; echo \"{token} end $rc\"")




PORT_TABLES = "/proc/net/tcp /proc/net/tcp6"





CURL_FROM_ANYWHERE = (
    "curl() { local r=${SRANDOM:?}; printf 'interface = \"host!127.%d.%d.%d\"\\n' "
    "$((r % 254 + 1)) $((r >> 8 & 255)) $((r >> 16 & 255)) | command curl -q -K - \"$@\"; }; ")


def through_tunnel(command: str, proxy: str, token: str) -> str:
    """(bash, as the harness's own account) `command`, whose curl goes through `proxy`, run only
    while the proxy's port is held by the harness's tunnel: the listening socket on exactly
    that address was made by this same account (the egress tunnel logs in as it, vm/supervise.py
    --tunnel-user). Looked at before (held by anything else: nothing is run) and again after: the
    same socket (its inode) was seen both times. Its last line is `token` port WHO: "held" (so
    it was), else "none", "own INODE", "UID INODE" or "unread" (missing IPv4 header,
    incomplete read, or an IPv6 wildcard alone, which need not cover IPv4). The IPv6 table
    may be absent. Only an exact IPv4 listener for this account permits a request.
    Who listens is not yet who answers: a socket bound to that port while the tunnel was down, and
    half open towards the very address and port curl connects from, would be given the connection
    before the listener. So curl connects from an address nobody can know before it does
    (CURL_FROM_ANYWHERE).
    What is left without root: that address stays the same for one run of curl and can be read in
    /proc/net/tcp once it has connected, so a later connection of the same run (a redirect to
    another site) could still be met in that way; an https:// page then fails curl's certificate
    check, an http:// one would not. An account that can become root there (the model's has sudo)
    can do anything, to these looks too."""
    host, port = proxy.removeprefix("http://").rstrip("/").rsplit(":", 1)
    port = f"{int(port):04X}"
    host = ipaddress.IPv4Address(host).packed[::-1].hex().upper()
    every, mapped = "0" * 8, "0" * 16 + "FFFF0000"
    also = "|".join(f'"{a}:{port} 0A"' for a in (every, mapped + host, mapped + every))


    return (
        'tables() { cat "$1" && { [ ! -e "$2" ] || cat "$2"; } && echo complete; }; '
        "held() { local n a b s u i header= exact= r=none; "
        "while read -r n a b s _ _ _ u _ i _; do "
        'if [ "$n" = complete ] && [ "$header" = yes ]; then echo "${exact:-$r}"; return; fi; '
        '[ "$b" = rem_address ] && header=yes; '
        f'case "$a $s" in "{host}:{port} 0A") '
        '[ -z "$exact" ] || continue; '
        "[[ $u =~ ^[0-9]+$ && $i =~ ^[0-9]+$ ]] || break; "
        '[ "$u" = "$UID" ] && u=own; exact="$u $i";; '
        f'{also}) [[ $u =~ ^[0-9]+$ && $i =~ ^[0-9]+$ ]] || break; r="$u $i";; '
        f'"{every * 4}:{port} 0A") [ "$r" = none ] && r=unread;; esac; '
        f"done < <(tables {PORT_TABLES} 2>/dev/null); echo unread; }}; "
        f"{CURL_FROM_ANYWHERE}p=$(held); "
        f'case $p in own*) ;; *) echo "{token} port $p"; exit;; esac; {command}; '
        f'q=$(held); [ "$q" = "$p" ] && q=held; echo "{token} port $q"'
    )


CURL_WRITE_ERROR = 23


def _whole_size(facts_text: str, token: str, facts: dict) -> Optional[int]:
    """The size of a page that was cut, in bytes, when it can be known: the length the
    site gave for it, when it was sent as it is (not compressed); else None."""
    def header(name: str) -> str:
        at = facts_text.rfind(f"{token} {name} ")
        return facts_text[at + len(token) + len(name) + 2:].split("\n", 1)[0].strip() if at >= 0 else ""
    if header("encoding").lower() not in ("", "identity"):
        return None
    length = header("length")
    return int(length) if length.isdigit() and len(length) < 16 else None


def proxy_reason_command(proxy: str, target: str, token: str, agent: str = "") -> str:
    """The shell command that asks the proxy again for a tunnel to `target`
    (host:port) and prints its answer: curl keeps the text of a refused tunnel
    to itself, and the proxy puts its reason there."""
    return (
        f"echo {token}; curl -q -sS --noproxy '*' --max-time {PROXY_REASON_SECONDS} "
        f"--max-filesize {PROXY_REASON_BYTES} -A {shlex.quote(agent or USER_AGENT)} -X CONNECT "
        f"--request-target {shlex.quote(target)} -H {shlex.quote('Host: ' + target)} "
        f"-w '\\n{token} end %{{http_code}}\\n' -- {shlex.quote(proxy.rstrip('/') + '/')}"
    )


def _tunnel_target(url: str) -> str:
    """host:port of an address, as a proxy is asked for a tunnel to it: the port the address
    names, whatever it is (0 too, or one no port can be); the scheme's own only where it names none."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = parts.netloc.rpartition(":")[2]
    if port is None:
        port = 443 if parts.scheme.lower() == "https" else 80
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _unconfirmed(result: ShellResult) -> bool:
    return (
        result.exit_code is None or result.held_open or result.timed_out or result.timeout_unknown
    )


class CurlFetcher:
    """Fetches pages by running curl through a Shell. In the real life that is
    the shell inside the model's machine: the traffic leaves from there, through the
    proxy that is its only way out (`proxy`, http://host:port), and the host
    never connects to the web for the model. The shell must keep
    SHELL_BYTES_FOR_PAGES of output, or a large page cannot come back whole.
    Without `proxy`, curl reaches the web as the shell's machine lets it.
    Where the shell has an account of the harness's own (Settings.vm_harness_user), every
    request goes through `proxy` only while the harness's tunnel holds its port
    (`through_tunnel`); `tell_owner` is given a line for the owner when something else does,
    and returns False when it could not be written (the same line is then told again)."""

    agent = ""

    def __init__(self, shell: Shell, max_bytes: int = MAX_PAGE_BYTES, timeout: float = 45,
                 proxy: str = "", tell_owner: Callable[[str], Optional[bool]] = lambda text: None):
        self.shell = shell
        self.max_bytes = max_bytes
        self.timeout = timeout
        self.proxy = proxy
        self.tell_owner = tell_owner
        self._told = ""


        self.line_length: Optional[Callable[[str], int]] = (
            self._line_length if hasattr(shell, "line_length") else None)

    def _line_length(self, url: str) -> int:
        """(shell.SshShell.line_length; the token is always as long as the one put here)"""
        token = "0" * 16
        return self.shell.line_length(self._checked(self._curl(url, token), token),
                                      self.timeout + 15, login=False, **as_own(self.shell))

    def _curl(self, url: str, token: str) -> str:
        command = curl_command(url, token, self.max_bytes, self.timeout, self.proxy)
        if not self.agent:
            return command

        return command.replace(
            f"-A {shlex.quote(USER_AGENT)} ", f"-A {shlex.quote(self.agent)} ", 1
        )

    def _checked(self, command: str, token: str) -> str:
        """`command` as it is sent: through `through_tunnel` with the harness's own account."""
        if self.proxy and getattr(self.shell, "own_user", None) and not getattr(self.shell, "local_proxy", False):
            return through_tunnel(command, self.proxy, token)
        return command

    def _run(self, command: str, token: str, timeout: float) -> ShellResult:
        """One command of the harness's that goes through the proxy. NotTheTunnel when the
        harness's tunnel did not hold the proxy's port all the while."""
        checked = self._checked(command, token)
        result = self.shell.run(checked, timeout, login=False, **as_own(self.shell))
        if checked == command:
            return result
        before, sent, _ = result.output.partition(f"{token} end ")
        last = re.search(rf"^{token} port (held|none|own|unread|[0-9]+)(?: [0-9]+)?\n?\Z",
                         result.output, re.MULTILINE)
        if last is None or result.dropped_bytes:


            return replace(result, output=before)
        holder = last.group(1)
        if holder == "held":
            self._told = ""
            return result
        lost = NotTheTunnel(self.proxy.removeprefix("http://").rstrip("/"),
                            "" if holder == "none" else holder, bool(sent))

        if (lost.holder or sent) and lost.owner != self._told:
            if self.tell_owner(lost.owner) is not False:
                self._told = lost.owner
        raise lost

    def fetch(self, url: str) -> Page:
        """(shell.CommandTooLong, from the shell, for an address too long to be sent: nothing
        is started; with its share and room, `measure`, where the shell can say them.)"""
        check_url(url)
        if self.line_length is not None:
            share, room = measure(self.line_length, url)
            if share > room:
                raise CommandTooLong(self.line_length(url), share, room)
        token = secrets.token_hex(8)







        try:
            result = self._run(self._curl(url, token), token, self.timeout + 15)
        except NotTheTunnel as e:
            raise FetchError(f"could not fetch {url}: {e}") from None
        out = result.output
        head_at, end_at = out.find(f"{token} {{"), out.rfind(f"{token} end ")
        body_at = out.rfind(f"{token} body\n", 0, end_at if end_at >= 0 else None)
        if _unconfirmed(result):
            reason = (
                f"no answer within {self.timeout:g} seconds"
                if result.timed_out
                else "the command's result is unknown"
            )
            raise FetchError(f"could not fetch {url}: {reason}")
        if end_at < 0:
            printed = one_line(out[-300:], 300)
            lead = f"could not fetch {url}: the answer did not come back whole through the shell"
            raise FetchError(f"{lead} ({printed or 'it printed nothing'})",
                             quoted=f"{_clean(lead)} "
                                    f"({held(_clean(printed)) if printed else 'it printed nothing'})")
        facts, body = {}, b""
        try:
            code = int(out[end_at:].split()[2])
            if head_at >= 0:
                facts, after = json.JSONDecoder().raw_decode(out, head_at + len(token) + 1)

                start = body_at + len(token) + 6 if body_at > head_at else after
                body = base64.b64decode(out[start:end_at])
        except (ValueError, IndexError):
            raise FetchError(f"could not fetch {url}: the answer could not be read") from None
        cut = len(body) > self.max_bytes
        if cut:

            body = body[:self.max_bytes]
            if code == CURL_WRITE_ERROR:
                code, facts = 0, {**facts, "errormsg": None}
        tunnel = facts.get("http_connect") or 0
        if code != 0 and self.proxy and isinstance(tunnel, int) and tunnel >= 300:
            raise self._refusal(url, facts.get("url_effective") or url, tunnel)
        if code != 0 or head_at < 0:
            said = one_line(out[:head_at if head_at >= 0 else end_at], 300)
            reason = facts.get("errormsg") or said
            raise FetchError(f"could not fetch {url}: {reason or f'curl ended with code {code}'}",
                             quoted=f"{_clean(f'could not fetch {url}: ')}"
                                    f"{held(_clean(one_line(str(reason)))) if reason else f'curl ended with code {code}'}")
        status = int(facts.get("http_code") or 0)

        led_to = facts.get("url_effective") or url
        final_url = strip_control_markers(led_to)[0]
        if status >= 400:

            raise FetchError(f"{final_url} answered {status} {_phrase(status)}".rstrip(),
                             status=status,
                             quoted=(f"{final_url if led_to == url else held(final_url)} "
                                     f"answered {status} {_phrase(status)}").rstrip())
        return Page(url, final_url, status, facts.get("content_type") or "", body, cut=cut,
                    total_bytes=_whole_size(out[:body_at if body_at > head_at else end_at], token,
                                            facts) if cut else None)

    def _refusal(self, url: str, last_url: str, status: int) -> FetchError:
        """The failure for a tunnel the proxy would not open, with the
        proxy's own reason when it refused (403) and gave one. `last_url` is
        where curl was going: a redirect may have led there."""
        if status == NO_CONNECTION_STATUS:
            return FetchError(f"could not fetch {url}: {NO_CONNECTION}")
        address = self.proxy.removeprefix("http://").rstrip("/")
        try:
            target = _tunnel_target(last_url)
        except ValueError:
            target = _tunnel_target(url)
        start = f"could not fetch {url}: the proxy at {address}"
        if status != 403:
            return FetchError(
                f"{start} could not open a connection to {target} ({status} {_phrase(status)})"
            )
        lead = f"{start} refused the connection to {target}"
        reason = self._proxy_reason(target)
        if not reason:
            return FetchError(lead)

        return FetchError(f"{lead}: {reason}", quoted=f"{_clean(lead)}: {held(_clean(reason))}")

    def proxy_answers(self) -> bool:
        """Whether the proxy answers inside the shell's machine. It is asked for a
        tunnel to 0.0.0.0, which it refuses at once: nothing leaves the machine.
        MachineUnreachable if the machine cannot be reached; NotTheTunnel if something other
        than the harness's tunnel holds its port."""
        if not self.proxy:
            return False
        token = secrets.token_hex(8)
        try:
            result = self._run(
                proxy_reason_command(self.proxy, "0.0.0.0:9", token, self.agent),
                token,
                PROXY_REASON_SECONDS + 15,
            )
        except NotTheTunnel as e:
            if e.holder in ("", "own"):
                return False
            raise
        if _unconfirmed(result):
            return False
        _, _, status = result.output.rpartition(f"{token} end ")
        code = status.split()[:1]
        return bool(code) and code[0].isdigit() and code[0] != "000"

    def _proxy_reason(self, target: str) -> str:
        token = secrets.token_hex(8)
        try:
            result = self._run(
                proxy_reason_command(self.proxy, target, token, self.agent),
                token,
                PROXY_REASON_SECONDS + 15,
            )
        except (MachineUnreachable, CommandTooLong, NotTheTunnel):
            return ""
        if _unconfirmed(result):
            return ""
        said, start, rest = result.output.partition(f"{token}\n")
        text, end, status = rest.rpartition(f"\n{token} end ")
        if not start or not end or status.split()[:1] != ["403"]:
            return ""
        return clip(one_line(text, 300), PROXY_REASON_CHARS)[0]


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return ""




class _TextBuilder(HTMLParser):
    """Collects the title and the readable lines of a page. Links are resolved
    against `base_url` (the page's own address, or its <base href>)."""

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self._base = base_url
        self._base_seen = False
        self.lines: list[str] = []
        self._line: list[str] = []
        self._gap = False
        self._title: Optional[list[str]] = None
        self._in_title = False
        self._skip = ""
        self._skip_depth = 0
        self._pre = 0
        self._href: Optional[str] = None
        self._link: list[str] = []
        self._remaining = MAX_TEXT_CHARS

    def _charge(self, chars: int) -> None:


        self._remaining -= chars
        if self._remaining < 0:
            raise NotText(NOT_PARSED)

    def _append(self, piece: str) -> None:
        self._charge(len(piece))
        self._line.append(piece)

    def convert(self, html: str) -> tuple[str, str]:
        try:
            self.feed(html)
            self.close()
        except (NotText, MemoryError):
            raise
        except Exception:
            pass
        return self.result()

    def result(self) -> tuple[str, str]:
        self._end_link()
        self._end_line()
        title = " ".join("".join(self._title or []).split())
        return title[:300], "\n".join(self.lines)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "base" and not self._base_seen:
            self._base_seen = True
            href = (dict(attrs).get("href") or "").strip()
            if href:
                self._base = _join(self._base, href)
            return
        if tag == "title" and self._title is None and self._skip in ("", "head"):
            self._title, self._in_title = [], True
            return
        self._in_title = False
        if self._skip:
            if tag == self._skip:
                self._skip_depth += 1
            if not (tag == "body" and self._skip == "head"):
                return
            self._skip = ""
        if tag in _SKIPPED:
            self._skip, self._skip_depth = tag, 1
        elif tag == "a":
            self._end_link()
            self._href = dict(attrs).get("href") or None
        elif tag in ("td", "th"):
            self.handle_data(" ")
        elif tag in _BLOCKS:
            self._end_line(gap=tag in _PARAGRAPHS)
        if tag == "pre":
            self._pre += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif self._skip:
            if tag == self._skip:
                self._skip_depth -= 1
                if self._skip_depth == 0:
                    self._skip = ""
        elif tag == "a":
            self._end_link()
        elif tag in _BLOCKS:
            if tag == "pre":
                self._pre = max(0, self._pre - 1)
            self._end_line(gap=tag in _PARAGRAPHS)

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
        elif self._skip:
            return
        elif self._pre:
            first, *rest = data.replace("\r\n", "\n").split("\n")
            self._append(first)
            for piece in rest:
                self._end_line()
                self._append(piece)
        else:
            data = _SPACES.sub(" ", data)
            if not self._line or self._line[-1].endswith(" "):
                data = data.lstrip(" ")
            if data:
                self._append(data)
        if self._href is not None and not self._in_title:
            self._link.append(data)

    def _end_line(self, gap: bool = False) -> None:
        line, self._line = "".join(self._line).rstrip(), []
        if line:
            if self.lines:
                self._charge(2 if self._gap else 1)
            if self._gap and self.lines:
                self.lines.append("")
            self._gap = False
            self.lines.append(line)
        self._gap = self._gap or gap or (not line and self._pre > 0)

    def _end_link(self) -> None:
        """Add the target after a link's text, when it says more than the text does."""
        href, self._href = (self._href or "").strip(), None
        text, self._link = " ".join("".join(self._link).split()), []
        if href and not href.startswith("#"):
            href = _join(self._base, href)
        if text and href != text and _ABSOLUTE.fullmatch(href):
            if self._line:
                self._line[-1] = self._line[-1].rstrip(" ")
            self._append(f" ({href})" if self._line else f"({href})")


def _join(base: str, href: str) -> str:
    """`href` as a full address, read from the page at `base`; as written if that fails."""
    try:
        return urljoin(base, href)
    except ValueError:
        return href


class _PageBuilder(_TextBuilder):
    """The second version of the page's text (see _SKIPPED_2), which also records where
    the page's own headings and marked parts begin and end, as (line, column) of the
    lines it writes. With `short_site` (an origin such as https://en.wikipedia.org), a
    link to an address of that origin is followed by the rest of its address only (its
    path, beginning with /); with `decode`, every link address is shown with its
    percent-encoded letters decoded (`shown_address`)."""

    def __init__(self, base_url: str = "", short_site: str = "", decode: bool = False,
                 fixed: bool = False) -> None:
        super().__init__(base_url)
        self._short = short_site
        self._decode = decode
        self._fixed = fixed
        self._tables: list[dict] = []
        self.headings: list[dict] = []
        self.parts: list[dict] = []
        self._open_h: Optional[dict] = None
        self._open_parts: dict[str, list[dict]] = {}
        self._inside: dict[str, int] = {}
        self._marks: set[int] = set()
        self._owed = False

    def _at(self) -> list[int]:
        return [len(self.lines), len("".join(self._line))]

    def _put(self, piece: str) -> None:
        """A piece of the harness's own layout (a cell's mark): never with a space before
        it at a line's start, nor two spaces after the cell's last word."""
        while self._line and len(self._line) - 1 not in self._marks:
            self._line[-1] = self._line[-1].rstrip(" ")
            if self._line[-1]:
                break
            self._line.pop()
        piece = piece if self._line else piece.lstrip(" ")
        if piece:
            self._marks.add(len(self._line))
            self._append(piece)
        self._owed = False

    def _end_line(self, gap: bool = False) -> None:


        if self._line and all(n in self._marks or not piece.strip()
                              for n, piece in enumerate(self._line)):
            self._line = []
        self._marks, self._owed = set(), False
        super()._end_line(gap)

    def _own_word(self) -> None:
        """What comes next is a word of its own: a space, unless one is there already."""
        if self._pre:
            return
        if self._line and not self._line[-1].endswith(" "):
            self._append(" ")
        if self._href is not None and self._link and not self._link[-1].endswith(" "):
            self._link.append(" ")


    def _in_cell(self) -> bool:
        return bool(self._tables) and self._tables[-1]["cell"]

    def _block_edge(self, tag: str) -> None:
        if self._fixed and self._in_cell():
            self._own_word()
        else:
            self._end_line(gap=tag in _PARAGRAPHS)

    def _row_start(self) -> None:
        self._row_end()
        self._end_line()
        self._tables[-1].update(row=True, cells=0, pad=0)

    def _row_end(self) -> None:
        table = self._tables[-1]
        if table["row"]:
            if table["cells"]:
                self._put(" | " * table["pad"] + " |")
            table.update(row=False, cell=False, pad=0)
            self._end_line()

    def _cell_start(self, attrs: dict) -> None:
        if not self._tables:
            self.handle_data(" ")
            return
        table = self._tables[-1]
        if not table["row"]:
            self._row_start()
        self._put(" | " * table["pad"] + (" | " if table["cells"] else "| "))
        try:
            span = int(str(attrs.get("colspan") or "1").strip())
        except ValueError:
            span = 1
        table.update(cells=table["cells"] + 1, cell=True, pad=max(0, min(span, MAX_SPAN) - 1))


    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "base" and not self._base_seen:
            self._base_seen = True
            href = (dict(attrs).get("href") or "").strip()
            if href:
                self._base = _join(self._base, href)
            return
        if tag == "title" and self._title is None and self._skip in ("", "head"):
            self._title, self._in_title = [], True
            return
        self._in_title = False
        if self._skip:
            if tag == self._skip:
                self._skip_depth += 1
            if not (tag == "body" and self._skip == "head"):
                return
            self._skip = ""
        found = dict(attrs)
        if tag in _SKIPPED_2:
            self._skip, self._skip_depth = tag, 1
            return
        if tag == "a":
            self._end_link()
            self._href = found.get("href") or None
        elif tag == "table":
            self._end_line(gap=True)
            self._tables.append({"row": False, "cells": 0, "cell": False, "pad": 0})
        elif tag == "tr":
            if self._tables:
                self._row_start()
            else:
                self._end_line()
        elif tag in ("td", "th"):
            self._cell_start(found)
        elif tag == "br" and self._in_cell():
            self._own_word()
        elif tag == "img":
            alt = " ".join((found.get("alt") or "").replace("﻿", "").split())
            if alt:
                self._own_word()
                self.handle_data(IMAGE.format(alt))
                self._own_word()
        elif tag in _OWN_WORDS:
            self._own_word()
        elif tag in _BLOCKS_2:
            self._block_edge(tag)
        if tag == "pre" and not (self._fixed and self._in_cell()):
            self._pre += 1
        self._mark_start(tag, found)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
            return
        if self._skip:
            if tag == self._skip:
                self._skip_depth -= 1
                if self._skip_depth == 0:
                    self._skip = ""
            return
        if tag == "a":
            self._end_link()
        elif tag == "br":
            return
        elif tag == "table":
            if self._tables:
                self._row_end()
                self._tables.pop()
            self._end_line(gap=True)
        elif tag == "tr":
            if self._tables:
                self._row_end()
        elif tag in ("td", "th"):
            if self._tables:
                self._tables[-1]["cell"] = False
        elif tag in _OWN_WORDS:
            self._own_word()
        elif tag in _BLOCKS_2:
            if tag == "pre" and not (self._fixed and self._in_cell()):
                self._pre = max(0, self._pre - 1)
            self._block_edge(tag)
        self._mark_end(tag)

    def handle_data(self, data: str) -> None:
        data = data.replace("﻿", "")
        if self._pre and not self._skip and not self._in_title:
            data = _LINE_BREAK.sub("\n", data)
        elif self._owed and not self._skip and not self._in_title and data.strip():

            if not data[0].isspace() and data[0] not in _CLOSING:
                data = " " + data
            self._owed = False
        if self._open_h is not None and not self._skip and not self._in_title:
            self._open_h["parts"].append(data)
        super().handle_data(data)

    def _end_link(self) -> None:
        href, self._href = (self._href or "").strip(), None
        text, self._link = " ".join("".join(self._link).split()), []
        if href and not href.startswith("#"):
            href = _join(self._base, href)
        if text and href != text and _ABSOLUTE.fullmatch(href):
            shown = shown_address(href, self._short, self._decode, self._fixed)
            if shown == text:
                return
            if self._line:
                self._line[-1] = self._line[-1].rstrip(" ")
            self._append(f" ({shown})" if self._line else f"({shown})")
            self._owed = True


    def _check_mark_room(self) -> None:
        if len(self.parts) + len(self.headings) + int(self._open_h is not None) >= MAX_PAGE_MARKS:
            raise NotText(NOT_PARSED)

    def _mark_start(self, tag: str, attrs: dict) -> None:
        role = str(attrs.get("role") or "").strip().lower()
        kind = how = None
        if tag in _PART_TAGS:
            kind, how = tag, f"<{tag}>"
        if role in _PART_ROLES and _PART_ROLES[role] != kind:
            kind = _PART_ROLES[role]
            how = f'<{tag} role="{role}">' if tag in _PART_TAGS else f'role="{role}"'
        if kind:
            self._check_mark_room()
            part = {"kind": kind, "how": how, "count": 1, "start": self._at(), "end": None}
            self._open_parts.setdefault(tag, []).append(part)
            self._inside[kind] = self._inside.get(kind, 0) + 1
            self.parts.append(part)
        elif tag in self._open_parts:

            self._open_parts[tag][-1]["count"] += 1
        if tag in _HEADINGS and self._open_h is None:
            self._check_mark_room()
            self._open_h = {
                "level": int(tag[1]),
                "parts": [],
                "start": self._at(),
                "inside": sorted(self._inside),
            }

    def _mark_end(self, tag: str) -> None:
        if self._open_h is not None and tag == f"h{self._open_h['level']}":
            heading, self._open_h = self._open_h, None
            heading["text"] = " ".join("".join(heading.pop("parts")).split())
            self.headings.append(heading)
        stack = self._open_parts.get(tag)
        if stack:
            part = stack[-1]
            part["count"] -= 1
            if not part["count"]:
                part["end"] = self._at()
                stack.pop()
                if not stack:
                    del self._open_parts[tag]
                kind = part["kind"]
                self._inside[kind] -= 1
                if not self._inside[kind]:
                    del self._inside[kind]

    def marks(self) -> dict:
        """The headings and marked parts, for the outline (`world.outline`). Call after
        result(). A part never closed runs to the end of the text."""
        for part in self.parts:
            if part["end"] is None:
                part["end"] = [len(self.lines), 0]
        return {
            "headings": [
                {k: h[k] for k in ("level", "text", "start", "inside")} for h in self.headings
            ],
            "parts": [{k: p[k] for k in ("kind", "how", "start", "end")} for p in self.parts],
        }




_PERCENT_RUN = re.compile(r"(?:%[0-9A-Fa-f]{2})+")


def _decoded_run(run: str) -> str:
    """A run of %XX escapes with each whole UTF-8 letter of it decoded, when that letter
    is not ASCII, prints, and is not a space; every other escape kept as written."""
    pieces = [run[i:i + 3] for i in range(0, len(run), 3)]
    raw = [int(p[1:], 16) for p in pieces]
    out, i = [], 0
    while i < len(raw):
        lead = raw[i]
        size = 2 if 0xC2 <= lead <= 0xDF else 3 if 0xE0 <= lead <= 0xEF else \
            4 if 0xF0 <= lead <= 0xF4 else 0
        if size and i + size <= len(raw):
            try:
                letter = bytes(raw[i:i + size]).decode("utf-8")
            except UnicodeDecodeError:
                letter = ""
            if letter and letter.isprintable() and not letter.isspace() \
                    and unicodedata.category(letter) != "Cf":
                out.append(letter)
                i += size
                continue
        out.append(pieces[i])
        i += 1
    return "".join(out)


def decoded_address(url: str) -> str:
    """An address with its percent-encoded letters that are not ASCII written as the
    letters themselves; `encoded_address` gives back the same address."""
    return _PERCENT_RUN.sub(lambda m: _decoded_run(m.group()), url)


def encoded_address(url: str, fixed: bool = False) -> str:
    """An address with every letter that is not ASCII percent-encoded (UTF-8). `fixed`
    (Settings.review_fixes): a site's name that is not ASCII is written in its ASCII form
    (IDNA, as a browser sends it) instead, since a name percent-encoded names no site."""
    def pct(text: str) -> str:
        return "".join(c if ord(c) < 128 else "".join(f"%{b:02X}" for b in c.encode("utf-8"))
                       for c in text)
    if fixed:
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
        except ValueError:
            return pct(url)
        if host and not host.isascii():
            try:
                ascii_host = host.encode("idna").decode("ascii")
            except UnicodeError:
                return pct(url)
            netloc = parts.netloc
            at = netloc.lower().find(host)
            if at >= 0:
                netloc = netloc[:at] + ascii_host + netloc[at + len(host):]
                return pct(urlunsplit((parts.scheme, netloc, parts.path, parts.query,
                                       parts.fragment)))
    return pct(url)


def origin_of(url: str) -> str:
    """scheme://host[:port] of an address, in lower case; "" if it has none."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc or "@" in parts.netloc:
        return ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def shown_address(href: str, short_site: str = "", decode: bool = False,
                  fixed: bool = False) -> str:
    """How a link's full address is shown: as it is; decoded (`decoded_address`) with
    `decode`; and, when it is an address of the origin `short_site`, only the rest of
    it (beginning with /). `fixed` (Settings.review_fixes): never a rest that begins with
    //, which reads as another site's address: the full address instead."""
    shown = decoded_address(href) if decode else href
    if short_site and origin_of(href) == short_site:
        rest = shown[len(short_site):] if shown.lower().startswith(short_site) else ""
        if rest.startswith("/") and not (fixed and rest.startswith("//")):
            return rest
    return shown


def html_to_text(html: str, base_url: str = "", *,
                 seconds: Optional[float] = None) -> tuple[str, str]:
    """The title and the readable text of an HTML page. Scripts, styles and
    pictures are left out; a link keeps its target, resolved against `base_url`,
    when that is a web address. Raises NotText for a page longer than
    MAX_HTML_CHARS, or one that takes more than `seconds` (PARSE_SECONDS if not
    given) to parse."""
    title, text = parse_html(html, base_url, seconds=seconds)[:2]
    return title, text


def parse_html(html: str, base_url: str = "", *, version: int = 1, short: bool = False,
               decode: bool = False, seconds: Optional[float] = None,
               fixed: bool = False) -> list:
    """[title, text] of an HTML page as html_to_text gives it (version 1), or
    [title, text, marks] in the second version (_PageBuilder; `short`: links to the
    page's own origin as the rest of their address; `decode`: addresses decoded). A page
    longer than INLINE_HTML_CHARS is parsed in a child process; NotText as html_to_text."""
    if len(html) > MAX_HTML_CHARS:
        raise NotText(TOO_LONG.format(n=MAX_HTML_CHARS))
    options = ([version, {"short": short, "decode": decode, **({"fixed": True} if fixed else {})}]
               if version != 1 else [1, None])
    if len(html) <= INLINE_HTML_CHARS:
        return _parse_any(html, base_url, *options)


    python = getattr(sys, "_base_executable", None) or sys.executable
    given: Optional[bytes] = json.dumps([html, base_url, *options]).encode("ascii")
    child: Optional[subprocess.Popen] = None
    try:
        child = start_tied([python, "-I", "-c", _CHILD, str(_PROJECT)],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic() + (PARSE_SECONDS if seconds is None else seconds)


        while True:
            try:
                out, _ = child.communicate(given, timeout=min(WAIT_SLICE, max(
                    0.0, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                given = None
                if time.monotonic() >= deadline:
                    child.kill()
                    child.communicate()
                    raise NotText(TOO_SLOW) from None
    except BaseException:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        raise
    if child.returncode != 0 or len(out) > MAX_PARSE_BYTES:
        raise NotText(NOT_PARSED)
    return json.loads(out)


def _child_output(given: bytes) -> str:
    """Enforce the pipe budget at the writer, before communicate buffers any result."""
    result = json.dumps(_parse_any(*json.loads(given)))
    if len(result) > MAX_PARSE_BYTES:
        raise NotText(NOT_PARSED)
    return result


def _parse(html: str, base_url: str) -> tuple[str, str]:
    return _TextBuilder(base_url).convert(html)


def _parse_any(html: str, base_url: str, version: int, options: Optional[dict]) -> list:
    """What parse_html returns, made here or in its child process."""
    if version == 1:
        return list(_parse(html, base_url))
    options = options or {}
    builder = _PageBuilder(base_url, origin_of(base_url) if options.get("short") else "",
                           bool(options.get("decode")), bool(options.get("fixed")))
    title, text = builder.convert(html)
    return [title, text, builder.marks()]


def _text_encoding(name: str) -> Optional[str]:
    """The codec for a charset a page names, if it is a real text encoding."""
    try:
        codec = codecs.lookup(name).name
    except LookupError:
        return None
    return codec if codec in _TEXT_ENCODINGS else None


def _decode(body: bytes, content_type: str) -> str:
    """Text by the charset the server named, else the one the page names, else UTF-8."""
    named = _CHARSET.search(content_type)
    in_page = _META_CHARSET.search(body[:4096])
    charsets = [named.group(1)] if named else []
    if in_page:
        charsets.append(in_page.group(1).decode("ascii"))
    for charset in charsets:
        codec = _text_encoding(charset)
        if codec:
            return body.decode(codec, errors="replace").removeprefix("\ufeff")
    return body.decode("utf-8", errors="replace").removeprefix("\ufeff")


def _kind(page: Page) -> str:
    """The page's media type, such as 'text/html'; guessed when the server gave none."""
    kind = page.content_type.split(";")[0].strip().lower()
    if _KIND.fullmatch(kind):
        return kind
    start = page.body[:1024].lower()
    if b"<html" in start or b"<!doctype html" in start:
        return "text/html"
    return "application/octet-stream" if b"\0" in start else "text/plain"


def page_text(page: Page) -> tuple[str, str]:
    """The title and text of a fetched page. Text and JSON come back as they
    are; a file that is not text is only named, with its size if read in full."""
    title, text, _ = page_parts(page)
    return title, text


@dataclass
class PageParts:
    title: str
    text: str
    marks: Optional[dict] = None
    html: bool = False

    def __iter__(self):
        return iter((self.title, self.text, self.marks))


def page_parts(page: Page, version: int = 1, *, short: bool = False,
               decode: bool = False, fixed: bool = False) -> PageParts:
    """page_text, in the version given (Settings.page_text), with the page's own marks
    in the second version; `short`, `decode` and `fixed` as parse_html. NotText as
    html_to_text."""
    kind = _kind(page)
    if kind in ("text/html", "application/xhtml+xml"):
        parsed = parse_html(_decode(page.body, page.content_type), page.final_url,
                            version=version, short=short, decode=decode, fixed=fixed)
        return PageParts(parsed[0], parsed[1], parsed[2] if len(parsed) > 2 else None, True)
    if kind.startswith("text/") or kind.endswith(("/json", "+json", "/xml", "+xml")):
        return PageParts("", _decode(page.body, page.content_type))
    family = _FAMILY_NAMES.get(kind.split("/")[0])
    name = _FILE_NAMES.get(kind) or (f"{family} ({kind})" if family else f"a file of the kind {kind}")
    size = "" if page.cut else f" of {len(page.body):,} bytes"
    return PageParts("", f"this is {name}{size}; it was not turned into text")
