"""Values of the entities."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from typing import Any

import pytest

from custom_components.mb_connect.api.attribute import Attribute
from custom_components.mb_connect.const import DOMAIN
from custom_components.mb_connect.cover import COVERS, MercedesCover
from custom_components.mb_connect.diagnostics import async_get_config_entry_diagnostics
from custom_components.mb_connect.sensor import SENSORS, MercedesSensor, _number
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from .conftest import AddEntry, wait_for
from .server import VIN, MercedesServer


def _state(hass: HomeAssistant, platform: str, key: str) -> Any:
    """Return the state of an entity of the vehicle."""
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{VIN}_{key}".lower())
    return hass.states.get(entity_id) if entity_id else None


async def _update(hass: HomeAssistant, server: MercedesServer, **values: Any) -> None:
    """Send values and wait until they have arrived."""
    vehicle = next(iter(hass.config_entries.async_loaded_entries(DOMAIN))).runtime_data.vehicles[VIN].vehicle
    before = vehicle.partial_updates
    await server.send(**values)
    await wait_for(lambda: vehicle.partial_updates > before)
    await hass.async_block_till_done()


async def test_combustion_vehicle(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A vehicle without a high-voltage battery has other entities."""
    server.vehicles[VIN] = {
        "tanklevelpercent": {"int_value": 71, "ratio_unit": "PERCENT", "display_value": "71"},
        "rangeliquid": {"int_value": 640, "distance_unit": "KILOMETERS", "display_value": "640"},
        "oilLevel": {"int_value": 90},
        "engineState": {"bool_value": False},
        "warningenginelight": {"bool_value": False},
        "liquidconsumptionstart": {
            "double_value": 6.4,
            "combustion_consumption_unit": "LITER_PER_100KM",
            "display_value": "6.4",
        },
        "tirewarninglamp": {"int_value": 0},
        "windowstatusfrontleft": {"int_value": 2},
    }
    server.command_names = ["ENGINE_START", "DOORS_LOCK"]
    await add_entry()
    assert _state(hass, "sensor", "tanklevelpercent").state == "71"
    assert _state(hass, "sensor", "rangeliquid").state == "640"
    assert _state(hass, "sensor", "liquidconsumptionstart").attributes["unit_of_measurement"] == "L/100km"
    assert _state(hass, "binary_sensor", "enginestate").state == "off"
    for key in ("soc", "rangeelectrickm", "chargingpowerkw"):
        assert _state(hass, "sensor", key) is None
    assert _state(hass, "switch", "precond") is None
    # New values bring new entities
    await _update(hass, server, soc=50)
    assert _state(hass, "sensor", "soc").state == "50"


async def test_protection_and_monitoring(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The states have names, and an event that never happened is unknown."""
    server.vehicles[VIN] |= {
        "theftAlarmActive": {"bool_value": True},
        "lastTheftWarning": {"int_value": 1791100800},
        "lastTheftWarningReason": {"int_value": 17},
        "towProtectionSensorStatus": {"int_value": 2},
        "vehicleTheftAlarmInactiveReason": {"int_value": 2},
        "exteriorMonitoringStatus": {"int_value": 101},
        "exteriorMonitoringLastEvent": {"int_value": 1791100800},
        "interiorMonitoringStatus": {"int_value": 3},
        "interiorMonitoringLastEvent": {"int_value": 0},
        "hvBatteryPrecondAvailability": {"int_value": 2},
        "sunroofStatusFrontBlind": {"int_value": 4},
        "sunroofStatusRearBlind": {"nil_value": True, "status": 4},
        "windowStatusRearBlind": {"int_value": 2},
        "drivenTimeZEReset": {"int_value": 90},
        "remoteStartTemperature": {
            "double_value": 21.5,
            "temperature_unit": "CELSIUS",
            "display_value": "21.5",
        },
    }
    await add_entry()
    assert _state(hass, "binary_sensor", "theftalarmactive").state == "on"
    for key, state in {
        "lasttheftwarning": "2026-10-04T08:00:00+00:00",
        "lasttheftwarningreason": "door_front_left",
        "towprotectionsensorstatus": "active",
        "vehicletheftalarminactivereason": "siren_bat",
        "exteriormonitoringstatus": "ae_request_denied",
        "exteriormonitoringlastevent": "2026-10-04T08:00:00+00:00",
        "interiormonitoringstatus": "picture_taken",
        "interiormonitoringlastevent": "unknown",
        "hvbatteryprecondavailability": "temporarily_not_available_low_soc",
        "sunroofstatusfrontblind": "closing",
        "windowstatusrearblind": "closed",
        "driventimezereset": "90",
        "remotestarttemperature": "21.5",
    }.items():
        assert _state(hass, "sensor", key).state == state, key
    assert _state(hass, "sensor", "sunroofstatusrearblind") is None
    assert _state(hass, "sensor", "windowstatusrearleftblind") is None


def test_states_are_translated() -> None:
    """Every state of a list has a text in both complete languages."""
    for language in ("en", "de"):
        path = Path(__file__).parents[1] / "custom_components" / DOMAIN / "translations" / f"{language}.json"
        texts = json.loads(path.read_text())["entity"]["sensor"]
        for description in SENSORS:
            assert set(texts[description.key].get("state", ())) == set(description.options or ()), description.key


async def test_miles(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The unit is the one of the vehicle, Home Assistant converts it to the one of the user."""
    server.vehicles[VIN]["odo"] = {"int_value": 1609, "distance_unit": "MILES", "display_value": "1000"}
    await add_entry()
    state = _state(hass, "sensor", "odometer")
    if state.attributes["unit_of_measurement"] == "mi":
        assert float(state.state) == 1000
    else:
        assert float(state.state) == pytest.approx(1609.344)


async def test_units_without_a_class(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A unit Home Assistant has no class for does not lead to an error."""
    server.vehicles[VIN] |= {
        "liquidconsumptionstart": {
            "double_value": 12,
            "combustion_consumption_unit": "KM_PER_LITER",
            "display_value": "12",
        },
        "electricconsumptionstart": {
            "double_value": 18,
            "electricity_consumption_unit": "MPGE",
            "display_value": "110",
        },
    }
    await add_entry()
    assert _state(hass, "sensor", "liquidconsumptionstart").state == "12"
    assert "device_class" not in _state(hass, "sensor", "electricconsumptionstart").attributes


async def test_missing_and_unknown_values(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Values that are missing or not known are unknown, and the diagnostics name the unknown ones."""
    entry = await add_entry()
    await _update(
        hass,
        server,
        soc={"nil_value": True, "status": 3},
        ignitionstate=77,
        chargingactive={"nil_value": True, "status": 1},
        doorlockstatusvehicle=9,
        windowstatusfrontleft=9,
    )
    assert _state(hass, "sensor", "soc").state == "unknown"
    assert _state(hass, "sensor", "ignitionstate").state == "unknown"
    assert _state(hass, "binary_sensor", "chargingactive").state == "unknown"
    assert _state(hass, "lock", "lock").state == "unknown"
    assert _state(hass, "cover", "window_front_left").state == "unknown"
    assert "ignitionstate=77" in entry.runtime_data.vehicles[VIN].vehicle.unknown


@pytest.mark.parametrize(
    ("value", "state", "position"),
    [
        (0, "open", 50),
        (1, "closed", 0),
        (2, "open", 100),
        (True, "closed", 0),
    ],
)
async def test_all_windows(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, value: Any, state: str, position: int
) -> None:
    """The state of all windows comes in several forms."""
    server.vehicles[VIN]["windowStatusOverall"] = (
        {"bool_value": value} if isinstance(value, bool) else {"int_value": value}
    )
    await add_entry()
    cover = _state(hass, "cover", "windows")
    assert (cover.state, cover.attributes["current_position"]) == (state, position)


async def test_position(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The position is shown, converted from the Chinese system if the user wants that."""
    entry = await add_entry()
    state = _state(hass, "device_tracker", "tracker")
    assert (state.attributes["latitude"], state.attributes["longitude"]) == (47.0, 8.0)
    await _update(hass, server, positionLat=31.23, positionLong=121.47)
    hass.config_entries.async_update_entry(entry, options={"convert_position": True})
    await hass.async_block_till_done()
    state = _state(hass, "device_tracker", "tracker")
    assert state.attributes["latitude"] == pytest.approx(31.2319, abs=0.001)
    assert state.attributes["longitude"] == pytest.approx(121.4654, abs=0.001)
    await _update(hass, server, positionLat=0.0)
    assert "latitude" not in _state(hass, "device_tracker", "tracker").attributes


def _session(start: datetime, energy: float, cost: float, **more: Any) -> dict[str, Any]:
    """Return a charging session as the service lists it."""
    return {
        "startDateTime": start.isoformat(),
        "stopDateTime": (start + timedelta(hours=1)).isoformat(),
        "chargingAmountInKwh": energy,
        "grossPrice": cost,
        "currency": "CHF",
        "type": "PUBLIC",
        "location": {"name": "Station", "address": "Street 1", "city": "Town"},
        **more,
    }


async def test_charging_sessions(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The totals start at zero, new sessions add to them and are never counted twice."""
    now = datetime.now(UTC) - timedelta(hours=5)
    server.sessions = [_session(now, 30.5, 12.0), {"startDateTime": "?"}]
    entry = await add_entry()
    await wait_for(lambda: _state(hass, "sensor", "charging_energy_total") is not None)
    assert _state(hass, "sensor", "charging_energy_total").state == "0.0"
    last = _state(hass, "sensor", "charging_last_session")
    assert last.attributes["energy"] == 30.5
    assert "Street" not in str(_state(hass, "sensor", "charging_cost_total").attributes)

    account = entry.runtime_data
    server.sessions.append(_session(now + timedelta(hours=2), 10.0, 4.5))
    server.sessions.append(_session(now + timedelta(hours=3), 5.0, 9.0, currency="EUR"))
    for _ in range(2):
        account.charging._next = None
        await account._async_check()
        await hass.async_block_till_done()
    assert _state(hass, "sensor", "charging_energy_total").state == "15.0"
    assert _state(hass, "sensor", "charging_cost_total").state == "4.5"
    assert _state(hass, "sensor", "charging_cost_total").attributes["unit_of_measurement"] == "CHF"
    # The totals survive a restart
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.charging.totals[VIN].energy == 15.0


async def test_all_names_are_translated(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Every entity has a name of its own, and states of a list are in the list."""
    assert await async_setup_component(hass, "homeassistant", {})
    entry = await add_entry()
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        assert entity.original_name or entity.domain == "device_tracker", entity.entity_id
        assert entity.translation_key


async def test_entities_that_are_off_by_default(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry
) -> None:
    """The user can switch on more entities, and all of them have a value or are unknown."""
    server.vehicles[VIN] |= {
        "lastParkEvent": {"int_value": 1791100800},
        "chargingPower": {"double_value": 10.96},
        "hvBatteryStateOfHealth": {"int_value": 97},
        "hvBatteryPrecondDuration": {"int_value": 12},
        "endofchargetime": {"int_value": 600},
        "chargingPowerEcoLimit": {"int_value": 0},
        "oilLevel": {"string_value": "90"},
        "auxheatstatus": {"int_value": 99},
    }
    server.sessions = [_session(datetime.now(UTC) - timedelta(hours=9), 5.0, 1.0)]
    entry = await add_entry()
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        registry.async_update_entity(entity.entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: server.handshakes == 2 and entry.runtime_data.supervisor.is_connected)
    await wait_for(lambda: entry.runtime_data.vehicles[VIN].vehicle.get("lastParkEvent"))
    await hass.async_block_till_done()
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert all(hass.states.get(entity.entity_id).state != "unavailable" for entity in entities)
    states = {
        entity.unique_id.partition("_")[2]: hass.states.get(entity.entity_id)
        for entity in entities
        if entity.domain == "sensor"
    }
    assert states["connection_state"].state == "connected"
    assert states["handshakes_today"].state == "2"
    assert states["renewals_today"].state == "1"
    assert states["last_sign_in"].state == "ok"
    assert states["lastparkevent"].state == "2026-10-04T08:00:00+00:00"
    assert states["chargingpowerkw"].state == "11.0"
    assert states["last_command_state"].state == "unknown"
    await server.drop()
    await wait_for(lambda: not entry.runtime_data.supervisor.is_connected)
    await hass.async_block_till_done()
    closed = next(state for state in hass.states.async_all("sensor") if "close" in state.entity_id)
    assert closed.state not in ("unknown", "unavailable")


async def test_values_the_vehicle_should_not_send(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry
) -> None:
    """A value nobody knows is unknown and noted for the diagnostics."""
    entry = await add_entry()
    (coordinator,) = entry.runtime_data.vehicles.values()
    for description in SENSORS:
        if description.names is None and description.options is None:
            continue
        sensor = MercedesSensor(coordinator, description)
        for value in ("nonsense", 9999, None):
            coordinator.vehicle.attributes[description.attribute] = Attribute(value)
            assert sensor.native_value is None
    assert any("nonsense" in key or "9999" in key for key in coordinator.vehicle.unknown)
    assert [_number(value) for value in ("5", "1.5", "x", True, None)] == [5, 1.5, None, None, None]


async def test_cover_positions(add_entry: AddEntry, server: MercedesServer) -> None:
    """The position is reported in several forms."""
    entry = await add_entry()
    (coordinator,) = entry.runtime_data.vehicles.values()
    for description in COVERS:
        cover = MercedesCover(coordinator, description)
        for value, position in ((True, 0), ("false", 100), ("CLOSED", 0), ("open", 100), (None, None)):
            coordinator.vehicle.attributes[description.attribute] = Attribute(value)
            assert cover.current_cover_position == position


def _device_field(coordinator: Any, name: str) -> Any:
    """Return a field of the device. Older versions of Home Assistant have a dictionary for it."""
    info: Any = MercedesSensor(coordinator, SENSORS[0]).device_info
    return info.get(name) if isinstance(info, dict) else getattr(info, name)


async def test_equipment(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The look of the vehicle is on the device page."""
    entry = await add_entry()
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, VIN), entry.entry_id)
    assert device is not None
    # Mercedes-Benz sends the line without a description
    assert (device.model, device.model_id) == ("GLC EQ", "AMG Line, test blue")
    coordinator = entry.runtime_data.vehicles[VIN]
    assert (await async_get_config_entry_diagnostics(hass, entry))["vehicles"][0]["equipment"] == ["line", "paint"]
    vehicle = coordinator.vehicle
    vehicle.info = {"headUnitSoftwareVersionRaw": "1.2.3", "headUnitType": "TYPE", "mbOsVersion": "MBOS_VERSION_1_0"}
    assert _device_field(coordinator, "sw_version") == "1.2.3 - TYPE - MB.OS 1.0"
    vehicle.set_equipment({"paint": "x", "upholstery": {"code": "", "description": None}, "line": {"code": 123}})
    assert vehicle.equipment == {"line": "123"}
    vehicle.set_equipment({})
    assert _device_field(coordinator, "model_id") is None
