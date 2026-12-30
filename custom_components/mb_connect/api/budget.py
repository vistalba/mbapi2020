"""Budget of a session.

Mercedes-Benz refuses further connections of a session (HTTP 429) after it has opened connections in 18
different hours (UTC). A new login or 6 hours without a connection set the count back. It also refuses the
connections of an account in the 21st different hour of a day (UTC), whatever the session is. Then a login
does not help, only the next day does. This is known from observation only, so all numbers are constants here
and all events are recorded.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, tzinfo
from enum import StrEnum
import secrets
import time
from typing import Any

HOUR = 3600
DAY = 24 * HOUR

# Assumed limit of Mercedes-Benz, for information in the records
ASSUMED_LIMIT = 18
# A handshake in a further hour is only made below this count
HOURS_LIMIT = 16
# From this count on a new session is used at a good moment
HOURS_RENEW = 14
# Full hours without a connection that set the count back
RESET_HOURS = 6
# Hours of a day (UTC) with handshakes. Seen: 20 are possible, the 21st is refused
DAY_LIMIT = 20
# The last hour is kept for commands
DAY_HOURS = DAY_LIMIT - 1
# Hours of the daily time without a connection. 6 leave 18 hours, in time zones without full hours 19
QUIET_HOURS = 6
PAUSE_DURATION = 7 * HOUR + 5 * 60
PAUSE_PLAN_WINDOW = 2 * HOUR
HANDSHAKES_PER_HOUR = 20
LOGINS_PER_DAY = 4
LOGIN_RETRY_DELAY = HOUR
# Waiting times in a block
BLOCK_FIRST_WAIT = 30 * 60
BLOCK_WAIT = HOUR


class Action(StrEnum):
    """What to do instead of or before a handshake."""

    CONNECT = "connect"
    WAIT = "wait"
    RENEW = "renew"
    PAUSE = "pause"


@dataclass(frozen=True, slots=True)
class Decision:
    """Answer of the budget to the question whether a handshake may be made."""

    action: Action
    rule: str
    used: int
    until: float | None = None


@dataclass(slots=True)
class Session:
    """A session starts with a login."""

    label: str
    start: float
    trigger: str
    # Used hours that count now, as hours since 1970
    hours: list[int] = field(default_factory=list)
    # All used hours of the session, also after a pause
    all_hours: list[int] = field(default_factory=list)
    handshakes: int = 0
    connections: int = 0
    refreshes: int = 0
    highest: int = 0
    blocks: int = 0
    longest_gap: float = 0.0
    end: float | None = None
    end_reason: str | None = None


@dataclass(slots=True)
class Block:
    """Time in which Mercedes-Benz refuses connections."""

    start: float
    attempts: int = 1
    renewal_tried: bool = False
    next_attempt: float = 0.0


@dataclass(slots=True)
class BudgetState:
    """Everything that has to survive a restart."""

    session: Session
    # Last moment with a connection or a handshake
    last_contact: float | None = None
    last_handshake: float | None = None
    # Handshakes in the last hours, for the limit per hour
    per_hour: dict[int, int] = field(default_factory=dict)
    # Logins made by the integration itself
    logins: list[float] = field(default_factory=list)
    next_login: float = 0.0
    failed_renewals: int = 0
    # Whether a connection was open when the state was stored
    is_open: bool = False
    # Used hours of all sessions in the current day, as hours since 1970
    day_hours: list[int] = field(default_factory=list)
    pause_until: float | None = None
    pause_reason: str | None = None
    block: Block | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the state for the storage."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BudgetState:
        """Return the state from the storage."""
        values = dict(data)
        values["session"] = Session(**values["session"])
        # Up to version 0.2.1 only the hours of the session were stored
        values.setdefault("day_hours", list(values["session"].all_hours))
        values["block"] = Block(**values["block"]) if values.get("block") else None
        values["per_hour"] = {int(hour): count for hour, count in values.get("per_hour", {}).items()}
        return cls(**values)


class Budget:
    """Count the used hours and decide about handshakes, logins and pauses."""

    def __init__(
        self,
        state: BudgetState | None = None,
        *,
        wall: Callable[[], float] = time.time,
        steady: Callable[[], float] = time.monotonic,
        on_change: Callable[[], None] | None = None,
        on_session: Callable[[Session], None] | None = None,
        on_reset: Callable[[str, int], None] | None = None,
    ) -> None:
        """Initialize.

        wall is the clock of the system, steady one that never jumps. on_change is called when the state has
        to be stored at once, on_session with a session that has ended, on_reset with the reason and
        the old count.
        """
        self._wall = wall
        self._steady = steady
        self._on_change = on_change
        self._on_session = on_session
        self._on_reset = on_reset
        self.state = state or BudgetState(_new_session(wall(), "setup"))
        self._gap_base = 0.0
        self._gap_start = steady()
        if self.state.is_open:
            # The last run ended without closing the connection, nobody knows when
            self.state.is_open = False
            self.state.last_contact = wall()
        if self.state.last_contact is not None:
            self._gap_base = max(0.0, wall() - self.state.last_contact)

    # Information

    @property
    def used(self) -> int:
        """Return the number of used hours."""
        return len(self.state.session.hours)

    @property
    def used_today(self) -> int:
        """Return the number of used hours of all sessions in the current day (UTC)."""
        return len(self._hours_of_today())

    def _hours_of_today(self) -> list[int]:
        """Return the used hours of the current day (UTC)."""
        first = int(self._wall() // DAY) * 24
        return [hour for hour in self.state.day_hours if hour >= first]

    @property
    def gap(self) -> float:
        """Return the seconds without a connection. A jump of the system clock does not make it longer."""
        if self.state.last_contact is None:
            return 0.0
        steady = self._gap_base + self._steady() - self._gap_start
        return max(0.0, min(steady, self._wall() - self.state.last_contact))

    def logins_today(self) -> int:
        """Return the number of own logins in the last 24 hours."""
        now = self._wall()
        return sum(1 for login in self.state.logins if 0 <= now - login < DAY)

    def can_login(self) -> bool:
        """Return whether the integration may log in by itself now."""
        return self.logins_today() < LOGINS_PER_DAY and self._wall() >= self.state.next_login

    # Decisions

    def decide(
        self, *, has_password: bool, busy: bool, command: bool = False, quiet_until: float | None = None
    ) -> Decision:
        """Decide about a handshake.

        busy means that a vehicle is driving or a command is waiting for its result, command that one is
        waiting for the connection. quiet_until is the end of the daily quiet time, if it is running.
        """
        now = self._wall()
        state = self.state
        if state.pause_until is not None:
            if now < state.pause_until:
                if has_password and self.can_login():
                    return self._decision(Action.RENEW, "pause")
                return self._decision(Action.WAIT, "pause", state.pause_until)
            self._end_pause()
        self._reset_after_gap()

        block = state.block
        if block is not None and now < block.next_attempt:
            # A login does not help against the limit of a day
            if has_password and not block.renewal_tried and self.used_today <= DAY_LIMIT and self.can_login():
                return self._decision(Action.RENEW, "block")
            return self._decision(Action.WAIT, "block", block.next_attempt)

        hour = int(now // HOUR)
        if state.per_hour.get(hour, 0) >= HANDSHAKES_PER_HOUR:
            return self._decision(Action.WAIT, "handshakes_per_hour", (hour + 1) * HOUR + 1)
        if quiet_until is not None and not busy and not command:
            return self._decision(Action.WAIT, "quiet", quiet_until)
        today = self._hours_of_today()
        if hour not in today and len(today) >= (DAY_LIMIT if command else DAY_HOURS):
            return self._decision(Action.WAIT, "day", self._after_midnight())
        can_renew = has_password and self.can_login() and block is None
        if hour not in state.session.hours and self.used >= HOURS_LIMIT:
            if can_renew:
                return self._decision(Action.RENEW, "limit")
            return self._decision(Action.PAUSE, "limit")
        if self.used >= HOURS_RENEW and can_renew and not busy:
            return self._decision(Action.RENEW, "opportunity")
        if hour in state.session.hours:
            return self._decision(Action.CONNECT, "used_hour")
        return self._decision(Action.CONNECT, "below_limit")

    def _decision(self, action: Action, rule: str, until: float | None = None) -> Decision:
        """Return a decision with the current count."""
        return Decision(action, rule, self.used, until)

    # Events

    def handshake(self) -> bool:
        """Count a handshake that is about to be made, True if it uses a new hour.

        The state is stored before the handshake, so that a crash cannot lose it.
        """
        now = self._wall()
        hour = int(now // HOUR)
        session = self.state.session
        session.longest_gap = max(session.longest_gap, self.gap)
        new = hour not in session.hours
        if new:
            session.hours.append(hour)
            session.highest = max(session.highest, self.used)
        if hour not in session.all_hours:
            session.all_hours.append(hour)
        self._use_today(hour)
        session.handshakes += 1
        self.state.per_hour = {key: count for key, count in self.state.per_hour.items() if key >= hour - 1}
        self.state.per_hour[hour] = self.state.per_hour.get(hour, 0) + 1
        self.state.last_handshake = now
        self.touch()
        self._changed()
        return new

    def _use_today(self, hour: int) -> None:
        """Count an hour of the current day."""
        today = self._hours_of_today()
        self.state.day_hours = today if hour in today else [*today, hour]

    def _after_midnight(self) -> float:
        """Return a time shortly after the next midnight (UTC), when the count of the day starts again."""
        return (self._wall() // DAY + 1) * DAY + 60 + secrets.randbelow(180)

    def touch(self) -> None:
        """Note that there is a connection now."""
        now = self._wall()
        # Never go back, the clock may have been set back
        self.state.last_contact = max(now, self.state.last_contact or 0.0)
        self._gap_base = 0.0
        self._gap_start = self._steady()

    def connected(self) -> None:
        """Note a successful handshake. It ends a block."""
        self.state.session.connections += 1
        self.state.block = None
        self.state.is_open = True
        self.touch()
        self._changed()

    def disconnected(self) -> None:
        """Note the end of a connection."""
        self.state.is_open = False
        self.touch()
        self._changed()

    def refused(self, retry_after: int | None) -> Block:
        """Note a refused handshake (HTTP 429) and set the time of the next one."""
        now = self._wall()
        block = self.state.block
        if block is None:
            block = self.state.block = Block(start=now)
            self.state.session.blocks += 1
            wait = BLOCK_FIRST_WAIT
        else:
            block.attempts += 1
            wait = BLOCK_WAIT if block.attempts > 2 or not block.renewal_tried else BLOCK_FIRST_WAIT
        midnight = self._after_midnight()
        # An attempt in the first minute of a day could be too early
        crosses = (now + wait) // DAY > now // DAY
        # Attempts before midnight are useless if the limit of the day is the reason
        block.next_attempt = midnight if crosses or self.used_today > DAY_LIMIT else now + wait
        if retry_after:
            block.next_attempt = max(block.next_attempt, now + retry_after)
        self._changed()
        return block

    def renewal_started(self) -> None:
        """Count an own login, whatever comes out of it."""
        now = self._wall()
        self.state.logins = [login for login in self.state.logins if now - login < DAY] + [now]
        if self.state.block is not None:
            self.state.block.renewal_tried = True
        self._changed()

    def renewal_failed(self, retry_after: int | None = None) -> None:
        """Note a login that failed for a temporary reason."""
        self.state.failed_renewals += 1
        self.state.next_login = self._wall() + max(LOGIN_RETRY_DELAY, retry_after or 0)
        self._changed()

    def new_session(self, trigger: str) -> Session:
        """Start a new session after a login."""
        now = self._wall()
        old = self.state.session
        old.end = now
        old.end_reason = trigger
        if self._on_session is not None:
            self._on_session(old)
        self.state.session = _new_session(now, trigger)
        self.state.failed_renewals = 0
        self.state.next_login = 0.0
        self.state.pause_until = None
        self.state.pause_reason = None
        if self.state.block is not None:
            # The new session may try at once
            self.state.block.next_attempt = now
        if self._on_reset is not None:
            self._on_reset("login", len(old.hours))
        self._changed()
        return self.state.session

    def refreshed(self) -> None:
        """Count a refreshed token."""
        self.state.session.refreshes += 1

    def assume_used_hour(self) -> None:
        """Count the current hour as used, because the records were lost."""
        hour = int(self._wall() // HOUR)
        self.state.session.hours.append(hour)
        self.state.session.all_hours.append(hour)
        self._use_today(hour)
        self.touch()

    # Pause

    def start_pause(self, reason: str, planned: float | None = None) -> float:
        """Start a pause and return its end. A longer one that runs already stays.

        If the planned time for a pause is near, it includes that one. Otherwise the pause would move to
        another time of the day step by step.
        """
        now = self._wall()
        until = now + PAUSE_DURATION
        if planned is not None and planned - now <= PAUSE_PLAN_WINDOW:
            until = max(until, planned + PAUSE_DURATION)
        self.state.pause_until = max(until, self.state.pause_until or 0.0)
        self.state.pause_reason = reason
        self._changed()
        return self.state.pause_until

    def _end_pause(self) -> None:
        """Note the end of the pause."""
        self.state.pause_until = None
        self.state.pause_reason = None
        self._changed()

    def _reset_after_gap(self) -> None:
        """Start to count again if there was no connection for long enough."""
        contact = self.state.last_contact
        if not self.state.session.hours or contact is None:
            return
        full_hours = int(self._wall() // HOUR) - int(contact // HOUR) - 1
        if full_hours >= RESET_HOURS and self.gap >= RESET_HOURS * HOUR:
            used = self.used
            self.state.session.hours.clear()
            if self._on_reset is not None:
                self._on_reset("gap", used)
            self._changed()

    def _changed(self) -> None:
        """Report that the state has to be stored."""
        if self._on_change is not None:
            self._on_change()


def _new_session(now: float, trigger: str) -> Session:
    """Return a session with a random label."""
    return Session(label=f"S-{secrets.token_hex(3)}", start=now, trigger=trigger)


def next_pause_start(now: float, hour: int, zone: tzinfo) -> float:
    """Return the next time at which the clock shows the full hour."""
    local = datetime.fromtimestamp(now, zone)
    start = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if start.timestamp() <= now:
        day = local.date() + timedelta(days=1)
        start = datetime(day.year, day.month, day.day, hour, tzinfo=zone)
    return start.timestamp()


def quiet_end(now: float, hour: int, hours: int, zone: tzinfo) -> float | None:
    """Return the end of the daily quiet time that starts at the full hour, None if it is not running."""
    start = next_pause_start(now - hours * HOUR, hour, zone)
    return start + hours * HOUR if start <= now else None
