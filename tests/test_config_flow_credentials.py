"""The credentials step: reauth stays on its account, network errors are named as such."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientConnectionError
import pytest

from custom_components.mbapi2020.config_flow import ConfigFlow
from custom_components.mbapi2020.const import CONF_REGION, REGION_EUROPE
from custom_components.mbapi2020.errors import MBAuthError, MBAuthTemporaryError
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME

from .test_oauth_timeout import make_oauth, make_session

USERNAME = "driver@example.invalid"
TOKEN = {"access_token": "test-token"}


def make_flow(*, reauth: bool) -> ConfigFlow:
    """Return a flow that has reached the credentials step."""
    flow = ConfigFlow()
    flow.hass = MagicMock()
    flow.context = {}
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = MagicMock()  # noqa: SLF001
    flow._region = REGION_EUROPE  # noqa: SLF001
    if reauth:
        flow._reauth_mode = True  # noqa: SLF001
        flow._reauth_entry = SimpleNamespace(  # noqa: SLF001
            entry_id="test-entry", data={CONF_USERNAME: USERNAME, CONF_REGION: REGION_EUROPE}
        )
    return flow


def submit(flow: ConfigFlow, username: str, login: AsyncMock) -> dict:
    """Submit the credentials form with a stubbed login."""
    client = SimpleNamespace(oauth=SimpleNamespace(async_login_new=login, _device_guid="test-guid"))
    with (
        patch("custom_components.mbapi2020.config_flow.Client", return_value=client),
        patch("custom_components.mbapi2020.config_flow.async_get_clientsession"),
    ):
        return asyncio.run(flow.async_step_credentials({CONF_USERNAME: username, CONF_PASSWORD: "test-password"}))


def test_reauth_refuses_another_account_and_recovers() -> None:
    """Another account is refused before any login, the right one still finishes the flow."""
    flow = make_flow(reauth=True)
    login = AsyncMock(return_value=TOKEN)

    result = submit(flow, "someone-else@example.invalid", login)

    assert result["errors"] == {"base": "wrong_account"}
    login.assert_not_awaited()
    flow.hass.config_entries.async_update_entry.assert_not_called()

    result = submit(flow, USERNAME, login)

    assert result["reason"] == "reauth_successful"
    flow.hass.config_entries.async_update_entry.assert_called_once()


def test_reauth_ignores_case_and_spaces() -> None:
    """The same account typed slightly differently is accepted."""
    flow = make_flow(reauth=True)

    result = submit(flow, f" {USERNAME.upper()} ", AsyncMock(return_value=TOKEN))

    assert result["reason"] == "reauth_successful"


def test_unique_id_has_no_surrounding_spaces() -> None:
    """A space around the name must not make the same account look like a new one."""
    flow = make_flow(reauth=False)

    submit(flow, f" {USERNAME} ", AsyncMock(return_value=TOKEN))

    flow.async_set_unique_id.assert_awaited_once_with(f"{USERNAME}-{REGION_EUROPE}")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (MBAuthTemporaryError("HTTP 503"), "cannot_connect"),
        (MBAuthError("rejected"), "invalid_auth"),
    ],
)
def test_login_errors_are_told_apart(error: Exception, expected: str) -> None:
    """Only a rejected login blames the credentials."""
    result = submit(make_flow(reauth=False), USERNAME, AsyncMock(side_effect=error))

    assert result["errors"] == {"base": expected}


@pytest.mark.parametrize("error", [ClientConnectionError(), TimeoutError(), MBAuthTemporaryError("HTTP 503")])
def test_login_reports_network_errors_as_temporary(error: Exception) -> None:
    """The login does not turn a connection problem into an MBAuthError."""
    oauth, _, _ = make_oauth(make_session())
    oauth._get_authorization_resume = AsyncMock(side_effect=error)  # noqa: SLF001

    with (
        patch("custom_components.mbapi2020.oauth.async_create_clientsession"),
        patch("custom_components.mbapi2020.oauth.aiohttp.CookieJar"),
        pytest.raises(MBAuthTemporaryError),
    ):
        asyncio.run(oauth.async_login_new(USERNAME, "test-password"))
