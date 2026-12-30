"""Simulated time and a simulated push service of Mercedes-Benz."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
import selectors
from typing import Any
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from custom_components.mb_connect.api.auth import AuthRecord
from custom_components.mb_connect.api.budget import DAY, HOUR, Budget, BudgetState
from custom_components.mb_connect.api.errors import ApiError, AuthError, RateLimitedError, TemporaryError
from custom_components.mb_connect.api.messages import Inbound
from custom_components.mb_connect.api.records import Records
from custom_components.mb_connect.api.socket import Alive, Closed, HandshakeRefusedError
from custom_components.mb_connect.api.supervisor import Callbacks, Credentials, Supervisor

# 2026-10-05 08:20:00 UTC, a Monday
START = 1791188400.0


class _SimulatedSelector(selectors.DefaultSelector):
    """Let the time jump to the next event instead of waiting."""

    now = 0.0

    def select(self, timeout: float | None = None) -> list[Any]:
        """Return at once."""
        if timeout is None:
            raise RuntimeError("Everything waits forever")
        self.now += max(timeout, 0)
        return super().select(0)


def run(main: Coroutine[Any, Any, Any]) -> Any:
    """Run a coroutine with simulated time."""
    selector = _SimulatedSelector()
    loop = asyncio.SelectorEventLoop(selector)
    loop.time = lambda: selector.now  # type: ignore[method-assign]
    loop._clock_resolution = 1e-6  # noqa: SLF001
    try:
        return loop.run_until_complete(main)
    finally:
        loop.run_until_complete(_cancel_all())
        loop.close()


async def _cancel_all() -> None:
    """End what a failed test left."""
    tasks = asyncio.all_tasks() - {asyncio.current_task()}
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def steady() -> float:
    """Return the simulated clock that never jumps."""
    return asyncio.get_running_loop().time()


@dataclass
class Service:
    """The push service and its rule for HTTP 429."""

    limit: int = 18
    # session: hours of a session, device: hours of all sessions, day: hours in the last 24 hours
    rule: str = "session"
    # Different hours of a day (UTC) for all sessions
    day_limit: int = 20
    pause_resets: bool = True
    login_resets: bool = True
    # Seconds until the service closes a connection
    close_after: float = 900
    message_every: float = 0
    first_message: bool = True
    answers_pings: bool = True
    # Answers to the next handshakes instead of the normal one
    faults: list[ApiError] = field(default_factory=list)
    down_until: float = 0
    clock_jump: float = 0

    handshakes: list[float] = field(default_factory=list)
    refused: list[float] = field(default_factory=list)
    logins: list[float] = field(default_factory=list)
    login_faults: list[ApiError] = field(default_factory=list)
    used: dict[str, set[int]] = field(default_factory=dict)
    days: dict[int, set[int]] = field(default_factory=dict)
    contact: dict[str, float] = field(default_factory=dict)
    open: list[SimulatedConnection] = field(default_factory=list)
    most_open: int = 0

    def wall(self) -> float:
        """Return the simulated time of the day."""
        return START + steady() + self.clock_jump

    @property
    def true_time(self) -> float:
        """Return the time of the service."""
        return START + steady()

    async def async_open(self, token: str) -> SimulatedConnection:
        """Answer to a handshake."""
        await asyncio.sleep(0.3)
        now = self.true_time
        self.handshakes.append(now)
        if now < self.down_until:
            await asyncio.sleep(20)
            raise TemporaryError("down", step="handshake", codes=("TimeoutError",))
        if self.faults:
            raise self.faults.pop(0)
        key = token if self.rule == "session" and self.login_resets else "all"
        hours = self.used.setdefault(key, set())
        last = max([self.contact.get(key, 0), *(now for item in self.open if item.key == key)])
        if self.rule == "day":
            hours -= {hour for hour in hours if hour <= now // HOUR - 24}
        elif self.pause_resets and last and now - last >= 6 * HOUR:
            hours.clear()
        hour = int(now // HOUR)
        today = self.days.setdefault(hour // 24, set())
        if len(hours | {hour}) > self.limit - 1 or len(today | {hour}) > self.day_limit:
            self.refused.append(now)
            raise RateLimitedError("429", step="handshake", status=429)
        hours.add(hour)
        today.add(hour)
        self.contact[key] = now
        connection = SimulatedConnection(self, key, steady() + self.close_after)
        self.open.append(connection)
        self.most_open = max(self.most_open, len(self.open))
        return connection


class SimulatedConnection:
    """A connection to the simulated service."""

    def __init__(self, service: Service, key: str, end: float) -> None:
        """Initialize."""
        self.service = service
        self.key = key
        self.end = end
        self.sent: list[bytes] = []
        self.dead = False
        self._events: list[Any] = [b"first"] if service.first_message else []
        self._next_message = steady() + service.message_every if service.message_every else None

    async def receive(self, timeout: float) -> Any:
        """Return the next event."""
        if self._events and not self.dead:
            return self._events.pop(0)
        until = steady() + timeout
        times = [until]
        if not self.dead:
            times.append(self.end)
            if self._next_message is not None:
                times.append(self._next_message)
        await asyncio.sleep(max(0, min(times) - steady()))
        if self.dead:
            return None
        if steady() >= self.end:
            return Closed(1001, "Going away", "server")
        if self._next_message is not None and steady() >= self._next_message:
            self._next_message += self.service.message_every
            return b"message"
        return None

    async def ping(self) -> None:
        """Answer a ping."""
        if self.service.answers_pings:
            self._events.append(Alive(is_answer=True))

    async def send(self, data: bytes) -> None:
        """Take a message."""
        self.sent.append(data)

    async def close(self) -> None:
        """End the connection."""
        self.service.open.remove(self)
        self.service.contact[self.key] = self.service.true_time


class SimulatedAuth:
    """Sign-in to the simulated service."""

    def __init__(self, service: Service, records: Records, budget: Budget) -> None:
        """Initialize."""
        self.service = service
        self.records = records
        self.budget = budget
        self.token = Mock(age=10.0)
        self.number = 0
        self.token_fault: ApiError | None = None
        self.refreshes = 0

    async def async_get_access_token(self) -> str:
        """Return the token of the session."""
        if self.token_fault is not None:
            raise self.token_fault
        return f"session {self.number}"

    async def async_refresh(self, trigger: str, refused: str | None = None) -> None:
        """Refresh the token."""
        self.refreshes += 1
        if self.token_fault is not None:
            raise self.token_fault

    async def async_login(self, username: str, password: str, trigger: str) -> None:
        """Start a new session."""
        await asyncio.sleep(3)
        now = self.service.true_time
        self.service.logins.append(now)
        record = AuthRecord(kind="password", trigger=trigger, step="token")
        if self.service.login_faults:
            err = self.service.login_faults.pop(0)
            record.result = "rejected" if isinstance(err, AuthError) else "temporary"
            record.status = err.status
            record.step = err.step or "token"
            record.codes = err.codes
            self.records.note_authentication(record, self.budget)
            raise err
        self.records.note_authentication(record, self.budget)
        self.token_fault = None
        self.number += 1


class Account:
    """An account with the connection control and the simulated service."""

    def __init__(
        self,
        service: Service,
        *,
        password: bool = True,
        state: BudgetState | None = None,
        records: Records | None = None,
        pause_hour: int = 0,
        zone: str = "Europe/Zurich",
        quiet_hours: int = 6,
    ) -> None:
        """Initialize."""
        self.service = service
        self.records = records or Records(wall=service.wall)
        self.stored: list[dict[str, Any]] = []
        self.budget = Budget(
            state,
            wall=service.wall,
            steady=steady,
            on_session=self.records.note_session,
            on_reset=self.records.note_reset,
        )
        self.auth = SimulatedAuth(service, self.records, self.budget)
        self.vehicles = "parked"
        self.is_complete = True
        self.commands_wait = False
        self.states: list[tuple[float, str]] = []
        self.messages: list[float] = []
        self.pull = AsyncMock(side_effect=self._pulled)
        self.pulls: list[float] = []
        self.pull_faults: list[Exception] = []
        self.sign_in: list[ApiError] = []
        self.supervisor = Supervisor(
            auth=self.auth,  # type: ignore[arg-type]
            opener=service,  # type: ignore[arg-type]
            app_version=Mock(version="1.0", clock_offset=0.0),
            budget=self.budget,
            records=self.records,
            callbacks=Callbacks(
                message=self._message,
                pull=self.pull,
                vehicles=lambda: self.vehicles,
                is_complete=lambda: self.is_complete,
                busy=lambda: self.commands_wait,
                state=lambda: self.states.append((service.true_time, str(self.supervisor.state))),
                sign_in_required=self.sign_in.append,
            ),
            refresh_app_version=AsyncMock(),
            store=self._store,
            credentials=Credentials("user", "secret") if password else None,
            zone=ZoneInfo(zone),
            pause_hour=pause_hour,
            quiet_hours=quiet_hours,
            wall=service.wall,
            steady=steady,
        )

    async def _store(self) -> None:
        """Remember what would survive a crash."""
        self.stored.append(self.budget.state.as_dict())

    def _message(self, data: bytes) -> Inbound:
        """Take a message."""
        if data == b"unreadable":
            raise TemporaryError("unreadable")
        self.messages.append(self.service.true_time)
        return Inbound("test", b"answer")

    async def _pulled(self) -> None:
        """Answer a request for the values."""
        if self.pull_faults:
            raise self.pull_faults.pop(0)
        self.pulls.append(self.service.true_time)


def simulate(test: Callable[[], Coroutine[Any, Any, Any]]) -> Callable[[], None]:
    """Run a test with simulated time."""

    def _run() -> None:
        run(test())

    _run.__name__ = test.__name__
    _run.__doc__ = test.__doc__
    return _run


__all__ = ["DAY", "HOUR", "START", "Account", "HandshakeRefusedError", "Service", "run", "simulate", "steady"]
