"""Requests to the service of the app."""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
from typing import Any
import uuid

from aiohttp import ClientError, ClientSession, ClientTimeout
from google.protobuf.message import DecodeError

from .app_version import AppVersion
from .auth import Auth
from .errors import RateLimitedError, RequestError, TemporaryError
from .proto import vehicle_events_pb2
from .regions import OS_NAME, RegionProfile
from .util import mask_text, to_int

LOGGER = logging.getLogger(__name__)

# The generated modules have no types
events: Any = vehicle_events_pb2

REQUEST_TIMEOUT = ClientTimeout(total=30)
IMAGE_TIMEOUT = ClientTimeout(total=120)
# The answer of the pull service depends on the system of the phone. Each one has values the other one lacks.
_ANDROID = ("android", "14")
# A token that is refused although it is newer than this is not the reason
NEW_TOKEN_AGE = 300


class _TokenRefused(RequestError):
    """The service refused the token with HTTP 401."""


class Rest:
    """Send requests with the token of a session."""

    def __init__(
        self,
        session: ClientSession,
        auth: Auth,
        profile: RegionProfile,
        app_version: AppVersion,
        *,
        on_refused: Callable[[str, float], None] | None = None,
    ) -> None:
        """Initialize. on_refused gets the service that refused a token and the age of the token."""
        self._session = session
        self._auth = auth
        self._profile = profile
        self._app_version = app_version
        self._on_refused = on_refused
        self._session_id = str(uuid.uuid4())
        self._next_android: dict[str, bool] = {}
        self._android_works = True

    async def async_get_vehicles(self) -> Any:
        """Return the vehicles of the account."""
        return await self._json("get", "/v2/vehicles")

    async def async_get_fleet(self, company: str, fleet: str) -> Any:
        """Return the vehicles of a fleet."""
        return await self._json("get", f"/v1/company/{company}/fleet/{fleet}?size=100&filter=")

    async def async_get_capabilities(self, vin: str) -> Any:
        """Return what a vehicle can do."""
        return await self._json("get", f"/v1/vehicle/{vin}/capabilities")

    async def async_get_commands(self, vin: str) -> Any:
        """Return the commands a vehicle accepts."""
        return await self._json("get", f"/v1/vehicle/{vin}/capabilities/commands")

    async def async_get_services(self, vin: str) -> Any:
        """Return the Mercedes me services of a vehicle with their status and license."""
        return await self._json("get", f"/v1/vehicle/{vin}/services")

    async def async_get_geofencing(self, vin: str) -> Any:
        """Return the geofencing events of a vehicle."""
        return await self._json("get", f"/v1/geofencing/vehicles/{vin}/fences/violations")

    async def async_get_charging_sessions(self, year: int, month: int) -> Any:
        """Return the charging sessions of the account in a month."""
        return await self._json("get", f"/v2/transactions/charging?year={year}&month={month}")

    async def async_get_transactions(self) -> Any:
        """Return the transactions of the account, each with the vehicle it belongs to."""
        return await self._json("get", "/v1/user/transactions")

    async def async_send_route(
        self, vin: str, *, title: str, latitude: float, longitude: float, city: str, postcode: str, street: str
    ) -> None:
        """Send a destination to a vehicle."""
        waypoint = {
            "city": city,
            "latitude": latitude,
            "longitude": longitude,
            "postalCode": postcode,
            "street": street,
            "title": title,
        }
        data = {"routeTitle": title, "routeType": "singlePOI", "waypoints": [waypoint]}
        await self._request("post", f"{self._profile.rest_url}/v1/vehicle/{vin}/route", data=json.dumps(data))

    async def async_get_images(self, vin: str) -> bytes:
        """Return the images of a vehicle as a zip file."""
        url = f"{self._profile.rest_url}/v1/vehicle/{vin}/topviewimage"
        data = await self._request("get", url, timeout=IMAGE_TIMEOUT)
        if not data.startswith(b"PK"):
            raise RequestError("The service has no images of this vehicle", step="images")
        return data

    async def async_get_status(self, vin: str) -> Any:
        """Return the values of a vehicle for pull mode.

        The profile changes with every request, so that each value is updated with every second one.
        """
        android = self._android_works and self._next_android.get(vin, False)
        self._next_android[vin] = not android
        url = f"{self._profile.widget_url}/v1/vehicle/{vin}/vehicleattributes"
        params = {"usecase": "widget_tank"}
        try:
            data = await self._request("get", url, params=params, system=_ANDROID if android else None)
        except RequestError:
            if not android:
                raise
            data = await self._request("get", url, params=params)
            self._android_works = False
        message = events.VehicleStatusUpdate()
        try:
            message.ParseFromString(data)
        except DecodeError as err:
            raise TemporaryError("The values of the vehicle are not readable", step="status") from err
        return message

    async def _json(self, method: str, path: str) -> Any:
        """Return the JSON answer to a request."""
        data = await self._request(method, f"{self._profile.rest_url}{path}")
        if not data:
            return None
        try:
            return json.loads(data)
        except ValueError as err:
            raise TemporaryError("The service answered without JSON", step=_service(path)) from err

    async def _request(
        self,
        method: str,
        url: str,
        *,
        system: tuple[str, str] | None = None,
        timeout: ClientTimeout = REQUEST_TIMEOUT,
        **kwargs: Any,
    ) -> bytes:
        """Send a request. A refused token is refreshed once, unless it is new.

        Some requests are refused with HTTP 401 for a vehicle without a service, whatever the token is.
        """
        await self._app_version.async_refresh(self._session)
        token = await self._auth.async_get_access_token()
        try:
            return await self._send(method, url, token, system, timeout, **kwargs)
        except _TokenRefused as err:
            age = self._auth.token.age if self._auth.token is not None else 0.0
            if self._on_refused is not None:
                self._on_refused(err.step or "", age)
            if age < NEW_TOKEN_AGE:
                raise
        await self._auth.async_refresh("refused_token", refused=token)
        return await self._send(method, url, await self._auth.async_get_access_token(), system, timeout, **kwargs)

    async def _send(
        self, method: str, url: str, token: str, system: tuple[str, str] | None, timeout: ClientTimeout, **kwargs: Any
    ) -> bytes:
        """Send a request once."""
        os_name, os_version = system or (OS_NAME, self._profile.os_version)
        headers = self._app_version.rest_headers(
            {
                "Authorization": f"Bearer {token}",
                "X-SessionId": self._session_id,
                "X-TrackingId": str(uuid.uuid4()),
                "ris-os-name": os_name,
                "ris-os-version": os_version,
                "X-Locale": "de-DE",
                "Accept-Language": "de-DE,de;q=0.9",
                "Content-Type": "application/json; charset=UTF-8",
            }
        )
        service = _service(url)
        try:
            async with self._session.request(method, url, headers=headers, timeout=timeout, **kwargs) as response:
                self._app_version.note_date(response.headers.get("Date"))
                if response.status < 400:
                    return await response.read()
                status = response.status
                retry_after = to_int(response.headers.get("Retry-After"))
        except (ClientError, TimeoutError) as err:
            raise TemporaryError(f"The service cannot be reached: {type(err).__name__}", step=service) from err

        LOGGER.debug("%s answered with HTTP %s", mask_text(url), status)
        if status == 429:
            raise RateLimitedError(
                "The service refused the request with HTTP 429", step=service, status=status, retry_after=retry_after
            )
        if status == 401:
            raise _TokenRefused("The service refused the token", step=service, status=status)
        if status >= 500:
            raise TemporaryError(f"The service answered with HTTP {status}", step=service, status=status)
        raise RequestError(f"The service refused the request with HTTP {status}", step=service, status=status)


def _service(url: str) -> str:
    """Return a name for a request that contains no identifier."""
    path = url.split("?", maxsplit=1)[0]
    for part, name in (
        ("vehicleattributes", "status"),
        ("/capabilities/commands", "commands"),
        ("/capabilities", "capabilities"),
        ("/services", "services"),
        ("/geofencing/", "geofencing"),
        ("/transactions/charging", "charging_sessions"),
        ("/transactions", "transactions"),
        ("/fleet/", "fleet"),
        ("/route", "route"),
        ("/topviewimage", "images"),
        ("/v2/vehicles", "vehicles"),
    ):
        if part in path:
            return name
    return "other"
