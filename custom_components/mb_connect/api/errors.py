"""Errors of the protocol part."""

from __future__ import annotations


class ApiError(Exception):
    """Base of all errors of the protocol part.

    The text never contains an answer of the server, because an answer can contain personal data.
    What is known about the answer is in the fields.
    """

    def __init__(
        self,
        message: str,
        *,
        step: str | None = None,
        status: int | None = None,
        codes: tuple[str, ...] = (),
        retry_after: int | None = None,
        structure: str | None = None,
    ) -> None:
        """Initialize the error."""
        super().__init__(message)
        self.step = step
        self.status = status
        self.codes = codes
        self.retry_after = retry_after
        self.structure = structure


class TemporaryError(ApiError):
    """The server cannot be reached or fails. This says nothing about the credentials."""


class RateLimitedError(TemporaryError):
    """The server refused the request with HTTP 429."""


class RequestError(ApiError):
    """The server refused a request that will not work later either."""


class AuthError(ApiError):
    """The server rejected the credentials or the token."""


class InvalidUsernameError(AuthError):
    """The server does not accept the account name as email address or phone number."""


class TwoFactorError(AuthError):
    """The account needs a second factor, which is not supported."""


class LegalTermsError(AuthError):
    """The account has to accept legal terms in the app first."""


class NotConnectedError(ApiError):
    """A message cannot be sent, because there is no connection."""


class CommandError(ApiError):
    """A command cannot be sent. The key names the translated message."""

    def __init__(self, message: str, key: str, **placeholders: str) -> None:
        """Initialize the error."""
        super().__init__(message)
        self.key = key
        self.placeholders = placeholders
