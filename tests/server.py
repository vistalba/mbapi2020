"""A server that behaves like the services of Mercedes-Benz, as far as the integration uses them.

It runs on the local machine. The tests use it, and a complete Home Assistant can use it as well.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
import time
from typing import Any
import uuid

from aiohttp import WSMsgType, web
from google.protobuf.json_format import MessageToDict, ParseDict

from custom_components.mb_connect.api.messages import client, events
from custom_components.mb_connect.api.regions import REGIONS, Region, RegionProfile

USERNAME = "driver@example.com"
PASSWORD = "correct horse battery"
VIN = "W1N0000000T000001"
FEATURES = {"precondNow": True, "variableOpenableWindow": True, "chargingClockTimer": True, "auxHeat": True}
COMMANDS = (
    "AUXHEAT_CONFIGURE",
    "AUXHEAT_START",
    "AUXHEAT_STOP",
    "BATTERY_MAX_SOC_CONFIGURE",
    "CHARGE_COUPLER_STOP",
    "DOORS_LOCK",
    "DOORS_UNLOCK",
    "ENGINE_START",
    "ENGINE_STOP",
    "EXTERIOR_MONITORING_TAKE_PICTURE",
    "HVBATTERY_START_CONDITIONING",
    "HVBATTERY_STOP_CONDITIONING",
    "INTERIOR_MONITORING_TAKE_PICTURE",
    "SUNROOF_CLOSE",
    "SUNROOF_LIFT",
    "SUNROOF_OPEN",
    "TEMPERATURE_CONFIGURE",
    "THEFTALARM_STOP",
    "WEEK_PROFILE_CONFIGURE_V2",
    "WINDOWS_CLOSE",
    "WINDOWS_OPEN",
    "WINDOWS_VENTILATE",
    "ZEV_PRECONDITIONING_START",
    "ZEV_PRECONDITIONING_STOP",
    "ZEV_PRECONDITION_CONFIGURE",
    "ZEV_PRECONDITION_CONFIGURE_SEATS",
)
ATTRIBUTES: dict[str, dict[str, Any]] = {
    "soc": {"int_value": 63, "ratio_unit": "PERCENT", "display_value": "63"},
    "max_soc": {"int_value": 80, "ratio_unit": "PERCENT", "display_value": "80"},
    "rangeelectric": {"int_value": 281, "distance_unit": "KILOMETERS", "display_value": "281"},
    "odo": {"int_value": 12345, "distance_unit": "KILOMETERS", "display_value": "12345"},
    "doorlockstatusvehicle": {"int_value": 2},
    "doorLockStatusOverall": {"int_value": 1},
    "windowStatusOverall": {"int_value": 1},
    "windowstatusfrontleft": {"int_value": 2},
    "windowstatusfrontright": {"int_value": 2},
    "windowstatusrearleft": {"int_value": 2},
    "windowstatusrearright": {"int_value": 2},
    "precondStatus": {"bool_value": False},
    "precondNow": {"int_value": 0},
    "auxheatActive": {"bool_value": False},
    "chargingactive": {"bool_value": False},
    "chargingstatus": {"int_value": 3},
    "ignitionstate": {"int_value": 0},
    "parkbrakestatus": {"bool_value": True},
    "positionLat": {"double_value": 47.0},
    "positionLong": {"double_value": 8.0},
    "positionHeading": {"double_value": 90.0},
    "tirepressureFrontLeft": {"double_value": 250.0, "pressure_unit": "BAR", "display_value": "2.5"},
    "vehicleDataConnectionState": {"int_value": 1},
}


@dataclass(frozen=True, kw_only=True)
class LocalProfile(RegionProfile):
    """Profile of a region with the addresses of this server."""

    base: str

    @property
    def rest_url(self) -> str:
        """Return the base address of the REST service."""
        return self.base

    @property
    def widget_url(self) -> str:
        """Return the base address of the service that answers pull requests."""
        return self.base

    @property
    def socket_url(self) -> str:
        """Return the address of the websocket."""
        return self.base.replace("http", "ws", 1) + "/v2/ws"


def full_message(vin: str, attributes: dict[str, dict[str, Any]], *, full: bool = True) -> bytes:
    """Return a message with values of a vehicle."""
    now = str(int(time.time()))
    values = {key: {"timestamp": now, "status": 0, **value} for key, value in attributes.items()}
    update = {"sequence_number": 1, "vin": vin, "full_update": full, "attributes": values}
    message = {"vepUpdates": {"sequence_number": 1, "updates": {vin: update}}}
    return bytes(ParseDict(message, events.PushMessage()).SerializeToString())


class MercedesServer:
    """The server and what the tests can change."""

    def __init__(self) -> None:
        """Initialize."""
        self.base = ""
        self.password = PASSWORD
        self.code = "123456"
        self.connectivity = "BUILTIN"
        self.vehicles: dict[str, dict[str, dict[str, Any]]] = {VIN: {k: dict(v) for k, v in ATTRIBUTES.items()}}
        self.command_names = list(COMMANDS)
        self.sessions: list[dict[str, Any]] = []
        self.services: list[dict[str, Any]] = [
            {
                "id": 882,
                "name": "Test service",
                "activationStatus": "ACTIVE",
                "rights": ["READ"],
                "licenseInformation": {"expiryDate": "2027-10-04", "expiresSoon": False},
            },
            {"name": "without a number"},
        ]
        self.geofencing: list[dict[str, Any]] = []
        # Part of a path and the answer: HTTP status, JSON
        self.answers: dict[str, tuple[int, Any]] = {}
        self.handshake_status: int | None = None
        # State a command ends with, None for no answer at all
        self.command_result: str | None = "FINISHED"
        self.command_error = "CMD_FAILED"
        self.confirm = True
        # State a request for the vehicle status ends with, None for no answer, and the values that follow
        self.refresh_result: int | None = 2
        self.refresh_values: dict[str, Any] = {}
        # Values in the answer to a single request
        self.pull_values: dict[str, Any] = {}
        self.lifetime = 7200
        self.requests: Counter[str] = Counter()
        self.headers: dict[str, dict[str, str]] = {}
        self.received: list[dict[str, Any]] = []
        self.sockets: list[web.WebSocketResponse] = []
        self.handshakes = 0
        self.tokens: set[str] = set()
        self._runner: web.AppRunner | None = None

    # Server

    async def start(self, port: int = 0) -> None:
        """Start the server."""
        app = web.Application(middlewares=[self._middleware])
        app.router.add_get("/v2/ws", self._websocket)
        app.router.add_route("*", "/{path:.*}", self._http)
        self._runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", port)
        await site.start()
        self.base = f"http://127.0.0.1:{self._runner.addresses[0][1]}"

    async def stop(self) -> None:
        """Stop the server."""
        await self.drop()
        if self._runner is not None:
            await self._runner.cleanup()

    def profiles(self) -> dict[Region, RegionProfile]:
        """Return the profiles of all regions with the addresses of this server."""
        return {
            region: LocalProfile(
                base=self.base,
                login_url=self.base,
                **{name: getattr(profile, name) for name in RegionProfile.__dataclass_fields__ if name != "login_url"},
            )
            for region, profile in REGIONS.items()
        }

    @web.middleware
    async def _middleware(self, request: web.Request, handler: Any) -> web.StreamResponse:
        """Count the request, and answer it differently if a test wants that."""
        self.requests[f"{request.method} {request.path}"] += 1
        self.headers[request.path] = dict(request.headers)
        for part, (status, data) in self.answers.items():
            if part in request.path:
                return web.json_response(data, status=status)
        response: web.StreamResponse = await handler(request)
        return response

    async def _http(self, request: web.Request) -> web.Response:
        """Answer a request."""
        path = request.path
        if path == "/as/authorization.oauth2":
            return web.Response(status=302, headers={"Location": "/ciam/auth/login?resume=/as/resume"})
        if path in ("/ciam/auth/login", "/ciam/auth/ua", "/ciam/auth/login/user"):
            return web.json_response({})
        if path == "/ciam/auth/login/pass":
            if (await request.json())["password"] != self.password:
                return web.json_response({"errorCode": "INVALID_CREDENTIALS"}, status=401)
            return web.json_response({"result": "RESUME2OIDCP", "token": "login"})
        if path == "/as/resume":
            return web.Response(status=302, headers={"Location": "rismycar://login-callback?code=abc"})
        if path == "/as/token.oauth2":
            return await self._token(request)
        if path in ("/v1/config", "/v1/login"):
            return web.json_response({})
        if request.headers.get("Authorization", "").removeprefix("Bearer ") not in self.tokens:
            return web.json_response({}, status=401)
        return self._vehicle_request(path)

    async def _token(self, request: web.Request) -> web.Response:
        """Return new tokens."""
        form = await request.post()
        wrong_code = form["grant_type"] == "password" and not str(form["password"]).endswith(f":{self.code}")
        wrong_token = form["grant_type"] == "refresh_token" and form["refresh_token"] not in self.tokens
        if wrong_code or wrong_token:
            return web.json_response({"error": "invalid_grant"}, status=400)
        access, refresh = str(uuid.uuid4()), str(uuid.uuid4())
        self.tokens |= {access, refresh}
        return web.json_response({"access_token": access, "refresh_token": refresh, "expires_in": self.lifetime})

    def _vehicle_request(self, path: str) -> web.Response:
        """Answer a request for a vehicle."""
        if path == "/v2/vehicles":
            return web.json_response({"assignedVehicles": [self._listed(vin) for vin in self.vehicles], "fleets": []})
        if path.endswith("/capabilities"):
            vehicle = {"headUnitType": "NTG7", "headUnitSoftwareVersion": "1.2", "tcuType": "HERMES3"}
            return web.json_response({"features": FEATURES, "vehicle": vehicle})
        if path.endswith("/capabilities/commands"):
            return web.json_response({"commands": self._commands()})
        if path.endswith("/services"):
            return web.json_response({"groups": [{"group": "SAFETY", "services": self.services}]})
        if path.endswith("/violations"):
            return web.json_response(self.geofencing)
        if path == "/v2/transactions/charging":
            return web.json_response({"transactions": {"day": self.sessions}})
        if path == "/v1/user/transactions":
            return web.json_response({"transactions": []})
        if path.endswith("/topviewimage"):
            return web.Response(body=b"PK images")
        if path.endswith("/route"):
            return web.Response()
        if path.endswith("/vehicleattributes"):
            status = events.VehicleStatusUpdate()
            status.fin_or_vin = path.split("/")[3]
            metadata = {"timestamp": datetime.now(UTC).isoformat()}
            values = {key: {"metadata": metadata, "value": value} for key, value in self.pull_values.items()}
            ParseDict(values, status)
            return web.Response(body=status.SerializeToString())
        return web.json_response({}, status=404)

    def _listed(self, vin: str) -> dict[str, Any]:
        """Return a vehicle of the account."""
        return {
            "vin": vin,
            "fin": vin,
            "licensePlate": f"ZH {int(vin[-6:])}",
            "isOwner": True,
            "vehicleConnectivity": self.connectivity,
            "salesRelatedInformation": {
                "baumuster": {"baumusterDescription": "GLC EQ"},
                "paint": {"code": "001", "description": "test blue"},
                "line": {"code": "950", "description": ""},
            },
        }

    def _commands(self) -> list[dict[str, Any]]:
        """Return the commands of a vehicle."""
        commands = [{"commandName": name, "isAvailable": True, "parameters": []} for name in self.command_names]
        signals = {"parameterName": "SIGPOS_TYPE", "allowedEnums": ["LIGHT_ONLY", "HORN_ONLY", "LIGHT_AND_HORN"]}
        limits = {"parameterName": "MAX_SOC", "minValue": 50.0, "maxValue": 100.0, "steps": 10.0}
        return [
            *commands,
            {"commandName": "SIGPOS_START", "isAvailable": True, "parameters": [signals]},
            {"commandName": "CHARGE_PROGRAM_CONFIGURE", "isAvailable": True, "parameters": [limits]},
        ]

    # Websocket

    async def _websocket(self, request: web.Request) -> web.StreamResponse:
        """Send values and take commands."""
        if self.handshake_status is not None:
            return web.Response(status=self.handshake_status)
        if request.headers.get("Authorization") not in self.tokens:
            return web.Response(status=401)
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        self.handshakes += 1
        self.sockets.append(socket)
        for vin, attributes in self.vehicles.items():
            await socket.send_bytes(full_message(vin, attributes))
        async for message in socket:
            if message.type is WSMsgType.BINARY:
                await self._client_message(socket, message.data)
        self.sockets.remove(socket)
        return socket

    async def _client_message(self, socket: web.WebSocketResponse, data: bytes) -> None:
        """Record a message and answer a command."""
        message = client.ClientMessage.FromString(data)
        content = MessageToDict(message, preserving_proto_field_name=True)
        self.received.append(content)
        if "refresh_vehicle_status" in content and self.refresh_result is not None:
            for state in (1, self.refresh_result):
                update = {"refresh_vehicle_status_update": {"sequence_number": 7, "state": state}}
                await socket.send_bytes(ParseDict(update, events.PushMessage()).SerializeToString())
            await self.send(**self.refresh_values)
        command = content.get("commandRequest")
        if command is None or self.command_result is None:
            return
        errors = [{"code": self.command_error}] if self.command_result == "FAILED" else []
        for state in ("INITIATION", self.command_result):
            await self.send_command_state(command["vin"], command["request_id"], state, errors, socket)

    async def send_command_state(
        self,
        vin: str,
        request_id: str,
        state: str,
        errors: list[dict[str, Any]] | None = None,
        socket: web.WebSocketResponse | None = None,
    ) -> None:
        """Send the progress of a command."""
        command = {"request_id": request_id, "type": "DOORSLOCK", "state": state, "errors": errors or []}
        content = {"sequence_number": 1, "updates_by_vin": {vin: {"vin": vin, "updates_by_pid": {1: command}}}}
        message = ParseDict({"apptwin_command_status_updates_by_vin": content}, events.PushMessage())
        for target in [socket] if socket is not None else self.sockets:
            await target.send_bytes(message.SerializeToString())

    async def send(self, vin: str = VIN, *, full: bool = False, **attributes: Any) -> None:
        """Send changed values to all connections."""
        changed = {key: value if isinstance(value, dict) else _typed(value) for key, value in attributes.items()}
        self.vehicles[vin].update(changed)
        for socket in self.sockets:
            await socket.send_bytes(full_message(vin, self.vehicles[vin] if full else changed, full=full))

    async def drop(self) -> None:
        """Close all connections."""
        for socket in list(self.sockets):
            await socket.close(code=1001)

    @property
    def commands(self) -> list[dict[str, Any]]:
        """Return the received commands."""
        return [message["commandRequest"] for message in self.received if "commandRequest" in message]


def _typed(value: Any) -> dict[str, Any]:
    """Return a value as an attribute."""
    if isinstance(value, bool):
        return {"bool_value": value}
    if isinstance(value, int):
        return {"int_value": value}
    return {"double_value": value} if isinstance(value, float) else {"string_value": value}
