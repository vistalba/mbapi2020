"""Replay the recording of a car in a real Home Assistant, without a car and without a network.

A recording comes from a user, see custom_components/mbapi2020/recording.py.
Each folder in tests/vehicles is one virtual car:

    recording.json   what the car reported
    expected.json    the states every entity had to go through

Add a car from the answer of the action mbapi2020.recording_stop, then check expected.json by hand once,
a wrong state in it would be taken for a correct one from then on:

    python -m tests.replay add ~/Downloads/recording.txt glc400-eq-dc-charging

After a wanted change of the states:

    python -m tests.replay update [name]
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import inspect
import json
from pathlib import Path
import sys
import tempfile
import time
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, patch

from google.protobuf.json_format import ParseDict
import yaml

from custom_components.mbapi2020 import app_version, coordinator as coordinator_module, oauth, webapi, websocket
from custom_components.mbapi2020.const import DOMAIN
from custom_components.mbapi2020.proto import vehicle_events_pb2
from custom_components.mbapi2020.recording import START
from homeassistant import config_entries, core, loader
from homeassistant.helpers import (
    area_registry as ar,
    category_registry as cr,
    device_registry as dr,
    entity,
    entity_registry as er,
    floor_registry as fr,
    frame,
    issue_registry as ir,
    label_registry as lr,
    restore_state,
    translation,
)

from .fixtures.build import SYNTH_VIN

VEHICLES = Path(__file__).parent / "vehicles"
RECORDING = "recording.json"
EXPECTED = "expected.json"
LAST_COMMAND = "last command"

_REGISTRIES = (
    ar,
    cr,
    dr,
    er,
    fr,
    ir,
    lr,
    restore_state,
)

Expected = dict[str, dict[str, Any]]


def _messages(steps: list[dict[str, Any]]):
    """Yield the messages of a recording as they came from the websocket."""
    status: dict[str, Any] = {}
    for number, step in enumerate(steps):
        message = vehicle_events_pb2.PushMessage()
        if "changes" in step:
            for name in step.get("removed", ()):
                status.pop(name, None)
            status.update(step["changes"])
            full = step.get("full", False)
            update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
            ParseDict(status if full else step["changes"], update, ignore_unknown_fields=True)
            for field, attribute in update.ListFields():
                if field.message_type is not None:
                    # A recording has no times, only the order counts
                    attribute.metadata.timestamp.seconds = START + number
            update.fin_or_vin = SYNTH_VIN
            update.full_update = full
        elif "command_status" in step:
            values = step["command_status"]
            updates = message.apptwin_command_status_updates_by_vin.updates_by_vin[SYNTH_VIN]
            updates.vin = SYNTH_VIN
            ParseDict({"type": values["type"], "state": values["state"]}, updates.updates_by_pid[1])
            for code in values["errors"]:
                updates.updates_by_pid[1].errors.add().code = code
        else:
            # A sent command is kept to understand the recording, its answers follow
            continue
        yield message


async def _start_home_assistant(config_dir: str) -> core.HomeAssistant:
    hass = core.HomeAssistant(config_dir)
    loader.async_setup(hass)
    if hasattr(frame, "async_setup"):
        frame.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    entity.async_setup(hass)
    translation.async_setup(hass)
    for registry in _REGISTRIES:
        if hasattr(registry, "async_setup"):
            registry.async_setup(hass)
    # Together, because they wait for each other
    await asyncio.gather(
        *(registry.async_load(hass) for registry in _REGISTRIES), hass.config_entries.async_initialize()
    )
    hass.config.components.add("http")
    hass.set_state(core.CoreState.running)
    return hass


def _config_entry() -> config_entries.ConfigEntry:
    values = {
        "version": 1,
        "minor_version": 1,
        "domain": DOMAIN,
        "title": "Replay",
        "data": {"region": "Europe", "username": "user", "token": {"expires_at": time.time() + 9999}},
        "source": "user",
        "unique_id": "replay",
        "options": {},
        "discovery_keys": MappingProxyType({}),
        "subentries_data": None,
    }
    known = inspect.signature(config_entries.ConfigEntry.__init__).parameters
    return config_entries.ConfigEntry(**{key: value for key, value in values.items() if key in known})


def _answers(recording: dict[str, Any]) -> dict[Any, dict[str, Any]]:
    """Return what the backend answers instead of the network."""
    car = {
        "vin": SYNTH_VIN,
        "fin": SYNTH_VIN,
        "licensePlate": "Replay",
        "isOwner": True,
        "salesRelatedInformation": {"baumuster": {"baumusterDescription": recording.get("model") or ""}},
    }
    return {
        webapi.WebApi: {
            "_request": {},
            "get_user_info": {"assignedVehicles": [car]},
            "get_car_capabilities": {"features": recording["features"], "vehicle": recording["vehicle"]},
            "get_car_capabilities_commands": {"commands": recording["commands"]},
            "get_car_geofencing_violations": [],
            "get_charging_transactions": None,
            "get_car_p2b_data_via_rest": None,
        },
        oauth.Oauth: {"async_get_cached_token": {"access_token": "token"}},
        websocket.Websocket: {"async_connect": None, "async_stop": None},
        app_version.AppVersionManager: {"async_refresh": False},
    }


async def _replay(recording: dict[str, Any], config_dir: str) -> Expected:
    hass = await _start_home_assistant(config_dir)
    entry = _config_entry()
    messages = _messages(recording["steps"])
    seen: Expected = {}

    def note(key: str, state: str, unit: str | None = None) -> None:
        values = seen.setdefault(key, {"unit": unit, "states": []} if unit else {"states": []})
        if not values["states"] or values["states"][-1] != state:
            values["states"].append(state)

    def note_all() -> None:
        registry = er.async_get(hass)
        for state in hass.states.async_all():
            if registered := registry.async_get(state.entity_id):
                key = f"{state.domain}.{registered.unique_id.replace(SYNTH_VIN.lower(), '').strip('_')}"
                note(key, state.state, state.attributes.get("unit_of_measurement"))

    async def connect(_self: Any, on_data: Any = None) -> None:
        # The answer to a new connection is the full status of the car
        on_data(next(messages))

    with patch.object(websocket.Websocket, "async_connect", connect):
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
    if entry.state is not config_entries.ConfigEntryState.LOADED:
        raise RuntimeError(f"The integration did not start: {entry.state}, {entry.reason}")

    client = hass.data[DOMAIN][entry.entry_id].client
    note_all()
    for message in messages:
        client.on_data(message)
        await hass.async_block_till_done()
        note_all()
        if message.WhichOneof("msg") == "apptwin_command_status_updates_by_vin":
            car = client.cars[SYNTH_VIN]
            command = (car.last_command_type, car.last_command_state, car.last_command_error_code)
            note(LAST_COMMAND, " ".join(str(part.value) for part in command if part.value))

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_stop(force=True)
    return dict(sorted(seen.items()))


def replay(recording: dict[str, Any]) -> Expected:
    """Return the states every entity goes through, each one only when it changes."""
    if not recording["steps"] or not recording["steps"][0].get("full"):
        raise ValueError("The recording does not start with the full status of the car.")
    with ExitStack() as stack, tempfile.TemporaryDirectory() as config_dir:
        for target, methods in _answers(recording).items():
            for name, answer in methods.items():
                stack.enter_context(patch.object(target, name, AsyncMock(return_value=answer)))
        stack.enter_context(patch.object(coordinator_module, "async_get_clientsession", lambda *args, **kwargs: None))
        return asyncio.run(_replay(recording, config_dir))


def differences(expected: Expected, received: Expected) -> list[str]:
    """Return one line for each entity that differs."""
    lines = []
    for key in sorted(expected.keys() | received.keys()):
        old, new = expected.get(key), received.get(key)
        if old == new:
            continue
        if old is None or new is None:
            lines.append(f"{key}: {'new' if old is None else 'missing'}")
        elif old.get("unit") != new.get("unit"):
            lines.append(f"{key}: unit {old.get('unit')} is now {new.get('unit')}")
        else:
            index = next(
                (i for i, (a, b) in enumerate(zip(old["states"], new["states"], strict=False)) if a != b),
                min(len(old["states"]), len(new["states"])),
            )
            lines.append(
                f"{key}: from change {index} expected {old['states'][index : index + 3]},"
                f" received {new['states'][index : index + 3]}"
            )
    return lines


def _write(path: Path, data: dict[str, Any], lines_of: str | None = None) -> None:
    """Write JSON with one line for each entity or step, so a change is readable in a diff."""

    def compact(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))

    parts = [
        f"{json.dumps(key)}: [\n  {',\n  '.join(map(compact, value))}\n ]"
        if key == lines_of
        else f"{json.dumps(key)}: {compact(value)}"
        for key, value in data.items()
    ]
    path.write_text("{\n " + ",\n ".join(parts) + "\n}\n", encoding="utf-8")


def add(source: Path, name: str) -> Path:
    """Create a virtual car from a recording, as the YAML Home Assistant shows or as JSON."""
    recording = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(recording, dict) or not {"format", "steps"} <= recording.keys():
        raise ValueError("The file is not the answer of the action mbapi2020.recording_stop.")
    folder = VEHICLES / name
    folder.mkdir(parents=True)
    _write(folder / RECORDING, recording, "steps")
    update(folder)
    return folder


def update(folder: Path) -> None:
    """Write the current states as the expected ones."""
    _write(folder / EXPECTED, replay(json.loads((folder / RECORDING).read_text(encoding="utf-8"))))


def main(arguments: list[str]) -> None:
    """Run the command line."""
    match arguments:
        case ["add", source, name]:
            print(f"Created {add(Path(source).expanduser(), name)}, please check {EXPECTED} by hand.")  # noqa: T201
        case ["update", *names]:
            for folder in sorted(VEHICLES.iterdir()):
                if not names or folder.name in names:
                    update(folder)
        case _:
            print(__doc__)  # noqa: T201


if __name__ == "__main__":
    main(sys.argv[1:])
