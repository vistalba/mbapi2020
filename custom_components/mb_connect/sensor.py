"""Sensors of a vehicle and of the account."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.components.sensor.const import DEVICE_CLASS_UNITS
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfEnergyDistance,
    UnitOfLength,
    UnitOfPower,
    UnitOfPressure,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .account import Account, MercedesConfigEntry
from .api.attribute import Status
from .api.enums import VSU_ENUM_VALUE_TO_INT
from .api.model import Vehicle
from .api.supervisor import State
from .api.util import to_int
from .charging import ChargingSession
from .const import DOMAIN
from .coordinator import AccountCoordinator, VehicleCoordinator
from .entity import MercedesEntity, async_add_vehicle_entities

PARALLEL_UPDATES = 0

# Units of Mercedes-Benz. The vehicle reports the ones that are set in the app
UNITS: Mapping[str, str] = {
    "%": PERCENTAGE,
    "BAR": UnitOfPressure.BAR,
    "CELSIUS": UnitOfTemperature.CELSIUS,
    "FAHRENHEIT": UnitOfTemperature.FAHRENHEIT,
    "KG_PER_100KM": "kg/100km",
    "KILOMETERS": UnitOfLength.KILOMETERS,
    "KM_PER_HOUR": UnitOfSpeed.KILOMETERS_PER_HOUR,
    "KM_PER_KWH": UnitOfEnergyDistance.KM_PER_KILO_WATT_HOUR,
    "KM_PER_LITER": f"{UnitOfLength.KILOMETERS}/{UnitOfVolume.LITERS}",
    "KPA": UnitOfPressure.KPA,
    "KW": UnitOfPower.KILO_WATT,
    "KWH_PER_100KM": UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM,
    "KWH_PER_100MI": f"{UnitOfEnergy.KILO_WATT_HOUR}/100{UnitOfLength.MILES}",
    "LITER_PER_100KM": f"{UnitOfVolume.LITERS}/100{UnitOfLength.KILOMETERS}",
    "MILES": UnitOfLength.MILES,
    "MPGE": "mpge",
    "MPG_UK": "mpg",
    "MPG_US": "mpg",
    "M_PER_HOUR": UnitOfSpeed.MILES_PER_HOUR,
    "M_PER_KWH": UnitOfEnergyDistance.MILES_PER_KILO_WATT_HOUR,
    "PERCENT": PERCENTAGE,
    "PSI": UnitOfPressure.PSI,
}

type Names = Mapping[int, str | None]


def _states(prefix: str) -> dict[int, str]:
    """Return the names in the message definition for the numbers of a state."""
    states = {
        number: name.removeprefix(prefix).lower()
        for name, number in VSU_ENUM_VALUE_TO_INT.items()
        if name.startswith(prefix)
    }
    return dict(sorted(states.items()))


# Names for the numbers of Mercedes-Benz. None stands for a number that means "unknown"
COUPLER: Names = {0: "plugged_both_sides", 1: "plugged_vehicle_side", 2: "not_plugged", 3: None, 4: "defect"}
COUPLER_LOCK: Names = {0: "locked", 1: "unlocked", 2: None}
FLAP: Names = {0: "open", 1: "closed", 2: "pressed", 3: None}
WINDOW = {
    0: "intermediate",
    1: "open",
    2: "closed",
    3: "ventilating",
    4: "intermediate_ventilating",
    5: "running",
}
AUXILIARY_HEATING = {
    0: "inactive",
    1: "normal_heating",
    2: "normal_ventilation",
    3: "manual_heating",
    4: "post_heating",
    5: "post_ventilation",
    6: "auto_heating",
}
BLIND = {0: "intermediate", 1: "open", 2: "closed"}
CHARGE_PROGRAM = {
    0: "standard",
    1: "instant",
    2: "home",
    3: "work",
    4: "ac_dc_standard",
    5: "ac_dc_range_assist",
    6: "v2x_chademo",
    7: "v2x_iso_dynamic",
    8: "v2x_iso_scheduled",
    9: "opportunity_charging",
    10: "ac_timer",
    11: "iso_scheduled",
    12: "ac_remote_schedule",
    13: "battery_calibration",
}
CHARGING_ERROR = {
    0: "no_error",
    1: "socket_unlock",
    2: "station_faulty_use_other",
    3: "station_malfunction",
    4: "type_not_available",
    5: "chademo_unlock",
    6: "vehicle_dc_faulty",
    7: "vehicle_ac_faulty",
    8: "authorization_failed",
    14: "no_information",
    15: "system_faulty",
    16: "dc_faulty",
    17: "ac_faulty",
    18: "replug_cable",
    19: "no_response_reconnect",
    20: "no_response_other_authentication",
    21: "no_response_station_faulty",
    22: "no_response_use_other",
    23: "usage_limit",
    24: "no_certificate",
    25: "unknown_error",
    26: "nacs_not_compatible",
    27: "play_protection",
}
CHARGING_STATUS: Names = {
    0: "charging",
    1: "charging_ends",
    2: "charge_break",
    3: "unplugged",
    4: "failure",
    5: "slow",
    6: "fast",
    7: "discharging",
    8: "not_charging",
    9: "slow_after_trip_target",
    10: "charging_after_trip_target",
    11: "fast_after_trip_target",
    12: "connected",
    13: "ac_charging",
    14: "dc_charging",
    15: "battery_calibration",
    16: None,
}
DEPARTURE_MODE = {0: "disabled", 1: "daily", 2: "weekly", 3: "timer", 4: "intelligent"}
IGNITION = {0: "locked", 1: "off", 2: "accessory", 4: "on", 5: "start"}
PROTECTION = {0: "not_active_selected", 1: "not_active", 2: "active", 3: "processing"}
LOCK: Names = {0: "unlocked", 1: "locked_internal", 2: "locked", 3: "partly_unlocked", 4: None}
ALARM_INACTIVE_REASON = _states("VEHICLE_THEFT_ALARM_INACTIVE_REASON_")
BATTERY_PRECONDITIONING_AVAILABILITY = _states("HV_BATTERY_PRECOND_AVAILABILITY_")
EXTERIOR_MONITORING = _states("EXM_")
INTERIOR_MONITORING = _states("INM_")
THEFT_WARNING_REASON = _states("LAST_THEFT_WARNING_REASON_")
STARTER_BATTERY = {0: "green", 1: "yellow", 2: "red", 3: "orange", 4: "green_yellow"}
SUNROOF = {
    0: "closed",
    1: "open",
    2: "open_lifting",
    3: "running",
    4: "anti_booming",
    5: "intermediate_sliding",
    6: "intermediate_lifting",
    7: "opening",
    8: "closing",
    9: "anti_booming_lifting",
    10: "intermediate",
    11: "opening_lifting",
    12: "closing_lifting",
}
SUNROOF_BLIND = {**BLIND, 3: "opening", 4: "closing"}
TIRE_WARNING = {0: "no_warning", 1: "soft_warning", 2: "low_pressure", 3: "deflation"}
VEHICLE_CONNECTION: Names = {0: None, 1: "connected", 2: "reconnected", 3: "disconnected", 4: "unplanned_disconnect"}
BATTERY_PRECONDITIONING = (
    "inactive",
    "heating_active",
    "heating_successful",
    "heating_not_sufficient",
    "heating_recommendation",
    "cooling_active",
    "cooling_successful",
    "cooling_not_sufficient",
    "cooling_recommendation",
)
BATTERY_PRECONDITIONING_REQUEST = (
    "ok",
    "unspecified_error",
    "conditioning_not_necessary",
    "time_not_sufficient",
    "battery_level_low",
)
COMMAND_STATES = (
    "initiation",
    "enqueued",
    "processing",
    "waiting",
    "finished",
    "failed",
    "acked_by_apptwin",
    "pin_valid",
    "wakeup_sent",
    "waiting_wakeup",
    "waiting_sync",
    "command_sent",
)


@dataclass(frozen=True, kw_only=True)
class MercedesSensorDescription(SensorEntityDescription):
    """Sensor and the attribute it shows."""

    attribute: str
    # Show the value of the app, which has the unit that is set there
    display: bool = False
    # Names for the numbers of the vehicle
    names: Names | None = None
    # A vehicle without a value has 0
    zero: bool = False
    convert: Callable[[Any], StateType | datetime] | None = None
    extra: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class CommandSensorDescription(SensorEntityDescription):
    """Sensor for the last command."""

    value: Callable[[Vehicle], str | None]


def _named(
    key: str, attribute: str, names: Names, *, extra: tuple[str, ...] = (), diagnostic: bool = False
) -> MercedesSensorDescription:
    """Return the description of a sensor with names for the numbers of the vehicle."""
    return MercedesSensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        device_class=SensorDeviceClass.ENUM,
        options=[name for name in names.values() if name is not None],
        names=names,
        extra=extra,
        entity_category=EntityCategory.DIAGNOSTIC if diagnostic else None,
    )


def _text(
    key: str,
    attribute: str,
    options: tuple[str, ...] | None = None,
    *,
    display: bool = False,
    extra: tuple[str, ...] = (),
    diagnostic: bool = False,
) -> MercedesSensorDescription:
    """Return the description of a sensor with a text."""
    return MercedesSensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        device_class=SensorDeviceClass.ENUM if options else None,
        options=list(options) if options else None,
        display=display,
        extra=extra,
        entity_category=EntityCategory.DIAGNOSTIC if diagnostic else None,
    )


def _distance(
    key: str, attribute: str, *, precision: int = 0, extra: tuple[str, ...] = (), diagnostic: bool = False
) -> MercedesSensorDescription:
    """Return the description of a sensor with a distance."""
    return MercedesSensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        display=True,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=precision,
        extra=extra,
        entity_category=EntityCategory.DIAGNOSTIC if diagnostic else None,
    )


def _percent(
    key: str,
    attribute: str,
    *,
    device_class: SensorDeviceClass | None = None,
    display: bool = False,
    extra: tuple[str, ...] = (),
    diagnostic: bool = False,
) -> MercedesSensorDescription:
    """Return the description of a sensor with a percentage."""
    return MercedesSensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        display=display,
        device_class=device_class,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        extra=extra,
        entity_category=EntityCategory.DIAGNOSTIC if diagnostic else None,
    )


def _consumption(
    key: str, attribute: str, unit: str, device_class: SensorDeviceClass | None = None, *, zero: bool = False
) -> MercedesSensorDescription:
    """Return the description of a sensor with a consumption."""
    return MercedesSensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        display=True,
        device_class=device_class,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=unit,
        suggested_display_precision=1,
        zero=zero,
    )


def _speed(key: str, attribute: str) -> MercedesSensorDescription:
    """Return the description of a sensor with a speed."""
    return MercedesSensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        display=True,
        device_class=SensorDeviceClass.SPEED,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        suggested_display_precision=0,
    )


def _tire(key: str, attribute: str) -> MercedesSensorDescription:
    """Return the description of a sensor with a tire pressure."""
    return MercedesSensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        display=True,
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPressure.BAR,
        suggested_display_precision=1,
    )


def _minutes(key: str, attribute: str) -> MercedesSensorDescription:
    """Return the description of a sensor with a duration in minutes."""
    return MercedesSensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
    )


def _time(
    key: str,
    attribute: str,
    convert: Callable[[Any], datetime | None] | None = None,
    *,
    extra: tuple[str, ...] = (),
) -> MercedesSensorDescription:
    """Return the description of a sensor with a time."""
    return MercedesSensorDescription(
        key=key,
        translation_key=key,
        attribute=attribute,
        device_class=SensorDeviceClass.TIMESTAMP,
        convert=convert or _aware,
        extra=extra,
    )


def _aware(value: Any) -> datetime | None:
    """Return a time, None for anything else."""
    return value if isinstance(value, datetime) and value.tzinfo is not None else None


def _from_epoch(value: Any) -> datetime | None:
    """Return the time of an event. The vehicle sends 0 if there was none."""
    seconds = to_int(value)
    return datetime.fromtimestamp(seconds, UTC) if seconds else None


def _positive(value: Any) -> float | None:
    """Return a number above 0."""
    number = _number(value)
    return number if number is not None and number > 0 else None


def _number(value: Any) -> float | None:
    """Return the number in a value, which can be a text. Anything else is unknown."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return None


SENSORS = (
    # Charging and battery
    _percent(
        "soc",
        "soc",
        device_class=SensorDeviceClass.BATTERY,
        extra=("maxSoc", "maxSocLowerLimit", "selectedChargeProgram"),
    ),
    _percent("max_soc", "max_soc", extra=("selectedChargeProgram",)),
    MercedesSensorDescription(
        key="chargingpowerkw",
        translation_key="chargingpowerkw",
        attribute="chargingPower",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=1,
        zero=True,
        convert=lambda value: round(number, 1) if (number := _number(value)) is not None else None,
    ),
    MercedesSensorDescription(
        key="chargingpowerecolimit",
        translation_key="chargingpowerecolimit",
        attribute="chargingPowerEcoLimit",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        # 0 means that there is no limit
        convert=_positive,
        extra=("chargingPowerRestriction",),
    ),
    _named("chargingstatus", "chargingstatus", CHARGING_STATUS),
    _named("chargingerrordetails", "chargingErrorDetails", CHARGING_ERROR, diagnostic=True),
    _named("selectedchargeprogram", "selectedChargeProgram", CHARGE_PROGRAM),
    _named("departuretimemode", "departureTimeMode", DEPARTURE_MODE, diagnostic=True),
    _named("chargecoupleracstatus", "chargeCouplerACStatus", COUPLER),
    _named("chargecouplerdcstatus", "chargeCouplerDCStatus", COUPLER),
    _named("chargecoupleraclockstatus", "chargeCouplerACLockStatus", COUPLER_LOCK),
    _named("chargecouplerdclockstatus", "chargeCouplerDCLockStatus", COUPLER_LOCK),
    _named("chargeflapdcstatus", "chargeFlapDCStatus", FLAP),
    _text("chargeflapstate", "chargeflap", ("open", "closed", "pressed")),
    _text("chargeinletcoupler", "chargeinletcoupler", ("plugged", "vehicle_plugged", "vehicle_not_plugged", "defect")),
    _text("chargeinletlock", "chargeinletlock", ("locked", "unlocked", "state_not_clear", "state_not_available")),
    _time("endofchargetime", "endofchargetime"),
    _time("nextdeparturetime", "nextDepartureTime", extra=("nextDepartureTimeWeekday",)),
    _text("departuretime", "departuretime", display=True, extra=("departureTimeWeekday",)),
    _text("hvbatteryprecondstate", "hvBatteryPrecondState", BATTERY_PRECONDITIONING),
    _named(
        "hvbatteryprecondavailability",
        "hvBatteryPrecondAvailability",
        BATTERY_PRECONDITIONING_AVAILABILITY,
        diagnostic=True,
    ),
    _text(
        "hvbatteryprecondrequeststate",
        "hvBatteryPrecondRequestState",
        BATTERY_PRECONDITIONING_REQUEST,
        diagnostic=True,
    ),
    _minutes("hvbatteryprecondduration", "hvBatteryPrecondDuration"),
    _percent("hvbatterystateofhealth", "hvBatteryStateOfHealth", diagnostic=True),
    _text("smartcharginglocation", "smartChargingLocation"),
    _text("smartchargingstation", "smartChargingStation"),
    _text("smartchargingstrategy", "smartChargingStrategy"),
    _text("smartchargingerror", "smartChargingError", extra=("smartChargingErrorList",)),
    _text(
        "activeweeklyprofile",
        "weeklyProfileActive",
        display=True,
        extra=("weeklyProfileLimits", "weeklyProfileTimeProfiles"),
        diagnostic=True,
    ),
    # Ranges and consumption
    _distance(
        "rangeelectrickm",
        "rangeelectric",
        extra=(
            "chargingactive",
            "chargingstatus",
            "distanceElectricalReset",
            "distanceElectricalStart",
            "distanceZEReset",
            "distanceZEStart",
            "ecoElectricBatteryTemperature",
            "electricRatioOverall",
            "electricRatioReset",
            "electricRatioStart",
            "endofChargeTimeWeekday",
            "endofchargetime",
            "maxrange",
            "precondActive",
            "precondDuration",
            "precondNow",
            "selectedChargeProgram",
        ),
    ),
    _distance("chargingpredictionmaxsocrange", "chargingPredictionMaxSocRange"),
    _distance("gainedrange", "gainedRangeSinceStartOfCharging"),
    _distance("rangeliquid", "rangeliquid"),
    _distance("rangeadblue", "rangeAdBlue"),
    _consumption(
        "electricconsumptionstart",
        "electricconsumptionstart",
        UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM,
        SensorDeviceClass.ENERGY_DISTANCE,
        zero=True,
    ),
    _consumption(
        "electricconsumptionreset",
        "electricconsumptionreset",
        UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM,
        SensorDeviceClass.ENERGY_DISTANCE,
    ),
    _consumption("liquidconsumptionstart", "liquidconsumptionstart", UNITS["LITER_PER_100KM"]),
    _consumption("liquidconsumptionreset", "liquidconsumptionreset", UNITS["LITER_PER_100KM"]),
    # Driving
    MercedesSensorDescription(
        key="odometer",
        translation_key="odometer",
        attribute="odo",
        display=True,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        extra=(
            "gasTankLevel",
            "gasTankRange",
            "gasconsumptionreset",
            "gasconsumptionstart",
            "liquidRangeSkipIndication",
            "outsideTemperature",
            "remoteStartTemperature",
            "serviceintervaldays",
            "serviceintervaldistance",
            "tankReserveLamp",
            "vehicleDataConnectionState",
        ),
    ),
    _speed("averagespeedstart", "averageSpeedStart"),
    _speed("averagespeedreset", "averageSpeedReset"),
    _distance("distancestart", "distanceStart", extra=("drivenTimeStart",)),
    _distance("distancereset", "distanceReset", extra=("drivenTimeReset",)),
    _distance("distancezestart", "distanceZEStart", extra=("drivenTimeZEStart",)),
    _distance("distancezereset", "distanceZEReset", extra=("drivenTimeZEReset",)),
    _minutes("driventimezestart", "drivenTimeZEStart"),
    _minutes("driventimezereset", "drivenTimeZEReset"),
    _percent("ecoscoretotal", "ecoscoretotal", display=True),
    _percent("ecoscoreaccel", "ecoscoreaccel", display=True),
    _percent("ecoscoreconst", "ecoscoreconst", display=True),
    _percent("ecoscorefreewhl", "ecoscorefreewhl", display=True),
    _distance("ecoscorebonusrange", "ecoscorebonusrange"),
    _named("ignitionstate", "ignitionstate", IGNITION),
    _named(
        "tcuconnectionstatelowchannel",
        "tcuConnectionStateLowChannel",
        VEHICLE_CONNECTION,
        extra=("vehicleDataConnectionState",),
        diagnostic=True,
    ),
    # Fuel
    _percent("tanklevelpercent", "tanklevelpercent"),
    _percent("gastanklevelpercent", "gasTankLevelPercent"),
    _percent("tankleveladblue", "tankLevelAdBlue"),
    _percent("oillevel", "oilLevel"),
    # Body
    _named(
        "lock",
        "doorlockstatusvehicle",
        LOCK,
        extra=(
            "decklidstatus",
            "doorLockStatusOverall",
            "doorStatusOverall",
            "doorlockstatusdecklid",
            "doorlockstatusfrontleft",
            "doorlockstatusfrontright",
            "doorlockstatusgas",
            "doorlockstatusrearleft",
            "doorlockstatusrearright",
            "doorlockstatusvehicle",
            "doorstatusfrontleft",
            "doorstatusfrontright",
            "doorstatusrearleft",
            "doorstatusrearright",
            "engineHoodStatus",
            "rooftopstatus",
            "sunroofstatus",
            "tankCapOpenLamp",
        ),
    ),
    _named("sunroofstatus", "sunroofstatus", SUNROOF),
    _named("sunroofstatusfrontblind", "sunroofStatusFrontBlind", SUNROOF_BLIND),
    _named("sunroofstatusrearblind", "sunroofStatusRearBlind", SUNROOF_BLIND),
    _named("windowstatusfrontleft", "windowstatusfrontleft", WINDOW),
    _named("windowstatusfrontright", "windowstatusfrontright", WINDOW),
    _named("windowstatusrearleft", "windowstatusrearleft", WINDOW),
    _named("windowstatusrearright", "windowstatusrearright", WINDOW),
    _named("windowstatusrearblind", "windowStatusRearBlind", BLIND),
    _named("windowstatusrearleftblind", "windowStatusRearLeftBlind", BLIND),
    _named("windowstatusrearrightblind", "windowStatusRearRightBlind", BLIND),
    # Protection
    _named("interiorprotectionsensorstatus", "interiorProtectionSensorStatus", PROTECTION),
    _named("towprotectionsensorstatus", "towProtectionSensorStatus", PROTECTION),
    _time("lasttheftwarning", "lastTheftWarning", _from_epoch),
    _named("lasttheftwarningreason", "lastTheftWarningReason", THEFT_WARNING_REASON),
    _named(
        "vehicletheftalarminactivereason",
        "vehicleTheftAlarmInactiveReason",
        ALARM_INACTIVE_REASON,
        diagnostic=True,
    ),
    _named("exteriormonitoringstatus", "exteriorMonitoringStatus", EXTERIOR_MONITORING),
    _time("exteriormonitoringlastevent", "exteriorMonitoringLastEvent", _from_epoch),
    _named("interiormonitoringstatus", "interiorMonitoringStatus", INTERIOR_MONITORING),
    _time("interiormonitoringlastevent", "interiorMonitoringLastEvent", _from_epoch),
    _time("lastparkevent", "lastParkEvent", _from_epoch, extra=("parkEventLevel", "parkEventType")),
    _text("geofencing_violation", "geofencing_event", extra=("geofencing_zone",)),
    # Climate
    MercedesSensorDescription(
        key="remotestarttemperature",
        translation_key="remotestarttemperature",
        attribute="remoteStartTemperature",
        display=True,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
    ),
    _named(
        "auxheatstatus",
        "auxheatstatus",
        AUXILIARY_HEATING,
        extra=(
            "auxheatActive",
            "auxheatruntime",
            "auxheattime1",
            "auxheattime2",
            "auxheattime3",
            "auxheattimeselection",
            "auxheatwarnings",
            "auxheatwarningsPush",
            "temperature_points_frontLeft",
            "temperature_points_frontRight",
        ),
    ),
    # Maintenance
    MercedesSensorDescription(
        key="serviceintervaldays",
        translation_key="serviceintervaldays",
        attribute="serviceintervaldays",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.DAYS,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    _distance("serviceintervaldistance", "serviceintervaldistance", diagnostic=True),
    _named("starterbatterystate", "starterBatteryState", STARTER_BATTERY),
    _tire("tirepressurefrontleft", "tirepressureFrontLeft"),
    _tire("tirepressurefrontright", "tirepressureFrontRight"),
    _tire("tirepressurerearleft", "tirepressureRearLeft"),
    _tire("tirepressurerearright", "tirepressureRearRight"),
    _named("tirewarningsrdk", "tirewarningsrdk", TIRE_WARNING),
    _percent("wiperhealthpercent", "wiperHealthPercent", extra=("wiperLifetimeExceeded",)),
)

COMMAND_SENSORS = (
    CommandSensorDescription(
        key="last_command_type",
        translation_key="last_command_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda vehicle: vehicle.last_command.kind if vehicle.last_command else None,
    ),
    CommandSensorDescription(
        key="last_command_state",
        translation_key="last_command_state",
        device_class=SensorDeviceClass.ENUM,
        options=list(COMMAND_STATES),
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda vehicle: vehicle.last_command.state if vehicle.last_command else None,
    ),
    CommandSensorDescription(
        key="last_command_error_code",
        translation_key="last_command_error_code",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda vehicle: vehicle.last_command.error_code if vehicle.last_command else None,
    ),
    CommandSensorDescription(
        key="last_command_error_message",
        translation_key="last_command_error_message",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda vehicle: vehicle.last_command.error_message if vehicle.last_command else None,
    ),
)

LAST_SESSION = SensorEntityDescription(
    key="charging_last_session",
    translation_key="charging_last_session",
    device_class=SensorDeviceClass.TIMESTAMP,
)
CHARGING_SENSORS = (
    LAST_SESSION,
    SensorEntityDescription(
        key="charging_energy_total",
        translation_key="charging_energy_total",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="charging_cost_total",
        translation_key="charging_cost_total",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
    ),
)


@dataclass(frozen=True, kw_only=True)
class AccountSensorDescription(SensorEntityDescription):
    """Sensor of the account."""

    value: Callable[[Account], StateType | datetime]


def _start_of_day() -> float:
    """Return the start of the local day."""
    return dt_util.start_of_local_day().timestamp()


def _moment(value: float | None) -> datetime | None:
    """Return a time of the records."""
    return datetime.fromtimestamp(value, UTC) if value is not None else None


def _handshakes_today(account: Account) -> int:
    """Return the number of handshakes since midnight."""
    start = _start_of_day()
    return sum(1 for record in account.records.connections if record["time"] >= start)


def _renewals_today(account: Account) -> int:
    """Return the number of own logins since midnight."""
    start = _start_of_day()
    return sum(1 for login in account.budget.state.logins if login >= start)


def _last_sign_in(account: Account) -> str | None:
    """Return the result of the last sign-in or token refresh."""
    records = [record for record in account.records.authentication if record["kind"] in ("password", "code", "refresh")]
    return records[-1]["result"] if records else None


ACCOUNT_SENSORS = (
    AccountSensorDescription(
        key="connection_state",
        translation_key="connection_state",
        device_class=SensorDeviceClass.ENUM,
        options=[str(state) for state in State],
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda account: str(account.supervisor.state),
    ),
    AccountSensorDescription(
        key="used_hours",
        translation_key="used_hours",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda account: account.budget.used,
    ),
    AccountSensorDescription(
        key="last_sign_in",
        translation_key="last_sign_in",
        device_class=SensorDeviceClass.ENUM,
        options=[
            "ok",
            "rate_limited",
            "temporary",
            "two_factor",
            "legal_terms",
            "invalid_username",
            "rejected",
            "cancelled",
            "error",
        ],
        entity_category=EntityCategory.DIAGNOSTIC,
        value=_last_sign_in,
    ),
    AccountSensorDescription(
        key="session_start",
        translation_key="session_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda account: _moment(account.budget.state.session.start),
    ),
    AccountSensorDescription(
        key="last_connection_duration",
        translation_key="last_connection_duration",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda account: account.supervisor.last_duration,
    ),
    AccountSensorDescription(
        key="last_close_reason",
        translation_key="last_close_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda account: account.supervisor.last_close,
    ),
    AccountSensorDescription(
        key="handshakes_today",
        translation_key="handshakes_today",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=_handshakes_today,
    ),
    AccountSensorDescription(
        key="renewals_today",
        translation_key="renewals_today",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=_renewals_today,
    ),
    AccountSensorDescription(
        key="last_block",
        translation_key="last_block",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda account: _moment(account.records.blocks[-1]["time"]) if account.records.blocks else None,
    ),
)


def _is_supported(coordinator: VehicleCoordinator, description: MercedesSensorDescription) -> bool:
    """Return whether the vehicle has the attribute."""
    attribute = coordinator.vehicle.get(description.attribute)
    return attribute is not None and attribute.status is not Status.NOT_AVAILABLE


async def async_setup_entry(
    hass: HomeAssistant, entry: MercedesConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensors."""
    account = entry.runtime_data
    async_add_entities(AccountSensor(account.coordinator, description) for description in ACCOUNT_SENSORS)
    async_add_vehicle_entities(entry, "sensor", async_add_entities, SENSORS, _is_supported, MercedesSensor)
    async_add_vehicle_entities(
        entry, "sensor", async_add_entities, COMMAND_SENSORS, lambda _coordinator, _description: True, CommandSensor
    )
    async_add_vehicle_entities(
        entry,
        "sensor",
        async_add_entities,
        CHARGING_SENSORS,
        lambda coordinator, _description: account.charging.has_sessions(coordinator.vin),
        ChargingSensor,
    )


class MercedesSensor(MercedesEntity, SensorEntity):
    """Sensor of a vehicle."""

    entity_description: MercedesSensorDescription
    _unit: str | None = None

    @property
    def native_value(self) -> StateType | datetime:
        """Return the state."""
        description = self.entity_description
        attribute = self.coordinator.vehicle.get(description.attribute)
        if attribute is None or not attribute.is_valid:
            return 0 if description.zero and attribute is not None else None
        value = attribute.display if description.display and attribute.display is not None else attribute.value
        if description.names is not None:
            number = to_int(value)
            if number is None:
                return None
            if number not in description.names:
                self.coordinator.async_note_value(description.attribute, number)
            return description.names.get(number)
        if description.options is not None:
            if value is not None and value not in description.options:
                self.coordinator.async_note_value(description.attribute, value)
                return None
            return str(value) if value is not None else None
        if description.convert is not None:
            return description.convert(value)
        if description.native_unit_of_measurement is not None:
            return _number(value)
        if description.display:
            # Without the text only a number remains that nobody understands
            value = attribute.display
        return str(value) if value not in (None, "") else None

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit the vehicle reports, else the last known or the usual one."""
        description = self.entity_description
        if description.display and description.native_unit_of_measurement is not None:
            attribute = self.coordinator.vehicle.get(description.attribute)
            if attribute is not None and attribute.unit and (unit := UNITS.get(attribute.unit)):
                self._unit = unit
        return self._unit or description.native_unit_of_measurement

    @property
    def device_class(self) -> SensorDeviceClass | None:
        """Return the class, unless Home Assistant does not know the unit of the vehicle for it."""
        device_class = self.entity_description.device_class
        units = DEVICE_CLASS_UNITS.get(device_class) if device_class is not None else None
        if units is not None and self.native_unit_of_measurement not in units:
            return None
        return device_class

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return related values."""
        return self._extra(self.entity_description.extra)


class CommandSensor(MercedesEntity, SensorEntity):
    """Sensor for the last command."""

    entity_description: CommandSensorDescription

    @property
    def native_value(self) -> str | None:
        """Return the state."""
        value = self.entity_description.value(self.coordinator.vehicle)
        options = self.entity_description.options
        return value if options is None or value in options else None


class ChargingSensor(MercedesEntity, SensorEntity):
    """Sensor for the charging sessions of a vehicle."""

    # The list can be longer than the database accepts, and nobody needs its history
    _unrecorded_attributes = frozenset({"sessions"})

    @property
    def native_value(self) -> StateType | datetime:
        """Return the end of the last session, or a total."""
        charging = self.coordinator.account.charging
        totals = charging.totals.get(self.coordinator.vin)
        key = self.entity_description.key
        if key == LAST_SESSION.key:
            if sessions := charging.sessions.get(self.coordinator.vin):
                return sessions[-1].stop
            return dt_util.parse_datetime(totals.last_end) if totals is not None and totals.last_end else None
        if totals is None:
            return None
        return totals.energy if key == "charging_energy_total" else totals.cost

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit. The currency is the one of the sessions."""
        if self.entity_description.device_class is not SensorDeviceClass.MONETARY:
            return self.entity_description.native_unit_of_measurement
        totals = self.coordinator.account.charging.totals.get(self.coordinator.vin)
        return totals.currency if totals is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the details of the last session and all listed ones."""
        charging = self.coordinator.account.charging
        sessions = charging.sessions.get(self.coordinator.vin, [])
        if self.entity_description.key == LAST_SESSION.key:
            details = _session_details(sessions[-1]) if sessions else {}
            return {**details, "sessions": [_session_details(session) for session in sessions]}
        totals = charging.totals.get(self.coordinator.vin)
        return {"last_session_end": totals.last_end} if totals is not None and totals.last_end else None


def _session_details(session: ChargingSession) -> dict[str, Any]:
    """Return a session as attributes."""
    details = {
        "start": session.start,
        "end": session.stop,
        "energy": session.energy,
        "energy_unit": UnitOfEnergy.KILO_WATT_HOUR,
        "cost": session.cost,
        "currency": session.currency,
        "type": session.kind,
        "location": session.location,
        "address": session.address,
        "city": session.city,
    }
    return {key: value for key, value in details.items() if value is not None}


class AccountSensor(CoordinatorEntity[AccountCoordinator], SensorEntity):
    """Sensor of the account. It is always available, because it shows also why something does not work."""

    _attr_has_entity_name = True
    entity_description: AccountSensorDescription

    def __init__(self, coordinator: AccountCoordinator, description: AccountSensorDescription) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.entity_description = description
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def available(self) -> bool:
        """Return that there is always a value."""
        return True

    @property
    def native_value(self) -> StateType | datetime:
        """Return the state."""
        return self.entity_description.value(self.coordinator.config_entry.runtime_data)
