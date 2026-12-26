"""Put the parts of one life together: the archive, the model's memory, the tools, the model's
machine when the model has one, the health lines, and the loop."""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from .archive import Archive
from .config import Settings
from . import guest_files
from .activity import SharedEmbedder
from .control import host_log
from .embed import Embedder, FastEmbedder
from .file_carrier import Carrier
from .health import Health, Sampler
from .journal import Journal
from .life_folder import record_context_settings, settings_in_force
from .loop import Harness, ModelServer
from .model import ModelClient
from .naming import unsaid
from .notes import NotesFile
from .search import Searcher
from .startguard import startup_store
from .store import Store
from .tools import ToolBox
from .usage import UsageLog
from .post import PostMachine, as_shown, his_home, posix_zone
from .watches import attach as attach_watches
from .world.files import Files, FolderFiles, ShellFiles
from .world_tools import World, register


def build(settings: Settings, model: ModelClient, description: str, *,
          embedder: Optional[Embedder] = None, clock: Callable[[], float] = time.time,
          sleeper: Callable[[float], None] = time.sleep, files: Optional[Files] = None,
          world: Optional[World] = None, server: Optional[ModelServer] = None,
          stopping: Optional[threading.Event] = None,
          progress: Optional[Callable[[str], None]] = None,
          health_sampler: Optional[Sampler] = None,
          switched: Optional[threading.Event] = None) -> Harness:
    """`world`, if given, adds the model's machine's four tools, and the model's notes file and
    journal copies are then the ones on that machine (`world.files`). Without
    one the life is memory-only and those files are the folder
    `settings.world_dir`, or `files` (tests use this to make them fail).
    `server`, if given, is started with the life, stopped at its end and while
    the owner uses the PC."""
    if world is not None and files is not None:
        raise ValueError("a world brings its own files; do not give files as well")
    settings.make_dirs()
    store = (startup_store if server is not None else Store)(settings.db_path, clock)
    try:





        upcoming = settings_in_force(settings, store)
        record_context_settings(settings, store)
    except BaseException:
        store.close()
        raise
    archive = Archive(store)
    shared = SharedEmbedder(
        embedder or FastEmbedder(settings.embedding_model, cache_dir=settings.embed_cache_dir)
    )
    searcher = Searcher(
        archive,
        shared,
        embed_cap_chars=settings.result_cap_chars,
        vectors_path=settings.vectors_path,
    )
    searcher.bounded_search = settings.bounded_search
    files = world.files if world is not None else files or FolderFiles(settings.world_dir)


    his_edits = world is not None



    pieces = getattr(model, "text_pieces", None)
    notes = NotesFile(files, archive, settings.notes_cap_chars, his_edits=his_edits,
                      path=settings.notes_path,
                      outside_record_seconds=settings.notes_outside_record_seconds,
                      max_tokens=settings.notes_max_tokens,
                      count_tokens=None if pieces else getattr(model, "count_text", None),
                      token_pieces=pieces)
    journal = Journal(files, archive, his_edits=his_edits, tz=settings.shown_timezone,
                      renamed=settings.new_names,
                      log=lambda text: host_log(settings.host_log_path, text,
                                                settings.log_max_bytes))
    journal.unsaid = unsaid(settings)
    if settings.files_record and world is not None:


        from .ownerview import note_harness_writes
        journal.noter = lambda entries: note_harness_writes(settings, entries, clock())


    toolbox = ToolBox(as_shown(settings, store), archive, searcher, notes)
    if world is not None:
        register(toolbox, world)
    health = Health(settings, store, server, sampler=health_sampler,
                    machine=world.shell if world is not None else None)
    h = Harness(settings, store, archive, searcher, notes, journal, UsageLog(store), model, toolbox,
                description, sleeper, server=server, stopping=stopping, progress=progress, health=health,
                switched=switched)
    shared.log = h._log
    h.next_context = upcoming
    runs = getattr(world, "runs", None) if world is not None else None
    if runs is not None and settings.stop_cut_runs:




        h.cut_runs, h.cut_shell = runs, world.shell

        def calm() -> bool:
            return not (h.stopping.is_set() or h._cut_now or h.control.emergency())
        runs.inline_ok = calm
        runs.ender = lambda tokens, seconds: world.shell.end_runs(
            tokens, seconds, give_up=lambda: not calm())
    if settings.set_watch and world is not None:


        attach_watches(h, world.shell)
    if settings.post_program:


        if world is None or not isinstance(world.files, ShellFiles):
            store.close()
            raise ValueError("door = \"app\" needs the model's machine, its files reached through its "
                             "shell; this life has none")



        h.post = PostMachine(world.shell, root=world.files.root, home=his_home(settings),
                             max_chars=settings.read_cap_chars,
                             zone=posix_zone(settings.shown_timezone, store.clock()),
                             stop=lambda: not h._worker_allowed(),
                             gate=settings.handover_gate_tokens,
                             crossing=settings.gate_after_crossing,
                             says_read=settings.post_list_says_read)
        h.post.quiet = getattr(settings, "quiet_rollover", False)
        h.post.safe_send = settings.post_safe_send
        h.post.send_files = settings.sends_files
    if settings.takes_files and world is not None and guest_files.supported(world.shell):
        if settings.world == "sandbox":
            from .sandbox_files import SandboxGuest
            from .sandbox_paths import workspace

            guest = SandboxGuest(workspace(settings.data_dir.parent), "/home/sandbox")
            (workspace(settings.data_dir.parent) / "home" / "Downloads").mkdir(parents=True, exist_ok=True)
        else:
            guest = guest_files.of_life(settings, world.shell, lambda: not h._worker_allowed())
        h.carrier = Carrier(
            settings,
            guest,
            allowed=h._worker_allowed,
            log=h._log,
            note=h._post_note_now if settings.files_record else lambda entries: None,
            landed=h.switched.set,
        )

        h.toolbox.guest_files = h.carrier.guest
    if getattr(settings, "background_tools", False):
        from .tool_worker import attach

        attach(h, world)
    return h
