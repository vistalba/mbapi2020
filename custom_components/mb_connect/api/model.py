"""State of a vehicle."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from .attribute import Attribute, Source, Status
from .rules import derive
from .unknown import Finding
from .util import to_int

# Mercedes-Benz sends only the code of the line
LINES = {"950": "AMG Line"}
# Signals that can be heard, the preferred one first
HORN_SIGNALS = ("PANIC_ALARM", "LIGHT_AND_HORN", "HORN_ONLY")


@dataclass(slots=True)
class LastCommand:
    """What Mercedes-Benz reported about the last command."""

    kind: str
    state: str
    error_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class Service:
    """A Mercedes me service of a vehicle. A message contains only the status."""

    title: str | None = None
    group: str | None = None
    status: str | None = None
    rights: tuple[str, ...] = ()
    license_expiry: str | None = None
    license_expires_soon: bool | None = None


@dataclass(slots=True)
class Vehicle:
    """A vehicle with its values and capabilities."""

    vin: str
    plate: str = ""
    model: str = ""
    is_owner: bool = False
    # How the vehicle is connected, BUILTIN for its own modem
    connectivity: str = ""
    fin: str = ""
    equipment: dict[str, str] = field(default_factory=dict)
    info: dict[str, Any] = field(default_factory=dict)
    features: dict[str, bool] = field(default_factory=dict)
    commands: list[dict[str, Any]] = field(default_factory=list)
    attributes: dict[str, Attribute] = field(default_factory=dict)
    # Mercedes me services by their number
    services: dict[int, Service] = field(default_factory=dict)
    last_command: LastCommand | None = None
    last_update: datetime | None = None
    last_source: Source | None = None
    full_updates: int = 0
    partial_updates: int = 0
    # Whether all values are known, from a full message or from the storage
    is_complete: bool = False
    # New data that the integration does not know
    unknown: dict[str, Finding] = field(default_factory=dict)
    # Attributes of the last full message, some rules need them
    last_full: dict[str, Any] | None = None

    @property
    def name(self) -> str:
        """Return the name of the vehicle."""
        return self.plate or self.model or "Mercedes-Benz"

    def set_equipment(self, sales: Mapping[str, Any]) -> None:
        """Take over the line, the paint and the upholstery, as far as they are known."""
        self.equipment = {}
        for key in ("line", "paint", "upholstery"):
            item = sales.get(key)
            if not isinstance(item, Mapping):
                continue
            code = str(item.get("code") or "").strip()
            description = str(item.get("description") or "").strip()
            if not description and key == "line":
                description = LINES.get(code, "")
            if description or code:
                self.equipment[key] = description or code

    def set_services(self, answer: Any) -> None:
        """Take over the services. Texts, images and links for the app are left out."""
        if not isinstance(answer, Mapping):
            return
        services = {}
        for group in _dicts(answer.get("groups")):
            for service in _dicts(group.get("services")):
                if (number := to_int(service.get("id"))) is None:
                    continue
                expiry = service.get("licenseInformation")
                expiry = expiry if isinstance(expiry, Mapping) else {}
                rights = service.get("rights")
                services[number] = Service(
                    title=service.get("name"),
                    group=group.get("group"),
                    status=service.get("activationStatus"),
                    rights=tuple(map(str, rights)) if isinstance(rights, list) else (),
                    license_expiry=expiry.get("expiryDate"),
                    license_expires_soon=expiry.get("expiresSoon"),
                )
        self.services = services

    def update_services(self, status: Mapping[int, str]) -> None:
        """Take over the new status of some services."""
        for number, name in status.items():
            self.services[number] = replace(self.services.get(number, Service()), status=name)

    def apply(self, raw: Mapping[str, Any], *, full: bool, source: Source, now: datetime) -> bool:
        """Take over the attributes of a message, True if a value changed.

        now has the time zone in which the vehicle shows its clock times.
        """
        self.last_update = now.astimezone(UTC)
        self.last_source = source
        if full:
            self.full_updates += 1
            self.is_complete = True
            self.last_full = dict(raw)
        else:
            self.partial_updates += 1
        if not raw:
            return False
        fresh = derive(raw, before=self.attributes, last_full=self.last_full, full=full, source=source, now=now)
        if full:
            for key, attribute in self.attributes.items():
                if key not in fresh and key not in KEPT_WITHOUT_VALUE and attribute.status is not Status.NOT_AVAILABLE:
                    fresh[key] = Attribute(None, Status.NOT_AVAILABLE)
        changed = {key: value for key, value in fresh.items() if self.attributes.get(key) != value}
        self.attributes.update(changed)
        return bool(changed)

    def values_as_dict(self) -> dict[str, Any]:
        """Return the values for the storage."""
        return {
            "attributes": {key: attribute.as_dict() for key, attribute in self.attributes.items()},
            "last_full": {key: value for key, value in (self.last_full or {}).items() if key in USED_OF_LAST_FULL},
        }

    def restore_values(self, data: Mapping[str, Any]) -> None:
        """Take over stored values. Raises an error if they are damaged, and changes nothing then."""
        attributes = {str(key): Attribute.from_dict(value) for key, value in data["attributes"].items()}
        last_full = dict(data["last_full"])
        self.attributes, self.last_full, self.is_complete = attributes, last_full, True

    def get(self, key: str) -> Attribute | None:
        """Return an attribute, None if the vehicle never sent it."""
        return self.attributes.get(key)

    def value(self, key: str) -> Any:
        """Return a valid value, else None."""
        attribute = self.attributes.get(key)
        return attribute.value if attribute is not None and attribute.is_valid else None

    def number(self, key: str) -> float | None:
        """Return a valid value as a number, else None."""
        value = self.value(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @property
    def is_online(self) -> bool:
        """Return whether the vehicle is connected, as far as it is known."""
        return str(self.value("vehicleDataConnectionState")) != "0"

    @property
    def is_driving(self) -> bool:
        """Return whether the ignition is on.

        A vehicle that loses its connection with the ignition on, such as in a garage, never reports that it
        was switched off.
        """
        return self.is_online and str(self.value("ignitionstate")) == "4"

    @property
    def is_charging(self) -> bool:
        """Return whether the vehicle is charging."""
        return str(self.value("chargingactive")).lower() in ("true", "1")

    def has_sent_since(self, moment: float) -> bool:
        """Return whether a value of the vehicle is newer. Without any time it counts as new."""
        newest = max((attribute.timestamp for attribute in self.attributes.values()), default=0)
        return not newest or newest >= moment

    # Capabilities

    def set_capabilities(self, features: Mapping[str, Any]) -> None:
        """Take over the features of the vehicle."""
        self.features = {key: value is True for key, value in features.items()} | self._command_features()

    def set_commands(self, commands: Iterable[dict[str, Any]]) -> None:
        """Take over the commands the vehicle accepts."""
        self.commands = [command for command in commands if isinstance(command, dict) and command.get("commandName")]
        self.features = {**self.features, **self._command_features()}

    def _command_features(self) -> dict[str, bool]:
        """Return the commands as features, some of them have additional ones."""
        features: dict[str, bool] = {}
        for command in self.commands:
            name = command["commandName"]
            available = bool(command.get("isAvailable"))
            parameters = {
                parameter.get("parameterName"): parameter
                for parameter in command.get("parameters") or []
                if isinstance(parameter, dict)
            }
            features[name] = available
            if name == "ZEV_PRECONDITION_CONFIGURE_SEATS" and command.get("capabilityInformation"):
                features[command["capabilityInformation"][0]] = available
            if name == "SIGPOS_START":
                allowed = set((parameters.get("SIGPOS_TYPE") or {}).get("allowedEnums") or [])
                features["SIGPOS_START_HORN"] = available and not allowed.isdisjoint(HORN_SIGNALS)
            if name == "CHARGE_PROGRAM_CONFIGURE":
                # Without a target state of charge the command is of no use
                features[name] = "MAX_SOC" in parameters
        return features

    def has_feature(self, *names: str) -> bool:
        """Return whether the vehicle has at least one of the features."""
        return any(self.features.get(name) is True for name in names)

    def command_reasons(self, name: str) -> list[str]:
        """Return why Mercedes-Benz does not accept a command."""
        for command in self.commands:
            if command["commandName"] == name and not command.get("isAvailable"):
                return [str(reason) for reason in command.get("reasons") or []]
        return []

    def command_parameters(self, name: str) -> dict[str, dict[str, Any]]:
        """Return the parameters of a command the vehicle accepts, by their name."""
        for command in self.commands:
            if command["commandName"] == name and command.get("isAvailable"):
                return {
                    parameter["parameterName"]: parameter
                    for parameter in command.get("parameters") or []
                    if parameter.get("parameterName")
                }
        return {}

    def max_soc_limits(self) -> tuple[float, float, float]:
        """Return the lowest and highest target state of charge, and the step.

        The limits of the command, narrowed by the ones the vehicle reports itself.
        """
        if self.has_feature("CHARGING_CONFIGURE"):
            parameters = self.command_parameters("CHARGING_CONFIGURE")
            parameter = parameters.get("MAX_SOC") or parameters.get("CHARGING_MAX_SOC") or {}
            floor, step = 0.0, 1.0
        else:
            name = "CHARGE_PROGRAM_CONFIGURE"
            if self.has_feature("BATTERY_MAX_SOC_CONFIGURE") and not self.has_feature(name):
                name = "BATTERY_MAX_SOC_CONFIGURE"
            parameter = self.command_parameters(name).get("MAX_SOC") or {}
            floor, step = 50.0, 10.0

        low = parameter.get("minValue")
        high = parameter.get("maxValue")
        lowest = max(float(low), floor) if low is not None else floor
        highest = float(high) if high is not None else 100.0
        own_step = float(parameter.get("steps") or 0)
        step = own_step if own_step > 0 else step

        lower = self.number("maxSocLowerLimit")
        upper = self.number("maxSocUpperLimit")
        narrow_low = max(lowest, lower) if lower is not None else lowest
        narrow_high = min(highest, upper) if upper is not None else highest
        if narrow_low <= narrow_high:
            return narrow_low, narrow_high, step
        return lowest, highest, step


def _dicts(value: Any) -> list[Mapping[str, Any]]:
    """Return the readable items of a list."""
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


# Attributes of the last full message that the rules use
USED_OF_LAST_FULL = frozenset({"chargePrograms", "endofchargetime", "endofChargeTimeWeekday"})

# A full message without these says nothing about them. They come from a rule that keeps the last value.
KEPT_WITHOUT_VALUE = frozenset(
    {
        "chargePrograms",
        "chargeflap",
        "chargeinletcoupler",
        "chargeinletlock",
        "chargingBreakClockTimer",
        "chargingPowerRestriction",
        "chargingPredictionMaxSocRange",
        "endofchargetime",
        "geofencing_event",
        "geofencing_zone",
        "hvBatteryPrecondRequestState",
        "hvBatteryPrecondState",
        "max_soc",
        "nextDepartureTime",
        "smartChargingError",
        "smartChargingErrorList",
        "smartChargingLocation",
        "smartChargingStation",
        "smartChargingStrategy",
        "temperature_points_frontCenter",
        "temperature_points_frontLeft",
        "temperature_points_frontRight",
        "temperature_points_rearLeft",
        "temperature_points_rearRight",
        "weeklyProfileActive",
        "weeklyProfileLimits",
        "weeklyProfileRaw",
        "weeklyProfileTimeProfiles",
    }
)
