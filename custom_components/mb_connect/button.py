"""Buttons of a vehicle."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .account import MercedesConfigEntry
from .coordinator import VehicleCoordinator
from .entity import MercedesEntity, async_add_vehicle_entities

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class MercedesButtonDescription(ButtonEntityDescription):
    """Button with its command."""

    feature: str
    command: str


BUTTONS = (
    MercedesButtonDescription(
        key="btn_exterior_monitoring_take_picture",
        translation_key="btn_exterior_monitoring_take_picture",
        feature="EXTERIOR_MONITORING_TAKE_PICTURE",
        command="exterior_monitoring_take_picture",
    ),
    MercedesButtonDescription(
        key="btn_interior_monitoring_take_picture",
        translation_key="btn_interior_monitoring_take_picture",
        feature="INTERIOR_MONITORING_TAKE_PICTURE",
        command="interior_monitoring_take_picture",
    ),
    MercedesButtonDescription(
        key="btn_preheat_start_now",
        translation_key="btn_preheat_start_now",
        feature="ZEV_PRECONDITIONING_START",
        command="preheat_start",
    ),
    MercedesButtonDescription(
        key="btn_preheat_stop_now",
        translation_key="btn_preheat_stop_now",
        feature="ZEV_PRECONDITIONING_STOP",
        command="preheat_stop",
    ),
    MercedesButtonDescription(
        key="btn_sigpos_horn_start_now",
        translation_key="btn_sigpos_horn_start_now",
        feature="SIGPOS_START_HORN",
        command="horn",
    ),
    MercedesButtonDescription(
        key="btn_sigpos_start_now",
        translation_key="btn_sigpos_start_now",
        feature="SIGPOS_START",
        command="sigpos_start",
    ),
    MercedesButtonDescription(
        key="btn_theft_alarm_stop",
        translation_key="btn_theft_alarm_stop",
        feature="THEFTALARM_STOP",
        command="theft_alarm_stop",
    ),
    MercedesButtonDescription(
        key="btn_windows_ventilate",
        translation_key="btn_windows_ventilate",
        feature="WINDOWS_VENTILATE",
        command="windows_ventilate",
    ),
)


def _is_supported(coordinator: VehicleCoordinator, description: MercedesButtonDescription) -> bool:
    """Return whether the vehicle has the command."""
    return coordinator.supports(description.feature)


async def async_setup_entry(
    hass: HomeAssistant, entry: MercedesConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the buttons."""
    async_add_vehicle_entities(entry, "button", async_add_entities, BUTTONS, _is_supported, MercedesButton)


class MercedesButton(MercedesEntity, ButtonEntity):
    """Button of a vehicle."""

    entity_description: MercedesButtonDescription

    async def async_press(self) -> None:
        """Send the command."""
        await self.coordinator.async_send_command(self.entity_description.command)
