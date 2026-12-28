"""Websocket connection to the push service."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
import logging
import uuid

from aiohttp import (
    ClientError,
    ClientSession,
    ClientWebSocketResponse,
    ClientWSTimeout,
    WSMessage,
    WSMsgType,
    WSServerHandshakeError,
)

from .app_version import AppVersion
from .errors import NotConnectedError, RateLimitedError, RequestError, TemporaryError
from .regions import OS_NAME, RegionProfile
from .util import to_int

LOGGER = logging.getLogger(__name__)

# Seconds until a handshake is given up
HANDSHAKE_TIMEOUT = 20
CLOSE_TIMEOUT = 5
# The first message contains all vehicles
MAX_MESSAGE_SIZE = 16 * 1024 * 1024
CLOSE_REASON_LENGTH = 80


class HandshakeRefusedError(RequestError):
    """The service refused the handshake, such as for a token that is not valid any more."""


@dataclass(frozen=True, slots=True)
class Closed:
    """End of a connection."""

    code: int | None
    reason: str
    # Who closed it: server, client or network
    by: str


@dataclass(frozen=True, slots=True)
class Alive:
    """Sign of life without content."""

    # Whether it is the answer to an own ping
    is_answer: bool


type Event = bytes | Alive | Closed


class Connection:
    """An open connection."""

    def __init__(self, socket: ClientWebSocketResponse) -> None:
        """Initialize."""
        self._socket = socket
        self._pending: asyncio.Task[WSMessage] | None = None

    async def receive(self, timeout: float) -> Event | None:
        """Return the next event, None if there is none in time."""
        # The library treats an interrupted receive as an error, so it continues in the background
        if self._pending is None:
            self._pending = asyncio.create_task(self._next_message())
        done, _ = await asyncio.wait({self._pending}, timeout=max(timeout, 0))
        if not done:
            return None
        task, self._pending = self._pending, None
        try:
            message = task.result()
        except (ClientError, OSError) as err:
            return Closed(None, type(err).__name__, "network")
        return await self._event(message)

    async def _next_message(self) -> WSMessage:
        """Return the next message."""
        return await self._socket.receive()

    async def _event(self, message: WSMessage) -> Event:
        """Return the meaning of a message."""
        if message.type is WSMsgType.BINARY:
            return bytes(message.data)
        if message.type is WSMsgType.PONG:
            return Alive(is_answer=True)
        if message.type is WSMsgType.PING:
            await self._socket.pong(message.data)
            return Alive(is_answer=False)
        if message.type is WSMsgType.CLOSE:
            await self.close()
            return Closed(to_int(message.data), str(message.extra or "")[:CLOSE_REASON_LENGTH], "server")
        if message.type in (WSMsgType.CLOSED, WSMsgType.CLOSING):
            code = self._socket.close_code
            return Closed(code, "", "network" if code == 1006 else "server")
        if message.type is WSMsgType.ERROR:
            return Closed(self._socket.close_code, type(message.data).__name__, "network")
        # A text message has no meaning here, but shows that the connection is alive
        return Alive(is_answer=False)

    async def send(self, data: bytes) -> None:
        """Send a message."""
        try:
            await self._socket.send_bytes(data)
        except (ClientError, OSError) as err:
            raise NotConnectedError("The connection is lost", step="send") from err

    async def ping(self) -> None:
        """Send a ping. A failure shows up as the next event."""
        try:
            await self._socket.ping()
        except (ClientError, OSError) as err:
            LOGGER.debug("Ping failed: %s", type(err).__name__)

    async def close(self) -> None:
        """Close the connection."""
        if self._pending is not None:
            self._pending.cancel()
            with suppress(asyncio.CancelledError, ClientError, OSError):
                await self._pending
            self._pending = None
        try:
            await self._socket.close()
        except (ClientError, OSError) as err:
            LOGGER.debug("Closing failed: %s", type(err).__name__)


class Connector:
    """Open connections."""

    def __init__(self, session: ClientSession, profile: RegionProfile, app_version: AppVersion) -> None:
        """Initialize."""
        self._session = session
        self._profile = profile
        self._app_version = app_version
        self._session_id = str(uuid.uuid4()).upper()

    async def async_open(self, token: str) -> Connection:
        """Open a connection."""
        headers = self._app_version.socket_headers(
            {
                "Authorization": token,
                "APP-SESSION-ID": self._session_id,
                "OUTPUT-FORMAT": "PROTO",
                "X-SessionId": self._session_id,
                "X-TrackingId": str(uuid.uuid4()).upper(),
                "ris-os-name": OS_NAME,
                "ris-os-version": self._profile.os_version,
                "X-Locale": "de-DE",
            }
        )
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                socket = await self._session.ws_connect(
                    self._profile.socket_url,
                    headers=headers,
                    autoping=False,
                    max_msg_size=MAX_MESSAGE_SIZE,
                    timeout=ClientWSTimeout(ws_close=CLOSE_TIMEOUT),
                    compress=15 if self._profile.socket_compression else 0,
                )
        except WSServerHandshakeError as err:
            raise _handshake_error(err.status, err.headers or {}) from None
        except (ClientError, OSError, TimeoutError) as err:
            raise TemporaryError(
                f"The push service cannot be reached: {type(err).__name__}",
                step="handshake",
                codes=(type(err).__name__,),
            ) from None
        return Connection(socket)


def _handshake_error(status: int, headers: Mapping[str, str]) -> TemporaryError | RequestError:
    """Return the error for a refused handshake."""
    message = f"The push service refused the connection with HTTP {status}"
    if status == 429:
        return RateLimitedError(
            message,
            step="handshake",
            status=status,
            retry_after=to_int(headers.get("Retry-After")),
            structure=_limits(headers),
        )
    if status in (401, 403):
        return HandshakeRefusedError(message, step="handshake", status=status)
    return TemporaryError(message, step="handshake", status=status)


def _limits(headers: Mapping[str, str]) -> str | None:
    """Return the numbers about a rate limit in the headers of an answer."""
    limits = [
        f"{name}={value}"
        for name, value in headers.items()
        if "ratelimit" in name.lower().replace("-", "") and value.isdigit()
    ]
    return ", ".join(limits) or None
