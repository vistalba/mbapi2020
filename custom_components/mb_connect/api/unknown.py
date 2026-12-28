"""Data of a message that the integration does not know yet, described so that it can be published.

Mercedes-Benz adds fields and values without notice. A new field arrives as a number without a name, a new value
as a number of a known field. The description hides what tells who or where somebody is. Content that is neither a
readable number nor a readable text is left out, because the user could not check it.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
import re
import struct
from typing import Any

from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import DecodeError, Message
from google.protobuf.unknown_fields import UnknownFieldSet

# Data nobody has to report. Fields by the name of their message: they arrive for every vehicle, so far without a value
IGNORED_FIELDS: Mapping[str, frozenset[int]] = {"proto.VehicleStatusUpdate": frozenset({278, 279, 280, 281})}
# Values by the name of their enum
IGNORED_VALUES: Mapping[str, frozenset[int]] = {}

# Parts of a message with the values of the vehicles, by the kind of the message
_VEHICLES = {"vepUpdates": "updates", "vehicle_status_updates": "vehicle_status_updates"}
# Texts in these parts are chosen by the user or tell where somebody is
_PRIVATE_PARTS = ("address", "charging_information", "geofenc", "location", "name", "position", "user")
_WIRE_TYPES = {0: "number", 1: "64 bit", 2: "text or structure", 3: "group", 5: "32 bit"}
_MAX_DEPTH = 5

LOCATION_HIDDEN = "(location hidden)"
TIME_HIDDEN = "(time hidden)"
IDENTIFIER_HIDDEN = "(identifier hidden)"
TEXT_HIDDEN = "(text hidden)"
NOT_READABLE = "(not readable, left out)"
# 2020 to 2040, in seconds
_TIMES = range(1577836800, 2208988800)
_WORDS = re.compile(r"[\w .,:;/+@()#%&'\"!?=*-]{3,}")
# Before the known identifiers, which can be a part of them
_LONG_TEXTS = (
    (re.compile(r"[^\s@]+@[^\s@]+"), "(e-mail hidden)"),
    (re.compile(r"(?=[\w-]*\d)[\w-]{20,}"), IDENTIFIER_HIDDEN),
)
_HIDDEN_TEXTS = (
    (re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b", re.IGNORECASE), "(VIN hidden)"),
    (re.compile(r"\d{4}-\d\d-\d\d(?:[T ][\d:.]+Z?)?"), TIME_HIDDEN),
    (re.compile(r"-?\d{1,3}[.,]\d{4,}"), LOCATION_HIDDEN),
    (re.compile(r"\d(?:[\s/-]?\d){5,}"), "(long number hidden)"),
)


@dataclass(frozen=True, slots=True)
class Finding:
    """A new field, a new value of a known field or a new kind of message."""

    # It is stored when the user ignores the finding. It contains only the content of a new value
    key: str
    name: str
    kind: str
    content: str
    is_value: bool = False

    def as_dict(self) -> dict[str, str]:
        """Return what the diagnostics show."""
        return {"name": self.name, "kind": self.kind, "content": self.content}


class Privacy:
    """Describe content without what is known to identify the user."""

    def __init__(self, identifiers: Iterable[str], coordinates: Iterable[float]) -> None:
        """Initialize with the VINs and plates, and with the coordinates of the vehicles."""
        # A vehicle without a position has 0
        self._coordinates = tuple(value for value in coordinates if value)
        texts = {text for identifier in identifiers for text in _variants(re.sub(r"[\s-]", "", identifier))}
        self._identifiers = [
            # A plate is written with and without separators
            re.compile(r"[\s-]*".join(map(re.escape, text)), re.IGNORECASE)
            for text in sorted(texts, key=len, reverse=True)
        ]

    def _is_location(self, value: float, tolerance: float) -> bool:
        """Return whether a number can be the position of a vehicle."""
        return any(abs(value - coordinate) < tolerance for coordinate in self._coordinates)

    def integer(self, value: int) -> str:
        """Describe an integer. Short ones are states or measurements, long ones can be identifiers."""
        if value >= 1 << 63:
            value -= 1 << 64
        if value in _TIMES or value // 1000 in _TIMES:
            return TIME_HIDDEN
        if abs(value) >= 1000 and any(self._is_location(value / scale, 0.01) for scale in (1e3, 1e4, 1e5)):
            return LOCATION_HIDDEN
        if any(pattern.search(str(value)) for pattern in self._identifiers):
            return IDENTIFIER_HIDDEN
        if abs(value) >= 1_000_000:
            return f"(number with {len(str(abs(value)))} digits hidden)"
        return str(value)

    def decimal(self, value: float, tolerance: float = 1e-9) -> str:
        """Describe a decimal number. One as precise as a coordinate is described only by its length.

        The tolerance is the accuracy of the number: 21.388 can arrive as 21.388000000000002.
        """
        if value != 0 and not 1e-6 < abs(value) < 1e6:
            return NOT_READABLE
        # First, because a coordinate can also have few decimals
        if abs(value) >= 1 and value != round(value) and self._is_location(value, 0.01):
            return LOCATION_HIDDEN
        # A third decimal would show any other place, such as a destination, to about 100 m
        if abs(value - round(value, 2)) <= tolerance:
            return str(round(value, 2))
        if self._is_location(value, 1):
            return LOCATION_HIDDEN
        length = next((n for n in range(3, 10) if abs(value - round(value, n)) <= tolerance), 10)
        return f"{'-' if value < 0 else ''}{int(abs(value))}.{'x' * length}"

    def text(self, value: str) -> str:
        """Describe a text."""
        for pattern, replacement in _LONG_TEXTS:
            value = pattern.sub(replacement, value)
        for pattern in self._identifiers:
            value = pattern.sub(IDENTIFIER_HIDDEN, value)
        for pattern, replacement in _HIDDEN_TEXTS:
            value = pattern.sub(replacement, value)
        return f'"{value}"'

    def content(self, field: Any, *, private: bool, depth: int = 0) -> str:
        """Describe the content of an unknown field."""
        if field.wire_type == 0:
            return self.integer(field.data)
        if field.wire_type == 1:
            return self.decimal(struct.unpack("<d", struct.pack("<Q", field.data))[0])
        if field.wire_type == 5:
            number = struct.unpack("<f", struct.pack("<I", field.data))[0]
            return self.decimal(number, abs(number) * 1e-7)
        if field.wire_type != 2:
            return NOT_READABLE
        if not field.data:
            return "(empty)"
        try:
            text = field.data.decode()
        except UnicodeDecodeError:
            text = ""
        if _WORDS.fullmatch(text):
            return TEXT_HIDDEN if private else self.text(text)
        try:
            fields: Any = UnknownFieldSet(Empty.FromString(field.data))
            nested = list(fields)
        except DecodeError:
            nested = []
        if not nested or depth >= _MAX_DEPTH:
            return NOT_READABLE
        parts = (f"{part.field_number}: {self.content(part, private=private, depth=depth + 1)}" for part in nested)
        return "{" + ", ".join(parts) + "}"


def _variants(identifier: str) -> Iterator[str]:
    """Return an identifier, and the number in it, which alone still tells the vehicle.

    This is the serial number of a VIN or the number of a plate. As a number it loses its leading zeros.
    """
    if len(identifier) >= 3:
        yield identifier
    if len(identifier) == 17:
        yield identifier[-6:]
    number = (identifier[-6:] if len(identifier) == 17 else re.sub(r"\D", "", identifier)).lstrip("0")
    if len(number) >= 4:
        yield number


def find_in_vehicle(status: Any, privacy: Privacy) -> list[Finding]:
    """Return the new data in the values of a vehicle."""
    return list(_find(status, "", privacy))


def find_in_message(message: Any, privacy: Privacy) -> tuple[list[Finding], dict[str, list[Finding]]]:
    """Return the new data of a message, and the one of each vehicle in it."""
    kind = message.WhichOneof("msg")
    if (vehicles := _VEHICLES.get(kind or "")) is None:
        return list(_find(message, "", privacy)), {}
    updates = getattr(getattr(message, kind), vehicles)
    return [], {vin: find_in_vehicle(updates[vin], privacy) for vin in updates}


def value_without_name(attribute: str, value: Any, privacy: Privacy) -> Finding:
    """Return a value a sensor has no name for."""
    number = value if isinstance(value, int) else None
    content = privacy.integer(number) if number is not None else privacy.text(str(value))
    return Finding(f"{attribute}={content}", attribute, "new value", content, is_value=True)


def without_duplicates(findings: Iterable[Finding]) -> list[Finding]:
    """Return the findings without the values that were found twice, in the message and by the sensor."""
    known = {(_plain_name(finding.name), finding.content) for finding in findings if finding.kind != "new value"}
    return [
        finding
        for finding in findings
        if finding.kind != "new value" or (_plain_name(finding.name), finding.content) not in known
    ]


def _plain_name(name: str) -> str:
    """Return the name of an attribute in the form that both kinds of messages have in common."""
    return name.partition(".")[0].replace("_", "").lower()


def _find(message: Message, path: str, privacy: Privacy) -> Iterator[Finding]:
    """Return the new data in a part of a message."""
    descriptor = message.DESCRIPTOR
    fields: Any = UnknownFieldSet(message)
    for field in fields:
        if field.field_number in IGNORED_FIELDS.get(descriptor.full_name, ()):
            continue
        kind = "new message" if descriptor.name == "PushMessage" else "new field"
        name = f"{path}, field {field.field_number}" if path else f"field {field.field_number}"
        private = any(part in path.lower() for part in _PRIVATE_PARTS)
        yield Finding(
            f"{descriptor.full_name}#{field.field_number}",
            name,
            f"{kind} ({_WIRE_TYPES.get(field.wire_type, field.wire_type)})",
            privacy.content(field, private=private),
        )
    for known, value in message.ListFields():
        here = f"{path}.{known.name}" if path else known.name
        # Many fields share an enum such as the status, one finding for it is enough
        enum = known.enum_type
        for item in _items(value):
            if enum is not None and item not in enum.values_by_number:
                if item not in IGNORED_VALUES.get(enum.full_name, ()):
                    name = f"new value of {enum.full_name.removeprefix('proto.')}"
                    yield Finding(f"{enum.full_name}={item}", here, name, str(item), is_value=True)
            elif isinstance(item, Message):
                yield from _find(item, here, privacy)


def _items(value: Any) -> Iterable[Any]:
    """Return the items of a field, which can be a single value, a list or a map."""
    if hasattr(value, "values") and not isinstance(value, Message):
        return list(value.values())
    return list(value) if hasattr(value, "append") else [value]
