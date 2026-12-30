"""Diagnostics: first an evaluation, then the records and the vehicles. They contain no personal data.

They work also for an entry that cannot be set up, because the records matter most then.
"""

from __future__ import annotations

from dataclasses import asdict
import time
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_PIN
from homeassistant.core import HomeAssistant

from .account import Account, MercedesConfigEntry, async_environment
from .api.budget import Budget, BudgetState
from .api.model import Vehicle
from .api.records import Records
from .api.util import mask_text, mask_vin
from .const import CONF_EXCLUDED_VEHICLES
from .recording import anonymize, is_private
from .storage import EntryStorage

REDACTED = "**REDACTED**"
# Attributes with names that the user has chosen
NAMES = frozenset({"geofencing_zone", "smartChargingLocation", "smartChargingStation"})
# Parts of a command that say nothing about the vehicle
SKIPPED = frozenset({"indicatorImageUrl", "reasonDetails"})


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: MercedesConfigEntry) -> dict[str, Any]:
    """Return the diagnostics of an account."""
    if entry.state is ConfigEntryState.LOADED:
        account: Account | None = entry.runtime_data
    else:
        account = None
    if account is not None:
        supervisor, records, budget = account.supervisor, account.records, account.budget
        state, since, action = str(supervisor.state), supervisor.state_since, supervisor.next_action
        records.environment = await async_environment(hass, entry, account)
    else:
        records, budget = await _async_read_records(hass, entry)
        state, since, action = f"entry {entry.state}", time.time(), "none"
        records.environment = await async_environment(hass, entry, None)
    options = {
        key: REDACTED if key == CONF_PIN else value
        for key, value in entry.options.items()
        if key != CONF_EXCLUDED_VEHICLES
    }
    result: dict[str, Any] = anonymize_values(
        {
            "evaluation": records.evaluate(budget, state, since, action),
            "setup_error": entry.error_reason_translation_key,
            "options": options | {CONF_EXCLUDED_VEHICLES: len(entry.options.get(CONF_EXCLUDED_VEHICLES, []))},
            "password_stored": CONF_PASSWORD in entry.data,
            "vehicles": [_describe(vehicle.vehicle) for vehicle in account.vehicles.values()] if account else [],
            "unknown_messages": [finding.as_dict() for finding in account.unknown_data.messages.values()]
            if account
            else [],
            "unassigned_vehicles": [
                {"vin": mask_vin(vin), "since": vehicle.since.isoformat()}
                for vin, vehicle in account.unassigned.items()
            ]
            if account
            else [],
            "records": records.export(),
        }
    )
    return result


async def _async_read_records(hass: HomeAssistant, entry: MercedesConfigEntry) -> tuple[Records, Budget]:
    """Return the stored records of an entry that is not set up."""
    storage = EntryStorage(hass, entry.entry_id)
    state = await storage.async_load_state() or {}
    data = await storage.async_load_records()
    try:
        records = Records(data)
    except (AttributeError, KeyError, TypeError, ValueError):
        records = Records()
        records.note_loss("records")
    try:
        budget = Budget(BudgetState.from_dict(state["budget"]))
    except (AttributeError, KeyError, TypeError, ValueError):
        budget = Budget()
    return records, budget


def anonymize_values(value: Any) -> Any:
    """Return a part of the diagnostics with every VIN masked."""
    if isinstance(value, dict):
        return {mask_text(str(key)): anonymize_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [anonymize_values(item) for item in value]
    return mask_text(value) if isinstance(value, str) else value


def _describe(vehicle: Vehicle) -> dict[str, Any]:
    """Return what is known about a vehicle, without plate, position and names."""
    return {
        "vin": mask_vin(vehicle.vin),
        "model": vehicle.model,
        "is_owner": vehicle.is_owner,
        "info": anonymize(vehicle.info),
        # Only what is known, because the look helps to recognize the vehicle
        "equipment": sorted(vehicle.equipment),
        "last_update": vehicle.last_update.isoformat() if vehicle.last_update else None,
        "last_source": vehicle.last_source,
        "full_updates": vehicle.full_updates,
        "partial_updates": vehicle.partial_updates,
        "unknown": [finding.as_dict() for finding in vehicle.unknown.values()],
        "services": [{"id": number, **asdict(service)} for number, service in sorted(vehicle.services.items())],
        "features": dict(sorted(vehicle.features.items())),
        "commands": [
            anonymize({key: value for key, value in command.items() if key not in SKIPPED})
            for command in vehicle.commands
        ],
        "attributes": {
            key: {
                "value": REDACTED if key in NAMES or is_private(key) else anonymize(_plain(attribute.value)),
                "display": REDACTED if key in NAMES or is_private(key) else anonymize(attribute.display),
                "unit": attribute.unit,
                "status": str(attribute.status),
            }
            for key, attribute in sorted(vehicle.attributes.items())
        },
    }


def _plain(value: Any) -> Any:
    """Return a value that can be written as JSON."""
    return value if value is None or isinstance(value, (bool, int, float, str, list, tuple, dict)) else str(value)
