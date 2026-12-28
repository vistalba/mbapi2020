"""Information for the system health page."""

from __future__ import annotations

from collections import Counter
from typing import Any

from homeassistant.components import system_health
from homeassistant.const import CONF_REGION
from homeassistant.core import HomeAssistant, callback
from homeassistant.loader import async_get_integration

from .account import MercedesConfigEntry
from .api.regions import REGIONS, Region
from .const import DOMAIN


@callback
def async_register(hass: HomeAssistant, register: system_health.SystemHealthRegistration) -> None:
    """Register the information."""
    register.async_register_info(system_health_info)


async def system_health_info(hass: HomeAssistant) -> dict[str, Any]:
    """Return the information."""
    entries: list[MercedesConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    states = Counter(str(entry.runtime_data.supervisor.state) for entry in entries)
    region = Region(entries[0].data[CONF_REGION]) if entries else Region.EUROPE
    integration = await async_get_integration(hass, DOMAIN)
    return {
        "version": str(integration.version),
        "can_reach_server": system_health.async_check_can_reach_url(hass, REGIONS[region].rest_url),
        "connection_state": ", ".join(f"{state} ({count})" for state, count in sorted(states.items())) or "-",
        "used_hours": ", ".join(str(entry.runtime_data.budget.used) for entry in entries) or "-",
        "vehicles": sum(len(entry.runtime_data.vehicles) for entry in entries),
    }
