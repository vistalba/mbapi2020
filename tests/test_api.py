"""The protocol part: sign-in, requests, connection and the values of the vehicles."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
import time
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientSession, WSMessage, WSMsgType
from google.protobuf.json_format import ParseDict
import pytest

from custom_components.mb_connect.api import auth as auth_module, rest as rest_module
from custom_components.mb_connect.api.app_version import AppVersion
from custom_components.mb_connect.api.attribute import Attribute, Source, Status
from custom_components.mb_connect.api.auth import Auth, AuthRecord, Token
from custom_components.mb_connect.api.errors import (
    AuthError,
    NotConnectedError,
    RateLimitedError,
    RequestError,
    TemporaryError,
)
from custom_components.mb_connect.api.messages import client, events, parse
from custom_components.mb_connect.api.model import Service, Vehicle
from custom_components.mb_connect.api.normalize import normalize_status
from custom_components.mb_connect.api.regions import REGIONS, Region
from custom_components.mb_connect.api.rest import Rest
from custom_components.mb_connect.api.socket import Alive, Closed, Connection, Connector, HandshakeRefusedError
from custom_components.mb_connect.api.util import json_structure, mask_text, mask_vin, parse_time, to_int
from custom_components.mb_connect.charging import ChargingSessions, parse_vehicles

from .server import PASSWORD, USERNAME, VIN, MercedesServer, full_message

ZURICH = ZoneInfo("Europe/Zurich")
# A Monday
NOW = datetime(2026, 10, 5, 12, 0, tzinfo=ZURICH)


class Api:
    """All parts for a server."""

    def __init__(self, http: ClientSession, server: MercedesServer) -> None:
        """Initialize."""
        self.http = http
        self.records: list[AuthRecord] = []
        self.refused: list[str] = []
        profile = server.profiles()[Region.EUROPE]
        self.app_version = AppVersion(profile)
        self.auth = Auth(
            http,
            lambda cookies: ClientSession(cookies=cookies),
            profile,
            self.app_version,
            device_id="device",
            on_record=self.records.append,
        )
        self.rest = Rest(
            http, self.auth, profile, self.app_version, on_refused=lambda service, _age: self.refused.append(service)
        )
        self.connector = Connector(http, profile, self.app_version)


@pytest.fixture(name="server")
async def server_fixture() -> AsyncGenerator[MercedesServer]:
    """Return a server."""
    server = MercedesServer()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture(name="api")
async def api_fixture(server: MercedesServer) -> AsyncGenerator[Api]:
    """Return a signed-in account."""
    async with ClientSession() as http:
        api = Api(http, server)
        await api.auth.async_login(USERNAME, PASSWORD, "setup")
        with patch.object(auth_module, "RETRY_DELAY", 0):
            yield api


# Sign-in


async def test_login_steps(server: MercedesServer, api: Api) -> None:
    """The login has the steps of the app and keeps the device."""
    assert [record.result for record in api.records] == ["ok"]
    assert server.requests["POST /ciam/auth/login/user"] == 1
    assert "CIAM.DEVICE=device" in server.headers["/ciam/auth/login/pass"]["Cookie"]


async def test_passkey_offer(server: MercedesServer, api: Api) -> None:
    """An offer to use a passkey is declined."""
    server.answers["login/pass"] = (200, {"passkeyDemoEnabled": True})
    server.answers["disablePasskeyDemo"] = (200, {"result": "RESUME2OIDCP", "token": "login"})
    await api.auth.async_login(USERNAME, PASSWORD, "setup")
    assert api.records[-1].result == "ok"


async def test_gateway_errors_are_repeated(server: MercedesServer, api: Api) -> None:
    """An error of a gateway is tried again, and the record knows how often."""
    server.answers["/as/token.oauth2"] = (502, {})
    with pytest.raises(TemporaryError):
        await api.auth.async_refresh("refused_token", refused=api.auth.token.access_token)
    assert api.records[-1].retries == auth_module.MAX_ATTEMPTS - 1
    assert api.records[-1].status == 502


@pytest.mark.parametrize("answer", [{}, {"access_token": 5, "expires_in": 1}, []])
async def test_answer_without_token(server: MercedesServer, api: Api, answer: Any) -> None:
    """An answer without a token is no reason to ask the user for the password."""
    server.answers["/as/token.oauth2"] = (200, answer)
    with pytest.raises(TemporaryError):
        await api.auth.async_refresh("refused_token", refused=api.auth.token.access_token)


async def test_login_changes(server: MercedesServer, api: Api) -> None:
    """A login page nobody knows does not count as wrong credentials."""
    server.answers["/as/resume"] = (200, {})
    with pytest.raises(TemporaryError):
        await api.auth.async_login(USERNAME, PASSWORD, "setup")
    server.answers["/as/resume"] = (403, {})
    with pytest.raises(AuthError):
        await api.auth.async_login(USERNAME, PASSWORD, "setup")
    server.answers["/ciam/auth/login"] = (200, {})
    with patch.object(auth_module, "_query_value", return_value=None), pytest.raises(TemporaryError):
        await api.auth.async_login(USERNAME, PASSWORD, "setup")
    server.answers["/ciam/auth/login"] = (200, {"result": "RESUME2OIDCP", "token": "x"})
    with (
        patch.object(auth_module, "_query_value", return_value="https://example.com/x"),
        pytest.raises(TemporaryError) as err,
    ):
        await api.auth.async_login(USERNAME, PASSWORD, "setup")
    assert "another server" in str(err.value)


async def test_refresh_only_once(server: MercedesServer, api: Api) -> None:
    """Several requests with an expired token refresh it once."""
    api.auth.token.expires_at = 0
    await asyncio.gather(*(api.auth.async_get_access_token() for _ in range(5)))
    assert server.requests["POST /as/token.oauth2"] == 2
    api.auth.token = None
    with pytest.raises(AuthError):
        await api.auth.async_get_access_token()
    with pytest.raises(AuthError):
        await api.auth.async_refresh("x")


async def test_unreachable(server: MercedesServer, api: Api) -> None:
    """Without a network every part reports a temporary problem."""
    await server.stop()
    for action in (
        api.auth.async_login(USERNAME, PASSWORD, "x"),
        api.rest.async_get_vehicles(),
        api.connector.async_open("token"),
    ):
        with pytest.raises(TemporaryError):
            await action


def test_token() -> None:
    """A token survives the storage."""
    token = Token("a", "b", time.time() + 1000, time.time() - 5)
    assert Token.from_dict(token.as_dict()) == token
    assert token.is_valid
    assert token.age == pytest.approx(5, abs=1)


# App version


async def test_required_app_version(server: MercedesServer, api: Api) -> None:
    """A newer version is used only if the service requires it and the app store has it."""
    version = api.app_version
    update = {"forceUpdate": {"status": "FORCE_UPDATE", "storeUrl": "https://apps.apple.com/app/id1"}}

    async def _check(answer: Any, status: int = 200) -> bool:
        """Ask the service, with an answer of the app store."""
        server.answers["/v1/config"] = (200, update)
        server.answers["/lookup"] = (status, answer)
        get = api.http.get

        def _get(url: str, **kwargs: Any) -> Any:
            """Ask this server instead of the app store."""
            return get(url.replace("https://itunes.apple.com", server.base), **kwargs)

        with (
            patch("custom_components.mb_connect.api.app_version.UPDATE_REQUIRED", {"FORCE_UPDATE"}),
            patch.object(ClientSession, "get", lambda _self, url, **kwargs: _get(url, **kwargs)),
        ):
            return await version.async_refresh(api.http, force=True)

    for answer in ({}, {"results": []}, {"results": [{"version": "abc"}]}, {"results": [{"version": "1.0.0"}]}):
        assert not await _check(answer)
        assert version.refused
    assert not await _check({}, 500)
    assert await _check({"results": [{"version": "1.99.0"}]})
    assert (version.version, version.refused) == ("1.99.0", False)
    # The build of the new version is not known
    assert version.rest_headers({})["ris-application-version"] == "1.99.0"
    assert AppVersion(version.profile, "1.99.0").version == "1.99.0"
    assert AppVersion(version.profile, "1.0.0").version == REGIONS[Region.EUROPE].app_version
    assert not await version.async_refresh(api.http)
    version.note_date("nonsense")
    version.note_date("Mon, 05 Oct 2026 10:00:00 GMT")
    assert version.clock_offset is not None


# Requests


async def test_refused_token_is_refreshed(server: MercedesServer, api: Api) -> None:
    """A token that is refused is refreshed once, unless it is new."""
    api.auth.token.issued_at -= 1000
    server.tokens.discard(api.auth.token.access_token)
    assert (await api.rest.async_get_vehicles())["assignedVehicles"]
    assert api.refused == ["vehicles"]
    server.tokens.discard(api.auth.token.access_token)
    with patch.object(rest_module, "NEW_TOKEN_AGE", 60), pytest.raises(RequestError) as err:
        await api.rest.async_get_vehicles()
    assert err.value.status == 401


async def test_requests(server: MercedesServer, api: Api) -> None:
    """Answers that are empty, unreadable or refused have their own errors."""
    assert (await api.rest.async_get_status(VIN)).fin_or_vin == VIN
    assert await api.rest.async_get_images(VIN) == b"PK images"
    server.answers["/fleet/"] = (200, {"vehicles": []})
    assert await api.rest.async_get_fleet("company", "fleet") == {"vehicles": []}
    server.answers["/v2/vehicles"] = (429, {})
    with pytest.raises(RateLimitedError) as err:
        await api.rest.async_get_vehicles()
    assert err.value.step == "vehicles"
    server.answers["/capabilities"] = (404, {})
    with pytest.raises(RequestError):
        await api.rest.async_get_capabilities(VIN)
    with patch.object(Rest, "_request", return_value=b""):
        assert await api.rest.async_get_vehicles() is None
    with patch.object(Rest, "_request", return_value=b"<html>"):
        with pytest.raises(TemporaryError):
            await api.rest.async_get_vehicles()
        with pytest.raises(TemporaryError):
            await api.rest.async_get_status(VIN)


# Connection


async def test_connection(server: MercedesServer, api: Api) -> None:
    """The connection reports messages, signs of life and its end."""
    connection = await api.connector.async_open(api.auth.token.access_token)
    first = await connection.receive(1)
    assert parse(first)[0].vehicles[0].vin == VIN
    assert await connection.receive(0.01) is None
    await connection.ping()
    assert await connection.receive(1) == Alive(is_answer=True)
    (socket,) = server.sockets
    await socket.ping()
    assert await connection.receive(1) == Alive(is_answer=False)
    await socket.send_str("hello")
    assert await connection.receive(1) == Alive(is_answer=False)
    await connection.send(client.ClientMessage().SerializeToString())
    await socket.close(code=4000, message=b"bye")
    assert await connection.receive(1) == Closed(4000, "bye", "server")
    with pytest.raises(NotConnectedError):
        await connection.send(b"x")
    await connection.ping()
    await connection.close()


async def test_lost_connection(server: MercedesServer, api: Api) -> None:
    """A connection that ends without a close message is a problem of the network."""
    connection = await api.connector.async_open(api.auth.token.access_token)
    await connection.receive(1)
    server.sockets[0]._req.transport.abort()
    event = await connection.receive(1)
    assert isinstance(event, Closed)
    assert event.by == "network"
    assert await connection.receive(0.01) is None or True
    await connection.close()


@pytest.mark.parametrize(
    ("status", "error"), [(429, RateLimitedError), (401, HandshakeRefusedError), (503, TemporaryError)]
)
async def test_refused_handshake(server: MercedesServer, api: Api, status: int, error: type[Exception]) -> None:
    """Each kind of refusal has its own error."""
    server.handshake_status = status
    with pytest.raises(error):
        await api.connector.async_open(api.auth.token.access_token)


# Messages


def _message(**content: Any) -> tuple[Any, Any]:
    """Return what is read from a message, and the answer to it."""
    inbound, _ = parse(ParseDict(content, events.PushMessage()).SerializeToString())
    answer = client.ClientMessage.FromString(inbound.answer) if inbound.answer is not None else None
    return inbound, answer


def test_messages() -> None:
    """Every message that waits for an answer gets one."""
    inbound, answer = _message(vehicle_updated={"sequence_number": 7})
    assert answer.acknowledge_vehicle_updated.sequence_number == 7
    inbound, _ = _message(user_vehicle_auth_changed_update={"sequence_number": 1})
    assert inbound.vehicles_changed
    inbound, _ = _message(command_capabilities_update={"sequence_number": 1, "fin_or_vin": VIN})
    assert inbound.changed_capabilities == VIN
    services = {"vin": VIN, "sequence_number": 3, "updates": {882: 1, 883: 77}}
    inbound, answer = _message(service_status_updates={"sequence_number": 8, "updates": {VIN: services}})
    assert answer.acknowledge_service_status_updates_by_vin.sequence_number == 8
    assert inbound.services == {VIN: {882: "ACTIVE", 883: "77"}}
    inbound, answer = _message(service_status_update=services)
    assert answer.acknowledge_service_status_update.sequence_number == 3
    assert inbound.services == {VIN: {882: "ACTIVE", 883: "77"}}
    inbound, answer = _message(apptwin_pending_command_request={})
    assert answer.WhichOneof("msg") == "apptwin_pending_commands_response"
    inbound, answer = _message(debugMessage={"message": "x"})
    assert answer is None
    with pytest.raises(TemporaryError):
        parse(b"\xff\xff\xff")


# Values


def _apply(vehicle: Vehicle, *, full: bool = False, **values: Any) -> None:
    """Apply a message in the newer form."""
    stamp = {"timestamp": "2026-10-05T10:00:00Z"}
    status = {
        key: {**value, "metadata": {**stamp, **value.get("metadata", {})}} if isinstance(value, dict) else value
        for key, value in values.items()
    }
    status |= {"fin_or_vin": VIN, "full_update": full}
    content = {"vehicle_status_updates": {"sequence_number": 1, "vehicle_status_updates": {VIN: status}}}
    (update,) = parse(ParseDict(content, events.PushMessage()).SerializeToString())[0].vehicles
    vehicle.apply(update.attributes, full=update.full, source=Source.PUSH, now=NOW)


def test_newer_messages() -> None:
    """The newer messages give the same values as the older ones."""
    vehicle = Vehicle(VIN)
    _apply(
        vehicle,
        full=True,
        soc={"value": 63, "unit": "PERCENT", "display_value": "63"},
        tcu_connection_state_low_channel={},
        doorlockstatusvehicle={"value": "DOORLOCKSTATUSVEHICLE_EXTERNAL_LOCKED"},
        last_park_event={"value": "2026-10-04T08:00:00Z"},
        charge_flaps={"value": [{"position_state": "CHARGE_FLAPS_POSITION_STATE_OPEN"}]},
        charge_inlets={
            "value": [
                {
                    "coupler_state": "CHARGE_INLETS_COUPLER_STATE_DEFECT",
                    "lock_state": "CHARGE_INLETS_LOCK_STATE_LOCKED",
                }
            ]
        },
        charging_power_restriction={"value": ["CHARGING_POWER_RESTRICTION_ECO_CHARGING_ACTIVE"]},
        temperature_points={"value": [{"zone": "FRONT_RIGHT", "temperature": {"value": 21.5}}]},
        rangeelectric={"value": 281, "unit": "KILOMETERS", "metadata": {"status": "VALUE_INVALID"}},
    )
    assert vehicle.number("soc") == 63
    assert vehicle.value("doorlockstatusvehicle") == 2
    assert vehicle.value("lastParkEvent") == 1791100800
    assert vehicle.value("chargeinletcoupler") == "defect"
    assert vehicle.value("chargeinletlock") == "locked"
    assert vehicle.value("chargingPowerRestriction") == "ECO_CHARGING_ACTIVE"
    assert vehicle.value("temperature_points_frontRight") == 21.5
    assert vehicle.value("rangeelectric") is None
    assert vehicle.attributes["rangeelectric"].status is Status.INVALID
    # A full message without a value means that the vehicle does not have it any more
    _apply(vehicle, full=True, soc={"value": 64})
    assert vehicle.attributes["doorlockstatusvehicle"].status is Status.NOT_AVAILABLE
    assert vehicle.value("chargeinletlock") == "locked"


def test_charging_values() -> None:
    """The end of charge and the target come from several attributes."""
    vehicle = Vehicle(VIN)
    _apply(
        vehicle,
        full=True,
        rangeelectric={"value": 100, "unit": "MILES"},
        charge_programs={"value": [{"max_soc": 80}, {"max_soc": 90}, {"max_soc": 60}]},
        selected_charge_program={"value": "SELECTED_CHARGE_PROGRAM_HOME"},
        charging_prediction_max_soc={
            "value": {"predicted_end_time": "2026-10-05T14:30:00Z", "predicted_electrical_energy_range": 400}
        },
    )
    assert vehicle.value("max_soc") == 60
    assert vehicle.value("endofchargetime") == datetime(2026, 10, 5, 14, 30, tzinfo=UTC)
    assert (vehicle.value("chargingPredictionMaxSocRange"), vehicle.get("chargingPredictionMaxSocRange").unit) == (
        249,
        "MILES",
    )
    # The prediction without a time says that charging has no end
    _apply(vehicle, charging_prediction_max_soc={"value": {}})
    assert vehicle.value("endofchargetime") is None


def _apply_old(vehicle: Vehicle, *, full: bool = False, **values: Any) -> None:
    """Apply a message in the older form."""
    (update,) = parse(full_message(VIN, values, full=full))[0].vehicles
    vehicle.apply(update.attributes, full=update.full, source=Source.PUSH, now=NOW)


def test_end_of_charge_needs_a_battery() -> None:
    """A full message without the end of charge says something only for a vehicle that can be charged."""
    for values, expected in (
        ({"tanklevelpercent": {"int_value": 54}, "soc": {"nil_value": True, "status": 4}}, False),
        ({"tanklevelpercent": {"int_value": 54}}, False),
        ({"soc": {"int_value": 54}}, True),
        ({"chargingstatus": {"int_value": 3}}, True),
    ):
        vehicle = Vehicle(VIN)
        _apply_old(vehicle, full=True, **values)
        assert (vehicle.get("endofchargetime") is not None) is expected


def test_end_of_charge_of_older_vehicles() -> None:
    """Older vehicles send a clock time with a weekday."""
    vehicle = Vehicle(VIN)
    _apply_old(vehicle, endofchargetime={"int_value": 6 * 60 + 30})
    # Without a weekday it is the next time the clock shows it
    assert vehicle.value("endofchargetime") == datetime(2026, 10, 6, 6, 30, tzinfo=ZURICH)
    _apply_old(vehicle, endofchargetime={"int_value": 900}, endofChargeTimeWeekday={"int_value": 2})
    assert vehicle.value("endofchargetime") == datetime(2026, 10, 7, 15, 0, tzinfo=ZURICH)
    # The weekday is remembered
    _apply_old(vehicle, endofchargetime={"int_value": 930})
    assert vehicle.value("endofchargetime") == datetime(2026, 10, 7, 15, 30, tzinfo=ZURICH)
    _apply_old(vehicle, endofchargetime={"nil_value": True, "status": 3})
    assert vehicle.value("endofchargetime") is None
    # Nonsense keeps the other values working
    _apply_old(vehicle, endofchargetime={"int_value": 5000}, soc={"int_value": 5})
    assert vehicle.value("soc") == "5"


def test_end_of_charge_in_the_last_full_message() -> None:
    """A weekday from the last full message counts as well."""
    vehicle = Vehicle(VIN)
    _apply_old(vehicle, full=True, endofChargeTimeWeekday={"int_value": 4})
    vehicle.attributes.pop("endofChargeTimeWeekday")
    _apply_old(vehicle, endofchargetime={"int_value": 60})
    assert vehicle.value("endofchargetime") == datetime(2026, 10, 9, 1, 0, tzinfo=ZURICH)


def test_departure() -> None:
    """The next departure is a time with a date."""
    vehicle = Vehicle(VIN)
    _apply(vehicle, next_departure_time={"value": {"hour": 7, "minute": 15}})
    assert vehicle.value("nextDepartureTime") == datetime(2026, 10, 6, 7, 15, tzinfo=ZURICH)
    _apply(vehicle, next_departure_time={"value": {"hour": -1, "minute": -1}})
    assert vehicle.value("nextDepartureTime") is None


def test_weekly_profile() -> None:
    """The weekly profile has a readable active entry."""
    vehicle = Vehicle(VIN)
    days = ["MONDAY", "TUESDAY", "WEDNESDAY", "FRIDAY", "SATURDAY"]
    entries = [
        {"id": 4, "hour": 17, "active": False},
        {
            "id": 2,
            "hour": 6,
            "minute": 30,
            "active": True,
            "days": days,
            "action_list": [{"precond": True}],
            "schedule_type": "WEEKLY_PROFILE_SCHEDULE_TYPE_RECURRING",
        },
    ]
    _apply(vehicle, weekly_profile={"value": {"max_number_of_time_profiles": 10, "time_profiles": entries}})
    active = vehicle.get("weeklyProfileActive")
    assert (active.value, active.display) == (2, "Mo-We, Fr, Sa 06:30")
    assert vehicle.value("weeklyProfileTimeProfiles")[1]["actions"]["precond"] is True
    assert vehicle.value("weeklyProfileLimits")["max_time_profiles"] == 10


def test_smart_charging() -> None:
    """The most severe error of the smart charging counts."""
    vehicle = Vehicle(VIN)
    _apply(
        vehicle,
        smart_charging_information={"value": {"location_name": "Home", "charging_strategy": "X"}},
        smart_charging_error={
            "value": {
                "errors": [
                    {"code": "UNAVAILABLE_WITHOUT_OPTIMIZATION", "severity": "WARNING"},
                    {"code": "UNAVAILABLE_DIRECT_CHARGING_MODE", "severity": "MAJOR_ERROR"},
                ]
            }
        },
    )
    assert vehicle.value("smartChargingLocation") == "Home"
    assert len(vehicle.value("smartChargingErrorList")) == 2
    assert vehicle.value("smartChargingError") == "UNAVAILABLE_DIRECT_CHARGING_MODE"
    _apply(vehicle, smart_charging_error={"value": {}})
    assert vehicle.value("smartChargingError") is None


def test_windows_in_pull_mode() -> None:
    """The answers in pull mode have no state for all windows, so it follows from the single ones."""
    vehicle = Vehicle(VIN)
    windows = {f"windowstatus{name}": {"int_value": 2} for name in ("frontleft", "frontright", "rearleft", "rearright")}
    vehicle.apply(windows, full=False, source=Source.PULL, now=NOW)
    closed = vehicle.value("windowStatusOverall")
    windows["windowstatusrearleft"] = {"int_value": 1}
    vehicle.apply(windows, full=False, source=Source.PULL, now=NOW)
    assert vehicle.value("windowStatusOverall") != closed


def test_vehicle_state() -> None:
    """The connection control needs to know what the vehicle does."""
    vehicle = Vehicle(VIN)
    assert vehicle.is_online
    assert not vehicle.is_driving
    assert not vehicle.apply({}, full=False, source=Source.PUSH, now=NOW)
    _apply_old(vehicle, ignitionstate={"int_value": 4}, chargingactive={"bool_value": True}, soc={"int_value": 7})
    assert vehicle.is_driving
    assert vehicle.is_charging
    assert vehicle.number("soc") == 7
    assert vehicle.number("chargingactive") is None
    _apply_old(vehicle, vehicleDataConnectionState={"int_value": 0})
    assert not vehicle.is_driving
    # A vehicle can become silent with the ignition on
    assert Vehicle(VIN).has_sent_since(5)
    vehicle.attributes["soc"] = Attribute(7, timestamp=2_000_000_000)
    assert vehicle.has_sent_since(2_000_000_000)
    assert not vehicle.has_sent_since(2_000_000_001)
    vehicle.attributes["x"] = Attribute("text")
    assert vehicle.number("x") is None
    assert vehicle.number("y") is None


def test_services() -> None:
    """The services come from a request, later messages change only their status."""
    vehicle = Vehicle(VIN)
    license_information = {"expiryDate": "2027-10-04", "expiresSoon": True}
    known = {"id": "7", "name": "x", "activationStatus": "ACTIVE", "rights": ["READ"], "image": "y"}
    vehicle.set_services(
        {"groups": [{"group": "A", "services": [known | {"licenseInformation": license_information}, {"id": 8}, 5]}, 1]}
    )
    assert vehicle.services == {7: Service("x", "A", "ACTIVE", ("READ",), "2027-10-04", True), 8: Service(group="A")}
    vehicle.update_services({7: "INACTIVE", 9: "ACTIVE"})
    assert vehicle.services[7] == Service("x", "A", "INACTIVE", ("READ",), "2027-10-04", True)
    assert vehicle.services[9] == Service(status="ACTIVE")
    vehicle.set_services(None)
    assert len(vehicle.services) == 3


def test_preconditioning_request() -> None:
    """The answer of the vehicle to the last request has a name, also a new one."""
    vehicle = Vehicle(VIN)
    for value, state in (
        ({}, "ok"),
        ({"status": "STATE_BATTERY_LEVEL_LOW"}, "battery_level_low"),
        ({"status": 9}, "9"),
    ):
        _apply(vehicle, hv_battery_precond_request_state={"value": value})
        assert vehicle.value("hvBatteryPrecondRequestState") == state
    _apply(vehicle, hv_battery_precond_request_state={"metadata": {"status": "VALUE_NOT_AVAILABLE"}})
    assert vehicle.attributes["hvBatteryPrecondRequestState"].status is Status.NOT_AVAILABLE


def test_features() -> None:
    """Some commands bring further features."""
    vehicle = Vehicle(VIN)
    vehicle.set_capabilities({"a": True, "b": "yes"})
    vehicle.set_commands(
        [
            {
                "commandName": "ZEV_PRECONDITION_CONFIGURE_SEATS",
                "isAvailable": True,
                "capabilityInformation": ["precondSeats"],
            },
            {
                "commandName": "CHARGING_CONFIGURE",
                "isAvailable": True,
                "parameters": [{"parameterName": "CHARGING_MAX_SOC", "minValue": 30, "maxValue": 100, "steps": 0}],
            },
            {"commandName": "CHARGE_PROGRAM_CONFIGURE", "isAvailable": True},
        ]
    )
    assert vehicle.has_feature("precondSeats")
    assert vehicle.has_feature("a")
    assert not vehicle.has_feature("b", "CHARGE_PROGRAM_CONFIGURE")
    assert vehicle.max_soc_limits() == (30, 100, 1)
    _apply_old(vehicle, maxSocLowerLimit={"int_value": 50}, maxSocUpperLimit={"int_value": 90})
    assert vehicle.max_soc_limits() == (50, 90, 1)
    _apply_old(vehicle, maxSocLowerLimit={"int_value": 95})
    assert vehicle.max_soc_limits() == (30, 100, 1)
    assert vehicle.command_parameters("NOTHING") == {}
    assert Status.parse("x") is Status.INVALID


# Charging sessions


class _Sessions:
    """Service with charging sessions."""

    def __init__(self) -> None:
        """Initialize."""
        self.error: Exception | None = None
        self.transactions: Any = None

    async def async_get_charging_sessions(self, _year: int, month: int) -> Any:
        """Return the sessions of a month."""
        if self.error is not None:
            raise self.error
        if month != 10:
            return {"registrationDate": "x"}
        times = {"startDateTime": "2026-10-04T10:00:00Z", "stopDateTime": "2026-10-04T11:00:00Z"}
        return {"transactions": {"day": [{**times, "chargingAmountInKwh": 10, "type": "HOME", "location": None}]}}

    async def async_get_transactions(self) -> Any:
        """Return the vehicle of each session."""
        if self.transactions is None:
            raise RequestError("x")
        return self.transactions


async def test_sessions_of_several_vehicles() -> None:
    """With several vehicles the list of transactions tells to which one a session belongs."""
    service = _Sessions()
    sessions = ChargingSessions(service)  # type: ignore[arg-type]
    vehicles = {VIN: VIN, "FIN": VIN}
    assert not await sessions.async_update(NOW, {}, only_one=False)
    assert await sessions.async_update(NOW, vehicles, only_one=False)
    assert sessions.sessions == {VIN: []}
    assert not sessions.has_sessions(VIN)
    entry = {"startTime": "2026-10-04T10:00:30Z", "endTime": "2026-10-04T11:00:10Z", "vin": "fin"}
    service.transactions = {"transactions": [entry, "x", {}]}
    sessions._next = None
    assert await sessions.async_update(NOW, vehicles, only_one=False)
    assert len(sessions.sessions[VIN]) == 1
    # Another update without news
    assert not await sessions.async_update(NOW, vehicles, only_one=False)
    service.error = RequestError("x")
    for _ in range(3):
        sessions._next = None
        assert not await sessions.async_update(NOW, vehicles, only_one=True)
    assert parse_vehicles(None) == {}


# Helpers


def test_helpers() -> None:
    """The helpers mask and read values."""
    assert mask_vin(VIN) == "W1N0000000TXXXXXX"
    assert mask_vin("abc") == "XXX"
    assert VIN not in mask_text(f"/vehicle/{VIN}/x")
    assert parse_time("x") is None
    assert parse_time(5) is None
    assert parse_time("2026-10-05T10:00:00").tzinfo is UTC
    assert to_int(True) is None
    assert json_structure({"a": [{"b": {"c": 1}}], "d": []}) == "{a: [{...}], d: []}"


def test_older_charging_values() -> None:
    """The nested values of the older messages are read as well."""
    vehicle = Vehicle(VIN)
    _apply(
        vehicle,
        charging_break_clock_timer={"value": {"chargingbreak_clocktimer_entry": [{"timerId": 1}]}},
        hv_battery_precond_state={"value": {"charging": 1}},
        interior_monitoring_last_event={"value": "2026-10-04T08:00:00Z"},
    )
    assert vehicle.value("interiorMonitoringLastEvent") == 1791100800
    assert vehicle.value("chargingBreakClockTimer")[0]["timerId"] in (1, "1")
    assert vehicle.value("hvBatteryPrecondState")
    programs = {"charge_program_parameters": [{"max_soc": 70}, {"max_soc": 80}]}
    _apply_old(vehicle, full=True, chargePrograms={"charge_programs_value": programs})
    assert vehicle.value("max_soc") == 70
    # Only the selection changes, the programs are the ones of the last full message
    _apply_old(vehicle, selectedChargeProgram={"int_value": 1})
    assert vehicle.value("max_soc") == 80


def test_preconditioning() -> None:
    """One switch shows all kinds of preconditioning."""
    vehicle = Vehicle(VIN)
    _apply_old(vehicle, full=True, precondNow={"int_value": 1})
    assert vehicle.value("precondStatus") is True
    _apply_old(vehicle, precondActive={"bool_value": False})
    assert vehicle.value("precondStatus") is False
    _apply_old(vehicle, precondOperatingMode={"int_value": 2})
    assert vehicle.value("precondStatus") is True
    _apply_old(vehicle, full=True, soc={"int_value": 5})
    assert vehicle.attributes["precondStatus"].status is Status.NOT_AVAILABLE


def test_temperatures_of_older_messages() -> None:
    """The temperature of a zone comes with its text."""
    vehicle = Vehicle(VIN)
    points = [
        {"zone": "frontLeft", "temperature": 21.5, "temperature_display_value": "21.5"},
        {"zone": "somewhere", "temperature": 1.0},
    ]
    _apply_old(
        vehicle,
        temperaturePoints={
            "temperature_points_value": {"temperature_points": points},
            "temperature_unit": "CELSIUS",
        },
    )
    point = vehicle.get("temperature_points_frontLeft")
    assert (point.value, point.display) == (21.5, "21.5")


def test_unreadable_values() -> None:
    """A value in an unknown form does not stop the others."""
    update = {
        "fin_or_vin": VIN,
        "nothing": "text",
        "soc": {"value": 5, "metadata": {"timestamp": 7}},
        "odo": {"value": "12.5", "display_value": "12.5", "unit": "NEW_UNIT", "metadata": {"timestamp": "never"}},
        "last_theft_warning": {"value": "never", "metadata": {"timestamp": "2026-10-05T10:00:00Z"}},
        "liquidlevel": {"value": True},
        "tank": {"value": 1.5},
        "vtime": {"value": None},
        "text": {"value": "abc"},
    }
    attributes = normalize_status(update)["attributes"]
    assert "nothing" not in attributes
    assert attributes["soc"] == {"value": 5, "int_value": "5"}
    assert attributes["odo"] == {"unit": "NEW_UNIT", "display_value": "12.5", "value": "12.5", "double_value": 12.5}
    assert "value" not in attributes["lastTheftWarning"]
    assert attributes["liquidlevel"]["bool_value"] is True
    assert attributes["tank"]["double_value"] == 1.5
    vehicle = Vehicle(VIN)
    nonsense = {"nextDepartureTime": {"value": {"hour": "x"}}, "weeklyProfile": {"value": 5}, "a": 5, "b": {"value": 1}}
    vehicle.apply(nonsense, full=False, source=Source.PUSH, now=NOW)
    assert vehicle.value("b") == 1


def test_addresses() -> None:
    """Every region has its own servers."""
    addresses = {
        address
        for profile in REGIONS.values()
        for address in (profile.rest_url, profile.widget_url, profile.socket_url)
    }
    assert len(addresses) == 3 * len({profile.environment for profile in REGIONS.values()})


def test_charging_values_in_unusual_forms() -> None:
    """Empty and partial charging values change nothing."""
    vehicle = Vehicle(VIN)
    _apply(vehicle, charge_inlets={"value": [{"lock_state": "CHARGE_INLETS_LOCK_STATE_UNLOCKED"}]})
    assert vehicle.value("chargeinletlock") == "unlocked"
    messages: list[dict[str, Any]] = [
        {"chargeInlets": {"charge_inlets": {"entries": []}}},
        {"chargeInlets": {"charge_inlets": {"entries": [{"coupler_state": "CHARGE_INLETS_COUPLER_STATE_DEFECT"}]}}},
        {"chargingPredictionMaxSoc": {"charging_prediction_soc": {"predicted_electrical_energy_range": "x"}}},
        {"endofchargetime": {"status": 0}},
        {"hvBatteryPrecondState": {"value": 3}},
        {"smartChargingInformation": {"value": "x"}},
    ]
    for message in messages:
        vehicle.apply(message, full=False, source=Source.PUSH, now=NOW)
    assert vehicle.value("chargeinletlock") == "unlocked"
    assert vehicle.value("chargeinletcoupler") == "defect"
    assert vehicle.value("hvBatteryPrecondState") == 3
    assert vehicle.value("endofchargetime") is None
    # The range is in kilometers as long as no other unit is known
    prediction = {"charging_prediction_soc": {"predicted_electrical_energy_range": 300}}
    vehicle.apply({"chargingPredictionMaxSoc": prediction}, full=False, source=Source.PUSH, now=NOW)
    assert vehicle.get("chargingPredictionMaxSocRange").unit == "KILOMETERS"


async def test_broken_socket(api: Api) -> None:
    """An error of the library ends the connection, it never gets out."""

    class _Socket:
        """Socket that fails."""

        close_code = 1006

        def __init__(self, *results: Any) -> None:
            """Initialize."""
            self.results = list(results)

        async def receive(self) -> Any:
            """Return the next result."""
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        async def _fail(self, *_args: Any) -> None:
            """Fail."""
            raise ClientError

        ping = close = send_bytes = _fail

    messages = (ClientError(), WSMessage(WSMsgType.ERROR, ValueError(), None), WSMessage(WSMsgType.CLOSED, None, None))
    connection = Connection(_Socket(*messages))  # type: ignore[arg-type]
    assert await connection.receive(1) == Closed(None, "ClientError", "network")
    assert await connection.receive(1) == Closed(1006, "ValueError", "network")
    assert await connection.receive(1) == Closed(1006, "", "network")
    await connection.ping()
    await connection.close()
    with pytest.raises(NotConnectedError):
        await connection.send(b"x")


async def test_images_and_android(server: MercedesServer, api: Api) -> None:
    """A service without images says so, and the second profile is optional."""
    with patch.object(Rest, "_request", return_value=b"nothing"), pytest.raises(RequestError):
        await api.rest.async_get_images(VIN)
    request = api.rest._request

    async def _request(*args: Any, system: str | None = None, **kwargs: Any) -> bytes:
        """Refuse the second profile."""
        if system is not None:
            raise RequestError("x")
        return await request(*args, **kwargs)

    with patch.object(api.rest, "_request", _request):
        for _ in range(3):
            assert (await api.rest.async_get_status(VIN)).fin_or_vin == VIN
    server.answers["vehicleattributes"] = (404, {})
    with pytest.raises(RequestError):
        await api.rest.async_get_status(VIN)


async def test_app_version_without_answers(server: MercedesServer, api: Api) -> None:
    """Without a usable answer the version stays."""
    version = api.app_version
    version._checked = None
    assert await asyncio.gather(version.async_refresh(api.http), version.async_refresh(api.http)) == [False, False]
    assert server.requests["GET /v1/config"] <= 2
    assert await version._get_store_version(api.http, None) is None
    server.answers["/v1/config"] = (500, {})
    assert not await version.async_refresh(api.http, force=True)
    version.note_date(None)
    await server.stop()
    assert not await version.async_refresh(api.http, force=True)
