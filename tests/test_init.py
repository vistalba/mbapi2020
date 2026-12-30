"""Setup, reload and removal of an entry, and the vehicles of an account."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
import time
from unittest.mock import patch

from google.protobuf.json_format import ParseDict
import pytest

from custom_components.mb_connect import account as account_module, async_remove_config_entry_device, async_unload_entry
from custom_components.mb_connect.api.attribute import Attribute
from custom_components.mb_connect.api.budget import Block
from custom_components.mb_connect.api.errors import AuthError, RequestError
from custom_components.mb_connect.api.messages import events
from custom_components.mb_connect.const import DOMAIN
from custom_components.mb_connect.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_REGION, CONF_USERNAME, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util

from .conftest import AddEntry, wait_for
from .server import VIN, MercedesServer, full_message

SECOND = "W1N0000000T000002"


async def test_setup_and_unload(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """An entry is set up with its entities and leaves nothing behind."""
    entry = await add_entry()
    assert entry.state is ConfigEntryState.LOADED
    assert server.handshakes == 1
    assert hass.states.get("sensor.zh_1_state_of_charge").state == "63"
    assert hass.states.get("sensor.account_connection_state").state == "connected"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    await wait_for(lambda: not server.sockets)
    assert hass.states.get("sensor.zh_1_state_of_charge").state == STATE_UNAVAILABLE


async def test_reloads_need_few_connections(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Reloading twenty times signs in once, and each reload opens at most one connection."""
    entry = await add_entry()
    for _ in range(20):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert server.requests["POST /ciam/auth/login/pass"] == 1
    assert server.handshakes <= 21
    assert entry.runtime_data.budget.used == 1


async def test_change_while_unloading(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A request that ends during the unload changes the session. It is stored, and no timer is left behind."""
    entry = await add_entry()
    account = entry.runtime_data
    storage = account.storage
    save = storage.async_save_records

    async def _save() -> None:
        """Change the session while the records are stored."""
        account.app_version.version = "9.9.9"
        storage.async_state_changed()
        await save()

    with patch.object(storage, "async_save_records", _save):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert not storage._timers
    assert (await storage.async_load_state() or {})["app_version"] == "9.9.9"


async def test_restart_with_start_gap(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """After quick reloads the connection waits a minute, but the values are there at once."""
    entry = await add_entry()
    with patch("custom_components.mb_connect.api.supervisor.START_GAP", 60):
        for _ in range(20):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert server.handshakes <= 5
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_keep_the_connection(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """New options are active without a new connection."""
    entry = await add_entry()
    hass.config_entries.async_update_entry(entry, options={"excluded_vehicles": [VIN], "pause_hour": 4})
    await hass.async_block_till_done()
    assert not entry.runtime_data.vehicles
    assert server.handshakes == 1
    assert dr.async_get(hass).async_get_device_by_identifier((DOMAIN, VIN), entry.entry_id) is None

    hass.config_entries.async_update_entry(entry, options={"pause_hour": 4})
    await wait_for(lambda: VIN in entry.runtime_data.vehicles)
    assert server.handshakes == 1


async def test_options_during_a_check(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """New options do not wait for the next minute if a check is running."""
    entry = await add_entry({"excluded_vehicles": [VIN]})
    account = entry.runtime_data
    await wait_for(lambda: not account._is_checking)
    release = asyncio.Event()

    async def _update(*_args: object, **_options: object) -> bool:
        """Take a while."""
        await release.wait()
        return False

    with patch.object(account.charging, "async_update", _update):
        check = hass.async_create_task(account._async_minute())
        await wait_for(lambda: account._is_checking)
        hass.config_entries.async_update_entry(entry, options={})
        await asyncio.sleep(0.05)
        assert not account.vehicles
        release.set()
        await check
    assert VIN in account.vehicles


async def test_remove_deletes_files(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Nothing is left on the disk after an entry was removed."""
    entry = await add_entry({"recording": True})
    await server.send(soc=64)
    await wait_for(lambda: hass.states.get("sensor.zh_1_state_of_charge").state == "64")
    await hass.config_entries.async_unload(entry.entry_id)

    def _files() -> list[Path]:
        """Return the files of the entry."""
        config = Path(hass.config.config_dir)
        return [
            path
            for path in config.rglob("*")
            if entry.entry_id in str(path) and path.is_file() and "custom_components" not in path.parts
        ]

    assert await hass.async_add_executor_job(_files)
    await hass.config_entries.async_remove(entry.entry_id)
    assert not await hass.async_add_executor_job(_files)


@pytest.mark.parametrize("status", [429, 503])
async def test_setup_is_repeated(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, status: int) -> None:
    """The setup is repeated later if the service is not available."""
    server.answers["/v2/vehicles"] = (status, {})
    with patch("custom_components.mb_connect.api.auth.RETRY_DELAY", 0):
        entry = await add_entry(connected=False)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_key == ("rate_limited" if status == 429 else "cannot_connect")
    assert not server.handshakes


async def test_setup_without_password(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Without a session and a password the user has to sign in."""
    entry = await add_entry(connected=False, **{CONF_PASSWORD: None})
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


async def test_setup_after_refused_connection(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A refused connection does not stop the setup, the values come with single requests."""
    server.handshake_status = 429
    entry = await add_entry(connected=False)
    account = entry.runtime_data
    await wait_for(lambda: account.records.blocks)
    assert entry.state is ConfigEntryState.LOADED
    assert account.records.blocks[0]["service"] == "websocket"


async def test_values_survive_a_restart(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The last values are there during a block, also those that single requests do not deliver."""
    entry = await add_entry()
    account = entry.runtime_data
    now = dt_util.now()
    vehicle = account.vehicles[VIN].vehicle
    vehicle.attributes["endofchargetime"] = Attribute(now)
    before = dict(vehicle.attributes)
    states = {state.entity_id: state.state for state in hass.states.async_all() if "zh_1" in state.entity_id}
    assert await hass.config_entries.async_unload(entry.entry_id)

    server.handshake_status = 429
    server.answers["vehicleattributes"] = (503, {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    account = entry.runtime_data
    await wait_for(lambda: account.records.blocks)
    vehicle = account.vehicles[VIN].vehicle
    assert vehicle.attributes == before
    assert vehicle.is_complete
    assert not vehicle.full_updates
    assert (
        hass.states.get("switch.zh_1_pre_entry_climate_control").state
        == states["switch.zh_1_pre_entry_climate_control"]
        != "unknown"
    )
    lost = {name for name, state in states.items() if state != "unknown" and hass.states.get(name).state == "unknown"}
    assert not lost


@pytest.mark.parametrize("damage", ["old", "no time", "vehicle", "missing"])
async def test_stored_values_not_usable(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, damage: str
) -> None:
    """Old or damaged values are left out, and the integration starts."""
    entry = await add_entry()
    storage = entry.runtime_data.storage
    assert await hass.config_entries.async_unload(entry.entry_id)
    data = await storage.async_load_values()
    if damage == "old":
        data["time"] -= 25 * 3600
    elif damage == "no time":
        del data["time"]
    elif damage == "vehicle":
        data["vehicles"][VIN] = {"attributes": {"doorlockstatusvehicle": 1}}
    else:
        data["vehicles"] = {}
    await storage._values.async_save(data)
    server.handshake_status = 429
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.records.blocks)
    assert not entry.runtime_data.vehicles[VIN].vehicle.is_complete


async def test_new_vehicle(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A new vehicle appears, and its device cannot be deleted."""
    entry = await add_entry()
    account = entry.runtime_data
    server.vehicles[SECOND] = dict(server.vehicles[VIN])
    await account._async_load_vehicles()
    await hass.async_block_till_done()
    assert set(account.vehicles) == {VIN, SECOND}
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, SECOND), entry.entry_id)
    assert device is not None
    assert not await async_remove_config_entry_device(hass, entry, device)


async def test_vehicle_of_another_account(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """A vehicle that belongs to two accounts is provided once."""
    await add_entry()
    second = await add_entry(connected=False, **{CONF_USERNAME: "other@example.com"})
    assert second.state is ConfigEntryState.LOADED
    assert not second.runtime_data.vehicles
    assert "already provided by another account" in caplog.text
    assert VIN not in caplog.text


async def test_unavailable_after_half_an_hour(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """The entities stay available during a short problem. The log mentions a long one once."""
    entry = await add_entry()
    account = entry.runtime_data
    server.handshake_status = 503
    server.answers["vehicleattributes"] = (503, {})
    await server.drop()
    await wait_for(lambda: not account.supervisor.is_connected)
    account._check_available()
    assert hass.states.get("sensor.zh_1_state_of_charge").state == "63"

    account._last_data = time.monotonic() - 31 * 60
    account._check_available()
    account._check_available()
    assert hass.states.get("sensor.zh_1_state_of_charge").state == STATE_UNAVAILABLE
    assert caplog.text.count("No values from Mercedes-Benz") == 1

    account._last_data = time.monotonic()
    account._check_available()
    assert hass.states.get("sensor.zh_1_state_of_charge").state == "63"
    assert caplog.text.count("can be reached again") == 1


async def test_repair_issues(hass: HomeAssistant, add_entry: AddEntry) -> None:
    """Issues appear for long problems and disappear with them."""
    entry = await add_entry()
    account = entry.runtime_data

    def _issues() -> set[str | None]:
        """Return the active issues of the integration."""
        return {issue.translation_key for issue in ir.async_get(hass).issues.values() if issue.domain == DOMAIN}

    assert not _issues()
    account.budget.state.failed_renewals = 3
    account.budget.state.block = Block(start=time.time() - timedelta(days=2).total_seconds())
    account._async_connection_changed()
    assert _issues() == {"long_block", "renewals_fail"}
    account.budget.state.failed_renewals = 0
    account.budget.state.block = None
    account._async_connection_changed()
    assert not _issues()


@pytest.mark.parametrize("content", ['{"budget": 7, "token": 5}', '{"budget": 7, "hourly": {"x": 5}}'])
async def test_broken_storage(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, caplog: pytest.LogCaptureFixture, content: str
) -> None:
    """A damaged file does not stop the integration. An hour counts as used, because nobody knows better."""
    entry = await add_entry()
    await hass.config_entries.async_unload(entry.entry_id)

    def _damage() -> None:
        """Write nonsense."""
        for path in Path(hass.config.path(".storage")).glob(f"{DOMAIN}*"):
            path.write_text(f'{{"version": 1, "minor_version": 1, "key": "x", "data": {content}}}')

    await hass.async_add_executor_job(_damage)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert "could not be read" in caplog.text
    assert entry.runtime_data.budget.used == 1


async def test_changed_capabilities(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A vehicle that learns something gets the entities for it."""
    server.command_names.remove("DOORS_LOCK")
    entry = await add_entry()
    assert hass.states.get("lock.zh_1_lock") is None
    server.command_names.append("DOORS_LOCK")
    account = entry.runtime_data
    await account._async_load_capabilities(account.vehicles.values())
    await hass.async_block_till_done()
    assert hass.states.get("lock.zh_1_lock").state == "locked"


async def test_geofencing(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The last event of a zone is shown."""
    server.geofencing = [{"type": "ENTER", "snapshot": {"name": "Home"}}]
    entry = await add_entry()
    await wait_for(lambda: entry.runtime_data.vehicles[VIN].vehicle.value("geofencing_event") == "ENTER")
    await hass.async_block_till_done()
    assert [state for state in hass.states.async_all("sensor") if state.entity_id.startswith("sensor.zh_1_geofenc")]


async def test_geofencing_is_asked_again(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Without an event the next request follows in an hour, after a refusal the next day."""
    account = (await add_entry()).runtime_data
    (vehicle,) = account.vehicles.values()
    await wait_for(lambda: not account._is_checking)

    async def _wait() -> float:
        """Ask once and return the time until the next request."""
        account._next_geofencing.clear()
        await account._async_update_geofencing(vehicle)
        return round((account._next_geofencing[VIN] - time.monotonic()) / 60)

    account._empty_geofencing.clear()
    assert [await _wait() for _ in range(3)] == [5, 5, 60]
    server.answers["/violations"] = (403, {})
    assert await _wait() == 24 * 60
    del server.answers["/violations"]
    server.geofencing = [{"type": "ENTER", "snapshot": {"name": "Home"}}]
    assert await _wait() == 5
    server.answers["/violations"] = (403, {})
    assert await _wait() == 60


async def test_mercedes_me_services(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The diagnostics list the services with their current status."""
    entry = await add_entry()
    account = entry.runtime_data
    vehicle = account.vehicles[VIN].vehicle
    await wait_for(lambda: vehicle.services)
    updates = {vin: {"vin": vin, "updates": {882: 2}} for vin in (VIN, "W1N0000000T000009")}
    content = {"service_status_updates": {"sequence_number": 5, "updates": updates}}
    await server.sockets[0].send_bytes(ParseDict(content, events.PushMessage()).SerializeToString())
    await wait_for(lambda: vehicle.services[882].status == "INACTIVE")
    await wait_for(lambda: "acknowledge_service_status_updates_by_vin" in str(server.received))
    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["vehicles"][0]["services"] == [
        {
            "id": 882,
            "title": "Test service",
            "group": "SAFETY",
            "status": "INACTIVE",
            "rights": ["READ"],
            "license_expiry": "2027-10-04",
            "license_expires_soon": False,
        }
    ]
    # A refusal changes nothing, and nobody has to sign in again
    server.answers["/services"] = (401, {})
    account._next_services.clear()
    await account._async_update_services(account.vehicles[VIN])
    assert vehicle.services
    assert not hass.config_entries.flow.async_progress()


@pytest.mark.parametrize("region", ["north_america", "asia_pacific"])
async def test_other_regions(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, region: str) -> None:
    """The other regions with a password work the same way."""
    entry = await add_entry(**{CONF_REGION: region})
    assert entry.state is ConfigEntryState.LOADED
    assert (
        server.headers["/v2/ws"]["X-ApplicationName"]
        == {
            "north_america": "mycar-store-us",
            "asia_pacific": "mycar-store-ap",
        }[region]
    )


async def test_app_identity(server: MercedesServer, add_entry: AddEntry) -> None:
    """The requests look like the ones of the current app."""
    await add_entry()
    headers = server.headers["/v2/vehicles"]
    assert headers["ris-application-version"] == "1.74.0 (3546)"
    assert headers["ris-sdk-version"] == "4.22.3"
    assert headers["ris-os-version"] == "27.3.1"
    assert server.headers["/v2/ws"]["ris-application-version"] == "1.74.0"


def test_intervals() -> None:
    """The regular checks are rare enough."""
    assert timedelta(minutes=1) <= account_module.CHECK_INTERVAL
    assert account_module.VEHICLES_INTERVAL >= 3600


async def test_lost_session_with_password(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A session that is lost while Home Assistant was off is replaced, unless there were too many logins."""
    entry = await add_entry()
    await hass.config_entries.async_unload(entry.entry_id)
    server.tokens.clear()
    server.lifetime = 7200
    with patch("custom_components.mb_connect.api.auth.Token.is_valid", False):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert server.requests["POST /ciam/auth/login/pass"] == 2

    await hass.config_entries.async_unload(entry.entry_id)
    server.tokens.clear()
    with (
        patch("custom_components.mb_connect.api.auth.Token.is_valid", False),
        patch("custom_components.mb_connect.api.budget.Budget.can_login", return_value=False),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert server.requests["POST /ciam/auth/login/pass"] == 2


async def test_login_refused_at_the_start(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """HTTP 429 at the login is not repeated at once."""
    server.answers["login/pass"] = (429, {})
    entry = await add_entry(connected=False)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert server.requests["POST /ciam/auth/login/pass"] == 1


async def test_new_entry_after_an_old_one(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Without vehicles at the start they appear later."""
    vehicles, server.vehicles = server.vehicles, {}
    entry = await add_entry()
    account = entry.runtime_data
    assert not account.vehicles
    server.vehicles = vehicles
    with patch.object(account_module, "VEHICLES_DELAY", 0), patch.object(account_module, "CAPABILITIES_DELAY", 0):
        await server.send(soc=50)
        await wait_for(lambda: VIN in account.vehicles)
        # Single requests bring the values, because the connection sends only changes from now on
        await wait_for(lambda: server.requests[f"GET /v1/vehicle/{VIN}/vehicleattributes"])


async def test_service_messages(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Mercedes-Benz tells when the vehicles or their abilities change."""
    entry = await add_entry()
    before = server.requests.copy()
    with patch.object(account_module, "VEHICLES_DELAY", 0), patch.object(account_module, "CAPABILITIES_DELAY", 0):
        for content in (
            {"command_capabilities_update": {"sequence_number": 1, "fin_or_vin": VIN}},
            {"command_capabilities_update": {"sequence_number": 2, "fin_or_vin": "unknown"}},
            {"user_vehicle_auth_changed_update": {"sequence_number": 3}},
        ):
            await server.sockets[0].send_bytes(ParseDict(content, events.PushMessage()).SerializeToString())
        await wait_for(lambda: server.requests["GET /v2/vehicles"] > before["GET /v2/vehicles"])
        path = f"GET /v1/vehicle/{VIN}/capabilities"
        await wait_for(lambda: server.requests[path] > before[path])
    await wait_for(lambda: "acknowledge_user_vehicle_auth_changed_update" in str(server.received))
    # Problems with these requests change nothing
    server.answers |= {"/capabilities": (500, {}), "/violations": (500, {})}
    account = entry.runtime_data
    await account._async_load_capabilities(account.vehicles.values())
    server.answers["/capabilities"] = (404, {})
    await account._async_load_capabilities(account.vehicles.values())
    account._next_geofencing.clear()
    await account._guarded(account._async_check())
    for status, answer in ((429, {}), (200, "x"), (404, {})):
        server.answers["/violations"] = (status, answer)
        account._next_geofencing.clear()
        await account._guarded(account._async_check())
    assert account.records.refusals[-1]["service"] == "geofencing"
    server.answers["/v2/vehicles"] = (200, {})
    account._next_vehicles = 0
    await account._guarded(account._async_check())
    assert VIN in account.vehicles


async def test_vehicle_unknown_to_the_service(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A vehicle the pull service does not know still gets its values over the connection."""
    server.answers["vehicleattributes"] = (404, {})
    entry = await add_entry()
    assert hass.states.get("sensor.zh_1_state_of_charge").state == "63"
    with pytest.raises(RequestError):
        await entry.runtime_data._async_pull()
    entry.runtime_data.vehicles[VIN].vehicle.attributes["ignitionstate"] = Attribute(4)
    assert entry.runtime_data._vehicles_state() == "driving"
    # A vehicle that has stopped sending does not count
    with patch.object(account_module, "DRIVING_SILENCE", -60):
        assert entry.runtime_data._vehicles_state() == "parked"


async def test_platform_failure(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A failed setup of the entities closes everything."""
    with patch.object(hass.config_entries, "async_forward_entry_setups", side_effect=ConfigEntryNotReady):
        entry = await add_entry(connected=False)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not server.handshakes


async def test_failed_unload(hass: HomeAssistant, add_entry: AddEntry) -> None:
    """The connection stays if the entities cannot be removed."""
    entry = await add_entry()
    with patch.object(hass.config_entries, "async_unload_platforms", return_value=False):
        assert not await async_unload_entry(hass, entry)
    assert entry.runtime_data.supervisor.is_connected


async def test_stop(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The connection is closed when Home Assistant stops."""
    await add_entry()
    hass.bus.async_fire("homeassistant_stop")
    await hass.async_block_till_done()
    await wait_for(lambda: not server.sockets)


async def test_reauth_during_operation(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The user is asked to sign in when the session is lost for good."""
    entry = await add_entry()
    account = entry.runtime_data
    # The connection does not need the session, so the new login comes with the next one
    await account._guarded(_fail(AuthError("x")))
    assert account.supervisor.is_connected
    await server.drop()
    await wait_for(lambda: server.requests["POST /ciam/auth/login/pass"] == 2)
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_reauth_without_password(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Without a password the user is asked to sign in."""
    entry = await add_entry()
    account = entry.runtime_data
    account.supervisor._credentials = None
    account.supervisor.sign_in_lost(AuthError("x"))
    await server.drop()
    await wait_for(lambda: hass.config_entries.flow.async_progress_by_handler(DOMAIN))
    assert hass.states.get("sensor.account_connection_state").state == "sign_in_required"


async def _fail(err: Exception) -> None:
    """Fail."""
    raise err


async def test_load(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Two accounts with ten vehicles each and a thousand messages do not slow down Home Assistant."""
    vehicles = {f"W1N0000000T{number:06d}": dict(server.vehicles[VIN]) for number in range(100, 120)}
    server.vehicles = dict(list(vehicles.items())[:10])
    first = await add_entry()
    server.vehicles = dict(list(vehicles.items())[10:])
    second = await add_entry(**{CONF_USERNAME: "other@example.com"})
    assert len(first.runtime_data.vehicles) == len(second.runtime_data.vehicles) == 10

    durations = []
    for number in range(1000):
        account = (first, second)[number % 2].runtime_data
        vin = list(account.vehicles)[number % 10]
        values = {"soc": {"int_value": number % 100}, "odo": {"int_value": number, "display_value": str(number)}}
        message = full_message(vin, values, full=False)
        start = time.perf_counter()
        account._async_message(message)
        durations.append(time.perf_counter() - start)
    await hass.async_block_till_done()
    assert sorted(durations)[950] < 0.5
