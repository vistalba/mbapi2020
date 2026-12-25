"""A token rejected while the integration runs starts the reauth flow."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.mbapi2020 import websocket as websocket_module
from custom_components.mbapi2020.coordinator import MBAPI2020DataUpdateCoordinator
from custom_components.mbapi2020.errors import MBAuthError, MBAuthTemporaryError
from custom_components.mbapi2020.websocket import Websocket
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from .conftest import SYNTH_VIN


def make_coordinator(error: Exception) -> MBAPI2020DataUpdateCoordinator:
    """Return a coordinator whose poll fails with the given error."""
    coordinator = object.__new__(MBAPI2020DataUpdateCoordinator)
    coordinator.entry_setup_complete = True
    coordinator.client = SimpleNamespace(
        cars={SYNTH_VIN: SimpleNamespace()}, update_poll_states=AsyncMock(side_effect=error)
    )
    return coordinator


def test_coordinator_passes_auth_errors_on() -> None:
    """Home Assistant only starts a reauth for ConfigEntryAuthFailed."""
    coordinator = make_coordinator(MBAuthError("rejected"))

    with pytest.raises(ConfigEntryAuthFailed):
        asyncio.run(coordinator._async_update_data())  # noqa: SLF001


@pytest.mark.parametrize("error", [MBAuthTemporaryError("HTTP 503"), KeyError("x")])
def test_coordinator_reports_other_errors_as_update_failed(error: Exception) -> None:
    """Any other failure is an UpdateFailed, which is logged once and not as a reauth."""
    coordinator = make_coordinator(error)

    with pytest.raises(UpdateFailed) as raised:
        asyncio.run(coordinator._async_update_data())  # noqa: SLF001

    assert raised.value.__cause__ is error


@pytest.mark.parametrize(
    ("error", "reauth_expected"),
    [(MBAuthError("rejected"), True), (MBAuthTemporaryError("HTTP 503"), False)],
)
def test_websocket_starts_reauth_only_for_auth_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception, reauth_expected: bool
) -> None:
    """Both errors keep the backoff, only a rejected token asks the user to log in."""
    entry = MagicMock()
    socket = Websocket.__new__(Websocket)  # bypass __init__: no hass, no session, no network
    socket._LOGGER = MagicMock()  # noqa: SLF001
    socket._hass = MagicMock()  # noqa: SLF001
    socket.oauth = SimpleNamespace(_config_entry=entry)
    socket.is_stopping = False
    socket.ws_connect_retry_counter = 0
    socket.component_reload_watcher = SimpleNamespace(trigger=AsyncMock())
    socket._websocket_handler = AsyncMock(side_effect=error)  # noqa: SLF001

    async def stop_after_first_wait(_delay: float) -> None:
        socket.is_stopping = True

    monkeypatch.setattr(websocket_module.asyncio, "sleep", stop_after_first_wait)

    asyncio.run(socket._start_websocket_handler(SimpleNamespace(closed=False)))  # noqa: SLF001

    assert socket.ws_connect_retry_counter == 1
    if reauth_expected:
        entry.async_start_reauth.assert_called_once_with(socket._hass)  # noqa: SLF001
    else:
        entry.async_start_reauth.assert_not_called()
