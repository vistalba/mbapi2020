"""Commands for a vehicle.

A command is checked against the capabilities of the vehicle and turned into a message. A simple command
is a row in a table, the others have a function.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
import uuid

from .errors import CommandError
from .model import HORN_SIGNALS, Vehicle
from .proto import client_pb2, vehicle_commands_pb2
from .rules import SCHEDULE_TYPE_PREFIX, TEMPERATURE_ZONES, profile_values
from .util import to_int

# The generated modules have no types
pb: Any = vehicle_commands_pb2
wire: Any = client_pb2

# Head units for which the app always uses the type "now" for the preconditioning
ALWAYS_NOW_HEAD_UNITS = frozenset({"NTG7", "GEN20XI2", "GEN20XI3", "GEN20XMAXI2"})
# For the others the app sets a departure this many minutes ahead
DEPARTURE_LEAD = 15
# Marks the entry of a weekly profile that was changed
CHANGED_ENTRY = -1
# Limits of the app for each kind of picture
PICTURE_COMMANDS = frozenset({"exterior_monitoring_take_picture", "interior_monitoring_take_picture"})
PICTURE_INTERVAL = timedelta(minutes=5)
PICTURES_PER_PERIOD = 2
PICTURE_PERIOD = timedelta(hours=1)
CORNER_ZONES = ("FRONT_LEFT", "FRONT_RIGHT", "REAR_LEFT", "REAR_RIGHT")

_SIGNAL = pb.SigPosStart
# Horn repetitions, horn and light for each kind of signal, as in the app
SIGNALS = {
    _SIGNAL.LIGHT_ONLY: (0, _SIGNAL.HORN_OFF, _SIGNAL.DIPPED_HEAD_LIGHT),
    _SIGNAL.HORN_ONLY: (1, _SIGNAL.HORN_LOW_VOLUME, _SIGNAL.LIGHT_OFF),
    _SIGNAL.LIGHT_AND_HORN: (1, _SIGNAL.HORN_LOW_VOLUME, _SIGNAL.WARNING_LIGHT),
    _SIGNAL.PANIC_ALARM: (0, _SIGNAL.HORN_OFF, _SIGNAL.LIGHT_OFF),
}


@dataclass(frozen=True, slots=True)
class Command:
    """A command that can be sent."""

    name: str
    request: Any
    # Changes the state of the vehicle when the command was sent, if the vehicle does not report it soon
    on_sent: Callable[[], None] | None = None

    @property
    def request_id(self) -> str:
        """Return the identifier under which the progress is reported."""
        return str(self.request.request_id)

    def as_bytes(self) -> bytes:
        """Return the message."""
        return bytes(wire.ClientMessage(commandRequest=self.request).SerializeToString())


@dataclass(frozen=True, slots=True)
class Context:
    """Everything a function needs to build a command."""

    vehicle: Vehicle
    request: Any
    parameters: Mapping[str, Any]
    now: datetime
    check: bool

    def has(self, *features: str) -> bool:
        """Return whether the vehicle has one of the features. Without the check it has all."""
        return not self.check or self.vehicle.has_feature(*features)

    def require(self, *features: str) -> None:
        """Refuse a command the vehicle does not accept."""
        if self.has(*features):
            return
        reasons = list(dict.fromkeys(reason for name in features for reason in self.vehicle.command_reasons(name)))
        names = ", ".join(features)
        if reasons:
            raise CommandError(
                f"The vehicle does not accept {names}: {', '.join(reasons)}",
                "command_not_available_reasons",
                command=names,
                reasons=", ".join(reasons),
            )
        raise CommandError(f"The vehicle does not accept {names}", "command_not_available", command=names)


type Builder = Callable[[Context], Callable[[], None] | None]


@dataclass(frozen=True, slots=True)
class Spec:
    """How a command is built."""

    features: tuple[str, ...]
    field: str = ""
    pin: bool = False
    build: Builder | None = None


def build(
    name: str,
    vehicle: Vehicle,
    parameters: Mapping[str, Any] | None = None,
    *,
    pin: str | None = None,
    now: datetime,
    check: bool = True,
) -> Command:
    """Return a command. now has the time zone in which the vehicle shows its clock times."""
    spec = COMMANDS[name]
    parameters = {key: value for key, value in (parameters or {}).items() if value is not None}
    request = pb.CommandRequest(vin=vehicle.vin, request_id=str(uuid.uuid4()))
    context = Context(vehicle, request, parameters, now, check)
    if spec.features:
        context.require(*spec.features)
    if spec.pin:
        pin = (str(parameters.get("pin") or "").strip() or (pin or "").strip()) or None
        if pin is None:
            raise CommandError("The command needs the security PIN", "pin_required")
        getattr(request, spec.field).pin = pin
    elif spec.field:
        getattr(request, spec.field).SetInParent()
    on_sent = spec.build(context) if spec.build is not None else None
    return Command(name, request, on_sent)


def next_picture(earlier: Sequence[datetime]) -> datetime | None:
    """Return when the app would request the next picture, from the times of the earlier ones in their order."""
    if not earlier:
        return None
    moment = earlier[-1] + PICTURE_INTERVAL
    if len(earlier) >= PICTURES_PER_PERIOD:
        moment = max(moment, earlier[-PICTURES_PER_PERIOD] + PICTURE_PERIOD)
    return moment


# Windows, signal


def _move(field: str, names: tuple[str, ...]) -> Builder:
    """Return a function that moves the windows or blinds with a position, the others are left out."""

    def _build(context: Context) -> None:
        """Set the positions."""
        positions = {key: context.parameters[key] for key in names if key in context.parameters}
        if not positions:
            raise _nothing_to_do()
        target = getattr(context.request, field)
        for key, position in positions.items():
            # A position of 0 has to be sent as well, as an empty value
            getattr(target, key).SetInParent()
            getattr(target, key).value = int(position)

    return _build


def _signal(context: Context) -> None:
    """Start light or horn."""
    kind = int(context.parameters.get("sigpos_type", 0))
    if kind not in SIGNALS:
        raise CommandError("Unknown kind of signal", "unknown_signal")
    repeat, horn, light = SIGNALS[kind]
    target = context.request.sigpos_start
    target.horn_repeat = int(context.parameters.get("horn_repeat", repeat))
    target.horn_type = horn
    target.light_type = light
    target.sigpos_duration = int(context.parameters.get("sigpos_duration", 8))
    target.sigpos_type = kind


def _horn(context: Context) -> None:
    """Start the horn, in the way the vehicle supports."""
    parameter = context.vehicle.command_parameters("SIGPOS_START").get("SIGPOS_TYPE") or {}
    allowed = set(parameter.get("allowedEnums") or []) or {HORN_SIGNALS[0]}
    kind = next((name for name in HORN_SIGNALS if name in allowed), None)
    if kind is None:
        raise CommandError("The vehicle has no signal with the horn", "no_horn")
    _signal(
        Context(
            context.vehicle,
            context.request,
            {"sigpos_type": _SIGNAL.SigposType.Value(kind)},
            context.now,
            context.check,
        )
    )


# Preconditioning


def _start_preconditioning(kind: int) -> Builder:
    """Return a function that starts the preconditioning in a certain way."""

    def _build(context: Context) -> None:
        """Fill the message."""
        target = context.request.zev_preconditioning_start
        target.departure_time = 0
        target.type = kind

    return _build


def _preheat_start(context: Context) -> None:
    """Start the preconditioning now or immediately."""
    immediate = int(context.parameters.get("type", 0)) == 1
    kind = pb.ZEVPreconditioningType.immediate if immediate else pb.ZEVPreconditioningType.now
    _start_preconditioning(kind)(context)


def _preheat_start_departure(context: Context) -> None:
    """Start the preconditioning for a departure."""
    target = context.request.zev_preconditioning_start
    target.departure_time = int(context.parameters["time"])
    target.type = pb.ZEVPreconditioningType.departure


def _climate_on(context: Context) -> None:
    """Start the preconditioning in the way the app would.

    Vehicles with a current head unit, or that report a state for it, understand "now". The others get a
    departure in a quarter of an hour.
    """
    if _always_now(context) or _is_active(context.vehicle, "precondNow") is not None:
        _start_preconditioning(pb.ZEVPreconditioningType.now)(context)
        return
    target = context.request.zev_preconditioning_start
    target.departure_time = (context.now.hour * 60 + context.now.minute + DEPARTURE_LEAD) % 1440
    target.type = pb.ZEVPreconditioningType.departure


def _climate_off(context: Context) -> None:
    """Stop the preconditioning in the way the app would."""
    if _always_now(context):
        kind = pb.ZEVPreconditioningType.now
    elif _is_active(context.vehicle, "precondActive"):
        kind = pb.ZEVPreconditioningType.departure
    elif _is_active(context.vehicle, "precondNow"):
        kind = pb.ZEVPreconditioningType.now
    else:
        kind = pb.ZEVPreconditioningType.unknown_zev_preconditioning_command_type
    context.request.zev_preconditioning_stop.type = kind


def _always_now(context: Context) -> bool:
    """Return whether the vehicle always uses the type "now"."""
    return context.has("precondNow") or context.vehicle.info.get("headUnitType") in ALWAYS_NOW_HEAD_UNITS


def _is_active(vehicle: Vehicle, key: str) -> bool | None:
    """Return whether an attribute is on, None if the vehicle does not report it."""
    value = vehicle.value(key)
    if value is None:
        return None
    if isinstance(value, str) and value.lower() in ("true", "active"):
        return True
    return value is True or (to_int(value) or 0) > 0


def _preconditioning(context: Context) -> None:
    """Set how the preconditioning follows the departure."""
    mode = int(context.parameters.get("departure_time_mode", 0))
    target = context.request.zev_precondition_configure
    target.departure_time_mode = mode
    if mode > 0:
        target.departure_time = int(context.parameters.get("departure_time", 0))


def _seats(context: Context) -> None:
    """Choose the seats. A seat that is not named keeps its setting."""
    seats = {key: context.parameters[key] for key in WINDOW_POSITIONS if key in context.parameters}
    if not seats:
        raise _nothing_to_do()
    for seat, value in seats.items():
        getattr(context.request.zev_precondition_configure_seats, seat).value = bool(value)


def _temperatures(context: Context) -> None:
    """Set the temperature of the zones.

    The front zones are always sent, the rear ones only if one of them is named. A zone that is not named
    is sent with its current temperature. If that is not known, it is left out.
    """
    wanted = {
        zone: context.parameters[zone.lower()] for zone in TEMPERATURE_ZONES if zone.lower() in context.parameters
    }
    if not wanted:
        raise _nothing_to_do()
    parameter = context.vehicle.command_parameters("TEMPERATURE_CONFIGURE").get("TEMPERATURE_POINTS_ZONE") or {}
    names = parameter.get("allowedEnums") or CORNER_ZONES
    allowed = [zone for zone in TEMPERATURE_ZONES if zone in names]
    if not_allowed := sorted(set(wanted) - set(allowed)):
        raise CommandError(
            "The vehicle does not have this temperature zone",
            "temperature_zone",
            zones=", ".join(zone.lower() for zone in not_allowed),
            allowed=", ".join(zone.lower() for zone in allowed),
        )
    rear = any(zone.startswith("REAR") for zone in wanted)
    for zone in allowed:
        if zone.startswith("REAR") and not rear:
            continue
        value = wanted.get(zone)
        if value is None:
            value = context.vehicle.value(f"temperature_points_{TEMPERATURE_ZONES[zone]}")
        if value is None:
            continue
        point = context.request.temperature_configure.temperature_points.add()
        point.zone = pb.TemperatureConfigure.TemperaturePoint.Zone.Value(zone)
        point.temperature_in_celsius = float(value)


def _auxiliary_heating(context: Context) -> None:
    """Set the times of the auxiliary heating."""
    target = context.request.auxheat_configure
    target.SetInParent()
    for key in ("time_selection", "time_1", "time_2", "time_3"):
        setattr(target, key, int(context.parameters.get(key, 0)))


# Charging


def _max_soc(context: Context) -> None:
    """Set the target state of charge."""
    max_soc = float(context.parameters["max_soc"])
    if context.check:
        low, high, step = context.vehicle.max_soc_limits()
        steps = (max_soc - low) / step
        if not low <= max_soc <= high or abs(steps - round(steps)) > 1e-6:
            raise CommandError(
                "The vehicle does not accept this state of charge",
                "max_soc_range",
                low=f"{low:g}",
                high=f"{high:g}",
                step=f"{step:g}",
                value=f"{max_soc:g}",
            )
    if context.has("CHARGING_CONFIGURE"):
        context.request.charging_configure.max_soc.value = int(max_soc)
        return
    program = context.parameters.get("charge_program")
    if program is None:
        # Keep the program the vehicle uses
        program = to_int(context.vehicle.value("selectedChargeProgram")) or 0
    target = context.request.charge_program_configure
    target.charge_program = int(program)
    target.max_soc.value = int(max_soc)


def _charge_program(context: Context) -> None:
    """Select the charge program."""
    program = int(context.parameters["charge_program"])
    target = context.request.charge_program_configure
    target.charge_program = program
    max_soc = context.parameters.get("max_soc")
    if max_soc is None:
        programs = context.vehicle.value("chargePrograms") or []
        max_soc = programs[program].get("max_soc") if program < len(programs) else None
    if max_soc is not None:
        target.max_soc.value = int(max_soc)


def _charging_breaks(context: Context) -> None:
    """Set the timers for breaks while charging. A timer without a status is not changed."""
    entries = context.request.chargingbreak_clocktimer_configure.chargingbreak_clocktimer_configure_entry
    for number in range(1, 5):
        status = context.parameters.get(f"status_timer_{number}")
        start = context.parameters.get(f"starttime_timer_{number}")
        stop = context.parameters.get(f"stoptime_timer_{number}")
        if status not in ("active", "inactive") or start is None or stop is None:
            continue
        entry = entries.add()
        entry.timerId = number
        state = pb.ChargingBreakClockTimerEntryStatus
        entry.action = state.ACTIVE if status == "active" else state.INACTIVE
        entry.startTimeHour, entry.startTimeMinute = start.hour, start.minute
        entry.endTimeHour, entry.endTimeMinute = stop.hour, stop.minute
    if not entries:
        raise _nothing_to_do()


# Weekly profile


def _week_profile(context: Context) -> Callable[[], None]:
    """Add, change or delete an entry of the weekly departure profile.

    The message replaces the whole profile. All other entries are sent as the vehicle reported them, and
    the changed one is marked.
    """
    operation = context.parameters["operation"]
    identifier = to_int(context.parameters.get("identifier"))
    profile = context.vehicle.value("weeklyProfileRaw")
    if not isinstance(profile, Mapping):
        raise CommandError("The weekly profile is not known yet", "profile_unknown")
    entries = [entry for entry in profile.get("time_profiles") or [] if isinstance(entry, Mapping)]
    limits = context.vehicle.command_parameters("WEEK_PROFILE_CONFIGURE_V2")
    types = set((limits.get("SCHEDULE_TYPE") or {}).get("allowedEnums") or [])

    _check_profile_change(context, operation, identifier, profile, entries, limits, types)
    entry = next((entry for entry in entries if entry.get("id") == identifier), {}) if operation != "add" else {}
    changed = {} if operation == "delete" else _changed_entry(context, entry)

    target = context.request.week_profile_configure_v2.time_profiles
    result: list[Mapping[str, Any]] = []
    for entry in entries:
        if operation == "add" or entry.get("id") != identifier:
            _write_entry(target.add(), entry, types, changed=False)
            result.append(entry)
        elif operation == "delete":
            # An entry with nothing but its number is deleted
            removed = target.add()
            removed.identifier.value = int(entry["id"])
            removed.application_identifier = CHANGED_ENTRY
        else:
            _write_entry(target.add(), changed, types, changed=True)
            result.append(changed)
    if operation == "add":
        _write_entry(target.add(), changed, types, changed=True)
        result.append(changed)

    def _remember() -> None:
        """Keep the profile that was sent.

        The vehicle reports it much later. Without this the next change would undo this one.
        """
        context.vehicle.attributes.update(
            profile_values({**profile, "time_profiles": result}, context.vehicle.attributes.get("weeklyProfileRaw"))
        )

    return _remember


def _check_profile_change(
    context: Context,
    operation: str,
    identifier: int | None,
    profile: Mapping[str, Any],
    entries: list[Mapping[str, Any]],
    limits: Mapping[str, Any],
    types: set[str],
) -> None:
    """Refuse a change that the vehicle would not accept or that would destroy another entry."""
    if operation == "add":
        if identifier is not None:
            raise CommandError("A new entry gets its number from the vehicle", "profile_identifier_given")
        if context.parameters.get("time") is None:
            raise CommandError("A new entry needs a time", "profile_time_missing")
        # Some vehicles report -1 for a limit
        maximum = next(
            (
                value
                for key in ("max_number_of_time_profiles_user", "max_number_of_time_profiles")
                if (value := to_int(profile.get(key)) or 0) > 0
            ),
            0,
        )
        if maximum and len(entries) >= maximum:
            raise CommandError("The weekly profile is full", "profile_full", maximum=str(maximum))
    elif identifier is None:
        raise CommandError("The number of the entry is missing", "profile_identifier_missing")
    elif identifier not in {entry.get("id") for entry in entries}:
        numbers = sorted(entry["id"] for entry in entries if entry.get("id") is not None)
        raise CommandError(
            "There is no such entry",
            "profile_entry_unknown",
            identifier=str(identifier),
            known=", ".join(map(str, numbers)) or "-",
        )
    if operation == "delete":
        return
    for key in ("charging", "precond", "battery_precond"):
        if context.parameters.get(key) is not None and limits and f"ACTION_LIST_{key.upper()}" not in limits:
            raise CommandError("The vehicle does not support this in a profile", "profile_action", action=key)
    wanted = context.parameters.get("schedule_type")
    if wanted and types and wanted.upper() not in types:
        raise CommandError(
            "The vehicle does not support this kind of repetition",
            "profile_schedule_type",
            allowed=", ".join(sorted(name.lower() for name in types)),
        )


def _changed_entry(context: Context, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Return an entry with the changes. What is not named keeps its value."""
    changed = dict(entry)
    parameters = context.parameters
    moment: time | None = parameters.get("time")
    if moment is not None:
        changed |= {"hour": moment.hour, "minute": moment.minute}
    if "days" in parameters:
        changed["days"] = [day.upper() for day in parameters["days"]]
    if "active" in parameters:
        changed["active"] = parameters["active"]
    if parameters.get("schedule_type"):
        changed["schedule_type"] = parameters["schedule_type"].upper()
    wanted = {key: parameters[key] for key in ("charging", "precond", "battery_precond") if key in parameters}
    if wanted:
        actions = {"charging": False, "precond": False, "battery_precond": False}
        for action in changed.get("action_list") or []:
            actions = {key: value or bool(action.get(key)) for key, value in actions.items()}
        actions |= wanted
        changed["action_list"] = [actions] if any(actions.values()) else []
    return changed


def _write_entry(target: Any, entry: Mapping[str, Any], types: set[str], *, changed: bool) -> None:
    """Write an entry of the weekly profile into the message."""
    if entry.get("id") is not None:
        target.identifier.value = int(entry["id"])
    target.hour.value = int(entry.get("hour") or 0)
    target.minute.value = int(entry.get("minute") or 0)
    target.active.value = bool(entry.get("active"))
    days = entry.get("days") or []
    try:
        for day in days:
            target.days.append(pb.TimeProfileDay.Value(day))
    except ValueError as err:
        raise CommandError("The profile has an unknown weekday", "profile_weekday_unknown") from err
    for action in entry.get("action_list") or []:
        item = target.action_list.add()
        item.charging.value = bool(action.get("charging"))
        item.precond.value = bool(action.get("precond"))
        item.battery_precond.value = bool(action.get("battery_precond"))
    kind = entry.get("schedule_type")
    kind = kind.removeprefix(SCHEDULE_TYPE_PREFIX) if isinstance(kind, str) else None
    kind = kind or ("RECURRING" if days else "NON_RECURRING")
    if types and kind not in types:
        kind = "NO_SELECTION" if "NO_SELECTION" in types else min(types)
    target.schedule_type = pb.TimeProfile.ScheduleType.Value(kind)
    target.application_identifier = CHANGED_ENTRY if changed else int(entry.get("application_identifier") or 0)


def _nothing_to_do() -> CommandError:
    """Return the error for a command without any content."""
    return CommandError("The command contains no change", "nothing_to_do")


SUNROOF_BLINDS = ("sunroof_blind_front", "sunroof_blind_rear")
WINDOW_BLINDS = ("rear_blind", "rear_left_blind", "rear_right_blind")
WINDOW_POSITIONS = ("front_left", "front_right", "rear_left", "rear_right")

COMMANDS: dict[str, Spec] = {
    "auxheat_configure": Spec(("AUXHEAT_CONFIGURE", "auxHeat"), build=_auxiliary_heating),
    "auxheat_start": Spec(("AUXHEAT_START", "auxHeat"), "auxheat_start"),
    "auxheat_stop": Spec(("AUXHEAT_STOP", "auxHeat"), "auxheat_stop"),
    "battery_max_soc_configure": Spec(
        ("BATTERY_MAX_SOC_CONFIGURE", "CHARGING_CONFIGURE", "CHARGE_PROGRAM_CONFIGURE"), build=_max_soc
    ),
    "charge_coupler_stop": Spec(("CHARGE_COUPLER_STOP",), "charge_coupler_stop", pin=True),
    "charge_program_configure": Spec(("CHARGE_PROGRAM_CONFIGURE",), build=_charge_program),
    "charging_break_clocktimer_configure": Spec(("chargingClockTimer",), build=_charging_breaks),
    "climate_off": Spec(("ZEV_PRECONDITIONING_STOP",), build=_climate_off),
    "climate_on": Spec(("ZEV_PRECONDITIONING_START",), build=_climate_on),
    "doors_lock": Spec(("DOORS_LOCK",), "doors_lock"),
    "doors_unlock": Spec(("DOORS_UNLOCK",), "doors_unlock", pin=True),
    "engine_start": Spec(("ENGINE_START",), "engine_start", pin=True),
    "engine_stop": Spec(("ENGINE_STOP",), "engine_stop"),
    "exterior_monitoring_take_picture": Spec(("EXTERIOR_MONITORING_TAKE_PICTURE",), "exterior_monitoring_take_picture"),
    "horn": Spec(("SIGPOS_START",), build=_horn),
    "hv_battery_start_conditioning": Spec(("HVBATTERY_START_CONDITIONING",), "hv_battery_start_conditioning"),
    "hv_battery_stop_conditioning": Spec(("HVBATTERY_STOP_CONDITIONING",), "hv_battery_stop_conditioning"),
    "interior_monitoring_take_picture": Spec(("INTERIOR_MONITORING_TAKE_PICTURE",), "interior_monitoring_take_picture"),
    "preconditioning_configure": Spec(("ZEV_PRECONDITION_CONFIGURE",), build=_preconditioning),
    "preconditioning_configure_seats": Spec(("ZEV_PRECONDITION_CONFIGURE_SEATS",), build=_seats),
    "preheat_start": Spec(("ZEV_PRECONDITIONING_START",), build=_preheat_start),
    "preheat_start_departure_time": Spec(("ZEV_PRECONDITIONING_START",), build=_preheat_start_departure),
    "preheat_stop": Spec(("ZEV_PRECONDITIONING_STOP",), build=_climate_off),
    "preheat_stop_departure_time": Spec(("ZEV_PRECONDITION_CONFIGURE",), build=_preconditioning),
    "sigpos_start": Spec(("SIGPOS_START",), build=_signal),
    "sunroof_blinds_move": Spec(("SUNROOF_BLIND_MOVE",), build=_move("sunroof_blinds_move", SUNROOF_BLINDS)),
    "sunroof_close": Spec(("SUNROOF_CLOSE",), "sunroof_close"),
    "sunroof_open": Spec(("SUNROOF_OPEN",), "sunroof_open", pin=True),
    "sunroof_tilt": Spec(("SUNROOF_LIFT",), "sunroof_lift", pin=True),
    "temperature_configure": Spec(("TEMPERATURE_CONFIGURE",), build=_temperatures),
    "theft_alarm_stop": Spec(("THEFTALARM_STOP",), "theftalarm_stop"),
    "week_profile_configure": Spec(("WEEK_PROFILE_CONFIGURE_V2",), build=_week_profile),
    "window_blinds_move": Spec(("WINDOWS_BLIND_MOVE",), build=_move("window_blinds_move", WINDOW_BLINDS)),
    "windows_close": Spec(("WINDOWS_CLOSE",), "windows_close"),
    "windows_move": Spec(
        ("variableOpenableWindow",), "windows_move", pin=True, build=_move("windows_move", WINDOW_POSITIONS)
    ),
    "windows_open": Spec(("WINDOWS_OPEN",), "windows_open", pin=True),
    "windows_ventilate": Spec(("WINDOWS_VENTILATE",), "windows_ventilate", pin=True),
}
