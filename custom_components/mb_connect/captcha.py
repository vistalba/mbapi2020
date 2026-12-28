"""Return path from the captcha page of the sign-in for China.

The page is hosted outside of Home Assistant, so that the script of the captcha provider never runs on the address
of Home Assistant. It comes back to the view below by a normal navigation, because a page with https must not send
requests to a Home Assistant with http. The token is valid once and for ten minutes, and is worthless without the
code from the text message.
"""

from __future__ import annotations

from http import HTTPStatus
import logging
import time
from urllib.parse import urlencode

from aiohttp import web

from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.helpers.http import KEY_HASS, HomeAssistantView, current_request
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, URL_CAPTCHA_PAGE

LOGGER = logging.getLogger(__name__)

TOKEN_TTL = 600
# A real token has 531 characters. The view needs no sign-in, so the length is limited
MAX_TOKEN_LENGTH = 1024
RESUME = {"captcha_done": True}

TOKENS: HassKey[dict[str, tuple[str, float]]] = HassKey(f"{DOMAIN}_captcha_tokens")

_PAGE = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Mercedes-Benz Connect</title></head>
<body style="font-family:sans-serif;max-width:460px;margin:40px auto;padding:0 16px"><p>{zh}</p><p>{en}</p></body>
</html>"""


@callback
def async_register_view(hass: HomeAssistant) -> None:
    """Register the view. The dialog can run before the integration is set up."""
    if TOKENS not in hass.data:
        hass.data[TOKENS] = {}
        hass.http.register_view(CaptchaView())


def page_url(hass: HomeAssistant, flow_id: str, error: str | None = None) -> str | None:
    """Return the address of the captcha page, None if the address of Home Assistant is unknown.

    The request that opened the dialog has the address the browser can reach.
    """
    if (request := current_request.get()) is not None:
        base = str(request.url.origin())
    else:
        try:
            base = get_url(hass, prefer_external=True)
        except NoURLAvailableError:
            return None
    # With an error the address is another one, so that the page opens again
    return f"{URL_CAPTCHA_PAGE}?{urlencode({'ha': base, 'flow': flow_id} | ({'e': error} if error else {}))}"


def take_token(hass: HomeAssistant, flow_id: str) -> str | None:
    """Return the token of a dialog once, None if there is none or it is too old."""
    token, received = hass.data.get(TOKENS, {}).pop(flow_id, ("", 0.0))
    return token if token and time.monotonic() - received <= TOKEN_TTL else None


def _answer(zh: str, en: str, status: HTTPStatus = HTTPStatus.OK) -> web.Response:
    """Return a small page."""
    return web.Response(text=_PAGE.format(zh=zh, en=en), status=status, content_type="text/html")


class CaptchaView(HomeAssistantView):
    """Take the token from the captcha page."""

    url = f"/api/{DOMAIN}/captcha/{{flow_id}}"
    name = f"api:{DOMAIN}:captcha"
    # The browser tab has no token of Home Assistant. The random identifier of the dialog protects the view
    requires_auth = False

    async def get(self, request: web.Request, flow_id: str) -> web.Response:
        """Store the token and continue the dialog."""
        hass = request.app[KEY_HASS]
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if not any(flow["flow_id"] == flow_id and flow["step_id"] == "captcha" for flow in flows):
            return _answer(
                "此验证链接无效或已被使用。", "This link is unknown or was already used.", HTTPStatus.NOT_FOUND
            )
        token = request.query.get("token", "").strip()
        if not token or len(token) > MAX_TOKEN_LENGTH:
            return _answer(
                "没有收到有效的验证结果，请回到 Home Assistant 重新发起。",
                "There is no valid result. Start again from Home Assistant.",
                HTTPStatus.BAD_REQUEST,
            )
        tokens = hass.data[TOKENS]
        now = time.monotonic()
        for key in [key for key, (_, received) in tokens.items() if now - received > TOKEN_TTL]:
            del tokens[key]
        if flow_id not in tokens:
            tokens[flow_id] = (token, now)
            hass.async_create_task(_async_resume(hass, flow_id), f"{DOMAIN} captcha")
        return _answer(
            "验证完成，可以关闭此页面并回到 Home Assistant。", "Done. Close this page and return to Home Assistant."
        )


async def _async_resume(hass: HomeAssistant, flow_id: str) -> None:
    """Continue the dialog."""
    try:
        await hass.config_entries.flow.async_configure(flow_id, RESUME)
    except (UnknownFlow, ValueError) as err:
        LOGGER.debug("The dialog cannot continue: %s", type(err).__name__)
