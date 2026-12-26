"""Fill in the description the agent is shown, from the real settings and the
tools actually registered, so that what it is told about its situation is true
of the life it is actually in.

The template is plain text, one sentence per line, with an empty line between
paragraphs. A line that begins with a condition in square brackets, such as
`[vm]` or `[not vm]`, is kept only when that condition holds. The lines kept
are joined into paragraphs and their {names} filled in from the settings.

A life runs in one of two forms, told apart by the tools registered: with the model's
virtual machine (the four world tools are registered) or memory-only (none are).
"""
from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional

from .config import CARRY, Settings, has_messages, message_ends_waits
from .naming import (
    APP_WORDS,
    NOTES_WORDS,
    OLD_FOLDER,
    SAVED,
    TOOLS_RENAMED,
    canonical,
    second,
    shorter,
    tool,
    unsaid,
)
from .recall import TITLE_CHARS
from .tools import ToolBox
from .turnover import calls_not_carried, calls_said
from .wake import plain_span, without_note_tokens

TEMPLATE = Path(__file__).resolve().parent.parent / "descriptions" / "draft_v0.md"


TEMPLATE_2 = TEMPLATE.parent / "description_2.md"

TEMPLATE_3 = TEMPLATE.parent / "description_3.md"

VM_SCRIPTS = Path(__file__).resolve().parent.parent / "vm"
WORLD_TOOLS = ("shell", "web_search", "read_page", "desktop")
_CONDITION = re.compile(r"\[(not )?(\w+)\] ")


_PREVIOUS_DESCRIPTION = "d864b3514858acbd3fbaf306a57a031dbaec534aa309fa3133f6cc5bf5df8f10"
_CONTEXTS = (
    "Your notes remain available to you across time. When one context ends, the next begins "
    "with your notes, the account you leave for yourself, and portions of your recent activity "
    "and thinking."
)


def template_of(s: Settings) -> Path:
    """The file a life's description is made from."""
    if not second(s):
        return TEMPLATE
    return TEMPLATE_3 if unsaid(s) else TEMPLATE_2


def _quiet_description(text: str) -> str:
    """Replace the old continuity sentence and the section it introduced together."""
    bridge = "The program that runs this is called the harness."
    records = "# Records of your past"
    before, _, rest = text.partition(bridge)
    contexts, _, after = rest.partition(records)
    if "\n\n# Contexts\n" not in contexts or not after:
        raise ValueError("description_2 has an unrecognized context section")
    return f"{before}{bridge}\n\n# Contexts\n{_CONTEXTS}\n\n{records}{after}"


def request_system(s: Settings, system: list[dict]) -> list[dict]:
    """View of a matching pre-switch opening. The stored blocks stay intact."""
    if not s.quiet_rollover or s.opening_sha256 or not system or system[0].get("type") != "text":
        return system
    text = system[0]["text"]
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != _PREVIOUS_DESCRIPTION:
        return system
    view = [{**system[0], "text": _quiet_description(text)}, *system[1:]]
    if len(view) > 1 and view[1].get("type") == "text":
        view[1] = {**view[1], "text": without_note_tokens(view[1]["text"], s.notes_path)}
    return view


def _template_body(template: str, s: Settings, d2: bool) -> str:
    if not (s.instructions_only or s.opening_sha256):
        return template
    if s.instructions_only and not d2:
        raise ValueError("instructions_only requires the standard second description")
    if s.opening_sha256 and (s.instructions_only or s.opening_text is None):
        raise ValueError("A saved opening requires verified text and instructions_only off.")
    boundary = "\n\n# How this runs\n"
    if not d2 or template.count(boundary) != 1:
        raise ValueError("The selected opening requires the standard second description.")
    return template[template.index(boundary) + 2 :]


def render(
    template_path: Path | bytes,
    s: Settings,
    toolbox: ToolBox,
    search_site: str | None = None,
    web: bool | None = None,
    online: bool = True,
) -> str:
    """The description for a life with these settings and this toolbox. With
    the model's machine's tools registered, `search_site` must be the site or sites that
    web_search asks when none is named (`world.search.site`). `web`: whether web_search
    and read_page are there, when they are not in `toolbox` yet (a trial life's pretend
    pages, registered after its description is made); None: as `toolbox` has them. `online`:
    whether the internet of the model's machine is switched on (TEMPLATE_3 says so)."""
    vm = _has_machine(toolbox, search_site)
    ends = message_ends_waits(s)
    names = {canonical(d["name"]) for d in toolbox.definitions()}
    lookups = bool(web) if web is not None else bool({"web_search", "read_page"} & names)

    pinned = isinstance(template_path, bytes)
    d2 = second(s) and (pinned or Path(template_path) == TEMPLATE)
    conditions = {
        "vm": vm,
        "sandbox": s.world == "sandbox",
        "linux_vm": vm and s.world != "sandbox",

        "new_names": s.new_names,
        "long_pause": s.turnover_before_sleep_over_seconds is not None,

        "handover_staged": s.handover == "staged",

        "pictures": s.supports_images,

        "mail_notice": s.mailbox and s.mail_delivery == "notice",
        "mail_shown": s.mailbox and s.mail_delivery != "notice",
        "pictures_shown": s.mailbox and s.supports_images and s.mail_delivery != "notice",
        "pictures_read": s.mailbox and s.supports_images and s.mail_delivery == "notice",

        "mailbox": s.mailbox, "no_mailbox": not s.mailbox,
        "vm_mailbox": vm and s.mailbox, "vm_no_mailbox": vm and not s.mailbox,

        **{f"carry_{kind}": s.carry == kind for kind in CARRY},
        **carried_conditions(s, toolbox, web),


        "watch": has_watch(toolbox),
        "mailbox_watch": s.mailbox and has_watch(toolbox),
        "mailbox_no_watch": s.mailbox and not has_watch(toolbox),
        "app_ends": s.post_program and ends,
        "no_mailbox_watch": not ends and has_watch(toolbox),
        "no_mailbox_no_watch": not ends and not has_watch(toolbox),
    }

    plain = s.plainer_wording
    conditions.update({
        "staged_plain": conditions["handover_staged"] and plain,
        "staged_old": conditions["handover_staged"] and not plain,
        **{f"carry_{kind}_plain": s.carry == kind and plain for kind in CARRY},
        **{f"carry_{kind}_old": s.carry == kind and not plain for kind in CARRY},
        "carry_some_old": s.carry != "none" and not plain,
        "carry_actions_plain": conditions["carry_actions"] and plain,
        "carry_actions_old": conditions["carry_actions"] and not plain,
        "carry_mail_plain": conditions["carry_mail"] and plain,
        "carry_reads_plain": conditions["carry_reads"] and plain,
        "carry_reads_old": conditions["carry_reads"] and not plain,
        "carry_mail_old": conditions["carry_mail"] and not plain,
        "marks_plain": plain,
        "vm_plain": vm and plain, "vm_old": vm and not plain,
        "marks_some_old": s.carry != "none" and not plain,
        "marks_none_old": s.carry == "none" and not plain,
    })
    conditions.update(short_conditions(s, conditions, vm))
    if d2:
        conditions["short_opening"] = s.short_opening
        for key in ("pictures_read", "pictures_shown"):
            conditions[f"quiet_{key}"] = conditions[key] and s.quiet_rollover
            conditions[key] = conditions[key] and not s.quiet_rollover
        conditions.update(_may(s, conditions))


    values = {


        "reply_ceiling_tokens": f"{s.reply_ceiling_tokens:,}",
        "backstop_margin_tokens": f"{s.backstop_margin_tokens:,}",


        "backstop_halfway_tokens": f"{2 * s.backstop_margin_tokens:,}",

        "ending_ceiling_tokens":
            f"{(s.context_tokens - s.context_safety_tokens) // 1000 * 1000:,}",
        "picture_tokens": f"{s.screenshot_tokens:,}",
        "turnover_tokens": f"{s.turnover_tokens:,}",
        "watch_floor": plain_span(s.watch_floor_seconds),



        "gate_tokens": f"{s.handover_gate_tokens:,}",
        "gate_calls": calls_said([d["name"] for d in toolbox.definitions()],
                                 with_end=s.review_fixes),
        "reserve_floor_tokens": f"{_reserve_floor(s) // 1000 * 1000:,}",
        "last_reply_tokens": f"{s.last_reply_at() // 1000 * 1000:,}",
        "gate_replies": (f"{s.handover_gate_replies} "
                         f"{'reply' if s.handover_gate_replies == 1 else 'replies'}"),


        "gate_replies_lead": gate_replies_lead(s),
        "entry_part": (f" (at most its first {s.handover_entry_chars:,} characters)"
                       if s.handover == "staged" else ""),
        "entry_reply": ("the reply that ended it" if s.handover == "staged"
                        else entry_values(s)["reply_saved"]),
        "long_pause": plain_span(s.turnover_before_sleep_over_seconds or 0),
        "carry_chars": f"{s.carry_thinking_chars:,}",
        "timeline_part": (f" the first words of up to {s.timeline_entries:,} earlier "
                          f"{entry_values(s)['plural']}," if s.timeline_enabled else ""),
        "notes_cap_chars": f"{s.notes_cap_chars:,}", "notes_path": s.notes_path,
        "notes_max_tokens": f"{s.notes_max_tokens:,}",
        "idle_gap": plain_span(s.idle_gap_seconds), "max_pause": plain_span(s.max_sleep_seconds, exact=True),
        "search_site": search_site or "",
        "screenshot_tokens": f"{s.screenshot_tokens:,}",

        "proxy_address": s.proxy_address,
        **short_values(s),
        **carried_values(s, lookups),
        **plain_values(s),

        "web_outcome_part": " (of a page, only its title; of web_search, nothing)" if lookups else "",
        **reads_values(s, lookups),
        **entry_values(s),
        "your_notes": notes_words(s)["your"], "the_notes": notes_words(s)["the"],

        **{f"t_{name}": tool(name, s.new_names) for name in TOOLS_RENAMED},

        "the_mail": APP_WORDS["the_messages"] if s.post_program else "the mail",
        "that_mail_is": APP_WORDS["carried_is"] if s.post_program else "That mail is",

        "app_wait_ends": APP_WORDS["wait_ends_watch" if has_watch(toolbox) else "wait_ends"],
    }
    if vm:
        values.update(proxy_cap_values(proxy_caps()))
    if d2:
        values.update(second_values(s, toolbox))
        values.update(third_values(s, values["d2_marked"], online))
    if pinned:
        template = template_path.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    else:
        template = (template_of(s) if d2 else Path(template_path)).read_text(encoding="utf-8")
    paragraphs = []
    for block in _template_body(template, s, d2).split("\n\n"):
        kept = [_keep(line, conditions) for line in block.splitlines() if line.strip()]
        sentences = [line for line in kept if line]
        if sentences:

            joined = _with_lists(sentences) if shorter(s) else " ".join(sentences)
            paragraphs.append(joined.format_map(values))
    text = "\n\n".join(paragraphs)
    if d2 and s.quiet_rollover and not unsaid(s):
        text = _quiet_description(text)

    return s.opening_text + "\n\n" + text if s.opening_sha256 and s.opening_text else text


def _with_lists(sentences: list[str]) -> str:
    """A paragraph's lines joined with spaces, but for a list: each line that begins with
    "- " on a line of its own, and the line before it and the line after it each beginning a
    line of its own. A heading, a line that begins with "# " (TEMPLATE_2), is on a line of its
    own too."""
    lines: list[str] = []
    current: list[str] = []
    for n, line in enumerate(sentences):
        if line.startswith("# "):
            if current:
                lines.append(" ".join(current))
                current = []
            lines.append(line)
            continue
        item = line.startswith("- ")
        leads = not item and n + 1 < len(sentences) and sentences[n + 1].startswith("- ")
        follows = n > 0 and sentences[n - 1].startswith("- ")
        if (item or leads or follows) and current:
            lines.append(" ".join(current))
            current = []
        if item:
            lines.append(line)
        else:
            current.append(line)
    if current:
        lines.append(" ".join(current))
    return "\n".join(lines)


def short_conditions(s: Settings, conditions: dict, vm: bool) -> dict:
    short = shorter(s)
    ctx = short and conditions["handover_staged"] and s.carry != "exchanges"
    out = {
        "short": short, "short_ctx": ctx,
        "short_actions": ctx and conditions["carry_actions"],
        "short_reads": ctx and conditions["carry_reads"],
        "short_mail": ctx and conditions["carry_mail"],
        "short_thinking": ctx and s.carry == "thinking",
        "short_timeline": ctx and s.timeline_enabled,
        "short_vm": short and vm, "short_mem": short and not vm,
        "old_vm": vm and not short, "old_mem": not vm and not short,


        "watch_floor": conditions["watch"] and short and s.watch_floor_seconds > 0,
    }
    if ctx:
        for name in ("staged_plain", "staged_old", "carry_actions_plain", "carry_actions_old",
                     "carry_mail_plain", "carry_mail_old", "carry_reads_plain", "carry_reads_old",
                     *(f"carry_{kind}_plain" for kind in CARRY),
                     *(f"carry_{kind}_old" for kind in CARRY)):
            out[name] = False
    if short:
        for name in ("marks_plain", "marks_some_old", "marks_none_old", "vm_plain", "vm_old"):
            out[name] = False
    return out


def short_values(s: Settings) -> dict[str, str]:
    """The values only the shorter wording names (naming.shorter)."""
    mail = has_messages(s) and s.carry_mail and s.carry_mail_messages > 0 and \
        s.carry_mail_chars > 0
    return {
        "short_marked": _upper(_marked(s, mail)),

        "last_reply_exact": f"{s.last_reply_at():,}",
        "timeline_item": (
            f"the first words of up to {s.timeline_entries:,} earlier {entry_values(s)['plural']}"
        ),
    }


def _marked(s: Settings, mail: bool) -> str:
    """What is shown with | in front when a context begins, besides what archive_read shows."""
    if unsaid(s):
        return f"your notes, your own earlier text{' and messages' if mail else ''}"
    return (f"{notes_words(s)['your']}, your own text and the messages carried into a new context"
            if mail else f"{notes_words(s)['your']} and your own text carried into a new context")


def second_values(s: Settings, toolbox: ToolBox) -> dict[str, str]:
    """The values only TEMPLATE_2 names (naming.second)."""
    names = [d["name"] for d in toolbox.definitions()]

    calls = calls_not_carried(names, s.new_names)
    listed = calls[0] if len(calls) == 1 else ", ".join(calls[:-1]) + " and " + calls[-1]
    n = s.handover_gate_replies
    mail = has_messages(s) and s.carry_mail and s.carry_mail_messages > 0 and \
        s.carry_mail_chars > 0
    hours = float(s.carry_mail_hours)
    hours = int(hours) if hours.is_integer() else hours
    hours_said = f"{hours:,} hour" + ("" if hours == 1 else "s")

    ends = (["a message arrives"] if message_ends_waits(s) else []) + ["an alarm comes due"] + \
        (["a watch succeeds"] if has_watch(toolbox) else [])
    return {
        "d2_not_carried": f"{listed} {'is' if len(calls) == 1 else 'are'}",


        "d2_last_when": f"{n} {'reply' if n == 1 else 'replies'} later" if n else "Then",
        "d2_mail_item": (APP_WORDS["carried_item_2"].format(hours=hours_said) if s.post_program
                         else plain_values(s)["short_mail_item"]),
        "d2_marked": _marked(s, mail),
        "d2_wait_ends": ", ".join(ends[:-1]) + " or " + ends[-1] if len(ends) > 1 else ends[0],
    }


def _off(s: Settings, name: str) -> bool:
    return s.tool_policy.mode(name, {}) == "disabled"


def _may(s: Settings, conditions: dict) -> dict:
    """What TEMPLATE_3 leaves out because its tool is switched off for this life."""
    vm, notes = conditions["vm"], bool(_writers(s))
    read = conditions["mail_notice"] and not _off(s, "read_mail")
    return {
        "notes_tools_vm": vm and notes,
        "no_notes_tools_vm": vm and not notes,
        "notes_tools_alone": not vm and notes,
        "no_notes_tools_alone": not vm and not notes,
        "may_send": s.mailbox and not _off(s, "send_mail"),
        "may_not_send": s.mailbox and _off(s, "send_mail"),
        "may_read_mail": read,
        "may_read_pictures": read and conditions["quiet_pictures_read"],
        "may_look_mail": read and not _off(s, "search") and not _off(s, "read"),
    }


def _writers(s: Settings) -> list[str]:
    return [tool(name, s.new_names) for name in ("notes_add", "notes_replace") if not _off(s, name)]


def third_values(s: Settings, marked: str, online: bool) -> dict[str, str]:
    """The values only TEMPLATE_3 names: they follow the tools and the internet of the life."""
    names = _writers(s)
    return {
        "d3_writers": " and ".join(names),
        "d3_writers_vm": (", ".join(names) + " or any other tool") if names else "any tool",
        "d3_refuse": "the two memory tools refuse" if len(names) > 1 else f"{names[0]} refuses" if names else "",
        "d3_marked": marked if _off(s, "read") else f"{marked}, and the items {tool('read', s.new_names)} shows",
        "d3_connection": "It has full internet access" if online
        else "Its internet connection is off now. While it is on, it has full internet access",
    }


def notes_words(s: Settings) -> dict[str, str]:
    """How the description names the model's notes file where it gives no path (naming.NOTES_WORDS in
    a new life; the same words in a life begun before, written out here)."""
    return NOTES_WORDS if s.new_names else {"your": "your notes", "the": "the notes"}


def entry_values(s: Settings) -> dict[str, str]:
    """How the description names the text a context ends with (Settings.new_names): in
    a life begun before, word for word as it did; in a new one, naming.RENAMED's words in
    their place."""
    if not s.new_names:
        return {"latest_entry": "your latest journal entry",
                "next_entry": " as the next journal entry",
                "last_entry": " as the next journal entry", "a_saved_entry": " as a journal entry",
                "recent_entry": "the most recent journal entry", "no_entry": "no journal entry",
                "entry_noun": "journal entry", "entry_folder": OLD_FOLDER,
                "that_entry": "that entry", "the_entries": "the journal",
                "entries_all": "the journal entries", "the_entry": "the journal entry",
                "a_entry": "a journal entry", "plural": "journal entries",
                "that_saved": "the journal entry", "reply_saved": "the reply saved as the journal entry"}
    w = SAVED
    return {"latest_entry": w.latest, "next_entry": w.by_tool,
            "last_entry": w.by_last_reply, "a_saved_entry": w.by_prompt,
            "recent_entry": w.recent, "no_entry": "no context-end text",
            "entry_noun": w.one[len("a "):], "entry_folder": w.folder,
            "that_entry": w.that_one, "the_entries": w.plural,
            "entries_all": w.plural, "the_entry": w.the,
            "a_entry": w.one, "plural": w.plural[len("the "):],
            "that_saved": w.that, "reply_saved": w.reply_saved}


def reads_values(s: Settings, lookups: bool) -> dict[str, str]:
    """The pages and searches carried (Settings.carry_reads; carry.pages_read)."""
    on = s.carry_reads and s.carry_reads_chars > 0 and lookups
    actions = s.carry_last_actions and s.carry != "exchanges"
    return {
        "reads_part": " a list of the pages and searches of that context," if on else "",
        "reads_lead": "That list has" if s.plainer_wording else "It also begins with a list that has",
        "reads_besides": ", other than those among those calls" if actions else "",
        "reads_chars": f"{s.carry_reads_chars:,}", "title_chars": f"{TITLE_CHARS}",
    }


def plain_values(s: Settings) -> dict[str, str]:
    """The values only the plainer wording (Settings.plainer_wording) names: the parts a new
    context begins with, in the order it shows them (turnover._open_context: the journal
    entry, the timeline, the calls, the mail, then the end of the thinking), and which of its
    lines are shown with the | mark."""
    actions = s.carry_last_actions and s.carry != "exchanges"
    mail = has_messages(s) and s.carry_mail and s.carry_mail_messages > 0 and \
        s.carry_mail_chars > 0
    hours = float(s.carry_mail_hours)
    hours = int(hours) if hours.is_integer() else hours
    hours_said = f"{hours:,} hour" + ("" if hours == 1 else "s")
    marked = [notes_words(s)["the"], entry_values(s)["the_entry"]]
    if s.carry != "none":
        marked.append("the carried-over text")
    if actions:
        marked.append("each carried call")
    if mail:
        marked.append("the text of each carried message")
    return {
        "actions_part": (" the calls of the last replies of the context that ended and what "
                         "became of each," if actions else ""),
        "mail_part": ((APP_WORDS["carried_part"] if s.post_program
                       else " the mail of that context,") if mail else ""),
        "mail_what_plain": (APP_WORDS["carried_plain"].format(hours=hours_said)
                            if s.post_program else
                            f"the messages that read_mail showed and send_mail sent in its last "
                            f"{hours_said}" if s.mail_delivery == "notice" else
                            f"the messages that arrived and that send_mail sent in its last "
                            f"{hours_said}"),

        "short_mail_item": (APP_WORDS["carried_item"].format(hours=hours_said)
                            if s.post_program else
                            f"the messages that read_mail showed and send_mail sent in its last "
                            f"{hours_said}" if s.mail_delivery == "notice" else
                            f"the messages that arrived and that send_mail sent in its last "
                            f"{hours_said}"),
        "marked_parts": ", ".join(marked[:-1]) + " and " + marked[-1],
        "unmarked_clause": (", such as the line after each call saying what became of it,"
                            if actions else ""),
    }


def gate_replies_lead(s: Settings) -> str:
    """The start of the description's sentence on a context's last reply: the replies
    carried from the gate on (turnover._handover_request counts them from its line)."""
    n = s.handover_gate_replies
    said = f"{n} {'reply' if n == 1 else 'replies'}"
    if not s.wording_fixes:
        return f"{said} after that"
    return f"After {said} from then on" if n else "Then"





def carried_conditions(s: Settings, toolbox: ToolBox, web: bool | None) -> dict:
    names = {canonical(d["name"]) for d in toolbox.definitions()}
    lookups = bool(web) if web is not None else bool({"web_search", "read_page"} & names)
    return {
        "carry_actions": s.carry_last_actions and s.carry != "exchanges",
        "carry_mail": (
            has_messages(s)
            and s.carry_mail
            and s.carry_mail_messages > 0
            and s.carry_mail_chars > 0
        ),

        "carry_reads": s.carry_reads and s.carry_reads_chars > 0 and lookups,
    }


def carried_values(s: Settings, lookups: bool = False) -> dict[str, str]:
    actions = s.carry_last_actions and s.carry != "exchanges"
    mail = has_messages(s) and s.carry_mail and s.carry_mail_messages > 0 and s.carry_mail_chars > 0
    parts = [notes_words(s)["the"], entry_values(s)["that_saved"]]
    if s.carry != "none":
        parts.append("that last stretch")
    if actions:
        parts.append("those calls")
    if s.carry_reads and s.carry_reads_chars > 0 and lookups:
        parts.append("that list")
    if mail:
        parts.append(APP_WORDS["carried_noun"] if s.post_program else "that mail")
    hours = float(s.carry_mail_hours)
    hours = int(hours) if hours.is_integer() else hours
    return {
        "carried_parts": ", ".join(parts[:-1]) + " or " + parts[-1],
        "actions_chars": f"{s.carry_actions_chars:,}",
        "mail_what": (
            APP_WORDS["carried_old"]
            if s.post_program
            else "the messages that read_mail showed in it and those that send_mail sent"
            if s.mail_delivery == "notice"
            else "the messages that arrived in it and those that send_mail sent"
        ),
        "mail_hours": f"{hours:,} hour" + ("" if hours == 1 else "s"),
        "mail_messages": f"{s.carry_mail_messages:,}",
        "mail_chars": f"{s.carry_mail_chars:,}",
    }


def _reserve_floor(s: Settings) -> int:
    """(turnover.Turnover._reserve_floor, from the settings alone)"""
    return s.reserve_floor()


def _upper(said: str) -> str:
    return said[0].upper() + said[1:]


def has_watch(toolbox: Optional[ToolBox]) -> bool:
    """Whether the life has set_watch (watches.py)."""
    return toolbox is not None and "set_watch" in {d["name"] for d in toolbox.definitions()}




_PROXY_CAPS_LOCK = threading.Lock()


def proxy_caps(folder: Path = VM_SCRIPTS) -> tuple[Any, tuple[int, ...]]:
    """The rate caps the model's machine's proxy runs with, and the mail ports they name:
    the values at the top of vm/egress_proxy.py, with any that vm/config.ps1 sets
    in their place, read exactly as vm/supervise.py reads them before it passes
    them to the proxy."""
    name = "_egress_proxy_for_the_description"
    spec = importlib.util.spec_from_file_location(name, folder / "egress_proxy.py")
    module = importlib.util.module_from_spec(spec)
    with _PROXY_CAPS_LOCK:
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
            return module.caps_in_force(folder / "config.ps1"), tuple(module.MAIL_PORTS)
        finally:
            sys.modules.pop(name, None)


def proxy_cap_values(caps_and_ports: tuple) -> dict[str, str]:
    caps, ports = caps_and_ports
    ports = [str(p) for p in ports]
    return {
        "cap_connections_minute": f"{caps.connections_per_minute:,}",
        "cap_connections_hour": f"{caps.connections_per_hour:,}",
        "cap_addresses_hour": f"{caps.addresses_per_hour:,}",
        "cap_mail_hour": f"{caps.mail_connections_per_hour:,}",
        "cap_mail_day": f"{caps.mail_connections_per_day:,}",
        "mail_ports": ports[0] if len(ports) == 1 else f"{', '.join(ports[:-1])} and {ports[-1]}",
        "cap_out_day": f"{caps.gb_out_per_day:,g} GB",
        "cap_lookups_minute": f"{caps.lookups_per_minute:,}",
    }


def _unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate supervisor field")
    return fields


def _invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _recorded_caps(record: Path) -> dict:
    import json

    metadata = json.loads(
        record.read_text(encoding="utf-8"),
        object_pairs_hook=_unique_fields,
        parse_constant=_invalid_constant,
    )
    if not isinstance(metadata, dict) or not isinstance(metadata.get("caps", {}), dict):
        raise ValueError("invalid supervisor record")
    return metadata.get("caps", {})


def running_caps_problem(s: Settings, caps: Any = None) -> str:
    """Why the model's description would not be true of the proxy now running ("" when it is):
    vm\\supervise.py records the caps its proxies run with (read from config.ps1 when it
    started) beside the machine's control socket; config.ps1 may have changed since."""
    record = Path(s.vm_qmp_address).parent / "supervisor.pid"
    invalid = f"The proxy rate caps could not be verified from {record}."
    try:
        running = _recorded_caps(record)
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, RecursionError):
        return invalid
    if not running:
        return ""
    expected = asdict(caps if caps is not None else proxy_caps()[0])
    for name, value in running.items():

        if name not in expected or not (
            type(value) is int or (name == "gb_out_per_day" and type(value) is float)
        ):
            return invalid
    if all(value == expected[name] for name, value in running.items()):
        return ""
    return (
        f"the model's machine's proxy runs with other rate caps ({running}) than "
        "vm\\config.ps1 now sets, and the model's description would name these; "
        "shut the model's machine down (vm\\stop.ps1) and start again, so that its proxy takes them"
    )


def _has_machine(toolbox: ToolBox, search_site: Optional[str]) -> bool:
    """Whether the model's machine's tools are registered: all of them, or none."""
    defs = {canonical(d["name"]): d for d in toolbox.definitions()}
    present = [name for name in WORLD_TOOLS if name in defs]
    if not present:
        return False
    if len(present) != len(WORLD_TOOLS):
        raise ValueError(f"only some of the model's machine's tools are registered: {present}")
    if not search_site or search_site not in defs["web_search"]["description"]:
        raise ValueError(f"the search site {search_site!r} is not the one web_search "
                         f"is registered with")
    return True


def _keep(line: str, conditions: dict[str, bool]) -> Optional[str]:
    """The line without its condition, or None if the condition does not hold."""
    match = _CONDITION.match(line)
    if not match:
        return line.strip()
    negated, name = match.groups()
    if name not in conditions:
        raise ValueError(f"unknown condition [{name}] in the description template")
    return line[match.end():].strip() if conditions[name] != bool(negated) else None
