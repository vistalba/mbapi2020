"""Common parts of the entities."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Any

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .account import MercedesConfigEntry
from .const import DOMAIN, MANUFACTURER
from .coordinator import COMMAND_TIMEOUT, VehicleCoordinator


def unique_id(vin: str, key: str) -> str:
    """Return the unique ID of an entity of a vehicle."""
    return f"{vin}_{key}".lower()


@callback
def async_add_vehicle_entities[Description: EntityDescription](
    entry: MercedesConfigEntry,
    platform: str,
    async_add_entities: AddConfigEntryEntitiesCallback,
    descriptions: Iterable[Description],
    is_supported: Callable[[VehicleCoordinator, Description], bool],
    create: Callable[[VehicleCoordinator, Description], Entity],
) -> None:
    """Add the entities each vehicle supports, now and whenever a vehicle can do more.

    An entity that existed before is added in any case. After a start in pull mode some values are missing
    for a while, and it would be shown as not provided any more.
    """
    account = entry.runtime_data
    registry = er.async_get(account.hass)
    known: dict[VehicleCoordinator, set[str]] = {}
    descriptions = list(descriptions)

    @callback
    def _add(coordinator: VehicleCoordinator) -> None:
        """Add what is missing."""
        keys = known.setdefault(coordinator, set())
        new = [
            description
            for description in descriptions
            if description.key not in keys
            and (
                is_supported(coordinator, description)
                or registry.async_get_entity_id(platform, DOMAIN, unique_id(coordinator.vin, description.key))
            )
        ]
        if new:
            keys.update(description.key for description in new)
            async_add_entities(create(coordinator, description) for description in new)

    account.async_listen_extended(_add)


class MercedesEntity(CoordinatorEntity[VehicleCoordinator]):
    """Entity of a vehicle."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: VehicleCoordinator, description: EntityDescription) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = unique_id(coordinator.vin, description.key)

    @property
    def device_info(self) -> DeviceInfo:
        """Return the vehicle."""
        vehicle = self.coordinator.vehicle
        info = vehicle.info
        # Newer head units report their version only in the raw field
        software = info.get("headUnitSoftwareVersion") or info.get("headUnitSoftwareVersionRaw")
        # Such as MBOS_VERSION_1_0
        system = str(info.get("mbOsVersion") or "").removeprefix("MBOS_VERSION_").replace("_", ".")
        return DeviceInfo(
            identifiers={(DOMAIN, vehicle.vin)},
            manufacturer=MANUFACTURER,
            model=vehicle.model or None,
            # Home Assistant shows it in brackets after the model, there is no field for the look
            model_id=", ".join(vehicle.equipment.values()) or None,
            name=vehicle.name,
            serial_number=vehicle.vin,
            sw_version=_join(software, info.get("headUnitType"), f"MB.OS {system}" if system else None),
            hw_version=_join(info.get("starArchitecture"), info.get("tcuType")),
            via_device_id=self.coordinator.account.device_id,
        )

    @property
    def available(self) -> bool:
        """Return whether the values are current."""
        account = self.coordinator.account
        return account.is_available and self.coordinator.vin in account.vehicles

    def _extra(self, keys: Sequence[str]) -> dict[str, Any] | None:
        """Return the valid values of further attributes."""
        values = {}
        for key in keys:
            attribute = self.coordinator.vehicle.get(key)
            if attribute is not None and attribute.is_valid:
                values[key] = attribute.display if attribute.display is not None else attribute.value
        return values or None


def _join(*parts: str | None) -> str | None:
    """Return the known parts as one text."""
    return " - ".join(str(part) for part in parts if part) or None


class AssumedState[T]:
    """State that is shown after a command, until the vehicle confirms it or the time is over.

    A vehicle sends old values for a while after a command. Without this the entity would jump back.
    """

    def __init__(self, entity: Entity) -> None:
        """Initialize."""
        self._entity = entity
        self._value: T | None = None
        self._cancel: CALLBACK_TYPE | None = None

    @callback
    def set(self, value: T) -> None:
        """Assume a state."""
        self.clear()
        self._value = value
        self._cancel = async_call_later(self._entity.hass, COMMAND_TIMEOUT, self._expired)
        self._entity.async_write_ha_state()

    @callback
    def clear(self) -> None:
        """Forget the assumed state."""
        self._value = None
        if self._cancel is not None:
            self._cancel()
            self._cancel = None

    @callback
    def _expired(self, _now: datetime) -> None:
        """Return to the reported state."""
        self._cancel = None
        self._value = None
        self._entity.async_write_ha_state()

    def resolve(self, reported: T | None) -> T | None:
        """Return the state to show."""
        if self._value is None:
            return reported
        if reported == self._value:
            self.clear()
            return reported
        return self._value


class ControlEntity[T](MercedesEntity):
    """Entity that sends commands and shows the wanted state until the vehicle confirms it."""

    def __init__(self, coordinator: VehicleCoordinator, description: EntityDescription) -> None:
        """Initialize."""
        super().__init__(coordinator, description)
        self._assumed: AssumedState[T] = AssumedState(self)

    async def async_will_remove_from_hass(self) -> None:
        """Stop the timer."""
        self._assumed.clear()
        await super().async_will_remove_from_hass()

    async def _async_command(self, name: str, wanted: T, parameters: dict[str, Any] | None = None) -> None:
        """Send a command and assume its result. After a failure the reported state is shown again."""
        try:
            await self.coordinator.async_send_command(name, parameters, on_sent=lambda: self._assumed.set(wanted))
        except BaseException:
            self._assumed.clear()
            self.async_write_ha_state()
            raise
