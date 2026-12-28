"""Switches of a vehicle."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .account import MercedesConfigEntry
from .binary_sensor import ON_OFF
from .coordinator import VehicleCoordinator
from .entity import ControlEntity, async_add_vehicle_entities

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class MercedesSwitchDescription(SwitchEntityDescription):
    """Switch with its attribute and commands."""

    attribute: str
    features: tuple[str, ...]
    turn_on: str
    turn_off: str


SWITCHES = (
    MercedesSwitchDescription(
        key="precond",
        translation_key="precond",
        attribute="precondStatus",
        features=("ZEV_PRECONDITIONING_START", "ZEV_PRECONDITIONING_STOP"),
        turn_on="climate_on",
        turn_off="climate_off",
    ),
    MercedesSwitchDescription(
        key="auxheat",
        translation_key="auxheat",
        attribute="auxheatActive",
        features=("AUXHEAT_START", "AUXHEAT_STOP", "auxHeat"),
        turn_on="auxheat_start",
        turn_off="auxheat_stop",
    ),
)


def _is_supported(coordinator: VehicleCoordinator, description: MercedesSwitchDescription) -> bool:
    """Return whether the vehicle has the commands."""
    return coordinator.supports(*description.features)


async def async_setup_entry(
    hass: HomeAssistant, entry: MercedesConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the switches."""
    async_add_vehicle_entities(entry, "switch", async_add_entities, SWITCHES, _is_supported, MercedesSwitch)


class MercedesSwitch(ControlEntity[bool], SwitchEntity):
    """Switch of a vehicle."""

    entity_description: MercedesSwitchDescription

    @property
    def is_on(self) -> bool | None:
        """Return the state, after a command the wanted one."""
        value = self.coordinator.vehicle.value(self.entity_description.attribute)
        return self._assumed.resolve(ON_OFF.get(str(value).lower()))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch it on."""
        await self._async_command(self.entity_description.turn_on, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch it off."""
        await self._async_command(self.entity_description.turn_off, False)
