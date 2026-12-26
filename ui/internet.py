"""The switch "Internet" of the open run, on its page (harness/internet_switch.py does it)."""

from __future__ import annotations

import json

from harness import internet_switch
from harness.power import VmPaths

from .life import WindowError


def _sandbox_state(run, machine) -> dict:
    try:
        choice = internet_switch.wanted(run)
        on = choice.on
        since = choice.changes[-1][0] if choice.changes else None
    except ValueError:
        on, since = False, None
    try:
        said = json.loads((machine / "internet.json").read_text(encoding="utf-8"))
        carried = said.get("on") is on
    except (OSError, ValueError):
        carried = False
    return {
        "state": "on" if on else "off",
        "on": on,
        "since": since,
        "carried": carried,
        "words": "" if on else "The internet is off. Its computer has no connection until you switch it on.",
    }


def _sandbox_switch(run, machine, on: bool) -> dict:
    choice = internet_switch.remember(run, on)
    machine.mkdir(parents=True, exist_ok=True)
    (machine / "internet.json").write_text(
        json.dumps({"on": on, "id": choice.id, "run": ""}), encoding="utf-8"
    )
    return _sandbox_state(run, machine)

ROUTE = "/api/internet"
_NONE = {"has": False, "state": "on", "on": True, "since": None, "carried": False, "words": ""}


def _places(life):
    if life.mode.live and life.s.world == "sandbox":
        from harness.sandbox_paths import root

        return life.s.data_dir.parent, root(life.s.data_dir.parent)
    vm = VmPaths.for_life(life.s) if life.mode.live else None
    return life.s.data_dir.parent, vm and vm.root


def read(life) -> dict:
    run, machine = _places(life)
    if machine is None:
        return _NONE
    if life.s.world == "sandbox":
        return {"has": True, **_sandbox_state(run, machine)}
    return {"has": True, **internet_switch.state(run, machine).as_dict()}


def change(life, body: dict) -> dict:
    run, machine = _places(life)
    if machine is None:
        raise WindowError("This run has no computer of its own, so there is no internet to switch.")
    if body.keys() != {"on"} or type(body["on"]) is not bool:
        raise WindowError("The internet switch needs an explicit on or off choice.")
    if life.s.world == "sandbox":
        return {"has": True, **_sandbox_switch(run, machine, body["on"])}
    try:
        found = internet_switch.switch(run, machine, body["on"])
    except internet_switch.SwitchError as error:
        raise WindowError(str(error)) from None
    return {"has": True, **found.as_dict()}
