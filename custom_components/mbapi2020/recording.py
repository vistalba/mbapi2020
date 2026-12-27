"""Record what a car reports, so a drive or a charge can be replayed as a test without the car.

The user starts a recording with an action and gets it as the answer of the action that ends
it. It is not part of the diagnostics: they hold times, the time zone and the list of custom
integrations, which would tell when and by whom a recording was made.

A recording is meant to be public, next to the name of a GitHub user. It holds the order of
the states of a car, not a trace of it:

- No times. The order of the steps is all a test needs.
- No texts, as only they can hold a name, an address or an identifier, and no fields the
  message definition does not know.
- Mileage, distances, ranges, durations and speeds are rounded, see ROUNDED. A new number is
  rounded too, until it is added to EXACT.
- The location, times of day and schedules are skipped, see SKIPPED_ATTRIBUTES.
- Of the equipment only what decides which entities a car gets, so that it does not become
  the fingerprint of one car.
"""

from __future__ import annotations

from dataclasses import dataclass, field as dataclass_field
from datetime import datetime
import json
import math
import re
from typing import TYPE_CHECKING, Any

from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.json_format import MessageToDict

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import BUTTONS, LOCKS, LOGGER, BinarySensors, SensorConfigFields as scf
from .proto import vehicle_events_pb2

if TYPE_CHECKING:
    from .client import Client

FORMAT = 1
MAX_SECONDS = 24 * 3600
# Size of a recording as JSON
MAX_BYTES = 500_000

STOPPED_BY_USER = "user"
STOPPED_BY_LIMIT = "limit"

# In place of every time. The replay counts up from here, one second for each step.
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
        "charging_schedule_active",
        "charging_schedule_requested",
        "last_park_event",
        "socprofile",
        "tire_press_meas_timestamp",
        "vtime",
        # Identifiers
        "last_park_event_id",
        "remote_update_start_status",
    }
)
# Numbers are rounded up to a multiple of this, 0 stays 0
ROUNDED_BY = 10
ROUNDED = {
    "odo": 10_000,
    "serviceintervaldistance": 10_000,
    "serviceintervaldays": 100,
    # Never reset, this is the mileage
    "distance_electrical_reset": 1000,
    "distance_gas_reset": 1000,
    "distance_reset": 1000,
    "distance_z_e_reset": 1000,
    "driven_time_reset": 1000,
    "driven_time_z_e_reset": 1000,
    "remote_start_temperature": 5,
    "electricconsumptionreset": 5,
    "electricconsumptionstart": 5,
    "gasconsumptionreset": 5,
    "gasconsumptionstart": 5,
    "liquidconsumptionreset": 5,
    "liquidconsumptionstart": 5,
}
# Numbers that say nothing about the car or the user
EXACT = frozenset(
    {
        "child_presence_detection_warning_counter",
        "max_soc",
        "max_soc_lower_limit",
        "max_soc_upper_limit",
        "min_soc",
        "min_soc_lower_limit",
        "min_soc_upper_limit",
        "soc",
        "target_soc",
        "tire_pressure_inner_rear_left",
        "tire_pressure_inner_rear_right",
        "tirepressure_front_left",
        "tirepressure_front_right",
        "tirepressure_rear_left",
        "tirepressure_rear_right",
        "turn_off_engine_pre_warning_time",
    }
)
# The generation and the software of the car, shared by every car of that kind
VEHICLE_INFORMATION = (
    "starArchitecture",
    "headUnitType",
    "headUnitSoftwareVersion",
    "headUnitSoftwareVersionRaw",
    "mbOsVersion",
    "tcuType",
)
# The features and commands that decide which entities a car gets and how they behave
USED_CAPABILITIES = frozenset(
    {
        "AUXHEAT_START",
        "AUXHEAT_STOP",
        "BATTERY_MAX_SOC_CONFIGURE",
        "CHARGE_PROGRAM_CONFIGURE",
        "CHARGING_CONFIGURE",
        "WINDOWS_CLOSE",
        "WINDOWS_OPEN",
        "ZEV_PRECONDITIONING_START",
        "ZEV_PRECONDITIONING_STOP",
        "auxHeat",
        "variableOpenableWindow",
        *(
            config[scf.CAPABILITIES_LIST.value]
            for table in (BinarySensors, BUTTONS, LOCKS)
            for config in table.values()
            if config[scf.CAPABILITIES_LIST.value]
        ),
    }
)

# 2020 to 2040, in seconds
_TIMESTAMPS = range(1577836800, 2208988800)
_READING = re.compile(r"-?\d{1,7}(?:[.,]\d{1,3})?")
_CODE = re.compile(r"[A-Za-z][A-Za-z_.-]{0,60}|\d{1,6}")
_DISTANCE = re.compile(r"range|distance|duration", re.IGNORECASE)
_NUMBERS = (
    FieldDescriptor.CPPTYPE_INT32,
    FieldDescriptor.CPPTYPE_INT64,
    FieldDescriptor.CPPTYPE_UINT32,
    FieldDescriptor.CPPTYPE_UINT64,
    FieldDescriptor.CPPTYPE_FLOAT,
    FieldDescriptor.CPPTYPE_DOUBLE,
)
_CLOCK = re.compile(r"time|hour|minute|day|begin|end|expiration", re.IGNORECASE)


def _rounded(value: float, step: int) -> int:
    """Round away from zero, so that something never becomes nothing."""
    return int(math.copysign(math.ceil(abs(value) / step) * step, value))


def _clean(message: Any) -> None:
    """Remove the texts, the times and the unknown fields of a message, in place."""
    message.DiscardUnknownFields()
    for field, value in list(message.ListFields()):
        if field.message_type is not None and field.message_type.full_name == "google.protobuf.Timestamp":
            if field.name == "timestamp":
                message.ClearField(field.name)
                continue
            for timestamp in value if hasattr(value, "append") else [value]:
                timestamp.seconds = START
                timestamp.nanos = 0
        elif field.message_type is not None:
            for part in value.values() if hasattr(value, "values") else value if hasattr(value, "add") else [value]:
                if hasattr(part, "ListFields"):
                    _clean(part)
        elif field.type in (field.TYPE_STRING, field.TYPE_BYTES):
            # Only the display value of a reading is text without being one
            if field.name != "display_value" or not _READING.fullmatch(value):
                message.ClearField(field.name)
        elif field.cpp_type in (field.CPPTYPE_INT32, field.CPPTYPE_INT64) and isinstance(value, int):
            if value in _TIMESTAMPS or value // 1000 in _TIMESTAMPS:
                message.ClearField(field.name)
            elif _DISTANCE.search(field.name):
                setattr(message, field.name, _rounded(value, ROUNDED_BY))


def _round(name: str, attribute: Any) -> None:
    """Round the number of an attribute and the text that shows it, in place."""
    field = attribute.DESCRIPTOR.fields_by_name.get("value")
    if name in EXACT or field is None or field.cpp_type not in _NUMBERS or not attribute.value:
        return
    step = ROUNDED.get(name, ROUNDED_BY)
    attribute.value = _rounded(attribute.value, step)
    if display := getattr(attribute, "display_value", ""):
        attribute.display_value = str(_rounded(float(display.replace(",", ".")), step))


def _attributes(update: Any) -> dict[str, dict[str, Any]]:
    """Return the attributes of a status of the car that may be recorded."""
    copy = type(update)()
    copy.CopyFrom(update)
    for name in SKIPPED_ATTRIBUTES:
        copy.ClearField(name)
    copy.ClearField("fin_or_vin")
    copy.ClearField("full_update")
    _clean(copy)
    for field, attribute in copy.ListFields():
        _round(field.name, attribute)
    attributes = MessageToDict(copy, preserving_proto_field_name=True)
    for attribute in attributes.values():
        if not attribute.get("metadata", True):
            del attribute["metadata"]
    return attributes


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
    """Return the commands an entity needs and the car accepts, with their limits."""

    def codes(values: Any) -> list[str] | None:
        return [value for value in values if _CODE.fullmatch(str(value))] if isinstance(values, list) else None

    commands = []
    for command in (capabilities or {}).get("commands") or []:
        if not isinstance(command, dict) or command.get("commandName") not in USED_CAPABILITIES:
            continue
        if command.get("isAvailable") is not True:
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
                "isAvailable": True,
                "parameters": parameters or None,
            }
        )
    return commands


@dataclass
class Recording:
    """The recording of one car."""

    header: dict[str, Any]
    started: datetime
    steps: list[dict[str, Any]] = dataclass_field(default_factory=list)
    stopped: str | None = None
    _state: dict[str, Any] = dataclass_field(default_factory=dict)
    _size: int = 0

    def _add(self, step: dict[str, Any]) -> None:
        """Add a step, or stop when the recording gets too long."""
        seconds = int((dt_util.utcnow() - self.started).total_seconds())
        self._size += len(json.dumps(step, separators=(",", ":")))
        if seconds > MAX_SECONDS or self._size > MAX_BYTES:
            self.stopped = STOPPED_BY_LIMIT
            return
        self.steps.append(step)

    def status(self, update: Any, full: bool) -> None:
        """Record what changed. A full status without a change is left out."""
        attributes = _attributes(update)
        changes = {name: attribute for name, attribute in attributes.items() if self._state.get(name) != attribute}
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
            self.stopped = reason

    def as_dict(self) -> dict[str, Any]:
        """Return the recording without the time it was made."""
        return {**self.header, "stopped": self.stopped, "steps": self.steps}


class VehicleRecorder:
    """The last recording and the current status of each car, kept in memory only."""

    def __init__(self) -> None:
        """Initialize."""
        self._status: dict[str, Any] = {}
        self._recordings: dict[str, Recording] = {}

    def running(self, vin: str) -> Recording | None:
        """Return the running recording of a car."""
        recording = self._recordings.get(vin)
        return recording if recording and recording.stopped is None else None

    def start(self, client: Client, vin: str) -> None:
        """Start a recording with the current status of the car, in place of the last one."""
        car = client.cars[vin]
        information = getattr(car, "vehicle_information", None) or {}
        now = dt_util.utcnow()
        self._recordings[vin] = recording = Recording(
            header={
                "format": FORMAT,
                "recorded": now.year,
                "model": getattr(car, "baumuster_description", "") or None,
                "region": client._region,
                "vehicle": {key: information[key] for key in VEHICLE_INFORMATION if information.get(key) is not None},
                "features": {
                    key: True
                    for key, value in (getattr(car, "features", None) or {}).items()
                    if value is True and key in USED_CAPABILITIES
                },
                "commands": _capabilities(getattr(car, "capabilities", None)),
            },
            started=now,
        )
        if (status := self._status.get(vin)) is not None:
            recording.status(status, full=True)

    def stop(self, vin: str) -> dict[str, Any] | None:
        """End the recording of a car and return it, also one that ended by itself or was returned before."""
        if (recording := self._recordings.get(vin)) is None:
            return None
        recording.stop(STOPPED_BY_USER)
        return recording.as_dict()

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
