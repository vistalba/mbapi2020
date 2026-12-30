"""Constants of the integration."""

from __future__ import annotations

from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "mb_connect"
NAME: Final = "Mercedes-Benz Connect"
MANUFACTURER: Final = "Mercedes-Benz"
REFERENCE_DOMAIN: Final = "mbapi2020"

PLATFORMS: Final = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.COVER,
    Platform.DEVICE_TRACKER,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONF_STORE_PASSWORD: Final = "store_password"

# Options
CONF_EXCLUDED_VEHICLES: Final = "excluded_vehicles"
CONF_SKIP_CAPABILITY_CHECK: Final = "skip_capability_check"
CONF_PAUSE_HOUR: Final = "pause_hour"
CONF_PAUSE_LENGTH: Final = "pause_length"
CONF_CONVERT_POSITION: Final = "convert_position"
CONF_RECORDING: Final = "recording"
CONF_REPORT_UNKNOWN_DATA: Final = "report_unknown_data"

DEFAULT_PAUSE_HOUR: Final = 0
DEFAULT_PAUSE_LENGTH: Final = 6
# With less than 5 hours the limit of a day would be reached
PAUSE_LENGTHS: Final = range(5, 13)

URL_REPOSITORY: Final = "https://github.com/vistalba/mbapi2020/tree/feat/mb-connect"
URL_CAPTCHA_PAGE: Final = "https://vistalba.github.io/mbapi2020/captcha/"
