"""Everything that differs between the regions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

OS_NAME = "ios"
# Identity of the app where no newer one is known
OS_VERSION = "26.3"
SDK_VERSION = "4.20.1"
LOCALE = "en-GB"
APP_USER_AGENT = "Mercedes-Benz/3044 CFNetwork/3860.400.22 Darwin/25.3.0"
EUROPE_USER_AGENT = "Mercedes-Benz/3546 CFNetwork/3896.300.71.2.4 Darwin/27.3.0"
CHINA_USER_AGENT = "MyStarCN/1.63.0 (com.daimler.ris.mercedesme.cn.ios; build:1758; iOS 16.3.1) Alamofire/5.4.0"


class Region(StrEnum):
    """Regions of Mercedes-Benz accounts."""

    EUROPE = "europe"
    NORTH_AMERICA = "north_america"
    ASIA_PACIFIC = "asia_pacific"
    CHINA = "china"


@dataclass(frozen=True, slots=True, kw_only=True)
class RegionProfile:
    """Addresses and app identity of a region."""

    region: Region
    environment: str
    login_url: str = "https://id.mercedes-benz.com"
    client_id: str = "62778dc4-1de3-44f4-af95-115f06a3a008"
    app_name: str
    app_version: str
    # Build number the app adds to its version in REST requests
    app_build: str = ""
    os_version: str = OS_VERSION
    sdk_version: str = SDK_VERSION
    store_country: str
    oauth_user_agent: str = APP_USER_AGENT
    rest_user_agent: str = APP_USER_AGENT
    socket_user_agent: str = APP_USER_AGENT
    socket_headers: dict[str, str] = field(default_factory=dict)
    # The app offers compression. The HTTP library has to do it, or it could not read the answers
    socket_compression: bool = False
    code_login: bool = False

    @property
    def rest_url(self) -> str:
        """Return the base address of the REST service."""
        return f"https://bff.{self.environment}-prod.mobilesdk.mercedes-benz.com"

    @property
    def widget_url(self) -> str:
        """Return the base address of the service that answers pull requests."""
        return f"https://widget.{self.environment}-prod.mobilesdk.mercedes-benz.com"

    @property
    def socket_url(self) -> str:
        """Return the address of the websocket."""
        return f"wss://websocket.{self.environment}-prod.mobilesdk.mercedes-benz.com/v2/ws"


REGIONS: dict[Region, RegionProfile] = {
    Region.EUROPE: RegionProfile(
        region=Region.EUROPE,
        environment="emea",
        app_name="mycar-store-ece",
        # As sent by the app for iOS in December 2026
        app_version="1.74.0",
        app_build="3546",
        os_version="27.3.1",
        sdk_version="4.22.3",
        store_country="de",
        oauth_user_agent=EUROPE_USER_AGENT,
        rest_user_agent=EUROPE_USER_AGENT,
        socket_user_agent=EUROPE_USER_AGENT,
    ),
    Region.NORTH_AMERICA: RegionProfile(
        region=Region.NORTH_AMERICA,
        environment="amap",
        app_name="mycar-store-us",
        app_version="3.71.0",
        store_country="us",
        socket_user_agent=f"mycar-store-us v{{version}}, {OS_NAME} {OS_VERSION}, SDK {SDK_VERSION}",
        socket_headers={
            "X-Locale": "en-US",
            "Accept-Encoding": "gzip",
        },
        socket_compression=True,
    ),
    Region.ASIA_PACIFIC: RegionProfile(
        region=Region.ASIA_PACIFIC,
        environment="amap",
        app_name="mycar-store-ap",
        app_version="1.71.0",
        store_country="au",
        oauth_user_agent=f"mycar-store-ap {{version}}, {OS_NAME} {OS_VERSION}, SDK {SDK_VERSION}",
        socket_user_agent=f"mycar-store-ap {{version}}, {OS_NAME} {OS_VERSION}, SDK {SDK_VERSION}",
    ),
    Region.CHINA: RegionProfile(
        region=Region.CHINA,
        environment="cn",
        login_url="https://ciam-1.mercedes-benz.com.cn",
        client_id="3f36efb1-f84b-4402-b5a2-68a118fec33e",
        app_name="mycar-store-cn",
        app_version="1.67.0",
        sdk_version="4.6.7",
        store_country="cn",
        oauth_user_agent=CHINA_USER_AGENT,
        rest_user_agent=CHINA_USER_AGENT,
        socket_user_agent=CHINA_USER_AGENT,
        code_login=True,
    ),
}
