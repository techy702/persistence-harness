"""Prepare a detached, unstarted run. No launcher or engine is assigned, and nothing starts.

The host supplies a dedicated local parent and trusted TOML defaults. The installed application
also supplies its machine (run_machine): a draft that asks for it gets a run with a disk of its own.
"""

import hashlib
import os
import stat
import sys
import tempfile
import tomllib
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

from . import context_limits, context_size, internet_switch
from .config import MAIL_DELIVERIES, OLD_DOOR_KEYS, Settings, door_of_old
from .draft_opening import saved_opening
from .fixture_targets import direct
from .life_folder import (
    LIFE_FILE,
    OPENING_FILE,
    LifeError,
    OpeningTooLong,
    _toml,
    target_settings,
)
from .model_choices import ModelChoiceError, ModelChoices, _template
from .power import settled_stop
from .run_disks import RUN_ID, DiskError, id_of, name_run
from .run_draft import (
    _DEFAULTS,
    _NO_POLICY,
    CONTEXTS_UNSAID,
    DraftConflict,
    DraftError,
    DraftStore,
    DraftUnavailable,
    RunDraft,
    _check_model,
    _check_revision,
    _portable_tools,
)
from .run_machine import RunMachine
from .run_options import _TOKENS, CONTEXT_OPTIONS, RunOptions, option_schema
from .startguard import idle_backup_check
from .tool_policy import ToolPolicy

_MAX_DIRECTORIES = 32
_MODEL_MARK = "# model-choice-v1 "
_OPTIONS_MARK = "# draft-options-v1 "
_POLICY_MARK = "# draft-tool-policy-v1"


class PreparationError(DraftError):
    """The preparation could not be verified. No private storage details are exposed."""


class ModelNeeded(DraftConflict):
    """In the installed application every run names its model."""

    def __init__(self):
        super().__init__("Choose a model for this draft first.")


class MachineRefused(PreparationError):
    """The run needs a disk for its machine and cannot have one now. Its words are the owner's."""


class PublishedRunError(PreparationError):
    """Publication succeeded but reservation release or staging cleanup failed."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        super().__init__(
            "The run was prepared, but finalization failed. Do not repeat preparation."
        )


def _directory(parent: Path) -> tuple[int, int]:
    if not parent.is_absolute() or parent.drive.startswith("\\") or not parent.name:
        raise PreparationError("A dedicated local folder is required.")
    direct(parent)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise PreparationError("The preparation folder is unavailable.")
    for folder in (parent, *parent.parents):
        if any((folder / marker).exists() for marker in (LIFE_FILE, "life.db")):
            raise PreparationError("The preparation folder must be separate from existing runs.")
    if (parent / "run-drafts.db").exists():
        raise PreparationError("Use a dedicated folder outside draft storage.")
    return info.st_dev, info.st_ino


def _publish(staged: Path, target: Path) -> None:
    """Atomic directory rename without replacing even an empty existing directory."""
    try:
        if os.name == "nt":
            staged.rename(target)
        elif sys.platform == "linux":
            import ctypes

            rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
            if rename is None:
                raise PreparationError("Atomic run preparation is unavailable on this system.")
            at_cwd, no_replace = -100, 1
            if rename(at_cwd, os.fsencode(staged), at_cwd, os.fsencode(target), no_replace):
                raise OSError(ctypes.get_errno(), "Cannot publish the prepared run.")
        elif sys.platform == "darwin":
            if target.exists():
                raise FileExistsError(target)
            staged.rename(target)
        else:
            raise PreparationError("Atomic run preparation is unavailable on this system.")
    except FileExistsError:
        raise DraftConflict("This draft version already has a reserved folder.") from None


def _capabilities(host: dict, plan: dict) -> Settings:
    """Load only sizing and capability inputs. Staging still uses the full settings loader."""
    base = Settings(Path("data"), Path("world"))
    for key in (
        "inference",
        "cloud_connection",
        "template_kwargs",
        "strata_config",
        "max_output_tokens",
        "last_reply_whole_thousand",
        "handover",
        "review_fixes",
        "carry_pool",
        "carry",
        "carry_mail",
        "carry_reads",
        "carry_last_actions",
    ):
        if key in host:
            setattr(base, key, host[key])
    if "server_program" in host:
        base.server_program = Path(host["server_program"])
    if "chat_template_file" in host:
        path = host["chat_template_file"]
        base.chat_template_file = Path(path) if isinstance(path, str) and path else None
    if "engine_file" in host:
        base.engine_file = Path(host["engine_file"])
        base.engine_sha256 = host.get("engine_sha256", "")
    base.auto_context = host.get("auto_context", True)
    base.contexts_unsaid = True
    for key, value in plan.items():
        setattr(base, key, value)
    return base


def _pinned(host, original, catalog):
    if any(type(host.get(k, v)) is not type(v) for k, v in original.items()):
        raise PreparationError("Invalid host context settings.")

    if catalog:
        if any(host.get(k) != v for k, v in original.items()):
            raise DraftError("The selected context plan is not automatic.")
        return {key: value for key, value in host.items() if key not in original}
    return host


def _thresholds(schema, plan, overrides, external):

    for key in ("turnover_tokens", "handover_reserve_tokens"):
        if key not in schema:
            continue
        spec = schema[key]
        default = plan[key]
        if key in overrides:
            automatic = {k: v for k, v in overrides.items() if k != key}
            default = context_limits.limits(
                plan["context_tokens"], external=external, overrides=automatic
            )[key]
        spec["default"] = default
        if key == "turnover_tokens":
            spec["maximum"] = plan["handover_second_tokens"] - 1
        else:
            spec["minimum"] = default
        if not spec["minimum"] <= default <= spec["maximum"] or plan[key] < spec["minimum"]:
            raise DraftError("The selected limits leave insufficient room for a handover.")


class LimitsRefused(DraftError):
    """The context limits do not fit together. `fits`: for each chosen limit that alone could
    mend it, the number nearest to the chosen one that would be taken."""

    def __init__(self, error: DraftError, fits: dict[str, int]):
        super().__init__(str(error))
        self.fits = fits


def _nearest_fits(template: str, options: RunOptions, *, catalog: bool) -> dict[str, int]:
    """Asked of the same check that refused: between the automatic value, where that is taken,
    and the chosen one."""

    def plan(key, value):
        try:
            return _project(template, replace(options, **{key: value}), catalog=catalog)[1]
        except DraftError:
            return None

    fits = {}
    for key in options.as_dict().keys() & _TOKENS:
        automatic = plan(key, None)
        if not automatic or not plan(key, automatic[key]):
            continue
        good, bad = automatic[key], getattr(options, key)
        while abs(bad - good) > 1:
            middle = (good + bad) // 2
            good, bad = (middle, bad) if plan(key, middle) else (good, middle)
        fits[key] = good
    return fits


def _project(template: str, options: RunOptions, *, catalog: bool):
    if type(options) is not RunOptions:
        raise DraftError("Invalid model options.")
    host = tomllib.loads(template)
    approved = host.get("context_tokens", Settings.context_tokens)
    external = host.get("inference", "managed") != "managed"
    original = context_limits.limits(approved, external=external)
    host = _pinned(host, original, catalog)
    window = options.context_tokens or approved
    defaults = context_limits.limits(window, external=external, overrides=host)
    base = _capabilities(host, defaults)
    schema = {k: v for k, v in option_schema(base).items() if k not in host}

    if host.keys() & original.keys() or ("server_args" in host and not catalog):
        schema.pop("context_tokens", None)

    most = max(approved, context_size.most(host))
    if "context_tokens" in schema:
        schema["context_tokens"].update(default=approved, maximum=most)
    values = options.as_dict()
    if values.keys() - schema.keys() or window > most:
        raise DraftError("An option is unavailable for the selected profile.")
    if not base.auto_context:
        return schema, {}, template
    plan = context_limits.limits(window, external=external, overrides=host | values)
    for key, value in plan.items():
        setattr(base, key, value)
    try:
        context_limits.check(base, external=external)
    except ValueError:
        raise DraftError("The selected context limits do not fit together.") from None
    _thresholds(schema, plan, host | values, external)
    if catalog and values.keys() & set(CONTEXT_OPTIONS):

        template = _template({k: v for k, v in (host | plan).items() if k not in values})
    return schema, {**plan, "last_reply_at": base.last_reply_at()}, template


def _sized(template: str, tried: int, context: int | None) -> str:
    """What the engine is told follows the size that was chosen."""
    host = tomllib.loads(template)
    try:
        more = {} if context is None else context_size.resized(host, tried, context)
    except context_size.SizeError as error:
        raise DraftConflict(str(error)) from None
    return _template(host | more) if more else template


_CONFLICT = "The communication settings conflict with the host template."


def _policy_tools(host, values):
    if "tool_policy" in host:
        return ()
    try:
        door = door_of_old(host).get("door", values.settings_overrides()["door"]) or "mailbox"
    except ValueError:
        raise DraftError("Invalid host communication settings.") from None
    choices = values.settings_overrides()
    delivery = choices.get("mail_delivery")
    if delivery and "mail_delivery" in host:
        raise DraftConflict(_CONFLICT)
    delivery = delivery or host.get("mail_delivery", Settings.mail_delivery)
    if delivery not in MAIL_DELIVERIES or door != choices["door"]:
        raise DraftConflict(_CONFLICT)
    return _portable_tools(values.communication, delivery)


def _settings_text(
    template: str, draft: RunDraft, opening: bytes | None, *, template_door: bool
) -> bytes:
    choices = draft.values.settings_overrides()
    if template_door:

        del choices["door"]
    if "mail_delivery" in choices and "mail_delivery" in tomllib.loads(template):
        raise DraftConflict(_CONFLICT)
    if "mail_delivery" in choices and "line_role" not in tomllib.loads(template):
        choices["line_role"] = "program"
    options = draft.options.as_dict()
    if options:
        tried = tomllib.loads(template).get("context_tokens", Settings.context_tokens)
        _, _, template = _project(template, draft.options, catalog=draft.model_id is not None)
        template = _sized(template, tried, draft.options.context_tokens)
    choices.update(options)
    lines = [f"{key} = {_toml(value)}" for key, value in choices.items()]
    if options:
        lines.insert(0, _OPTIONS_MARK + " ".join(options))
    if draft.model_id is not None:
        lines.insert(0, f"{_MODEL_MARK}{draft.model_id} {draft.model_revision}")
    if opening is not None:
        lines.append(f'opening_sha256 = "{hashlib.sha256(opening).hexdigest()}"')
    if draft.tool_policy.rules:
        if dict(draft.tool_policy.rules).keys() - _policy_tools(
            tomllib.loads(template), draft.values
        ):
            raise DraftConflict("The selected tool restrictions are unavailable.")
        lines.append(_POLICY_MARK)
        lines.extend(f"tool_policy.{key} = {_toml(mode)}" for key, mode in draft.tool_policy.rules)
    return "\n".join([*lines, template]).encode("utf-8")


def as_made(text: bytes | None, raw: bytes) -> bytes | None:
    """Settings made again from their choices, as the program that wrote `raw` made them: before
    1.1.0 a new run had no line that contexts are not spoken of, nor how messages from the start
    come."""
    if text is None:
        return None
    later = [f"{CONTEXTS_UNSAID} = "]
    if b"mail_delivery = " not in raw:
        later += ["mail_delivery = ", "line_role = "]
    lines = text.decode("utf-8").split("\n")
    kept = [x for x in lines if not (x.startswith(tuple(later)) and x.encode("utf-8") not in raw)]
    return "\n".join(kept).encode("utf-8")


def _prepared_id(draft: RunDraft) -> str:
    return hashlib.sha256(f"{draft.draft_id}:{draft.version}".encode()).hexdigest()[:32]


def _model_template(models: ModelChoices | None, draft: RunDraft) -> str:
    if models is not None:
        try:
            return models.resolve(draft.model_id, draft.model_revision)
        except ModelChoiceError:
            pass
    raise DraftConflict("The approved model profile is unavailable or has changed.")


def _stage(folder: Path, text: bytes, draft: RunDraft, opening: bytes | None) -> set[Path]:
    from .run import _check_start_settings

    folder.mkdir()
    settings = folder / LIFE_FILE
    with settings.open("xb") as output:
        output.write(text)
    if opening is not None:
        with (folder / OPENING_FILE).open("xb") as output:
            output.write(opening)
    s = target_settings(folder, for_start=True)
    approved = draft.values.settings_overrides() | draft.options.settings_overrides(s)
    if draft.tool_policy.rules:
        approved["tool_policy"] = draft.tool_policy
    approved.setdefault("post_setup", "start")
    if any(getattr(s, key) != value for key, value in approved.items()):
        raise PreparationError("Prepared settings do not match the approved draft.")
    _check_start_settings(s)
    s.make_dirs()
    if draft.values.machine:
        name_run(folder, _prepared_id(draft))
        if not draft.values.internet:
            internet_switch.remember(folder, False)
    return _layout(folder, opening)


def untouched(folder: Path) -> bool:
    """Whether this run still is as preparing left it: no trace of a start, and nothing else."""
    try:
        path = folder / OPENING_FILE
        _layout(folder, path.read_bytes() if direct(path, optional=True) else None)
    except (OSError, RuntimeError, ValueError, PreparationError):
        return False
    return True


def _plain(path: Path) -> bool:
    return direct(path, optional=True) and path.is_file()


def _idle_check(folder: Path, path: Path) -> bool:
    """A run blocked by that one file can be chosen again (startguard.idle_backup_check)."""
    if path.parent not in (folder / "data", folder / "data" / "mailbox"):
        return False
    return path.name == "backup-checks.json" and direct(path) and idle_backup_check(path)


def _layout(folder: Path, opening: bytes | None) -> set[Path]:
    direct(folder)
    settings = folder / LIFE_FILE
    direct(settings)
    allowed = {settings}
    if opening is not None:
        path = folder / OPENING_FILE
        direct(path)
        if (
            not path.is_file()
            or path.stat().st_size != len(opening)
            or path.read_bytes() != opening
        ):
            raise PreparationError("The prepared opening has changed.")
        allowed.add(path)
    allowed |= settled_stop(folder)
    switch = internet_switch.choice_file(
        folder
    )
    allowed |= {path for path in (switch, internet_switch.unfinished(switch)) if _plain(path)}
    if id_of(folder) is not None:
        allowed.add(folder / RUN_ID)
    pending = [folder]
    found = set()
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                if path in allowed or _idle_check(folder, path):
                    continue
                if len(found) >= _MAX_DIRECTORIES or not entry.is_dir(follow_symlinks=False):
                    raise PreparationError("Unexpected entries in the prepared run.")
                direct(path)
                found.add(path)
                pending.append(path)
    return found


class RunPreparer:
    """Keep routes and settings templates on the host. Accept only saved draft selections.
    `named`: every draft must name its model (the installed application)."""

    named = False

    def __init__(
        self,
        parent: Path,
        drafts: DraftStore,
        template: str,
        *,
        models: ModelChoices | None = None,
        machine: RunMachine | None = None,
    ):
        try:
            parsed = tomllib.loads(template)
            if (
                parsed.get("world", "none") != "none"
                or _MODEL_MARK in template
                or _OPTIONS_MARK in template
                or _POLICY_MARK in template
                or parsed.get("post_setup", "start") != "start"
                or any(key.startswith("vm_") for key in parsed)
                or {"lock_settings", "max_sleep_seconds", "strata_config", "opening_sha256"}
                & parsed.keys()
            ):
                raise PreparationError("The template must leave machine and draft choices unset.")
            self._template_door = any(key in parsed for key in ("door", *OLD_DOOR_KEYS))
            self._identity = _directory(parent)
        except (ValueError, TypeError, RuntimeError, OSError):
            raise PreparationError("The host template or preparation folder is invalid.") from None
        self._parent = parent
        self._drafts = drafts
        self._template = template
        self._defaults = parsed
        self._models = models
        self._machine = machine

    def _profile(self, draft: RunDraft) -> str:
        plain = self._plain_profile(draft)
        if not draft.values.machine:
            return plain
        if self._machine is None or self._machine.root is None:
            raise MachineRefused("No machine is set up on this PC for this run.")
        template = self._machine.template(plain)
        if draft.values.size is None:
            return template
        from .machine_settings import _rewrite

        return _rewrite(template.encode(), draft.values.size).decode()

    def _plain_profile(self, draft: RunDraft) -> str:
        if draft.model_id is None:
            return self._template

        if (
            self._defaults.keys() - {"world", "post_setup", "door", *OLD_DOOR_KEYS}
            or any(
                type(self._defaults[k]) is not bool for k in OLD_DOOR_KEYS if k in self._defaults
            )
            or self._template_door
            and (door_of_old(self._defaults).get("door") or "mailbox")
            != draft.values.settings_overrides()["door"]
        ):
            raise PreparationError("The host template conflicts with the selected model.")
        return _model_template(self._models, draft)

    def policy_tools(self, draft: RunDraft) -> tuple[str, ...]:
        """Canonical direct tools editable for this exact host and draft."""
        if self._drafts.get(draft.draft_id) != draft:
            raise DraftConflict("The draft has changed or is missing.")
        return _policy_tools(tomllib.loads(self._profile(draft)), draft.values)

    def set_policy(
        self, draft_id: str, version: int, table: dict | None, *, authorize=None
    ) -> RunDraft:
        """Require a complete editor table or an explicit None to restore defaults."""
        _check_revision(draft_id, version)
        draft = self._drafts.get(draft_id)
        if draft is None or draft.version != version:
            raise DraftConflict("The draft has changed or is missing.")
        if table is None:
            return self._drafts._set_policy(draft, _NO_POLICY, authorize)
        tools = _policy_tools(tomllib.loads(self._profile(draft)), draft.values)
        if not tools or type(table) is not dict or table.keys() != set(tools):
            raise DraftError("Expected a permission for each available tool.")
        if dict(draft.tool_policy.rules).keys() - tools:
            raise DraftConflict("The saved restrictions include unavailable tools.")
        try:
            policy = ToolPolicy.from_table(table)
        except ValueError:
            raise DraftError("Invalid tool policy.") from None
        return self._drafts._set_policy(draft, policy, authorize)

    def option_schema(self, draft: RunDraft) -> dict:
        return self.preview_options(draft, draft.options)["schema"]

    def preview_options(self, draft: RunDraft, options: RunOptions) -> dict:
        """Return checked token allocations and character caps, without promising request fit."""
        if self._drafts.get(draft.draft_id) != draft:
            raise DraftConflict("The draft has changed or is missing.")
        return self._preview(draft, options)

    def check(self, draft: RunDraft) -> dict:
        """All that is asked of the choices of a draft that need not be saved, with a model: what
        the options may be and come to, and the tools whose use can be restricted."""
        tools = _policy_tools(tomllib.loads(self._profile(draft)), draft.values)
        if dict(draft.tool_policy.rules).keys() - set(tools):
            raise DraftConflict("The selected tool restrictions are unavailable.")
        return {**self._preview(draft, draft.options), "tools": tools}

    def files(self, draft: RunDraft) -> list[Path]:
        """The engine and the model's files that a run made of this draft would start with."""
        named = tomllib.loads(self._profile(draft))
        kinds = ("server_program", "model_file", "vision_file", "lora_file")
        return [Path(named[kind]) for kind in kinds if named.get(kind)]

    def _preview(self, draft: RunDraft, options: RunOptions) -> dict:
        template, catalog = self._profile(draft), draft.model_id is not None
        try:
            try:
                schema, preview, _ = _project(template, options, catalog=catalog)
            except DraftError as error:
                fits = _nearest_fits(template, options, catalog=catalog)
                raise (LimitsRefused(error, fits) if fits else error) from None
        except (TypeError, ValueError, OverflowError):
            raise PreparationError("Invalid context limits or host template.") from None
        return {"schema": schema, "preview": preview}

    def validate_options(self, draft: RunDraft, options: RunOptions) -> None:
        self.preview_options(draft, options)

    def _approved_text(
        self, draft, opening, *, model_id=None, model_revision=None, options=_DEFAULTS
    ):
        _check_model(model_id, model_revision)
        if self.named and draft.model_id is None:
            raise ModelNeeded
        if (draft.model_id, draft.model_revision) != (model_id, model_revision):
            raise DraftConflict("The model selection does not match the approved draft.")
        if type(options) is not RunOptions or draft.options != options:
            raise DraftConflict("The selected options do not match the approved draft.")
        return _settings_text(
            self._profile(draft),
            draft,
            opening,
            template_door=draft.model_id is None and self._template_door,
        )

    def text_of(self, run_id: str) -> bytes | None:
        """The settings that this run was prepared with, made again from its draft. None when the
        draft is gone or was changed since."""
        page = self._drafts.list_drafts()
        while page:
            for draft in page:
                if _prepared_id(draft) == run_id:
                    prompt = saved_opening(self._drafts, draft.draft_id, draft.version)
                    return self._approved_text(
                        draft,
                        prompt and prompt.text.encode("utf-8"),
                        model_id=draft.model_id,
                        model_revision=draft.model_revision,
                        options=draft.options,
                    )
            page = self._drafts.list_drafts(before=page[-1].draft_id)
        return None

    def prepare(
        self,
        draft_id: str,
        version: int,
        *,
        opening_sha256: str | None = None,
        authorize=None,
        tool_policy: ToolPolicy = _NO_POLICY,
        **selection,
    ) -> str:
        """Require the approved model_id and model_revision for any bound draft."""
        draft = self._drafts.get(draft_id)
        if draft is None or type(version) is not int or draft.version != version:
            raise DraftConflict("The draft has changed or is missing.")
        if type(tool_policy) is not ToolPolicy or tool_policy != draft.tool_policy:
            raise DraftConflict("The tool policy does not match the approved draft.")
        if draft.values.machine and self._machine and (problem := self._machine.problem()):
            raise MachineRefused(problem)
        opening = self._opening(draft, opening_sha256)
        key = _prepared_id(draft)
        target = self._parent / f"run-{key}"
        published = False
        try:
            text = self._approved_text(draft, opening, **selection)
            if tool_policy.rules:
                selection["tool_policy"] = tool_policy
            self._check_parent()
            if direct(target, optional=True):
                raise DraftConflict("This draft version already has a reserved folder.")
            with tempfile.TemporaryDirectory(dir=self._parent, prefix=".prepare-") as tmp:
                staged = Path(tmp) / target.name
                expected = _stage(staged, text, draft, opening)
                with self._disk(draft, target, key), self._drafts.reserve(draft, **selection):
                    if authorize is not None and authorize() is not True:
                        raise DraftConflict("The preparation authorization has changed.")
                    self._check_parent()
                    if (
                        _layout(staged, opening) != expected
                        or (staged / LIFE_FILE).read_bytes() != text
                        or self._opening(draft, opening_sha256) != opening
                    ):
                        raise PreparationError("Prepared files changed before publication.")
                    _publish(staged, target)
                    published = True
        except DiskError as error:
            if published:
                raise PublishedRunError(key) from None
            raise MachineRefused(str(error)) from None
        except OpeningTooLong as error:
            raise PreparationError(str(error)) from None
        except (
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            LifeError,
            OverflowError,
            DraftUnavailable,
        ):
            if published:
                raise PublishedRunError(key) from None
            raise PreparationError("The fresh run could not be prepared.") from None
        return key

    def _disk(self, draft: RunDraft, target: Path, key: str):
        return self._machine.disk_for(target, key) if draft.values.machine else nullcontext()

    def _opening(self, draft: RunDraft, digest: str | None) -> bytes | None:
        if not draft.has_opening and digest is None:
            return None
        if draft.has_opening and type(digest) is str:
            prompt = saved_opening(self._drafts, draft.draft_id, draft.version)
            if prompt is not None:
                raw = prompt.text.encode("utf-8")
                if hashlib.sha256(raw).hexdigest() == digest:
                    return raw
        raise DraftConflict("The saved opening does not match the approved selection.")

    def _check_parent(self) -> None:
        if _directory(self._parent) != self._identity:
            raise PreparationError("The preparation folder has changed.")
