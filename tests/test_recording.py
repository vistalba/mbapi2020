"""A recording shows what the car reported and nothing that identifies the car or the user."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from custom_components.mbapi2020 import recording as recording_module, recording_attributes as attributes_module
from custom_components.mbapi2020.const import DOMAIN
from custom_components.mbapi2020.proto import client_pb2, vehicle_events_pb2
from custom_components.mbapi2020.recording import (
    VehicleRecorder,
    async_get_recorder,
    async_record_command,
    async_record_message,
)
from custom_components.mbapi2020.services import setup_services
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .conftest import SYNTH_VIN, make_client

NOW = datetime(2026, 12, 26, 14, 10, tzinfo=dt_util.UTC)
SECRET = "Example Street"  # noqa: S105 - not a password
PIN = "4711"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Return a clock the test can move."""
    time = SimpleNamespace(now=NOW)
    monkeypatch.setattr(recording_module.dt_util, "utcnow", lambda: time.now)
    return time


def make_car_client(**kwargs):
    """Return a client with a car."""
    client = make_client(**kwargs)
    client.cars[SYNTH_VIN] = SimpleNamespace(
        baumuster_description="GLC 400",
        vehicle_information={"headUnitType": "GEN20XI3", "baumuster": "540632", "vin": SYNTH_VIN},
        features={"dcCharging": True, "variableOpenableWindow": True, "auxHeat": False, "name": SECRET},
        capabilities={
            "commands": [
                {"commandName": "SUNROOF_OPEN", "isAvailable": True},
                {"commandName": "WINDOWS_OPEN", "isAvailable": False, "reasons": ["NOT_SUPPORTED_BY_VEHICLE"]},
                {
                    "commandName": "BATTERY_MAX_SOC_CONFIGURE",
                    "isAvailable": True,
                    "additionalInformation": [SECRET],
                    "reasonDetails": "CkdD2rOdKBBx_jNHO1msK9sf",
                    "reasons": ["NOT_SUPPORTED_BY_VEHICLE", SECRET],
                    "parameters": [
                        {"parameterName": "MAX_SOC", "minValue": 50, "maxValue": 100, "steps": 10, "allowedEnums": None}
                    ],
                },
            ]
        },
    )
    return client


def status(full: bool = False, **values: float):
    """Return a status of the car measured now."""
    message = vehicle_events_pb2.PushMessage()
    update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
    update.fin_or_vin = SYNTH_VIN
    update.full_update = full
    for name, value in values.items():
        getattr(update, name).value = value
        getattr(update, name).metadata.timestamp.seconds = int(NOW.timestamp())
    return message


def fill(message, depth: int = 0) -> None:
    """Write a text into every text field and a time into every timestamp of a message."""
    for field in message.DESCRIPTOR.fields:
        value = getattr(message, field.name)
        if field.message_type is None:
            if field.type == field.TYPE_STRING and not hasattr(value, "append"):
                setattr(message, field.name, SECRET)
        elif field.message_type.full_name == "google.protobuf.Timestamp" and not hasattr(value, "add"):
            value.seconds = int(NOW.timestamp())
        elif hasattr(value, "add"):
            fill(value.add(), depth + 1)
        elif depth < 8 and not hasattr(value, "values"):
            value.SetInParent()
            fill(value, depth + 1)


def test_only_changes_are_recorded(clock: SimpleNamespace) -> None:
    """The recording starts with the full status the car had, then only changes follow."""
    client, recorder = make_car_client(), VehicleRecorder()
    recorder.message(client, status(full=True, soc=40, odo=1000))
    recorder.message(client, status(soc=41))

    recorder.start(client, SYNTH_VIN)
    clock.now += timedelta(seconds=30)
    recorder.message(client, status(soc=41))
    recorder.message(client, status(soc=42))
    clock.now += timedelta(seconds=30)
    recorder.message(client, status(full=True, soc=42, odo=1000))
    recorder.message(client, status(full=True, soc=42))
    recorder._recordings[SYNTH_VIN].stop("user")
    recorder.message(client, status(soc=43))

    recording = recorder.stop(SYNTH_VIN)
    first, *others = recording["steps"]
    assert first["full"] and {name: values["value"] for name, values in first["changes"].items()} == {
        "soc": "41",
        "odo": "10000",
    }
    assert [
        ({name: values["value"] for name, values in step["changes"].items()}, step.get("removed")) for step in others
    ] == [({"soc": "42"}, None), ({}, ["odo"])]
    assert (recording["stopped"], recording["recorded"]) == ("user", 2026)


def test_no_text_gets_into_a_recording(clock: SimpleNamespace) -> None:
    """Every text field of the message definition is filled, also the ones added later."""
    client, recorder = make_car_client(), VehicleRecorder()
    message = status(full=True)
    update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
    fill(update)
    update.fin_or_vin = SYNTH_VIN
    update.full_update = True
    update.soc.display_value = "41"
    update.position_lat.value = 47.123456
    update.position_long.value = 8.654321
    # A field the definition does not know
    update.MergeFromString(bytes([0xC2, 0x3E, len(SECRET)]) + SECRET.encode())
    assert SECRET.encode() in message.SerializeToString()

    recorder.message(client, message)
    recorder.start(client, SYNTH_VIN)
    recording = recorder.stop(SYNTH_VIN)
    text = json.dumps(recording)

    for secret in (SECRET, SYNTH_VIN, "47.12", "8.65", "2026-", "14:10", str(int(NOW.timestamp()))[:6], "CkdD2"):
        assert secret not in text
    assert recording["steps"][0]["changes"]["soc"]["display_value"] == "41"
    assert '"timestamp"' not in text


def test_equipment_is_no_fingerprint(clock: SimpleNamespace) -> None:
    """Only what decides which entities a car gets is recorded."""
    client, recorder = make_car_client(), VehicleRecorder()
    recorder.start(client, SYNTH_VIN)
    recording = recorder.stop(SYNTH_VIN)

    assert recording["vehicle"] == {"headUnitType": "GEN20XI3", "baumuster": "540632"}
    assert recording["features"] == {"variableOpenableWindow": True}
    (command,) = recording["commands"]
    assert command["commandName"] == "BATTERY_MAX_SOC_CONFIGURE"
    assert command["parameters"][0]["maxValue"] == 100


def test_all_used_capabilities_are_recorded() -> None:
    """A capability an entity looks at is missing in the replay when it is not recorded."""
    used: set[str] = set()
    for path in Path(recording_module.__file__).parent.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        used.update(re.findall(r'features\.get\("(\w+)"', source))
        for names in re.findall(r"check_capabilities\(\s*\[(.*?)\]", source, re.DOTALL):
            used.update(re.findall(r'"(\w+)"', names))

    assert used
    assert used <= recording_module.USED_CAPABILITIES


@pytest.mark.parametrize(
    ("name", "values", "expected"),
    [
        ("odo", (323, 372, 9999, 10001), [10000, 20000]),
        ("serviceintervaldays", (725, 724, 0, -12), [800, 0, -100]),
        ("distance_start", (0, 0.4, 6.2, 9.9, 48.9), [0, 10, 50]),
        ("distance_reset", (301.5, 350.5), [400]),
        ("driven_time_reset", (411, 507), [500, 600]),
        ("average_speed_start", (35.2, 30.8), [40]),
        ("rangeelectric", (266, 265, 261, 260), [270, 260]),
        ("driven_time_start", (10, 11, 12), [10, 20]),
        ("charging_power", (38.8, 111.4), [38.8, 111.4]),
        ("electricconsumptionstart", (22.5, 23.6), [25]),
        ("remote_start_temperature", (17.5, 18.0), [17.5, 18]),
        ("soc", (48, 49), [48, 49]),
        ("tirepressure_front_left", (290.0, 292.5), [290, 292.5]),
    ],
)
def test_numbers_are_rounded(clock: SimpleNamespace, name: str, values: tuple, expected: list) -> None:
    """A drive cannot be traced, and steps that say the same are left out."""
    client, recorder = make_car_client(), VehicleRecorder()
    recorder.start(client, SYNTH_VIN)
    for value in values:
        message = status(**{name: value})
        attribute = getattr(message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN], name)
        if hasattr(attribute, "display_value"):
            attribute.display_value = str(value)
        recorder.message(client, message)

    attributes = [step["changes"][name] for step in recorder.stop(SYNTH_VIN)["steps"]]
    # The value 0 is not part of the message
    assert [float(attribute.get("value", 0)) for attribute in attributes] == expected
    assert all(
        float(attribute["display_value"]) == value
        for attribute, value in zip(attributes, expected, strict=True)
        if "display_value" in attribute
    )


def _nested_names(message, prefix: str = "") -> set[str]:
    """Return the names of all fields in a message."""
    names = set()
    for field in message.fields:
        if field.message_type and not field.message_type.full_name.startswith("google."):
            if field.name != "metadata":
                names |= _nested_names(field.message_type, f"{prefix}{field.name}.")
        else:
            names.add(f"{prefix}{field.name}")
    return names


def test_somebody_looked_at_every_attribute() -> None:
    """Fails for a new attribute of the definition. What to do: see recording_attributes.py."""
    fields = vehicle_events_pb2.VehicleStatusUpdate.DESCRIPTOR.fields_by_name
    names = {name for name, field in fields.items() if field.message_type}
    names |= {
        f"{name}.{part}"
        for name in attributes_module.NESTED
        for part in _nested_names(fields[name].message_type.fields_by_name["value"].message_type)
    }
    nested = {f"{name}.{part}" for name, parts in attributes_module.NESTED.items() for part in parts}
    lists = [
        attributes_module.SKIPPED,
        attributes_module.ROUNDED.keys(),
        attributes_module.EXACT,
        attributes_module.STATES,
        attributes_module.NESTED.keys(),
        nested,
    ]

    assert names - set().union(*lists) == set(), "in no list"
    assert set().union(*lists) - names == set(), "not in the definition"
    assert sum(map(len, lists)) == len(names), "in two lists"
    for name in attributes_module.STATES:
        value = fields[name].message_type.fields_by_name["value"]
        assert value.enum_type or value.type == value.TYPE_BOOL, f"{name} is a number"


def test_unknown_data_is_left_out_and_named(clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """We learn that there is something new, not what it says."""
    monkeypatch.setattr(recording_module, "EXACT", attributes_module.EXACT - {"soc"})
    monkeypatch.setattr(
        recording_module, "NESTED", {**attributes_module.NESTED, "charge_inlets": frozenset({"coupler_state"})}
    )
    client, recorder = make_car_client(), VehicleRecorder()
    message = status(full=True, soc=41, max_soc=80, vtime=1)
    update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
    inlet = update.charge_inlets.value.add()
    inlet.coupler_state, inlet.lock_state = 1, 1
    # Fields the definition does not know: 1000 of the car, 100 of an attribute
    update.MergeFromString(bytes([0xC2, 0x3E, len(SECRET)]) + SECRET.encode())
    update.max_soc.MergeFromString(bytes([0xA0, 0x06, 0x7B]))
    recorder.message(client, message)
    recorder.start(client, SYNTH_VIN)
    recording = recorder.stop(SYNTH_VIN)

    changes = recording["steps"][0]["changes"]
    assert changes.keys() == {"max_soc", "charge_inlets"}
    assert [*changes["charge_inlets"]["value"][0]] == ["coupler_state"]
    # Known and left out for good, like vtime, is not worth a word
    assert recording["not_recorded"] == ["charge_inlets.lock_state", "field 1000", "max_soc.field 100", "soc"]
    assert SECRET not in json.dumps(recording)


def test_times_in_a_value(clock: SimpleNamespace) -> None:
    """A prediction is kept, without the time of day it holds."""
    client, recorder = make_car_client(), VehicleRecorder()
    message = status(full=True)
    update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
    update.charging_prediction_max_soc.value.predicted_end_time.seconds = int(NOW.timestamp())
    update.charging_prediction_max_soc.value.predicted_electrical_energy_range = 523
    recorder.message(client, message)
    recorder.start(client, SYNTH_VIN)

    value = recorder.stop(SYNTH_VIN)["steps"][0]["changes"]["charging_prediction_max_soc"]["value"]
    assert value == {"predicted_end_time": "2024-01-01T00:00:00Z", "predicted_electrical_energy_range": "530"}


def test_command_without_pin_and_time(clock: SimpleNamespace) -> None:
    """A command and its answers are recorded with the settings, not with the PIN."""
    client, recorder = make_car_client(), VehicleRecorder()
    client._hass = SimpleNamespace(data={recording_module._DATA_RECORDER: recorder})
    recorder.start(client, SYNTH_VIN)

    command = client_pb2.ClientMessage().commandRequest
    command.vin = SYNTH_VIN
    command.request_id = "6f1c2b1e-0c1d"
    command.windows_move.pin = PIN
    command.windows_move.front_left.value = 10
    async_record_command(client, command)
    command.zev_preconditioning_start.departure_time = 870
    async_record_command(client, command)
    answer = vehicle_events_pb2.PushMessage()
    result = answer.apptwin_command_status_updates_by_vin.updates_by_vin[SYNTH_VIN].updates_by_pid[7]
    result.request_id = "6f1c2b1e-0c1d"
    result.type, result.state = 1, 2
    error = result.errors.add()
    error.code, error.message = "CMD_FAILED", SECRET
    async_record_message(client, answer)

    steps = recorder.stop(SYNTH_VIN)["steps"]
    assert steps[0]["command"] == {"windows_move": {"front_left": {"value": 10}}}
    assert steps[1]["command"] == {"zev_preconditioning_start": {}}
    assert steps[2]["command_status"]["errors"] == ["CMD_FAILED"]
    for secret in (PIN, SECRET, SYNTH_VIN, "6f1c2b1e", "870"):
        assert secret not in json.dumps(steps)


@pytest.mark.parametrize("limit", ["MAX_BYTES", "MAX_SECONDS"])
def test_recording_ends_at_the_limit(clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    """A forgotten recording does not fill the memory."""
    monkeypatch.setattr(recording_module, limit, 600)
    client, recorder = make_car_client(), VehicleRecorder()
    recorder.start(client, SYNTH_VIN)
    for soc in range(1, 50):
        clock.now += timedelta(seconds=60)
        recorder.message(client, status(soc=soc))

    assert recorder.running(SYNTH_VIN) is None
    recording = recorder.stop(SYNTH_VIN)
    assert recording["stopped"] == "limit"
    assert 0 < len(recording["steps"]) < 20


def test_excluded_car_is_not_kept(clock: SimpleNamespace) -> None:
    """Nothing of an excluded car stays in memory."""
    recorder = VehicleRecorder()
    recorder.message(make_client(excluded_cars=[SYNTH_VIN]), status(full=True, soc=40))

    assert recorder._status == {}


def test_failure_does_not_stop_the_processing() -> None:
    """The recording is an extra."""
    client = make_client()
    client._hass = SimpleNamespace(data={recording_module._DATA_RECORDER: None})

    async_record_message(client, status(soc=40))
    async_record_command(client, None)


def test_actions(clock: SimpleNamespace) -> None:
    """The actions start and stop the recording, also without a connection."""
    handlers = {}
    client = make_car_client()
    hass = SimpleNamespace(
        data={DOMAIN: {"entry": SimpleNamespace(client=client)}},
        services=SimpleNamespace(
            async_register=lambda domain, name, handler, schema=None, **_kwargs: handlers.update({name: handler})
        ),
    )
    setup_services(hass)

    def call(name: str, vin: str = SYNTH_VIN):
        with pytest.raises(StopIteration) as result:
            handlers[name](SimpleNamespace(data={"vin": vin})).send(None)
        return result.value.value

    with pytest.raises(ServiceValidationError):
        call("recording_stop")
    call("recording_start")
    assert async_get_recorder(hass).running(SYNTH_VIN)
    recording = call("recording_stop")
    assert recording["stopped"] == "user"
    assert not async_get_recorder(hass).running(SYNTH_VIN)
    # The answer was closed too early
    assert call("recording_stop") == recording
    with pytest.raises(ServiceValidationError):
        call("recording_start", "unknown")
