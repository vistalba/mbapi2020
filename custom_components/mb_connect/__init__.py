"""Mercedes-Benz Connect: vehicles of Mercedes-Benz in Home Assistant."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.typing import ConfigType

from .account import Account, MercedesConfigEntry
from .const import DOMAIN, PLATFORMS
from .recording import async_remove_recording
from .repairs import async_delete_issues, async_delete_unassigned_issue
from .services import async_setup_services
from .storage import EntryStorage
from .unknown_data import async_load_unknown_data, async_remove_unknown_data, async_update_unknown_data

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the actions. They exist also without an entry, so that automations can be checked."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MercedesConfigEntry) -> bool:
    """Set up an account. The connection opens in the background after the entities exist."""
    await async_load_unknown_data(hass)
    account = Account(hass, entry)
    await account.async_setup()
    entry.runtime_data = account
    account.async_register_device()
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        await account.async_stop()
        raise
    account.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_options_changed))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MercedesConfigEntry) -> bool:
    """Close the connection and remove the entities."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_stop()
    async_delete_issues(hass, entry.entry_id)
    async_update_unknown_data(hass, without=entry.entry_id)
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: MercedesConfigEntry, device: DeviceEntry
) -> bool:
    """Allow to delete the device of a vehicle that is not in the account any more."""
    account = entry.runtime_data
    known = {(DOMAIN, entry.entry_id), *((DOMAIN, vin) for vin in account.vehicles)}
    if not known.isdisjoint(device.identifiers):
        return False
    for domain, identifier in device.identifiers:
        if domain == DOMAIN:
            account.async_device_removed(identifier)
    # The issue can be left from the time before a restart
    async_delete_unassigned_issue(hass, entry.entry_id, device.id)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: MercedesConfigEntry) -> None:
    """Delete everything that was stored for an account."""
    await EntryStorage(hass, entry.entry_id).async_remove()
    await async_remove_recording(hass, entry.entry_id)
    async_delete_issues(hass, entry.entry_id, unassigned=True)
    if not any(other.entry_id != entry.entry_id for other in hass.config_entries.async_entries(DOMAIN)):
        await async_remove_unknown_data(hass)


async def _async_options_changed(hass: HomeAssistant, entry: MercedesConfigEntry) -> None:
    """Take over changed options without a new connection."""
    await entry.runtime_data.async_options_changed()
