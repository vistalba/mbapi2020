"""App version the integration identifies itself with.

Mercedes-Benz refuses old versions of its app. The configuration of the service says when an update is
required. The newest version is then taken from the app store.
"""

from __future__ import annotations

import asyncio
from email.utils import parsedate_to_datetime
import logging
import re
import time
from typing import Any
import uuid

from aiohttp import ClientError, ClientSession, ClientTimeout

from .regions import LOCALE, OS_NAME, RegionProfile

LOGGER = logging.getLogger(__name__)

CHECK_INTERVAL = 6 * 60 * 60
REQUEST_TIMEOUT = ClientTimeout(total=10)
UPDATE_REQUIRED = frozenset({"FORCE", "INFORM_ALWAYS"})
_STORE_ID = re.compile(r"/id(\d+)")
_VERSION = re.compile(r"\d+(?:\.\d+){1,3}")


class AppVersion:
    """Know the app version to use and the headers that depend on it."""

    def __init__(self, profile: RegionProfile, version: str | None = None) -> None:
        """Initialize with the stored version, if it is newer than the built-in one."""
        self.profile = profile
        self.version = profile.app_version
        if version and _parts(version) > _parts(self.version):
            self.version = version
        self.refused = False
        # Clock of the service minus the own one, in seconds
        self.clock_offset: float | None = None
        self._checked: float | None = None
        self._lock = asyncio.Lock()

    async def async_refresh(self, session: ClientSession, *, force: bool = False) -> bool:
        """Check for a required update, True if the version changed."""
        if not force and not self._is_due():
            return False
        async with self._lock:
            if not force and not self._is_due():
                return False
            config = await self._get_config(session)
            self._checked = time.monotonic()
            update = config.get("forceUpdate") if isinstance(config, dict) else None
            if not isinstance(update, dict):
                return False
            if update.get("status") not in UPDATE_REQUIRED:
                self.refused = False
                return False

            version = await self._get_store_version(session, update.get("storeUrl"))
            if version is None or _parts(version) <= _parts(self.version):
                if not self.refused:
                    LOGGER.warning(
                        "Mercedes-Benz requires a newer app version than %s, but none was found", self.version
                    )
                self.refused = True
                return False
            LOGGER.info("App version changed from %s to %s, as required by Mercedes-Benz", self.version, version)
            self.version = version
            self.refused = False
            return True

    def _is_due(self) -> bool:
        """Return whether the last check is too long ago."""
        return self._checked is None or time.monotonic() - self._checked >= CHECK_INTERVAL

    async def _get_config(self, session: ClientSession) -> Any:
        """Return the configuration of the service, None if it is not available."""
        headers = self.oauth_headers(
            {
                "Ris-Os-Name": OS_NAME,
                "Ris-Os-Version": self.profile.os_version,
                "X-Locale": LOCALE,
                "X-Trackingid": str(uuid.uuid4()),
                "X-Sessionid": str(uuid.uuid4()),
                "Content-Type": "application/json",
                "Accept-Language": LOCALE,
            }
        )
        return await self._get_json(session, f"{self.profile.rest_url}/v1/config", headers=headers)

    async def _get_store_version(self, session: ClientSession, store_url: Any) -> str | None:
        """Return the version in the app store."""
        match = _STORE_ID.search(store_url) if isinstance(store_url, str) else None
        if match is None:
            return None
        answer = await self._get_json(
            session,
            "https://itunes.apple.com/lookup",
            params={"id": match.group(1), "country": self.profile.store_country},
        )
        results = answer.get("results") if isinstance(answer, dict) else None
        if not isinstance(results, list) or not results or not isinstance(results[0], dict):
            return None
        version = results[0].get("version")
        return version if isinstance(version, str) and _VERSION.fullmatch(version) else None

    async def _get_json(self, session: ClientSession, url: str, **kwargs: Any) -> Any:
        """Return a JSON answer, None if there is none."""
        try:
            async with session.get(url, timeout=REQUEST_TIMEOUT, **kwargs) as response:
                self.note_date(response.headers.get("Date"))
                if response.status >= 400:
                    LOGGER.debug("App version check: HTTP %s", response.status)
                    return None
                return await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as err:
            LOGGER.debug("App version check failed: %s", type(err).__name__)
            return None

    def note_date(self, date: str | None) -> None:
        """Compare the clocks. The used hours are only right if they agree."""
        if date is None:
            return
        try:
            self.clock_offset = round(parsedate_to_datetime(date).timestamp() - time.time(), 1)
        except ValueError:
            LOGGER.debug("The answer has an unknown date")

    def oauth_headers(self, headers: dict[str, str]) -> dict[str, str]:
        """Return the headers of a login request with the identity of the app."""
        return {
            **headers,
            "X-Applicationname": self.profile.app_name,
            "Ris-Application-Version": self.version,
            "Ris-Sdk-Version": self.profile.sdk_version,
            "User-Agent": self.profile.oauth_user_agent.format(version=self.version),
        }

    def rest_headers(self, headers: dict[str, str]) -> dict[str, str]:
        """Return the headers of a REST request with the identity of the app."""
        version = self.version
        # The build number is known only for the built-in version
        if self.profile.app_build and version == self.profile.app_version:
            version = f"{version} ({self.profile.app_build})"
        return {
            **headers,
            "X-ApplicationName": self.profile.app_name,
            "ris-application-version": version,
            "ris-sdk-version": self.profile.sdk_version,
            "User-Agent": self.profile.rest_user_agent.format(version=self.version),
        }

    def socket_headers(self, headers: dict[str, str]) -> dict[str, str]:
        """Return the headers of a handshake with the identity of the app."""
        return {
            **headers,
            "X-ApplicationName": self.profile.app_name,
            "ris-application-version": self.version,
            "ris-sdk-version": self.profile.sdk_version,
            "User-Agent": self.profile.socket_user_agent.format(version=self.version),
            **self.profile.socket_headers,
        }


def _parts(version: str) -> tuple[int, ...]:
    """Return a version as numbers, to compare it."""
    return tuple(int(part) for part in version.split(".") if part.isdigit())
