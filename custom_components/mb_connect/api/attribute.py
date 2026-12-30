"""Value of a vehicle."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum, StrEnum
from typing import Any


class Status(IntEnum):
    """Status of an attribute, with the numbers of Mercedes-Benz."""

    VALID = 0
    NOT_RECEIVED = 1
    INVALID = 3
    NOT_AVAILABLE = 4

    @classmethod
    def parse(cls, value: Any) -> Status:
        """Return the status a message contains. A missing one means valid."""
        if value in (None, "", "VALID"):
            return cls.VALID
        try:
            return cls(int(value))
        except (TypeError, ValueError):
            return cls.INVALID


@dataclass(frozen=True, slots=True)
class Attribute:
    """Value of a vehicle."""

    value: Any
    status: Status = Status.VALID
    timestamp: int = 0
    display: Any = None
    unit: str | None = None

    @property
    def is_valid(self) -> bool:
        """Return whether the value can be used."""
        return self.status is Status.VALID

    def as_dict(self) -> dict[str, Any]:
        """Return the value for the storage, times are marked."""
        is_time = isinstance(self.value, datetime)
        return {
            "value": self.value.isoformat() if is_time else self.value,
            "is_time": is_time,
            "status": int(self.status),
            "timestamp": self.timestamp,
            "display": self.display,
            "unit": self.unit,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Attribute:
        """Return a stored value."""
        value = datetime.fromisoformat(data["value"]) if data["is_time"] else data["value"]
        return cls(value, Status(data["status"]), int(data["timestamp"]), data["display"], data["unit"])


class Source(StrEnum):
    """Where values come from."""

    PUSH = "push"
    PULL = "pull"
