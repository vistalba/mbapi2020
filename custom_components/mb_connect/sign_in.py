"""Sign-in outside of a running entry, with the records of each attempt.

The records of the attempts are kept for a day in memory. If an entry is created or set up again, they
become part of its records. So the diagnostics show what happened before the entry existed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
import time
from typing import Any
import uuid

from aiohttp import ClientSession

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.hass_dict import HassKey

from .api.app_version import AppVersion
from .api.auth import Auth, AuthRecord, Token
from .api.records import Records
from .api.regions import REGIONS, Region
from .api.rest import Rest
from .const import DOMAIN

LOGGER = logging.getLogger(__name__)

KEEP_ATTEMPTS = 24 * 3600


@dataclass(slots=True)
class Attempts:
    """Attempts to sign in with an account, and the new session after a successful one."""

    records: Records = field(default_factory=Records)
    last: float = field(default_factory=time.time)
    token: Token | None = None
    device_id: str = ""
    trigger: str = ""
    app_version: str = ""


ATTEMPTS: HassKey[dict[str, Attempts]] = HassKey(f"{DOMAIN}_sign_in")


def account_id(region: str, username: str) -> str:
    """Return the identifier of an account."""
    return f"{region}_{username.strip().lower()}"


def create_login_session(hass: HomeAssistant, cookies: Mapping[str, str]) -> ClientSession:
    """Return an HTTP session with own cookies, which uses the connections of Home Assistant."""
    shared = async_get_clientsession(hass)
    return ClientSession(connector=shared.connector, connector_owner=False, cookies=dict(cookies))


class SignIn:
    """Sign in with an account."""

    def __init__(self, hass: HomeAssistant, region: str, username: str, trigger: str) -> None:
        """Initialize. trigger is setup, reauthentication or reconfiguration."""
        attempts = hass.data.setdefault(ATTEMPTS, {})
        for key in [key for key, value in attempts.items() if time.time() - value.last > KEEP_ATTEMPTS]:
            del attempts[key]
        self._attempts = attempts.setdefault(account_id(region, username), Attempts())
        self._username = username.strip()
        self._trigger = trigger
        self._profile = profile = REGIONS[Region(region)]
        self._http = async_get_clientsession(hass)
        self.app_version = AppVersion(profile)
        self._auth = Auth(
            self._http,
            lambda cookies: create_login_session(hass, cookies),
            profile,
            self.app_version,
            device_id=str(uuid.uuid4()),
            on_record=self._note,
        )
        # The code belongs to the request for it
        self._nonce = str(uuid.uuid4())

    def _note(self, event: AuthRecord) -> None:
        """Remember an attempt. A failed one is also logged, because there may be no entry with diagnostics yet."""
        self._attempts.last = time.time()
        self._attempts.records.note_authentication(event, None)
        if event.result != "ok":
            LOGGER.warning(
                "Sign-in failed (%s): step %s, HTTP status %s, error codes %s",
                event.result,
                event.step,
                event.status or "none",
                ", ".join(event.codes) or "none",
            )

    async def async_login(self, password: str) -> None:
        """Sign in with the password."""
        self._take_over(await self._auth.async_login(self._username, password, self._trigger))

    async def async_request_code(self, captcha: str) -> None:
        """Request a code by text message."""
        await self._auth.async_request_code(self._username, self._nonce, captcha, self._trigger)

    async def async_login_with_code(self, code: str) -> None:
        """Sign in with the code of the text message."""
        self._take_over(await self._auth.async_login_with_code(self._username, self._nonce, code, self._trigger))

    async def async_check_vehicles(self) -> None:
        """Check that the service lists the vehicles of the account."""
        await Rest(self._http, self._auth, self._profile, self.app_version).async_get_vehicles()

    def _take_over(self, token: Token) -> None:
        """Keep the new session until the entry is set up."""
        self._attempts.token = token
        self._attempts.device_id = self._auth.device_id
        self._attempts.trigger = self._trigger
        self._attempts.app_version = self.app_version.version


def take_attempts(hass: HomeAssistant, unique_id: str | None) -> Attempts | None:
    """Return the attempts of an account. They are not needed here any more afterwards."""
    return hass.data.get(ATTEMPTS, {}).pop(unique_id or "", None)


def merge_attempts(stored: dict[str, Any] | None, attempts: Attempts) -> dict[str, Any]:
    """Return the stored records together with the ones of the attempts."""
    _, new = attempts.records.split(0.0)
    if stored is None:
        return new
    merged = {**stored}
    merged["authentication"] = sorted(
        [*stored.get("authentication", []), *new["authentication"]], key=lambda record: record["time"]
    )
    merged["refusals"] = sorted([*stored.get("refusals", []), *new["refusals"]], key=lambda record: record["time"])
    merged["hourly"] = {**stored.get("hourly", {})}
    for hour, values in new["hourly"].items():
        # The files have the hours as text
        totals = dict(merged["hourly"].get(str(hour), {}))
        for name, value in values.items():
            totals[name] = totals.get(name, 0) + value
        merged["hourly"][str(hour)] = totals
    return merged
