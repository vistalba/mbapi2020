"""Storage of an entry: the session with its used hours, and the records.

The session has to survive a crash, so it is stored at once. The records are written in two files. The
recent ones are written every minute if something has changed, the older ones once a day. This keeps the
load on the disk low. The values of the vehicles are written every few minutes and at the end, because a
block or a pause can keep the integration from requesting them again after a restart.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .api.records import Records
from .const import DOMAIN

LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
RECORDS_DELAY = 60.0
VALUES_DELAY = 300.0
SOON = 1.0
HISTORY_PERIOD = 24 * 3600


def _store(hass: HomeAssistant, entry_id: str, name: str) -> Store[dict[str, Any]]:
    """Return a file of an entry. It is private, because it can contain tokens."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.{name}", private=True, atomic_writes=True)


class EntryStorage:
    """Files of an entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize."""
        self._hass = hass
        self._state = _store(hass, entry_id, "state")
        self._recent = _store(hass, entry_id, "records")
        self._history = _store(hass, entry_id, "history")
        self._values = _store(hass, entry_id, "values")
        self._history_until = 0.0
        self._history_saved = 0.0
        self._state_data: Callable[[], dict[str, Any]] | None = None
        self._values_data: Callable[[], dict[str, Any] | None] | None = None
        self._records: Records | None = None
        self._lock = asyncio.Lock()
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._stopping = False

    # Loading

    async def async_load_state(self) -> dict[str, Any] | None:
        """Return the stored session, None if there is none or if it is damaged."""
        return await self._state.async_load()

    async def async_load_records(self) -> dict[str, Any] | None:
        """Return the stored records, None if there are none or if they are damaged."""
        recent, history = await asyncio.gather(self._recent.async_load(), self._history.async_load())
        if recent is None and history is None:
            return None
        history = history or {}
        try:
            joined = Records.join(history.get("records", {}), recent or {})
            self._history_until = float(history.get("until", 0.0))
            self._history_saved = float(history.get("saved", 0.0))
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        return joined

    async def async_load_values(self) -> dict[str, Any] | None:
        """Return the last values of the vehicles, None if there are none or if they are damaged."""
        return await self._values.async_load()

    # Storing

    @callback
    def async_start(
        self, state: Callable[[], dict[str, Any]], records: Records, values: Callable[[], dict[str, Any] | None]
    ) -> None:
        """Set what is stored from now on."""
        self._state_data = state
        self._values_data = values
        self._records = records

    @callback
    def async_state_changed(self) -> None:
        """Store the session soon."""
        self._schedule("state", SOON)

    @callback
    def async_records_changed(self, now: bool) -> None:
        """Store the records soon or within a minute."""
        self._schedule("records", SOON if now else RECORDS_DELAY)

    @callback
    def async_values_changed(self) -> None:
        """Store the values of the vehicles within a few minutes."""
        self._schedule("values", VALUES_DELAY)

    @callback
    def _schedule(self, name: str, delay: float) -> None:
        """Start a timer, unless an earlier one is running."""
        if self._stopping:
            return
        when = self._hass.loop.time() + delay
        if (timer := self._timers.get(name)) is not None:
            if timer.when() <= when:
                return
            timer.cancel()
        self._timers[name] = self._hass.loop.call_at(when, self._due, name)

    @callback
    def _due(self, name: str) -> None:
        """Store a file."""
        self._timers.pop(name, None)
        save = {
            "state": self.async_save_state,
            "records": self.async_save_records,
            "values": self.async_save_values,
        }
        self._hass.async_create_task(save[name](), f"{DOMAIN} store {name}")

    async def async_save_state(self) -> None:
        """Store the session now."""
        if (timer := self._timers.pop("state", None)) is not None:
            timer.cancel()
        if self._state_data is not None:
            await self._state.async_save(self._state_data())

    async def async_save_records(self) -> None:
        """Store the records now."""
        if (timer := self._timers.pop("records", None)) is not None:
            timer.cancel()
        if self._records is None:
            return
        async with self._lock:
            now = time.time()
            if not 0 <= now - self._history_saved < HISTORY_PERIOD:
                self._records.prune()
                until = self._records.complete_until()
                old, _ = self._records.split(until)
                await self._history.async_save({"until": until, "saved": now, "records": old})
                self._history_until, self._history_saved = until, now
            _, new = self._records.split(self._history_until)
            await self._recent.async_save(new)

    async def async_save_values(self) -> None:
        """Store the values of the vehicles now. Without any the stored ones stay."""
        if (timer := self._timers.pop("values", None)) is not None:
            timer.cancel()
        if self._values_data is not None and (values := self._values_data()) is not None:
            await self._values.async_save(values)

    async def async_stop(self) -> None:
        """Store everything and end the timers.

        A request that is still running can change the session until the end, so it is stored last.
        """
        self._stopping = True
        await self.async_save_values()
        await self.async_save_records()
        await self.async_save_state()
        self._state_data = None
        self._values_data = None
        self._records = None

    async def async_remove(self) -> None:
        """Delete all files."""
        stores = (self._state, self._recent, self._history, self._values)
        await asyncio.gather(*(store.async_remove() for store in stores))
