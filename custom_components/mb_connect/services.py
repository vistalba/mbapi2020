"""Actions for vehicles."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from functools import partial
from pathlib import Path
from typing import Any, Final

import probatio

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID, ATTR_LATITUDE, ATTR_LONGITUDE, CONF_PIN
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.typing import VolDictType

from .api.errors import ApiError
from .const import DOMAIN
from .coordinator import VehicleCoordinator

SEATS = ("front_left", "front_right", "rear_left", "rear_right")
ZONES = ("front_left", "front_center", "front_right", "rear_left", "rear_right")
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
SCHEDULE_TYPES = ("no_selection", "recurring", "non_recurring", "non_recurring_auto_delete")
CHARGE_PROGRAMS = (0, 2, 3)


def _whole(low: int, high: int) -> probatio.All[Any]:
    """Return the check for a whole number."""
    return probatio.All(probatio.Coerce(int), probatio.Range(min=low, max=high))


def _one_of(*values: float) -> probatio.All[Any]:
    """Return the check for a list of numbers."""
    return probatio.All(
        probatio.Coerce(float if any(isinstance(value, float) for value in values) else int), probatio.In(values)
    )


MINUTES = _whole(0, 1439)
DEVICE: Final[VolDictType] = {probatio.Required(ATTR_DEVICE_ID): cv.string}
PIN: Final[VolDictType] = {probatio.Optional(CONF_PIN): cv.string}
# 0 is the lowest and 30 the highest setting of the vehicle
TEMPERATURE = _one_of(0.0, *(16 + step / 2 for step in range(25)), 30.0)

# Name of the command and its fields
COMMANDS: Final[dict[str, VolDictType]] = {
    "auxheat_configure": {
        probatio.Required("time_selection"): _whole(0, 3),
        probatio.Required("time_1"): MINUTES,
        probatio.Required("time_2"): MINUTES,
        probatio.Required("time_3"): MINUTES,
    },
    "auxheat_start": {},
    "auxheat_stop": {},
    "battery_max_soc_configure": {
        probatio.Required("max_soc", default=100): _whole(0, 100),
        probatio.Optional("charge_program"): _one_of(*CHARGE_PROGRAMS),
    },
    "charge_coupler_stop": PIN,
    "charge_program_configure": {
        probatio.Required("charge_program", default=0): _one_of(*CHARGE_PROGRAMS),
        probatio.Optional("max_soc"): _one_of(50, 60, 70, 80, 90, 100),
    },
    "charging_break_clocktimer_configure": {
        key: check
        for number in range(1, 5)
        for key, check in (
            (probatio.Optional(f"status_timer_{number}"), probatio.In(("notset", "active", "inactive"))),
            (probatio.Optional(f"starttime_timer_{number}"), cv.time),
            (probatio.Optional(f"stoptime_timer_{number}"), cv.time),
        )
    },
    "doors_lock": {},
    "doors_unlock": PIN,
    "engine_start": PIN,
    "engine_stop": {},
    "exterior_monitoring_take_picture": {},
    "hv_battery_start_conditioning": {},
    "hv_battery_stop_conditioning": {},
    "interior_monitoring_take_picture": {},
    "preconditioning_configure": {
        probatio.Required("departure_time_mode", default=0): _whole(0, 2),
        probatio.Optional("departure_time", default=0): MINUTES,
    },
    "preconditioning_configure_seats": {probatio.Optional(seat): cv.boolean for seat in SEATS},
    "preheat_start": {probatio.Required("type", default=0): _whole(0, 1)},
    "preheat_start_departure_time": {probatio.Required("time"): MINUTES},
    "preheat_stop": {},
    "preheat_stop_departure_time": {},
    "sigpos_start": {
        probatio.Optional("sigpos_type", default=0): _whole(0, 3),
        probatio.Optional("sigpos_duration", default=8): _whole(0, 30),
        probatio.Optional("horn_repeat"): _whole(0, 30),
    },
    "sunroof_close": {},
    "sunroof_open": PIN,
    "sunroof_tilt": PIN,
    "temperature_configure": {probatio.Optional(zone): TEMPERATURE for zone in ZONES},
    "theft_alarm_stop": {},
    "week_profile_configure": {
        probatio.Required("operation"): probatio.In(("add", "update", "delete")),
        probatio.Optional("identifier"): probatio.All(probatio.Coerce(int), probatio.Range(min=0)),
        probatio.Optional("time"): cv.time,
        probatio.Optional("days"): probatio.All(cv.ensure_list, [probatio.In(DAYS)]),
        probatio.Optional("active"): cv.boolean,
        probatio.Optional("charging"): cv.boolean,
        probatio.Optional("precond"): cv.boolean,
        probatio.Optional("battery_precond"): cv.boolean,
        probatio.Optional("schedule_type"): probatio.In(SCHEDULE_TYPES),
    },
    "windows_close": {},
    "windows_move": {**PIN, **{probatio.Optional(window): _one_of(*range(0, 101, 10)) for window in SEATS}},
    "windows_open": PIN,
    "windows_ventilate": PIN,
}
SEND_ROUTE: Final[VolDictType] = {
    probatio.Required("title"): cv.string,
    probatio.Required(ATTR_LATITUDE): cv.latitude,
    probatio.Required(ATTR_LONGITUDE): cv.longitude,
    probatio.Required("city"): cv.string,
    probatio.Required("postcode"): cv.string,
    probatio.Required("street"): cv.string,
}


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""
    actions: dict[str, tuple[Callable[[ServiceCall], Coroutine[Any, Any, ServiceResponse]], VolDictType]] = {
        name: (partial(_async_command, name), fields) for name, fields in COMMANDS.items()
    }
    actions["send_route"] = (_async_send_route, SEND_ROUTE)
    actions["download_images"] = (_async_download_images, {})
    actions["refresh_vehicle_status"] = (_async_refresh_status, {})
    for name, (action, fields) in actions.items():
        hass.services.async_register(
            DOMAIN,
            name,
            action,
            schema=probatio.Schema(DEVICE | fields),
            supports_response=SupportsResponse.OPTIONAL,
        )


@callback
def _get_vehicle(call: ServiceCall) -> VehicleCoordinator:
    """Return the vehicle of a call."""
    device = dr.async_get(call.hass).async_get(call.data[ATTR_DEVICE_ID])
    vins = {identifier[1] for identifier in device.identifiers if identifier[0] == DOMAIN} if device else set()
    entry = call.hass.config_entries.async_get_entry(device.config_entry_id) if device and vins else None
    if entry is None or entry.domain != DOMAIN or entry.entry_id in vins:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="device_not_found")
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="account_not_loaded")
    vehicles: dict[str, VehicleCoordinator] = entry.runtime_data.vehicles
    vehicle = next((vehicle for vin, vehicle in vehicles.items() if vin in vins), None)
    if vehicle is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="vehicle_unassigned")
    return vehicle


def _parameters(call: ServiceCall) -> dict[str, Any]:
    """Return the fields of a call without the vehicle."""
    return {key: value for key, value in call.data.items() if key != ATTR_DEVICE_ID}


async def _async_command(name: str, call: ServiceCall) -> ServiceResponse:
    """Send a command."""
    result = await _get_vehicle(call).async_send_command(name, _parameters(call))
    return dict(result.as_dict()) if call.return_response else None


async def _async_send_route(call: ServiceCall) -> ServiceResponse:
    """Send a destination to the vehicle."""
    vehicle = _get_vehicle(call)
    try:
        await vehicle.account.rest.async_send_route(vehicle.vin, **_parameters(call))
    except ApiError as err:
        raise _request_failed(err) from err
    return {"state": "finished", "error_code": None} if call.return_response else None


async def _async_download_images(call: ServiceCall) -> ServiceResponse:
    """Store the images of the vehicle."""
    vehicle = _get_vehicle(call)
    try:
        data = await vehicle.account.rest.async_get_images(vehicle.vin)
    except ApiError as err:
        raise _request_failed(err) from err
    path = Path(call.hass.config.path(DOMAIN, f"{vehicle.vin}.zip"))

    def _write() -> None:
        """Write the file."""
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)

    try:
        await call.hass.async_add_executor_job(_write)
    except OSError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="file_not_written", translation_placeholders={"path": str(path)}
        ) from err
    return {"path": str(path)} if call.return_response else None


async def _async_refresh_status(call: ServiceCall) -> ServiceResponse:
    """Request the current status of the vehicle."""
    vehicle = _get_vehicle(call)
    result = await vehicle.account.refresh.async_request(vehicle)
    return result if call.return_response else None


def _request_failed(err: ApiError) -> HomeAssistantError:
    """Return the translated error of a request."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="request_failed",
        translation_placeholders={"status": str(err.status or "-")},
    )
