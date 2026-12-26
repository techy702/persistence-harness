"""One life as a folder on the host:

    <life folder>/
        life.toml   the settings of this life that differ from harness/config.py
        data/       the harness's side: archive, mailbox, switches, archive copy,
                    screenshots, logs. Never the model's.
        world/      the model's files (notes file, journal copies) when the model has no machine
                    of the model's own; with a virtual machine they are on its disk instead.

A lock in data/ lets only one harness at a time run the life."""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import math
import os
import sqlite3
import sys
import time
import tomllib
import typing
from dataclasses import fields
from pathlib import Path
from typing import IO, Any, Optional

from . import context_limits, fixture_targets, place
from .config import (
    CONTEXT_BOUND,
    CONTEXT_SETTINGS,
    EARLIER_DEFAULTS,
    LONGEST_PAUSE,
    OLD_DOOR_KEYS,
    RETIRED_RECALL_KEYS,
    TAKEN_UP,
    Settings,
    door_of_old,
    from_record,
    recordable,
)
from .machine_profile import MachineProfile
from .tool_policy import ToolPolicy

LIFE_FILE = "life.toml"
OPENING_FILE = "owner-opening.txt"


NEXT_CONTEXT = "from_next_context"



BEGUN_WITH = "begun_with"



CONTEXT_RESIZE = "context_resize"
_LEFT = ("ctx", "from", "swap", "names")

_NEVER_LEFT_OUT = ("cloud_connection", "engine_sha256", "strata_sha256")
NAMES_MODEL = (
    *(*_NEVER_LEFT_OUT, "inference", "model", "server_url"),
    *("server_program", "model_file", "vision_file", "lora_file"),
)
_SET_BY_FOLDER = ("data_dir", "world_dir", "opening_text")

_RENAMED = {"display_timezone": "shown_timezone",

            "wake_when": "set_watch"}
_TYPE_WORDS = {str: "text in quotes", int: "a whole number", float: "a number",
               bool: "true or false", Path: "a path in quotes", list: "a list of texts",
               dict: "a table"}


class LifeError(Exception):
    """The life folder cannot be used as it is; the message says what to do."""


def target_path(path: Path, *, data: bool = False, publication_only: bool = False) -> Path:
    try:
        return fixture_targets.storage_path(path, data=data, publication_only=publication_only)
    except (OSError, RuntimeError, ValueError) as error:
        raise LifeError(f"Unverified life storage ({error})") from None


def target_settings(folder: Path, *, for_start: bool = False, reach: bool = True) -> Settings:
    """Check reserved test targets before probing machine paths. Emergency
    reads and creation of an empty settings template still use life_settings."""
    resolved = target_path(folder)
    check = fixture_targets.verify_machine if fixture_targets.disposable_life(resolved) else None
    return life_settings(resolved, check_target=check, for_start=for_start, reach=reach)


def _settings_file(path: Path, *, direct: bool, for_start: bool = False) -> dict:
    if direct:
        try:
            fixture_targets.direct(path)
        except (OSError, RuntimeError, ValueError) as error:
            raise LifeError(f"Unverified test settings ({error})") from None
    if not path.is_file():
        raise LifeError(
            f"There is no life in {path.parent} (no {LIFE_FILE} there). To make one: "
            f"python -m harness.run --life {path.parent} --new"
        )
    try:
        raw = path.read_bytes()
        values = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise LifeError(f"{path} could not be read: {e}") from None
    if for_start and (
        "strata_config" in values
        or "strata_sha256" in values
        or Path(str(values.get("server_program", ""))).name.lower() == "python.exe"
    ):
        from .run_selection import SelectionIncompatible, _binding

        try:
            bound = _binding(raw)[0] is not None
        except SelectionIncompatible as error:
            raise LifeError("Invalid Strata model selection.") from error
        if bound != bool(values.get("strata_sha256")) or (
            bound and (not values.get("lock_settings") or values.get("inference") != "managed")
        ):
            raise LifeError("The Strata model selection is incomplete.")
    return values


class OpeningTooLong(LifeError):
    """The words are for the owner."""


def _opening_digest(values: dict, for_start: bool) -> str:
    if "opening_sha256" not in values:
        return ""
    digest = values.pop("opening_sha256")
    if (
        type(digest) is str
        and len(digest) == hashlib.sha256().digest_size * 2
        and all(c in "0123456789abcdef" for c in digest)
    ):
        return digest
    if for_start:
        raise LifeError("Invalid opening digest.")
    return ""


def _profile_overrides(values: dict, for_start: bool) -> dict:
    """A bad profile must prevent startup without blocking stop paths."""
    later = values.get(NEXT_CONTEXT)
    overrides = {"opening_sha256": _opening_digest(values, for_start)}
    for key, kind in (("tool_policy", ToolPolicy), ("machine_profile", MachineProfile)):
        if for_start and isinstance(later, dict) and key in later:
            raise LifeError(f"{key} must be set at the top level before first start.")
        if key in values:
            try:
                overrides[key] = kind.from_table(values.pop(key))
            except ValueError as error:
                if for_start:
                    raise LifeError(str(error)) from None
    return overrides


def life_settings(
    folder: Path, *, check_target=None, for_start: bool = False, reach: bool = True
) -> Settings:
    """The settings of the life in `folder`: the defaults, with life.toml over them. A
    setting whose default has changed (EARLIER_DEFAULTS) and that life.toml does not name
    keeps the value the life began with (`begun_with`). `reach` False: only to show the run, also
    when its machine's keys or folder are gone."""
    folder = Path(folder).resolve()
    path = folder / LIFE_FILE
    values = _settings_file(path, direct=check_target is not None, for_start=for_start)
    known = {f.name for f in fields(Settings)} - set(_SET_BY_FOLDER)
    hints = typing.get_type_hints(Settings)
    overrides = _profile_overrides(values, for_start)



    if NEXT_CONTEXT in values:
        overrides[NEXT_CONTEXT] = values.pop(NEXT_CONTEXT)
    for key, value in values.items():
        key = _RENAMED.get(key, key)
        if key in _SET_BY_FOLDER:
            raise LifeError(f"{path}: {key} is set by the life folder itself; take it out")
        if key in OLD_DOOR_KEYS:

            overrides[key] = _value(path, key, value, bool, folder)
            continue
        if key in RETIRED_RECALL_KEYS:
            continue
        if key not in known:
            raise LifeError(f"{path}: there is no setting named {key!r}")
        overrides[key] = _value(path, key, value, hints[key], folder)
    try:
        overrides = door_of_old(overrides)
        if check_target:
            check_target(folder, overrides)
    except (OSError, RuntimeError, ValueError) as e:
        raise LifeError(f"{path}: {e}") from None
    began = begun_with(
        folder / "data" / "life.db", locking=for_start and overrides.get("lock_settings", False)
    )
    began = _with_change(began, began.pop(CONTEXT_RESIZE, None), overrides)
    overrides = _resolved_settings(overrides, began, for_start=for_start)
    try:
        s = Settings(data_dir=folder / "data", world_dir=folder / "world", **overrides)
    except ValueError as e:
        raise LifeError(f"{path}: {e}") from None
    if for_start:
        _names_its_own(values, s)
        _load_opening(s)
        _settings_lock(s, began or None)
    problem = s.vm_problem() if s.world == "vm" and (reach or for_start) else ""
    if problem:
        raise LifeError(f"{path}: the model's machine cannot be reached as set out: {problem}")
    return s




_MODEL_KEYS = ("inference", "server_url", "model", "context_tokens")
_ENGINE_KEYS = ("server_program", "model_file", "vision_file", "lora_file")
_LLAMA_KEYS = ("server_args", "cpu_moe_layers")
_MACHINE_KEYS = (
    *("vm_port", "vm_key_file", "vm_harness_key_file", "vm_known_hosts", "vm_qmp_address"),
)


def _names_its_own(values: dict, s: Settings) -> None:
    if not place.INSTALLED:
        return
    needed = [*_MODEL_KEYS]
    if s.inference == "managed":
        needed += [*_ENGINE_KEYS, *(_LLAMA_KEYS if s.strata_config is None else ())]
    if s.world == "vm":
        needed += _MACHINE_KEYS
    if missing := [key for key in needed if key not in values]:
        raise LifeError(
            "This run does not say which model it uses and how, so it is not started. Make a "
            "new run in Settings, Run Management, and choose the model there. (Missing in "
            f"{LIFE_FILE}: {', '.join(missing)}.)"
        )


def _resolved_settings(overrides: dict, began: dict, *, for_start: bool) -> dict:
    values = {
        **from_record({k: v for k, v in began.items() if k in EARLIER_DEFAULTS}),
        **context_limits.resolve(overrides, began, Settings.context_tokens),
    }


    if "voluntary_handover" in began and not (for_start and SETTINGS_LOCK in began):
        values["voluntary_handover"] = began["voluntary_handover"]
    return values


def model_named(settings: dict, written) -> dict:
    """Which model these settings name, as far as the settings file does (`written`: its names)."""
    names = [name for name in NAMES_MODEL if name in _NEVER_LEFT_OUT or name in written]
    return {name: str(settings.get(name) or "") for name in names}


def _taken_up(change: Any, now: dict) -> bool:
    """Whether the settings file has what the owner chose. Broken off before that was written, it is
    as if it had not been asked for."""
    if not isinstance(change, dict) or not isinstance(plan := change.get("plan"), dict):
        return False
    named = change.get("model") or {}
    return plan.get("context_tokens") == now.get("context_tokens") and all(
        str(now.get(name) or "") == value for name, value in named.items()
    )


def change_in_force(change: Any, now: dict) -> dict | None:
    """What a run with these settings still has to take up of the owner's change: {"ctx", "from"}
    and for another model "swap" and "names". One that was broken off leaves the one before it."""
    if not isinstance(change, dict):
        return None
    if "plan" not in change:
        return change
    if not _taken_up(change, now):
        return change.get("was")
    return {name: change[name] for name in _LEFT if name in change}


def _with_change(began: dict, change: Any, now: dict) -> dict:
    """What the run began with, and the size or the model its owner has given it since."""
    if not _taken_up(change, now):
        return began
    lock = {SETTINGS_LOCK: change[SETTINGS_LOCK]} if SETTINGS_LOCK in change else {}
    return {**began, **change.get("begun", {}), "context_plan": change["plan"], **lock}


def begun_with(db_path: Path, *, locking: bool = False) -> dict:
    """The values of the settings in EARLIER_DEFAULTS the life in this database began with
    (read only): as recorded at its first start; for a life that began before they were
    recorded (it has a context and no record), EARLIER_DEFAULTS, the defaults it ran
    with; {} for a life not begun yet."""
    db_path = _BEGUN_FROM.get() or db_path
    if not Path(db_path).is_file():
        return {}
    try:
        db = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            row = db.execute("SELECT value FROM state WHERE key=?", (BEGUN_WITH,)).fetchone()
            if row is not None:



                recorded = json.loads(row[0])
                try:
                    recorded = door_of_old(recorded)
                except ValueError:
                    recorded = {k: v for k, v in recorded.items() if k not in OLD_DOOR_KEYS}
                resize = db.execute(
                    "SELECT value FROM state WHERE key=?", (CONTEXT_RESIZE,)
                ).fetchone()
                pending = {CONTEXT_RESIZE: json.loads(resize[0])} if resize else {}
                return {**EARLIER_DEFAULTS, **recorded, **pending}
            if locking:
                _require_empty_archive(db)
            begun = db.execute("SELECT 1 FROM contexts LIMIT 1").fetchone() is not None
        finally:
            db.close()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return {}
        raise LifeError(_UNREAD_BEGUN.format(db=db_path, e=e)) from None
    except sqlite3.Error as e:
        raise LifeError(_UNREAD_BEGUN.format(db=db_path, e=e)) from None
    return dict(EARLIER_DEFAULTS) if begun else {}




NOT_STARTED = "nothing was started. Try again once it can be read."
_UNREAD_BEGUN = ("{db} could not be read to find the settings this life began with ({e}); "
                 + NOT_STARTED)




_BEGUN_FROM: contextvars.ContextVar[Optional[Path]] = contextvars.ContextVar("begun_from",
                                                                             default=None)


def life_settings_from_copy(folder: Path, db_copy: Path) -> Settings:
    """life_settings, for a reader that must write nothing in the life's folder (the trials'
    recall-replay): the settings from its life.toml, and the values it began with read from
    `db_copy`, a copy of its database made elsewhere. (A read of the life's own database,
    even read-only, can leave life.db-wal and life.db-shm beside it.)"""
    token = _BEGUN_FROM.set(Path(db_copy))
    try:
        return target_settings(folder)
    finally:
        _BEGUN_FROM.reset(token)


def lock_held(path: Path) -> bool:
    """harness_running, for a reader that must change nothing in the life's folder (the
    trials' moment and recall-replay): the lock file is only opened for reading, never
    made or written, so this works in a folder of read-only files too; no lock file, no
    harness."""
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return False
    with f:
        return not _free(f)


def _load_opening(s: Settings) -> None:
    """Validate before starting, never while reading settings to stop."""
    from .carry import start_ceiling
    from .naming import second
    from .prompt_library import TEXT_BYTES, PromptError, import_text
    from .world.clean import defuse_special_tokens

    path = s.data_dir.parent / OPENING_FILE
    try:
        if not fixture_targets.direct(path, optional=not s.opening_sha256):
            return
        if not s.lock_settings or not s.opening_sha256 or not second(s) or not path.is_file():
            raise LifeError("A saved opening requires a locked second description and digest.")
        if s.instructions_only:
            raise LifeError("A saved opening is incompatible with instructions_only.")
        with path.open("rb") as source:
            raw = source.read(TEXT_BYTES + 1)
        if hashlib.sha256(raw).hexdigest() != s.opening_sha256:
            raise LifeError("The saved opening does not match its digest.")
        s.opening_text = import_text(raw)
        if defuse_special_tokens(s.opening_text)[1]:
            raise LifeError("The saved opening contains reserved control markers.")
    except (OSError, RuntimeError, ValueError, PromptError):
        raise LifeError("The saved opening is invalid or unavailable.") from None

    budget = start_ceiling(s, 0, 0)
    if budget["all"] + s.min_reply_tokens + len(raw) >= budget["usable"]:
        raise OpeningTooLong(
            "This prompt is too long for this context size. Shorten it, or choose a larger context."
        )


SETTINGS_LOCK = "settings_lock"


FREE = frozenset((LONGEST_PAUSE, "machine_cpus", "machine_memory_mb"))

_LOCKED_WHERE_ON = ("context_size_hidden", "contexts_unsaid", "history_as_sent")
_EXPERIMENT = (
    "lock_settings",
    "model",
    "inference",
    "server_url",
    "server_program",
    "model_file",
    "vision_file",
    "server_args",
    "cpu_moe_layers",
    "chat_template_file",
    "image_max_tokens",
    "lora_file",
    "lora_scale",
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "repeat_penalty",
    "seed",
    "template_kwargs",
    "thinking_level",
    "keep_thinking",
    "thinking_end_checked",
    "thinking_stop_line",
    "thought_repeats_left_out",
    "max_output_tokens",
    "new_names",
    "short_wording",
    "description_2",
    "short_opening",
    "instructions_only",
    "plainer_wording",
    "wording_fixes",
    "world",
    "door",
    "post_setup",
    "post_notice",
    "post_first_message_help",
    "post_arrival_once",
    "post_relist",
    "post_list_says_read",
    "post_safe_send",
    "mail_delivery",
    "mail_with_results",
    "result_events",
    "due_alarms_only",
    "max_sleep_seconds",
    "auto_context",
    "handover",
    "quiet_rollover",
    "voluntary_handover",
    "turnover_prompt",
    "handover_gate_replies",
    "backstop_margin_tokens",
    "last_reply_whole_thousand",
    "turnover_before_sleep_over_seconds",
    "carry",
    "carry_mail",
    "carry_last_actions",
    "carry_reads",
    "carry_pool",
    "carry_pool_share",
    "carry_runs",
    "gate_after_crossing",
)


def _file_digest(path: Path, name: str) -> str:
    try:
        if path.is_file():
            with path.open("rb") as source:
                return hashlib.file_digest(source, "sha256").hexdigest()
    except (OSError, ValueError):
        pass
    raise LifeError(f"Cannot read {name} for the settings lock.")


def _strata_digest(path: Path | None, pin: str) -> str | None:
    if not pin:
        return _file_digest(path, "strata_config") if path else None
    try:
        if path and path.is_absolute() and not path.drive.startswith("\\"):
            fixture_targets.direct(path)
            if _file_digest(path, "strata_config") == pin:
                return pin
    except (OSError, RuntimeError, ValueError):
        pass
    raise LifeError("The selected Strata profile is unavailable or changed.")


def _locked_values(s: Settings) -> dict:
    """Keep limits readable. Fingerprint free text, paths and arbitrary engine options."""
    from . import describe

    values = context_limits.snapshot(s)
    values["version"] = 2 if s.tool_policy.rules else 1
    if s.tool_policy.rules:
        values["tool_policy"] = dict(s.tool_policy.rules)
    if s.machine_profile is not None:
        values["version"] = 3
        values["machine_cpus"] = s.machine_profile.cpus
        values["machine_memory_mb"] = s.machine_profile.memory_mb

    template = describe.template_of(s)
    values["description_template"] = _file_digest(template, "description_template")

    values["strata_config"] = _strata_digest(s.strata_config, s.strata_sha256)
    if s.opening_sha256:
        values["opening_sha256"] = s.opening_sha256
    if s.engine_sha256:
        values["engine_sha256"] = s.engine_sha256
    if s.cloud_connection:
        values["cloud_connection"] = s.cloud_connection
    for key in (*_EXPERIMENT, *(key for key in _LOCKED_WHERE_ON if getattr(s, key))):
        value = getattr(s, key)
        if isinstance(value, float) and not math.isfinite(value):
            raise LifeError(f"Cannot lock setting {key}.")
        if isinstance(value, Path):

            for scope, root in (("run", s.data_dir.parent), ("package", Path(__file__).parent)):
                if value.is_relative_to(root):
                    value = [scope, value.relative_to(root).as_posix()]
                    break
            else:
                value = value.as_posix()
        if isinstance(value, (str, list, dict)):
            try:
                encoded = json.dumps(value, sort_keys=True, allow_nan=False)
            except (TypeError, ValueError, RecursionError):
                raise LifeError(f"Cannot lock setting {key}.") from None
            value = hashlib.sha256(encoded.encode()).hexdigest()
        values[key] = value
    return values


def _require_empty_archive(db) -> None:
    if db.execute("SELECT 1 FROM items LIMIT 1").fetchone():
        raise LifeError("Cannot enable lock_settings on an existing archive.")


def _check_locked_settings(s: Settings) -> None:
    if s.machine_profile is not None:
        if type(s.machine_profile) is not MachineProfile:
            raise LifeError("Invalid machine_profile.")
        if s.world != "vm" or s.lock_settings is not True:
            raise LifeError("machine_profile requires world = 'vm' and lock_settings = true.")
        try:
            s.machine_profile.validate()
        except ValueError as error:
            raise LifeError(str(error)) from None
    if type(s.tool_policy) is not ToolPolicy:
        raise LifeError("Invalid tool_policy.")
    if s.tool_policy.rules and not s.lock_settings:
        raise LifeError("tool_policy restrictions require lock_settings.")
    if s.opening_sha256 and (
        not s.lock_settings
        or s.opening_text is None
        or hashlib.sha256(s.opening_text.encode()).hexdigest() != s.opening_sha256
    ):
        raise LifeError("The saved opening has not been verified for startup.")


def _settings_lock(s: Settings, began: dict | None) -> dict:
    """Only a fresh profile can create a lock. Recheck any existing one even after opt-out."""
    _check_locked_settings(s)
    if began is None:
        return {SETTINGS_LOCK: _locked_values(s)} if s.lock_settings else {}
    if SETTINGS_LOCK not in began:
        if s.lock_settings:
            raise LifeError("lock_settings can only be enabled before the first start.")
        return {}
    saved = began[SETTINGS_LOCK]
    current = _locked_values(s)
    if not isinstance(saved, dict) or saved.keys() != current.keys():
        raise LifeError("The saved settings lock is incomplete or incompatible.")
    changed = [
        key
        for key, value in current.items()
        if key not in FREE and (type(value) is not type(saved[key]) or value != saved[key])
    ]
    if changed:
        raise LifeError("Settings changed since the first start: " + ", ".join(changed))
    return {}


def record_begun_with(s: Settings, store: Any) -> dict | None:
    """At a life's start: record the values of the settings in EARLIER_DEFAULTS it runs
    with, once, so that it keeps them when a default changes later. A life that began
    before this record existed has them recorded as it runs now (life_settings has
    already given it EARLIER_DEFAULTS for any its life.toml does not name)."""
    with store.tx():
        return _record_settings(s, store)


def _record_settings(s: Settings, store: Any) -> dict | None:
    raw = store.get(BEGUN_WITH)
    try:
        recorded = door_of_old(raw or {})
    except ValueError:
        recorded = {k: v for k, v in raw.items() if k not in OLD_DOOR_KEYS}
    resize = store.get(CONTEXT_RESIZE)
    sized = _taken_up(resize, vars(s))
    recorded = _with_change(recorded, resize, vars(s))



    begun = store.db.execute("SELECT 1 FROM contexts LIMIT 1").fetchone() is not None
    missing = {
        k: EARLIER_DEFAULTS[k] if begun else getattr(s, k)
        for k in EARLIER_DEFAULTS
        if k not in recorded
    }
    if s.auto_context and not begun and "context_plan" not in recorded:
        missing["context_plan"] = context_limits.snapshot(s)
    if raw is None and s.lock_settings:
        _require_empty_archive(store.db)
    missing.update(_settings_lock(s, recorded if raw is not None or begun else None))
    if sized:
        store.set(CONTEXT_RESIZE, change_in_force(resize, vars(s)))
    if missing or sized:
        store.set(BEGUN_WITH, {**recorded, **recordable(missing)})
    return recorded.get(SETTINGS_LOCK) or missing.get(SETTINGS_LOCK)





_NOT_FROM_NEXT = ("{path}: {key} cannot be set from the next context; only {bound} can be. "
                  "That is for a setting whose every effect is on the tool list the model is shown "
                  "and on what the model's own calls of those tools do, or only on how text not "
                  "the harness's own is written in the harness's lines, and whose switch at a "
                  "context's opening is built; {key} is not one of them. Take it out of "
                  "{table}; written at the top of life.toml instead, it acts from the next "
                  "start.")


def next_context_values(s: Settings) -> dict:
    """The settings life.toml names in its table `from_next_context`, checked and read as
    their types: {} when it names none. LifeError, saying what to put right, for a setting
    that does not exist, one not in config.CONTEXT_BOUND (_NOT_FROM_NEXT says why), or a value
    of the wrong type. Read where a harness is put together for the life (harness.run refuses
    to start the model then; build), never on a stop's path."""
    table = s.from_next_context
    if table is None or table == {}:
        return {}
    folder = Path(s.data_dir).parent
    path = folder / LIFE_FILE
    if not isinstance(table, dict):
        raise LifeError(f"{path}: {NEXT_CONTEXT} must be a table of settings, as in "
                        f"{NEXT_CONTEXT}.shell_relay = true; it is {table!r}")
    known = {f.name for f in fields(Settings)}
    hints = typing.get_type_hints(Settings)
    out = {}
    for key, value in table.items():
        key = _RENAMED.get(key, key)
        if key not in known or key == NEXT_CONTEXT:
            raise LifeError(f"{path}: there is no setting named {key!r} (in {NEXT_CONTEXT})")
        if key not in CONTEXT_BOUND:
            raise LifeError(_NOT_FROM_NEXT.format(path=path, key=key, table=NEXT_CONTEXT,
                                                  bound=", ".join(CONTEXT_BOUND)))
        out[key] = _value(path, f"{NEXT_CONTEXT}.{key}", value, hints[key], folder)
    return out


def settings_in_force(s: Settings, store: Any) -> dict:
    """The values of config.CONTEXT_BOUND in force now, set on `s` (as life_settings gave it:
    base, the top-level value or the one the life began with): the open context's own, as
    recorded at its opening (CONTEXT_SETTINGS + its number), whatever life.toml says now; for
    an open context with no record (opened by an earlier build), base, as before; with no
    context open, the next context's (from_next_context, else base). Returns the next
    context's values (`Harness.next_context`, taken up at the next opening:
    turnover._apply_next_context). LifeError as next_context_values."""
    wanted = next_context_values(s)
    open_no = store.get("context_no")
    record = store.get(f"{CONTEXT_SETTINGS}{open_no}") if open_no is not None else None
    record = record if isinstance(record, dict) else {}
    if open_no is not None and LONGEST_PAUSE not in record:

        lock = (store.get(BEGUN_WITH) or {}).get(SETTINGS_LOCK) or {}
        record = {**{k: lock[k] for k in (LONGEST_PAUSE,) if k in lock}, **record}
    upcoming = {}
    for key in TAKEN_UP:
        upcoming[key] = wanted.get(key, getattr(s, key))
        if open_no is None:
            setattr(s, key, upcoming[key])
        elif key in record:
            setattr(s, key, record[key])
    return upcoming


def longest_pause_now(s: Settings) -> int | None:
    """What life.toml says of it at this moment. None: it could not be read, or is no such value,
    and then what was in force stays."""
    try:
        with (Path(s.data_dir).parent / LIFE_FILE).open("rb") as file:
            value = tomllib.load(file).get(LONGEST_PAUSE)
    except (OSError, ValueError):
        return None
    return value if type(value) is int and value > 0 else None


def record_context_settings(s: Settings, store: Any) -> None:
    """The values of config.CONTEXT_BOUND in force (settings_in_force) recorded for the open
    context where it has none (a context opened by an earlier build): from then on that
    context keeps them, whatever life.toml is changed to, top level included, until the next
    opening. Nothing when no context is open (the opening records its own)."""
    open_no = store.get("context_no")
    if open_no is None:
        return
    key = f"{CONTEXT_SETTINGS}{open_no}"
    record = store.get(key)
    record = record if isinstance(record, dict) else {}
    missing = {k: getattr(s, k) for k in TAKEN_UP if k not in record}
    if missing:


        baseline = store.get(BEGUN_WITH) or {}
        changed = [
            k
            for k, v in missing.items()
            if k in CONTEXT_BOUND and v != baseline.get(k, EARLIER_DEFAULTS[k])
        ]
        if changed and sys.stderr is not None:
            with contextlib.suppress(OSError, ValueError):
                sys.stderr.write(
                    f"Warning: top-level settings ({', '.join(changed)}) differ from the "
                    "initial settings and apply to the open context now. "
                    "Their previous values in this context were not recorded.\n"
                )
        store.set(key, {**record, **missing})


def _value(path: Path, key: str, value: Any, hint: Any, folder: Path) -> Any:
    """A value from the file, checked against the setting's type. Relative
    paths are read from the life folder; "" for an optional setting means none."""
    args = typing.get_args(hint)
    if type(None) in args:
        if value == "":
            return None
        hint = next(a for a in args if a is not type(None))
    kind = typing.get_origin(hint) or hint
    if not _fits(value, kind):
        raise LifeError(f"{path}: {key} must be {_TYPE_WORDS.get(kind, kind.__name__)}; "
                        f"it is {value!r}")
    if kind is Path:
        return folder / value if not Path(value).is_absolute() else Path(value)
    return float(value) if kind is float else value


def _fits(value: Any, kind: type) -> bool:
    if isinstance(value, bool):
        return kind is bool
    if kind is Path:
        return isinstance(value, str)
    if kind is float:
        return isinstance(value, (int, float))
    if kind is list:
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    return isinstance(value, kind)





_SHOWN = [
    (
        "experiment",
        [
            (
                "lock_settings",
                "freeze model, sampling, opening, communication and context at first start",
            ),
        ],
    ),
    (
        "context sizing",
        [
            ("context_tokens", "use the loaded window size reported by your server"),
            ("auto_context", "size history and rollover automatically for each fresh run"),
            ("compact_repeats", "group equivalent consecutive waits in rollover history"),
        ],
    ),
    (
        "the model's world",
        [
            (
                "world",
                '"none": only the memory, pause, alarm and mail tools; "vm": the model\'s own '
                "virtual machine too, with shell, web_search, read_page and desktop; "
                '"sandbox": on macOS, a confined computer of its own, with no virtual machine',
            ),
            ("vm_host", 'for world "vm": where the harness reaches the model\'s machine with ssh'),
            ("vm_port", "the ssh port"),
            ("vm_user", "the user the harness logs in as"),
            ("vm_key_file", "the private key it logs in with"),
            ("vm_known_hosts", "a known_hosts file holding the model's machine's key"),
            (
                "vm_harness_user",
                'the harness\'s own account there, for its own commands ("": none, '
                "all as vm_user, after its ~/.bashrc)",
            ),
            ("vm_harness_key_file", "the private key of that account (not vm_key_file)"),
            (
                "vm_qmp_address",
                "QEMU's control socket for the screen, pointer and keyboard: the "
                "path of a Unix socket file, never a network address",
            ),
            ("vm_proxy", "the proxy inside the model's machine that all web fetches go through"),
            ("ssh_program", "the ssh used to reach it (Windows' own)"),
            (
                "door",
                '"" (the default): "app" with the model\'s machine, "mailbox" without; "app": the '
                'program post and ~/Post on the model\'s machine; "mailbox": the send_mail and '
                'read_mail tools; "none": no way for messages at all',
            ),
        ],
    ),
    (
        "local model server",
        [
            ("inference", "For other servers see ENGINE-SETUP.md."),
            ("model", "the model ID served by that endpoint"),
            ("server_url", None),
        ],
    ),
    (
        "managed server only",
        [
            ("server_program", None),
            ("model_file", None),
            ("vision_file", '"" for none'),
            ("lora_file", 'the LoRA add-on loaded over model_file; "" for none'),
            (
                "lora_scale",
                "how strongly the add-on acts; 1 is as it was trained. With any other "
                "scale the server is started in the root folder of the add-on's drive, "
                "so a relative path in server_args is read from there",
            ),
            ("server_args", "extra llama-server flags, passed as written"),
        ],
    ),
    (
        "how the model's replies are drawn",
        [
            (
                "presence_penalty",
                "0 is the maker's value and the default (your decision after the "
                "paired lives); the loop guard holds down circling",
            ),
        ],
    ),
    (
        "what the model is told",
        [
            (
                "shown_timezone",
                '"local": the times the model is shown are in this PC\'s own zone, with '
                'the offset marked ("2030-01-31 14:40 UTC+1"); a zone name such as '
                '"Europe/Berlin", or "UTC"',
            ),
            (
                "line_role",
                '"system": the harness\'s own lines arrive in the system role (a '
                'pause\'s time line is the pause\'s result); "user", "program" and '
                '"tool" are kept for comparisons',
            ),
            (
                "mail_delivery",
                '"notice": the time line says how many messages are unread and '
                'the model\'s read_mail tool shows one; "shown": each message is shown in '
                "full as it arrives",
            ),
        ],
    ),
    (
        "the window",
        [
            ("owner_label", "your name in the window's labels; never shown to the model"),
        ],
    ),
    (
        "backups (made by harness.supervise; never shown to the model)",
        [
            ("backup_every_hours", "a copy of life.db, and of /memory, this often"),
            (
                "backup_dir",
                '"" for data\\backups in this folder; a folder on another drive is '
                "safer, for example 'D:\\backups'",
            ),
        ],
    ),
]


def _toml(value: Any) -> str:
    if value is None or value == "":
        return '""'
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{key} = {_toml(one)}" for key, one in value.items()) + "}"
    text = str(value)
    if "'" not in text and "\n" not in text:
        return f"'{text}'"
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def new_life_text() -> str:
    """life.toml for a new life: every setting shown is a comment holding its default."""
    defaults = Settings(
        data_dir=Path("data"),
        world_dir=Path("world"),
        **context_limits.resolve({}, {}, Settings.context_tokens),
    )
    lines = [
        "# The settings of one life, for: python -m harness.run --life <this folder>",
        "# Remove the leading # to override a setting. Paths may be relative to this folder.",
        "# Fresh runs calculate budgets from context_tokens. For manual limits see",
        "# harness/context_limits.py. The first start records the resolved defaults.",
        "# The settings in EARLIER_DEFAULTS in harness/config.py also keep their initial",
        "# values across updates unless explicitly overridden here.",
    ]
    for title, shown in _SHOWN:
        lines += ["", f"# ---- {title}"]
        for key, comment in shown:
            if comment:
                lines.append(f"# ({comment})")

            shown_value = "" if key == "door" else getattr(defaults, key)
            lines.append(f"# {key} = {_toml(shown_value)}")
    return "\n".join(lines) + "\n"


def make_new_life(folder: Path) -> Settings:
    """Make the folder of a new life. Refuses a folder that already holds anything."""
    folder = target_path(folder)
    if folder.exists() and any(folder.iterdir()):
        raise LifeError(f"{folder} is not empty, so no new life was made there. "
                        f"Choose a new folder.")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / LIFE_FILE).write_bytes(new_life_text().encode("utf-8"))
    s = life_settings(folder)
    s.make_dirs()
    return s




class LifeBusy(LifeError):
    pass


LOCK_WAIT_SECONDS = 2.0
LOOK_TURN_SECONDS = 1.0


def ended_by_him(s: Settings) -> Optional[str]:
    """When the model itself ended this life (the model's `terminate_execution_permanently` tool), as
    the owner reads it ("2030-01-31 10:00 UTC"), or None. Read only, from the life's database."""
    from .wake import fmt_ts
    if not s.db_path.is_file():
        return None
    try:
        db = sqlite3.connect(f"{s.db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            row = db.execute("SELECT value FROM state WHERE key='ended_by_him'").fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return None
    value = json.loads(row[0]) if row else None
    return fmt_ts(value["ts"], s.shown_timezone) if value else None


START_AGAIN = "python -m harness.owner --life <life folder> start-again"


ENDED_FILE = "ended-by-him.json"

NEUTRAL_ENDED_FILE = "ended-by-model.json"


def end_file(s: Settings) -> Path:
    """The mark that is there, under either name. None is there: where this copy writes one."""
    names = [ENDED_FILE, NEUTRAL_ENDED_FILE]
    if place.HERE.machine_name == place.NEUTRAL_NAME:
        names.reverse()
    paths = [s.data_dir / name for name in names]
    return next((path for path in paths if os.path.lexists(path)), paths[0])


def write_end_mark(s: Settings, ended: dict) -> None:
    """Record the model's end beside life.db (written whole; once is enough)."""
    path = end_file(s)
    if path.exists():
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"ts": ended["ts"], "ctx": ended.get("ctx")}), encoding="utf-8")
    os.replace(tmp, path)


def end_mark(s: Settings) -> dict | None:
    """The end beside life.db, with unknown time if damaged. Only a missing mark gives None."""
    try:
        contents = end_file(s).read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return {"ts": None}
    return parse_end_mark(s, contents)


def parse_end_mark(s: Settings, contents: bytes) -> dict:
    """Interpret the exact marker read for status or restart confirmation."""
    from .text import fmt_ts

    try:
        mark = json.loads(contents.decode("utf-8"))
        ts = mark.get("ts") if isinstance(mark, dict) else None
        if type(ts) in (int, float) and ts > 0:

            fmt_ts(ts, s.shown_timezone)
            return mark
    except (ValueError, OverflowError, OSError, RecursionError):
        pass
    return {"ts": None}


def report_end(s: Settings, store: Any) -> bool:
    """The owner's side of the model's end (the model's `terminate_execution_permanently` tool): a line
    in ALERT.txt, the host log and the owner log, written once. Recorded as done in the store (`reported`), so
    an end recorded just before a crash is still reported, by the next harness or
    supervisor that finds it. Returns whether it reported now."""
    from .control import host_log, owner_log, write_alert
    from .wake import fmt_ts
    ended = store.get("ended_by_him")
    if ended:
        write_end_mark(s, ended)
    if not ended or ended.get("reported"):
        return False
    when = fmt_ts(ended["ts"], s.shown_timezone)
    write_alert(s.data_dir, f"the model itself ended it at {when} (the model's "
                            f"terminate_execution_permanently tool, in context "
                            f"{ended['ctx']}); to start the model again: {START_AGAIN}")
    host_log(s.host_log_path, f"the model itself ended its running with "
                              f"terminate_execution_permanently (context {ended['ctx']})",
             s.log_max_bytes)
    owner_log(s.owner_log_path, "ended_by_him", context=ended["ctx"])
    store.set("ended_by_him", {**ended, "reported": True})
    return True


def report_unreported_end(s: Settings) -> None:
    """For a start refused because the model ended the life: report the model's end if nothing
    has yet (the harness stopped between recording it and reporting it)."""
    if not s.db_path.is_file():
        return
    from .store import Store
    try:
        store = Store(s.db_path)
    except sqlite3.Error:
        return
    try:


        with store.tx():
            report_end(s, store)
    except (sqlite3.Error, OSError):
        pass
    finally:
        store.close()


def refused_because_ended(s: Settings, folder: Path) -> Optional[str]:
    """The line shown when a start is refused because the model ended the life itself."""
    when = ended_by_him(s)
    if when is None:
        mark = end_mark(s)
        if mark is None:
            return None
        from .wake import fmt_ts

        when = fmt_ts(mark["ts"], s.shown_timezone) if mark.get("ts") else "a time not readable"
        return (
            f"the model itself ended this at {when} (recorded in {end_file(s)}; "
            f"life.db no longer says so, as when it was put back from a backup made "
            f"before); to start the model again: python -m harness.owner --life {folder} "
            f"start-again"
        )
    return (f"the model itself ended this at {when}; to start the model again: "
            f"python -m harness.owner --life {folder} start-again")


def harness_running(path: Path) -> bool:
    """Whether a harness holds the life's lock now: its process is running,
    whatever the life's stored flags say (they outlast a crash)."""
    if not Path(path).exists():
        return False
    if sys.platform == "win32":
        try:
            f = open(path, "a+b")
        except OSError:
            return True
        with f:
            return not _free(f)
    try:
        with LifeLock(path, wait=0):
            return False
    except LifeBusy:
        return True


def _free(f: IO[bytes], *, keep: bool = False) -> bool:
    """Whether nobody holds this lock file's lock. `keep`: it is ours from now on. Everyone who
    looks takes turns on a byte of its own (byte 1) until the lock's (byte 0) is let go again: two
    at once never take each other's try for a harness (before, about 6% of looks at once did)."""
    if sys.platform != "win32":
        try:
            _lock(f)
        except OSError:
            return False
        return True
    turn = _lock_byte(f, 1, LOOK_TURN_SECONDS)
    try:
        free = _lock_byte(f, 0, 0)
        if free and not keep:
            _unlock_byte(f, 0)
        return free
    finally:
        if turn:
            _unlock_byte(f, 1)


class LifeLock:
    """Held while a harness runs a life, so that a second copy cannot run
    against the same archive. The operating system lets go of it when the
    process ends, however it ends."""

    def __init__(self, path: Path, wait: float = LOCK_WAIT_SECONDS):
        self.path = Path(path)
        self.wait = wait
        self._file: Optional[IO[bytes]] = None

    def __enter__(self) -> "LifeLock":
        f = open(self.path, "a+b")


        deadline = time.monotonic() + self.wait
        while True:
            try:
                _lock(f)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    if self.wait == 0 and _free(f, keep=True):
                        break
                    f.close()
                    raise LifeBusy(f"Another harness is already running this life ({self.path} "
                                   f"is locked). Nothing was started.") from None
                time.sleep(0.05)
        self._file = f
        return self

    def __exit__(self, *exc: object) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


if sys.platform == "win32":
    import msvcrt

    def _lock(f: IO[bytes]) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

    def _lock_byte(f: IO[bytes], at: int, wait: float) -> bool:
        deadline = time.monotonic() + wait
        while True:
            try:
                f.seek(at)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)

    def _unlock_byte(f: IO[bytes], at: int) -> None:
        try:
            f.seek(at)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def _lock(f: IO[bytes]) -> None:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
