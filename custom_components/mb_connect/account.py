"""Account: connects the protocol part, the storage, the vehicles and Home Assistant."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import time
from typing import Any
import uuid

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_PIN,
    CONF_REGION,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    __version__ as HA_VERSION,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .api.app_version import AppVersion
from .api.attribute import Attribute, Source
from .api.auth import Auth, AuthRecord, Token
from .api.budget import Budget, BudgetState
from .api.errors import ApiError, AuthError, RateLimitedError, RequestError, TemporaryError
from .api.messages import Inbound, parse, read_status
from .api.model import Vehicle
from .api.records import Records
from .api.regions import REGIONS, Region
from .api.rest import Rest
from .api.socket import Connector
from .api.supervisor import Callbacks, Credentials, Supervisor
from .api.util import mask_vin
from .charging import ChargingSessions
from .const import (
    CONF_CONVERT_POSITION,
    CONF_EXCLUDED_VEHICLES,
    CONF_PAUSE_HOUR,
    CONF_PAUSE_LENGTH,
    CONF_RECORDING,
    CONF_REPORT_UNKNOWN_DATA,
    CONF_SKIP_CAPABILITY_CHECK,
    DEFAULT_PAUSE_HOUR,
    DEFAULT_PAUSE_LENGTH,
    DOMAIN,
    NAME,
    REFERENCE_DOMAIN,
)
from .coordinator import AccountCoordinator, VehicleCoordinator
from .drives import Drives
from .recording import Recorder
from .refresh import StatusRefresh
from .repairs import async_delete_unassigned_issue, async_update_issues
from .sign_in import create_login_session, merge_attempts, take_attempts
from .storage import EntryStorage
from .unknown_data import AccountUnknownData, async_update_unknown_data

LOGGER = logging.getLogger(__name__)

# The entities are unavailable if there was no news for this time
UNAVAILABLE_AFTER = 30 * 60
CHECK_INTERVAL = timedelta(minutes=1)
VEHICLES_INTERVAL = 12 * 3600
VEHICLES_DELAY = 10
# A vehicle counts as unassigned if the second check does not find it either
CONFIRM_DELAY = 10 * 60
CAPABILITIES_DELAY = 5
GEOFENCING_INTERVAL = 5 * 60
GEOFENCING_EMPTY_ANSWERS = 3
GEOFENCING_EMPTY_INTERVAL = 3600
# A vehicle can stop sending without reporting that it was switched off
DRIVING_SILENCE = 15 * 60
SLOW_INTERVAL = 24 * 3600
# Older stored values are not shown after a start
VALUES_AGE = 24 * 3600

type MercedesConfigEntry = ConfigEntry[Account]


@dataclass(frozen=True, slots=True)
class Unassigned:
    """A vehicle that the account does not have any more, until the user decides about its device."""

    device_id: str
    since: datetime
    # Missing if the vehicle was already unassigned at the start
    coordinator: VehicleCoordinator | None


class Account:
    """An account with its connection and its vehicles."""

    def __init__(self, hass: HomeAssistant, entry: MercedesConfigEntry) -> None:
        """Initialize."""
        self.hass = hass
        self.entry = entry
        self.storage = EntryStorage(hass, entry.entry_id)
        self.coordinator = AccountCoordinator(hass, entry)
        self.vehicles: dict[str, VehicleCoordinator] = {}
        self.unassigned: dict[str, Unassigned] = {}
        self.recorder = Recorder(hass, entry.entry_id)
        self.refresh = StatusRefresh()
        self.drives = Drives(self)
        self.unknown_data = AccountUnknownData(self)
        # Set in async_setup, after the storage is read
        self.records: Records
        self.budget: Budget
        self.app_version: AppVersion
        self.auth: Auth
        self.rest: Rest
        self.supervisor: Supervisor
        self.charging: ChargingSessions

        # Device of the account
        self.device_id = ""
        # Every identifier of a vehicle, in capital letters
        self._identifiers: dict[str, str] = {}
        self._other_vehicles = False
        self._missing: set[str] = set()
        self._extended: list[Callable[[VehicleCoordinator], None]] = []
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._last_data = time.monotonic()
        self._was_available = True
        # Time of the last live data, also of an earlier run
        self._values_time = 0.0
        self._next_vehicles = 0.0
        self._next_geofencing: dict[str, float] = {}
        self._empty_geofencing: dict[str, int] = {}
        self._next_services: dict[str, float] = {}
        self._vehicles_lock = asyncio.Lock()
        self._is_checking = False
        self._check_again = False
        self._stopped = False

    # Options

    @property
    def pin(self) -> str | None:
        """Return the security PIN."""
        return self.entry.options.get(CONF_PIN) or None

    @property
    def skip_capability_check(self) -> bool:
        """Return whether commands are sent without a check."""
        return bool(self.entry.options.get(CONF_SKIP_CAPABILITY_CHECK, False))

    @property
    def convert_position(self) -> bool:
        """Return whether positions are converted from the Chinese system."""
        return bool(self.entry.options.get(CONF_CONVERT_POSITION, False))

    @property
    def report_unknown_data(self) -> bool:
        """Return whether the user wants to know about new data of the vehicles."""
        return bool(self.entry.options.get(CONF_REPORT_UNKNOWN_DATA, True))

    @property
    def excluded(self) -> set[str]:
        """Return the VINs of the vehicles the user does not want."""
        return {str(vin).strip().upper() for vin in self.entry.options.get(CONF_EXCLUDED_VEHICLES, [])}

    async def async_options_changed(self) -> None:
        """Take over changed options. None of them needs a new connection."""
        self.supervisor.set_pause(
            int(self.entry.options.get(CONF_PAUSE_HOUR, DEFAULT_PAUSE_HOUR)),
            int(self.entry.options.get(CONF_PAUSE_LENGTH, DEFAULT_PAUSE_LENGTH)),
        )
        self.recorder.set_enabled(bool(self.entry.options.get(CONF_RECORDING, False)))
        for vin in [vin for vin in (*self.vehicles, *self.unassigned) if vin.upper() in self.excluded]:
            self._remove_vehicle(vin)
        self._next_vehicles = 0.0
        self.async_run(self._async_minute(), "check")
        async_update_unknown_data(self.hass)
        for vehicle in self.vehicles.values():
            self.async_vehicle_extended(vehicle)
            vehicle.async_update_listeners()

    # Setup

    async def async_setup(self) -> None:
        """Prepare everything and load the vehicles. The connection follows with async_start."""
        await self._async_load()
        try:
            await self._async_ensure_session()
            await self._async_load_vehicles(initial=True)
            await self._async_restore_values()
        except AuthError as err:
            await self.storage.async_stop()
            raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="sign_in_required") from err
        except ApiError as err:
            await self.storage.async_stop()
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="rate_limited" if isinstance(err, RateLimitedError) else "cannot_connect",
            ) from err
        # Newer values replace the stored ones
        try:
            await self._async_pull()
        except ApiError as err:
            # The connection or the next request brings the values
            LOGGER.debug("No values at the start: %s", err)

    async def _async_load(self) -> None:
        """Read the storage and create the parts."""
        entry, storage = self.entry, self.storage
        attempts = take_attempts(self.hass, entry.unique_id)
        state = await storage.async_load_state()
        data = await storage.async_load_records()
        is_new = attempts is not None and attempts.token is not None and state is None and data is None
        lost = [] if is_new else [name for name, stored in (("state", state), ("records", data)) if stored is None]
        state = state or {}
        if attempts is not None:
            data = merge_attempts(data, attempts)

        try:
            self.records = Records(data, on_change=storage.async_records_changed)
        except (AttributeError, KeyError, TypeError, ValueError):
            lost.append("records")
            self.records = Records(on_change=storage.async_records_changed)
        try:
            budget_state = BudgetState.from_dict(state["budget"]) if "budget" in state else None
        except (AttributeError, KeyError, TypeError, ValueError):
            lost.append("state")
            budget_state = None
        try:
            token = Token.from_dict(state["token"]) if state.get("token") else None
        except (AttributeError, KeyError, TypeError, ValueError):
            token = None
        self.budget = Budget(
            budget_state,
            on_change=storage.async_state_changed,
            on_session=self.records.note_session,
            on_reset=self.records.note_reset,
        )
        for name in lost:
            LOGGER.warning("The stored data (%s) could not be read and starts again", name)
            self.records.note_loss(name)
        if "state" in lost:
            self.budget.assume_used_hour()

        profile = REGIONS[Region(entry.data[CONF_REGION])]
        http = async_get_clientsession(self.hass)
        version = attempts.app_version if attempts is not None and attempts.app_version else state.get("app_version")
        self.app_version = AppVersion(profile, version)
        device_id = state.get("device_id") or str(uuid.uuid4())
        if attempts is not None and attempts.token is not None:
            token, device_id = attempts.token, attempts.device_id
            if budget_state is None:
                self.budget.state.session.trigger = attempts.trigger
            else:
                self.budget.new_session(attempts.trigger)
            self.records.note_new_session(self.budget.state.session.label)
        self.auth = Auth(
            http,
            lambda cookies: create_login_session(self.hass, cookies),
            profile,
            self.app_version,
            device_id=device_id,
            token=token,
            on_token=lambda _token: storage.async_state_changed(),
            on_record=self._note_authentication,
        )
        self.rest = Rest(http, self.auth, profile, self.app_version, on_refused=self._note_refused_token)
        self.charging = ChargingSessions(self.rest, state.get("charging"))
        self.recorder.restore(state.get("recording"))
        password = entry.data.get(CONF_PASSWORD)
        self.supervisor = Supervisor(
            auth=self.auth,
            opener=Connector(http, profile, self.app_version),
            app_version=self.app_version,
            budget=self.budget,
            records=self.records,
            callbacks=Callbacks(
                message=self._async_message,
                pull=self._async_pull,
                vehicles=self._vehicles_state,
                is_complete=lambda: all(vehicle.vehicle.is_complete for vehicle in self.vehicles.values()),
                busy=lambda: any(vehicle.is_busy for vehicle in self.vehicles.values()),
                state=self._async_connection_changed,
                sign_in_required=self._async_sign_in_required,
            ),
            refresh_app_version=lambda: self.app_version.async_refresh(http),
            store=storage.async_save_state,
            credentials=Credentials(entry.data[CONF_USERNAME], password) if password else None,
            zone=dt_util.get_default_time_zone(),
            pause_hour=int(entry.options.get(CONF_PAUSE_HOUR, DEFAULT_PAUSE_HOUR)),
            quiet_hours=int(entry.options.get(CONF_PAUSE_LENGTH, DEFAULT_PAUSE_LENGTH)),
        )
        storage.async_start(self._state, self.records, self._values)
        self.records.note_start()
        await storage.async_save_state()

    def _state(self) -> dict[str, Any]:
        """Return everything that has to survive a crash."""
        return {
            "token": self.auth.token.as_dict() if self.auth.token is not None else None,
            "device_id": self.auth.device_id,
            "app_version": self.app_version.version,
            "budget": self.budget.state.as_dict(),
            "charging": self.charging.as_dict(),
            "recording": self.recorder.as_dict(),
        }

    def _values(self) -> dict[str, Any] | None:
        """Return the values of the vehicles for the next start, None if there are none yet."""
        vehicles = {
            vin: coordinator.vehicle.values_as_dict()
            for vin, coordinator in self.vehicles.items()
            if coordinator.vehicle.is_complete
        }
        return {"time": self._values_time, "vehicles": vehicles} if vehicles else None

    async def _async_restore_values(self) -> None:
        """Take over the last values of the vehicles. Only the connection delivers all of them again."""
        data = await self.storage.async_load_values()
        if data is None:
            return
        try:
            stored, vehicles = float(data["time"]), dict(data["vehicles"])
        except (KeyError, TypeError, ValueError):
            return
        if not 0 <= time.time() - stored < VALUES_AGE:
            return
        self._values_time = stored
        for vin, coordinator in self.vehicles.items():
            if (values := vehicles.get(vin)) is None:
                continue
            try:
                coordinator.vehicle.restore_values(values)
            except (AttributeError, KeyError, TypeError, ValueError):
                LOGGER.debug("The stored values of a vehicle could not be read")

    async def _async_ensure_session(self) -> None:
        """Make sure that there is a valid token. Start a new session if the old one is lost."""
        try:
            await self.auth.async_get_access_token()
        except AuthError:
            password = self.entry.data.get(CONF_PASSWORD)
            if not password:
                raise
            if not self.budget.can_login():
                raise TemporaryError("Too many logins, the next one follows later", step="login") from None
            self.budget.renewal_started()
            try:
                await self.auth.async_login(self.entry.data[CONF_USERNAME], password, "session_lost")
            except TemporaryError as err:
                self.budget.renewal_failed(err.retry_after)
                raise
            self.records.note_new_session(self.budget.new_session("session_lost").label)

    @callback
    def async_start(self) -> None:
        """Open the connection and start the regular checks."""
        self.recorder.set_enabled(bool(self.entry.options.get(CONF_RECORDING, False)))
        self._next_vehicles = time.monotonic() + VEHICLES_INTERVAL
        self.supervisor.start()
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._async_tick, CHECK_INTERVAL))
        self.entry.async_on_unload(self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_shutdown))
        self.async_run(self._async_minute(), "check")

    async def _async_shutdown(self, _event: Event) -> None:
        """Close the connection when Home Assistant stops."""
        await self.async_stop()

    async def async_stop(self) -> None:
        """Close the connection and store everything."""
        if self._stopped:
            return
        self._stopped = True
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        await self.supervisor.async_stop()
        await self.recorder.async_stop()
        await self.storage.async_stop()

    # Records

    def _note_authentication(self, event: AuthRecord) -> None:
        """Record a sign-in."""
        if event.kind == "refresh" and event.result == "ok":
            self.budget.refreshed()
        self.records.note_authentication(event, self.budget)
        self.coordinator.async_update_listeners()

    def _note_refused_token(self, service: str, age: float) -> None:
        """Record a refused token."""
        self.records.note_refused_token(service, age, self.budget)

    # Connection

    @callback
    def _async_message(self, data: bytes) -> Inbound:
        """Take over a message of the connection."""
        inbound, message = parse(data)
        self._last_data = time.monotonic()
        self._values_time = time.time()
        self.recorder.record(message)
        for update in inbound.vehicles:
            if (vehicle := self.find(update.vin)) is not None:
                vehicle.async_apply(update.attributes, full=update.full, source=Source.PUSH)
                self.drives.note_message(vehicle.vehicle, full=update.full)
            elif self._is_new(update.vin):
                LOGGER.debug("Values of an unknown vehicle received")
                self._later("vehicles", VEHICLES_DELAY, self._async_load_vehicles)
        for command in inbound.commands:
            if (vehicle := self.find(command.vin)) is not None:
                vehicle.async_command_update(command)
        for vin, services in inbound.services.items():
            if (vehicle := self.find(vin)) is not None:
                vehicle.vehicle.update_services(services)
        if inbound.refresh is not None:
            self.refresh.note_state(inbound.refresh)
        if inbound.changed_capabilities is not None:
            vehicle = self.find(inbound.changed_capabilities)
            changed = [vehicle] if vehicle is not None else list(self.vehicles.values())
            self._later("capabilities", CAPABILITIES_DELAY, lambda: self._async_load_capabilities(changed))
        if inbound.vehicles_changed:
            self._later("vehicles", VEHICLES_DELAY, self._async_load_vehicles)
        # Last, because it has to know the position of the vehicles
        self.unknown_data.async_check_message(message)
        self._check_available()
        return inbound

    async def _async_pull(self) -> None:
        """Request the values of all vehicles."""
        refused: ApiError | None = None
        received = not self.vehicles
        for vehicle in list(self.vehicles.values()):
            try:
                message = await self.rest.async_get_status(vehicle.vin)
            except RequestError as err:
                # The service does not know every vehicle
                refused = err
                continue
            update = read_status(message, vehicle.vin)
            vehicle.async_apply(update.attributes, full=False, source=Source.PULL)
            self.drives.note_answer(vehicle.vin, update.attributes)
            self.unknown_data.async_check_status(vehicle.vehicle, message)
            received = True
        if not received and refused is not None:
            raise refused
        self._last_data = time.monotonic()
        self._check_available()

    def _vehicles_state(self) -> str:
        """Return what the vehicles do."""
        vehicles = [coordinator.vehicle for coordinator in self.vehicles.values()]
        fresh = time.time() - DRIVING_SILENCE
        if any(vehicle.is_driving and vehicle.has_sent_since(fresh) for vehicle in vehicles):
            return "driving"
        if not self.supervisor.is_connected and self.drives.is_moving:
            # The single requests do not contain the ignition
            return "driving"
        return "charging" if any(vehicle.is_charging for vehicle in vehicles) else "parked"

    @callback
    def _async_connection_changed(self) -> None:
        """Update the entities of the account."""
        self._check_available()
        async_update_issues(self)
        self.coordinator.async_update_listeners()

    @callback
    def _async_sign_in_required(self, _err: ApiError) -> None:
        """Ask the user to sign in again."""
        self.entry.async_start_reauth(self.hass)

    @property
    def is_available(self) -> bool:
        """Return whether the values are current. A parked vehicle can be silent for hours."""
        return self.supervisor.is_connected or time.monotonic() - self._last_data < UNAVAILABLE_AFTER

    @callback
    def _check_available(self) -> None:
        """Tell the entities and the log once if the values are not current any more, and once if they are again."""
        available = self.is_available
        if available == self._was_available:
            return
        self._was_available = available
        if available:
            LOGGER.info("Mercedes-Benz can be reached again")
        else:
            LOGGER.warning("No values from Mercedes-Benz for %s minutes", UNAVAILABLE_AFTER // 60)
        for vehicle in self.vehicles.values():
            vehicle.async_update_listeners()

    # Vehicles

    def find(self, vin: str) -> VehicleCoordinator | None:
        """Return the vehicle with an identifier."""
        return self.vehicles.get(self._identifiers.get(vin.upper(), ""))

    def _is_new(self, vin: str) -> bool:
        """Return whether values of a vehicle are a reason to request the vehicles again."""
        known = self._identifiers.get(vin.upper(), vin)
        return vin.upper() not in self.excluded and known not in self.unassigned and not self._other_vehicles

    @callback
    def async_listen_extended(self, listener: Callable[[VehicleCoordinator], None]) -> None:
        """Call the listener for each vehicle that is new or has new values or features."""
        self._extended.append(listener)
        for vehicle in self.vehicles.values():
            listener(vehicle)

    @callback
    def async_vehicle_extended(self, vehicle: VehicleCoordinator) -> None:
        """Add the entities for new values or features."""
        if vehicle.vin in self.vehicles:
            for listener in self._extended:
                listener(vehicle)

    async def _async_load_vehicles(self, *, initial: bool = False) -> None:
        """Compare the vehicles of the account with the known ones."""
        async with self._vehicles_lock:
            data = await self.rest.async_get_vehicles()
            if not isinstance(data, dict) or not isinstance(data.get("assignedVehicles"), list):
                raise TemporaryError("The service answered without vehicles", step="vehicles")
            found: dict[str, dict[str, Any]] = {}
            for vehicle in _listed_vehicles(data):
                if isinstance(vehicle, dict) and (vin := vehicle.get("vin") or vehicle.get("fin")):
                    found.setdefault(str(vin), vehicle)
            wanted = {vin: vehicle for vin, vehicle in found.items() if vin.upper() not in self.excluded}
            self._other_vehicles = len(wanted) != len(found)

            new = []
            for vin in set(found) & set(self.unassigned):
                self._assign_again(vin)
            for vin, details in wanted.items():
                if vin in self.vehicles:
                    self._describe(self.vehicles[vin].vehicle, details)
                elif self._provided_elsewhere(vin):
                    self._other_vehicles = True
                    LOGGER.warning(
                        "The vehicle %s is already provided by another account, it is skipped", mask_vin(vin)
                    )
                else:
                    vehicle = Vehicle(vin)
                    self._describe(vehicle, details)
                    new.append(VehicleCoordinator(self.hass, self.entry, self, vehicle))
            await self._async_load_capabilities(new)
            for coordinator in new:
                self._add_vehicle(coordinator, initial=initial)
            self._check_missing(set(found))
            if self._next_vehicles:
                # Otherwise somebody has asked for another comparison in the meantime
                self._next_vehicles = time.monotonic() + VEHICLES_INTERVAL
        if new and not initial:
            await self._async_pull()

    @staticmethod
    def _describe(vehicle: Vehicle, details: dict[str, Any]) -> None:
        """Take over the data of the account about a vehicle."""
        sales = details.get("salesRelatedInformation") or {}
        vehicle.plate = str(details.get("licensePlate") or "").strip()
        vehicle.model = str((sales.get("baumuster") or {}).get("baumusterDescription") or "").strip()
        vehicle.set_equipment(sales)
        vehicle.connectivity = str(details.get("vehicleConnectivity") or "")
        vehicle.is_owner = bool(details.get("isOwner"))
        vehicle.fin = str(details.get("fin") or "")

    def _provided_elsewhere(self, vin: str) -> bool:
        """Return whether another account already has the vehicle, or still has its entities."""
        return any(
            vin in entry.runtime_data.vehicles
            or ((lost := entry.runtime_data.unassigned.get(vin)) is not None and lost.coordinator is not None)
            for entry in self.hass.config_entries.async_loaded_entries(DOMAIN)
            if entry.entry_id != self.entry.entry_id
        )

    @callback
    def _add_vehicle(self, coordinator: VehicleCoordinator, *, initial: bool) -> None:
        """Add a vehicle with its entities."""
        vehicle = coordinator.vehicle
        self.vehicles[vehicle.vin] = coordinator
        for identifier in (vehicle.vin, vehicle.fin):
            if identifier:
                self._identifiers[identifier.upper()] = vehicle.vin
        if not initial:
            LOGGER.info("Vehicle %s added", mask_vin(vehicle.vin))
            self.async_vehicle_extended(coordinator)

    @callback
    def _check_missing(self, listed: set[str]) -> None:
        """Find the vehicles that two checks in a row did not list. Devices of an earlier run count as well."""
        devices = {
            identifier: device
            for device in dr.async_entries_for_config_entry(dr.async_get(self.hass), self.entry.entry_id)
            for domain, identifier in device.identifiers
            if domain == DOMAIN and identifier != self.entry.entry_id
        }
        for vin, device in devices.items():
            if vin.upper() in self.excluded:
                self._remove_vehicle(vin)
            elif vin in listed:
                # It can be left from the time before a restart
                async_delete_unassigned_issue(self.hass, self.entry.entry_id, device.id)
        missing = {
            vin
            for vin in set(devices) | set(self.vehicles)
            if vin not in listed and vin not in self.unassigned and vin.upper() not in self.excluded
        }
        for vin in missing & self._missing:
            LOGGER.warning("Vehicle %s does not belong to the account any more", mask_vin(vin))
            coordinator = self.vehicles.pop(vin, None)
            device_id = devices[vin].id if vin in devices else ""
            self.unassigned[vin] = Unassigned(device_id, dt_util.utcnow(), coordinator)
            if coordinator is not None:
                coordinator.async_update_listeners()
        self._missing = missing - self._missing
        async_update_issues(self)
        if self._missing:
            self._later("vehicles", CONFIRM_DELAY, self._async_load_vehicles)

    @callback
    def _assign_again(self, vin: str) -> None:
        """Go on with a vehicle that is back. Its entities still exist, unless it was missing at the start."""
        vehicle = self.unassigned.pop(vin)
        async_delete_unassigned_issue(self.hass, self.entry.entry_id, vehicle.device_id)
        if vehicle.coordinator is not None and vin.upper() not in self.excluded:
            LOGGER.info("Vehicle %s belongs to the account again", mask_vin(vin))
            self.vehicles[vin] = vehicle.coordinator
            vehicle.coordinator.async_update_listeners()

    @callback
    def async_delete_unassigned(self, vin: str) -> None:
        """Delete the device of an unassigned vehicle."""
        self._remove_vehicle(vin)
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            # Another account can have the vehicle and take over now
            entry.runtime_data.async_request_vehicles()

    @callback
    def async_request_vehicles(self) -> None:
        """Compare the vehicles with the next check."""
        self._next_vehicles = 0.0

    @callback
    def async_device_removed(self, vin: str) -> None:
        """Forget an unassigned vehicle whose device is gone."""
        if (vehicle := self.unassigned.pop(vin, None)) is not None:
            async_delete_unassigned_issue(self.hass, self.entry.entry_id, vehicle.device_id)
        self._identifiers = {name: known for name, known in self._identifiers.items() if known != vin}
        self.charging.remove(vin)

    @callback
    def _remove_vehicle(self, vin: str) -> None:
        """Remove a vehicle with its device and entities."""
        self.vehicles.pop(vin, None)
        self.async_device_removed(vin)
        registry = dr.async_get(self.hass)
        if (device := registry.async_get_device_by_identifier((DOMAIN, vin), self.entry.entry_id)) is not None:
            registry.async_remove_device(device.id)

    async def _async_load_capabilities(self, vehicles: Iterable[VehicleCoordinator]) -> None:
        """Request what the vehicles can do. Some vehicles have no such service."""
        for coordinator in vehicles:
            vehicle = coordinator.vehicle
            try:
                data = await self.rest.async_get_commands(vehicle.vin)
                if isinstance(data, dict) and isinstance(data.get("commands"), list):
                    vehicle.set_commands(data["commands"])
                data = await self.rest.async_get_capabilities(vehicle.vin)
                if isinstance(data, dict):
                    vehicle.info = data.get("vehicle") or vehicle.info
                    vehicle.set_capabilities(data.get("features") or {})
            except RequestError as err:
                LOGGER.debug("Capabilities of %s are not available: %s", mask_vin(vehicle.vin), err)
            except TemporaryError as err:
                if vehicle.vin not in self.vehicles:
                    raise
                LOGGER.debug("Capabilities of %s could not be updated: %s", mask_vin(vehicle.vin), err)
            coordinator.async_vehicle_changed()

    # Regular checks

    async def _async_tick(self, _now: datetime) -> None:
        """Run the checks of each minute."""
        self.async_run(self._async_minute(), "check")

    async def _async_minute(self) -> None:
        """Check what is due. If the last check is still running, it is repeated, because it may have missed something."""
        self._check_again = True
        if self._is_checking:
            return
        self._is_checking = True
        try:
            while self._check_again:
                self._check_again = False
                await self._async_check()
        finally:
            self._is_checking = False

    async def _async_check(self) -> None:
        """Check what is due."""
        self._check_available()
        async_update_issues(self)
        async_update_unknown_data(self.hass)
        if self.recorder.is_full:
            self._stop_recording()
        if time.monotonic() >= self._next_vehicles:
            # In case of an error the next try follows in an hour
            self._next_vehicles = time.monotonic() + 3600
            await self._async_load_vehicles()
        identifiers = {name: vin for name, vin in self._identifiers.items() if vin in self.vehicles}
        only_one = len(self.vehicles) == 1 and not self._other_vehicles and not self.unassigned
        if await self.charging.async_update(dt_util.utcnow(), identifiers, only_one=only_one):
            self.storage.async_state_changed()
            for vehicle in self.vehicles.values():
                self.async_vehicle_extended(vehicle)
                vehicle.async_update_listeners()
        for vehicle in list(self.vehicles.values()):
            await self._async_update_services(vehicle)
            await self._async_update_geofencing(vehicle)

    async def _async_update_services(self, coordinator: VehicleCoordinator) -> None:
        """Request the Mercedes me services once a day. Only the diagnostics show them, so an error is no problem."""
        vin = coordinator.vin
        if time.monotonic() < self._next_services.get(vin, 0.0):
            return
        self._next_services[vin] = time.monotonic() + SLOW_INTERVAL
        try:
            coordinator.vehicle.set_services(await self.rest.async_get_services(vin))
        except ApiError as err:
            LOGGER.debug("Services of %s are not available: %s", mask_vin(vin), err)

    async def _async_update_geofencing(self, coordinator: VehicleCoordinator) -> None:
        """Request the last event of a zone.

        A vehicle without events is asked every hour, one the service refuses once a day. A refusal for a
        vehicle with a known event can be a short problem, so it is asked again after an hour.
        """
        vin = coordinator.vin
        if time.monotonic() < self._next_geofencing.get(vin, 0.0):
            return
        self._next_geofencing[vin] = time.monotonic() + GEOFENCING_INTERVAL
        try:
            events = await self.rest.async_get_geofencing(vin)
        except RequestError:
            known = "geofencing_event" in coordinator.vehicle.attributes
            self._next_geofencing[vin] = time.monotonic() + (GEOFENCING_EMPTY_INTERVAL if known else SLOW_INTERVAL)
            return
        if not isinstance(events, list) or not events or not isinstance(events[-1], dict):
            self._empty_geofencing[vin] = self._empty_geofencing.get(vin, 0) + 1
            if self._empty_geofencing[vin] >= GEOFENCING_EMPTY_ANSWERS:
                self._next_geofencing[vin] = time.monotonic() + GEOFENCING_EMPTY_INTERVAL
            return
        self._empty_geofencing[vin] = 0
        event = events[-1]
        attributes = coordinator.vehicle.attributes
        fresh = {
            "geofencing_event": Attribute(event.get("type")),
            "geofencing_zone": Attribute((event.get("snapshot") or {}).get("name")),
        }
        if any(attributes.get(key) != value for key, value in fresh.items()):
            attributes.update(fresh)
            coordinator.async_vehicle_changed()

    @callback
    def _stop_recording(self) -> None:
        """Switch the recording off, because it is long enough."""
        LOGGER.info("The recording of messages has reached its limit and is switched off")
        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, CONF_RECORDING: False})

    # Tasks

    @callback
    def _later(self, name: str, delay: float, action: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Run something later. A second request in the meantime does not start it twice."""
        if name in self._timers or self._stopped:
            return

        @callback
        def _start(_now: datetime) -> None:
            """Start it."""
            self._timers.pop(name, None)
            self.async_run(action(), name)

        self._timers[name] = async_call_later(self.hass, delay, _start)

    @callback
    def async_run(self, action: Coroutine[Any, Any, None], name: str) -> None:
        """Run something in the background until the entry is unloaded."""
        self.entry.async_create_background_task(self.hass, self._guarded(action), f"{DOMAIN} {name}")

    async def _guarded(self, action: Coroutine[Any, Any, None]) -> None:
        """Run something that can fail. The next run follows anyway."""
        try:
            await action
        except AuthError as err:
            self.supervisor.sign_in_lost(err)
        except RateLimitedError as err:
            self.records.note_refusal(err.step or "request", err.retry_after)
            LOGGER.debug("A request was refused with HTTP 429: %s", err)
        except ApiError as err:
            LOGGER.debug("A request failed: %s", err)

    @callback
    def async_register_device(self) -> None:
        """Create the device of the account, the vehicles refer to it."""
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={(DOMAIN, self.entry.entry_id)},
            entry_type=dr.DeviceEntryType.SERVICE,
            name=self.entry.title,
            model=NAME,
        )
        self.device_id = device.id


async def async_environment(hass: HomeAssistant, entry: MercedesConfigEntry, account: Account | None) -> dict[str, Any]:
    """Return the environment of the records. It explains differences between two installations."""
    integration = await async_get_integration(hass, DOMAIN)
    return {
        "integration_version": str(integration.version),
        "home_assistant_version": HA_VERSION,
        "region": entry.data.get(CONF_REGION),
        "app_version": account.app_version.version if account is not None else None,
        "clock_offset": account.app_version.clock_offset if account is not None else None,
        "password_stored": CONF_PASSWORD in entry.data,
        "pause_hour": entry.options.get(CONF_PAUSE_HOUR, DEFAULT_PAUSE_HOUR),
        "pause_length": entry.options.get(CONF_PAUSE_LENGTH, DEFAULT_PAUSE_LENGTH),
        "vehicles": len(account.vehicles) if account is not None else None,
        "reference_active": any(
            other.state is ConfigEntryState.LOADED for other in hass.config_entries.async_entries(REFERENCE_DOMAIN)
        ),
    }


def _listed_vehicles(data: dict[str, Any]) -> Iterable[Any]:
    """Return the vehicles of the user and of the fleets."""
    for fleet in data.get("fleets") or []:
        if isinstance(fleet, dict):
            yield from fleet.get("bookedVehicles") or []
    yield from data["assignedVehicles"]
