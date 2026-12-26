"""Every setting of a life, with its default, and the few fixed facts about this
PC that the defaults rest on (paths, measured server flags)."""
from __future__ import annotations

import ctypes
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import backup_places, place
from .machine_profile import MachineProfile
from .naming import OLD_FOLDER, SAVED, folder_of, second
from .tool_policy import ToolPolicy



















MEASURED_SERVER_ARGS = ("-ctk", "q8_0", "-ctv", "q8_0", "-b", "2048", "-ub", "2048",
                        "--cache-ram", "0", "--ctx-checkpoints", "8")


DEFAULT_LORA_FILE = place.HERE.lora
CPU_MOE_LAYERS_WITH_VISION = 32
CPU_MOE_LAYERS_WITHOUT_VISION = 30







MOE_CACHE_ARGS = ("--moe-cache-mib", "3000")
CPU_MOE_LAYERS_WITH_CACHE = 40




WORLDS = ("none", "vm") if sys.platform == "win32" else ("none", "vm", "sandbox")

CARRY = ("thinking", "none", "exchanges")

LINE_ROLES = ("user", "system", "tool", "program")

MAIL_DELIVERIES = ("shown", "notice")






EARLIER_DEFAULTS = {
    "strata_config": None,
    "line_role": "user",
    "mail_delivery": "shown",
    "shown_timezone": "UTC",


    "end_tool_calls": 1,


    "stop_reasons": True,

    "mail_state_line": "off",



    "handover": "prompt",
    "time_line_when_made": False,


    "page_text": 1,
    "page_outline": False,
    "page_short_links": False,
    "page_skip_header": False,
    "desktop_double_action": False,






    "turnover_tokens": 80_000,
    "handover_second_tokens": 95_000,
    "image_max_tokens": 960,
    "context_line_by_size": False,
    "machine_unreachable_line": False,
    "wording_fixes": False,
    "thinking_end_checked": False,
    "context_line_always": False,
    "carry_mail": False,
    "carry_last_actions": False,



    "save_model_state": False,
    "review_fixes": False,
    "plainer_wording": False,
    "carry_reads": False,



    "new_names": False,


    "set_watch": False,


    "files_record": False,


    "door": "mailbox",
    "post_setup": "start",


    "short_wording": False,



    "last_reply_whole_thousand": False,





    "stop_length_exact": False,
    "stop_record_what": False,



    "stop_cut_runs": False,




    "shell_relay": False,

    "model_state_reload": False,
    "stop_length_to_ready": False,

    "resource_watch": False,
    "carry_pool": False,
    "carry_pool_share": 0.10,


    "carry_runs": False,
    "stop_record_kind": False,


    "machine_restart_line": False,


    "alarm_once": False,


    "alarm_note_chars": None,



    "quoted_in_lines": False,




    "vm_harness_user": None,




    "mail_with_results": False,
    "gate_after_crossing": False,
    "watch_says_messages": False,



    "guard_short_sentences": False,
    "thought_repeats_left_out": False,




    "post_relist": False,
    "post_list_says_read": False,
    "desktop_action_words": False,



    "lora_file": None,


    "machine_zone": False,



    "cpu_moe_layers": None,
    "server_args": MEASURED_SERVER_ARGS,



    "arguments_read_strictly": False,


    "description_2": False,
}
EARLIER_DEFAULTS["bounded_search"] = False
EARLIER_DEFAULTS["post_safe_send"] = False
EARLIER_DEFAULTS["send_files"] = False
EARLIER_DEFAULTS["alarm_item_fallback"] = False
EARLIER_DEFAULTS["result_events"] = False
EARLIER_DEFAULTS["background_tools"] = False
EARLIER_DEFAULTS["quiet_pc_hold"] = False
EARLIER_DEFAULTS["quiet_rollover"] = False
EARLIER_DEFAULTS["voluntary_handover"] = False
EARLIER_DEFAULTS["short_opening"] = False
EARLIER_DEFAULTS["instructions_only"] = False
EARLIER_DEFAULTS["due_alarms_only"] = False
EARLIER_DEFAULTS["post_first_message_help"] = False
EARLIER_DEFAULTS["post_arrival_once"] = False

COMMAND_LIMIT_SECONDS = 7 * 86_400


WHOLE_REPLY_TOKENS = 5_000
MIN_CARRY_SHARE = 0.10
MAX_CARRY_SHARE = 0.25






























CONTEXT_BOUND = ("shell_relay", "quoted_in_lines")




LONGEST_PAUSE = "max_sleep_seconds"
TAKEN_UP = (*CONTEXT_BOUND, LONGEST_PAUSE)

CONTEXT_SETTINGS = "context_settings:"

POST_SETUPS = ("start", "first_message")

DOORS = ("app", "mailbox", "none")

OLD_DOOR_KEYS = ("mailbox", "post_program")


def door_of_old(values: dict) -> dict:
    """`values` (settings as a life.toml, a record of the values a life began with, or a
    trial's settings give them) with the keys `door` took the place of read as `door`, a key
    not named taking its old default (mailbox = true, post_program = false): mailbox = true ->
    "mailbox"; mailbox = false with post_program = true -> "app"; mailbox = false -> "none".
    So post_program = false alone is "mailbox", and post_program = true alone (with the
    mailbox's old default) is refused, as it was then. Naming `door` and an old key that says
    otherwise is refused (ValueError); an old key that agrees with `door` is dropped."""
    old = {k: values[k] for k in OLD_DOOR_KEYS if k in values}
    if not old:
        return dict(values)
    out = {k: v for k, v in values.items() if k not in OLD_DOOR_KEYS}
    door = out.get("door")
    if door not in (None, ""):
        derived = {"mailbox": door == "mailbox", "post_program": door == "app"}
        if any(v != derived[k] for k, v in old.items()):
            raise ValueError(f"door = {door!r} and {', '.join(f'{k} = {str(v).lower()}' for k, v in old.items())} "
                             f"say different things; keep door and take the old keys out")
        return out
    mailbox, program = old.get("mailbox", True), old.get("post_program", False)
    if mailbox is True and program is True:
        raise ValueError("mailbox = true and post_program = true cannot both hold (mailbox is "
                         "true unless it is named false); name door (\"app\", \"mailbox\" or "
                         "\"none\") in their place")
    out["door"] = "mailbox" if mailbox is True else "app" if program is True else "none"
    return out

HANDOVERS = ("staged", "prompt")

LOCAL_ZONE = "local"


def zone_problem(tz: str) -> str:
    """Why `tz` is not a zone times can be shown in; "" when it is."""
    if tz == LOCAL_ZONE:
        return ""
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
    except (ValueError, OSError, LookupError) as e:
        return f"shown_timezone must be \"local\", \"UTC\" or a zone name such as " \
               f"\"Europe/Berlin\"; it is {tz!r} ({type(e).__name__})"
    return ""



RETIRED_RECALL_KEYS = frozenset(
    {
        "recall_enabled",
        "recall_k",
        "recall_min_similarity",
        "recall_raw",
        "recall_chars",
        "recall_own_chars",
        "recall_half_life_days",
        "recall_spread",
        "recall_at_pause_end",
        "recall_mail",
        "recall_mail_rule",
        "recall_mail_k",
        "recall_mail_min_similarity",
        "recall_start_repeat_gap",
        "recall_on_activity",
        "recall_activity_min_similarity",
        "recall_activity_per_context",
        "recall_activity_best_window",
        "recall_start_scope",
        "recall_skip_lookups",
        "recall_page_titles",
        "recall_at_alarm",
        "recall_at_start",
        "recall_idle_min_chars",
        "met_before",
        "recall_on_web",
        "recall_web_min_similarity",
        "embed_moment_tokens",
    }
)


def as_lived(recorded: dict) -> dict:
    """Settings as a life recorded them (a trial's trial.json), with EARLIER_DEFAULTS
    for any of those settings it does not name: it was recorded before they changed,
    when the recorded settings held only what differed from the defaults then. (The keys
    `door` took the place of are read as `door`: door_of_old; a path recorded as text is
    read as a path: from_record.)"""
    return from_record({**EARLIER_DEFAULTS, **door_of_old(recorded)})


def recordable(values: dict) -> dict:
    """Settings' values as a record keeps them (JSON): a path as its text."""
    return {k: str(v) if isinstance(v, Path) else v for k, v in values.items()}


def from_record(values: dict) -> dict:
    """Values kept by `recordable` read back: the text of a setting that is a path (lora_file,
    in EARLIER_DEFAULTS) as a path; anything else as it is."""
    import typing
    hints = typing.get_type_hints(Settings)
    out = {k: v for k, v in values.items() if k not in RETIRED_RECALL_KEYS}
    for k, v in out.items():
        if isinstance(v, str) and k in hints and Path in (typing.get_args(hints[k]) or (hints[k],)):
            out[k] = Path(v)
        elif isinstance(v, (list, tuple)):
            out[k] = list(v)
    return out





TEMPLATES = Path(__file__).resolve().parent / "templates"
OUR_TEMPLATE = TEMPLATES / "qwen4-35b-a3b.jinja"
MAKER_TEMPLATE = TEMPLATES / "qwen4-35b-a3b.maker.jinja"






def _system32() -> str:
    """The system's own folder, wherever Windows is installed. On C: it is written as here: Windows
    itself has it in capitals on some PCs, and the machine's scripts and the programs they start
    know each other by the exact text (vm/config.ps1, vm/egress_proxy.py)."""
    usual = r"C:\Windows\System32"
    if sys.platform != "win32":
        return usual
    found = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(found, len(found))
    return found.value if size and found.value.casefold() != usual.casefold() else usual


WINDOWS_SSH = Path(_system32(), "OpenSSH", "ssh.exe")



NOTES_PATH = "/memory/always-loaded.md"



_MACHINE = place.HERE.machine or place.NOWHERE
VM_KEYS = _MACHINE / "keys"
VM_RUN = _MACHINE / "run"

EARLIER_SSH_PORT = 2222

_NOTES_FILE = re.compile(r"(?!(?:" + re.escape(OLD_FOLDER) + "|" + re.escape(SAVED.folder)
                         + r")/)/memory/[\w.-]+(/[\w.-]+)*")
_PROXY = re.compile(r"http://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]):([0-9]{1,5})/?")


@dataclass
class Settings:
    """Every setting of one life. The defaults describe the life on this PC
    (Qwen4-35B-A3B on llama-server; with world "vm", the model's virtual machine here)."""



    data_dir: Path
    world_dir: Path


    lock_settings: bool = field(default=False, kw_only=True)



    tool_policy: ToolPolicy = field(default=ToolPolicy(), kw_only=True, repr=False)

    opening_sha256: str = field(default="", kw_only=True, repr=False)
    opening_text: str | None = field(default=None, kw_only=True, repr=False)


    model: str = "Qwen4-35B-A3B"
    model_maker: str = "Alibaba"
    server_url: str = "http://127.0.0.1:8080"
    inference: str = "managed"


    temperature: float = 1.0
    top_p: float = 0.95
    top_k: int = 20
    min_p: float = 0.0



    presence_penalty: float = 0.0
    repeat_penalty: Optional[float] = None
    thinking_level: Optional[str] = "high"
    keep_thinking: bool = True


    seed: Optional[int] = None
    request_timeout_seconds: float = 3600.0





    first_chunk_timeout_seconds: float = 600.0
    chunk_timeout_seconds: float = 180.0
    template_kwargs: dict = field(default_factory=dict)



    server_program: Path = place.HERE.engine or (
        place.NOWHERE / "llama-server.exe" if sys.platform == "win32" else Path("/opt/homebrew/bin/llama-server")
    )

    strata_config: Path | None = None

    strata_sha256: str = field(default="", kw_only=True, repr=False)


    engine_file: Path | None = field(default=None, kw_only=True)
    engine_sha256: str = field(default="", kw_only=True, repr=False)


    cloud_connection: str = field(default="", kw_only=True, repr=False)




    history_as_sent: bool = field(default=False, kw_only=True)
    model_file: Path = place.HERE.model or place.NOWHERE / "model.gguf"
    vision_file: Path | None = place.HERE.vision


    server_args: list[str] = field(default_factory=lambda: (
        list(MEASURED_SERVER_ARGS + MOE_CACHE_ARGS) if sys.platform == "win32"
        else ["-ngl", "99", *MEASURED_SERVER_ARGS]
    ))




    cpu_moe_layers: Optional[int] = CPU_MOE_LAYERS_WITH_CACHE
    server_start_timeout_seconds: float = 600.0
    server_stop_timeout_seconds: float = 30.0


    chat_template_file: Optional[Path] = OUR_TEMPLATE






    image_max_tokens: Optional[int] = 1000
















    lora_file: Optional[Path] = DEFAULT_LORA_FILE
    lora_scale: float = 1.0


    model_alert_after_failures: int = 5


    world: str = "none"

    machine_profile: MachineProfile | None = field(default=None, kw_only=True, repr=False)




    vm_host: str = "127.0.0.1"
    vm_port: int = place.HERE.ssh_port or EARLIER_SSH_PORT
    vm_user: str = "user"
    vm_key_file: Optional[Path] = VM_KEYS / "harness_ed25519"
    vm_known_hosts: Optional[Path] = VM_KEYS / "known_hosts"
















    vm_harness_user: Optional[str] = "harness"
    vm_harness_key_file: Optional[Path] = VM_KEYS / "harness-account_ed25519"






    machine_zone: bool = True



    vm_qmp_address: str = str(VM_RUN / "qmp.sock")


    vm_screens_dir: Path = VM_RUN / "screens"





    vm_proxy: str = "http://127.0.0.1:3128"
    ssh_program: Path = WINDOWS_SSH if sys.platform == "win32" else Path("/usr/bin/ssh")

    unreachable_alert_seconds: int = 3600



    vm_start_wait_seconds: int = 300



    auto_context: bool = False
    compact_repeats: bool = False
    history_entry_tokens: int | None = None
    history_thinking_tokens: int | None = None
    history_mail_tokens: int | None = None
    history_actions_tokens: int | None = None
    history_reads_tokens: int | None = None


    context_tokens: int = 128_000
    reply_ceiling_tokens: int = 112_000



    turnover_tokens: int = 90_000
    backstop_margin_tokens: int = 4_000
    min_reply_tokens: int = 2_000
    context_safety_tokens: int = 512
    max_output_tokens: Optional[int] = None


    turnover_before_sleep_over_seconds: Optional[int] = None
    carry_thinking_chars: int = 12_000





    carry: str = "thinking"
    recap_retries: int = 1
    ending_tool_rounds: int = 3












    handover: str = "staged"


    quiet_rollover: bool = False
    voluntary_handover: bool = False
    handover_second_tokens: int = 98_000
    handover_gate_tokens: int = 105_000
    handover_gate_replies: int = 2
    handover_reserve_tokens: int = 6_000





    last_reply_whole_thousand: bool = True


    handover_entry_chars: int = 12_000



    time_line_when_made: bool = True










    alarm_once: bool = True




    alarm_note_chars: Optional[int] = 2_000


    alarm_item_fallback: bool = True











    quoted_in_lines: bool = True


    bounded_search: bool = True



    end_tool_calls: int = 2





    stop_reasons: bool = False







    stop_length_exact: bool = True





    stop_length_to_ready: bool = True



    stop_record_what: bool = True






    stop_cut_runs: bool = True











    shell_relay: bool = True




    resource_watch: bool = True






    mail_state_line: str = "off"






    context_line_by_size: bool = True




    context_line_always: bool = True



    machine_unreachable_line: bool = True







    wording_fixes: bool = True




    thinking_end_checked: bool = True






    save_model_state: bool = True


    model_state_save_seconds: float = 10.0





    model_state_reload: bool = True



















    review_fixes: bool = True



    plainer_wording: bool = True






    new_names: bool = True







    short_wording: bool = True





    description_2: bool = True


    short_opening: bool = False

    instructions_only: bool = False
    due_alarms_only: bool = False


    context_size_hidden: bool = False




    contexts_unsaid: bool = False

    guard_enabled: bool = True
    guard_window_words: int = 300
    guard_min_words: int = 600
    guard_new_share: float = 0.15
    guard_sentence_repeats: int = 4
    guard_unit_repeats: int = 20







    guard_short_sentences: bool = True








    thought_repeats_left_out: bool = False



    guard_answer_new_share: float = 0.05
    guard_answer_sentence_repeats: int = 16
    guard_answer_unit_repeats: int = 30
    guard_same_call_limit: int = 3
    guard_reset_after: int = 3
    guard_resets_before_stop: int = 3

    rejected_contexts_before_stop: int = 3



    embedding_model: str = "mixedbread-ai/mxbai-embed-large-v1"


    embed_cache_dir: Path = place.HERE.embedding or place.NOWHERE / "embedding"
    notes_cap_chars: int = 32_000


    notes_max_tokens: int = 12_000


    notes_path: str = NOTES_PATH


    notes_outside_record_seconds: int = 300







    carry_mail: bool = True
    carry_mail_hours: float = 48.0
    carry_mail_messages: int = 6
    carry_mail_chars: int = 6_000




    carry_last_actions: bool = True
    carry_actions_chars: int = 3_500
    carry_action_line_chars: int = 300







    carry_reads: bool = True
    carry_reads_chars: int = 2_000







    carry_pool: bool = False





    carry_pool_share: float = 0.15









    carry_runs: bool = True




    stop_record_kind: bool = True









    machine_restart_line: bool = True



    from_next_context: dict = field(default_factory=dict)












    set_watch: bool = True
    watch_max: int = 8
    watch_min_interval_seconds: int = 60
    watch_max_interval_seconds: int = 86_400
    watch_run_seconds: int = 20
    watch_lifetime_seconds: int = 7 * 86_400
    watch_floor_seconds: int = 300
    watch_failures: int = 10
    watch_label_chars: int = 80
    watch_command_chars: int = 2_000

    timeline_enabled: bool = False
    timeline_entries: int = 20
    timeline_chars: int = 160


    result_cap_chars: int = 8_000
    read_cap_chars: int = 20_000
    result_events: bool = True
    background_tools: bool = True
    quiet_pc_hold: bool = True

    shell_timeout_seconds: int | None = None
    shell_max_timeout_seconds: int | None = None
    screenshot_tokens: int = 1_000







    page_text: int = 2



    page_outline: bool = True





    page_short_links: bool = True



    page_skip_header: bool = False


    desktop_double_action: bool = True





    files_record: bool = True
    files_record_minutes: float = 10.0


    max_sleep_seconds: int = 3600
    idle_gap_seconds: int = 60
    poll_seconds: int = 20






    alarm_wake_on_time: bool = True



    embed_background: bool = True





    embed_during_calls: bool = True


    log_max_bytes: int = 20_000_000
    health_every_seconds: int = 600
    restarts_per_hour: int = 6

    stop_after_context: bool = False

    backup_every_hours: float = 24.0

    backup_dir: Optional[Path] = None


    turnover_prompt: str = (
        "[this context is ending. your reply to this, if it has text and no action other "
        "than a pause or an alarm, is saved as the next journal entry.]"
    )

    thinking_stop_line: str = "[thinking was stopped here by the harness]"


    owner_label: str = "Owner"

    search_sites: list[str] = field(default_factory=list)

    web_user_agent: str = ""





    shown_timezone: str = LOCAL_ZONE









    line_role: str = "system"






    mail_delivery: str = "notice"














    door: str = ""



    post_notice: bool = True





    post_setup: str = "start"

    post_first_message_help: bool = True


    post_arrival_once: bool = False










    mail_with_results: bool = True




    gate_after_crossing: bool = True


    watch_says_messages: bool = True





    post_relist: bool = True



    post_list_says_read: bool = True

    post_safe_send: bool = True



    send_files: bool = True




    desktop_action_words: bool = True






    arguments_read_strictly: bool = True

    @property
    def external_inference(self) -> bool:
        return self.inference in ("openai", "openai-vision") or self.cloud

    @property
    def cloud(self) -> bool:
        return self.inference in ("cloud", "cloud-vision")

    @property
    def supports_images(self) -> bool:
        if self.external_inference:
            return self.inference in ("openai-vision", "cloud-vision")
        return self.vision_file is not None

    @property
    def mailbox(self) -> bool:
        """Whether the life has the mailbox (send_mail, read_mail): door "mailbox"."""
        return self.door == "mailbox"

    @property
    def mail_direct(self) -> bool:
        """Whether a message itself is put before the model, not a count of those unread."""
        return self.mailbox and self.mail_delivery != "notice"

    @property
    def takes_files(self) -> bool:
        """Whether files that come with a message can be put on the model's machine: by the
        harness's own account there."""
        return (
            (self.world == "vm" and bool(self.vm_harness_user) or self.world == "sandbox")
            and self.door in ("app", "mailbox")
        )

    @property
    def sends_files(self) -> bool:
        return self.send_files and self.takes_files

    @property
    def post_program(self) -> bool:
        """Whether the door is the program post on the model's machine: door "app"."""
        return self.door == "app"

    def _resolve_defaults(self) -> None:
        if self.door == "":
            self.door = "app" if self.world == "vm" else "mailbox"
        if self.contexts_unsaid:

            self.contexts_unsaid = second(self) and self.carry == "thinking"
            self.quiet_rollover = self.quiet_rollover or self.contexts_unsaid
        limit = self.shell_max_timeout_seconds
        default = self.shell_timeout_seconds
        if self.background_tools:
            if limit is None:
                limit = COMMAND_LIMIT_SECONDS
            limit = max(1, min(limit, COMMAND_LIMIT_SECONDS))
            default = limit if default is None else max(1, min(default, limit))
        self.shell_max_timeout_seconds = 3600 if limit is None else limit
        self.shell_timeout_seconds = 120 if default is None else default

    def __post_init__(self) -> None:
        self._resolve_defaults()
        self._check_world()
        self._check_context()
        self._check_limits()
        if self.voluntary_handover and not self.quiet_rollover:
            raise ValueError("voluntary_handover requires quiet_rollover")
        if self.quiet_rollover and not (second(self) and self.carry == "thinking"):
            raise ValueError(
                "quiet_rollover needs description_2 with short_wording, new_names, "
                'handover = "staged" and carry = "thinking"'
            )

    def _check_world(self) -> None:
        if self.world not in WORLDS:
            raise ValueError(
                f"world must be one of {', '.join(map(repr, WORLDS))}; it is {self.world!r}"
            )
        if self.door not in DOORS:
            raise ValueError(
                f"door must be one of {', '.join(map(repr, DOORS))}; it is {self.door!r}"
            )
        if self.post_setup not in POST_SETUPS:
            raise ValueError(
                f"post_setup must be one of {', '.join(map(repr, POST_SETUPS))}; "
                f"it is {self.post_setup!r}"
            )
        if self.post_program and self.post_setup == "first_message" and not self.post_notice:
            raise ValueError(
                'post_setup = "first_message" needs post_notice = true: with '
                "nothing on the model's machine until the first message and no line saying "
                "one came, the model would never learn the door is there"
            )
        if self.post_program and self.world != "vm":
            raise ValueError(
                'door = "app" needs a life with the model\'s machine (world = "vm"): '
                "the program post and ~/Post are on the model's machine; this life has "
                'none. Give door = "mailbox" (or "none") instead'
            )
        if self.carry not in CARRY:
            raise ValueError(
                f"carry must be one of {', '.join(map(repr, CARRY))}; it is {self.carry!r}"
            )
        if self.mail_delivery not in MAIL_DELIVERIES:
            raise ValueError(
                f"mail_delivery must be one of "
                f"{', '.join(map(repr, MAIL_DELIVERIES))}; it is {self.mail_delivery!r}"
            )
        if self.line_role not in LINE_ROLES:
            raise ValueError(
                f"line_role must be one of {', '.join(map(repr, LINE_ROLES))}; "
                f"it is {self.line_role!r}"
            )
        if zone_problem(self.shown_timezone):
            raise ValueError(zone_problem(self.shown_timezone))

    def _check_context(self) -> None:
        if self.mail_state_line not in ("off", "counts", "last_sent"):
            raise ValueError(
                f"mail_state_line must be 'off', 'counts' or 'last_sent'; it is "
                f"{self.mail_state_line!r}"
            )
        if self.handover not in HANDOVERS:
            raise ValueError(
                f"handover must be one of {', '.join(map(repr, HANDOVERS))}; "
                f"it is {self.handover!r}"
            )
        if self.handover_gate_replies < 0 or self.handover_reserve_tokens < 0:
            raise ValueError("handover_gate_replies and handover_reserve_tokens must be 0 or more")
        if self.end_tool_calls not in (1, 2):
            raise ValueError(f"end_tool_calls must be 1 or 2; it is {self.end_tool_calls!r}")

    def _check_limits(self) -> None:
        if (
            min(
                self.carry_mail_hours,
                self.carry_mail_messages,
                self.carry_mail_chars,
                self.carry_actions_chars,
                self.carry_action_line_chars,
                self.carry_reads_chars,
            )
            < 0
        ):
            raise ValueError(
                "carry_mail_hours, carry_mail_messages, carry_mail_chars, "
                "carry_actions_chars and carry_action_line_chars must be 0 or more"
            )
        if not MIN_CARRY_SHARE <= self.carry_pool_share <= MAX_CARRY_SHARE:
            raise ValueError(
                "carry_pool_share must be from 0.10 to 0.25 (the share of the usable "
                "context the harness's carried parts may take with carry_pool)"
            )
        if (
            min(
                self.watch_max,
                self.watch_min_interval_seconds,
                self.watch_run_seconds,
                self.watch_lifetime_seconds,
                self.watch_failures,
                self.watch_label_chars,
                self.watch_command_chars,
            )
            < 1
            or self.watch_floor_seconds < 0
            or self.watch_max_interval_seconds < self.watch_min_interval_seconds
        ):
            raise ValueError(
                "the watch_ limits must be 1 or more (watch_floor_seconds 0 or "
                "more), and the longest interval no shorter than the shortest"
            )


        if self.page_skip_header:
            raise ValueError(
                "page_skip_header must be false: what read_page shows does not "
                "use it yet (world/outline.py shown_skipping is not called), so "
                "true would change nothing"
            )
        if not _NOTES_FILE.fullmatch(self.notes_path):
            raise ValueError(
                f"notes_path must be the full path of a file under /memory, such "
                f"as {NOTES_PATH}; it is {self.notes_path!r}"
            )
        if not self.model_state_save_seconds > 0:
            raise ValueError(
                f"model_state_save_seconds must be more than 0; it is "
                f"{self.model_state_save_seconds!r}"
            )
        if self.image_max_tokens is not None and self.screenshot_tokens < self.image_max_tokens:
            raise ValueError(
                f"screenshot_tokens ({self.screenshot_tokens}) must not be less than "
                f"image_max_tokens ({self.image_max_tokens}): a picture would cost "
                f"more than the harness counts"
            )

    def harness_account_problem(self) -> str:
        """(Settings.vm_harness_user) What keeps the harness from logging in with its own account
        on the model's machine, as one plain line; "" when nothing does (or there is no such
        account). Checked where the model's world is made at a start (world_tools.for_life),
        never in life_settings, which every stop path reads: a key file gone must not keep a
        life from being stopped."""
        if self.vm_harness_user:
            if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", self.vm_harness_user):
                return (f"vm_harness_user must be the name of the harness's own account on the "
                        f"model's machine (letters, digits, _ and -); it is {self.vm_harness_user!r}")
            if self.vm_harness_user in (self.vm_user, "root"):
                return (f"vm_harness_user ({self.vm_harness_user}) must be an account of the "
                        f"harness's own, neither vm_user nor root")
            if self.vm_harness_key_file is None or not self.vm_harness_key_file.is_file():
                return (f"vm_harness_key_file: there is no key file at "
                        f"{self.vm_harness_key_file or '(not set)'}; it is the key the harness's "
                        f"own account ({self.vm_harness_user}) logs in to the model's machine with "
                        f"(vm\\README.txt: the harness's own account), or set "
                        f"vm_harness_user = \"\" to log in only as {self.vm_user}, as before")
            if self.vm_key_file is not None and \
                    os.path.normcase(os.path.abspath(self.vm_harness_key_file)) == \
                    os.path.normcase(os.path.abspath(self.vm_key_file)):
                return ("vm_harness_key_file must be a key of its own, not vm_key_file: each "
                        "account has its own key")
            if not re.fullmatch(r"[0-9]+(\.[0-9]+){3}:[0-9]+", self.proxy_address):
                return (f"vm_proxy must name the proxy's port by its IPv4 address, as "
                        f"http://127.0.0.1:3128, where the harness has its own account: who holds "
                        f"that port is looked at before each fetch; it is {self.vm_proxy!r}")
        return ""

    def vm_problem(self) -> str:
        """What keeps the harness from reaching the model's machine, as one plain line for
        the person at the console; "" when nothing does. The control socket file
        itself exists only while the machine runs, so only its folder is checked."""
        if not self.vm_host or not self.vm_user:
            return "vm_host and vm_user must say where the harness logs in to the model's machine"
        if self.vm_key_file is None or not self.vm_key_file.is_file():
            return (f"vm_key_file: there is no key file at {self.vm_key_file or '(not set)'}; "
                    f"it is the key the harness logs in to the model's machine with")
        if self.vm_known_hosts is None or not self.vm_known_hosts.is_file():

            return (f"vm_known_hosts: there is no file at {self.vm_known_hosts or '(not set)'}; "
                    f"it holds the model's machine's key, which ssh checks it against")
        if not self.vm_qmp_address or not os.path.isabs(self.vm_qmp_address):
            return (f"vm_qmp_address must be the full path of QEMU's control socket file, "
                    f"never a network address; it is {self.vm_qmp_address!r}")
        if not Path(self.vm_qmp_address).parent.is_dir():
            return (f"vm_qmp_address: there is no folder {Path(self.vm_qmp_address).parent} "
                    f"for QEMU's control socket")
        if not _PROXY.fullmatch(self.vm_proxy):
            return (f"vm_proxy must be the proxy in the model's machine as http://host:port; "
                    f"it is {self.vm_proxy!r}")
        return ""

    @property
    def proxy_address(self) -> str:
        """The proxy as host:port, the way the model finds it on the model's machine."""
        match = _PROXY.fullmatch(self.vm_proxy)
        return f"{match.group(1)}:{match.group(2)}" if match else self.vm_proxy

    @property
    def moe_layers_in_ram(self) -> int:
        """-ncmoe for the server: the setting, or the measured value for this PC."""
        if self.cpu_moe_layers is not None:
            return self.cpu_moe_layers
        return (CPU_MOE_LAYERS_WITH_VISION if self.vision_file is not None
                else CPU_MOE_LAYERS_WITHOUT_VISION)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "life.db"

    @property
    def vectors_path(self) -> Path:
        """The similarity vectors, kept in a file the database can always rebuild."""
        return self.data_dir / "vectors" / f"{re.sub(r'[^A-Za-z0-9.-]+', '_', self.embedding_model)}.f16"

    def reserve_floor(self) -> int:
        """The most a context may hold before its last reply (handover "staged"): no reply and
        no result before it may take the room kept for it (handover_reserve_tokens and
        context_safety_tokens), and it is reply_room above last_reply_at."""
        return self.last_reply_at() + self.reply_room()

    def reply_room(self) -> int:
        """What any reply but the last has at least. Nothing warns of the end with
        contexts_unsaid, so a reply must still fit whole there."""
        if self.contexts_unsaid:
            return max(self.min_reply_tokens, WHOLE_REPLY_TOKENS)
        return self.min_reply_tokens

    def last_reply_at(self) -> int:
        """Past this size a context's last reply is asked for: less than reply_room
        would be left for any other reply. With last_reply_whole_thousand, rounded down to a
        whole thousand, so the size the model is told is exact."""
        at = (self.context_tokens - self.context_safety_tokens - self.handover_reserve_tokens
              - self.reply_room())
        return at // 1000 * 1000 if self.last_reply_whole_thousand else at

    @property
    def journal_dir(self) -> Path:
        """The folder of the model's copies, on the host, for a memory-only life (journal.folder_of)."""
        return self.world_dir / folder_of(self.new_names).lstrip("/")



    @property
    def mail_in_dir(self) -> Path:
        return self.data_dir / "mailbox" / "in"

    @property
    def mail_out_dir(self) -> Path:
        return self.data_dir / "mailbox" / "out"

    @property
    def control_dir(self) -> Path:
        return self.data_dir / "control"

    @property
    def mirror_dir(self) -> Path:
        return self.data_dir / "archive-copy"

    @property
    def screens_dir(self) -> Path:
        return self.data_dir / "screens"

    @property
    def mail_pictures_dir(self) -> Path:
        """The pictures that came with messages from the owner, kept once delivered."""
        return self.data_dir / "mail-pictures"

    @property
    def owner_log_path(self) -> Path:
        return self.data_dir / "owner-log.jsonl"

    @property
    def host_log_path(self) -> Path:
        """Details the model must not see (host paths, error texts of the host's own
        programs); the model's archive keeps only the plain fact."""
        return self.data_dir / "harness-log.txt"

    @property
    def server_log_path(self) -> Path:
        return self.data_dir / ("strata-server.log" if self.strata_config else "llama-server.log")

    @property
    def backups_path(self) -> Path:
        """Where the daily copies of life.db and /memory go (`backup.py`): with
        `backup_dir` set, a folder of this life's own in it (named as its life folder,
        and marked with its data folder: backup._own_folder), so lives sharing one
        backup_dir never mix their copies. Else the folder the application gave this run
        (backup_places.py), if it did."""
        if self.backup_dir is None:
            return backup_places.folder_of(self.data_dir) or self.data_dir / "backups"
        return self.backup_dir / (self.data_dir.resolve().parent.name or "life")

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "harness.lock"

    def make_dirs(self) -> None:
        """Make the folders. Refuses any layout in which the model's disk and the host's
        folders meet (the same folder, one inside the other, or joined by a link):
        the model could then reach the archive, or put a file in the mailbox as the owner."""


        check_guard_window(self.guard_window_words)
        if not self.poll_seconds > 0:
            raise ValueError("poll_seconds must be more than 0")


        parts = self.notes_path.split("/")[2:]
        if self.world == "none" and os.name == "nt":
            parts = [part.rstrip(".").lower() for part in parts]
        if any(part in {"", ".", ".."} for part in parts) or (
            f"/memory/{parts[0]}" in (OLD_FOLDER, SAVED.folder)
        ):
            raise ValueError(
                "notes_path must name a file outside the journal folders without dot segments"
            )
        _apart(self.data_dir, self.world_dir)
        host = (self.data_dir, self.mail_in_dir, self.mail_out_dir, self.control_dir,
                self.mirror_dir, self.screens_dir, self.mail_pictures_dir)
        his = (self.world_dir / "home", self.journal_dir)
        for p in host + his:
            p.mkdir(parents=True, exist_ok=True)

        for p in host:
            _apart(p, self.world_dir)
        for p in his:
            _apart(self.data_dir, p)


class StopDefaults(Settings):
    """Default paths for stopping when the settings could not be read.

    Only the saved settings can then establish which stop record to use.
    """

    def __init__(self, folder: Path):
        super().__init__(
            data_dir=folder / "data", world_dir=folder / "world", stop_record_kind=False
        )


def check_guard_window(words: int) -> None:
    if words < 1:
        raise ValueError("guard_window_words must be at least 1")


def _apart(host: Path, world: Path) -> None:
    """Raise unless the two folders are really apart, links followed."""
    h, w = host.resolve(), world.resolve()
    if h == w or w in h.parents or h in w.parents:
        raise ValueError(f"{host} and {world} overlap: the host's folders must be outside "
                         f"the model's reach, and the model's disk outside the host's folders")



def has_messages(s: Settings) -> bool:
    """Whether messages pass between the model and the outside at all (door "app" or "mailbox")."""
    return s.door in ("app", "mailbox")


def message_ends_waits(s: Settings) -> bool:
    """Whether a message that arrives ends a pause or a watch's wait early: with the mailbox,
    and with door "app" where its notice is on (Settings.post_notice)."""
    return s.mailbox or (s.post_program and s.post_notice)
