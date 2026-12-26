"""Owner-only draft editing and detached preparation. No activation or launch operations."""

import re
from contextlib import suppress
from dataclasses import asdict
from functools import cache
from pathlib import Path

from harness.draft_opening import DraftOpenings
from harness.fixture_targets import direct
from harness.life_folder import LIFE_FILE
from harness.model_choices import _MAX_BYTES, ModelChoiceError, ModelChoices
from harness.prompt_library import PromptConflict, PromptLibrary
from harness.run_draft import (
    DraftConflict,
    DraftError,
    DraftStore,
    DraftUnavailable,
    DraftValues,
    RunDraft,
    _check_model,
    usual_communication,
)
from harness.run_library import _identity
from harness.run_machine import RunMachine
from harness.run_options import OptionError, RunOptions
from harness.run_prepare import (
    ModelNeeded,
    PreparationError,
    PublishedRunError,
    RunPreparer,
)
from harness.tool_policy import ToolPolicy

from . import application, prompts
from .life import Life

ROUTE = "/api/run-drafts"
MODELS_ROUTE = "/api/models"
PREFERENCES_ROUTE = "/api/model-preferences"
CHECK_ROUTE = "/api/model-check"
MODEL_ROUTE = "/api/draft-model"
OPTIONS_ROUTE = "/api/draft-options"
PREVIEW_ROUTE = OPTIONS_ROUTE + "/preview"
POLICY_ROUTE = "/api/draft-policy"
CATALOG_FILE = "models.toml"
OPENING_ROUTE = "/api/draft-opening"
PREPARE_ROUTE = "/api/run-prepare"
BODY_LIMIT = 64 * 1024
PAGE_SIZE = 25
_FIELDS = {"name", "description", "max_sleep_seconds"}
_SELECTION = {"draft_id", "version"}
_MODEL = {"model_id", "model_revision"}


class ModelCatalog:
    """The list as it is now: a model can be added while the page is open, and `snapshot` is then
    another one. Unreadable choices never become defaults. `named`: in the installed application no
    run is made without a model of this list, because the harness's own values fit one PC only."""

    def __init__(self, storage: Path, *, named: bool = False):
        self._path = storage / CATALOG_FILE
        self.named = named
        self.snapshot = self._source = None
        with suppress(DraftUnavailable):
            self.current()

    def _read(self):
        identity = _identity(self._path)
        with self._path.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES or _identity(self._path) != identity:
            raise ValueError
        return identity, raw

    def current(self) -> ModelChoices:
        try:
            source = self._read()

            if self.snapshot is None or source != self._source or self.snapshot.problems():
                now = ModelChoices(source[1].decode("utf-8-sig"))
                self.snapshot, self._source = now, source
        except (OSError, RuntimeError, ValueError):
            raise DraftUnavailable("Model choices are unavailable.") from None
        return self.snapshot

    def resolve(self, model_id: str, revision: str) -> str:
        """For what prepares a run: from the list as it is at that moment."""
        return self.current().resolve(model_id, revision)

    def for_new(self, store: DraftStore, shown: str | None) -> dict:
        """The model of a new draft for which nobody chose one: the owner's default, else the one
        of the run that is `shown`, else the first of the list."""
        rows = {row["id"]: row for row in self.current().choices()}
        wanted = store.preferences().model_id
        if wanted is not None and wanted not in rows:
            raise DraftConflict("The default model for new drafts is not in the list any more.")
        row = rows.get(wanted or shown) or next(iter(rows.values()), None)
        if row is None:
            raise ModelNeeded
        return {"model_id": row["id"], "model_revision": row["revision"]}

    def page(self, store: DraftStore, query: dict) -> dict:
        if query:
            raise DraftError("Invalid model list request.")
        rows = self.current().choices()
        hidden = set(store.preferences().hidden)
        for row in rows:
            if row["id"] in hidden:
                row["hidden"] = True
        return {"models": rows}

    def check(self, body: dict) -> dict:
        if body.keys() != _MODEL:
            raise DraftError("Invalid model check fields.")
        pair = _model_pair(body)
        try:
            report = self.current().inspect(*pair)
            self.current().resolve(*pair)
        except ModelChoiceError:
            raise DraftConflict("The model choice is missing or has changed.") from None
        fields = ("status", "loaded_context_tokens", "tool_streaming", "vision")
        return {**body, **{field: report[field] for field in fields}}

    def select(self, store: DraftStore, body: dict) -> dict:
        if body.keys() == _SELECTION | {"restore_default"} and body["restore_default"] is True:
            if self.named:
                raise ModelNeeded
            key = revision = None
        elif body.keys() == _SELECTION | _MODEL:
            key, revision = _model_pair(body)
            try:
                self.current().resolve(key, revision)
            except ModelChoiceError:
                raise DraftConflict("The model choice is missing or has changed.") from None
        else:
            raise DraftError("Invalid model selection.")
        return _public(store.select_model(body["draft_id"], body["version"], key, revision))


def preferences(
    store: DraftStore, payload: dict, *, catalog: ModelCatalog | None, write: bool
) -> dict:

    current = cache(catalog.current) if catalog else None
    if write:
        if payload.keys() != _MODEL | {"hidden", "version"}:
            raise DraftError("Invalid model preference fields.")
        saved = store.set_preferences(**payload, models=current)
    else:
        if payload:
            raise DraftError("Invalid model preference request.")
        saved = store.preferences()


    snapshot, status = None, "missing"
    if current:
        try:
            snapshot, status = current(), "ready"
        except DraftUnavailable:
            status = "unavailable"
    return {
        **asdict(saved),
        "catalog": status,
        "models": snapshot.choices() if snapshot else [],
        "stale": saved.stale(snapshot),
    }


def _model_pair(body):
    key, revision = body.get("model_id"), body.get("model_revision")
    if key is None:
        raise DraftError("Invalid model selection.")
    _check_model(key, revision)
    return key, revision


def eligible(life: Life) -> bool:
    """Only a live owner window, excluding folder and server stand-ins."""
    return (
        life.mode.live is True
        and life.s.world in ("none", "vm", "sandbox")
        and not any(arg.split("=", 1)[0] == "--queue" for arg in life.s.server_args)
        and not direct(life.folder / "standin", optional=True)
    )


def _separate(life: Life, directory: Path) -> bool:
    if not eligible(life) or not directory.is_absolute() or directory.drive.startswith("\\"):
        return False
    direct(directory)
    if directory.is_relative_to(life.folder) or life.folder.is_relative_to(directory):
        return False
    for parent in directory.parents:
        if (parent / LIFE_FILE).exists() or (parent / "life.db").exists():
            return False
    return True


def open_store(life: Life, directory: Path) -> DraftStore | None:
    """The host provisions this dedicated, private directory before serving the page."""
    return DraftStore(directory) if _separate(life, directory) else None


def open_preparer(
    life: Life, directory: Path, store: DraftStore, catalog=None
) -> RunPreparer | None:
    if not _separate(life, directory):
        return None
    return preparer(directory, store, catalog, application.machine_of(life))


def preparer(directory: Path, store: DraftStore, catalog=None, machine=None) -> RunPreparer:
    """Host-approved output parent. Only the trusted template enters the new profile."""
    made = RunPreparer(
        directory,
        store,
        'world = "none"\n',
        models=catalog,
        machine=machine,
    )
    made.named = bool(catalog and catalog.named)
    return made


def _digest(value: str) -> str:
    if type(value) is not str or not re.fullmatch("[a-f0-9]{64}", value):
        raise DraftError("Invalid opening digest.")
    return value


def _version(value: int) -> int:
    if type(value) is not int or not 1 <= value < 2**53:
        raise DraftError("Invalid selection version.")
    return value


def _options(data: dict) -> RunOptions:
    try:
        return RunOptions.from_dict(data)
    except OptionError:
        raise DraftError("Invalid model options.") from None


def prepare(preparer: RunPreparer, body: dict, *, authorize=None) -> dict:
    fields = body.keys() - _MODEL - {"options", "tool_policy"}
    if fields not in (_SELECTION, _SELECTION | {"opening_sha256"}):
        raise DraftError("Invalid preparation fields.")
    version = _version(body["version"])
    selection = {}
    if "options" in body:
        selection["options"] = _options(body["options"])
    if "tool_policy" in body:
        try:
            policy = ToolPolicy.from_table(body["tool_policy"])
        except ValueError:
            raise DraftError("Invalid permission selection.") from None
        if not policy.rules or dict(policy.rules) != body["tool_policy"]:
            raise DraftError("Expected only the saved restrictions.")
        selection["tool_policy"] = policy
    if body.keys() & _MODEL:
        selection["model_id"], selection["model_revision"] = _model_pair(body)
    if selection:
        selection["authorize"] = authorize
    if "opening_sha256" in body:
        selection["opening_sha256"] = _digest(body["opening_sha256"])
    result = {}
    try:
        key = preparer.prepare(body["draft_id"], version, **selection)
    except PublishedRunError as error:
        key = error.run_id
        result["warning"] = "The run was prepared, but finalization failed."
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
        raise PreparationError("Preparation could not be confirmed.")
    return {"run_id": key, **result}


def _public(draft: RunDraft) -> dict:
    result = {
        "draft_id": draft.draft_id,
        "version": draft.version,
        "name": draft.values.name,
        "description": draft.values.description,
        "max_sleep_seconds": draft.values.max_sleep_seconds,
        "communication": draft.values.communication,
        "has_opening": draft.has_opening,
    }
    if draft.values.machine:
        result["machine"] = True
    if draft.model_id is not None:
        result.update(model_id=draft.model_id, model_revision=draft.model_revision)
    if options := draft.options.as_dict():
        result["options"] = options
    if draft.tool_policy.rules:
        result["tool_policy"] = dict(draft.tool_policy.rules)
    return result


def _draft_query(query: dict[str, list[str]]) -> tuple[str, int]:
    if (
        query.keys() != _SELECTION
        or any(len(values) != 1 for values in query.values())
        or not re.fullmatch("[1-9][0-9]{0,15}", query["version"][0])
    ):
        raise DraftError("Invalid draft selection.")
    return query["draft_id"][0], _version(int(query["version"][0]))


def _selected(store, key, version, catalog):
    draft = store.get(key)
    if not draft or draft.version != version:
        raise DraftConflict("The draft has changed or is missing.")
    if draft.model_id is not None:
        if catalog is None:
            raise DraftConflict("The selected model profile is unavailable.")
        catalog.current()
    return draft


def save_policy(store, preparer, catalog, payload, *, authorize):
    if payload.keys() != _SELECTION | {"tool_policy"}:
        raise DraftError("Invalid permission fields.")
    key, version = payload["draft_id"], _version(payload["version"])
    draft = _selected(store, key, version, catalog)
    models = catalog.snapshot if catalog else None

    def current():
        return authorize() and (draft.model_id is None or catalog.current() is models)

    return _public(preparer.set_policy(key, version, payload["tool_policy"], authorize=current))


def read_policy(store, preparer, catalog, query, *, authorize):
    draft = _selected(store, *_draft_query(query), catalog)
    tools = preparer.policy_tools(draft)
    rules = dict(draft.tool_policy.rules)
    if rules.keys() - tools or not authorize():
        raise DraftConflict("The available permissions have changed.")
    return {"tools": tools, "tool_policy": {key: rules.get(key, "allow") for key in tools}}


def options(
    store: DraftStore, preparer: RunPreparer, catalog, payload: dict, *, action: str
) -> dict:
    if action == "read":
        key, version = _draft_query(payload)
    else:
        if payload.keys() != _SELECTION | {"options"}:
            raise DraftError("Invalid draft option fields.")
        key, version = payload["draft_id"], _version(payload["version"])
        selected = _options(payload["options"])
        if action == "save" and not payload["options"]:

            return _public(store.set_options(key, version, selected))
    draft = _selected(store, key, version, catalog)
    if action == "save":
        preparer.validate_options(draft, selected)
        return _public(store.set_options(key, version, selected))
    if action == "read":
        selected = draft.options
    return {**preparer.preview_options(draft, selected), "options": selected.as_dict()}


def opening(store: DraftStore, library: PromptLibrary, query: dict[str, list[str]]) -> dict:
    prompt = DraftOpenings(store, library).get(*_draft_query(query))
    return {"opening": prompts.reviewed(asdict(prompt)) if prompt else None}


def choose(store: DraftStore, library: PromptLibrary, body: dict) -> dict:
    if body.keys() != _SELECTION | {"opening"}:
        raise DraftError("Invalid opening fields.")
    service = DraftOpenings(store, library)
    draft_id, version, choice = body["draft_id"], body["version"], body["opening"]
    if choice is None:
        return _public(service.clear(draft_id, version))
    if type(choice) is not dict or choice.keys() != {"prompt_id", "version", "sha256"}:
        raise DraftError("Invalid opening selection.")
    digest, revision = _digest(choice["sha256"]), _version(choice["version"])
    current = library.get(choice["prompt_id"])
    if current is None or current.version != revision:
        raise PromptConflict("The selected prompt changed or was hidden.")
    return _public(service.bind(draft_id, version, current.prompt_id, revision, digest))


def page(store: DraftStore, query: dict[str, list[str]]) -> dict:
    if query and (query.keys() != {"before"} or len(query["before"]) != 1):
        raise DraftError("Invalid draft page.")
    rows = store.list_drafts(before=query["before"][0] if query else None, limit=PAGE_SIZE + 1)
    return {
        "drafts": [_public(row) for row in rows[:PAGE_SIZE]],
        "next_before": rows[PAGE_SIZE - 1].draft_id if len(rows) > PAGE_SIZE else None,
    }


def _with_machine(body: dict, current: RunDraft | None, machine: RunMachine | None) -> bool:
    """An editor that says nothing of it keeps the choice. Only the application offers one."""
    kept = current is not None and current.values.machine
    wanted = body.get("machine", kept)
    if wanted is True and not kept and (problem := machine.problem()):
        raise DraftError(problem)
    return wanted


def save(
    store: DraftStore,
    body: dict,
    *,
    catalog: ModelCatalog | None = None,
    machine=None,
    shown: str | None = None,
) -> dict:
    fields = body.keys() - {"communication"} - ({"machine"} if machine else set())
    if fields not in (_FIELDS, _FIELDS | _SELECTION):
        raise DraftError("Invalid draft fields.")
    current = None
    if "draft_id" in body:

        version = _version(body["version"])
        current = store.get(body["draft_id"])
        if current is None or current.version != version:
            raise DraftConflict("The draft has changed or is missing.")
    with_machine = _with_machine(body, current, machine)
    usual = current.values.communication if current else usual_communication(with_machine)
    values = DraftValues(
        body["name"],
        body["description"],
        body["max_sleep_seconds"],
        body.get("communication", usual),
        with_machine,
        current.values.size if current and with_machine else None,
        current.values.context_hidden if current else catalog is not None and catalog.named,
        current.values.internet if current else True,
        current.values.end_early if current else False,
    )
    if "draft_id" in body:
        return _public(store.update(body["draft_id"], body["version"], values))
    model = catalog.for_new(store, shown) if catalog and catalog.named else {}
    return _public(store.create(values, **model, models=catalog.current if catalog else None))
