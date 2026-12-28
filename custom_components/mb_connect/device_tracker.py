"""Position of a vehicle."""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker.entity import TrackerEntity, TrackerEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .account import MercedesConfigEntry
from .api.attribute import Status
from .api.util import gcj02_to_wgs84
from .coordinator import VehicleCoordinator
from .entity import MercedesEntity, async_add_vehicle_entities

PARALLEL_UPDATES = 0

TRACKERS = (TrackerEntityDescription(key="tracker", translation_key="tracker"),)


def _is_supported(coordinator: VehicleCoordinator, _description: TrackerEntityDescription) -> bool:
    """Return whether the vehicle reports its position."""
    attribute = coordinator.vehicle.get("positionLong")
    return attribute is not None and attribute.status in (Status.VALID, Status.NOT_RECEIVED)


async def async_setup_entry(
    hass: HomeAssistant, entry: MercedesConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the trackers."""
    async_add_vehicle_entities(entry, "device_tracker", async_add_entities, TRACKERS, _is_supported, MercedesTracker)


class MercedesTracker(MercedesEntity, TrackerEntity):
    """Position of a vehicle."""

    @property
    def _position(self) -> tuple[float, float] | None:
        """Return longitude and latitude. 0 means that the vehicle does not know it."""
        vehicle = self.coordinator.vehicle
        longitude, latitude = vehicle.number("positionLong"), vehicle.number("positionLat")
        if not longitude or not latitude:
            return None
        if self.coordinator.account.convert_position:
            return gcj02_to_wgs84(longitude, latitude)
        return longitude, latitude

    @property
    def latitude(self) -> float | None:
        """Return the latitude."""
        position = self._position
        return position[1] if position is not None else None

    @property
    def longitude(self) -> float | None:
        """Return the longitude."""
        position = self._position
        return position[0] if position is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the direction."""
        return self._extra(("positionHeading",))
