"""Recording of the received messages for support, without personal data.

It is off by default and ends by itself. Every message is a line with its time and the attributes. VINs are
replaced, positions and names are left out.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import timedelta
import json
import logging
from pathlib import Path
import time
from typing import Any

from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message

from homeassistant.core import HomeAssistant, callback

from .api.util import mask_text
from .const import DOMAIN

LOGGER = logging.getLogger(__name__)

MAX_SIZE = 20 * 1000 * 1000
MAX_AGE = timedelta(days=7).total_seconds()
WRITE_DELAY = 5.0

# Parts of a message that tell who and where somebody is. Compared in lower case, without underscores
PRIVATE = frozenset(
    {
        "address",
        "chargingstationname",
        "city",
        "email",
        "firstname",
        "lastname",
        "latitude",
        "licenseplate",
        "location",
        "locationname",
        "longitude",
        "name",
        "phonenumber",
        "pin",
        "positionheading",
        "positionlat",
        "positionlong",
        "street",
        "token",
        "userid",
        "zipcode",
    }
)


def is_private(key: str) -> bool:
    """Return whether a part of a message is personal."""
    return key.replace("_", "").replace("-", "").lower() in PRIVATE


def anonymize(value: Any) -> Any:
    """Return a part of a message without personal data. VINs are masked, also as a name."""
    if isinstance(value, Mapping):
        return {
            mask_text(str(key)): "**REDACTED**" if is_private(str(key)) else anonymize(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [anonymize(item) for item in value]
    return mask_text(value) if isinstance(value, str) else value


def recording_path(hass: HomeAssistant, entry_id: str) -> Path:
    """Return the file of an entry."""
    return Path(hass.config.path(DOMAIN, f"recording-{entry_id}.jsonl"))


def _append(path: Path, lines: list[str]) -> int:
    """Write lines and return the size of the file."""
    path.parent.mkdir(exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.writelines(lines)
    return path.stat().st_size


class Recorder:
    """Write the messages to a file."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize."""
        self._hass = hass
        self._path = recording_path(hass, entry_id)
        self._enabled = False
        self._started: float | None = None
        self._size = 0
        self._lines: list[str] = []
        self._timer: asyncio.TimerHandle | None = None
        self._lock = asyncio.Lock()

    def restore(self, data: Any) -> None:
        """Continue a recording from before a restart."""
        if isinstance(data, dict):
            self._started = data.get("started")
            self._size = data.get("size") or 0

    def as_dict(self) -> dict[str, Any]:
        """Return the state for the storage."""
        return {"started": self._started, "size": self._size}

    @property
    def is_full(self) -> bool:
        """Return whether the recording is long enough."""
        if not self._enabled or self._started is None:
            return False
        return self._size >= MAX_SIZE or time.time() - self._started >= MAX_AGE

    @callback
    def set_enabled(self, enabled: bool) -> None:
        """Switch the recording on or off. A new one replaces the old file."""
        if enabled and not self._enabled and (self._started is None or self._size == 0):
            self._started = time.time()
            self._size = 0
            self._hass.async_create_task(self._async_delete(), f"{DOMAIN} new recording")
        if not enabled:
            self._started = None
            self._size = 0
        self._enabled = enabled

    async def _async_delete(self) -> None:
        """Delete an old file."""
        async with self._lock:
            await self._hass.async_add_executor_job(lambda: self._path.unlink(missing_ok=True))

    @callback
    def record(self, message: Message) -> None:
        """Add a message."""
        if not self._enabled or self.is_full:
            return
        content = anonymize(MessageToDict(message, preserving_proto_field_name=True))
        line = json.dumps({"time": round(time.time(), 3), "message": content}, separators=(",", ":"))
        self._lines.append(f"{line}\n")
        if self._timer is None:
            self._timer = self._hass.loop.call_later(WRITE_DELAY, self._write_soon)

    @callback
    def _write_soon(self) -> None:
        """Write what has been collected."""
        self._timer = None
        self._hass.async_create_task(self._async_write(), f"{DOMAIN} write recording")

    async def _async_write(self) -> None:
        """Write the collected messages."""
        async with self._lock:
            lines, self._lines = self._lines, []
            if not lines:
                return
            try:
                self._size = await self._hass.async_add_executor_job(_append, self._path, lines)
            except OSError as err:
                LOGGER.warning("The recording cannot be written: %s", err.strerror)
                self._enabled = False

    async def async_stop(self) -> None:
        """Write the rest."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        await self._async_write()


async def async_remove_recording(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the recording of an entry, and the folder if it is empty then."""
    path = recording_path(hass, entry_id)

    def _remove() -> None:
        """Delete it."""
        path.unlink(missing_ok=True)
        if path.parent.is_dir() and not any(path.parent.iterdir()):
            path.parent.rmdir()

    await hass.async_add_executor_job(_remove)
