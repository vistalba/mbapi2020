"""Control of the connection.

This is the only place that opens and closes the websocket and that makes automatic logins. It asks the
budget before every handshake and switches to pull mode while there is no connection.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from enum import StrEnum
import logging
import random
import time
from typing import Any, NoReturn, Protocol

from .app_version import AppVersion
from .auth import Auth
from .budget import QUIET_HOURS, Action, Budget, Decision, next_pause_start, quiet_end
from .errors import ApiError, AuthError, CommandError, NotConnectedError, RateLimitedError, RequestError, TemporaryError
from .messages import Inbound
from .records import Record, Records
from .socket import Alive, Closed, Connection, HandshakeRefusedError

LOGGER = logging.getLogger(__name__)

PING_INTERVAL = 25
PING_TIMEOUT = 25
# A connection that lasted at least this long was good
STABLE_AFTER = 60
QUICK_DELAY = (1.0, 4.0)
FIRST_DELAY = 10
MAX_DELAY = 15 * 60
# A handshake at the end of an hour could be counted in the next one
HOUR_MARGIN = 3
PULL_AFTER = 2 * 60
PULL_INTERVAL = 5 * 60
MAX_PULL_INTERVAL = 60 * 60
CONNECT_TIMEOUT = 15
# A start waits until this time after the last handshake, so that repeated reloads do not cost one each
START_GAP = 60


class State(StrEnum):
    """State of the connection."""

    CONNECTING = "connecting"
    CONNECTED = "connected"
    WAITING = "waiting"
    RENEWING = "renewing"
    BLOCKED = "blocked"
    PAUSED = "paused"
    SIGN_IN_REQUIRED = "sign_in_required"
    STOPPED = "stopped"


class Opener(Protocol):
    """Something that opens connections."""

    async def async_open(self, token: str) -> Connection:
        """Open a connection."""


@dataclass(frozen=True, slots=True)
class Credentials:
    """Account for an automatic login."""

    username: str
    password: str


@dataclass(frozen=True, slots=True)
class Callbacks:
    """Connection to the rest of the integration."""

    # Handle a message and return its content. Raises TemporaryError if it is not readable
    message: Callable[[bytes], Inbound]
    # Request the values of all vehicles
    pull: Callable[[], Awaitable[None]]
    # What the vehicles do: driving, charging or parked
    vehicles: Callable[[], str]
    # Whether all values of the vehicles are known
    is_complete: Callable[[], bool]
    # Whether a command waits for its result
    busy: Callable[[], bool]
    # The state has changed
    state: Callable[[], None]
    # The user has to sign in again
    sign_in_required: Callable[[ApiError], None]


class Supervisor:
    """Keep the connection of an account."""

    def __init__(
        self,
        *,
        auth: Auth,
        opener: Opener,
        app_version: AppVersion,
        budget: Budget,
        records: Records,
        callbacks: Callbacks,
        refresh_app_version: Callable[[], Awaitable[Any]],
        store: Callable[[], Awaitable[None]],
        credentials: Credentials | None = None,
        zone: tzinfo = UTC,
        pause_hour: int = 0,
        quiet_hours: int = QUIET_HOURS,
        wall: Callable[[], float] = time.time,
        steady: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize."""
        self.auth = auth
        self.budget = budget
        self.records = records
        self.zone = zone
        self.pause_hour = pause_hour
        self.quiet_hours = quiet_hours
        self._opener = opener
        self._app_version = app_version
        self._callbacks = callbacks
        self._refresh_app_version = refresh_app_version
        self._store = store
        self._credentials = credentials
        self._wall = wall
        self._steady = steady

        self.state = State.WAITING
        self.state_since = wall()
        # Time of the next step, if one is planned
        self.next_step: float | None = None
        self.last_close: str | None = None
        self.last_duration: float | None = None
        self.unreadable = 0

        self._tasks: list[asyncio.Task[None]] = []
        self._connection: Connection | None = None
        self._wake = asyncio.Event()
        self._connected = asyncio.Event()
        self._wanted = False
        self._was_connected = False
        self._sign_in_lost = False
        self._lost_reason: ApiError = AuthError("The session is not valid", step="unknown")
        self._failures = 0
        self._refusals = 0
        self._not_before = 0.0
        self._trigger = "start"
        self._pull_wake = asyncio.Event()
        self._last_pull: float | None = None
        self._offline_since: float | None = steady()
        self._pull_interval = PULL_INTERVAL
        self._pause_at = next_pause_start(wall(), pause_hour, zone)

    # Public interface

    @property
    def has_password(self) -> bool:
        """Return whether the integration can log in by itself."""
        return self._credentials is not None

    @property
    def is_connected(self) -> bool:
        """Return whether there is a connection."""
        return self._connection is not None

    @property
    def next_action(self) -> str:
        """Return what happens next, as text for the diagnostics."""
        if self.state is State.CONNECTED:
            if not self.has_password:
                return "planned pause at the chosen hour or at the limit"
            return "renewal at the limit or quiet time at the chosen hour"
        return {
            State.PAUSED: "end of the pause",
            State.BLOCKED: "next attempt",
            State.WAITING: "next attempt",
            State.SIGN_IN_REQUIRED: "sign-in by the user",
        }.get(self.state, "none")

    def start(self) -> None:
        """Start to connect in the background."""
        last = self.budget.state.last_handshake
        if last is not None and 0 <= (since := self._wall() - last) < START_GAP:
            self._not_before = self._steady() + START_GAP - since
        self._tasks = [
            asyncio.create_task(self._run(), name="mb_connect connection"),
            asyncio.create_task(self._pull_loop(), name="mb_connect pull"),
        ]

    def set_pause(self, hour: int, quiet_hours: int) -> None:
        """Change the start of the planned pause and of the quiet time. A running pause stays as it is."""
        if (hour, quiet_hours) == (self.pause_hour, self.quiet_hours):
            return
        self.pause_hour = hour
        self.quiet_hours = quiet_hours
        self._wake.set()
        self._pause_at = next_pause_start(self._wall(), hour, self.zone)

    async def async_stop(self) -> None:
        """Close the connection and end all tasks."""
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._tasks = []
        self._set_state(State.STOPPED)

    async def async_send(self, data: bytes) -> None:
        """Send a command. Without a connection it is opened, if the budget allows it."""
        if self._connection is None:
            self._refuse_during_pause()
            self._wanted = True
            self._wake.set()
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    while self._connection is None:
                        self._connected.clear()
                        await self._connected.wait()
                        self._refuse_during_pause()
            except TimeoutError:
                self.records.note_decision("command", "refuse", "no_connection", self.budget.used)
                raise CommandError("There is no connection", "no_connection") from None
            finally:
                self._wanted = False
        try:
            await self._connection.send(data)
        except NotConnectedError:
            raise CommandError("The connection was lost", "no_connection") from None

    def _refuse_during_pause(self) -> None:
        """Refuse a command while no connection may be opened."""
        if self.state not in (State.BLOCKED, State.PAUSED, State.SIGN_IN_REQUIRED):
            return
        if self.state is State.PAUSED and self._may_interrupt(command=True):
            return
        self.records.note_decision("command", "refuse", str(self.state), self.budget.used, self.next_step)
        raise CommandError(
            f"No commands are possible: {self.state}",
            f"connection_{self.state}",
            **({} if self.state is State.SIGN_IN_REQUIRED else {"until": self._until_text()}),
        )

    def _may_interrupt(self, *, command: bool) -> bool:
        """Return whether a command or a drive may open a connection in the quiet time."""
        if self.budget.state.pause_until is not None:
            return False
        decision = self.budget.decide(has_password=self.has_password, busy=True, command=command)
        return decision.action in (Action.CONNECT, Action.RENEW)

    def _until_text(self) -> str:
        """Return the end of a pause as a clock time."""
        return f"{datetime.fromtimestamp(self.next_step, self.zone):%H:%M}" if self.next_step else "?"

    # Main loop

    async def _run(self) -> None:
        """Keep the connection until the end."""
        while True:
            try:
                await self._step()
            except asyncio.CancelledError:
                raise
            except _WaitForeverError:
                return
            except Exception:
                # Nobody would restart this task
                LOGGER.exception("Unexpected error in the connection control")
                self._set_state(State.WAITING)
                await self._pause(MAX_DELAY)

    async def _step(self) -> None:
        """Do the next thing that has to be done."""
        if self._sign_in_lost and not await self._sign_in_again():
            return
        if not self.has_password and self._wall() >= self._pause_at:
            self.start_pause("planned")
        delay = self._not_before - self._steady()
        if delay > 0 and not self._wanted:
            self._set_state(State.WAITING, self._wall() + delay)
            await self._pause(delay)
            return

        decision = self._decide()
        if decision.action is Action.CONNECT:
            self._set_state(State.CONNECTING)
            token = await self._get_token()
            # Getting the token can take so long that the decision is outdated
            if token is None or (decision := self._decide()).action is not Action.CONNECT:
                return
            margin = 3600 - self._wall() % 3600
            if margin < HOUR_MARGIN:
                await asyncio.sleep(margin + 0.1)
                return
            await self._connect(token, decision)
            return

        self.records.note_decision(
            "command" if self._wanted else "reconnect",
            str(decision.action),
            decision.rule,
            decision.used,
            decision.until,
        )
        if decision.action is Action.RENEW:
            await self._renew(decision.rule)
        elif decision.action is Action.PAUSE:
            self.start_pause("limit")
        else:
            until = decision.until or self._wall() + MAX_DELAY
            states = {"pause": State.PAUSED, "quiet": State.PAUSED, "day": State.PAUSED, "block": State.BLOCKED}
            self._set_state(states.get(decision.rule, State.WAITING), until)
            await self._pause(self._time_until(decision, until))

    def _decide(self) -> Decision:
        """Ask the budget."""
        return self.budget.decide(
            has_password=self.has_password,
            busy=self._callbacks.busy() or self._callbacks.vehicles() == "driving",
            command=self._wanted,
            quiet_until=self._quiet_until(),
        )

    def _quiet_until(self) -> float | None:
        """Return the end of the quiet time. Without a password the longer planned pause takes its place."""
        if not self.has_password or self.budget.state.last_handshake is None:
            # The first connection after the setup is always made
            return None
        if not self._was_connected and not self._callbacks.is_complete():
            # Pull mode delivers only a part of the values, the others would be missing until the morning
            return None
        return quiet_end(self._wall(), self.pause_hour, self.quiet_hours, self.zone)

    def _time_until(self, decision: Decision, until: float) -> float:
        """Return how long to wait. In a pause for a failed login the next one is tried earlier."""
        delay = until - self._wall()
        if decision.rule == "pause" and self.has_password:
            delay = min(delay, 3600.0)
        # A clock that was set back must not make the waiting time endless
        return max(1.0, min(delay, 8 * 3600.0))

    async def _pause(self, delay: float) -> None:
        """Wait, but not longer than until something happens."""
        self._wake.clear()
        if self._sign_in_lost:
            return
        with suppress(TimeoutError):
            async with asyncio.timeout(delay):
                await self._wake.wait()

    def start_pause(self, reason: str) -> None:
        """Start the planned pause."""
        until = self.budget.start_pause(reason, None if self.has_password else self._pause_at)
        self._pause_at = next_pause_start(until, self.pause_hour, self.zone)
        self.records.note_decision("pause", "start", reason, self.budget.used, until)
        self._set_state(State.PAUSED, until)
        LOGGER.info("Planned pause until %s, the values are requested every few minutes", self._until_text())

    # Sign-in

    async def _get_token(self) -> str | None:
        """Return a token for the handshake, None if there is none at the moment."""
        try:
            await self._refresh_app_version()
            return await self.auth.async_get_access_token()
        except AuthError as err:
            self.sign_in_lost(err)
        except ApiError as err:
            LOGGER.debug("No token for the connection: %s", err)
            self._failed(err.retry_after)
        return None

    def sign_in_lost(self, err: ApiError) -> None:
        """Note that the session cannot be used any more."""
        if self._sign_in_lost:
            return
        LOGGER.debug("The session is not valid any more: %s", err)
        self._sign_in_lost = True
        self._lost_reason = err
        self._wake.set()

    async def _sign_in_again(self) -> bool:
        """Start a new session after the old one was lost, False if that is not possible now."""
        if not self.has_password:
            self._require_sign_in(self._lost_reason)
        if self.budget.can_login():
            await self._renew("session_lost")
            return not self._sign_in_lost
        self._set_state(State.WAITING, max(self.budget.state.next_login, self._wall() + 60))
        self._wake.clear()
        await asyncio.sleep(max(60.0, min(self.budget.state.next_login - self._wall(), 3600.0)))
        return False

    def _require_sign_in(self, err: ApiError) -> NoReturn:
        """Ask the user to sign in and wait. New credentials start the integration again."""
        self._set_state(State.SIGN_IN_REQUIRED)
        self.records.note_decision("sign_in", "ask_user", err.step or "unknown", self.budget.used)
        self._callbacks.sign_in_required(err)
        raise _WaitForeverError

    async def _renew(self, trigger: str) -> None:
        """Start a new session with a login."""
        assert self._credentials is not None
        self._set_state(State.RENEWING)
        self.budget.renewal_started()
        try:
            await self.auth.async_login(self._credentials.username, self._credentials.password, trigger)
        except TemporaryError as err:
            self.budget.renewal_failed(err.retry_after)
            LOGGER.info("The session could not be renewed, the next attempt follows later: %s", err)
            return
        except AuthError as err:
            self._require_sign_in(err)
        session = self.budget.new_session(trigger)
        self.records.note_new_session(session.label)
        self._sign_in_lost = False
        self._refusals = 0
        self._not_before = 0.0
        self._trigger = "renewal"
        LOGGER.debug("New session %s, reason: %s", session.label, trigger)

    # Connection

    async def _connect(self, token: str, decision: Decision) -> None:
        """Open the connection and hold it."""
        budget = self.budget
        last = budget.state.last_handshake
        since = self._wall() - last if last is not None else None
        used_before = budget.used
        new_hour = budget.handshake()
        record = self.records.start_connection(
            budget,
            rule=decision.rule,
            trigger="command" if self._wanted else self._trigger,
            used_before=used_before,
            since_handshake=since,
            new_hour=new_hour,
            token_age=round(self.auth.token.age) if self.auth.token is not None else None,
            app_version=self._app_version.version,
            clock_offset=self._app_version.clock_offset,
        )
        self._wanted = False
        # A crash from now on must not lose the used hour
        await self._store()
        try:
            connection = await self._opener.async_open(token)
        except RateLimitedError as err:
            self._blocked(record, err)
            return
        except HandshakeRefusedError as err:
            self.records.finish_connection(record, result="refused", status=err.status)
            await self._refused(token)
            return
        except ApiError as err:
            self.records.finish_connection(
                record, result="failed", status=err.status, error=err.codes[0] if err.codes else None
            )
            LOGGER.debug("Connection attempt failed: %s", err)
            self._failed(err.retry_after)
            return

        opened = self._steady()
        record |= {"result": "connected", "status": 101, "opened": round(self._wall(), 1)}
        if budget.state.block is not None:
            LOGGER.warning("Mercedes-Benz accepts connections again, live data is back")
        self.records.end_block(budget)
        budget.connected()
        self._refusals = 0
        self._connection = connection
        self._was_connected = True
        self._connected.set()
        self._set_state(State.CONNECTED)
        self._trigger = "closed"
        end = Closed(None, "stopped", "client")
        statistics = _Statistics()
        try:
            end = await self._hold(connection, statistics)
        finally:
            self._connection = None
            budget.disconnected()
            duration = round(self._steady() - opened, 1)
            self.last_duration = duration
            self.last_close = f"{end.by} {end.code or end.reason}".strip()
            if self._offline_since is None:
                self._offline_since = self._steady()
                self._pull_wake.set()
            self.records.finish_connection(
                record,
                duration=duration,
                close_code=end.code,
                close_reason=end.reason,
                closed_by=end.by,
                ping_delay=statistics.ping_delay,
                since_message=round(self._steady() - statistics.last_message, 1) if statistics.messages else None,
                messages=statistics.messages,
                vehicles=self._callbacks.vehicles(),
            )
            self.records.note_messages(statistics.messages)
            await connection.close()
        LOGGER.debug("Connection ended after %s s: %s", duration, self.last_close)
        if end.reason == "pause":
            self.start_pause("planned")
        elif duration >= STABLE_AFTER:
            self._failures = 0
            self._not_before = self._steady() + random.uniform(*QUICK_DELAY)
        else:
            self._failed()

    async def _hold(self, connection: Connection, statistics: _Statistics) -> Closed:
        """Receive messages until the connection ends."""
        now = self._steady()
        next_ping = now + PING_INTERVAL
        pinged: float | None = None
        while True:
            now = self._steady()
            if pinged is not None and now - pinged >= PING_TIMEOUT:
                if self.records.info.get("pongs"):
                    return Closed(None, "no_answer_to_ping", "client")
                # The service has never answered a ping. Then a missing answer means nothing
                pinged = None
            if now >= next_ping:
                await connection.ping()
                next_ping = now + PING_INTERVAL
                pinged = pinged if pinged is not None else now
            if not self.has_password and self._wall() >= self._pause_at:
                return Closed(None, "pause", "client")
            deadline = next_ping if pinged is None else min(next_ping, pinged + PING_TIMEOUT)
            event = await connection.receive(max(0.01, deadline - self._steady()))
            if event is None:
                continue
            if isinstance(event, Closed):
                return event
            if isinstance(event, Alive):
                if event.is_answer:
                    self.records.info["pongs"] = True
                    if pinged is not None:
                        statistics.ping_delay = round(self._steady() - pinged, 3)
                pinged = None
                continue
            pinged = None
            statistics.messages += 1
            statistics.last_message = self._steady()
            await self._receive(connection, event)

    async def _receive(self, connection: Connection, data: bytes) -> None:
        """Handle a message and acknowledge it."""
        self._offline_since = None
        self._pull_interval = PULL_INTERVAL
        try:
            inbound = self._callbacks.message(data)
        except TemporaryError:
            self.unreadable += 1
            LOGGER.debug("A message is not readable, %s so far", self.unreadable)
            return
        if inbound.answer is not None:
            # A lost connection shows up as the next event
            with suppress(NotConnectedError):
                await connection.send(inbound.answer)

    def _blocked(self, record: Record, err: RateLimitedError) -> None:
        """Handle an HTTP 429."""
        first = self.budget.state.block is None
        self.records.finish_connection(record, result="refused", status=429, retry_after=err.retry_after)
        self.records.note_block(self.budget, record, err.retry_after, err.structure)
        block = self.budget.refused(err.retry_after)
        self._trigger = "block"
        self._not_before = 0.0
        if first:
            LOGGER.warning(
                "Mercedes-Benz refuses connections with HTTP 429 after %s used hours, "
                "the values are requested every few minutes until it ends",
                self.budget.used,
            )
        self._set_state(State.BLOCKED, block.next_attempt)

    async def _refused(self, token: str) -> None:
        """Handle a refused token: get another one, then a new session."""
        self._refusals += 1
        self._trigger = "refused_token"
        if self._refusals == 1:
            try:
                await self.auth.async_refresh("refused_token", refused=token)
            except AuthError as err:
                self.sign_in_lost(err)
            except ApiError as err:
                self._failed(err.retry_after)
            return
        if self._refusals == 3 and self.has_password:
            self.sign_in_lost(RequestError("The handshake is refused with every token", step="handshake"))
            return
        self._failed()

    def _failed(self, retry_after: int | None = None) -> None:
        """Set the waiting time after a failure. It doubles each time and has a random part."""
        self._failures += 1
        self._wanted = False
        delay = min(MAX_DELAY, FIRST_DELAY * 2 ** min(self._failures - 1, 10)) * random.uniform(0.8, 1.0)
        self._not_before = self._steady() + max(FIRST_DELAY, delay, retry_after or 0)
        if self._trigger in ("closed", "renewal"):
            self._trigger = "failure"

    # Pull mode

    async def _pull_loop(self) -> None:
        """Request the values while there is no connection."""
        while True:
            delay = None
            if self._offline_since is not None:
                due = self._offline_since + PULL_AFTER
                if self._last_pull is not None:
                    due = max(due, self._last_pull + self._pull_interval)
                delay = due - self._steady()
            if delay is not None and delay <= 0:
                await self._pull_once()
                self._last_pull = self._steady()
                continue
            self._pull_wake.clear()
            with suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._pull_wake.wait()

    async def _pull_once(self) -> None:
        """Request the values once."""
        try:
            await self._callbacks.pull()
        except RateLimitedError as err:
            self.records.note_refusal(err.step or "request", err.retry_after)
            self._pull_interval = max(
                min(self._pull_interval * 2, MAX_PULL_INTERVAL), min(err.retry_after or 0, 6 * MAX_PULL_INTERVAL)
            )
            LOGGER.debug("The request was refused with HTTP 429, next one in %s s", self._pull_interval)
        except AuthError as err:
            self.sign_in_lost(err)
        except ApiError as err:
            LOGGER.debug("The values could not be requested: %s", err)
        except Exception:
            LOGGER.exception("Unexpected error in pull mode")
        else:
            self._pull_interval = PULL_INTERVAL
            if (
                self.state is State.PAUSED
                and self._callbacks.vehicles() == "driving"
                and self._may_interrupt(command=False)
            ):
                # A drive has started in the quiet time
                self._wake.set()

    # State

    def _set_state(self, state: State, until: float | None = None) -> None:
        """Change the state."""
        self.next_step = until
        if state is self.state and state is not State.STOPPED:
            return
        LOGGER.debug("Connection: %s", state)
        self.state = state
        self.state_since = self._wall()
        if state in (State.BLOCKED, State.PAUSED, State.SIGN_IN_REQUIRED):
            # A waiting command is told at once
            self._connected.set()
        self._callbacks.state()


class _WaitForeverError(Exception):
    """The main loop has nothing to do any more."""


@dataclass(slots=True)
class _Statistics:
    """Counts of a connection."""

    messages: int = 0
    last_message: float = 0.0
    ping_delay: float | None = None
