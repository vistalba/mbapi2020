"""Charging sessions of an account.

The service lists the finished sessions of the account month by month, without the vehicle. With one
vehicle that is no question. With several, a second list names the vehicle of each session, matched by start
and end. A session without a match is left out instead of being guessed.

The totals start at 0 when a vehicle is seen for the first time. They remember what was added for each
session, so that a session listed late or completed later is counted once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
import logging
from typing import Any

from .api.errors import RequestError
from .api.rest import Rest
from .api.util import parse_time

LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(hours=1)
# An account without this service is asked less often
RETRY_INTERVAL = timedelta(hours=24)
FAILURES_BEFORE_RETRY = 3
HOME = "PRIVATE_HOME"
# Two months are listed, so an older session cannot change any more
REMEMBERED = timedelta(days=70)


@dataclass(frozen=True, slots=True)
class ChargingSession:
    """A finished charging session."""

    start: datetime
    stop: datetime
    energy: float
    cost: float | None = None
    currency: str | None = None
    kind: str | None = None
    location: str | None = None
    address: str | None = None
    city: str | None = None
    vin: str | None = None

    @property
    def key(self) -> str:
        """Return what identifies the session. The end comes first, because old ones are removed by it."""
        return f"{self.stop.isoformat()}|{self.start.isoformat()}"


def parse_sessions(payload: Any) -> list[ChargingSession]:
    """Return the sessions of a month, the oldest first.

    The amounts have single precision (3.490000009536743), so they are rounded. The address of a session at
    home is left out, because it would end up in the database.
    """
    days = payload.get("transactions") if isinstance(payload, dict) else None
    if not isinstance(days, dict):
        return []
    entries = [entry for day in days.values() if isinstance(day, list) for entry in day if isinstance(entry, dict)]
    sessions = []
    for entry in entries:
        start, stop = parse_time(entry.get("startDateTime")), parse_time(entry.get("stopDateTime"))
        energy, cost = entry.get("chargingAmountInKwh"), entry.get("grossPrice")
        if start is None or stop is None or not isinstance(energy, (int, float)):
            continue
        place = entry.get("location")
        location: Mapping[str, Any] = place if isinstance(place, dict) else {}
        at_home = entry.get("type") == HOME
        sessions.append(
            ChargingSession(
                start=start.astimezone(UTC),
                stop=stop.astimezone(UTC),
                energy=round(float(energy), 3),
                cost=round(float(cost), 2) if isinstance(cost, (int, float)) else None,
                currency=entry.get("currency"),
                kind=entry.get("type"),
                location=location.get("name"),
                address=None if at_home else location.get("address"),
                city=None if at_home else location.get("city"),
            )
        )
    return sorted(sessions, key=lambda session: session.stop)


def parse_vehicles(payload: Any) -> dict[tuple[datetime, datetime], str]:
    """Return the vehicle of each transaction, by start and end."""
    entries = payload.get("transactions") if isinstance(payload, dict) else None
    vehicles = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        start, stop, vin = parse_time(entry.get("startTime")), parse_time(entry.get("endTime")), entry.get("vin")
        if start is not None and stop is not None and isinstance(vin, str) and vin:
            vehicles[_minutes(start, stop)] = vin
    return vehicles


def _minutes(start: datetime, stop: datetime) -> tuple[datetime, datetime]:
    """Return a time span without seconds, because only one of the lists has them."""
    return start.astimezone(UTC).replace(second=0, microsecond=0), stop.astimezone(UTC).replace(second=0, microsecond=0)


@dataclass(slots=True)
class Totals:
    """Energy and cost of all sessions since the vehicle was added."""

    energy: float = 0.0
    cost: float = 0.0
    currency: str | None = None
    last_end: str | None = None
    # Amounts added for each session. None marks one that was there before the totals were
    counted: dict[str, dict[str, float | None]] = field(default_factory=dict)

    @classmethod
    def start(cls, sessions: list[ChargingSession]) -> Totals:
        """Return new totals. The sessions listed now are not counted."""
        totals = cls(counted={session.key: {"energy": None, "cost": None} for session in sessions})
        totals._note(sessions)
        return totals

    def add(self, sessions: list[ChargingSession]) -> None:
        """Count what is new in the sessions."""
        self._note(sessions)
        for session in sessions:
            counted = self.counted.setdefault(session.key, {"energy": 0.0, "cost": 0.0})
            cost = session.cost
            if cost is not None and session.currency != self.currency:
                LOGGER.debug("A charging session in another currency is not added to the total")
                cost = None
            self.energy = round(self.energy + self._count(counted, "energy", session.energy), 3)
            self.cost = round(self.cost + self._count(counted, "cost", cost), 2)
        newest = max((session.stop for session in sessions), default=None)
        if newest is not None:
            limit = (newest - REMEMBERED).isoformat()
            self.counted = {key: value for key, value in self.counted.items() if key.split("|", 1)[0] >= limit}

    @staticmethod
    def _count(counted: dict[str, float | None], name: str, amount: float | None) -> float:
        """Return what has to be added. An amount that was corrected downwards stays, a total never decreases."""
        before = counted.get(name)
        if before is None or amount is None or amount <= before:
            return 0.0
        counted[name] = amount
        return amount - before

    def _note(self, sessions: list[ChargingSession]) -> None:
        """Remember the currency and the end of the last session."""
        if self.currency is None:
            self.currency = next((session.currency for session in reversed(sessions) if session.currency), None)
        if sessions:
            self.last_end = max(filter(None, (self.last_end, sessions[-1].stop.isoformat())))


class ChargingSessions:
    """Read the sessions and keep the totals of each vehicle."""

    def __init__(self, rest: Rest, stored: Mapping[str, Any] | None = None) -> None:
        """Initialize with the stored totals."""
        self._rest = rest
        self.sessions: dict[str, list[ChargingSession]] = {}
        self.totals: dict[str, Totals] = {vin: Totals(**totals) for vin, totals in (stored or {}).items()}
        self._next: datetime | None = None
        self._failures = 0

    def as_dict(self) -> dict[str, Any]:
        """Return the totals for the storage."""
        return {vin: asdict(totals) for vin, totals in self.totals.items()}

    def remove(self, vin: str) -> None:
        """Forget a vehicle."""
        self.totals.pop(vin, None)
        self.sessions.pop(vin, None)

    async def async_update(self, now: datetime, vehicles: Mapping[str, str], *, only_one: bool) -> bool:
        """Read the sessions if it is time to, True if there is something new.

        vehicles contains the vehicle for each of its identifiers. only_one says that the account has no
        other vehicle.
        """
        if not vehicles or (self._next is not None and now < self._next):
            return False
        previous = now.replace(day=1) - timedelta(days=1)
        try:
            months = await asyncio.gather(
                self._rest.async_get_charging_sessions(previous.year, previous.month),
                self._rest.async_get_charging_sessions(now.year, now.month),
            )
        except RequestError as err:
            LOGGER.debug("The account has no list of charging sessions: %s", err)
            months = (None, None)
        # A month without sessions has no key for them, so the other key counts as well
        if not isinstance(months[1], dict) or not {"transactions", "registrationDate"} & months[1].keys():
            self._failures += 1
            self._next = now + (RETRY_INTERVAL if self._failures >= FAILURES_BEFORE_RETRY else UPDATE_INTERVAL)
            return False
        self._failures = 0
        self._next = now + UPDATE_INTERVAL

        sessions = await self._assign([s for month in months for s in parse_sessions(month)], vehicles, only_one)
        before = (self.sessions, {vin: (totals.energy, totals.cost) for vin, totals in self.totals.items()})
        self.sessions = {vin: [s for s in sessions if s.vin == vin] for vin in set(vehicles.values())}
        for vin, own in self.sessions.items():
            if vin in self.totals:
                self.totals[vin].add(own)
            else:
                self.totals[vin] = Totals.start(own)
        after = {vin: (totals.energy, totals.cost) for vin, totals in self.totals.items()}
        return before != (self.sessions, after)

    async def _assign(
        self, sessions: list[ChargingSession], vehicles: Mapping[str, str], only_one: bool
    ) -> list[ChargingSession]:
        """Return the sessions with their vehicle."""
        if not sessions:
            return []
        if only_one:
            vin = next(iter(vehicles.values()))
            return [replace(session, vin=vin) for session in sessions]
        try:
            known = parse_vehicles(await self._rest.async_get_transactions())
        except RequestError:
            known = {}
        assigned = [
            replace(session, vin=vehicles.get(known.get(_minutes(session.start, session.stop), "").upper()))
            for session in sessions
        ]
        if missing := sum(1 for session in assigned if session.vin is None):
            LOGGER.debug("%s charging sessions belong to no known vehicle", missing)
        return assigned

    def has_sessions(self, vin: str) -> bool:
        """Return whether there is something to show for a vehicle."""
        totals = self.totals.get(vin)
        return bool(self.sessions.get(vin)) or (totals is not None and totals.last_end is not None)
