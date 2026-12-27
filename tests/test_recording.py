"""A recording shows what the car reported and nothing that identifies the car or the user."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from custom_components.mbapi2020 import recording as recording_module
from custom_components.mbapi2020.const import DOMAIN
from custom_components.mbapi2020.proto import client_pb2, vehicle_events_pb2
from custom_components.mbapi2020.recording import (
    START,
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
        vehicle_information={"baumuster": "540632", "vin": SYNTH_VIN},
        features={"dcCharging": True, "name": SECRET},
        capabilities={
            "commands": [
                {
                    "commandName": "BATTERY_MAX_SOC_CONFIGURE",
                    "isAvailable": True,
                    "additionalInformation": [SECRET],
                    "reasonDetails": "CkdD2rOdKBBx_jNHO1msK9sf",
                    "reasons": ["NOT_SUPPORTED_BY_VEHICLE", SECRET],
                    "parameters": [
                        {"parameterName": "MAX_SOC", "minValue": 50, "maxValue": 100, "steps": 10, "allowedEnums": None}
                    ],
                }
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
    assert recorder.stop(SYNTH_VIN)
    recorder.message(client, status(soc=43))

    (recording,) = recorder.recordings([SYNTH_VIN])
    first, *others = recording["steps"]
    assert first["full"] and {name: values["value"] for name, values in first["changes"].items()} == {
        "soc": "41",
        "odo": "1000",
    }
    assert [
        (step["t"], {name: values["value"] for name, values in step["changes"].items()}, step.get("removed"))
        for step in others
    ] == [(30, {"soc": "42"}, None), (60, {}, ["odo"])]
    assert (recording["duration"], recording["stopped"], recording["recorded"]) == (60, "user", "2026-12")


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
    (recording,) = recorder.recordings([SYNTH_VIN])
    text = json.dumps(recording)

    for secret in (SECRET, SYNTH_VIN, "47.12", "8.65", "2026-12-26", "14:10", "CkdD2"):
        assert secret not in text
    assert recording["steps"][0]["changes"]["soc"]["display_value"] == "41"
    assert recording["vehicle"] == {"baumuster": "540632"}
    assert recording["features"] == {"dcCharging": True}
    assert recording["commands"][0]["reasons"] == ["NOT_SUPPORTED_BY_VEHICLE"]
    assert recording["commands"][0]["parameters"][0]["maxValue"] == 100


def test_times_are_moved(clock: SimpleNamespace) -> None:
    """Every recording starts at the same moment, the distances stay."""
    client, recorder = make_car_client(), VehicleRecorder()
    message = status(full=True, soc=40, vtime=int(NOW.timestamp()) - 60, endofchargetime=870)
    update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
    update.charging_prediction_max_soc.value.predicted_end_time.seconds = int(NOW.timestamp()) + 3600
    recorder.message(client, message)
    recorder.start(client, SYNTH_VIN)

    changes = recorder.recordings([SYNTH_VIN])[0]["steps"][0]["changes"]
    assert changes["soc"]["metadata"]["timestamp"] == "2024-01-01T00:00:00Z"
    assert changes["charging_prediction_max_soc"]["value"]["predicted_end_time"] == "2024-01-01T01:00:00Z"
    assert changes["vtime"]["value"] == str(START - 60)
    assert "endofchargetime" not in changes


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

    steps = recorder.recordings([SYNTH_VIN])[0]["steps"]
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

    (recording,) = recorder.recordings([SYNTH_VIN])
    assert recording["stopped"] == "limit"
    assert 0 < len(recording["steps"]) < 20
    assert not recorder.stop(SYNTH_VIN)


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
            async_register=lambda domain, name, handler, schema=None: handlers.update({name: handler})
        ),
    )
    setup_services(hass)

    def call(name: str, vin: str = SYNTH_VIN) -> None:
        with pytest.raises(StopIteration):
            handlers[name](SimpleNamespace(data={"vin": vin})).send(None)

    call("recording_start")
    assert async_get_recorder(hass).running(SYNTH_VIN)
    call("recording_stop")
    assert not async_get_recorder(hass).running(SYNTH_VIN)
    for name, vin in (("recording_stop", SYNTH_VIN), ("recording_start", "unknown")):
        with pytest.raises(ServiceValidationError):
            call(name, vin)
