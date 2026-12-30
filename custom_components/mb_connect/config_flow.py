"""Dialogs: setup, new credentials and options."""

from __future__ import annotations

from collections.abc import Awaitable, Mapping
import logging
import re
from typing import Any

import probatio

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_CODE, CONF_PASSWORD, CONF_PIN, CONF_REGION, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api.errors import ApiError, AuthError, InvalidUsernameError, LegalTermsError, RateLimitedError, TwoFactorError
from .api.regions import REGIONS, Region
from .api.util import mask_vin
from .captcha import async_register_view, page_url, take_token
from .const import (
    CONF_CONVERT_POSITION,
    CONF_EXCLUDED_VEHICLES,
    CONF_PAUSE_HOUR,
    CONF_PAUSE_LENGTH,
    CONF_RECORDING,
    CONF_REPORT_UNKNOWN_DATA,
    CONF_SKIP_CAPABILITY_CHECK,
    CONF_STORE_PASSWORD,
    DEFAULT_PAUSE_HOUR,
    DEFAULT_PAUSE_LENGTH,
    DOMAIN,
    PAUSE_LENGTHS,
)
from .sign_in import SignIn, account_id

LOGGER = logging.getLogger(__name__)

CONF_REMOVE_PIN = "remove_pin"
PIN_FORMAT = re.compile(r"[0-9]{4}")
TRIGGERS = {SOURCE_REAUTH: "reauthentication", SOURCE_RECONFIGURE: "reconfiguration"}

USERNAME = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="username"))
PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password"))
SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off"))

REGION_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_REGION, default=str(Region.EUROPE)): SelectSelector(
            SelectSelectorConfig(options=[str(region) for region in Region], translation_key="region")
        )
    }
)
CREDENTIALS = {probatio.Required(CONF_USERNAME): USERNAME, probatio.Required(CONF_PASSWORD): PASSWORD}
CREDENTIALS_SCHEMA = probatio.Schema(
    CREDENTIALS | {probatio.Required(CONF_STORE_PASSWORD, default=True): BooleanSelector()}
)
SETUP_SCHEMA = CREDENTIALS_SCHEMA.extend({probatio.Optional(CONF_PIN): SECRET})
PHONE_SCHEMA = probatio.Schema({probatio.Required(CONF_USERNAME): USERNAME})
CODE_SCHEMA = probatio.Schema(
    {probatio.Optional(CONF_CODE): TextSelector(TextSelectorConfig(autocomplete="one-time-code"))}
)


def _error_key(err: ApiError, rejected: str) -> str:
    """Return the message for a failed sign-in."""
    if isinstance(err, RateLimitedError):
        return "rate_limited"
    if isinstance(err, TwoFactorError):
        return "two_factor"
    if isinstance(err, LegalTermsError):
        return "legal_terms"
    if isinstance(err, InvalidUsernameError):
        return "invalid_username"
    return rejected if isinstance(err, AuthError) else "cannot_connect"


async def _async_try(action: Awaitable[None], rejected: str) -> str | None:
    """Run a part of the sign-in and return the message if it fails."""
    try:
        await action
    except ApiError as err:
        # The records of the sign-in have the details, and the log has a line for it
        return _error_key(err, rejected)
    except Exception:  # noqa: BLE001 - the dialog has to stay open
        LOGGER.exception("Unexpected error during the sign-in")
        return "unknown"
    return None


class MercedesConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up an account or renew its credentials."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize."""
        self._region = str(Region.EUROPE)
        self._username = ""
        self._options: dict[str, Any] = {}
        self._sign_in: SignIn | None = None
        self._phone_error: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options dialog."""
        return MercedesOptionsFlow()

    @property
    def _entry(self) -> ConfigEntry | None:
        """Return the entry that gets new credentials, None at the setup."""
        if self.source == SOURCE_REAUTH:
            return self._get_reauth_entry()
        return self._get_reconfigure_entry() if self.source == SOURCE_RECONFIGURE else None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the region."""
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=REGION_SCHEMA)
        self._region = user_input[CONF_REGION]
        return await self._async_step_sign_in()

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Renew the credentials that Mercedes-Benz has rejected."""
        self._region, self._username = entry_data[CONF_REGION], entry_data[CONF_USERNAME]
        return await self._async_step_sign_in()

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the credentials."""
        data = self._get_reconfigure_entry().data
        self._region, self._username = data[CONF_REGION], data[CONF_USERNAME]
        return await self._async_step_sign_in()

    async def _async_step_sign_in(self) -> ConfigFlowResult:
        """Continue with the kind of sign-in of the region."""
        if REGIONS[Region(self._region)].code_login:
            return await self.async_step_phone()
        return await self.async_step_credentials()

    async def _async_check_account(self, username: str) -> ConfigFlowResult | None:
        """Refuse an account that exists already, or another one than before."""
        self._username = username.strip()
        await self.async_set_unique_id(account_id(self._region, self._username), raise_on_progress=False)
        if (entry := self._entry) is None:
            self._abort_if_unique_id_configured()
        elif entry.unique_id != self.unique_id:
            return self.async_abort(reason="wrong_account")
        return None

    def _create_sign_in(self) -> SignIn:
        """Return a new sign-in."""
        return SignIn(self.hass, self._region, self._username, TRIGGERS.get(self.source or "", "setup"))

    async def async_step_credentials(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Sign in with the password."""
        errors: dict[str, str] = {}
        entry = self._entry
        if user_input is not None:
            if (result := await self._async_check_account(user_input[CONF_USERNAME])) is not None:
                return result
            pin = user_input.get(CONF_PIN, "").strip()
            if pin and not PIN_FORMAT.fullmatch(pin):
                errors[CONF_PIN] = "invalid_pin"
            else:
                sign_in, password = self._create_sign_in(), user_input[CONF_PASSWORD]
                error = await _async_try(sign_in.async_login(password), "invalid_auth") or await _async_try(
                    sign_in.async_check_vehicles(), "cannot_connect"
                )
                if error is None:
                    self._options = {CONF_PIN: pin} if pin else {}
                    return self._finish({CONF_PASSWORD: password} if user_input[CONF_STORE_PASSWORD] else {})
                errors["base"] = error
        suggested = user_input or {
            CONF_USERNAME: self._username,
            CONF_STORE_PASSWORD: entry is None or CONF_PASSWORD in entry.data,
        }
        return self.async_show_form(
            step_id="credentials",
            data_schema=self.add_suggested_values_to_schema(
                SETUP_SCHEMA if entry is None else CREDENTIALS_SCHEMA,
                {key: value for key, value in suggested.items() if key not in (CONF_PASSWORD, CONF_PIN)},
            ),
            errors=errors,
        )

    # China

    async def async_step_phone(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the phone number."""
        if user_input is not None:
            if (result := await self._async_check_account(user_input[CONF_USERNAME])) is not None:
                return result
            # The code belongs to the device and the request, so the sign-in stays the same until the end
            self._sign_in = self._create_sign_in()
            return await self.async_step_captcha()
        errors = {"base": self._phone_error} if self._phone_error else {}
        self._phone_error = None
        return self.async_show_form(
            step_id="phone",
            data_schema=self.add_suggested_values_to_schema(PHONE_SCHEMA, {CONF_USERNAME: self._username}),
            errors=errors,
        )

    async def async_step_captcha(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Open the captcha page, and request the code when it is done."""
        async_register_view(self.hass)
        if user_input is None:
            if (url := page_url(self.hass, self.flow_id)) is None:
                return self.async_abort(reason="captcha_url_unavailable")
            return self._show_captcha(url)
        assert self._sign_in is not None
        if (token := take_token(self.hass, self.flow_id)) is None:
            error: str | None = "captcha_not_done"
        else:
            error = await _async_try(self._sign_in.async_request_code(token), "pinrequest_failed")
        if error is None:
            return self.async_external_step_done(next_step_id="code")
        if error != "invalid_username":
            error = error if error in ("captcha_not_done", "rate_limited") else "pinrequest_failed"
            if (url := page_url(self.hass, self.flow_id, error)) is not None:
                return self._show_captcha(url)
        # Another captcha would not help here
        self._phone_error = "invalid_username" if error == "invalid_username" else "cannot_connect"
        return self.async_external_step_done(next_step_id="phone")

    def _show_captcha(self, url: str) -> ConfigFlowResult:
        """Open the captcha page."""
        return self.async_external_step(step_id="captcha", url=url, description_placeholders={"url": url})

    async def async_step_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Sign in with the code of the text message."""
        errors: dict[str, str] = {}
        if user_input is not None:
            # Without a code the user wants a new one
            if not (code := user_input.get(CONF_CODE, "").strip()):
                return await self.async_step_phone()
            assert self._sign_in is not None
            error = await _async_try(self._sign_in.async_login_with_code(code), "invalid_code") or await _async_try(
                self._sign_in.async_check_vehicles(), "cannot_connect"
            )
            if error is None:
                return self._finish({})
            errors["base"] = error
        return self.async_show_form(step_id="code", data_schema=CODE_SCHEMA, errors=errors)

    # End

    @callback
    def _finish(self, secret: dict[str, Any]) -> ConfigFlowResult:
        """Create the entry, or update it and set it up again."""
        data = {CONF_REGION: self._region, CONF_USERNAME: self._username, **secret}
        if (entry := self._entry) is None:
            return self.async_create_entry(title=self._username, data=data, options=self._options)
        self.hass.config_entries.async_update_entry(entry, data=data)
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(
            reason="reauth_successful" if self.source == SOURCE_REAUTH else "reconfigure_successful"
        )


class MercedesOptionsFlow(OptionsFlow):
    """Change the options. They are active at once and need no new connection."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show and save the options."""
        options = self.config_entry.options
        errors: dict[str, str] = {}
        if user_input is not None:
            pin = user_input.pop(CONF_PIN, "").strip()
            remove = user_input.pop(CONF_REMOVE_PIN, False)
            if pin and not PIN_FORMAT.fullmatch(pin):
                errors[CONF_PIN] = "invalid_pin"
            else:
                pin = pin or ("" if remove else options.get(CONF_PIN, ""))
                user_input[CONF_PAUSE_HOUR] = int(user_input[CONF_PAUSE_HOUR])
                user_input[CONF_PAUSE_LENGTH] = int(user_input[CONF_PAUSE_LENGTH])
                return self.async_create_entry(data=user_input | ({CONF_PIN: pin} if pin else {}))

        fields: dict[probatio.Marker, Any] = {probatio.Optional(CONF_PIN): SECRET}
        if options.get(CONF_PIN):
            fields[probatio.Optional(CONF_REMOVE_PIN, default=False)] = BooleanSelector()
        fields |= {
            probatio.Optional(CONF_EXCLUDED_VEHICLES, default=[]): SelectSelector(
                SelectSelectorConfig(options=self._vehicles(), multiple=True, mode=SelectSelectorMode.LIST)
            ),
            probatio.Required(CONF_PAUSE_HOUR, default=str(DEFAULT_PAUSE_HOUR)): SelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=str(hour), label=f"{hour:02d}:00") for hour in range(24)],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            probatio.Required(CONF_PAUSE_LENGTH, default=str(DEFAULT_PAUSE_LENGTH)): SelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=str(hours), label=f"{hours} h") for hours in PAUSE_LENGTHS],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            probatio.Required(CONF_SKIP_CAPABILITY_CHECK, default=False): BooleanSelector(),
            probatio.Required(CONF_CONVERT_POSITION, default=False): BooleanSelector(),
            probatio.Required(CONF_REPORT_UNKNOWN_DATA, default=True): BooleanSelector(),
            probatio.Required(CONF_RECORDING, default=False): BooleanSelector(),
        }
        values = {key: value for key, value in {**options, **(user_input or {})}.items() if key != CONF_PIN}
        values[CONF_PAUSE_HOUR] = str(values.get(CONF_PAUSE_HOUR, DEFAULT_PAUSE_HOUR))
        values[CONF_PAUSE_LENGTH] = str(values.get(CONF_PAUSE_LENGTH, DEFAULT_PAUSE_LENGTH))
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(probatio.Schema(fields), values),
            errors=errors,
        )

    def _vehicles(self) -> list[SelectOptionDict]:
        """Return the known and the excluded vehicles. Without names, the VIN tells two of them apart."""
        names = dict.fromkeys(self.config_entry.options.get(CONF_EXCLUDED_VEHICLES, []), "")
        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(registry, self.config_entry.entry_id):
            for domain, identifier in device.identifiers:
                if domain == DOMAIN and identifier != self.config_entry.entry_id:
                    names[identifier] = device.name_by_user or device.name or ""
        if self.config_entry.state is ConfigEntryState.LOADED:
            for vin, vehicle in self.config_entry.runtime_data.vehicles.items():
                names[vin] = names.get(vin) or vehicle.vehicle.name
        return [
            SelectOptionDict(value=vin, label=f"{name} ({mask_vin(vin)})" if name else mask_vin(vin))
            for vin, name in names.items()
        ]
