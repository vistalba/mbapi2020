"""Coordinators that connect the vehicles and the account with their entities."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import commands
from .api.attribute import Source, Status
from .api.errors import CommandError
from .api.messages import CommandUpdate
from .api.model import LastCommand, Vehicle
from .const import DOMAIN

if TYPE_CHECKING:
    from .account import Account, MercedesConfigEntry

LOGGER = logging.getLogger(__name__)

COMMAND_TIMEOUT = 60
FINISHED = "finished"
FAILED = "failed"
# Errors of the user's input. All others are problems of the connection
CONNECTION_ERRORS = frozenset(
    {"no_connection", "connection_blocked", "connection_paused", "connection_sign_in_required"}
)


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Result of a command as far as it is known. Without a final state it is the last reported one."""

    state: str
    error_code: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        """Return the response of an action."""
        return {"state": self.state, "error_code": self.error_code}


@dataclass(slots=True)
class _Pending:
    """A command that waits for its result."""

    name: str
    result: asyncio.Future[CommandUpdate]
    state: str = "sent"


class AccountCoordinator(DataUpdateCoordinator[None]):
    """Tell the entities of the account that something has changed."""

    config_entry: MercedesConfigEntry

    def __init__(self, hass: HomeAssistant, entry: MercedesConfigEntry) -> None:
        """Initialize."""
        super().__init__(hass, LOGGER, config_entry=entry, name=f"{DOMAIN} account")


class VehicleCoordinator(DataUpdateCoordinator[Vehicle]):
    """Keep a vehicle and send commands to it."""

    config_entry: MercedesConfigEntry

    def __init__(self, hass: HomeAssistant, entry: MercedesConfigEntry, account: Account, vehicle: Vehicle) -> None:
        """Initialize."""
        super().__init__(hass, LOGGER, config_entry=entry, name=f"{DOMAIN} vehicle")
        self.account = account
        self.data = self.vehicle = vehicle
        self._pending: dict[str, _Pending] = {}
        # Times of the requested pictures, by the command
        self._pictures: dict[str, list[datetime]] = {}
        self._structure: tuple[frozenset[str], frozenset[str]] | None = None

    @property
    def vin(self) -> str:
        """Return the VIN."""
        return self.vehicle.vin

    @property
    def is_busy(self) -> bool:
        """Return whether a command waits for its result."""
        return bool(self._pending)

    def supports(self, *features: str) -> bool:
        """Return whether the vehicle has one of the features, or whether nobody wants to know."""
        return self.account.skip_capability_check or self.vehicle.has_feature(*features)

    # Values

    @callback
    def async_apply(self, raw: Mapping[str, Any], *, full: bool, source: Source) -> None:
        """Take over the values of a message."""
        if self.vehicle.apply(raw, full=full, source=source, now=dt_util.now()):
            self.account.storage.async_values_changed()
            self.async_vehicle_changed()

    @callback
    def async_note_value(self, attribute: str, value: Any) -> None:
        """Note a value that a sensor has no name for."""
        self.account.unknown_data.async_add_value(self.vehicle, attribute, value)

    @callback
    def async_vehicle_changed(self) -> None:
        """Update the entities, and add new ones if the vehicle has new values or features."""
        structure = (
            frozenset(
                key
                for key, attribute in self.vehicle.attributes.items()
                if attribute.status is not Status.NOT_AVAILABLE
            ),
            frozenset(name for name, available in self.vehicle.features.items() if available),
        )
        if structure != self._structure:
            self._structure = structure
            self.account.async_vehicle_extended(self)
        self.async_update_listeners()

    # Commands

    async def async_send_command(
        self, name: str, parameters: Mapping[str, Any] | None = None, *, on_sent: Callable[[], None] | None = None
    ) -> CommandResult:
        """Send a command and wait for the result, but not longer than a minute.

        A failure is raised. Without a final state the last reported one is returned.
        """
        if self.vin not in self.account.vehicles:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="vehicle_unassigned")
        try:
            command = commands.build(
                name,
                self.vehicle,
                parameters,
                pin=self.account.pin,
                now=dt_util.now(),
                check=not self.account.skip_capability_check,
            )
        except CommandError as err:
            raise self._as_home_assistant_error(err) from err

        if name not in commands.PICTURE_COMMANDS:
            return await self._async_send(name, command, on_sent)
        # The request counts from the start, so that a second one cannot slip through
        requested = self._note_picture(name)
        try:
            return await self._async_send(name, command, on_sent)
        except HomeAssistantError:
            # There is no picture
            self._pictures[name].remove(requested)
            raise

    def _note_picture(self, name: str) -> datetime:
        """Note a request for a picture. Refuse one that the app would not send yet.

        Pictures requested in the app or before the start of the integration are not known.
        """
        now = dt_util.utcnow()
        earlier = self._pictures.setdefault(name, [])
        possible = commands.next_picture(earlier)
        if possible is not None and now < possible:
            # Rounded up, because the time is shown without seconds
            until = dt_util.as_local(possible + timedelta(seconds=59)).strftime("%H:%M")
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="picture_limit", translation_placeholders={"until": until}
            )
        self._pictures[name] = [*earlier[1 - commands.PICTURES_PER_PERIOD :], now]
        return now

    async def _async_send(
        self, name: str, command: commands.Command, on_sent: Callable[[], None] | None
    ) -> CommandResult:
        """Send a message and wait for the result."""
        pending = _Pending(name, self.hass.loop.create_future())
        # It is registered first, because the answer can be faster than the end of the sending
        self._pending[command.request_id] = pending
        try:
            await self.async_send_message(command.as_bytes())
            LOGGER.debug("Command %s sent", name)
            if command.on_sent is not None:
                command.on_sent()
                self.async_vehicle_changed()
            if on_sent is not None:
                on_sent()
            try:
                async with asyncio.timeout(COMMAND_TIMEOUT):
                    update = await pending.result
            except TimeoutError:
                LOGGER.debug("Command %s has no final state after %s s: %s", name, COMMAND_TIMEOUT, pending.state)
                return CommandResult(pending.state)
        finally:
            self._pending.pop(command.request_id, None)

        if update.state == FAILED:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": name,
                    "message": update.error_message or "-",
                    "code": update.error_code or "-",
                },
            )
        return CommandResult(update.state, update.error_code)

    async def async_send_message(self, data: bytes) -> None:
        """Send a message over the connection, which is opened if that is possible."""
        try:
            await self.account.supervisor.async_send(data)
        except CommandError as err:
            raise self._as_home_assistant_error(err) from err

    @callback
    def async_command_update(self, update: CommandUpdate) -> None:
        """Take over the progress of a command. It can also come from the app."""
        self.vehicle.last_command = LastCommand(update.kind, update.state, update.error_code, update.error_message)
        pending = self._pending.get(update.request_id)
        if pending is not None:
            pending.state = update.state
            if update.state in (FINISHED, FAILED) and not pending.result.done():
                pending.result.set_result(update)
        self.async_update_listeners()

    @staticmethod
    def _as_home_assistant_error(err: CommandError) -> HomeAssistantError:
        """Return the translated error."""
        kind = HomeAssistantError if err.key in CONNECTION_ERRORS else ServiceValidationError
        return kind(
            translation_domain=DOMAIN, translation_key=err.key, translation_placeholders=err.placeholders or None
        )
