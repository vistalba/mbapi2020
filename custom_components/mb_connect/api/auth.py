"""Sign-in to Mercedes-Benz and access tokens."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import hashlib
import json
import logging
import secrets
import time
from typing import Any
import urllib.parse
import uuid

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout, FormData, InvalidURL

from .app_version import AppVersion
from .errors import (
    ApiError,
    AuthError,
    InvalidUsernameError,
    LegalTermsError,
    RateLimitedError,
    TemporaryError,
    TwoFactorError,
)
from .regions import LOCALE, OS_NAME, RegionProfile
from .util import json_structure, to_int

LOGGER = logging.getLogger(__name__)

REDIRECT_URI = "rismycar://login-callback"
SCOPE = "email profile ciam-uid phone openid offline_access"
CODE_SCOPE = "openid email phone profile offline_access ciam-uid"
BROWSER = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 15_8_3 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/15.6.6 Mobile/15E148 Safari/604.1"
)
REQUEST_TIMEOUT = ClientTimeout(total=30)
GATEWAY_ERRORS = frozenset({502, 503, 504})
REJECTED = frozenset({400, 401, 403})
MAX_ATTEMPTS = 3
RETRY_DELAY = 5
# A token is renewed this long before it expires
TOKEN_MARGIN = 60
INVALID_USERNAME_CODE = "3008"
CAPTCHA_PROVIDER = "YiDun"
# Results of the login service that may be named in a record, everything else is described by its fields only
_KNOWN_RESULTS = frozenset({"RESUME2OIDCP", "GOTO_LOGIN_OTP", "GOTO_LOGIN_LEGAL_TEXTS"})
_CODE_CHARACTERS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.")


@dataclass(slots=True)
class AuthRecord:
    """What happened in one sign-in or token refresh, without any personal data."""

    kind: str
    trigger: str
    step: str = "start"
    result: str = "ok"
    status: int | None = None
    codes: tuple[str, ...] = ()
    retry_after: int | None = None
    structure: str | None = None
    duration: float = 0.0
    retries: int = 0
    token_lifetime: int | None = None
    new_refresh_token: bool | None = None
    consent: bool = False
    app_version: str = ""


@dataclass(slots=True)
class Token:
    """Tokens of a session."""

    access_token: str
    refresh_token: str | None
    expires_at: float
    issued_at: float

    @property
    def is_valid(self) -> bool:
        """Return whether the access token can still be used."""
        return self.expires_at - time.time() >= TOKEN_MARGIN

    @property
    def age(self) -> float:
        """Return the age of the access token in seconds."""
        return max(0.0, time.time() - self.issued_at)

    def as_dict(self) -> dict[str, Any]:
        """Return the tokens for the storage."""
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "issued_at": self.issued_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Token:
        """Return the tokens from the storage."""
        return cls(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_at=data["expires_at"],
            issued_at=data.get("issued_at", 0.0),
        )

    @classmethod
    def from_answer(cls, answer: Any, step: str, refresh_token: str | None = None) -> Token:
        """Return the tokens in an answer of the login service."""
        lifetime = to_int(answer.get("expires_in")) if isinstance(answer, dict) else None
        if lifetime is None or not isinstance(answer.get("access_token"), str):
            raise TemporaryError("The login service answered without a token", step=step, structure=_describe(answer))
        now = time.time()
        return cls(
            access_token=answer["access_token"],
            refresh_token=answer.get("refresh_token") or refresh_token,
            expires_at=now + lifetime,
            issued_at=now,
        )


@dataclass(slots=True)
class _Answer:
    """Answer to a login request."""

    status: int
    url: str
    text: str
    location: str = ""
    json: Any = field(default=None)


class Auth:
    """Sign in and keep the access token valid."""

    def __init__(
        self,
        session: ClientSession,
        login_session: Callable[[Mapping[str, str]], ClientSession],
        profile: RegionProfile,
        app_version: AppVersion,
        *,
        device_id: str,
        token: Token | None = None,
        on_token: Callable[[Token], None] | None = None,
        on_record: Callable[[AuthRecord], None] | None = None,
    ) -> None:
        """Initialize.

        login_session returns a new HTTP session with the given cookies. The login depends on cookies, so
        it must not share them with anything else.
        """
        self._session = session
        self._login_session = login_session
        self._profile = profile
        self._app_version = app_version
        self.device_id = device_id
        self.token = token
        self._on_token = on_token
        self._on_record = on_record
        self._session_id = str(uuid.uuid4())
        self._lock = asyncio.Lock()

    # Public interface

    async def async_login(self, username: str, password: str, trigger: str) -> Token:
        """Sign in with email address and password. This starts a new session."""
        async with self._lock, self._recorded("password", trigger) as record:
            http = self._login_session({"CIAM.DEVICE": self.device_id})
            try:
                token = await self._password_login(http, record, username, password)
            finally:
                await http.close()
            return self._take_over(token, record, new_refresh_token=token.refresh_token is not None)

    async def async_request_code(self, username: str, nonce: str, captcha: str | None, trigger: str) -> None:
        """Request a code by text message."""
        async with self._recorded("code_request", trigger) as record:
            await self._app_version.async_refresh(self._session, force=True)
            record.step = "request_code"
            payload: dict[str, Any] = {"emailOrPhoneNumber": username, "nonce": nonce, "countryCode": "EN"}
            if self._profile.code_login:
                payload |= {"countryCode": "CN", "captchaProvider": CAPTCHA_PROVIDER, "captchaToken": captcha}
            answer = await self._request(
                self._session,
                record,
                "post",
                f"{self._profile.rest_url}/v1/login",
                headers=self._headers(),
                data=json.dumps(payload),
            )
            if answer.status >= 400 and INVALID_USERNAME_CODE in _error_codes(answer.json):
                raise InvalidUsernameError(
                    "The account name is not valid",
                    step=record.step,
                    status=answer.status,
                    codes=(INVALID_USERNAME_CODE,),
                )
            _raise_for_status(answer, record.step)

    async def async_login_with_code(self, username: str, nonce: str, code: str, trigger: str) -> Token:
        """Sign in with the code of the text message."""
        async with self._lock, self._recorded("code", trigger) as record:
            record.step = "token"
            if self._profile.code_login and username.isdigit():
                username = f"+86{username}"
            form = {
                "client_id": self._profile.client_id,
                "grant_type": "password",
                "username": username,
                "password": f"{nonce}:{code}",
                "scope": CODE_SCOPE,
            }
            answer = await self._request(
                self._session,
                record,
                "post",
                f"{self._profile.login_url}/as/token.oauth2",
                headers={**self._token_headers(), "Stage": "prod"},
                data=urllib.parse.urlencode(form, safe="@:"),
            )
            _raise_for_status(answer, record.step)
            token = Token.from_answer(answer.json, record.step)
            return self._take_over(token, record, new_refresh_token=token.refresh_token is not None)

    async def async_get_access_token(self) -> str:
        """Return a valid access token, refresh it if necessary."""
        if self.token is None:
            raise AuthError("There is no token", step="refresh")
        if not self.token.is_valid:
            await self.async_refresh("expired_token")
        return self.token.access_token

    async def async_refresh(self, trigger: str, refused: str | None = None) -> None:
        """Get a new access token. Nothing happens if somebody else has just replaced the refused one."""
        async with self._lock:
            if self.token is None or not self.token.refresh_token:
                raise AuthError("There is no token to refresh", step="refresh")
            if self.token.is_valid and self.token.access_token != refused:
                return
            async with self._recorded("refresh", trigger) as record:
                await self._app_version.async_refresh(self._session, force=True)
                record.step = "refresh"
                old = self.token.refresh_token
                answer = await self._request(
                    self._session,
                    record,
                    "post",
                    f"{self._profile.login_url}/as/token.oauth2",
                    headers=self._token_headers(),
                    data=f"grant_type=refresh_token&refresh_token={old}",
                )
                _raise_for_status(answer, record.step)
                token = Token.from_answer(answer.json, record.step, old)
                self._take_over(token, record, new_refresh_token=token.refresh_token != old)

    # Steps of the password login

    async def _password_login(self, http: ClientSession, record: AuthRecord, username: str, password: str) -> Token:
        """Run all steps of the login."""
        verifier = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        base = self._profile.login_url

        record.step = "authorize"
        answer = await self._request(
            http,
            record,
            "get",
            f"{base}/as/authorization.oauth2",
            params={
                "client_id": self._profile.client_id,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "scope": SCOPE,
            },
            headers={
                "user-agent": BROWSER,
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "accept-language": "de-DE,de;q=0.9",
            },
        )
        _raise_for_status(answer, record.step)
        resume = _query_value(answer.url, "resume")
        if not resume:
            # Nothing was sent that could be wrong, so this says nothing about the credentials
            raise TemporaryError("The login page has an unknown form", step=record.step, status=answer.status)

        record.step = "browser"
        # Only informs the server. If it fails for a serious reason, the next step fails as well.
        with suppress(TemporaryError):
            await self._request(
                http,
                record,
                "post",
                f"{base}/ciam/auth/ua",
                json={"browserName": "Mobile Safari", "browserVersion": "15.6.6", "osName": "iOS"},
                headers=self._browser_headers(accept="*/*", referer=False),
            )

        record.step = "username"
        answer = await self._post_json(http, record, "/ciam/auth/login/user", {"username": username})

        record.step = "password"
        credentials = {
            "username": username,
            "password": password,
            "rememberMe": False,
            "rid": secrets.token_urlsafe(24),
        }
        answer = await self._post_json(http, record, "/ciam/auth/login/pass", credentials)
        if isinstance(answer.json, dict) and answer.json.get("passkeyDemoEnabled"):
            record.step = "passkey"
            answer = await self._post_json(
                http, record, "/ciam/auth/disablePasskeyDemo", {**credentials, "disablePasskeyDemo": True}
            )
        login_token = await self._finish_login(http, record, answer)

        record.step = "resume"
        code = await self._resume(http, record, resume, login_token)

        record.step = "token"
        form = {
            "client_id": self._profile.client_id,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
        }
        headers = {**self._headers(), "Content-Type": "application/x-www-form-urlencoded"}
        answer = await self._request(
            http, record, "post", f"{base}/as/token.oauth2", data=urllib.parse.urlencode(form), headers=headers
        )
        _raise_for_status(answer, record.step)
        return Token.from_answer(answer.json, record.step)

    async def _finish_login(self, http: ClientSession, record: AuthRecord, answer: _Answer) -> str:
        """Return the token that proves the login, after the consent if one is required."""
        data = answer.json if isinstance(answer.json, dict) else {}
        result = data.get("result")
        if result == "GOTO_LOGIN_OTP":
            raise TwoFactorError(
                "Two-factor authentication is not supported", step=record.step, status=answer.status, codes=(result,)
            )
        if result == "GOTO_LOGIN_LEGAL_TEXTS":
            record.step = "consent"
            record.consent = True
            answer = await self._post_json(
                http,
                record,
                "/ciam/auth/toas/saveLoginConsent",
                {
                    "texts": {},
                    "homeCountry": data.get("homeCountry", ""),
                    "consentCountry": data.get("consentCountry", ""),
                },
            )
            data = answer.json if isinstance(answer.json, dict) else {}
            if data.get("result") != "RESUME2OIDCP":
                raise LegalTermsError(
                    "The legal terms could not be accepted",
                    step=record.step,
                    status=answer.status,
                    structure=_describe(answer.json),
                )
        token = data.get("token")
        if data.get("result") not in (None, "RESUME2OIDCP") or not isinstance(token, str):
            raise TemporaryError(
                "The login service gave an unknown answer",
                step=record.step,
                status=answer.status,
                structure=_describe(answer.json),
            )
        return token

    async def _resume(self, http: ClientSession, record: AuthRecord, path: str, login_token: str) -> str:
        """Return the authorization code."""
        headers = {
            **self._browser_headers(accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
            "content-type": "application/x-www-form-urlencoded",
        }
        url = urllib.parse.urljoin(self._profile.login_url, path)
        if urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(self._profile.login_url).netloc:
            raise TemporaryError("The login page points to another server", step=record.step)
        try:
            answer = await self._request(
                http, record, "post", url, data=FormData({"token": login_token}), headers=headers, allow_redirects=False
            )
        except InvalidURL as err:
            # The address of the app is not a valid URL for the HTTP library
            raise TemporaryError("The login ended with an unknown address", step=record.step) from err
        code = _query_value(answer.location, "code") if answer.location.startswith("rismycar://") else None
        if code is None:
            if answer.status >= 400:
                _raise_for_status(answer, record.step)
            raise TemporaryError("The login ended without a code", step=record.step, status=answer.status)
        return code

    async def _post_json(self, http: ClientSession, record: AuthRecord, path: str, data: dict[str, Any]) -> _Answer:
        """Send a step of the login."""
        answer = await self._request(
            http, record, "post", f"{self._profile.login_url}{path}", json=data, headers=self._browser_headers()
        )
        _raise_for_status(answer, record.step)
        return answer

    # Requests

    async def _request(self, http: ClientSession, record: AuthRecord, method: str, url: str, **kwargs: Any) -> _Answer:
        """Send a request, repeat it after an error of a gateway."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                async with http.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs) as response:
                    answer = await _read(response)
            except InvalidURL:
                raise
            except (ClientError, TimeoutError) as err:
                raise TemporaryError(
                    f"The login service cannot be reached: {type(err).__name__}", step=record.step
                ) from err
            if answer.status == 429:
                raise RateLimitedError(
                    "The login service refused the request with HTTP 429",
                    step=record.step,
                    status=429,
                    codes=_error_codes(answer.json),
                    retry_after=to_int(response.headers.get("Retry-After")),
                )
            if answer.status not in GATEWAY_ERRORS or attempt == MAX_ATTEMPTS:
                break
            record.retries += 1
            LOGGER.debug("Login step %s: HTTP %s, trying again", record.step, answer.status)
            await asyncio.sleep(RETRY_DELAY * attempt)
        if answer.status >= 500:
            raise TemporaryError(
                f"The login service answered with HTTP {answer.status}",
                step=record.step,
                status=answer.status,
                codes=_error_codes(answer.json),
            )
        return answer

    def _browser_headers(
        self, accept: str = "application/json, text/plain, */*", *, referer: bool = True
    ) -> dict[str, str]:
        """Return the headers of the login page."""
        base = self._profile.login_url
        headers = {
            "accept": accept,
            "content-type": "application/json",
            "origin": base,
            "accept-language": "de-DE,de;q=0.9",
            "user-agent": BROWSER,
        }
        if referer:
            headers["referer"] = f"{base}/ciam/auth/login"
        return headers

    def _headers(self) -> dict[str, str]:
        """Return the headers of a request of the app."""
        return self._app_version.oauth_headers(
            {
                "Ris-Os-Name": OS_NAME,
                "Ris-Os-Version": self._profile.os_version,
                "X-Locale": LOCALE,
                "X-Trackingid": str(uuid.uuid4()),
                "X-Sessionid": self._session_id,
                "Content-Type": "application/json",
                "Accept-Language": LOCALE,
            }
        )

    def _token_headers(self) -> dict[str, str]:
        """Return the headers of a token request."""
        return {
            **self._headers(),
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Device-Id": self.device_id,
            "X-Request-Id": str(uuid.uuid4()),
        }

    # Result

    def _take_over(self, token: Token, record: AuthRecord, *, new_refresh_token: bool) -> Token:
        """Use a new token from now on."""
        record.token_lifetime = round(token.expires_at - token.issued_at)
        record.new_refresh_token = new_refresh_token
        self.token = token
        if self._on_token is not None:
            self._on_token(token)
        return token

    @asynccontextmanager
    async def _recorded(self, kind: str, trigger: str) -> AsyncIterator[AuthRecord]:
        """Record what happens."""
        record = AuthRecord(kind=kind, trigger=trigger, app_version=self._app_version.version)
        started = time.monotonic()
        try:
            yield record
        except ApiError as err:
            record.result = classify(err)
            record.step = err.step or record.step
            record.status = err.status
            record.codes = err.codes
            record.retry_after = err.retry_after
            record.structure = err.structure
            raise
        except BaseException as err:
            record.result = "cancelled" if isinstance(err, asyncio.CancelledError) else "error"
            record.codes = (type(err).__name__,)
            raise
        finally:
            record.duration = round(time.monotonic() - started, 2)
            if self._on_record is not None:
                self._on_record(record)


def classify(err: ApiError) -> str:
    """Return the class of an error for the records."""
    for error_type, name in (
        (RateLimitedError, "rate_limited"),
        (TemporaryError, "temporary"),
        (TwoFactorError, "two_factor"),
        (LegalTermsError, "legal_terms"),
        (InvalidUsernameError, "invalid_username"),
        (AuthError, "rejected"),
    ):
        if isinstance(err, error_type):
            return name
    return "error"


async def _read(response: ClientResponse) -> _Answer:
    """Read an answer, whatever it is."""
    text = await response.text(errors="replace")
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    return _Answer(response.status, str(response.url), text, response.headers.get("Location", ""), data)


def _raise_for_status(answer: _Answer, step: str) -> None:
    """Raise for an answer that is an error."""
    if answer.status < 400:
        return
    codes = _error_codes(answer.json)
    if answer.status in REJECTED:
        raise AuthError(
            f"The login service refused the step {step} with HTTP {answer.status}",
            step=step,
            status=answer.status,
            codes=codes,
            structure=None if codes else _describe(answer.json),
        )
    raise TemporaryError(
        f"The login service answered the step {step} with HTTP {answer.status}",
        step=step,
        status=answer.status,
        codes=codes,
    )


def _error_codes(data: Any) -> tuple[str, ...]:
    """Return the error codes in an answer. A code is a short word or number, never a text."""
    if not isinstance(data, dict):
        return ()
    codes: list[str] = []
    for key in ("code", "error", "errorCode", "result"):
        value = data.get(key)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, (str, int)) and not isinstance(item, bool):
                text = str(item)
                if text and len(text) <= 40 and _CODE_CHARACTERS.issuperset(text):
                    codes.append(text)
    return tuple(codes[:5])


def _describe(data: Any) -> str:
    """Describe an unknown answer without its content, except for a known result."""
    structure = json_structure(data)
    result = data.get("result") if isinstance(data, dict) else None
    return f"{result} {structure}" if isinstance(result, str) and result in _KNOWN_RESULTS else structure


def _query_value(url: str, name: str) -> str | None:
    """Return a value of the query of an address."""
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get(name, [None])[0]
