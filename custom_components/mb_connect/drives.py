"""Drives: notice one without a connection, and record how fast the single requests show one.

Without a connection the ignition is unknown. Only the position of the single requests shows a drive. Whether
Mercedes-Benz updates it during a drive is not known, so the first drives are measured. The records contain
only names of values and times, never positions or other values.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
import math
import time
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .api.attribute import Attribute, Source
from .api.errors import RateLimitedError, RequestError, TemporaryError
from .api.messages import read_status
from .api.model import Vehicle
from .api.records import Record

if TYPE_CHECKING:
    from .account import Account

LOGGER = logging.getLogger(__name__)

# The position of a parked vehicle is not stable
MOVED_METERS = 200
# A noticed movement counts as a drive for this time, until the connection tells more
MOVEMENT_PERIOD = 10 * 60
EARTH_RADIUS = 6371000

# Number of drives that are measured
MEASURED_DRIVES = 10
MEASURE_INTERVAL = 2 * 60
# The requests go on after the drive, because the values can come late
MEASURE_AFTER = 10 * 60
MEASURE_MAXIMUM = 90 * 60
# The ignition was switched on longer ago, such as before a start of Home Assistant
START_AGE = 2 * 60


@dataclass(frozen=True, slots=True)
class Place:
    """A position with the time at which the vehicle sent it."""

    latitude: float
    longitude: float
    timestamp: int

    def distance(self, other: Place) -> float:
        """Return the distance in meters."""
        lat1, lat2 = math.radians(self.latitude), math.radians(other.latitude)
        half_lat = math.sin((lat2 - lat1) / 2) ** 2
        half_lon = math.sin(math.radians(other.longitude - self.longitude) / 2) ** 2
        return 2 * EARTH_RADIUS * math.asin(math.sqrt(min(1.0, half_lat + math.cos(lat1) * math.cos(lat2) * half_lon)))


@dataclass(slots=True)
class Signals:
    """Compare the answers to the single requests with each other."""

    place: Place | None = None
    values: dict[str, Any] = field(default_factory=dict)
    # Time of the first change of each value
    changed: dict[str, float] = field(default_factory=dict)

    def update(self, attributes: Mapping[str, Attribute], now: float) -> bool:
        """Take over an answer, True if the vehicle has moved."""
        for key, attribute in attributes.items():
            if not attribute.is_valid or key.startswith("position"):
                continue
            if key in self.values and self.values[key] != attribute.value:
                self.changed.setdefault(key, now)
            self.values[key] = attribute.value
        place = _place(attributes)
        if place is None:
            return False
        if self.place is None:
            self.place = place
            return False
        # Answers can come from different sources, and an older one is not a movement
        if place.timestamp < self.place.timestamp or self.place.distance(place) < MOVED_METERS:
            return False
        self.place = place
        return True


class Drives:
    """Watch the vehicles of an account."""

    def __init__(self, account: Account) -> None:
        """Initialize."""
        self._account = account
        self._offline: dict[str, Signals] = {}
        self._moved: dict[str, float] = {}
        # Records of noticed movements that the connection still has to confirm
        self._noticed: dict[str, Record] = {}
        self._was_driving: dict[str, bool] = {}
        self._measuring: set[str] = set()

    @property
    def is_moving(self) -> bool:
        """Return whether a vehicle has moved a moment ago, as seen without a connection."""
        now = time.monotonic()
        return any(now - moved < MOVEMENT_PERIOD for moved in self._moved.values())

    def note_answer(self, vin: str, raw: Mapping[str, Any]) -> None:
        """Look for a movement in the answer to a single request."""
        supervisor = self._account.supervisor
        if supervisor.is_connected:
            return
        now = time.time()
        signals = self._offline.setdefault(vin, Signals())
        attributes = _read(vin, raw)
        if not signals.update(attributes, now):
            return
        self._moved[vin] = time.monotonic()
        LOGGER.debug("A vehicle has moved while there was no connection")
        record: Record = {
            "time": round(now),
            "kind": "noticed",
            "connection": str(supervisor.state),
            "position_age": _age(attributes.get("positionLat"), now),
            # How long before the movement other values have changed
            "earlier": {key: round(now - changed) for key, changed in sorted(signals.changed.items())},
        }
        signals.changed.clear()
        self._noticed[vin] = record
        self._account.records.note_drive(record)

    def note_message(self, vehicle: Vehicle, *, full: bool) -> None:
        """Take over what the connection says: it confirms a movement or starts a measurement."""
        vin, driving = vehicle.vin, vehicle.is_driving
        if full:
            # From now on the ignition is known
            self._offline.pop(vin, None)
            self._moved.pop(vin, None)
            if (record := self._noticed.pop(vin, None)) is not None:
                record |= {"confirmed": driving, "connected_after": round(time.time() - record["time"])}
                self._account.records.drive_changed()
        started = driving and not self._was_driving.get(vin, False)
        self._was_driving[vin] = driving
        if not started or vin in self._measuring:
            return
        ignition = vehicle.get("ignitionstate")
        age = _age(ignition, time.time())
        records = self._account.records
        if age is None or age > START_AGE or records.info.get("measured_drives", 0) >= MEASURED_DRIVES:
            return
        records.info["measured_drives"] = records.info.get("measured_drives", 0) + 1
        self._measuring.add(vin)
        self._account.async_run(self._async_measure(vehicle, age), "drive")

    async def _async_measure(self, vehicle: Vehicle, age: int) -> None:
        """Request the values during a drive, and record when they change."""
        vin = vehicle.vin
        records = self._account.records
        start = time.time() - age
        record: Record = {"time": round(start), "kind": "measured", "requests": 0, "failed": 0, "moved": []}
        records.note_drive(record)
        signals = Signals()
        ended: float | None = None
        try:
            while (now := time.time()) - start < MEASURE_MAXIMUM:
                if vehicle.is_driving:
                    ended = None
                elif ended is None:
                    ended = now
                    record["ended_after"] = round(now - start)
                if ended is not None and now - ended >= MEASURE_AFTER:
                    break
                await self._async_request(vin, signals, record, start)
                # Each of the first two requests brings another part of the values
                if record["requests"] != 1:
                    await asyncio.sleep(MEASURE_INTERVAL)
        finally:
            self._measuring.discard(vin)
            records.drive_changed()

    async def _async_request(self, vin: str, signals: Signals, record: Record, start: float) -> None:
        """Request the values once. A refused request or a lost session ends the measurement."""
        record["requests"] += 1
        try:
            message = await self._account.rest.async_get_status(vin)
        except RateLimitedError:
            raise
        except (RequestError, TemporaryError):
            record["failed"] += 1
            return
        now = time.time()
        attributes = _read(vin, read_status(message, vin).attributes)
        if record["requests"] <= 2:
            # A small age means that the value was already updated for this drive
            ages = record.setdefault("age_at_start", {})
            ages.update({key: _age(attribute, now) for key, attribute in attributes.items() if key not in ages})
        if signals.update(attributes, now):
            record["moved"].append(
                {"after": round(now - start), "position_age": _age(attributes.get("positionLat"), now)}
            )
        record["changed"] = {key: round(changed - start) for key, changed in sorted(signals.changed.items())}
        self._account.records.drive_changed()


def _read(vin: str, raw: Mapping[str, Any]) -> dict[str, Attribute]:
    """Return the values of an answer without changing those of the vehicle."""
    vehicle = Vehicle(vin)
    vehicle.apply(raw, full=False, source=Source.PULL, now=dt_util.now())
    return vehicle.attributes


def _place(attributes: Mapping[str, Attribute]) -> Place | None:
    """Return the position of an answer."""
    latitude, longitude = attributes.get("positionLat"), attributes.get("positionLong")
    if latitude is None or longitude is None or not (latitude.is_valid and longitude.is_valid):
        return None
    try:
        place = Place(float(latitude.value), float(longitude.value), min(latitude.timestamp, longitude.timestamp))
    except (TypeError, ValueError):
        return None
    # Without a reception some vehicles send zeros
    return place if place.latitude or place.longitude else None


def _age(attribute: Attribute | None, now: float) -> int | None:
    """Return how long ago the vehicle has sent a value."""
    return max(0, round(now - attribute.timestamp)) if attribute is not None and attribute.timestamp else None
