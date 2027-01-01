"""Commands: actions, entities and the messages for the vehicle."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from google.protobuf.json_format import MessageToDict
import probatio
import pytest

from custom_components.mb_connect import coordinator, refresh as refresh_module
from custom_components.mb_connect.api import commands
from custom_components.mb_connect.api.attribute import Attribute
from custom_components.mb_connect.api.errors import CommandError
from custom_components.mb_connect.api.model import Vehicle
from custom_components.mb_connect.const import DOMAIN
from homeassistant.const import CONF_PIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .conftest import AddEntry, wait_for
from .server import VIN, MercedesServer

NOW = datetime(2026, 10, 5, 23, 50, tzinfo=UTC)


def _build(name: str, vehicle: Vehicle | None = None, *, check: bool = False, **parameters: Any) -> dict[str, Any]:
    """Return the content of a command."""
    command = commands.build(name, vehicle or Vehicle(VIN), parameters, now=NOW, check=check)
    if command.on_sent is not None:
        command.on_sent()
    content = MessageToDict(command.request, preserving_proto_field_name=True)
    assert content.pop("vin") == VIN
    assert content.pop("request_id") == command.request_id
    return content


@pytest.mark.parametrize(
    ("name", "parameters", "content"),
    [
        ("doors_lock", {}, {"doors_lock": {}}),
        ("doors_unlock", {"pin": "1234"}, {"doors_unlock": {"pin": "1234"}}),
        ("engine_start", {"pin": "1234"}, {"engine_start": {"pin": "1234"}}),
        ("sunroof_tilt", {"pin": "1234"}, {"sunroof_lift": {"pin": "1234"}}),
        ("battery_max_soc_configure", {"max_soc": 80}, {"charging_configure": {"max_soc": 80}}),
        (
            "charge_program_configure",
            {"charge_program": 2, "max_soc": 70},
            {"charge_program_configure": {"charge_program": "HOME_CHARGE_PROGRAM", "max_soc": 70}},
        ),
        (
            "windows_move",
            {"pin": "1234", "front_left": 0, "rear_right": 50},
            {"windows_move": {"pin": "1234", "front_left": 0, "rear_right": 50}},
        ),
        (
            "preconditioning_configure_seats",
            {"front_left": True, "rear_left": False},
            {"zev_precondition_configure_seats": {"front_left": True, "rear_left": False}},
        ),
        ("theft_alarm_stop", {}, {"theftalarm_stop": {}}),
        ("interior_monitoring_take_picture", {}, {"interior_monitoring_take_picture": {}}),
        ("preheat_stop", {}, {"zev_preconditioning_stop": {"type": "now"}}),
        ("preheat_start", {"type": 1}, {"zev_preconditioning_start": {"type": "immediate"}}),
        (
            "preheat_start_departure_time",
            {"time": 400},
            {"zev_preconditioning_start": {"departure_time": 400, "type": "departure"}},
        ),
    ],
)
def test_messages(name: str, parameters: dict[str, Any], content: dict[str, Any]) -> None:
    """The messages have the content the vehicle expects."""
    assert _build(name, **parameters) == content


def test_temperature_keeps_other_zones() -> None:
    """The front zones are always sent, with the current temperature for the one that is not named."""
    vehicle = Vehicle(VIN)
    vehicle.attributes["temperature_points_frontRight"] = Attribute(21.5)
    points = _build("temperature_configure", vehicle, front_left=20)["temperature_configure"]["temperature_points"]
    assert [(point["zone"], point["temperature_in_celsius"]) for point in points] == [
        ("frontLeft", 20.0),
        ("frontRight", 21.5),
    ]


def test_old_vehicle_starts_with_departure() -> None:
    """A vehicle that does not know "now" gets a departure in a quarter of an hour, also over midnight."""
    vehicle = Vehicle(VIN)
    vehicle.features["ZEV_PRECONDITIONING_START"] = vehicle.features["ZEV_PRECONDITIONING_STOP"] = True
    assert _build("climate_on", vehicle, check=True) == {
        "zev_preconditioning_start": {"departure_time": 5, "type": "departure"}
    }
    vehicle.attributes["precondActive"] = Attribute(True)
    assert _build("climate_off", vehicle, check=True) == {"zev_preconditioning_stop": {"type": "departure"}}
    vehicle.attributes["precondActive"] = Attribute("0")
    vehicle.attributes["precondNow"] = Attribute("active")
    assert _build("climate_off", vehicle, check=True) == {"zev_preconditioning_stop": {"type": "now"}}
    vehicle.attributes["precondNow"] = Attribute(0)
    assert _build("climate_off", vehicle, check=True) == {"zev_preconditioning_stop": {}}
    assert _build("climate_on", vehicle, check=True) == {"zev_preconditioning_start": {"type": "now"}}


def test_charging_breaks() -> None:
    """Only timers with a new status are sent."""
    content = _build(
        "charging_break_clocktimer_configure",
        status_timer_1="active",
        starttime_timer_1=time(22, 15),
        stoptime_timer_1=time(5, 0),
        status_timer_2="notset",
        starttime_timer_2=time(1),
        stoptime_timer_2=time(2),
    )
    (entry,) = content["chargingbreak_clocktimer_configure"]["chargingbreak_clocktimer_configure_entry"]
    assert (entry["timerId"], entry["startTimeHour"], entry["startTimeMinute"], entry["endTimeHour"]) == (1, 22, 15, 5)


def _profile() -> Vehicle:
    """Return a vehicle with a weekly profile."""
    vehicle = Vehicle(VIN)
    entries = [
        {"id": 3, "hour": 7, "minute": 30, "days": ["MONDAY", "TUESDAY"], "active": True, "application_identifier": 9},
        {"id": 5, "hour": 17, "days": [], "action_list": [{"precond": True}]},
    ]
    profile = {"max_number_of_time_profiles_user": -1, "max_number_of_time_profiles": 3, "time_profiles": entries}
    vehicle.attributes["weeklyProfileRaw"] = Attribute(profile)
    return vehicle


def test_week_profile() -> None:
    """A change keeps all other entries, and the next change knows about it."""
    vehicle = _profile()
    content = _build(
        "week_profile_configure", vehicle, operation="update", identifier=5, days=["friday"], charging=True
    )
    first, second = content["week_profile_configure_v2"]["time_profiles"]
    assert first["identifier"] == 3
    assert first["application_identifier"] == 9
    assert second["application_identifier"] == -1
    assert second["days"] == ["Fr"]
    assert second["schedule_type"] == "RECURRING"
    assert second["action_list"] == [{"charging": True, "precond": True, "battery_precond": False}]

    content = _build("week_profile_configure", vehicle, operation="add", time=time(6, 5), active=True)
    assert len(content["week_profile_configure_v2"]["time_profiles"]) == 3
    content = _build("week_profile_configure", vehicle, operation="delete", identifier=3)
    removed, kept, added = content["week_profile_configure_v2"]["time_profiles"]
    assert removed == {"identifier": 3, "application_identifier": -1}
    assert kept["days"] == ["Fr"]
    assert (added["hour"], added["minute"]) == (6, 5)


@pytest.mark.parametrize(
    ("name", "parameters", "key"),
    [
        ("doors_unlock", {}, "pin_required"),
        ("windows_move", {"pin": "1234"}, "nothing_to_do"),
        ("preconditioning_configure_seats", {}, "nothing_to_do"),
        ("temperature_configure", {}, "nothing_to_do"),
        ("temperature_configure", {"rear_center": 20, "front_center": 20}, "temperature_zone"),
        ("charging_break_clocktimer_configure", {}, "nothing_to_do"),
        ("sigpos_start", {"sigpos_type": 9}, "unknown_signal"),
        ("week_profile_configure", {"operation": "add", "identifier": 3}, "profile_identifier_given"),
        ("week_profile_configure", {"operation": "add"}, "profile_time_missing"),
        ("week_profile_configure", {"operation": "update"}, "profile_identifier_missing"),
        ("week_profile_configure", {"operation": "delete", "identifier": 4}, "profile_entry_unknown"),
        ("week_profile_configure", {"operation": "update", "identifier": 3, "days": ["x"]}, "profile_weekday_unknown"),
    ],
)
def test_refused_messages(name: str, parameters: dict[str, Any], key: str) -> None:
    """A command that makes no sense is not sent."""
    with pytest.raises(CommandError) as err:
        _build(name, _profile(), **parameters)
    assert err.value.key == key


def test_full_or_unknown_profile() -> None:
    """An entry cannot be added to a full profile, and nothing is overwritten without knowing it."""
    vehicle = _profile()
    _build("week_profile_configure", vehicle, operation="add", time=time(1))
    with pytest.raises(CommandError, match="full"):
        _build("week_profile_configure", vehicle, operation="add", time=time(1))
    with pytest.raises(CommandError, match="not known yet"):
        _build("week_profile_configure", operation="add", time=time(1))


def test_limits_of_the_profile() -> None:
    """The vehicle says which actions and repetitions it knows."""
    vehicle = _profile()
    parameters = [
        {"parameterName": "SCHEDULE_TYPE", "allowedEnums": ["NO_SELECTION"]},
        {"parameterName": "ACTION_LIST_PRECOND"},
    ]
    vehicle.set_commands([{"commandName": "WEEK_PROFILE_CONFIGURE_V2", "isAvailable": True, "parameters": parameters}])
    change = {"operation": "update", "identifier": 3}
    with pytest.raises(CommandError) as err:
        _build("week_profile_configure", vehicle, **change, charging=True)
    assert err.value.key == "profile_action"
    with pytest.raises(CommandError) as err:
        _build("week_profile_configure", vehicle, **change, schedule_type="recurring")
    assert err.value.key == "profile_schedule_type"
    content = _build("week_profile_configure", vehicle, **change, active=False)
    # NO_SELECTION is the default, and a default is not part of the message
    assert not [entry for entry in content["week_profile_configure_v2"]["time_profiles"] if "schedule_type" in entry]


def test_charge_program_keeps_target() -> None:
    """The target of a charge program is sent again, as it would be lost otherwise."""
    vehicle = Vehicle(VIN)
    vehicle.attributes["chargePrograms"] = Attribute([{"max_soc": 80}, {"max_soc": 90}, {"max_soc": 60}])
    content = _build("charge_program_configure", vehicle, charge_program=2)
    assert content["charge_program_configure"]["max_soc"] == 60


def test_horn() -> None:
    """The horn is used in the way the vehicle supports."""
    vehicle = Vehicle(VIN)

    def _allow(*kinds: str) -> None:
        """Set the kinds of signals."""
        parameter = {"parameterName": "SIGPOS_TYPE", "allowedEnums": list(kinds)}
        vehicle.set_commands([{"commandName": "SIGPOS_START", "isAvailable": True, "parameters": [parameter]}])

    _allow("LIGHT_ONLY", "LIGHT_AND_HORN")
    assert _build("horn", vehicle)["sigpos_start"]["sigpos_type"] == "LIGHT_AND_HORN"
    _allow("LIGHT_ONLY")
    with pytest.raises(CommandError, match="horn"):
        _build("horn", vehicle)


def test_not_available() -> None:
    """The reasons of Mercedes-Benz are named."""
    vehicle = Vehicle(VIN)
    with pytest.raises(CommandError) as err:
        _build("doors_lock", vehicle, check=True)
    assert err.value.key == "command_not_available"
    vehicle.set_commands([{"commandName": "DOORS_LOCK", "isAvailable": False, "reasons": ["NO_SERVICE"]}])
    with pytest.raises(CommandError) as err:
        _build("doors_lock", vehicle, check=True)
    assert err.value.key == "command_not_available_reasons"
    assert err.value.placeholders["reasons"] == "NO_SERVICE"


@pytest.mark.parametrize(("max_soc", "field"), [(80, "charge_program_configure"), (45, None), (83, None)])
def test_target_limits(max_soc: int, field: str | None) -> None:
    """The target has to be in the limits of the vehicle. It is sent with the program in use."""
    vehicle = Vehicle(VIN)
    vehicle.attributes["selectedChargeProgram"] = Attribute(2)
    vehicle.set_commands(
        [{"commandName": "CHARGE_PROGRAM_CONFIGURE", "isAvailable": True, "parameters": [{"parameterName": "MAX_SOC"}]}]
    )
    if field is None:
        with pytest.raises(CommandError) as err:
            _build("battery_max_soc_configure", vehicle, check=True, max_soc=max_soc)
        assert err.value.key == "max_soc_range"
        return
    content = _build("battery_max_soc_configure", vehicle, check=True, max_soc=max_soc)
    assert content[field] == {"charge_program": "HOME_CHARGE_PROGRAM", "max_soc": 80}


# With Home Assistant


def _device(hass: HomeAssistant, entry_id: str, identifier: str = VIN) -> str:
    """Return the device of a vehicle."""
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, identifier), entry_id)
    assert device is not None
    return device.id


ACTIONS: dict[str, dict[str, Any]] = {
    "auxheat_configure": {"time_selection": 1, "time_1": 1, "time_2": 2, "time_3": 3},
    "auxheat_start": {},
    "auxheat_stop": {},
    "battery_max_soc_configure": {"max_soc": 80},
    "charge_coupler_stop": {},
    "charge_program_configure": {"charge_program": 2},
    "charging_break_clocktimer_configure": {
        "status_timer_1": "active",
        "starttime_timer_1": "22:00:00",
        "stoptime_timer_1": "05:00:00",
    },
    "doors_lock": {},
    "doors_unlock": {},
    "engine_start": {},
    "engine_stop": {},
    "exterior_monitoring_take_picture": {},
    "hv_battery_start_conditioning": {},
    "hv_battery_stop_conditioning": {},
    "interior_monitoring_take_picture": {},
    "preconditioning_configure": {"departure_time_mode": 1, "departure_time": 400},
    "preconditioning_configure_seats": {"front_left": True},
    "preheat_start": {"type": 0},
    "preheat_start_departure_time": {"time": 400},
    "preheat_stop": {},
    "preheat_stop_departure_time": {},
    "sigpos_start": {},
    "sunroof_close": {},
    "sunroof_open": {},
    "sunroof_tilt": {},
    "temperature_configure": {"front_left": 21.5},
    "theft_alarm_stop": {},
    "windows_close": {},
    "windows_move": {"front_left": 50},
    "windows_open": {},
    "windows_ventilate": {},
}


async def test_all_actions(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Each action sends one command and returns its result."""
    entry = await add_entry({CONF_PIN: "1234"})
    device = _device(hass, entry.entry_id)
    for name, fields in ACTIONS.items():
        before = len(server.commands)
        response = await hass.services.async_call(
            DOMAIN, name, {"device_id": device, **fields}, blocking=True, return_response=True
        )
        assert response == {"state": "finished", "error_code": None}, name
        assert len(server.commands) == before + 1
    names = set(hass.services.async_services_for_domain(DOMAIN))
    assert names - set(ACTIONS) == {
        "download_images",
        "refresh_vehicle_status",
        "send_route",
        "week_profile_configure",
    }


async def test_other_actions(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A destination and the images use other services."""
    entry = await add_entry()
    device = {"device_id": _device(hass, entry.entry_id)}
    route = {"title": "x", "latitude": 47, "longitude": 8, "city": "x", "postcode": "1", "street": "x"}
    response = await hass.services.async_call(DOMAIN, "send_route", device | route, blocking=True, return_response=True)
    assert response == {"state": "finished", "error_code": None}
    response = await hass.services.async_call(DOMAIN, "download_images", device, blocking=True, return_response=True)
    assert await hass.async_add_executor_job(Path(response["path"]).read_bytes) == b"PK images"

    with patch.object(Path, "write_bytes", side_effect=OSError), pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "download_images", device, blocking=True)
    assert err.value.translation_key == "file_not_written"
    server.answers |= {"/route": (500, {}), "/topviewimage": (404, {})}
    for name, fields in (("send_route", device | route), ("download_images", device)):
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(DOMAIN, name, fields, blocking=True)
        assert err.value.translation_key == "request_failed"


async def test_wrong_input(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Wrong input and unknown devices are refused with a message."""
    entry = await add_entry()
    device = _device(hass, entry.entry_id)
    account = _device(hass, entry.entry_id, entry.entry_id)
    with pytest.raises(probatio.Invalid):
        await hass.services.async_call(
            DOMAIN, "temperature_configure", {"device_id": device, "front_left": 12}, blocking=True
        )
    for unknown in ("nothing", account):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(DOMAIN, "doors_lock", {"device_id": unknown}, blocking=True)
        assert err.value.translation_key == "device_not_found"
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "doors_unlock", {"device_id": device}, blocking=True)
    assert err.value.translation_key == "pin_required"
    vehicles, entry.runtime_data.vehicles = entry.runtime_data.vehicles, {}
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "doors_lock", {"device_id": device}, blocking=True)
    assert err.value.translation_key == "vehicle_unassigned"
    entry.runtime_data.vehicles = vehicles
    await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "doors_lock", {"device_id": device}, blocking=True)
    assert err.value.translation_key == "account_not_loaded"
    assert not server.commands


async def test_failed_command(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A failure is reported, and the entity shows the old state again."""
    registry = er.async_get(hass)
    entry = await add_entry()
    for name in ("state", "error_code", "error_message", "type"):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_last_command_{name}".lower())
        registry.async_update_entity(entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.supervisor.is_connected)
    server.command_result = "FAILED"
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert err.value.translation_key == "command_failed"
    assert err.value.translation_placeholders["code"] == "CMD_FAILED"
    assert hass.states.get(SWITCH).state == "off"
    states = {state.state for state in hass.states.async_all("sensor") if "last_command" in state.entity_id}
    assert {"failed", "CMD_FAILED"} <= states


SWITCH = "switch.zh_1_pre_entry_climate_control"


async def test_command_without_result(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """After a minute the last reported state is the result."""
    server.command_result = None
    entry = await add_entry()
    device = {"device_id": _device(hass, entry.entry_id)}
    with patch.object(coordinator, "COMMAND_TIMEOUT", 0.05):
        result = await hass.services.async_call(DOMAIN, "doors_lock", device, blocking=True, return_response=True)
        assert result == {"state": "sent", "error_code": None}
        call = hass.async_create_task(
            hass.services.async_call(DOMAIN, "doors_lock", device, blocking=True, return_response=True)
        )
        await wait_for(lambda: len(server.commands) == 2)
        await server.send_command_state(VIN, server.commands[-1]["request_id"], "ENQUEUED")
        assert (await call)["state"] == "enqueued"


async def test_command_without_connection(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A command fails at once with a clear message if there is no connection."""
    server.handshake_status = 429
    entry = await add_entry(connected=False)
    await wait_for(lambda: str(entry.runtime_data.supervisor.state) == "blocked")
    async with asyncio.timeout(5):
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert err.value.translation_key == "connection_blocked"
    assert hass.states.get(SWITCH).state == "unknown"


async def test_switch(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The switch shows the wanted state until the vehicle confirms it."""
    await add_entry()
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == "on"
    # An old value does not switch it back
    await server.send(precondNow=0, soc=60)
    await wait_for(lambda: hass.states.get("sensor.zh_1_state_of_charge").state == "60")
    assert hass.states.get(SWITCH).state == "on"
    await server.send(precondNow=1, soc=61)
    await wait_for(lambda: hass.states.get("sensor.zh_1_state_of_charge").state == "61")
    await server.send(precondNow=0)
    await wait_for(lambda: hass.states.get(SWITCH).state == "off")
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert [next(key for key in command if key.startswith("zev")) for command in server.commands] == [
        "zev_preconditioning_start",
        "zev_preconditioning_stop",
    ]


async def test_assumed_state_expires(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Without a confirmation the reported state comes back."""
    await add_entry()
    with patch("custom_components.mb_connect.entity.COMMAND_TIMEOUT", 0.05):
        await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await wait_for(lambda: hass.states.get(SWITCH).state == "off")


async def test_lock(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The lock shows only what the vehicle has confirmed. The PIN can be entered as a code."""
    await add_entry()
    lock = {"entity_id": "lock.zh_1_lock"}
    assert hass.states.get("lock.zh_1_lock").attributes["code_format"]
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("lock", "unlock", lock, blocking=True)
    await hass.services.async_call("lock", "unlock", lock | {"code": "1234"}, blocking=True)
    assert server.commands[-1]["doors_unlock"] == {"pin": "1234"}
    assert hass.states.get("lock.zh_1_lock").state == "unlocking"
    await server.send(doorlockstatusvehicle=0)
    await wait_for(lambda: hass.states.get("lock.zh_1_lock").state == "unlocked")
    await hass.services.async_call("lock", "lock", lock, blocking=True)
    assert hass.states.get("lock.zh_1_lock").state == "locking"
    await server.send(doorlockstatusvehicle=2)
    await wait_for(lambda: hass.states.get("lock.zh_1_lock").state == "locked")


async def test_windows(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """All windows have own commands, a single one is moved to a position."""
    await add_entry({CONF_PIN: "1234"})
    windows, front = "cover.zh_1_windows", "cover.zh_1_window_front_left"
    await hass.services.async_call("cover", "open_cover", {"entity_id": windows}, blocking=True)
    assert "windows_open" in server.commands[-1]
    assert hass.states.get(windows).state == "opening"
    await server.send(windowStatusOverall=2)
    await wait_for(lambda: hass.states.get(windows).state == "open")
    await hass.services.async_call("cover", "close_cover", {"entity_id": windows}, blocking=True)
    assert "windows_close" in server.commands[-1]
    assert hass.states.get(windows).state == "closing"

    await hass.services.async_call("cover", "open_cover", {"entity_id": front}, blocking=True)
    assert server.commands[-1]["windows_move"] == {"pin": "1234", "front_left": 100}
    await server.send(windowstatusfrontleft=1)
    await wait_for(lambda: hass.states.get(front).state == "open")
    await hass.services.async_call("cover", "close_cover", {"entity_id": front}, blocking=True)
    assert server.commands[-1]["windows_move"] == {"pin": "1234", "front_left": 0}
    await hass.services.async_call("cover", "set_cover_position", {"entity_id": front, "position": 30}, blocking=True)
    assert server.commands[-1]["windows_move"]["front_left"] == 30


BLINDS = {
    "sunroof_blind_front": ("sunroofStatusFrontBlind", "sunroof_blinds_move", "sunroof_blind_front"),
    "sunroof_blind_rear": ("sunroofStatusRearBlind", "sunroof_blinds_move", "sunroof_blind_rear"),
    "window_blind_rear": ("windowStatusRearBlind", "window_blinds_move", "rear_blind"),
    "window_blind_rear_left": ("windowStatusRearLeftBlind", "window_blinds_move", "rear_left_blind"),
    "window_blind_rear_right": ("windowStatusRearRightBlind", "window_blinds_move", "rear_right_blind"),
}


async def test_blinds(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Each blind is moved alone and without a PIN."""
    server.command_names += ["SUNROOF_BLIND_MOVE", "WINDOWS_BLIND_MOVE"]
    server.vehicles[VIN] |= {attribute: {"int_value": 2} for attribute, _, _ in BLINDS.values()}
    await add_entry()
    for key, (attribute, command, parameter) in BLINDS.items():
        blind = {"entity_id": f"cover.zh_1_{key}"}
        state = hass.states.get(blind["entity_id"])
        assert (state.state, state.attributes["current_position"]) == ("closed", 0)
        await hass.services.async_call("cover", "open_cover", blind, blocking=True)
        assert server.commands[-1][command] == {parameter: 100}
        assert hass.states.get(blind["entity_id"]).state == "opening"
        await server.send(**{attribute: 1})
        await wait_for(lambda entity=blind["entity_id"]: hass.states.get(entity).state == "open")
        await hass.services.async_call("cover", "close_cover", blind, blocking=True)
        assert server.commands[-1][command] == {parameter: 0}
        assert hass.states.get(blind["entity_id"]).state == "closing"
        await hass.services.async_call("cover", "set_cover_position", {**blind, "position": 30}, blocking=True)
        assert server.commands[-1][command] == {parameter: 30}


async def test_reported_state_of_a_blind(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A moving blind has no position. Blinds the vehicle does not have or cannot move get no cover."""
    server.command_names.append("SUNROOF_BLIND_MOVE")
    server.vehicles[VIN] |= {
        "sunroofStatusFrontBlind": {"int_value": 0},
        "sunroofStatusRearBlind": {"nil_value": True, "status": 4},
        "windowStatusRearBlind": {"int_value": 2},
    }
    await add_entry()
    names = {state.entity_id for state in hass.states.async_all("cover") if "blind" in state.entity_id}
    assert names == {"cover.zh_1_sunroof_blind_front"}
    (name,) = names
    assert hass.states.get(name).attributes["current_position"] == 50
    for value, expected in ((3, "opening"), (4, "closing"), (2, "closed"), (99, "unknown")):
        await server.send(sunroofStatusFrontBlind=value)
        await wait_for(lambda state=expected: hass.states.get(name).state == state)
        assert hass.states.get(name).attributes.get("current_position") == (0 if value == 2 else None)


async def test_refresh(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The refresh returns the times of the values, one is possible per minute."""
    server.vehicles[VIN]["soc"]["timestamp"] = "1000"
    entry = await add_entry()
    refresh = entry.runtime_data.refresh
    device = {"device_id": _device(hass, entry.entry_id)}

    async def _refresh() -> Any:
        """Request the status."""
        return await hass.services.async_call(
            DOMAIN, "refresh_vehicle_status", device, blocking=True, return_response=True
        )

    async def _refused(key: str) -> None:
        """Check that the request fails."""
        with pytest.raises(HomeAssistantError) as err:
            await _refresh()
        assert err.value.translation_key == key

    server.refresh_values = {"soc": {"int_value": 64, "timestamp": "2000"}}
    with patch.object(refresh_module, "VALUES_DELAY", 0.1), patch.object(refresh_module, "ANSWER_TIMEOUT", 0.2):
        answer = await _refresh()
        assert answer["state"] == "success"
        assert answer["before"]["state_of_charge"] == "1970-01-01T00:16:40+00:00"
        assert answer["after"]["state_of_charge"] == "1970-01-01T00:33:20+00:00"
        assert {"refresh_vehicle_status": {"fin_or_vin": VIN}} in server.received
        assert {"acknowledge_refresh_vehicle_status_updates": {"sequence_number": "7"}} in server.received

        await _refused("refresh_limit")
        refresh._last = None
        server.refresh_result = 3
        await _refused("refresh_failed")
        refresh._last = None
        server.refresh_result = None
        first = hass.async_create_task(_refresh())
        await wait_for(lambda: refresh._answer is not None)
        await _refused("refresh_running")
        with pytest.raises(HomeAssistantError) as err:
            await first
        assert err.value.translation_key == "refresh_no_answer"

        # A request that was not sent does not count
        refresh._last = None
        with patch.object(entry.runtime_data.supervisor, "async_send", side_effect=CommandError("x", "no_connection")):
            await _refused("no_connection")
        assert refresh._last is None
        entry.runtime_data.vehicles[VIN].vehicle.connectivity = ""
        await _refused("refresh_not_supported")


async def test_windows_the_vehicle_does_not_have(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry
) -> None:
    """A coupe has no covers for the rear windows, and moves only the others."""
    server.vehicles[VIN]["windowstatusrearleft"] = {"nil_value": True, "status": 4}
    server.vehicles[VIN]["windowstatusrearright"] = {"nil_value": True, "status": 1}
    server.command_names.remove("WINDOWS_OPEN")
    await add_entry({CONF_PIN: "1234"})
    assert {state.entity_id for state in hass.states.async_all("cover")} == {
        "cover.zh_1_windows",
        "cover.zh_1_window_front_left",
        "cover.zh_1_window_front_right",
        "cover.zh_1_window_rear_right",
    }
    await hass.services.async_call("cover", "open_cover", {"entity_id": "cover.zh_1_windows"}, blocking=True)
    assert server.commands[-1]["windows_move"] == {
        "pin": "1234",
        "front_left": 100,
        "front_right": 100,
        "rear_right": 100,
    }


def test_next_picture() -> None:
    """One picture is possible every five minutes, and two per hour."""
    assert commands.next_picture([]) is None
    assert commands.next_picture([NOW]) == NOW + timedelta(minutes=5)
    assert commands.next_picture([NOW, NOW + timedelta(minutes=10)]) == NOW + timedelta(hours=1)
    assert commands.next_picture([NOW, NOW + timedelta(minutes=58)]) == NOW + timedelta(minutes=63)


async def test_pictures(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A picture that is too early is refused. One the vehicle has refused does not count."""
    entry = await add_entry()
    device = {"device_id": _device(hass, entry.entry_id)}
    exterior, interior = "exterior_monitoring_take_picture", "interior_monitoring_take_picture"

    async def _take(name: str) -> None:
        """Request a picture."""
        await hass.services.async_call(DOMAIN, name, device, blocking=True)

    server.command_result = "FAILED"
    with pytest.raises(HomeAssistantError) as err:
        await _take(exterior)
    assert err.value.translation_key == "command_failed"
    server.command_result = "FINISHED"
    await _take(exterior)
    with pytest.raises(ServiceValidationError) as refused:
        await _take(exterior)
    assert refused.value.translation_key == "picture_limit"
    await _take(interior)
    assert len(server.commands) == 3
    taken = entry.runtime_data.vehicles[VIN]._pictures[exterior]
    taken[:] = [moment - timedelta(minutes=6) for moment in taken]
    await _take(exterior)
    with pytest.raises(ServiceValidationError):
        await _take(exterior)
    assert len(server.commands) == 4


async def test_number(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The target has the limits of the vehicle."""
    await add_entry()
    number = "number.zh_1_target_state_of_charge"
    state = hass.states.get(number)
    assert (state.state, state.attributes["min"], state.attributes["step"]) == ("80.0", 50, 10)
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 90}, blocking=True)
    assert server.commands[-1]["charge_program_configure"]["max_soc"] == 90
    assert hass.states.get(number).state == "90.0"


async def test_buttons(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Each button sends its command."""
    await add_entry({CONF_PIN: "1234"})
    for state in hass.states.async_all("button"):
        await hass.services.async_call("button", "press", {"entity_id": state.entity_id}, blocking=True)
    kinds = [set(command) - {"vin", "request_id"} for command in server.commands]
    assert sorted(kind.pop() for kind in kinds) == [
        "exterior_monitoring_take_picture",
        "interior_monitoring_take_picture",
        "sigpos_start",
        "sigpos_start",
        "theftalarm_stop",
        "windows_ventilate",
        "zev_preconditioning_start",
        "zev_preconditioning_stop",
    ]
