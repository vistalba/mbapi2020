"""Record what a car reports, so a drive or a charge can be replayed as a test without the car.

The user starts and stops a recording with an action and gets it with the diagnostics.
tests/replay.py feeds it back into the integration.

A recording is meant to be public. It is built from the message definition: numbers,
states and switches are taken over, texts are not, as only they can hold a name, an
address or an identifier. Fields the definition does not know are left out. The location
and attributes that hold a time of day are skipped, see SKIPPED_ATTRIBUTES, and all other
times are moved, so that every recording starts at the same moment.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime
import json
import re
from typing import TYPE_CHECKING, Any

from google.protobuf.json_format import MessageToDict

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import LOGGER
from .proto import vehicle_events_pb2

if TYPE_CHECKING:
    from .client import Client

FORMAT = 1
MAX_RECORDINGS = 3
MAX_SECONDS = 24 * 3600
# Size of a recording as JSON. Almost 4 hours of charging and driving take about 0.3 MB.
MAX_BYTES = 2_000_000

STOPPED_BY_USER = "user"
STOPPED_BY_LIMIT = "limit"

# Every recording starts here
START = int(datetime(2024, 1, 1, tzinfo=dt_util.UTC).timestamp())

SKIPPED_ATTRIBUTES = frozenset(
    {
        # The place
        "position_heading",
        "position_lat",
        "position_long",
        # The time of day, and with it the habits of the user
        "auxheattime1",
        "auxheattime2",
        "auxheattime3",
        "charging_break_clock_timer",
        "charging_timer",
        "departure_time_weekday",
        "departuretime",
        "departuretimesoc",
        "endof_charge_time_weekday",
        "endofchargetime",
        "next_departure_time",
        "next_departure_time_weekday",
        "remote_start_endtime",
        "weekly_profile",
        "weekly_set_h_u",
        # Identifiers
        "last_park_event_id",
        "remote_update_start_status",
    }
)
# What the entities and the device show of the car
VEHICLE_INFORMATION = (
    "baumuster",
    "modelYearCode",
    "starArchitecture",
    "headUnitType",
    "headUnitSoftwareVersion",
    "headUnitSoftwareVersionRaw",
    "mbOsVersion",
    "tcuType",
    "acMaxChargingPower",
    "dcMaxChargingPower",
    "dcMaxDischargingPower",
    "chargingSocket",
    "electricVehicleType",
    "fuelTypes",
    "productGroup",
    "drivingSide",
    "doorsCount",
    "sunroofType",
    "tirePressureMonitorType",
)

# 2020 to 2040, in seconds
_TIMESTAMPS = range(1577836800, 2208988800)
_READING = re.compile(r"-?\d{1,7}(?:[.,]\d{1,3})?")
_CODE = re.compile(r"[A-Za-z][A-Za-z_.-]{0,60}|\d{1,6}")
_CLOCK = re.compile(r"time|hour|minute|day|begin|end|expiration", re.IGNORECASE)


def _shifted(value: int, shift: int) -> int:
    """Move a timestamp in seconds or milliseconds, return every other number as it is."""
    if value in _TIMESTAMPS:
        return value - shift
    if value // 1000 in _TIMESTAMPS:
        return value - shift * 1000
    return value


def _clean(message: Any, shift: int) -> None:
    """Remove the texts and the unknown fields of a message and move its times, in place."""
    message.DiscardUnknownFields()
    for field, value in list(message.ListFields()):
        if field.message_type is not None and field.message_type.full_name == "google.protobuf.Timestamp":
            for timestamp in value if hasattr(value, "append") else [value]:
                timestamp.seconds = _shifted(timestamp.seconds, shift)
                timestamp.nanos = 0
        elif field.message_type is not None:
            for part in value.values() if hasattr(value, "values") else value if hasattr(value, "add") else [value]:
                if hasattr(part, "ListFields"):
                    _clean(part, shift)
        elif field.type in (field.TYPE_STRING, field.TYPE_BYTES):
            # Only the display value of a reading is text without being one
            if field.name != "display_value" or not _READING.fullmatch(value):
                message.ClearField(field.name)
        elif field.cpp_type in (field.CPPTYPE_INT32, field.CPPTYPE_INT64) and isinstance(value, int):
            setattr(message, field.name, _shifted(value, shift))


def _attributes(update: Any, shift: int) -> dict[str, dict[str, Any]]:
    """Return the attributes of a status of the car that may be recorded."""
    copy = type(update)()
    copy.CopyFrom(update)
    for name in SKIPPED_ATTRIBUTES:
        copy.ClearField(name)
    copy.ClearField("fin_or_vin")
    copy.ClearField("full_update")
    _clean(copy, shift)
    return MessageToDict(copy, preserving_proto_field_name=True)


def _without_time(attribute: dict[str, Any]) -> dict[str, Any]:
    """Return an attribute without the time it was measured."""
    metadata = {key: value for key, value in attribute.get("metadata", {}).items() if key != "timestamp"}
    return {**attribute, "metadata": metadata}


def _command_values(command: Any) -> dict[str, Any]:
    """Return the settings of a command, no texts such as the PIN and no times."""
    values: dict[str, Any] = {}
    for field, value in command.ListFields():
        if _CLOCK.search(field.name) or field.type in (field.TYPE_STRING, field.TYPE_BYTES):
            continue
        if field.message_type is None:
            if isinstance(value, (int, float)):
                name = field.enum_type and field.enum_type.values_by_number.get(value)
                values[field.name] = name.name if name else value
        elif hasattr(value, "ListFields"):
            values[field.name] = _command_values(value)
        elif hasattr(value, "add"):
            values[field.name] = [_command_values(part) for part in value]
    return values


def _capabilities(capabilities: Any) -> list[dict[str, Any]]:
    """Return the commands of a car with their limits and the reasons why one is not available."""

    def codes(values: Any) -> list[str] | None:
        return [value for value in values if _CODE.fullmatch(str(value))] if isinstance(values, list) else None

    commands = []
    for command in (capabilities or {}).get("commands") or []:
        if not isinstance(command, dict) or not _CODE.fullmatch(str(command.get("commandName"))):
            continue
        parameters = [
            {
                "parameterName": parameter.get("parameterName"),
                "allowedEnums": codes(parameter.get("allowedEnums")),
                "allowedBools": parameter.get("allowedBools"),
                **{key: parameter[key] for key in ("minValue", "maxValue", "steps") if key in parameter},
            }
            for parameter in command.get("parameters") or []
        ]
        commands.append(
            {
                "commandName": command["commandName"],
                "isAvailable": command.get("isAvailable") is True,
                "parameters": parameters or None,
                "reasons": codes(command.get("reasons")),
            }
        )
    return commands


@dataclass
class Recording:
    """The recording of one car."""

    header: dict[str, Any]
    started: datetime
    shift: int
    steps: list[dict[str, Any]] = dataclass_field(default_factory=list)
    stopped: str | None = None
    duration: int = 0
    _state: dict[str, Any] = dataclass_field(default_factory=dict)
    _size: int = 0

    def _add(self, step: dict[str, Any]) -> None:
        """Add a step, or stop when the recording gets too long."""
        seconds = int((dt_util.utcnow() - self.started).total_seconds())
        self._size += len(json.dumps(step, separators=(",", ":")))
        if seconds > MAX_SECONDS or self._size > MAX_BYTES:
            self.stopped = STOPPED_BY_LIMIT
            return
        self.duration = seconds
        self.steps.append({"t": seconds, **step})

    def status(self, update: Any, full: bool) -> None:
        """Record what changed. A full status without a change is left out."""
        attributes = _attributes(update, self.shift)
        changes = {
            name: attribute
            for name, attribute in attributes.items()
            if name not in self._state or _without_time(self._state[name]) != _without_time(attribute)
        }
        removed = sorted(self._state.keys() - attributes.keys()) if full else []
        if not changes and not removed:
            return
        self._state = {**({} if full else self._state), **attributes}
        step: dict[str, Any] = {"full": True} if full else {}
        if removed:
            step["removed"] = removed
        self._add({**step, "changes": changes})

    def command(self, request: Any) -> None:
        """Record a command that was sent."""
        if name := request.WhichOneof("command"):
            self._add({"command": {name: _command_values(getattr(request, name))}})

    def command_status(self, status: Any) -> None:
        """Record what became of a command."""
        values = MessageToDict(status, preserving_proto_field_name=True)
        errors = [str(error.code) for error in status.errors if _CODE.fullmatch(str(error.code))]
        self._add({"command_status": {"type": values.get("type"), "state": values.get("state"), "errors": errors}})

    def stop(self, reason: str) -> None:
        """End the recording."""
        if self.stopped is None:
            self.duration = int((dt_util.utcnow() - self.started).total_seconds())
            self.stopped = reason

    def as_dict(self) -> dict[str, Any]:
        """Return the recording for the diagnostics."""
        return {**self.header, "stopped": self.stopped, "duration": self.duration, "steps": self.steps}


class VehicleRecorder:
    """The recordings and the current status of the cars, kept in memory only."""

    def __init__(self) -> None:
        """Initialize."""
        self._status: dict[str, Any] = {}
        self._recordings: dict[str, deque[Recording]] = {}

    def running(self, vin: str) -> Recording | None:
        """Return the running recording of a car."""
        recordings = self._recordings.get(vin)
        return recordings[-1] if recordings and recordings[-1].stopped is None else None

    def start(self, client: Client, vin: str) -> None:
        """Start a recording with the current status of the car. A running one is ended."""
        self.stop(vin)
        car = client.cars[vin]
        information = getattr(car, "vehicle_information", None) or {}
        now = dt_util.utcnow()
        recording = Recording(
            header={
                "format": FORMAT,
                "recorded": now.strftime("%Y-%m"),
                "model": getattr(car, "baumuster_description", "") or None,
                "region": client._region,
                "vehicle": {key: information[key] for key in VEHICLE_INFORMATION if information.get(key) is not None},
                "features": {
                    key: value
                    for key, value in (getattr(car, "features", None) or {}).items()
                    if value in (True, False)
                },
                "commands": _capabilities(getattr(car, "capabilities", None)),
            },
            started=now,
            shift=int(now.timestamp()) - START,
        )
        self._recordings.setdefault(vin, deque(maxlen=MAX_RECORDINGS)).append(recording)
        if (status := self._status.get(vin)) is not None:
            recording.status(status, full=True)

    def stop(self, vin: str) -> bool:
        """Stop the running recording of a car, return if there was one."""
        if recording := self.running(vin):
            recording.stop(STOPPED_BY_USER)
            return True
        return False

    def message(self, client: Client, message: Any) -> None:
        """Take over a message of the websocket."""
        if message.WhichOneof("msg") == "vehicle_status_updates":
            for vin, update in message.vehicle_status_updates.vehicle_status_updates.items():
                if vin in client.excluded_cars:
                    continue
                if update.full_update or vin not in self._status:
                    self._status[vin] = vehicle_events_pb2.VehicleStatusUpdate()
                for field, value in update.ListFields():
                    if field.message_type is not None:
                        # Replaced as a whole, a merge would extend the lists
                        getattr(self._status[vin], field.name).CopyFrom(value)
                if recording := self.running(vin):
                    recording.status(update, full=update.full_update)
        else:
            for vin, updates in message.apptwin_command_status_updates_by_vin.updates_by_vin.items():
                if recording := self.running(vin):
                    for status in updates.updates_by_pid.values():
                        recording.command_status(status)

    def command(self, request: Any) -> None:
        """Take over a command that was sent."""
        if recording := self.running(request.vin):
            recording.command(request)

    def recordings(self, vins: Iterable[str]) -> list[dict[str, Any]]:
        """Return the recordings of some cars, without telling which car it is."""
        return [recording.as_dict() for vin in vins for recording in self._recordings.get(vin, ())]


_DATA_RECORDER: HassKey[VehicleRecorder] = HassKey("mbapi2020_recorder")


@callback
def async_get_recorder(hass: HomeAssistant) -> VehicleRecorder:
    """Return the recorder; it outlives a reload of the entry."""
    return hass.data.setdefault(_DATA_RECORDER, VehicleRecorder())


@callback
def async_record_message(client: Client, message: Any) -> None:
    """Record a message of the websocket, never at the cost of its processing."""
    try:
        async_get_recorder(client._hass).message(client, message)
    except Exception as err:  # noqa: BLE001 - a recording is an extra
        LOGGER.debug("Recording a message failed: %s", type(err).__name__)


@callback
def async_record_command(client: Client, request: Any) -> None:
    """Record a command, it was sent already and must not fail here."""
    try:
        async_get_recorder(client._hass).command(request)
    except Exception as err:  # noqa: BLE001 - a recording is an extra
        LOGGER.debug("Recording a command failed: %s", type(err).__name__)
