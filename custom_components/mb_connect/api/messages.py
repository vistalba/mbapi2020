"""Messages of the websocket."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from google.protobuf.json_format import MessageToDict
from google.protobuf.message import DecodeError, Message

from .command_errors import explain_command_error
from .errors import TemporaryError
from .normalize import normalize_status
from .proto import client_pb2, service_activation_pb2, vehicle_events_pb2

# The generated modules have no types
client: Any = client_pb2
events: Any = vehicle_events_pb2
service_activation: Any = service_activation_pb2

# Mercedes-Benz sends every message again that is not acknowledged. This is the acknowledgment for each kind.
ACKNOWLEDGMENTS = {
    "vepUpdates": "acknowledge_vep_updates_by_vin",
    "service_status_update": "acknowledge_service_status_update",
    "service_status_updates": "acknowledge_service_status_updates_by_vin",
    "user_data_update": "acknowledge_user_data_update",
    "user_vehicle_auth_changed_update": "acknowledge_user_vehicle_auth_changed_update",
    "user_picture_update": "acknowledge_user_picture_update",
    "user_pin_update": "acknowledge_user_pin_update",
    "vehicle_updated": "acknowledge_vehicle_updated",
    "preferred_dealer_change": "acknowledge_preferred_dealer_change",
    "apptwin_command_status_updates_by_vin": "acknowledge_apptwin_command_status_update_by_vin",
    "data_change_event": "acknowledge_data_change_event",
    "vehicle_status_updates": "acknowledge_vehicle_status_updates",
    "command_capabilities_update": "acknowledge_command_capabilities_update",
    "refresh_vehicle_status_update": "acknowledge_refresh_vehicle_status_updates",
}
# Requests that are answered with an empty message
EMPTY_ANSWERS = {
    "apptwin_pending_command_request": "apptwin_pending_commands_response",
    "assigned_vehicles": "acknowledge_assigned_vehicles",
}


@dataclass(frozen=True, slots=True)
class VehicleUpdate:
    """Attributes of a vehicle in the common form."""

    vin: str
    full: bool
    attributes: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CommandUpdate:
    """Progress of a command."""

    vin: str
    request_id: str
    kind: str
    state: str
    error_code: str | None = None
    error_message: str | None = None


@dataclass(slots=True)
class Inbound:
    """Content of a message."""

    kind: str
    answer: bytes | None = None
    vehicles: list[VehicleUpdate] = field(default_factory=list)
    commands: list[CommandUpdate] = field(default_factory=list)
    # Status of the Mercedes me services by the VIN and the number of the service
    services: dict[str, dict[int, str]] = field(default_factory=dict)
    # Progress of a request for the current status
    refresh: str | None = None
    changed_capabilities: str | None = None
    vehicles_changed: bool = False


def parse(data: bytes) -> tuple[Inbound, Message]:
    """Read a message. The second value is the original, for a recording."""
    message = events.PushMessage()
    try:
        message.ParseFromString(data)
    except DecodeError as err:
        raise TemporaryError("The message is not readable", step="message") from err
    return read(message), message


def read(message: Any) -> Inbound:
    """Return the content of a message."""
    kind = message.WhichOneof("msg") or "unknown"
    inbound = Inbound(kind, _answer(message, kind))
    content: Any = getattr(message, kind, None)
    if kind == "vepUpdates":
        inbound.vehicles = [
            VehicleUpdate(vin, bool(update.get("full_update")), update.get("attributes") or {})
            for vin, update in (_as_dict(content).get("updates") or {}).items()
        ]
    elif kind == "vehicle_status_updates":
        inbound.vehicles = [read_status(update, vin) for vin, update in sorted(content.vehicle_status_updates.items())]
    elif kind == "apptwin_command_status_updates_by_vin":
        inbound.commands = _read_commands(_as_dict(content))
    elif kind == "service_status_updates":
        inbound.services = {vin: _read_services(update) for vin, update in content.updates.items()}
    elif kind == "service_status_update":
        inbound.services = {content.vin: _read_services(content)}
    elif kind == "refresh_vehicle_status_update":
        states = content.DESCRIPTOR.fields_by_name["state"].enum_type.values_by_number
        name = states[content.state].name if content.state in states else str(content.state)
        inbound.refresh = name.removeprefix("REFRESH_VEHICLE_STATUS_UPDATE_STATE_").lower()
    elif kind == "command_capabilities_update":
        inbound.changed_capabilities = content.fin_or_vin
    elif kind == "user_vehicle_auth_changed_update":
        inbound.vehicles_changed = True
    return inbound


def refresh_request(vin: str) -> bytes:
    """Return the request for the current status of a vehicle."""
    request = client.ClientMessage()
    request.refresh_vehicle_status.fin_or_vin = vin
    return bytes(request.SerializeToString())


def read_status(status: Any, vin: str = "") -> VehicleUpdate:
    """Return the attributes of a typed status, as in newer messages and in pull mode."""
    normalized = normalize_status(_as_dict(status))
    return VehicleUpdate(
        normalized["vin"] or vin,
        normalized["full_update"],
        normalized["attributes"],
    )


def _as_dict(message: Message) -> dict[str, Any]:
    """Return a message as a dictionary with the names of the definition."""
    return MessageToDict(message, preserving_proto_field_name=True)


def _answer(message: Any, kind: str) -> bytes | None:
    """Return what has to be sent back."""
    answer = client.ClientMessage()
    if (name := ACKNOWLEDGMENTS.get(kind)) is not None:
        getattr(answer, name).sequence_number = getattr(message, kind).sequence_number
    elif (name := EMPTY_ANSWERS.get(kind)) is not None:
        getattr(answer, name).SetInParent()
    else:
        return None
    return bytes(answer.SerializeToString())


def _read_services(update: Any) -> dict[int, str]:
    """Return the status of the services in a message. One that is not in the definition stays a number."""
    names = service_activation.ServiceStatus.DESCRIPTOR.values_by_number
    return {
        service: names[status].name.removeprefix("SERVICE_STATUS_") if status in names else str(status)
        for service, status in update.updates.items()
    }


def _read_commands(content: Mapping[str, Any]) -> list[CommandUpdate]:
    """Return the progress of all commands in a message."""
    updates = []
    for by_pid in (content.get("updates_by_vin") or {}).values():
        for command in (by_pid.get("updates_by_pid") or {}).values():
            error = (command.get("errors") or [{}])[-1]
            code = error.get("code") or None
            updates.append(
                CommandUpdate(
                    vin=by_pid.get("vin", ""),
                    request_id=command.get("request_id", ""),
                    # A type or state that is not in the definition arrives as a number, 0 is left out
                    kind=str(command.get("type") or "unknown").lower(),
                    state=str(command.get("state") or "unknown").lower(),
                    error_code=code,
                    error_message=(error.get("message") or explain_command_error(code)) if code else None,
                )
            )
    return updates
