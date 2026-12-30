"""Binary sensors of a vehicle."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorEntityDescription
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .account import MercedesConfigEntry
from .api.attribute import Status
from .coordinator import VehicleCoordinator
from .entity import MercedesEntity, async_add_vehicle_entities

PARALLEL_UPDATES = 0

# Vehicles send numbers, texts or true and false
ON_OFF: Mapping[str, bool] = {"0": False, "1": True, "false": False, "true": True, "inactive": False, "active": True}


@dataclass(frozen=True, kw_only=True)
class MercedesBinarySensorDescription(BinarySensorEntityDescription):
    """Binary sensor and the attribute it shows."""

    attribute: str
    # Values with another meaning than in ON_OFF
    values: Mapping[str, bool] = field(default_factory=dict)
    inverted: bool = False
    extra: tuple[str, ...] = ()


def _problem(
    key: str, attribute: str, values: Mapping[str, bool] | None = None, extra: tuple[str, ...] = ()
) -> MercedesBinarySensorDescription:
    """Return the description of a warning."""
    return MercedesBinarySensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        device_class=BinarySensorDeviceClass.PROBLEM,
        values=values or {},
        extra=extra,
    )


BINARY_SENSORS = (
    MercedesBinarySensorDescription(
        key="chargingactive",
        translation_key="chargingactive",
        attribute="chargingactive",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
    ),
    MercedesBinarySensorDescription(
        key="vehicleonline",
        translation_key="vehicleonline",
        attribute="vehicleDataConnectionState",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MercedesBinarySensorDescription(
        key="windowstatusoverall",
        translation_key="windowstatusoverall",
        attribute="windowStatusOverall",
        device_class=BinarySensorDeviceClass.WINDOW,
        # The vehicle reports whether the windows are closed
        values={"2": False, "3": False, "4": False},
        inverted=True,
        extra=(
            "windowstatusfrontleft",
            "windowstatusfrontleftblind",
            "windowstatusfrontright",
            "windowstatusfrontrightblind",
            "windowstatusrearleft",
            "windowstatusrearleftblind",
            "windowstatusrearright",
            "windowstatusrearrightblind",
        ),
    ),
    MercedesBinarySensorDescription(
        key="parkbrakestatus",
        translation_key="parkbrakestatus",
        attribute="parkbrakestatus",
        extra=("preWarningBrakeLiningWear",),
    ),
    MercedesBinarySensorDescription(
        key="remotestartactive",
        translation_key="remotestartactive",
        attribute="remoteStartActive",
        device_class=BinarySensorDeviceClass.RUNNING,
        extra=("remoteStartTemperature",),
    ),
    MercedesBinarySensorDescription(
        key="enginestate",
        translation_key="enginestate",
        attribute="engineState",
        device_class=BinarySensorDeviceClass.RUNNING,
    ),
    MercedesBinarySensorDescription(
        key="decklidstatus",
        translation_key="decklidstatus",
        attribute="decklidstatus",
        device_class=BinarySensorDeviceClass.OPENING,
    ),
    MercedesBinarySensorDescription(
        key="doorlockstatusdecklid",
        translation_key="doorlockstatusdecklid",
        attribute="doorlockstatusdecklid",
        device_class=BinarySensorDeviceClass.LOCK,
    ),
    MercedesBinarySensorDescription(
        key="chargeflapacstatus",
        translation_key="chargeflapacstatus",
        attribute="chargeFlapACStatus",
        device_class=BinarySensorDeviceClass.DOOR,
        # 0 is open, 1 is closed, 2 is pressed, which counts as open
        values={"2": False},
        inverted=True,
    ),
    MercedesBinarySensorDescription(
        key="preclimatestatus",
        translation_key="preclimatestatus",
        attribute="precondStatus",
        device_class=BinarySensorDeviceClass.RUNNING,
        extra=(
            "precondActive",
            "precondAtDepartureDisable",
            "precondDuration",
            "precondError",
            "precondNow",
            "precondNowError",
            "precondOperatingMode",
            "precondSeatFrontLeft",
            "precondSeatFrontRight",
            "precondSeatRearLeft",
            "precondSeatRearRight",
            "precondState",
            "precondatdeparture",
            "temperature_points_frontLeft",
            "temperature_points_frontRight",
            "temperature_points_rearLeft",
            "temperature_points_rearRight",
        ),
    ),
    MercedesBinarySensorDescription(
        key="theftsystemarmed",
        translation_key="theftsystemarmed",
        attribute="theftSystemArmed",
        extra=(
            "carAlarmLastTime",
            "carAlarmReason",
            "collisionAlarmTimestamp",
            "exteriorMonitoringLastEvent",
            "exteriorMonitoringStatus",
            "interiorMonitoringLastEvent",
            "interiorMonitoringStatus",
            "interiorProtectionStatus",
            "interiorSensor",
            "lastParkEvent",
            "lastTheftWarning",
            "lastTheftWarningReason",
            "parkEventLevel",
            "parkEventSensorStatus",
            "parkEventType",
            "theftAlarmActive",
            "towProtectionSensorStatus",
            "towSensor",
        ),
    ),
    MercedesBinarySensorDescription(
        key="theftalarmactive",
        translation_key="theftalarmactive",
        attribute="theftAlarmActive",
    ),
    _problem("hvbatterythermalwarning", "hvBatteryThermalPropagationEvent", {"2": True}),
    _problem("liquidrangecritical", "liquidRangeCritical"),
    _problem(
        "tirewarninglamp",
        "tirewarninglamp",
        {"2": True},
        (
            "tireMarkerFrontLeft",
            "tireMarkerFrontRight",
            "tireMarkerRearLeft",
            "tireMarkerRearRight",
            "tireTemperatureFrontLeft",
            "tireTemperatureFrontRight",
            "tireTemperatureRearLeft",
            "tireTemperatureRearRight",
            "tirewarningsprw",
            "tirewarningsrdk",
        ),
    ),
    _problem("warningbrakefluid", "warningbrakefluid"),
    _problem("warningbrakeliningwear", "warningBrakeLiningWear"),
    _problem("warningcoolantlevellow", "warningcoolantlevellow"),
    _problem("warningenginelight", "warningenginelight", extra=("warninglowbattery",)),
    _problem("warningwashwater", "warningwashwater"),
)


def _is_supported(coordinator: VehicleCoordinator, description: MercedesBinarySensorDescription) -> bool:
    """Return whether the vehicle has the attribute."""
    attribute = coordinator.vehicle.get(description.attribute)
    return attribute is not None and attribute.status is not Status.NOT_AVAILABLE


async def async_setup_entry(
    hass: HomeAssistant, entry: MercedesConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the binary sensors."""
    async_add_vehicle_entities(
        entry, "binary_sensor", async_add_entities, BINARY_SENSORS, _is_supported, MercedesBinarySensor
    )


class MercedesBinarySensor(MercedesEntity, BinarySensorEntity):
    """Binary sensor of a vehicle."""

    entity_description: MercedesBinarySensorDescription

    @property
    def is_on(self) -> bool | None:
        """Return the state."""
        description = self.entity_description
        value = str(self.coordinator.vehicle.value(description.attribute)).lower()
        state = description.values.get(value, ON_OFF.get(value))
        if state is None:
            return None
        return state is not description.inverted

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return related values."""
        return self._extra(self.entity_description.extra)
