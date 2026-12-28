"""Repair issues with a dialog."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.mb_connect import async_remove_config_entry_device
from custom_components.mb_connect.const import DOMAIN
from custom_components.mb_connect.diagnostics import async_get_config_entry_diagnostics
from custom_components.mb_connect.repairs import ConfirmRepairFlow, async_create_fix_flow
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component

from .conftest import AddEntry
from .server import VIN, MercedesServer

SECOND = "W1N0000000T000002"
SOC = "sensor.zh_2_state_of_charge"


def _issues(hass: HomeAssistant, name: str) -> list[ir.IssueEntry]:
    """Return the active issues of a kind."""
    return [
        issue
        for (domain, issue_id), issue in ir.async_get(hass).issues.items()
        if domain == DOMAIN and issue_id.startswith(name) and issue.active
    ]


async def _open(hass: HomeAssistant, issue: ir.IssueEntry) -> tuple[Any, Any]:
    """Open the dialog of an issue."""
    assert await async_setup_component(hass, "repairs", {})
    await hass.async_block_till_done()
    data: Any = hass.data["repairs"]
    # Older versions of Home Assistant have a dictionary
    manager = data["flow_manager"] if isinstance(data, dict) else data.flow_manager
    return manager, await manager.async_init(DOMAIN, context={"issue_id": issue.issue_id})


async def _choose(hass: HomeAssistant, issue: ir.IssueEntry, option: str) -> tuple[Any, Any]:
    """Open the dialog of an issue and choose an option of the menu."""
    manager, result = await _open(hass, issue)
    assert result["type"] == "menu"
    return manager, await manager.async_configure(result["flow_id"], {"next_step_id": option})


async def _load(hass: HomeAssistant, entry: ConfigEntry[Any], times: int = 1) -> None:
    """Compare the vehicles."""
    for _ in range(times):
        await entry.runtime_data._async_load_vehicles()
    await hass.async_block_till_done()


def _device(hass: HomeAssistant, entry: ConfigEntry[Any], vin: str = SECOND) -> dr.DeviceEntry | None:
    """Return the device of a vehicle."""
    return dr.async_get(hass).async_get_device_by_identifier((DOMAIN, vin), entry.entry_id)


@pytest.fixture(name="entry")
async def entry_fixture(server: MercedesServer, add_entry: AddEntry) -> ConfigEntry[Any]:
    """Return an entry with two vehicles."""
    server.vehicles[SECOND] = dict(server.vehicles[VIN])
    return await add_entry()


async def test_vehicle_unassigned_and_back(
    hass: HomeAssistant, server: MercedesServer, entry: ConfigEntry[Any], caplog: pytest.LogCaptureFixture
) -> None:
    """A vehicle that is missing twice keeps its device, and goes on when it is back."""
    account = entry.runtime_data
    values = server.vehicles.pop(SECOND)
    await _load(hass, entry)
    assert SECOND in account.vehicles
    assert not _issues(hass, "vehicle_unassigned")
    # An error is no proof
    server.answers["/v2/vehicles"] = (200, {"error": "x"})
    with pytest.raises(Exception, match="without vehicles"):
        await _load(hass, entry)
    server.answers.clear()
    assert SECOND in account.vehicles

    await _load(hass, entry)
    (issue,) = _issues(hass, "vehicle_unassigned")
    assert issue.translation_placeholders == {"name": "ZH 2", "account": "account"}
    assert SECOND not in str(issue)
    assert SECOND not in caplog.text
    assert set(account.vehicles) == {VIN}
    device = _device(hass, entry)
    assert device is not None
    assert hass.states.get(SOC).state == "unavailable"
    assert hass.states.get("sensor.zh_1_state_of_charge").state == "63"
    (lost,) = (await async_get_config_entry_diagnostics(hass, entry))["unassigned_vehicles"]
    assert lost["vin"].endswith("XXXXXX")

    # Commands are refused, also by the action
    before = len(server.received)
    with pytest.raises(ServiceValidationError) as error:
        await account.unassigned[SECOND].coordinator.async_send_command("doors_lock")
    assert error.value.translation_key == "vehicle_unassigned"
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(DOMAIN, "doors_lock", {"device_id": device.id}, blocking=True)
    assert error.value.translation_key == "vehicle_unassigned"
    assert len(server.received) == before
    # Late values are no reason to request the vehicles all the time
    assert not account._is_new(SECOND)
    assert account._is_new("W1N0000000T000003")

    server.vehicles[SECOND] = values
    await _load(hass, entry)
    assert not _issues(hass, "vehicle_unassigned")
    assert hass.states.get(SOC).state == "63"
    assert _device(hass, entry) == device
    assert set(account.vehicles) == {VIN, SECOND}


async def test_delete_unassigned_vehicle(hass: HomeAssistant, server: MercedesServer, entry: ConfigEntry[Any]) -> None:
    """The user deletes the device in the dialog. An empty list of vehicles deletes nothing by itself."""
    server.vehicles.clear()
    await _load(hass, entry, 2)
    assert len(_issues(hass, "vehicle_unassigned")) == 2
    issue = next(i for i in _issues(hass, "vehicle_unassigned") if i.translation_placeholders["name"] == "ZH 2")
    manager, result = await _choose(hass, issue, "delete")
    assert result["type"] == "form"
    assert _device(hass, entry) is not None
    result = await manager.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert _device(hass, entry) is None
    assert hass.states.get(SOC) is None
    assert set(entry.runtime_data.unassigned) == {VIN}
    assert len(_issues(hass, "vehicle_unassigned")) == 1
    assert _device(hass, entry, VIN) is not None


async def test_keep_unassigned_vehicle(hass: HomeAssistant, server: MercedesServer, entry: ConfigEntry[Any]) -> None:
    """An ignored issue stays ignored after a new start, and the vehicle can still come back."""
    values = server.vehicles.pop(SECOND)
    await _load(hass, entry, 2)
    _, result = await _choose(hass, _issues(hass, "vehicle_unassigned")[0], "keep")
    assert (result["type"], result["reason"]) == ("abort", "device_kept")
    assert _issues(hass, "vehicle_unassigned")[0].dismissed_version

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _load(hass, entry, 2)
    (issue,) = _issues(hass, "vehicle_unassigned")
    assert issue.dismissed_version
    assert _device(hass, entry) is not None
    assert hass.states.get(SOC).state == "unavailable"

    entities = {entity.entity_id for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    server.vehicles[SECOND] = values
    await _load(hass, entry)
    assert not _issues(hass, "vehicle_unassigned")
    # The simulated service has no values for a pull request
    assert hass.states.get(SOC).state == "unknown"
    after = {entity.entity_id for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert after == entities


async def test_unassigned_vehicle_changes_during_the_dialog(
    hass: HomeAssistant, server: MercedesServer, entry: ConfigEntry[Any]
) -> None:
    """The dialog deletes nothing if the vehicle is back, or if it is not certain yet that it is missing."""
    values = server.vehicles.pop(SECOND)
    await _load(hass, entry, 2)
    (issue,) = _issues(hass, "vehicle_unassigned")

    # Just started: the second check is still missing
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    manager, result = await _choose(hass, issue, "delete")
    result = await manager.async_configure(result["flow_id"], {})
    assert result["reason"] == "account_not_loaded"
    manager, result = await _choose(hass, issue, "delete")
    await hass.config_entries.async_unload(entry.entry_id)
    result = await manager.async_configure(result["flow_id"], {})
    assert result["reason"] == "account_not_loaded"
    # A start with the vehicle ends the issue
    server.vehicles[SECOND] = values
    delete_manager, delete = await _choose(hass, issue, "delete")
    keep_manager, keep = await _open(hass, issue)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not _issues(hass, "vehicle_unassigned")
    assert (await delete_manager.async_configure(delete["flow_id"], {}))["reason"] == "vehicle_is_back"
    result = await keep_manager.async_configure(keep["flow_id"], {"next_step_id": "keep"})
    assert result["reason"] == "vehicle_is_back"
    assert _device(hass, entry) is not None


async def test_unassigned_vehicle_without_question(
    hass: HomeAssistant, server: MercedesServer, entry: ConfigEntry[Any]
) -> None:
    """Whoever disables or deletes the device or excludes the vehicle has already decided."""
    registry = dr.async_get(hass)
    del server.vehicles[SECOND]
    await _load(hass, entry, 2)
    device = _device(hass, entry)
    assert device is not None
    registry.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await entry.runtime_data._async_check()
    assert not _issues(hass, "vehicle_unassigned")
    registry.async_update_device(device.id, disabled_by=None)
    await entry.runtime_data._async_check()
    assert _issues(hass, "vehicle_unassigned")

    assert await async_remove_config_entry_device(hass, entry, device)
    registry.async_remove_device(device.id)
    assert not _issues(hass, "vehicle_unassigned")
    assert not entry.runtime_data.unassigned

    # Excluded, first at runtime and then from the time before a restart
    del server.vehicles[VIN]
    await _load(hass, entry, 2)
    hass.config_entries.async_update_entry(entry, options={"excluded_vehicles": [VIN]})
    await hass.async_block_till_done()
    assert _device(hass, entry, VIN) is None
    assert not _issues(hass, "vehicle_unassigned")
    registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, VIN)})
    await _load(hass, entry)
    assert _device(hass, entry, VIN) is None


async def test_remove_entry_with_unassigned_vehicle(
    hass: HomeAssistant, server: MercedesServer, entry: ConfigEntry[Any]
) -> None:
    """Nothing is left of a deleted entry."""
    del server.vehicles[SECOND]
    await _load(hass, entry, 2)
    assert _issues(hass, "vehicle_unassigned")
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]


async def test_vehicle_moves_to_another_account(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry
) -> None:
    """Two accounts have the same vehicle. The second one takes over after the device was deleted."""
    first = await add_entry()
    second = await add_entry(connected=False, **{CONF_USERNAME: "other@example.com"})
    # A device of the second account is not deleted, only because the first one provides the vehicle
    dr.async_get(hass).async_get_or_create(config_entry_id=second.entry_id, identifiers={(DOMAIN, VIN)})
    await _load(hass, second, 3)
    assert _device(hass, second, VIN) is not None
    assert not _issues(hass, "vehicle_unassigned")

    vehicles = server.vehicles
    server.vehicles = {}
    await _load(hass, first, 2)
    server.vehicles = vehicles
    await _load(hass, second)
    assert not second.runtime_data.vehicles
    manager, result = await _choose(hass, _issues(hass, "vehicle_unassigned")[0], "delete")
    await manager.async_configure(result["flow_id"], {})
    await _load(hass, second)
    assert VIN in second.runtime_data.vehicles
    assert not first.runtime_data.vehicles
    lock = er.async_get(hass).async_get_entity_id("lock", DOMAIN, f"{VIN}_lock".lower())
    assert lock is not None
    assert er.async_get(hass).async_get(lock).config_entry_id == second.entry_id


async def test_other_issue(hass: HomeAssistant) -> None:
    """An issue without an own dialog has the usual one."""
    assert isinstance(await async_create_fix_flow(hass, "x", None), ConfirmRepairFlow)
