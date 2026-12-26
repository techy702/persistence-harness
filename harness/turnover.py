"""Contexts begin and end: the opening of a new context (description, notes,
journal entry, the end of the model's thinking), the turnover prompt, and the journal
entry that ends a context. Part of `loop.Harness`, whose state it uses."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import replace
from typing import Optional

from . import archive as A
from . import carry, context_takeup
from . import wake
from .config import CONTEXT_SETTINGS, LONGEST_PAUSE, MAKER_TEMPLATE, TAKEN_UP
from .guard import reset_note
from .life_folder import longest_pause_now
from .model import TEXT
from .naming import (
    NOT_CARRIED,
    NOT_CARRIED_LINES,
    SAVED,
    SAVED_LINES,
    SHORT_LINES,
    UNSAID_LINES,
    line_of,
    past,
    saved,
    second,
    shorter,
    tool,
    unsaid,
)
from .journal import BY_LAST_REPLY, JournalCopy
from .notes import UNREADABLE_NOTES
from .toolcheck import as_openai
from .text import clip, clip_start
from .tools import END, END_CONTEXT, READ_MARK, ToolResult, marked
from .stops import HarnessStopped
from .world.files import FilesUnreadable

NOT_RUN_CONTEXT_ENDED = "[not run: the context had ended]"
NOT_RUN_ENDING = "[not run: this context is ending]"
SLEEP_AFTER_ENTRY = "[the pause starts once this context has ended]"
RECAP_CUT_AT_LIMIT = "the reply reached the room left in the context and was cut off there"


ENTRY_CUT = "entry_cut:"
RECAP_WITH_ACTIONS = "the reply had actions in it"
RECAP_NO_TEXT = "the reply had no text"
ENDED_WHILE_ENDING = "terminate_execution_permanently was called while the context was ending"

ENDING_CALLS = ("pause", "set_alarm")


REJECTED = "the context could not be run any further"
REJECTED_NOTE = "[your last context was ended because it could not be run any further]"





GATE_CALLS = ("notes_add", "notes_replace", "send_mail", "read_mail", "pause", "set_alarm",
              "set_watch", END_CONTEXT)
TOOLS_AS_SENT = "tools_as_sent"
HANDOVER = "handover"
FIRST, SECOND, GATE = 1, 2, 3
_ACCOUNT = (
    "You now have the opportunity to leave an account of this "
    "context for yourself, including significant experiences, discoveries, unfinished activities, "
    "and anything else you consider worth remembering. What you write will be available to you "
    "when your next context begins."
)
ROLLOVER_NOTICE = (
    "This context is nearing its end. " + _ACCOUNT + " You can use end_context when you are ready."
)
ROLLOVER_LAST = (
    "[This context ends with your next reply. No tools are available for it. "
    "Its text is saved for your next context. A reply without text saves nothing.]"
)


LINE_ROOM_TOKENS = 1_000

GATE_CROSSING = ("At least the first {calls} calls of a reply that began before it held {gate} are "
                 "still carried out, unless that reply is stopped or cut off (at the latest at {cut}).")


CROSSING_CALLS = 16

NOT_RUN_CROSSING = ("[not run: this call came after the first {calls} of the reply that took this "
                    "context to {gate} tokens]")
NOT_RUN_CROSSING_MORE = "[not run]"
BLOCK_TOKENS = 12
LAST_LINE = ("[this context ends with the reply to this line: no tools are offered for it, and "
             "its text is saved as the next journal entry.]")


LAST_LINE_SHOWN = ("[this context ends with the reply to this line: no tools are offered for it, "
                   "and its text is saved as the next journal entry, which is shown when the "
                   "next context begins; a reply with no text saves none.]")
ENDED_BY_TOOL = "[this context ended here; the text was saved as the next journal entry]"

LAST_LINE_RENAMED = SAVED_LINES["last_line"]
LAST_LINE_SHOWN_RENAMED = SAVED_LINES["last_line_shown"]
ENDED_BY_TOOL_RENAMED = SAVED_LINES["ended_by_tool"]


TURNOVER_PROMPT_RENAMED = SAVED_LINES["turnover_prompt"]
END_CONTEXT_EARLY = (f"{END_CONTEXT} was not run: this context holds about {{tokens}} tokens; it "
                     f"can be ended from about {{first}} tokens.")

END_CONTEXT_EARLY_EXACT = (f"{END_CONTEXT} was not run: this context holds {{tokens}} tokens; it "
                           f"can be ended once it holds {{first}}.")
END_CONTEXT_LONG = (f"{END_CONTEXT} was not run: its text has {{chars:,}} characters, and it "
                    f"takes at most {{cap:,}}.")
CUT_FOR_RESERVE = ("[shows the first {shown:,} of {total:,} characters: the rest would take the "
                   "room kept for this context's last reply; item {item} has the rest]")

CUT_FOR_RESERVE_AT = ("[shows the first {shown:,} of {total:,} characters: the rest would take the "
                      "room kept for this context's last reply; item {item} has the rest, from "
                      "offset {shown}]")

NOT_RUN_ENDING_CALLS = "[not run: this context is ending; only {calls} are carried out]"
NONE_FOR_RESERVE = ("[shows none of its {total:,} characters: they would take the room kept for "
                    "this context's last reply; item {item} has all of it]")

NEXT_IS_LAST = "the next reply is the last of this context, and no tools are offered for it"
CONTEXT_LINE = wake.CONTEXT_LINE


CUT_FOR_ROOM = ("[shows the first {shown:,} of {total:,} characters: the rest does not fit in the "
                "room for this reply's results; item {item} has the rest, from offset {shown}]")
NONE_FOR_ROOM = ("[shows none of its {total:,} characters: they do not fit in the room for this "
                 "reply's results; item {item} has all of it]")
CUT_FOR_RESULT = (
    "[shows the first {shown:,} of {total:,} characters within this result's "
    "space limit; item {item} has the rest, from offset {shown}]"
)
NONE_FOR_RESULT = (
    "[shows none of its {total:,} characters within this result's space limit; "
    "item {item} has all of it]"
)
PICTURE_FOR_ROOM = ("[a picture is not shown here: it does not fit in the room for this reply's "
                    "results]")
PICTURE_FOR_RESERVE = ("[a picture is not shown here: it would take the room kept for this "
                       "context's last reply]")


def _about(tokens: int) -> str:
    """A size as the lines say it: to the nearest hundred (a half rounded up)."""
    return f"{(int(tokens) + 50) // 100 * 100:,}"


def calls_said(names: list[str], with_end: bool = False) -> str:
    """The calls carried out from the gate on, as the lines and the description say them:
    those of GATE_CALLS the life has (read_mail only with mail_delivery "notice"), and with
    `with_end` (Settings.review_fixes) the model's end tool too, which is never refused there."""

    calls = [c if c in names else tool(c, True)
             for c in GATE_CALLS + ((END,) if with_end else ())
             if c in names or tool(c, True) in names]
    return ", ".join(calls[:-1]) + " and " + calls[-1]


def calls_not_carried(names: list[str], renamed: bool) -> list[str]:
    """The calls NOT carried out from the gate on, in the order of the tool list (`names`, as
    the life names them): every tool of the life but GATE_CALLS (naming.tool) and the model's end tool,
    which is never refused there (actions.py)."""
    carried = {tool(c, renamed) for c in GATE_CALLS} | {END}
    return [n for n in names if n not in carried]


def not_carried_said(calls: list[str]) -> str:
    """naming.NOT_CARRIED for `calls` (calls_not_carried; at least one)."""
    listed = calls[0] if len(calls) == 1 else ", ".join(calls[:-1]) + " and " + calls[-1]
    return NOT_CARRIED.format(calls=listed, verb="is" if len(calls) == 1 else "are")


def _replies(n: int) -> str:
    return f"{n} {'reply' if n == 1 else 'replies'}"


def _more(n: int) -> str:
    return f"{n} more {'reply' if n == 1 else 'replies'}"


class Room:
    """What is left of a context for the results of one reply before the room kept for its
    last reply (Settings.handover "staged"), in tokens, used up as results are fitted in.
    `own`: the room of one result of the reply that takes the context to the gate
    (_result_rooms), which the lines about what does not fit then say; `left` is then its
    text's, and `pictures` are those of its pictures (by their place) that fit beside it."""

    def __init__(self, left: int, own: bool = False):
        self.left = left
        self.own = own
        self.pictures: set[int] = set()


class Turnover:
    """Part of `loop.Harness`: how a context begins and ends."""

    def _apply_next_context(self) -> dict:
        """The settings of config.TAKEN_UP taken up for the context about to open
        (`next_context`, life_folder.settings_in_force: from_next_context, else the base
        value): each that differs from the value in force is set in every Settings object in
        play (the harness's, the tool list's, those the tools hold: ToolBox.held_settings), and
        the texts of the tools made from it are made again (ToolBox.remake). Called first in
        `_open_context`, on the loop's own thread: the context before has ended (its last
        reply's calls answered), no call of the model's is under way, and the first request of the new
        context comes after the opening, so no request and no call of the model's ever has the one
        without the other. Returns the settings switched, with the values they had."""
        wanted = getattr(self, "next_context", None) or {}
        if LONGEST_PAUSE in wanted and (now := longest_pause_now(self.s)):
            wanted = {**wanted, LONGEST_PAUSE: now}
        switched = {k: getattr(self.s, k) for k, v in wanted.items()
                    if k in TAKEN_UP and getattr(self.s, k) != v}
        if not switched:
            return {}
        held: list = []
        for obj in [self.s, self.toolbox.s] + list(getattr(self.toolbox, "held_settings", [])):
            if all(obj is not h for h in held):
                held.append(obj)
        for key in switched:
            for obj in held:
                setattr(obj, key, wanted[key])
        self.toolbox.remake(list(switched))
        if LONGEST_PAUSE in switched and (redescribe := getattr(self, "redescribe", None)):
            self.description = redescribe()
        return switched

    def _context_settings(self, ctx: int, switched: dict) -> dict:
        """The values of config.TAKEN_UP context `ctx` opens with, recorded in the store
        (life_folder.settings_in_force reads them for as long as it is open), with a host-log
        line when they differ from the context before (or from those switched just now).
        Call inside the opening's transaction."""
        values = {k: getattr(self.s, k) for k in TAKEN_UP}
        self.store.set(f"{CONTEXT_SETTINGS}{ctx}", values)
        before = self.store.get(f"{CONTEXT_SETTINGS}{ctx - 1}")
        before = {**switched, **(before if isinstance(before, dict) else {})}
        moved = [k for k in values if k in before and before[k] != values[k]]
        if moved:
            self._log(f"context {ctx} opens with " + ", ".join(
                f"{k} {json.dumps(values[k])}" for k in moved)
                + f" ({'from_next_context' if self.s.from_next_context else 'life.toml'}); "
                + f"context {ctx - 1} had " + ", ".join(
                    f"{k} {json.dumps(before[k])}" for k in moved))
        return values

    def _opening_notes(self, first):
        pool = getattr(self, "background", None)
        if pool is None:
            return self.notes.for_wake(first_context=first), ""
        if not pool.notes_lock.acquire(blocking=False):
            return None, line_of(
                self.s, "notes_edited", "An edit of {path} was in progress when this context began."
            ).format(path=self.notes.path)
        try:
            return self.notes.for_wake(first_context=first), ""
        finally:
            pool.notes_lock.release()

    def _opening_system(self, notes, missing):



        redescribe = getattr(self, "redescribe", None)
        first = self.s.post_program and self.s.post_setup == "first_message"
        if redescribe and (first or unsaid(self.s)):
            self.description = redescribe()
        return wake.system_blocks(
            self.description,
            notes.text if notes else "",
            shown_path=self.notes.path,
            cap=self.s.notes_cap_chars,
            truncated=bool(notes and notes.truncated),
            total_chars=notes.total_chars if notes else None,
            tokens=notes.tokens if notes and not self._quiet_rollover() else None,
            max_tokens=self.s.notes_max_tokens,
            unreadable=missing,
            exact=shorter(self.s),
        )

    def _opening_history(self, prev, parts):
        if prev["recap"] and prev["recap"].startswith("none"):
            parts.append(
                saved(self.s).none_for.format(n=prev["no"], why=prev["recap"][4:])
                if self.s.new_names
                else f"[no journal entry was saved for context {prev['no']}{prev['recap'][4:]}]"
            )
        if self.s.timeline_enabled and self.s.timeline_entries > 0:
            earlier = self.journal.entries()[:-1][-self.s.timeline_entries :]
            if earlier:
                parts.append(
                    wake.timeline(
                        earlier,
                        self.s.shown_timezone,
                        self.s.timeline_chars,
                        self.s.review_fixes,
                        saved(self.s),
                        getattr(self.s, "quoted_in_lines", False),
                    )
                )
        if prev["ending"] == "guard_reset":
            parts.append(self._reset_note(prev["no"]))
        if prev["ending"] == "rejected":
            parts.append(line_of(self.s, "rejected", REJECTED_NOTE))

    def _opening_parts(self, entry, prev):
        cut_off = bool(entry and self.store.get(f"{ENTRY_CUT}{entry.context_no}"))
        staged = self.s.handover == "staged"
        pool = carry.pooled(self.s)
        calls = carry.LastActions(self.db, self.s, prev) if prev is not None else None
        if pool:


            shown_entry, carried_pooled = self._pooled_opening(entry, prev, cut_off, calls)
            parts = [shown_entry]
        elif entry is not None and staged and self.s.review_fixes:

            def block(n: int) -> str:
                return wake.opening(
                    entry,
                    self.s.shown_timezone,
                    cap=n,
                    cut_off=cut_off,
                    renamed=saved(self.s),
                    at_offset=shorter(self.s),
                )

            shown_entry, _ = self._fitted(
                lambda n: (block(n), []), *self._entry_room(entry, block)
            )
            parts = [shown_entry or block(0)]
        else:
            parts = [
                wake.opening(
                    entry,
                    self.s.shown_timezone,
                    cap=self.s.handover_entry_chars if staged else None,
                    cut_off=cut_off,
                    renamed=saved(self.s),
                    at_offset=shorter(self.s),
                )
            ]
        carried, shown = None, [entry.item_id] if entry and entry.item_id else []
        if prev is not None:
            self._opening_history(prev, parts)



            if pool:
                carried, carried_ids = carried_pooled
            else:
                carried, carried_ids = self._carried(
                    prev, self._entry_whole(entry, prev, parts[0]), calls
                )
            if carried:
                parts.append(carried)
                shown += carried_ids
            if reports := calls.other_reports(shown):
                parts.append(reports)
        return parts, shown, carried

    def _system_now(self, first: bool) -> tuple[list[dict], int | None]:
        """(the system text that a context beginning now has, the version of the notes in it)."""
        try:
            notes, missing = self._opening_notes(first)
        except FilesUnreadable as e:


            notes, missing = None, UNREADABLE_NOTES.format(path=self.notes.path)
            self._notes_unreadable(e)

        version_id = notes.version_id if notes is not None else None
        return self._opening_system(notes, missing), version_id

    def _begins_anew(self, ctx: int, system: list[dict], version_id: int | None) -> None:
        """A context in which nobody has replied yet goes over to another model (model_takeup)."""
        with self.store.tx():
            self.db.execute(
                "UPDATE contexts SET notes_version=?, system_json=? WHERE no=?",
                (version_id, json.dumps(system), ctx),
            )
            self.store.set(TOOLS_AS_SENT, None)
            self._record_template_turn(ctx)
            self._record_description(ctx, self.description)

    def _open_context(self) -> int:
        context_takeup.end(self)

        switched = self._apply_next_context()
        first = self.db.execute("SELECT 1 FROM contexts LIMIT 1").fetchone() is None
        system, version_id = self._system_now(first)
        entry = self.journal.latest()
        prev = self.db.execute(
            "SELECT * FROM contexts WHERE ended_ts IS NOT NULL ORDER BY no DESC LIMIT 1"
        ).fetchone()
        parts, _, _ = self._opening_parts(entry, prev)
        with self.store.tx():
            row = self.db.execute("SELECT COALESCE(MAX(no), 0) AS m FROM contexts").fetchone()
            ctx = int(row["m"]) + 1
            self.db.execute(
                "INSERT INTO contexts(no, started_ts, notes_version, system_json) VALUES(?,?,?,?)",
                (ctx, self.clock(), version_id, json.dumps(system)),
            )


            self._record_template_turn(ctx)


            self._record_description(ctx, self.description)
            opening = "\n\n".join(filter(None, parts))


            settings = self._context_settings(ctx, switched)
            self.archive.append(
                A.WAKE,
                A.HARNESS,
                opening,
                context_no=ctx,
                searchable=False,
                meta={"opening": True, "settings": settings},
            )
            if self.s.post_program:

                self.store.set(
                    "post_described", [ctx, "app" if self.toolbox.s.post_program else "none"]
                )
            text = "\n\n".join(filter(None, (opening, self._wake_text(ctx, trigger="start"))))
            self._append_message(
                ctx, "user", [{"type": "text", "text": text}] + self._take_wake_pictures()
            )
            self.store.set("context_no", ctx)


        self.store.checkpoint()
        return ctx

    def _close_context(self, ctx: int, last: dict, rejection_detail: str = "") -> str:
        """End a context. The reply to the turnover prompt is the journal entry;
        if it is unusable the model is asked once more, and after that the context ends
        with no new entry (the next one then starts from the last good entry)."""
        text = "\n\n".join(b["text"] for b in last["content"]
                           if b.get("type") == TEXT and b.get("text")).strip()
        uses = [b for b in last["content"] if b.get("type") == "tool_use"]
        staged = self.s.handover == "staged"
        bad = self.store.get("recap_bad")


        cut_entry = bool(staged and self.s.review_fixes and text and self.store.get("cut_off"))
        if bad and bad["ctx"] == ctx:
            why = bad["why"]
        elif self.store.get("cut_off") and not cut_entry:
            why = RECAP_CUT_AT_LIMIT
        elif not staged and any(b["name"] not in ENDING_CALLS for b in uses):
            why = RECAP_WITH_ACTIONS
        else:


            why = "" if text else RECAP_NO_TEXT
        guard_reset = self.store.get("guard_reset") == ctx
        rejected = self.store.get("rejected") == ctx
        tries = int(self.store.get("recap_tries", 0))

        retries = 0 if staged else self.s.recap_retries
        if why and not guard_reset and tries < retries:
            with self.store.tx():
                self._system_item(SAVED_LINES["record_retry"].format(why=why) if self.s.new_names
                                  else f"journal entry not usable ({why}); asked again")
                blocks = []
                for b in uses:
                    res = ToolResult(NOT_RUN_ENDING)
                    self._finish_run(ctx, b, res)
                    blocks.append({"type": "tool_result", "tool_use_id": b["id"],
                                   "content": self._archive_result(ctx, b, res)})
                blocks += self._shown(ctx, [self._nothing_saved_line(why),
                                            self._turnover_prompt()])
                self._append_message(ctx, "user", blocks)
                self.store.set("recap_tries", tries + 1)
                self.store.set("recap_bad", None)
                self.store.set("cut_off", False)
                self.store.set("stopped_reply", None)
            return "recap_retry"

        with self._closing_entry(ctx, text, why, staged, uses) as copy:
            span = self.db.execute(
                "SELECT MIN(id) AS a, MAX(id) AS b FROM items WHERE context_no=?", (ctx,)).fetchone()
            if why or staged:
                for b in uses:
                    self._finish_run(ctx, b, ToolResult(NOT_RUN_CONTEXT_ENDED))
            else:
                self._after_entry(ctx, uses)
            if why:
                self._system_item(SAVED_LINES["record_none"].format(n=ctx, why=why)
                                  if self.s.new_names else
                                  f"context {ctx} ended with no journal entry: {why}")
            else:
                self._save_last_reply(ctx, text, span, copy, cut_entry)
            streak = int(self.store.get("guard_reset_streak", 0)) + 1 if guard_reset else 0
            ending = "guard_reset" if guard_reset else "rejected" if rejected else "turnover"
            self.db.execute(
                "UPDATE contexts SET ended_ts=?, first_item=?, last_item=?, ending=?, recap=? "
                "WHERE no=?",
                (self.clock(), span["a"], self.archive.last_id(), ending,
                 f"none: {why}" if why else "written", ctx))
            self._clear_context_state()
            self.store.set("guard_reset_streak", streak)
            stop = self._closure_stop(streak, rejected, rejection_detail)
        if stop:
            self._finish_stop(stop)
            raise HarnessStopped(stop)
        if self.s.stop_after_context:
            self.control.request_stop()
            self.store.set("stop_after_context", True)
        return "closed"

    def _closure_stop(self, resets: int, rejected: bool, detail: str) -> str | None:
        """A resumed closure has the same thresholds, even without the server's detail."""
        if resets >= self.s.guard_resets_before_stop:
            return self._record_stop(f"{resets} contexts in a row had repeated themselves")
        if rejected:
            streak = int(self.store.get("rejected_streak", 0))
            if streak >= self.s.rejected_contexts_before_stop:
                return self._record_stop(
                    f"requests could not be sent in {streak} contexts in a row",
                    detail,
                    told=f"{streak} contexts in a row could not be run any further",
                )
        return None

    @contextmanager
    def _closing_entry(self, ctx: int, text: str, why: str, staged: bool, uses: list[dict]):


        copy = None
        if not why and (staged or not uses):
            copy = self.journal.prepare(text, ctx, BY_LAST_REPLY)
        with self.store.tx():
            yield copy

    def _save_last_reply(
        self, ctx: int, text: str, span, copy: JournalCopy | None, cut_entry: bool
    ) -> None:
        if copy is None:
            self.journal.write(
                text, context_no=ctx, first_item=span["a"], last_item=span["b"], how=BY_LAST_REPLY
            )
        else:
            self.journal.record(copy, text, span["a"], span["b"])
        if cut_entry:
            self.store.set(f"{ENTRY_CUT}{ctx}", True)
            self._system_item(
                SAVED_LINES["record_cut"].format(n=ctx)
                if self.s.new_names
                else f"the last reply of context {ctx} reached the room "
                f"left in the context and was cut off there; its text "
                f"was saved as the journal entry"
            )

    def _end_context_by_him(self, ctx: int) -> None:
        """The model called `terminate_execution_permanently` while this context was ending: it
        ends now, as ended by the model, with no journal entry (none is asked for). Call inside
        a transaction."""
        span = self.db.execute(
            "SELECT MIN(id) AS a, MAX(id) AS b FROM items WHERE context_no=?", (ctx,)).fetchone()
        self.db.execute(
            "UPDATE contexts SET ended_ts=?, first_item=?, last_item=?, ending=?, recap=? "
            "WHERE no=?", (self.clock(), span["a"], self.archive.last_id(), "ended_by_him",
                           f"none: {ENDED_WHILE_ENDING}", ctx))
        self._clear_context_state()

    def _clear_context_state(self) -> None:
        """What the store holds of the context that just ended. Call inside a transaction."""
        pending = self.store.get("pending_sleep")
        if pending and "seconds" in pending:
            now = self.clock()
            deadline = {"from": now, "until": now + pending["seconds"]}
            self.store.set("pending_sleep", deadline)
            self.db.execute(
                "UPDATE tool_runs SET extra=? WHERE tool_use_id=?",
                (json.dumps(deadline), pending["id"]),
            )
        note = self.store.get("thinking_notice")
        if note:
            notices = self.store.get("notices", [])
            if note["current"] in notices:
                notices[notices.index(note["current"])] = note["previous"]
                self.store.set("notices", notices)
            self.store.set("thinking_notice", None)
        for key in ("context_no", "turnover_asked", "turnover_due", "recap_bad",
                    "guard_reset", "cut_off", "ending_rounds", "rejected", "stopped_reply",
                    HANDOVER):
            self.store.set(key, None)
        self.store.set("recap_tries", 0)

    def _after_entry(self, ctx: int, uses: list[dict]) -> None:
        """A journal entry that came with a pause or an alarm (or both): the alarm
        is set; the first pause is planned to start once the context has ended
        (as a pause asked for while it is ending always does). Call inside a
        transaction."""
        paused = False
        for b in uses:
            if b["name"] == "set_alarm":
                self._run_one(ctx, b)
            elif b["name"] == "pause" and not paused and not self.toolbox.problem("pause", b["input"]):
                paused = True
                since, until = self._plan_sleep(ctx, b)
                self.store.set("pending_sleep", {"until": until, "from": since})
                self._finish_run(ctx, b, ToolResult(SLEEP_AFTER_ENTRY))
            else:
                self._finish_run(ctx, b, ToolResult(NOT_RUN_CONTEXT_ENDED))

    def _carried(
        self, prev, entry_shown: str | None = None, actions: carry.LastActions | None = None
    ) -> tuple[str | None, list[int]]:
        """The text and archive item IDs carried from the previous context.
        The calls, pages and mail precede the end of the model's thinking."""



        budgets = carry.start_budgets(self.s) if self.s.review_fixes else {}
        if self.s.carry == "none":
            text, ids = None, []
        elif self.s.carry == "exchanges":
            text, ids = self._fitted(lambda n: self._carried_exchanges(prev, n),
                                     self.s.carry_thinking_chars, budgets.get("thinking"))
        else:
            text, ids = self._fitted(lambda n: self._carried_thinking(prev, n),
                                     self.s.carry_thinking_chars, budgets.get("thinking"))
        blocks, extra = [], []

        actions = actions or carry.LastActions(self.db, self.s, prev)
        made = {
            "actions": self._fitted(
                lambda n: actions.build(n, entry_shown),
                self.s.carry_actions_chars,
                budgets.get("actions"),
            ),
            "mail": self._fitted(
                lambda n: carry.carried_mail(
                    self.db,
                    replace(self.s, carry_mail_chars=n),
                    prev,
                    stated=self.s.carry_mail_chars,
                ),
                self.s.carry_mail_chars,
                budgets.get("mail"),
            ),
        }



        reads_budget = None
        if budgets:
            others = sum(self._tokens_at_most(t) for t in (text, made["actions"][0],
                                                           made["mail"][0]) if t)
            reads_budget = max(0, min(budgets["reads"], carry.added_room(self.s) - others))
        made["reads"] = self._fitted(
            lambda n: carry.pages_read(self.db, replace(self.s, carry_reads_chars=n), prev,
                                       made["actions"][1], stated=self.s.carry_reads_chars),
            self.s.carry_reads_chars, reads_budget)
        for name in ("actions", "reads", "mail"):
            more, more_ids = made[name]
            if more:
                blocks.append(more)
                extra += [i for i in more_ids if i not in ids + extra]
        if text:
            blocks.append(text)
        return ("\n\n".join(blocks) if blocks else None), ids + extra

    def _entry_whole(self, entry, prev, shown: Optional[str]) -> Optional[str]:
        """The context-end text, when it is the context's own that just ended (`prev`), as
        saved, and `shown` (the opening's block of it) shows it whole (naming.shorter)."""
        return (entry.text if shorter(self.s) and entry is not None and not entry.edit_of
                and entry.context_no == prev["no"] and entry.text.strip()
                and shown is not None and marked(entry.text) in shown else None)

    def _entry_room(self, entry, block) -> tuple[int, int]:
        """The characters and tokens the text saved last may take when a context begins; `block`
        makes it from at most so many characters. With naming.unsaid the model was told that what
        comes next begins with it: whole, up to the size a last reply can have."""
        chars, budget = self.s.handover_entry_chars, carry.start_budgets(self.s)["entry"]
        if unsaid(self.s) and entry is not None:
            chars = max(chars, len(entry.text))
            most = self.s.context_tokens - self.s.last_reply_at()
            budget = max(budget, min(self._tokens_at_most(block(chars)), most))
        return chars, budget

    def _pooled_opening(
        self, entry, prev, cut_off: bool, calls: carry.LastActions | None = None
    ) -> tuple[str, tuple[str | None, list[int]]]:
        """(Settings.carry_pool) The context-end text as shown and what is carried from the
        context that ended (`prev`; None: nothing is), made within one shared allowance
        (carry.share_pool): the block of the text, and the carried blocks with the items they
        show. A part carried nothing of for want of room is named in one line that says where
        it is (carry.left_out_line)."""
        s = self.s
        budgets = carry.start_budgets(s)
        parts: list[carry.Part] = []

        def opening(n: int):
            return (wake.opening(entry, s.shown_timezone, cap=n, cut_off=cut_off,
                                 renamed=saved(s), at_offset=True), [])
        chars, budget = self._entry_room(entry, lambda n: opening(n)[0])
        ceilings = carry.pool_ceilings(s)
        ceilings["all"] += budget - budgets["entry"]
        budgets["entry"] = budget
        parts.append(carry.Part("entry", opening, chars, budgets["entry"], most_chars=chars))
        by: dict = {}
        if prev is not None:
            def entry_whole() -> Optional[str]:
                p = by.get("entry")
                return self._entry_whole(entry, prev, p.text if p is not None else None)

            if s.carry == "thinking":
                parts.append(carry.Part("thinking", lambda n: self._carried_thinking(prev, n),
                                        s.carry_thinking_chars, budgets["thinking"]))

            calls = calls or carry.LastActions(self.db, s, prev)

            def actions(n: int):
                return calls.build(n, entry_whole())

            def reads(n: int):
                p = by.get("actions")
                shown = p.items if p is not None else ()
                return carry.pages_read(self.db, replace(s, carry_reads_chars=n), prev, shown,
                                        stated=s.carry_reads_chars)



            parts += [carry.Part("actions", actions, s.carry_actions_chars, budgets["actions"]),
                      carry.Part("mail", lambda n: carry.carried_mail(
                          self.db, replace(s, carry_mail_chars=n), prev,
                          stated=s.carry_mail_chars, lifted=carry.mail_count_lifted(s, n)),
                          s.carry_mail_chars, budgets["mail"]),
                      carry.Part("reads", reads, s.carry_reads_chars, budgets["reads"])]
        by.update({p.name: p for p in parts})
        carry.share_pool(parts, self._tokens_at_most, ceilings)
        shown_entry = by["entry"].text or opening(0)[0]
        if prev is None:
            return shown_entry, (None, [])
        blocks, ids = [], []
        dropped = [n for n in ("actions", "reads", "mail", "thinking")
                   if n in by and by[n].exists and by[n].text is None]
        if dropped:
            line = carry.left_out_line(
                prev["no"], dropped, prev["first_item"], prev["last_item"],
                app=bool(s.post_program),
                fallback=bool(prev["recap"]) and prev["recap"].startswith("none"))
            if unsaid(s):
                line = line.replace(f"Context {prev['no']}", "Before this", 1)
                line = line.replace("The complete context is in", "All of it is in")
            blocks.append(line)

        for n in ("actions", "reads", "mail", "thinking"):
            p = by.get(n)
            if p is not None and p.text:
                blocks.append(p.text)
                ids += [i for i in p.items if i not in ids]
        return shown_entry, (("\n\n".join(blocks) if blocks else None), ids)

    def _fitted(self, build, chars: int, budget: Optional[int]):
        """build(chars) -> (block, items), cut to at most `budget` tokens (no budget: as
        built): the block is made again from fewer characters until it holds no more than
        that, as the model's server counts it, or, when it cannot count now, as
        carry.tokens_estimate reckons it. Nothing when even a little does not fit."""
        text, ids = build(chars)
        if budget is None or not text:
            return text, ids
        for _ in range(12):
            n = self._tokens_at_most(text)
            if n <= budget:
                return text, ids
            chars = min(chars - 1, int(chars * budget / n * 0.95))
            if chars <= 0:
                break
            text, ids = build(chars)
            if not text:
                break
        return None, []

    def _tokens_at_most(self, text: str) -> int:
        count = getattr(self.model, "count_text", None)
        n = count(text) if count else None
        return int(n) if n is not None else carry.tokens_estimate(text)

    def _carried_exchanges(self, prev, limit: Optional[int] = None
                           ) -> tuple[Optional[str], list[int]]:
        """The end of the context that just ended as it stood after its opening, the model's
        thinking left out, and the reply saved as its journal entry left out (the
        entry itself is shown): the model's replies, the model's calls, their results and the
        harness's lines, word for word and in order, in whole items, up to
        carry_thinking_chars of their text. When the last of them alone is longer
        than that, its end is carried, with a line saying it is cut and which item
        has all of it. After a guard reset, only what came before the reply where
        the repeating was first stopped."""
        limit = self.s.carry_thinking_chars if limit is None else limit
        if limit <= 0:
            return None, []
        no = prev["no"]
        rows = self.db.execute("SELECT seq, role, content FROM messages WHERE context_no=? "
                               "ORDER BY seq", (no,)).fetchall()[1:]
        if prev["recap"] == "written" and rows and rows[-1]["role"] == "assistant":
            rows = rows[:-1]
        reset = prev["ending"] == "guard_reset"
        began = self.store.get(f"repeat_began:{no}") if reset else None
        items: list[tuple[str, str, Optional[str]]] = []


        view = self.store.get(f"compact_view:{no}")
        selected = self.archive.get(view).meta if view else {}
        omitted = set(selected.get("omitted", []))
        for row in rows:
            if began is not None and row["seq"] >= began:
                break
            blocks = (
                selected["content"]
                if row["seq"] == selected.get("seq")
                else json.loads(row["content"])
            )
            if row["role"] == "assistant":
                omitted.update(
                    b["id"] for b in blocks if b.get("type") == "tool_use" and b["name"] == END
                )
            items += _exchange_items(
                row["role"], [b for b in blocks if b.get("tool_use_id", b.get("id")) not in omitted]
            )
        total = sum(len(text) for _, text, _ in items)
        kept: list[tuple[str, str]] = []
        used = 0
        for label, text, _ in reversed(items):
            if used + len(text) > limit:
                break
            kept.insert(0, (label, text))
            used += len(text)
        cut = ""
        if not kept and items:

            label, text, call = items[-1]
            tail, _ = clip_start(text, limit)
            item = self._item_holding(no, label, text, call)
            where = f"item {item} has all of it" if item else "the archive has all of it"
            cut = (f"[only the last {len(tail):,} of its {len(text):,} characters are carried; "
                   f"{where}]")
            kept, used = [(label, tail)], len(tail)
        if not kept or not used:
            return None, []
        shown = (f"all {total:,} characters, in order" if used == total else
                 f"the last {used:,} of {total:,} characters, in order" if cut else
                 f"the last {used:,} of {total:,} characters, in whole items and in order")
        before = " and before it began to repeat" if reset else ""
        reply = SAVED.reply_saved if self.s.new_names else "reply saved as its journal entry"
        if self.s.new_names:
            reply = reply[len("the "):]
        if omitted:
            before += ", with some calls and their results left out"
        head = (f"[context {no} as it stood after its opening{before}, with its thinking and the "
                f"{reply} left out: {shown}; each line is shown with {READ_MARK.strip()} in "
                f"front]")
        body = "\n".join(f"[{label}]\n" + (f"{cut}\n" if cut else "") + marked(text)
                         for label, text in kept)
        hidden = set(selected.get("compact_results", {}).values())
        ids = self._items_carried(no, kept, omitted)
        return f"{head}\n{body}\n{wake.CARRIED_END}", [i for i in ids if i not in hidden]

    def _item_holding(self, no: int, label: str, text: str, call: Optional[str]) -> Optional[int]:
        """The archive item of context `no` that holds the whole of one carried
        exchange: the model's reply or call (by its text), a call's result (by the call's id),
        or a line of the harness kept whole as one item; None if no single item does."""
        rows = self.db.execute("SELECT id, kind, text, meta FROM items WHERE context_no=? "
                               "ORDER BY id", (no,)).fetchall()
        for r in rows:
            meta = json.loads(r["meta"]) if r["meta"] else {}
            if call is not None:
                if r["kind"] == A.OBSERVATION and meta.get("tool_use_id") == call:
                    return r["id"]
            elif r["text"] and text in r["text"] and not meta.get("thinking") and (
                    (label == WROTE and r["kind"] == A.THOUGHT)
                    or (label == DID and r["kind"] == A.ACTION)
                    or (label == SHOWN and r["kind"] in (A.WAKE, A.MAIL_IN))):
                return r["id"]
        return None

    def _items_carried(self, no: int, kept: list[tuple[str, str]], omitted: set) -> list[int]:
        """The archive items of context `no` that the carried exchanges show: the model's
        replies (by their text), the model's calls and their results (by the call's id, in
        the call's line), and messages that arrived (by their text)."""
        texts = {text for _, text in kept}
        shown = "\n".join(texts)
        ids, calls = [], set()
        rows = self.db.execute("SELECT id, kind, text, meta FROM items WHERE context_no=? AND "
                               "kind IN (?,?,?,?) ORDER BY id",
                               (no, A.THOUGHT, A.ACTION, A.MAIL_IN, A.OBSERVATION)).fetchall()
        for r in rows:
            meta = json.loads(r["meta"]) if r["meta"] else {}
            if r["kind"] == A.THOUGHT and not meta.get("thinking") and r["text"] in texts:
                ids.append(r["id"])
            elif (
                r["kind"] == A.ACTION
                and r["text"] in texts
                and meta.get("tool_use_id") not in omitted
            ):
                ids.append(r["id"])
                calls.add(meta.get("tool_use_id"))
            elif r["kind"] == A.MAIL_IN and r["text"] and r["text"] in shown:
                ids.append(r["id"])
        ids += [r["id"] for r in rows if r["kind"] == A.OBSERVATION
                and json.loads(r["meta"] or "{}").get("tool_use_id") in calls]
        return ids

    def _carried_thinking(self, prev, limit: Optional[int] = None
                          ) -> tuple[Optional[str], list[int]]:
        """The end of the model's thinking in the context that just ended, and the items it
        comes from. After a guard reset: only what the model thought before the repeating began."""
        limit = self.s.carry_thinking_chars if limit is None else limit
        if limit <= 0:
            return None, []
        no = prev["no"]
        rows = self.db.execute(
            "SELECT id, text, meta FROM items WHERE context_no=? AND kind=? AND source=? "
            "ORDER BY id", (no, A.THOUGHT, A.SELF)).fetchall()
        fallback = bool(prev["recap"]) and prev["recap"].startswith("none")
        pieces: list[tuple[int, str]] = []
        where = "" if unsaid(self.s) else f"in context {no} "
        if prev["ending"] == "guard_reset":
            first = self.db.execute(
                "SELECT first_item, clean_chars FROM guard_log WHERE context_no=? AND counted=1 "
                "ORDER BY id LIMIT 1", (no,)).fetchone()
            boundary = first["first_item"] if first else 0
            for r in rows:


                if not (fallback or _is_thinking(r)):
                    continue
                if r["id"] < boundary:
                    pieces.append((r["id"], r["text"]))
                elif first and first["clean_chars"] and _is_thinking(r):
                    pieces.append((r["id"], r["text"][: first["clean_chars"]]))
                    break
                else:
                    break
            what = (f"what you thought and wrote {where}before it began to repeat"
                    if fallback else f"your thinking {where}from before it began "
                                     f"to repeat")
        else:


            upto = prev["last_item"] or 0

            pieces = [(r["id"], r["text"]) for r in rows
                      if r["id"] <= upto and (fallback or _is_thinking(r))]
            what = (f"the end of what you thought and wrote {past(self.s, f'in context {no}')}" if fallback
                    else f"the end of your thinking {past(self.s, f'in context {no}')}")
        whole = "\n\n".join(text for _, text in pieces).strip()
        if not whole:
            return None, []
        tail, _ = clip_start(whole, limit)
        if carry.pooled(self.s):

            head = carry.thinking_head(no, len(tail), len(whole), pieces[0][0], pieces[-1][0],
                                       fallback, prev["ending"] == "guard_reset")
            if unsaid(self.s):
                head = head.replace(f"Context {no}", "Before this", 1)
            return (f"{head}\n{marked(tail)}\n{wake.CARRIED_END}",
                    [item for item, _ in pieces])

        return (wake.carried(tail, what=what, total_chars=len(whole),
                             first_item=pieces[0][0], last_item=pieces[-1][0],
                             cap=self.s.carry_thinking_chars if shorter(self.s) else None),
                [item for item, _ in pieces])

    def _reset_note(self, no: int) -> str:
        """Only repetition is counted (circling, the same call), so that is the reason."""
        n = self.db.execute("SELECT COUNT(*) FROM guard_log WHERE context_no=? AND counted=1",
                            (no,)).fetchone()[0]
        return reset_note(n, unsaid(self.s))

    def _turnover_blocks(self, ctx: int, *, requested: bool = False) -> list[dict]:
        """The turnover prompt, if this context is due to end. Call inside a transaction."""
        if self.store.get("turnover_due") != ctx:
            return []
        self.db.execute("UPDATE contexts SET asked_item=? WHERE no=?",
                        (self.archive.last_id(), ctx))
        self.store.set("turnover_asked", ctx)
        self.store.set("turnover_due", None)
        if self.s.handover == "staged":


            self._record_template_turn(ctx, tools=self._last_tools(ctx))
            if unsaid(self.s):
                line = UNSAID_LINES["keep"]
            elif self._quiet_rollover():
                line = ROLLOVER_LAST
                if requested:
                    line = _ACCOUNT + "\n" + line
            elif shorter(self.s) and self.s.wording_fixes:
                line = SHORT_LINES["last_line_shown"].format(chars=self.s.handover_entry_chars)
            elif self.s.new_names:
                line = LAST_LINE_SHOWN_RENAMED if self.s.wording_fixes else LAST_LINE_RENAMED
            else:
                line = LAST_LINE_SHOWN if self.s.wording_fixes else LAST_LINE
            meta = {"handover": "last"}
            if requested:
                meta["voluntary"] = True
            return self._shown(ctx, [line], meta=meta)
        return self._shown(ctx, [self._turnover_prompt()])

    def _gate_names(self) -> set:
        """The names of GATE_CALLS in this life (naming.tool, Settings.new_names)."""
        return {tool(c, self.s.new_names) for c in GATE_CALLS}

    def _turnover_prompt(self) -> str:
        """Settings.turnover_prompt (handover "prompt"); its default said with the name of a
        new life where it has that name (Settings.new_names)."""
        from .config import Settings
        if self.s.new_names and self.s.turnover_prompt == Settings.turnover_prompt:
            return TURNOVER_PROMPT_RENAMED
        return self.s.turnover_prompt

    def _nothing_saved_line(self, why: str) -> str:
        """Why a reply to the turnover prompt was not saved (handover "prompt")."""
        if self.s.new_names:
            return SAVED_LINES["nothing_saved"].format(why=why)
        return f"[nothing was saved as a journal entry: {why}]"

    def _record_description(self, ctx: int, description: str) -> None:
        told = hashlib.sha256(description.encode("utf-8")).hexdigest()
        if self.store.get("description_recorded") != told:
            self.archive.append(
                A.WAKE,
                A.HARNESS,
                description,
                context_no=ctx,
                searchable=False,
                meta={"shown": True, "description": True},
            )
            self.store.set("description_recorded", told)

    def _quiet_rollover(self) -> bool:
        return getattr(self.s, "quiet_rollover", False) and self.s.handover == "staged"

    def _request_system(self, ctx: int) -> list:
        row = self.db.execute("SELECT system_json FROM contexts WHERE no=?", (ctx,)).fetchone()
        system = json.loads(row["system_json"])
        if self._quiet_rollover() and not self.s.history_as_sent:
            from .describe import request_system

            return request_system(self.s, system)
        return system

    def _request_tools(self, ctx: int, *, with_notice: bool = False) -> list:
        if self.s.history_as_sent:
            return self._tools_as_sent(ctx)
        return self._tools_now(ctx, with_notice=with_notice)

    def _tools_as_sent(self, ctx: int) -> list:
        """Those the context was opened with (Settings.history_as_sent), whatever a restart or a new
        version of the program would offer now."""
        kept = self.store.get(TOOLS_AS_SENT)
        if not kept or kept["ctx"] != ctx:
            self.store.set(TOOLS_AS_SENT, {"ctx": ctx, "tools": self._tools_now(ctx)})
            kept = self.store.get(TOOLS_AS_SENT)
        return kept["tools"]

    def _last_tools(self, ctx: int) -> list:
        """What a context's last request carries: no tools, or those of the others, which it may then
        not call (Settings.history_as_sent)."""
        return self._request_tools(ctx) if self.s.history_as_sent else []

    def _tools_now(self, ctx: int, *, with_notice: bool = False) -> list:
        tools = self.toolbox.definitions()
        if self._quiet_rollover() and not with_notice:
            from .tools import request_tools

            return request_tools(self.s, ctx, tools, self._handover(ctx), False)
        return tools

    def _record_template_turn(self, ctx: int, tools: Optional[list] = None) -> None:
        """What the chat template puts before the description, kept in the archive once
        and again whenever it changes. Call inside a transaction."""
        defs = self._request_tools(ctx) if tools is None else tools
        tools_sent = [as_openai(t) for t in defs]
        if self.s.external_inference:

            turn = json.dumps({"tools": tools_sent} if tools_sent else {}, ensure_ascii=False)
        else:
            template = self.s.chat_template_file or MAKER_TEMPLATE
            turn = wake.template_turn(template, self.s.thinking_level, tools_sent)
        told = hashlib.sha256(turn.encode("utf-8")).hexdigest()
        if self.store.get("template_turn_recorded") != told:
            if self.s.external_inference:
                self._system_item(turn, meta={"api_tools": True})
            else:
                self.archive.append(
                    A.WAKE,
                    A.HARNESS,
                    turn,
                    context_no=ctx,
                    searchable=False,
                    meta={"shown": True, "template_turn": True},
                )
            self.store.set("template_turn_recorded", told)

    def _shown(self, ctx: int, texts: list[str], meta: Optional[dict] = None) -> list[dict]:
        """Lines of the harness put before the model outside a wake (a note, the turnover
        prompt), as text blocks; also put in the archive, which holds all the model is
        shown. Call inside a transaction."""
        self.archive.append(A.WAKE, A.HARNESS, "\n".join(texts), context_no=ctx,
                            searchable=False, meta={"shown": True, **(meta or {})})
        return [{"type": "text", "text": t} for t in texts]

    def _ask_for_recap_now(self, ctx: int) -> None:
        """The context filled up without a reply crossing the turnover line (a very
        large result). The turnover prompt is added to what the model was about to be shown.
        (Staged: its last request, offered no tools.)"""
        with self.store.tx():
            self.store.set("turnover_due", ctx)
            self._add_turnover_prompt(ctx)
            self._system_item(
                f"the room left in context {ctx} ran short; its last reply was asked for"
                if self.s.handover == "staged" else
                SAVED_LINES["record_filled"] if self.s.new_names else
                "the context filled up before a reply took it past the size at which a "
                "context ends; the journal entry was asked for")

    def _add_turnover_prompt(self, ctx: int) -> None:
        """Add the turnover prompt to the end of what the model is about to be shown (the last
        message, the model's side's). Call inside a transaction."""
        row = self.db.execute(
            "SELECT id, content FROM messages WHERE context_no=? ORDER BY seq DESC LIMIT 1",
            (ctx,)).fetchone()
        content = json.loads(row["content"])

        self._remake_context_line(ctx, content)
        content += self._turnover_blocks(ctx)
        self.db.execute("UPDATE messages SET content=? WHERE id=?",
                        (json.dumps(content, ensure_ascii=False), row["id"]))

    def _end_without_recap(self, ctx: int, why: str) -> None:
        with self.store.tx():
            self.store.set("recap_bad", {"ctx": ctx, "why": why})
            self.store.set("recap_tries", self.s.recap_retries)
            self.store.set("turnover_asked", ctx)
            self._append_message(ctx, "assistant", [])
        self._close_context(ctx, {"content": []})



    def _reserve_floor(self) -> int:
        """The most a context may hold before its last reply (Settings.handover "staged"):
        the room kept for that reply (handover_reserve_tokens and the safety room) is never
        taken by a reply or a result before it."""
        return self.s.reserve_floor()

    def _entry_tokens(self) -> int:
        """The tokens the longest text end_context takes may need (handover_entry_chars, at
        carry.CHARS_PER_TOKEN characters a token: below the lowest measured for the model's journal
        entries)."""
        if self.s.history_entry_tokens is not None:
            return self.s.history_entry_tokens
        return int(-(-self.s.handover_entry_chars // carry.CHARS_PER_TOKEN))

    def _last_reply_at(self) -> int:
        """Past this size its last reply is asked for: less than min_reply_tokens would be
        left for any other."""
        return self.s.last_reply_at()

    def _handover(self, ctx: int) -> dict:
        """The stage line shown last in this context, and the replies since its gate line."""
        st = self.store.get(HANDOVER)
        if not st or st.get("ctx") != ctx or (self._quiet_rollover() and not st.get("notice")):
            return {"ctx": ctx, "shown": 0, "gate_replies": 0}
        return st

    def _stage_of(self, tokens: int) -> int:
        if tokens >= self.s.handover_gate_tokens:
            return GATE
        if self._quiet_rollover():
            return 0
        if tokens >= self.s.handover_second_tokens:
            return SECOND
        return FIRST if tokens >= self.s.turnover_tokens else 0

    def _size_after_reply(self, ctx: int) -> Optional[int]:
        """What the context held with the model's last reply (the server's own count of it)."""
        size = self.store.get("context_size")
        return int(size["tokens"]) if size and size.get("ctx") == ctx else None

    def _gate_active(self, ctx: int) -> bool:
        """Whether only GATE_CALLS of the reply being answered are carried out: from the gate line
        on; without Settings.gate_after_crossing, in the reply that took the context to
        handover_gate_tokens itself too (the gate line comes with the request after it)."""
        if self._quiet_rollover():
            return False
        if self.s.gate_after_crossing:
            return self._handover(ctx)["shown"] >= GATE
        return self._gate_next(ctx)

    def _gate_next(self, ctx: int) -> bool:
        """Whether only GATE_CALLS of the next reply are carried out."""
        size = self._size_after_reply(ctx)
        if self._quiet_rollover():
            return False
        return (self._handover(ctx)["shown"] >= GATE
                or (size is not None and size >= self.s.handover_gate_tokens))

    def _handover_line(self, stage: int, tokens: int) -> str:
        """The line of a stage (_handover_line_plain), with Settings.gate_after_crossing and
        before the gate also what becomes of the calls of the reply that takes the context there."""
        line = self._handover_line_plain(stage, tokens)
        if stage == GATE or not self.s.gate_after_crossing:
            return line
        return line[:-1] + " " + GATE_CROSSING.format(
            calls=CROSSING_CALLS, gate=f"{self.s.handover_gate_tokens:,}",
            cut=f"{min(self.s.reply_ceiling_tokens, self._reserve_floor()):,}") + "]"

    def _handover_line_plain(self, stage: int, tokens: int) -> str:
        """The line of a stage, all facts: what the context holds, from what size only
        GATE_CALLS are carried out, when its last reply comes, and that end_context ends
        it before then."""
        gate = self.s.handover_gate_tokens
        latest = self._last_reply_at() // 1000 * 1000
        latest_said = f"{latest:,}"
        n = self.s.handover_gate_replies
        calls = self._gate_calls()
        if self.s.new_names:
            by_tool, last = SAVED_LINES["stage_by_tool"], SAVED_LINES["stage_last"]
            if shorter(self.s):
                last = SHORT_LINES["stage_last"].format(chars=self.s.handover_entry_chars)
        else:
            by_tool = (f"{END_CONTEXT} ends the context before then, with the text given to it "
                       f"saved as the next journal entry.")
            last = "no tools are offered for it, and its text is saved as the next journal entry."
        if shorter(self.s):
            return self._handover_line_exact(stage, tokens, calls, f"{last} {by_tool}")
        if stage == GATE:
            when = (f"Its last reply comes after {_more(n)}" if n else
                    "Its last reply is the next one")
            return (f"[this context holds about {_about(tokens)} tokens. From here only "
                    f"{calls} are carried out; any other call comes back not run. "
                    f"{when}, or once it holds about {latest_said} if that is sooner: {last} "
                    f"{by_tool}]")
        if not n:
            when = f"Its last reply comes once it holds about {gate:,}"
        elif self.s.plainer_wording:
            when = f"Its last reply comes after {_more(n)} once it holds about {gate:,}"
        else:
            when = f"Its last reply comes {_replies(n)} after it holds about {gate:,}"
        if stage == SECOND:
            return (f"[this context holds about {_about(tokens)} tokens: about "
                    f"{_about(gate - tokens)} are left before only {calls} are carried "
                    f"out (at about {gate:,}), and at most about {_about(latest - tokens)} "
                    f"before its last reply (at about {latest_said}). {when}, or once it holds "
                    f"about {latest_said} if that is sooner: {last} {by_tool}]")
        return (f"[this context holds about {_about(tokens)} tokens. Everything is still "
                f"carried out until it holds about {gate:,}; from then on only "
                f"{calls} are. {when}, or once it holds about {latest_said} if that "
                f"is sooner: {last} {by_tool}]")

    def _handover_line_exact(self, stage: int, tokens: int, calls: str, end: str) -> str:
        """_handover_line_plain with the shorter wording (naming.shorter): each size as the harness
        counts it and each threshold as _handover_request and _gate_active apply it (the gate
        and the stages from their size on; the last reply once a request holds more than
        _last_reply_at), with no "about"."""
        gate, last = self.s.handover_gate_tokens, self._last_reply_at()
        n = self.s.handover_gate_replies
        sooner = f"or once it holds more than {last:,} if that is sooner: {end}"
        refused = self._not_carried()
        if refused:


            when = (f"Its last reply comes after {_more(n)}" if n else
                    "Its last reply is the next one")
            if stage == GATE:
                said = NOT_CARRIED_LINES["gate"].format(not_carried=refused)
                return f"[this context holds {tokens:,} tokens. {said} {when}, {sooner}]"
            when += f" once it holds {gate:,}"
            if stage == SECOND:
                said = NOT_CARRIED_LINES["second"].format(
                    left=f"{max(0, gate - tokens):,}", gate=f"{gate:,}",
                    to_last=f"{max(0, last - tokens):,}", last=f"{last:,}", not_carried=refused)
                return f"[this context holds {tokens:,} tokens: {said} {when}, {sooner}]"
            said = NOT_CARRIED_LINES["first"].format(gate=f"{gate:,}", not_carried=refused)
            return f"[this context holds {tokens:,} tokens. {said} {when}, {sooner}]"
        if stage == GATE:
            when = (f"Its last reply comes after {_more(n)}" if n else
                    "Its last reply is the next one")
            return (f"[this context holds {tokens:,} tokens. From here only {calls} are carried "
                    f"out; any other call comes back not run. {when}, {sooner}]")
        when = (f"Its last reply comes after {_more(n)} once it holds {gate:,}" if n else
                f"Its last reply comes once it holds {gate:,}")
        if stage == SECOND:
            return (f"[this context holds {tokens:,} tokens: {max(0, gate - tokens):,} are left "
                    f"before only {calls} are carried out (at {gate:,}), and at most "
                    f"{max(0, last - tokens):,} before its last reply (past {last:,}). {when}, "
                    f"{sooner}]")
        return (f"[this context holds {tokens:,} tokens. Everything is still carried out until "
                f"it holds {gate:,}; from then on only {calls} are. {when}, {sooner}]")

    def _context_line(self, ctx: int) -> Optional[str]:
        """Where the context stands, for every time line once the model's last reply left it holding
        turnover_tokens (Settings.context_line_by_size; end_context is carried out from
        then), a pause's own result included, even when that time line comes before the
        first stage line in the same message; with context_line_by_size False, only past its
        first stage line. Before (and with a handover other than staged), the size alone
        (Settings.context_line_always), else None, as in a life begun before."""
        size = self._size_after_reply(ctx)
        if size is not None and unsaid(self.s) and not self.s.context_size_hidden:
            return UNSAID_LINES["count"].format(used=size, size=self.s.context_tokens)
        if self._quiet_rollover() or size is None:
            return None
        measured = self._confirmed_size(ctx, size)
        held = f"{size:,} tokens after your last reply"
        stage = self._handover(ctx)["shown"]
        if self.s.handover != "staged" or (
            stage < FIRST and (not self.s.context_line_by_size or size < self.s.turnover_tokens)
        ):
            return held if self.s.context_line_always and measured else None
        if not measured:
            held = f"an estimated {held}"
        gate = self._gate_next(ctx) if self.s.context_line_by_size else stage >= GATE
        if self.s.review_fixes and self._last_reply_due(ctx):

            return f"{held}; {NEXT_IS_LAST}"
        if not gate:
            return f"{held}; it can be ended from here"
        refused = self._not_carried()
        if refused:
            return f"{held}; " + NOT_CARRIED_LINES["context"].format(not_carried=refused)
        return f"{held}; only {self._gate_calls()} are carried out"

    def _confirmed_size(self, ctx: int, size: int) -> bool:
        """A stopped stream may have no count. Verify even after a restart."""
        row = self.db.execute(
            "SELECT input_tokens, output_tokens FROM calls WHERE context_no=? "
            "AND status='settled' ORDER BY id DESC LIMIT 1",
            (ctx,),
        ).fetchone()
        return bool(row and row[0] and row[1] and int(row[0]) + int(row[1]) == size)

    def _not_run_ending(self) -> str:
        """What a call not carried out from the gate on comes back as: with the shorter
        wording (naming.shorter), with the calls not carried out until the next context
        (with the calls that are carried out where every call of the life is)."""
        if shorter(self.s):
            refused = self._not_carried()
            if refused:
                return NOT_CARRIED_LINES["refused"].format(not_carried=refused)
            return NOT_RUN_ENDING_CALLS.format(calls=self._gate_calls())
        return NOT_RUN_ENDING

    def _gate_calls(self) -> str:
        return calls_said([d["name"] for d in self.toolbox.definitions()],
                          with_end=self.s.review_fixes)

    def _not_carried(self) -> str:
        """With the shorter wording (naming.shorter): naming.NOT_CARRIED for the life's own
        calls not carried out from the gate on until the next context; "" otherwise, and when
        there is none (the lines then name the calls that are, as before)."""
        if not shorter(self.s):
            return ""
        calls = calls_not_carried([d["name"] for d in self.toolbox.definitions()],
                                  self.s.new_names)
        return not_carried_said(calls) if calls else ""

    def _last_reply_due(self, ctx: int, *, by_size: bool = True) -> bool:
        """The final reply is committed when asked for, due, or past the gate allowance.
        The immediate first end answer must exclude size alone. A fresh count can
        change that decision before the request is sent.
        """
        if self.s.handover != "staged":
            return False
        if ctx in (self.store.get("turnover_asked"), self.store.get("turnover_due")):
            return True
        st = self._handover(ctx)
        if (
            not self._quiet_rollover()
            and st["shown"] >= GATE
            and st["gate_replies"] >= self.s.handover_gate_replies
        ):
            return True
        if not by_size:
            return False
        size = self._size_after_reply(ctx)
        return size is not None and self._final_by_size(size)

    def _remake_context_line(self, ctx: int, content: list[dict]) -> None:
        """When the last request of a context is asked for (Settings.review_fixes) and the
        message the model is about to be shown ends with a time line whose context line says
        otherwise, that line is made again as it now stands (_context_line), and the line made
        is put in the archive as all the model is shown is. Changes `content` in place. Call inside
        a transaction, after turnover_due is set."""
        if not self.s.review_fixes or not content:
            return
        stale = self.db.execute(
            "SELECT id, text, meta FROM items WHERE context_no=? AND kind=? AND source=? "
            "ORDER BY id DESC LIMIT 1", (ctx, A.WAKE, A.HARNESS)).fetchone()
        meta = json.loads(stale["meta"]) if stale is not None and stale["meta"] else {}
        last = content[-1]
        key = {"text": "text", "tool_result": "content"}.get(last.get("type"))
        if not key or not meta.get("now") or not isinstance(last.get(key), str) \
                or not last[key].endswith(stale["text"]):
            return
        fresh = self._context_line(ctx)
        lines = stale["text"].split("\n")
        at = next((k for k, line in enumerate(lines) if line.startswith(CONTEXT_LINE)), None)
        if fresh is None or at is None or lines[at] == CONTEXT_LINE + fresh:
            return
        lines[at] = CONTEXT_LINE + fresh
        remade = "\n".join(lines)

        meta.pop("late_alarms_not_evaluated", None)
        self.archive.append(A.WAKE, A.HARNESS, remade, context_no=ctx, searchable=False,
                            meta={**meta, "remade_from": stale["id"]})
        last[key] = last[key][: len(last[key]) - len(stale["text"])] + remade

    def _final_by_size(self, used: int) -> bool:
        return used > self._last_reply_at() or (
            not self._quiet_rollover()
            and not self.s.handover_gate_replies
            and used >= self.s.handover_gate_tokens
        )

    def _stage_line(self, stage: int, used: int, estimated: bool) -> str:
        if self._quiet_rollover():
            return ROLLOVER_NOTICE
        line = self._handover_line(stage, used)
        if estimated and shorter(self.s):
            return "[estimated size and remaining room] " + line
        return line

    def _handover_request(self, ctx: int, used: int, recap: bool, estimated: bool = False) -> bool:
        """Before each request of a context (staged), with what it holds (`used`): its last
        reply asked for when the gate's replies are done or the room left runs short;
        otherwise the line of a stage it has newly reached, added to what the model is about to
        be shown. Returns whether anything was added."""
        if recap:
            return False
        st = self._handover(ctx)
        n = self.s.handover_gate_replies
        if self._final_by_size(used) or (
            not self._quiet_rollover() and st["shown"] >= GATE and st["gate_replies"] >= n
        ):
            if self._quiet_rollover():
                why = "the remaining room was kept for the last reply"
            elif used > self._last_reply_at():
                why = f"it held {used:,} tokens, past {self._last_reply_at():,}"
                if estimated:
                    why = "its estimated size was past the limit for replies with tools"
            elif not n:
                why = "no further replies with tools are allowed at the gate"
            else:
                why = (
                    f"{_replies(st['gate_replies'])} came after its line at "
                    f"{self.s.handover_gate_tokens:,}"
                )
            with self.store.tx():
                self.store.set("turnover_due", ctx)
                self._add_turnover_prompt(ctx)
                self._system_item(f"the last reply of context {ctx} was asked for: {why}")
            return True
        stage = 0 if unsaid(self.s) else self._stage_of(used)
        if stage <= st["shown"]:
            return False
        with self.store.tx():
            row = self.db.execute("SELECT id, content FROM messages WHERE context_no=? "
                                  "ORDER BY seq DESC LIMIT 1", (ctx,)).fetchone()
            line = self._stage_line(stage, used, estimated)
            meta = {"handover": stage, "tokens": used}
            if estimated:
                meta["estimated"] = True
            content = json.loads(row["content"]) + self._shown(ctx, [line], meta=meta)
            self.db.execute("UPDATE messages SET content=? WHERE id=?",
                            (json.dumps(content, ensure_ascii=False), row["id"]))
            if self._quiet_rollover():
                st["notice"] = True
                self._record_template_turn(ctx, self._request_tools(ctx, with_notice=True))
            self.store.set(HANDOVER, {**st, "shown": stage})
        return True

    def _handover_after_reply(self, ctx: int, recap: bool) -> None:
        """A reply recorded (staged): one more of the replies after the gate line. Call
        inside a transaction."""
        st = self._handover(ctx)
        if not recap and not self._quiet_rollover() and st["shown"] >= GATE:
            self.store.set(HANDOVER, {**st, "gate_replies": st["gate_replies"] + 1})

    def _handover_ceiling(self, ctx: int, recap: bool) -> int:
        """How far one reply may fill the context (staged): its last reply, the whole
        window less the safety room; any other never into the room kept for the last one,
        and before the gate line not past reply_ceiling_tokens either."""
        if recap:
            return self.s.context_tokens - self.s.context_safety_tokens
        if self._handover(ctx)["shown"] >= GATE or unsaid(self.s):
            return self._reserve_floor()
        return min(self.s.reply_ceiling_tokens, self._reserve_floor())

    def _end_context_at(self, ctx: int, uses: list[dict]) -> Optional[int]:
        """Where in this reply a call of end_context ends the context: its first call that
        fits its definition, once the context holds turnover_tokens (or its first line was
        shown); None if none does."""
        size = self._size_after_reply(ctx)
        allowed = self._handover(ctx)["shown"] >= FIRST or (
            size is not None and size >= self.s.turnover_tokens
        )
        if self._quiet_rollover():
            allowed = self.s.voluntary_handover or self._handover(ctx).get("notice")
        if not allowed:
            return None
        for n, use in enumerate(uses):
            if (
                use["name"] == END_CONTEXT
                and self.toolbox.problem(END_CONTEXT, use["input"]) is None
                and (
                    self._quiet_rollover()
                    or len(use["input"]["text"]) <= self.s.handover_entry_chars
                )
            ):
                return n
        return None

    def _end_context_result(
        self, ctx: int, use: dict, ends: bool, *, after_results: bool = False
    ) -> ToolResult:
        """What a call of end_context comes back as: refused as any call that does not fit,
        refused with the fact before the context may be ended, or the context ended here."""
        if (
            self._quiet_rollover()
            and not self.s.voluntary_handover
            and not self._handover(ctx).get("notice")
        ):
            return ToolResult(
                "end_context is not available in this reply.", is_error=True, refused=True
            )
        problem = self.toolbox.problem(END_CONTEXT, use["input"])
        if problem:
            return ToolResult(problem, is_error=True, refused=True)
        if ends:
            if self.s.voluntary_handover:
                return ToolResult(line_of(self.s, "requested", "Handover requested."))
            return ToolResult(ENDED_BY_TOOL_RENAMED if self.s.new_names else ENDED_BY_TOOL)
        if self._quiet_rollover():
            return ToolResult("end_context was not run.", is_error=True)
        return self._early_end_result(ctx, use, after_results)

    def _early_end_result(self, ctx, use, after_results):
        if len(use["input"]["text"]) > self.s.handover_entry_chars:
            return ToolResult(
                END_CONTEXT_LONG.format(
                    chars=len(use["input"]["text"]), cap=self.s.handover_entry_chars
                ),
                is_error=True,
            )
        size = self._size_after_reply(ctx) or 0
        exact = shorter(self.s) and self._confirmed_size(ctx, size)
        if after_results and second(self.s):
            count = f"{size:,}" if exact else f"about {_about(size)}"
            return ToolResult(
                f"{END_CONTEXT} was not run: this context held {count} tokens after your last "
                f"reply; it can be ended once it holds {self.s.turnover_tokens:,}.",
                is_error=True,
            )
        if exact:
            return ToolResult(
                END_CONTEXT_EARLY_EXACT.format(
                    tokens=f"{size:,}", first=f"{self.s.turnover_tokens:,}"
                ),
                is_error=True,
            )
        return ToolResult(
            END_CONTEXT_EARLY.format(tokens=_about(size), first=f"{self.s.turnover_tokens:,}"),
            is_error=True,
        )

    def _entry_text(self, text: str) -> str:
        return text if self._quiet_rollover() else text.strip()

    def _end_by_tool(self, ctx: int, text: str, pause_after: bool, copy: JournalCopy) -> None:
        """The model ended this context with end_context: its text is the journal entry, and the
        context ends here. Call inside a transaction."""
        span = self.db.execute(
            "SELECT MIN(id) AS a, MAX(id) AS b FROM items WHERE context_no=?", (ctx,)).fetchone()
        record = (SAVED_LINES["record_by_tool"].format(n=ctx) if self.s.new_names else
                  f"context {ctx} was ended with {END_CONTEXT}; its text was saved as the "
                  f"journal entry")
        self._system_item(record + ("; a pause in the same reply starts now"
                                    if pause_after else ""))
        self.journal.record(copy, self._entry_text(text), span["a"], span["b"])
        self.db.execute(
            "UPDATE contexts SET ended_ts=?, first_item=?, last_item=?, ending=?, recap=? "
            "WHERE no=?", (self.clock(), span["a"], self.archive.last_id(), "turnover",
                           "written", ctx))
        self._clear_context_state()
        self.store.set("guard_reset_streak", 0)
        if self.s.stop_after_context:
            self.control.request_stop()
            self.store.set("stop_after_context", True)

    def _result_room(self, ctx: int) -> Optional[Room]:
        """The room for the results of the model's last reply before the room kept for the last
        reply (staged; None with the rule of a life begun before)."""
        if self.s.handover != "staged":
            return None
        size = self._size_after_reply(ctx)
        limit = self._reserve_floor()
        if (
            self._quiet_rollover()
            and not unsaid(self.s)
            and not self._handover(ctx).get("notice")
        ):


            limit = min(
                limit,
                max(self.s.handover_gate_tokens, size or 0)
                + self.s.min_reply_tokens
                + LINE_ROOM_TOKENS,
            )
        return Room(limit - (size or 0) - LINE_ROOM_TOKENS)

    def _crossing(self, ctx: int) -> bool:
        """Whether the reply being answered took the context to the gate and is still carried out
        (Settings.gate_after_crossing)."""
        return (self.s.handover == "staged" and self._gate_next(ctx)
                and not self._gate_active(ctx))

    def _result_rooms(self, ctx: int, results: list[tuple[dict, ToolResult]]) -> dict[str, Room]:
        """The room of each result of such a reply (_crossing), by its call's id. Together: up to
        the size past which the last reply comes, so that the replies after the gate line are
        still there, less the harness's lines. The small texts first: each
        that needs no more than an equal part of what is left is shown whole, and the others
        share the rest; one no longer than the line that would stand in its place always is. Then,
        in what the texts left, each picture that still fits: the first of every result before any
        second (the line in place of one that does not is counted from the start)."""
        item = self.archive.last_id() + len(results)
        needs, least = {}, {}
        absent = self._tokens_in(PICTURE_FOR_ROOM) + BLOCK_TOKENS
        pictures = []
        omitted = NONE_FOR_RESULT if second(self.s) else NONE_FOR_ROOM
        for use, res in results:

            need = self._tokens_in(self._kept(res, item)) + BLOCK_TOKENS + 8
            pictures += [(k, len(needs), use["id"], self.s.screenshot_tokens + BLOCK_TOKENS
                          + self._tokens_in(line) - absent)
                         for k, line in enumerate(self._picture_lines(res))]
            none = omitted.format(total=len(res.text), item=item)
            needs[use["id"]] = need
            least[use["id"]] = min(need, self._tokens_in(none) + BLOCK_TOKENS + 8)
        left = max(
            0,
            self._last_reply_at()
            - (self._size_after_reply(ctx) or 0)
            - LINE_ROOM_TOKENS
            - sum(least.values())
            - absent * len(pictures),
        )
        rooms = {}
        for n, key in enumerate(sorted(needs, key=needs.get)):
            more = min(needs[key] - least[key], left // (len(needs) - n))
            left -= more
            rooms[key] = Room(least[key] + more, own=True)
        for k, _, key, more in sorted(pictures):
            if more <= left:
                left -= more
                rooms[key].pictures.add(k)
        return rooms

    def _tokens_in(self, text: str) -> int:
        """A text's size in tokens: as the model's server counts it, or, with no count to
        be had, its bytes over two (more than it is, on the safe side)."""
        count = getattr(self.model, "count_text", None)
        n = count(text) if count else None
        if n is not None:
            return int(n)
        if self._quiet_rollover():
            return len(text.encode("utf-8"))
        return len(text.encode("utf-8")) // 2 + 1

    def _fit_in_room(self, item_id: int, full: str, shown: str, room: Room) -> str:
        """A result as it may stay in the context without taking the room kept for the
        last reply: whole as it is shown when it fits, else cut (at a sentence or word end)
        with a line saying so and which item has the rest. Uses up `room`."""
        need = self._tokens_in(shown) + BLOCK_TOKENS
        if need <= room.left:
            room.left -= need
            return shown
        if self._quiet_rollover():
            cut_note, none = CUT_FOR_RESULT, NONE_FOR_RESULT
        elif room.own:
            cut_note, none = (
                (CUT_FOR_RESULT, NONE_FOR_RESULT)
                if second(self.s)
                else (CUT_FOR_ROOM, NONE_FOR_ROOM)
            )
        else:
            cut_note = CUT_FOR_RESERVE_AT if shorter(self.s) else CUT_FOR_RESERVE
            none = NONE_FOR_RESERVE
        label = cut_note.format(shown=len(full), total=len(full), item=item_id)
        avail = room.left - BLOCK_TOKENS - self._tokens_in(label)
        chars = int(len(shown) * max(avail, 0) / max(need, 1))
        for _ in range(6):
            if chars <= 0:
                break
            kept, _ = clip(full, chars)
            if self._tokens_in(kept) <= avail:
                text = f"{kept}\n" + cut_note.format(shown=len(kept), total=len(full),
                                                     item=item_id)
                room.left -= self._tokens_in(text) + BLOCK_TOKENS
                return text
            chars = int(chars * 0.8)
        text = none.format(total=len(full), item=item_id)
        room.left -= self._tokens_in(text) + BLOCK_TOKENS
        return text


def _is_thinking(row) -> bool:
    return bool(row["meta"]) and bool(json.loads(row["meta"]).get("thinking"))



WROTE, DID, RESULT, SHOWN = ("you wrote", "you did", "the result",
                             "shown to you by the harness")
PICTURE_NOT_CARRIED = "(a picture: pictures are not carried over)"


def _exchange_items(role: str, blocks: list[dict]) -> list[tuple[str, str, Optional[str]]]:
    """One message of a context as labelled items, word for word, its thinking left
    out: the model's text, the model's calls (as the archive writes them), their results, the
    harness's lines; a picture by a line saying it is not carried. Each with the id
    of the call it answers, for a result (else None)."""
    out: list[tuple[str, str, Optional[str]]] = []
    for b in blocks:
        kind = b.get("type")
        if role == "assistant":
            if kind == TEXT and b.get("text", "").strip():
                out.append((WROTE, b["text"], None))
            elif kind == "tool_use":
                out.append((DID, f"{b['name']} {json.dumps(b['input'], ensure_ascii=False)}",
                            None))
        elif kind == "tool_result":
            out.append((RESULT, b.get("content") or "", b.get("tool_use_id")))
        elif kind == "text" and b.get("text"):
            out.append((SHOWN, b["text"], None))
        elif kind == "image":
            out.append((SHOWN, PICTURE_NOT_CARRIED, None))
    return out
