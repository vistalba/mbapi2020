"""Lock of a vehicle."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity, LockEntityDescription
from homeassistant.const import ATTR_CODE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .account import MercedesConfigEntry
from .api.util import to_int
from .coordinator import VehicleCoordinator
from .entity import ControlEntity, async_add_vehicle_entities

PARALLEL_UPDATES = 1

LOCKS = (LockEntityDescription(key="lock", translation_key="lock"),)
# 0 is unlocked, 1 locked from the inside, 2 locked, 3 partly unlocked
IS_LOCKED = {0: False, 1: True, 2: True, 3: False}


def _is_supported(coordinator: VehicleCoordinator, _description: LockEntityDescription) -> bool:
    """Return whether the vehicle can be locked."""
    return coordinator.supports("DOORS_LOCK")


async def async_setup_entry(
    hass: HomeAssistant, entry: MercedesConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the locks."""
    async_add_vehicle_entities(entry, "lock", async_add_entities, LOCKS, _is_supported, MercedesLock)


class MercedesLock(ControlEntity[bool], LockEntity):
    """Lock of a vehicle. It shows "locked" only after the vehicle has confirmed it."""

    @property
    def _reported(self) -> bool | None:
        """Return whether the vehicle says that it is locked."""
        value = to_int(self.coordinator.vehicle.value("doorlockstatusvehicle"))
        return IS_LOCKED.get(value) if value is not None else None

    @property
    def _wanted(self) -> bool | None:
        """Return what a command wants and the vehicle has not confirmed yet."""
        reported = self._reported
        wanted = self._assumed.resolve(reported)
        return wanted if wanted is not reported else None

    @property
    def is_locked(self) -> bool | None:
        """Return whether the vehicle is locked."""
        return self._reported

    @property
    def is_locking(self) -> bool:
        """Return whether the vehicle is being locked."""
        return self._wanted is True

    @property
    def is_unlocking(self) -> bool:
        """Return whether the vehicle is being unlocked."""
        return self._wanted is False

    @property
    def code_format(self) -> str | None:
        """Return the form of the PIN, if it is not stored.

        Home Assistant uses it for all actions, but locking needs no PIN. So it can also be empty.
        """
        return None if self.coordinator.account.pin else r"^(\d{4})?$"

    async def async_lock(self, **kwargs: Any) -> None:
        """Lock the vehicle. It needs no PIN."""
        await self._async_command("doors_lock", True)

    async def async_unlock(self, **kwargs: Any) -> None:
        """Unlock the vehicle."""
        await self._async_command("doors_unlock", False, {"pin": kwargs.get(ATTR_CODE)})
