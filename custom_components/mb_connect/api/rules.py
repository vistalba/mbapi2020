"""Rules that turn the attributes of a message into the values of a vehicle.

Most attributes are taken as they are. The others are nested, spread over several attributes, or need
earlier values. Each rule returns the values it can derive. A value it does not return stays unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any

from .attribute import Attribute, Source, Status
from .util import parse_time, to_int

LOGGER = logging.getLogger(__name__)

type Raw = Mapping[str, Any]
type Values = dict[str, Attribute]

KILOMETERS_TO_MILES = 0.621371
VALUE_KEYS = ("value", "int_value", "double_value", "bool_value")
UNIT_KEYS = (
    "distance_unit",
    "ratio_unit",
    "clock_hour_unit",
    "gas_consumption_unit",
    "pressure_unit",
    "electricity_consumption_unit",
    "combustion_consumption_unit",
    "speed_unit",
    "temperature_unit",
)
# Days after which a departure repeats, for the modes in which it does: daily and weekly
DEPARTURE_REPEAT = {1: 1, 2: 7}
WINDOWS = ("windowstatusfrontleft", "windowstatusfrontright", "windowstatusrearleft", "windowstatusrearright")
WINDOW_CLOSED = 2
SCHEDULE_TYPE_PREFIX = "WEEKLY_PROFILE_SCHEDULE_TYPE_"
DAY_LABELS = {
    "MONDAY": "Mo",
    "TUESDAY": "Tu",
    "WEDNESDAY": "We",
    "THURSDAY": "Th",
    "FRIDAY": "Fr",
    "SATURDAY": "Sa",
    "SUNDAY": "Su",
}
# Most severe first, the numbers of Mercedes-Benz are in another order
SEVERITIES = ("MAJOR_ERROR", "MINOR_ERROR", "WARNING")
FLAP_STATES = {
    "CHARGE_FLAPS_POSITION_STATE_OPEN": "open",
    "CHARGE_FLAPS_POSITION_STATE_CLOSED": "closed",
    "CHARGE_FLAPS_POSITION_STATE_FLAP_PRESSED": "pressed",
}
COUPLER_STATES = {
    "CHARGE_INLETS_COUPLER_STATE_PLUGGED": "plugged",
    "CHARGE_INLETS_COUPLER_STATE_VEHICLE_PLUGGED": "vehicle_plugged",
    "CHARGE_INLETS_COUPLER_STATE_VEHICLE_NOT_PLUGGED": "vehicle_not_plugged",
    "CHARGE_INLETS_COUPLER_STATE_DEFECT": "defect",
}
INLET_LOCK_STATES = {
    "CHARGE_INLETS_LOCK_STATE_UNLOCKED": "unlocked",
    "CHARGE_INLETS_LOCK_STATE_LOCKED": "locked",
    "CHARGE_INLETS_LOCK_STATE_LOCK_STATE_NOT_CLEAR": "state_not_clear",
    "CHARGE_INLETS_LOCK_STATE_NOT_AVAILABLE": "state_not_available",
}
TEMPERATURE_ZONES = {
    "FRONT_LEFT": "frontLeft",
    "FRONT_CENTER": "frontCenter",
    "FRONT_RIGHT": "frontRight",
    "REAR_LEFT": "rearLeft",
    "REAR_RIGHT": "rearRight",
}


@dataclass(frozen=True, slots=True)
class Context:
    """Everything a rule can use."""

    raw: Raw
    before: Mapping[str, Attribute]
    fresh: Values
    last_full: Raw
    full: bool
    source: Source
    now: datetime

    def attribute(self, key: str) -> Raw:
        """Return an attribute of the message, empty if it is missing or has an unknown form."""
        value = self.raw.get(key)
        return value if isinstance(value, Mapping) else {}

    def next_time(self, weekday: int, hour: int, minute: int) -> datetime:
        """Return the next day with this weekday, at a clock time in the time zone of the vehicle."""
        day = self.now + timedelta(days=(weekday % 7 - self.now.weekday()) % 7)
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=self.now.tzinfo)

    def weekday_of(self, hour: int, minute: int) -> int:
        """Return today, or tomorrow if the clock time is over."""
        today = datetime(self.now.year, self.now.month, self.now.day, hour, minute, tzinfo=self.now.tzinfo)
        return (self.now + timedelta(days=1)).weekday() if today < self.now else self.now.weekday()


def derive(
    raw: Raw,
    *,
    before: Mapping[str, Attribute],
    last_full: Raw | None,
    full: bool,
    source: Source,
    now: datetime,
) -> Values:
    """Return the values a message sets."""
    fresh: Values = {}
    context = Context(raw, before, fresh, last_full or {}, full, source, now)
    for key in raw:
        if key not in NESTED and (attribute := context.attribute(key)):
            fresh[key] = generic(attribute)
    for rule in RULES:
        try:
            values = rule(context)
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            # An unexpected form of one attribute must not stop the others
            LOGGER.debug("Rule %s failed: %s", rule.__name__, type(err).__name__)
            continue
        fresh.update(values)
    return fresh


def generic(attribute: Raw) -> Attribute:
    """Return the value of a simple attribute. A missing value is 0, messages leave it out."""
    status = Status.parse(attribute.get("status"))
    return Attribute(
        value=next((attribute[key] for key in VALUE_KEYS if key in attribute), 0),
        status=status,
        timestamp=_timestamp(attribute),
        display=attribute.get("display_value"),
        unit=next((attribute[key] for key in UNIT_KEYS if key in attribute), None),
    )


def _timestamp(attribute: Raw) -> int:
    """Return the time of an attribute in seconds."""
    return to_int(attribute.get("timestamp")) or 0


def _like(attribute: Raw, value: Any, display: Any = None, unit: str | None = None) -> Attribute:
    """Return a value with the status and time of an attribute."""
    return Attribute(value, Status.parse(attribute.get("status")), _timestamp(attribute), display, unit)


def _number(attribute: Raw) -> int | None:
    """Return the number of an attribute in either form."""
    return to_int(attribute.get("int_value", attribute.get("value")))


def _is_true(attribute: Raw) -> bool:
    """Return whether an attribute in either form is on."""
    value = next((attribute[key] for key in ("bool_value", "value", "int_value") if key in attribute), None)
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    if isinstance(value, bool):
        return value
    return (to_int(value) or 0) > 0


def _max_soc(context: Context) -> Values:
    """Return the target state of charge of the selected charge program."""
    programs = context.attribute("chargePrograms")
    if not programs:
        # Only the selection changed, the programs are in the last full message
        if not context.attribute("selectedChargeProgram"):
            return {}
        programs = context.last_full.get("chargePrograms") or {}
    parameters = (programs.get("charge_programs_value") or {}).get("charge_program_parameters") or []
    selected = context.fresh.get("selectedChargeProgram") or context.before.get("selectedChargeProgram")
    index = to_int(selected.value) if selected is not None else 0
    index = 0 if index is None else index
    if not 0 <= index < len(parameters) or (max_soc := parameters[index].get("max_soc")) is None:
        return {}
    return {"max_soc": Attribute(max_soc, Status.VALID, _timestamp(programs), max_soc, "PERCENT")}


def _charge_programs(context: Context) -> Values:
    """Return the charge programs."""
    attribute = context.attribute("chargePrograms")
    parameters = (attribute.get("charge_programs_value") or {}).get("charge_program_parameters")
    return {"chargePrograms": _like(attribute, parameters)} if parameters else {}


def _charge_flap(context: Context) -> Values:
    """Return the state of the first charge flap."""
    attribute = context.attribute("chargeFlaps")
    entries = (attribute.get("charge_flaps") or {}).get("entries") or []
    state = entries[0].get("position_state") if entries else None
    return {} if state is None else {"chargeflap": _like(attribute, FLAP_STATES.get(state))}


def _charge_inlet(context: Context) -> Values:
    """Return the states of the first charge inlet."""
    attribute = context.attribute("chargeInlets")
    entries = (attribute.get("charge_inlets") or {}).get("entries") or []
    if not entries:
        return {}
    values = {}
    if (state := entries[0].get("coupler_state")) is not None:
        values["chargeinletcoupler"] = _like(attribute, COUPLER_STATES.get(state))
    if (state := entries[0].get("lock_state")) is not None:
        values["chargeinletlock"] = _like(attribute, INLET_LOCK_STATES.get(state))
    return values


def _power_restriction(context: Context) -> Values:
    """Return the reasons for a limited charging power."""
    attribute = context.attribute("chargingPowerRestriction")
    reasons = (attribute.get("charging_power_restrictions") or {}).get("charging_power_restriction")
    if not reasons:
        return {}
    text = ", ".join(str(reason).replace("CHARGING_POWER_RESTRICTION_", "") for reason in reasons)
    return {"chargingPowerRestriction": _like(attribute, text)}


def _battery_preconditioning(context: Context) -> Values:
    """Return what the preconditioning of the high-voltage battery does.

    It is reported separately for charging and discharging. An inactive one is left out.
    """
    attribute = context.attribute("hvBatteryPrecondState")
    if not attribute:
        return {}
    value = attribute.get("value")
    if isinstance(value, Mapping):
        state = str(value.get("charging") or value.get("discharging") or "INACTIVE")
        value = state.removeprefix("DISCHARGING_").removeprefix("CHARGING_").lower()
    return {"hvBatteryPrecondState": _like(attribute, value)}


def _battery_preconditioning_request(context: Context) -> Values:
    """Return the answer to the last request to precondition the high-voltage battery.

    Messages leave out STATE_OK, so a request without a status was accepted.
    """
    attribute = context.attribute("hvBatteryPrecondRequestState")
    if not attribute:
        return {}
    value = attribute.get("value")
    if isinstance(value, Mapping):
        value = str(value.get("status") or "STATE_OK").removeprefix("STATE_").lower()
    return {"hvBatteryPrecondRequestState": _like(attribute, value)}


def _predicted_range(context: Context) -> Values:
    """Return the range the vehicle expects when it is charged up to the target.

    It is always in kilometers and a range of 0 is left out. The other distances have the unit of the
    app, so it is converted to that one.
    """
    attribute = context.attribute("chargingPredictionMaxSoc")
    prediction = attribute.get("charging_prediction_soc")
    if prediction is None:
        return {}
    value = to_int(prediction.get("predicted_electrical_energy_range", 0))
    if value is None:
        return {}
    unit = context.attribute("rangeelectric").get("distance_unit")
    if not unit and (known := context.before.get("rangeelectric")) is not None:
        unit = known.unit
    if unit == "MILES":
        value = round(value * KILOMETERS_TO_MILES)
    else:
        unit = "KILOMETERS"
    return {"chargingPredictionMaxSocRange": _like(attribute, value, str(value), unit)}


def _end_of_charge(context: Context) -> Values:
    """Return when charging ends, from the prediction or from a clock time with a weekday."""
    prediction = context.attribute("chargingPredictionMaxSoc")
    clock = context.attribute("endofchargetime")
    predicted = (prediction.get("charging_prediction_soc") or {}).get("predicted_end_time")
    end = predicted if isinstance(predicted, datetime) else parse_time(predicted)
    if end is not None:
        return {"endofchargetime": _like(prediction, end)}

    # A prediction without a time says that there is none. That it is missing says so only in a full
    # message. Older vehicles send an empty prediction next to the clock time, which then counts.
    # A vehicle with a combustion engine only never sends either of them.
    if (
        (prediction or context.full)
        and not predicted
        and not clock
        and not context.last_full.get("endofchargetime")
        and ("endofchargetime" in context.before or _can_be_charged(context))
    ):
        return {"endofchargetime": Attribute(None, Status.VALID, _timestamp(prediction))}
    if not clock:
        return {}
    minutes = to_int(clock.get("int_value"))
    if minutes is None:
        if Status.parse(clock.get("status")) is Status.VALID:
            return {}
        return {"endofchargetime": _like(clock, None)}
    hour, minute = divmod(minutes, 60)
    weekday = _end_of_charge_weekday(context)
    if weekday is None:
        weekday = context.weekday_of(hour, minute)
    return {"endofchargetime": _like(clock, context.next_time(weekday, hour, minute))}


def _can_be_charged(context: Context) -> bool:
    """Return whether the vehicle reports something that only one with a battery to charge has."""
    known = [context.fresh.get(key) or context.before.get(key) for key in ("soc", "chargingstatus")]
    return any(attribute is not None and attribute.status is not Status.NOT_AVAILABLE for attribute in known)


def _end_of_charge_weekday(context: Context) -> int | None:
    """Return the weekday from the message, else the last known one."""
    key = "endofChargeTimeWeekday"
    attribute = context.attribute(key)
    if attribute and Status.parse(attribute.get("status")) is Status.VALID:
        weekday = to_int(attribute.get("int_value"))
        if weekday is not None:
            return weekday
    known = context.before.get(key)
    if known is not None and known.is_valid and (weekday := to_int(known.value)) is not None:
        return weekday
    attribute = context.last_full.get(key) or {}
    return to_int(attribute.get("int_value")) if Status.parse(attribute.get("status")) is Status.VALID else None


def _next_departure(context: Context) -> Values:
    """Return the next departure from a clock time with a weekday."""
    attribute = context.attribute("nextDepartureTime")
    value = attribute.get("value")
    if not isinstance(value, Mapping):
        return {}
    hour, minute = int(value.get("hour", 0)), int(value.get("minute", 0))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        # -1 means that no departure is set
        return {"nextDepartureTime": Attribute(None, Status.INVALID, _timestamp(attribute))}
    weekday = _number(context.attribute("nextDepartureTimeWeekday"))
    if weekday is None:
        weekday = context.weekday_of(hour, minute)
    departure = context.next_time(weekday, hour, minute)
    if departure < context.now:
        mode = _number(context.attribute("departureTimeMode"))
        departure += timedelta(days=DEPARTURE_REPEAT.get(-1 if mode is None else mode, 0))
    return {"nextDepartureTime": _like(attribute, departure)}


def _charging_breaks(context: Context) -> Values:
    """Return the timers for breaks while charging."""
    attribute = context.attribute("chargingBreakClockTimer")
    entries = (attribute.get("chargingbreak_clocktimer_value") or {}).get("chargingbreak_clocktimer_entry")
    return {} if entries is None else {"chargingBreakClockTimer": _like(attribute, entries)}


def _weekly_profile(context: Context) -> Values:
    """Return the weekly departure profile."""
    attribute = context.attribute("weeklyProfile")
    profile = attribute.get("value")
    return profile_values(profile, _like(attribute, None)) if isinstance(profile, Mapping) else {}


def profile_values(profile: Raw, like: Attribute | None) -> Values:
    """Return the values of a weekly profile: the active entry, all entries and the limits of the vehicle."""
    status, timestamp = (like.status, like.timestamp) if like is not None else (Status.VALID, 0)
    entries = [_profile_entry(entry) for entry in profile.get("time_profiles") or [] if isinstance(entry, Mapping)]
    active = min(
        (entry for entry in entries if entry["active"]), key=lambda entry: entry["identifier"] or 0, default=None
    )
    limits = {
        "max_time_profiles": profile.get("max_number_of_time_profiles", 0),
        "max_time_profiles_user": profile.get("max_number_of_time_profiles_user", 0),
        "max_weekly_time_profile_slots": profile.get("max_number_of_weekly_time_profile_slots", 0),
        "current_time_profile_slots": profile.get("current_number_of_time_profile_slots", 0),
        "single_entries_activatable": bool(profile.get("single_time_profile_entries_activatable", False)),
    }
    label = _profile_label(active) if active else None
    return {
        "weeklyProfileRaw": Attribute(profile, status, timestamp),
        "weeklyProfileTimeProfiles": Attribute(entries, status, timestamp),
        "weeklyProfileLimits": Attribute(limits, status, timestamp),
        "weeklyProfileActive": Attribute(active["identifier"] if active else None, status, timestamp, label),
    }


def _profile_entry(entry: Raw) -> dict[str, Any]:
    """Return an entry of the weekly profile with all fields. Messages leave out the ones with a zero."""
    hour, minute = int(entry.get("hour") or 0), int(entry.get("minute") or 0)
    actions = {"charging": False, "precond": False, "battery_precond": False}
    for action in entry.get("action_list") or []:
        if isinstance(action, Mapping):
            actions = {key: value or bool(action.get(key)) for key, value in actions.items()}
    schedule_type = entry.get("schedule_type")
    if isinstance(schedule_type, str):
        schedule_type = schedule_type.removeprefix(SCHEDULE_TYPE_PREFIX)
    return {
        "identifier": entry.get("id"),
        "time": f"{hour:02d}:{minute:02d}",
        "hour": hour,
        "minute": minute,
        "days": list(entry.get("days") or []),
        "active": bool(entry.get("active", False)),
        "application_identifier": entry.get("application_identifier", 0),
        "actions": actions,
        "schedule_type": schedule_type,
        "is_learned_time": bool(entry.get("is_learned_time", False)),
    }


def _profile_label(entry: dict[str, Any]) -> str:
    """Return an entry of the weekly profile as text, such as "Mo-Fr 06:30"."""
    order = list(DAY_LABELS)
    runs: list[list[int]] = []
    for index in sorted({order.index(day) for day in entry["days"] if day in DAY_LABELS}):
        if runs and index == runs[-1][1] + 1:
            runs[-1][1] = index
        else:
            runs.append([index, index])
    labels = []
    for start, end in runs:
        first, last = DAY_LABELS[order[start]], DAY_LABELS[order[end]]
        if start == end:
            labels.append(first)
        else:
            labels.append(f"{first}-{last}" if end - start > 1 else f"{first}, {last}")
    # A day that is not known yet has to be visible
    labels.extend(str(day) for day in entry["days"] if day not in DAY_LABELS)
    return f"{', '.join(labels)} {entry['time']}".strip()


def _smart_charging(context: Context) -> Values:
    """Return where and how a provider controls the charging."""
    attribute = context.attribute("smartChargingInformation")
    if not attribute:
        return {}
    value = attribute.get("value")
    value = value if isinstance(value, Mapping) else {}
    return {
        "smartChargingLocation": _like(attribute, value.get("location_name")),
        "smartChargingStation": _like(attribute, value.get("charging_station_name")),
        "smartChargingStrategy": _like(attribute, value.get("charging_strategy")),
    }


def _smart_charging_error(context: Context) -> Values:
    """Return the most severe error of the smart charging and all of them."""
    attribute = context.attribute("smartChargingError")
    if not attribute:
        return {}
    value = attribute.get("value")
    errors = [
        {"code": entry.get("code") or "UNKNOWN_CODE", "severity": entry.get("severity") or "UNKNOWN_SEVERITY"}
        for entry in (value.get("errors") if isinstance(value, Mapping) else None) or []
    ]
    worst = min(
        errors,
        key=lambda error: SEVERITIES.index(error["severity"]) if error["severity"] in SEVERITIES else len(SEVERITIES),
        default=None,
    )
    return {
        "smartChargingError": _like(attribute, worst["code"] if worst else None),
        "smartChargingErrorList": _like(attribute, errors),
    }


def _preconditioning(context: Context) -> Values:
    """Return whether the vehicle is being preconditioned, for whatever reason."""
    parts = [context.attribute(key) for key in ("precondNow", "precondActive", "precondOperatingMode", "precondState")]
    now, active, mode, state = parts
    if not any(parts):
        return {"precondStatus": Attribute(None, Status.NOT_AVAILABLE)} if context.full else {}
    details = state.get("value")
    running = (
        _is_true(now)
        or _is_true(active)
        or (to_int(mode.get("int_value")) or 0) > 0
        or (isinstance(details, Mapping) and bool(details.get("activation_state")))
    )
    return {"precondStatus": Attribute(running, Status.VALID, max(_timestamp(part) for part in parts))}


def _temperatures(context: Context) -> Values:
    """Return the target temperature of each zone."""
    attribute = context.attribute("temperaturePoints")
    values: Values = {}
    for point in (attribute.get("temperature_points_value") or {}).get("temperature_points") or []:
        # The front left zone is the default and left out
        zone = str(point.get("zone") or "FRONT_LEFT").replace("_", "").lower()
        name = next((name for name in TEMPERATURE_ZONES.values() if name.lower() == zone), None)
        if name is None or f"temperature_points_{name}" in values:
            continue
        temperature = point.get("temperature")
        if isinstance(temperature, Mapping):
            value, display, unit = (
                temperature.get("value", 0),
                temperature.get("display_value"),
                temperature.get("unit"),
            )
        else:
            value = temperature if temperature is not None else 0
            display, unit = point.get("temperature_display_value"), attribute.get("temperature_unit")
        values[f"temperature_points_{name}"] = Attribute(value, Status.VALID, _timestamp(attribute), display, unit)
    return values


def _windows_overall(context: Context) -> Values:
    """Return whether all windows are closed. The answers of pull mode have only the single windows."""
    if context.source is not Source.PULL or "windowStatusOverall" in context.raw:
        return {}
    windows = [context.attribute(key) for key in WINDOWS if key in context.raw]
    states = [to_int(window.get("int_value", 0)) for window in windows]
    if not states:
        return {}
    closed = None in states or all(state == WINDOW_CLOSED for state in states)
    timestamp = max(_timestamp(window) for window in windows)
    return {"windowStatusOverall": Attribute(closed, Status.VALID, timestamp)}


# Attributes of messages that are read by a rule only
NESTED = frozenset(
    {
        "chargeFlaps",
        "chargeInlets",
        "chargePrograms",
        "chargingBreakClockTimer",
        "chargingPowerRestriction",
        "chargingPredictionMaxSoc",
        "endofchargetime",
        "hvBatteryPrecondRequestState",
        "hvBatteryPrecondState",
        "nextDepartureTime",
        "precondStatus",
        "smartChargingError",
        "smartChargingInformation",
        "temperaturePoints",
        "weeklyProfile",
    }
)
RULES: tuple[Callable[[Context], Values], ...] = (
    _max_soc,
    _charge_programs,
    _charge_flap,
    _charge_inlet,
    _power_restriction,
    _battery_preconditioning,
    _battery_preconditioning_request,
    _predicted_range,
    _end_of_charge,
    _next_departure,
    _charging_breaks,
    _weekly_profile,
    _smart_charging,
    _smart_charging_error,
    _preconditioning,
    _temperatures,
    _windows_overall,
)
