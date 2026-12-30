"""Windows of a vehicle."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityDescription,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .account import MercedesConfigEntry
from .api.attribute import Status
from .api.commands import WINDOW_POSITIONS
from .api.util import to_int
from .coordinator import VehicleCoordinator
from .entity import ControlEntity, async_add_vehicle_entities

PARALLEL_UPDATES = 1

MOVE = "variableOpenableWindow"
OPEN = "WINDOWS_OPEN"
CLOSE = "WINDOWS_CLOSE"
# Positions for the numbers of the vehicle. A window that is moving has none
POSITIONS = {0: 50, 1: 100, 2: 0, 3: 10, 4: 50}
# All windows: whether they are closed, or a number
OVERALL_POSITIONS = {0: 50, 1: 0, 2: 100, 3: 10}


def _attribute(window: str) -> str:
    """Return the attribute with the status of a window."""
    return f"windowstatus{window.replace('_', '')}"


@dataclass(frozen=True, kw_only=True)
class MercedesCoverDescription(CoverEntityDescription):
    """Window with its attribute."""

    attribute: str
    windows: tuple[str, ...]
    features: tuple[str, ...] = (MOVE,)
    is_overall: bool = False


COVERS = (
    MercedesCoverDescription(
        key="windows",
        translation_key="windows",
        device_class=CoverDeviceClass.WINDOW,
        attribute="windowStatusOverall",
        windows=WINDOW_POSITIONS,
        features=(OPEN, CLOSE, MOVE),
        is_overall=True,
    ),
    *(
        MercedesCoverDescription(
            key=f"window_{window}",
            translation_key=f"window_{window}",
            device_class=CoverDeviceClass.WINDOW,
            attribute=_attribute(window),
            windows=(window,),
        )
        for window in WINDOW_POSITIONS
    ),
)


def _has_window(coordinator: VehicleCoordinator, window: str) -> bool:
    """Return False if the vehicle reports that it does not have the window, or that it cannot be moved.

    An attribute without a time was only missing in a full message, which does not rule out the window.
    """
    status = coordinator.vehicle.get(_attribute(window))
    return status is None or status.status is not Status.NOT_AVAILABLE or not status.timestamp


def _is_supported(coordinator: VehicleCoordinator, description: MercedesCoverDescription) -> bool:
    """Return whether the vehicle can move the windows."""
    if not coordinator.supports(*description.features):
        return False
    if description.is_overall:
        return True
    # The feature belongs to the whole vehicle, a coupe has it for the front windows only. The first answer in
    # pull mode can be empty, so this waits for the status or for a message with everything.
    vehicle = coordinator.vehicle
    is_known = vehicle.get(description.attribute) is not None or vehicle.full_updates > 0
    return is_known and _has_window(coordinator, description.windows[0])


async def async_setup_entry(
    hass: HomeAssistant, entry: MercedesConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the windows."""
    async_add_vehicle_entities(entry, "cover", async_add_entities, COVERS, _is_supported, MercedesCover)


class MercedesCover(ControlEntity[int], CoverEntity):
    """Window or all windows of a vehicle. A command shows as moving until the vehicle confirms it."""

    entity_description: MercedesCoverDescription

    @property
    def supported_features(self) -> CoverEntityFeature:
        """Return what the vehicle can do at the moment."""
        supports, is_overall = self.coordinator.supports, self.entity_description.is_overall
        features = CoverEntityFeature(0)
        if supports(MOVE):
            features |= CoverEntityFeature.SET_POSITION
        if supports(MOVE, OPEN) or not is_overall:
            features |= CoverEntityFeature.OPEN
        if supports(MOVE, CLOSE) or not is_overall:
            features |= CoverEntityFeature.CLOSE
        return features

    @property
    def current_cover_position(self) -> int | None:
        """Return the position the vehicle reports."""
        value = self.coordinator.vehicle.value(self.entity_description.attribute)
        is_overall = self.entity_description.is_overall
        if isinstance(value, bool) or str(value).lower() in ("true", "false"):
            return 0 if str(value).lower() == "true" else 100
        if str(value).upper() in ("CLOSED", "OPEN"):
            return 0 if str(value).upper() == "CLOSED" else 100
        number = to_int(value)
        return (OVERALL_POSITIONS if is_overall else POSITIONS).get(number) if number is not None else None

    @property
    def is_closed(self) -> bool | None:
        """Return whether it is closed."""
        position = self.current_cover_position
        return None if position is None else position == 0

    @property
    def _distance(self) -> int:
        """Return how far a command still has to move it."""
        position = self.current_cover_position
        wanted = self._assumed.resolve(position)
        return wanted - position if wanted is not None and position is not None else 0

    @property
    def is_opening(self) -> bool:
        """Return whether it opens."""
        return self._distance > 0

    @property
    def is_closing(self) -> bool:
        """Return whether it closes."""
        return self._distance < 0

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open it."""
        if self.entity_description.is_overall and self.coordinator.supports(OPEN):
            await self._async_command("windows_open", 100)
        else:
            await self._async_move(100)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close it. The command for all windows needs no PIN."""
        if self.entity_description.is_overall and self.coordinator.supports(CLOSE):
            await self._async_command("windows_close", 0)
        else:
            await self._async_move(0)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Move it to a position."""
        await self._async_move(kwargs[ATTR_POSITION])

    async def _async_move(self, position: int) -> None:
        """Move the windows the vehicle has."""
        windows = [window for window in self.entity_description.windows if _has_window(self.coordinator, window)]
        await self._async_command("windows_move", position, dict.fromkeys(windows, position))
