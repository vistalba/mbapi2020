"""Request for the current status of a vehicle, like pull to refresh in the app."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .api.messages import refresh_request
from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import VehicleCoordinator

LOGGER = logging.getLogger(__name__)

ANSWER_TIMEOUT = 10.0
REFRESH_INTERVAL = 60.0
# The values follow in a message of their own after the answer
VALUES_DELAY = 5.0
# Values whose times show whether the refresh brought newer ones
SAMPLES = {"position": "positionLat", "odometer": "odo", "state_of_charge": "soc"}

SUCCESS = "success"
FAILURE = "failure"


class StatusRefresh:
    """The one request an account can have at a time, because the answer does not name the vehicle."""

    def __init__(self) -> None:
        """Initialize."""
        self._answer: asyncio.Future[str] | None = None
        self._last: float | None = None

    def note_state(self, state: str) -> None:
        """Take over the progress. Only a success or a failure ends the request."""
        LOGGER.debug("Refresh of the vehicle status: %s", state)
        if state in (SUCCESS, FAILURE) and self._answer is not None and not self._answer.done():
            self._answer.set_result(state)

    async def async_request(self, coordinator: VehicleCoordinator) -> dict[str, Any]:
        """Request the status and return the times of some values before and after."""
        if coordinator.vehicle.connectivity != "BUILTIN" and not coordinator.account.skip_capability_check:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="refresh_not_supported")
        if self._answer is not None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="refresh_running")
        now = time.monotonic()
        if self._last is not None and (wait := self._last + REFRESH_INTERVAL - now) > 0:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="refresh_limit",
                translation_placeholders={"seconds": str(int(wait) + 1)},
            )

        before = _times(coordinator)
        self._answer = asyncio.get_running_loop().create_future()
        try:
            await coordinator.async_send_message(refresh_request(coordinator.vin))
            # A request that was not sent does not count
            self._last = time.monotonic()
            try:
                async with asyncio.timeout(ANSWER_TIMEOUT):
                    state = await self._answer
            except TimeoutError:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="refresh_no_answer") from None
            if state != SUCCESS:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="refresh_failed")
            await asyncio.sleep(VALUES_DELAY)
        finally:
            self._answer = None
        after = _times(coordinator)
        LOGGER.debug("Times of the values before and after the refresh: %s, %s", before, after)
        return {"state": state, "before": before, "after": after}


def _times(coordinator: VehicleCoordinator) -> dict[str, str | None]:
    """Return when the vehicle measured some values."""
    times = {}
    for name, key in SAMPLES.items():
        attribute = coordinator.vehicle.get(key)
        known = attribute is not None and attribute.timestamp
        times[name] = datetime.fromtimestamp(attribute.timestamp, UTC).isoformat() if attribute and known else None
    return times
