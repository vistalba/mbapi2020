"""The dialogs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession
import pytest

from custom_components.mb_connect import captcha
from custom_components.mb_connect.const import DOMAIN
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.const import CONF_CODE, CONF_PASSWORD, CONF_PIN, CONF_REGION, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr

from .conftest import AddEntry, wait_for
from .server import PASSWORD, USERNAME, VIN, MercedesServer

CREDENTIALS = {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD, "store_password": True}
PHONE = "13800000000"
type Submit = Callable[[dict[str, Any]], Awaitable[Any]]


async def _start(hass: HomeAssistant, region: str = "europe") -> tuple[Any, Submit]:
    """Open the dialog and choose the region."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "user")

    async def _submit(data: dict[str, Any]) -> Any:
        """Send the input of a step."""
        return await hass.config_entries.flow.async_configure(result["flow_id"], data)

    return await _submit({CONF_REGION: region}), _submit


async def test_setup(hass: HomeAssistant, server: MercedesServer) -> None:
    """An account is set up. The new session of the dialog is used, so there is only one login."""
    result, submit = await _start(hass)
    assert result["step_id"] == "credentials"
    result = await submit({**CREDENTIALS, CONF_USERNAME: f" {USERNAME} ", CONF_PIN: "1234"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.title == USERNAME
    assert entry.unique_id == f"europe_{USERNAME}"
    assert dict(entry.data) == {CONF_REGION: "europe", CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
    assert dict(entry.options) == {CONF_PIN: "1234"}
    await hass.async_block_till_done()
    await wait_for(lambda: server.handshakes)
    assert entry.state is ConfigEntryState.LOADED
    assert server.requests["POST /ciam/auth/login/pass"] == 1
    records = entry.runtime_data.records
    assert [record["kind"] for record in records.authentication] == ["password"]
    assert "lost" not in str(records.info)


async def test_password_is_not_stored(hass: HomeAssistant, server: MercedesServer) -> None:
    """The user can keep the password out of Home Assistant."""
    _, submit = await _start(hass)
    result = await submit({**CREDENTIALS, "store_password": False})
    assert CONF_PASSWORD not in result["result"].data


@pytest.mark.parametrize(
    ("path", "status", "answer", "error"),
    [
        ("login/pass", 401, {}, "invalid_auth"),
        ("login/pass", 429, {}, "rate_limited"),
        ("login/pass", 500, {}, "cannot_connect"),
        ("login/pass", 200, {"result": "GOTO_LOGIN_OTP"}, "two_factor"),
        ("login/pass", 200, {"result": "SOMETHING_NEW"}, "cannot_connect"),
        ("login/pass", 200, {"result": "GOTO_LOGIN_LEGAL_TEXTS"}, "legal_terms"),
        ("/v2/vehicles", 500, {}, "cannot_connect"),
    ],
)
async def test_errors(
    hass: HomeAssistant, server: MercedesServer, path: str, status: int, answer: dict[str, Any], error: str
) -> None:
    """Each problem has its own message, and the user can try again."""
    server.answers[path] = (status, answer)
    if error == "legal_terms":
        server.answers["saveLoginConsent"] = (200, {"result": "NO"})
    _, submit = await _start(hass)
    result = await submit(CREDENTIALS)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    # Secrets are not sent back to the browser
    assert PASSWORD not in str(result["data_schema"].schema)

    server.answers.clear()
    result = await submit(CREDENTIALS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    results = [record["result"] for record in result["result"].runtime_data.records.authentication]
    assert results[-1] == "ok"
    assert len(results) == (1 if path == "/v2/vehicles" else 2) or path == "/v2/vehicles"


async def test_unexpected_error(hass: HomeAssistant, server: MercedesServer, caplog: pytest.LogCaptureFixture) -> None:
    """The dialog stays open after an error nobody expects."""
    _, submit = await _start(hass)
    with patch("custom_components.mb_connect.sign_in.SignIn.async_login", side_effect=KeyError):
        result = await submit(CREDENTIALS)
    assert result["errors"] == {"base": "unknown"}
    assert "Unexpected error" in caplog.text
    caplog.clear()


async def test_legal_terms_accepted(hass: HomeAssistant, server: MercedesServer) -> None:
    """New legal terms are confirmed, as the reference does."""
    server.answers["login/pass"] = (200, {"result": "GOTO_LOGIN_LEGAL_TEXTS", "homeCountry": "CH"})
    server.answers["saveLoginConsent"] = (200, {"result": "RESUME2OIDCP", "token": "login"})
    _, submit = await _start(hass)
    result = await submit(CREDENTIALS)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_invalid_pin(hass: HomeAssistant, server: MercedesServer) -> None:
    """A PIN has four digits."""
    _, submit = await _start(hass)
    result = await submit({**CREDENTIALS, CONF_PIN: "12a4"})
    assert result["errors"] == {CONF_PIN: "invalid_pin"}
    assert not server.requests["POST /ciam/auth/login/pass"]


async def test_account_exists(hass: HomeAssistant, add_entry: AddEntry) -> None:
    """An account can be set up once."""
    await add_entry()
    _, submit = await _start(hass)
    result = await submit({**CREDENTIALS, CONF_USERNAME: USERNAME.upper()})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "already_configured")


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_renew_credentials(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, source: str) -> None:
    """New credentials replace the old ones, the options stay."""
    entry = await add_entry({CONF_PIN: "1234"})
    server.password = "new"
    context = {"source": source, "entry_id": entry.entry_id}
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context=context, data=dict(entry.data) if source == SOURCE_REAUTH else None
    )
    assert result["step_id"] == "credentials"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS | {CONF_PASSWORD: "new"})
    reason = "reauth_successful" if source == SOURCE_REAUTH else "reconfigure_successful"
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, reason)
    await hass.async_block_till_done()
    await wait_for(lambda: server.handshakes == 2)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_PASSWORD] == "new"
    assert entry.options[CONF_PIN] == "1234"
    account = entry.runtime_data
    # The new login starts a new session, the hours of the old one do not count any more
    assert account.records.authentication[-1]["trigger"] == (
        "reauthentication" if source == SOURCE_REAUTH else "reconfiguration"
    )
    assert account.budget.used <= 1


async def test_renew_with_another_account(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The account of an entry cannot change."""
    entry = await add_entry()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], CREDENTIALS | {CONF_USERNAME: "other@example.com"}
    )
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "wrong_account")


# China


async def _solve(result: Any, token: str = "solved") -> tuple[int, str]:
    """Open the address the captcha page returns to."""
    query = parse_qs(urlsplit(result["url"]).query)
    url = f"{query['ha'][0]}/api/{DOMAIN}/captcha/{query['flow'][0]}"
    async with ClientSession() as http, http.get(url, params={"token": token}) as response:
        return response.status, await response.text()


@pytest.fixture(name="own_url")
async def own_url_fixture(hass: HomeAssistant) -> None:
    """Let Home Assistant know its address."""
    port = hass.http.server_port
    hass.config.internal_url = hass.config.external_url = None
    hass.config.api.local_ip = "127.0.0.1"
    hass.config.internal_url = f"http://127.0.0.1:{port}"
    await hass.http.start()


def _progress(hass: HomeAssistant) -> Any:
    """Return the open dialog."""
    return hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]


@pytest.mark.usefixtures("own_url")
async def test_setup_china(hass: HomeAssistant, server: MercedesServer) -> None:
    """The sign-in in China uses a captcha and a code by text message."""
    result, submit = await _start(hass, "china")
    assert result["step_id"] == "phone"
    result = await submit({CONF_USERNAME: PHONE})
    assert (result["type"], result["step_id"]) == (FlowResultType.EXTERNAL_STEP, "captcha")
    assert (await _solve(result, ""))[0] == 400
    assert (await _solve(result, "x" * 2000))[0] == 400
    assert (await _solve(result))[0] == 200
    await wait_for(lambda: _progress(hass)["step_id"] == "code")
    assert server.requests["POST /v1/login"] == 1
    assert (await _solve(result))[0] == 404

    # The dialog in the browser asks for the next form
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "code")
    result = await submit({CONF_CODE: "000000"})
    assert result["errors"] == {"base": "invalid_code"}
    result = await submit({CONF_CODE: server.code})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(result["result"].data) == {CONF_REGION: "china", CONF_USERNAME: PHONE}


@pytest.mark.usefixtures("own_url")
async def test_new_code(hass: HomeAssistant, server: MercedesServer) -> None:
    """Without a code the dialog goes back to request another one."""
    _, submit = await _start(hass, "china")
    await _solve(await submit({CONF_USERNAME: PHONE}))
    await wait_for(lambda: _progress(hass)["step_id"] == "code")
    result = await submit({})
    assert result["step_id"] == "phone"


@pytest.mark.usefixtures("own_url")
@pytest.mark.parametrize(
    ("status", "answer", "step", "error"),
    [
        (429, {}, "captcha", "rate_limited"),
        (500, {}, "captcha", "pinrequest_failed"),
        (400, {"code": "RIS_CIAM_INVALID"}, "captcha", "pinrequest_failed"),
    ],
)
async def test_code_not_sent(
    hass: HomeAssistant, server: MercedesServer, status: int, answer: dict[str, Any], step: str, error: str
) -> None:
    """The captcha page opens again with a message."""
    server.answers["/v1/login"] = (status, answer)
    _, submit = await _start(hass, "china")
    await _solve(await submit({CONF_USERNAME: PHONE}))
    await wait_for(lambda: server.requests["POST /v1/login"])
    await hass.async_block_till_done()
    flow = hass.config_entries.flow.async_get(_progress(hass)["flow_id"])
    assert flow["step_id"] == step
    current = hass.config_entries.flow._progress[flow["flow_id"]].cur_step
    assert parse_qs(urlsplit(current["url"]).query)["e"] == [error]


@pytest.mark.usefixtures("own_url")
async def test_captcha_not_done(hass: HomeAssistant, server: MercedesServer) -> None:
    """The dialog does not continue without the captcha, or with an old result."""
    _, submit = await _start(hass, "china")
    result = await submit({CONF_USERNAME: PHONE})
    result = await submit({})
    assert parse_qs(urlsplit(result["url"]).query)["e"] == ["captcha_not_done"]
    with patch.object(captcha, "TOKEN_TTL", -1):
        await _solve(result)
        await hass.async_block_till_done()
    assert not server.requests["POST /v1/login"]
    assert _progress(hass)["step_id"] == "captcha"


@pytest.mark.usefixtures("own_url")
async def test_unknown_phone_number(hass: HomeAssistant, server: MercedesServer) -> None:
    """Another captcha does not help with a wrong number."""
    server.answers["/v1/login"] = (400, {"code": "3008"})
    _, submit = await _start(hass, "china")
    await _solve(await submit({CONF_USERNAME: PHONE}))
    await wait_for(lambda: _progress(hass)["step_id"] == "phone")
    result = await hass.config_entries.flow.async_configure(_progress(hass)["flow_id"])
    assert result["errors"] == {"base": "invalid_username"}


async def test_no_address(hass: HomeAssistant, server: MercedesServer) -> None:
    """The captcha page needs to know the way back."""
    _, submit = await _start(hass, "china")
    with patch.object(captcha, "get_url", side_effect=captcha.NoURLAvailableError):
        result = await submit({CONF_USERNAME: PHONE})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "captcha_url_unavailable")


@pytest.mark.usefixtures("own_url")
async def test_address_lost(hass: HomeAssistant, server: MercedesServer) -> None:
    """The dialog returns to the phone number if the page cannot be opened again."""
    _, submit = await _start(hass, "china")
    await submit({CONF_USERNAME: PHONE})
    with patch.object(captcha, "get_url", side_effect=captcha.NoURLAvailableError):
        result = await submit({})
    assert result["type"] is FlowResultType.EXTERNAL_STEP_DONE
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["errors"] == {"base": "cannot_connect"}


async def test_reauth_china(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """An account in China has no password, so the user signs in again when the session is lost."""
    entry = await add_entry(connected=False, **{CONF_REGION: "china", CONF_USERNAME: PHONE, CONF_PASSWORD: None})
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert _progress(hass)["step_id"] == "phone"
    result = await hass.config_entries.flow.async_configure(_progress(hass)["flow_id"], {CONF_USERNAME: "139"})
    assert result["reason"] == "wrong_account"


# Options


async def _options(hass: HomeAssistant, entry: Any, **changes: Any) -> Any:
    """Change options."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    values = {
        "excluded_vehicles": [],
        "pause_hour": "2",
        "skip_capability_check": False,
        "convert_position": False,
        "recording": False,
    }
    return await hass.config_entries.options.async_configure(result["flow_id"], values | changes)


async def test_options(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The options are saved. The PIN is never shown, but it can be replaced and removed."""
    entry = await add_entry()
    result = await _options(hass, entry, **{CONF_PIN: "abc"})
    assert result["errors"] == {CONF_PIN: "invalid_pin"}
    result = await _options(hass, entry, **{CONF_PIN: "4321"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_PIN] == "4321"
    assert entry.options["pause_hour"] == 2
    assert entry.options["pause_length"] == 6

    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert "4321" not in str([(key, key.description) for key in form["data_schema"].schema])
    assert [option["value"] for option in form["data_schema"].schema["excluded_vehicles"].config["options"]] == [VIN]
    await _options(hass, entry, pause_hour="5")
    assert entry.options[CONF_PIN] == "4321"
    await _options(hass, entry, remove_pin=True)
    assert CONF_PIN not in entry.options
    await hass.async_block_till_done()
    assert server.handshakes == 1


async def test_options_with_excluded_vehicle(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """An excluded vehicle stays in the list, so that it can come back."""
    entry = await add_entry({"excluded_vehicles": [VIN]})
    form = await hass.config_entries.options.async_init(entry.entry_id)
    (option,) = form["data_schema"].schema["excluded_vehicles"].config["options"]
    assert option["value"] == VIN
    assert VIN not in option["label"]


@pytest.mark.usefixtures("own_url")
async def test_vehicles_not_available_after_the_code(hass: HomeAssistant, server: MercedesServer) -> None:
    """A problem after the code shows up in the dialog."""
    _, submit = await _start(hass, "china")
    result = await submit({CONF_USERNAME: PHONE})
    await _solve(result)
    await _solve(result)
    await wait_for(lambda: _progress(hass)["step_id"] == "code")
    server.answers["/v2/vehicles"] = (500, {})
    result = await submit({CONF_CODE: server.code})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_captcha_for_a_closed_dialog(hass: HomeAssistant) -> None:
    """A dialog that is closed in the meantime is no error."""
    await captcha._async_resume(hass, "unknown")


async def test_options_with_devices(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Vehicles of other integrations on the same device are ignored, and it works without a connection."""
    entry = await add_entry()
    registry = dr.async_get(hass)
    device = next(d for d in dr.async_entries_for_config_entry(registry, entry.entry_id) if d.via_device_id)
    registry.async_update_device(device.id, new_identifiers={*device.identifiers, ("other", "x")})
    await hass.config_entries.async_unload(entry.entry_id)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert [option["value"] for option in form["data_schema"].schema["excluded_vehicles"].config["options"]] == [VIN]
