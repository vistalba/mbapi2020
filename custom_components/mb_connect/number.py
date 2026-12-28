"""Target state of charge of a vehicle."""

from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .account import MercedesConfigEntry
from .coordinator import VehicleCoordinator
from .entity import ControlEntity, async_add_vehicle_entities

PARALLEL_UPDATES = 1

FEATURES = ("CHARGING_CONFIGURE", "BATTERY_MAX_SOC_CONFIGURE", "CHARGE_PROGRAM_CONFIGURE")
NUMBERS = (
    NumberEntityDescription(
        key="max_soc",
        translation_key="max_soc",
        device_class=NumberDeviceClass.BATTERY,
        mode=NumberMode.SLIDER,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.CONFIG,
    ),
)


def _is_supported(coordinator: VehicleCoordinator, _description: NumberEntityDescription) -> bool:
    """Return whether the target can be changed."""
    return coordinator.supports(*FEATURES)


async def async_setup_entry(
    hass: HomeAssistant, entry: MercedesConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the numbers."""
    async_add_vehicle_entities(entry, "number", async_add_entities, NUMBERS, _is_supported, MaxSocNumber)


class MaxSocNumber(ControlEntity[float], NumberEntity):
    """Target state of charge."""

    @property
    def _reported(self) -> float | None:
        """Return the target. It is in the charge program or in an own attribute, depending on the vehicle."""
        vehicle = self.coordinator.vehicle
        in_program = vehicle.has_feature("CHARGE_PROGRAM_CONFIGURE") or not vehicle.has_feature(*FEATURES)
        keys = ("max_soc", "maxSoc") if in_program else ("maxSoc", "max_soc")
        return next((value for key in keys if (value := vehicle.number(key)) is not None), None)

    @property
    def native_value(self) -> float | None:
        """Return the target, after a command the wanted one."""
        return self._assumed.resolve(self._reported)

    @property
    def native_min_value(self) -> float:
        """Return the lowest target."""
        return self.coordinator.vehicle.max_soc_limits()[0]

    @property
    def native_max_value(self) -> float:
        """Return the highest target."""
        return self.coordinator.vehicle.max_soc_limits()[1]

    @property
    def native_step(self) -> float:
        """Return the distance between two targets."""
        return self.coordinator.vehicle.max_soc_limits()[2]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the limits the vehicle reports itself."""
        limits = {
            "max_soc_lower_limit": self.coordinator.vehicle.number("maxSocLowerLimit"),
            "max_soc_upper_limit": self.coordinator.vehicle.number("maxSocUpperLimit"),
        }
        return {key: value for key, value in limits.items() if value is not None} or None

    async def async_set_native_value(self, value: float) -> None:
        """Change the target."""
        target = round(value)
        await self._async_command("battery_max_soc_configure", float(target), {"max_soc": target})
