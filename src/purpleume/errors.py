"""Exceptions raised by the purpleUMe server SDK."""

from __future__ import annotations

from typing import Optional, Tuple

__all__ = [
    "ErrorCode",
    "PurpleumeError",
    "ValidationError",
    "APIError",
    "InvalidRequestError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "ConflictError",
    "RateLimitError",
    "ServerError",
    "APIConnectionError",
    "WebhookSignatureError",
]


class ErrorCode:
    """The documented REST error codes (``ErrorCode`` in ``api/openapi.yaml``).

    Plain ``str`` constants: compare them with ``err.code``. ``code`` itself
    stays a ``str`` because the API may add codes; an unknown code is passed
    through unchanged (``ErrorCode.is_known(err.code)`` is then ``False``), so
    decide on it by ``err.status``.
    """

    INVALID_REQUEST = "invalid_request"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    ACCOUNT_SUSPENDED = "account_suspended"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    LIMIT_EXCEEDED = "limit_exceeded"
    REGION_UNKNOWN = "region_unknown"
    REGION_AT_CAPACITY = "region_at_capacity"
    MODERATION_UNAVAILABLE_IN_REGION = "moderation_unavailable_in_region"
    PLAN_RESOLUTION_LIMIT = "plan_resolution_limit"
    PAYMENT_METHOD_REQUIRED = "payment_method_required"
    WEBHOOK_DISABLED = "webhook_disabled"
    INTERNAL = "internal"
    UNAVAILABLE = "unavailable"

    #: Every code above, in the order of the API document.
    ALL: Tuple[str, ...] = (
        INVALID_REQUEST,
        UNAUTHORIZED,
        FORBIDDEN,
        ACCOUNT_SUSPENDED,
        NOT_FOUND,
        RATE_LIMITED,
        LIMIT_EXCEEDED,
        REGION_UNKNOWN,
        REGION_AT_CAPACITY,
        MODERATION_UNAVAILABLE_IN_REGION,
        PLAN_RESOLUTION_LIMIT,
        PAYMENT_METHOD_REQUIRED,
        WEBHOOK_DISABLED,
        INTERNAL,
        UNAVAILABLE,
    )

    @classmethod
    def is_known(cls, code: object) -> bool:
        """Whether ``code`` is one of the documented codes."""
        return isinstance(code, str) and code in cls.ALL


class PurpleumeError(Exception):
    """Base class of every error this SDK raises.

    ``code`` is the stable machine-readable code (for REST errors, the ``code``
    of the server's error envelope); ``message`` is for humans and may change.
    ``status`` is the HTTP status when the error came from a response.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "unknown",
        status: Optional[int] = None,
        request_id: Optional[str] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.request_id = request_id
        self.retry_after = retry_after

    def __str__(self) -> str:
        parts = [self.message]
        if self.status is not None:
            parts.append("status=%d" % self.status)
        if self.code:
            parts.append("code=%s" % self.code)
        if self.request_id:
            parts.append("request_id=%s" % self.request_id)
        return parts[0] if len(parts) == 1 else "%s (%s)" % (parts[0], ", ".join(parts[1:]))

    def __repr__(self) -> str:
        return "%s(message=%r, code=%r, status=%r, request_id=%r, retry_after=%r)" % (
            type(self).__name__,
            self.message,
            self.code,
            self.status,
            self.request_id,
            self.retry_after,
        )


class ValidationError(PurpleumeError, ValueError):
    """An argument was rejected locally, before anything was sent or signed."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="invalid_request")


class APIError(PurpleumeError):
    """The API answered with an error status (or an unreadable body)."""


class InvalidRequestError(APIError):
    """400: the server rejected the request."""


class AuthenticationError(APIError):
    """401: the API key is missing, wrong or revoked."""


class PermissionDeniedError(APIError):
    """403: suspended account, limit exceeded, or feature unavailable in the region."""


class NotFoundError(APIError):
    """404: the room, participant, endpoint or delivery does not exist."""


class ConflictError(APIError):
    """409: the request conflicts with the state of the resource.

    ``code`` ``webhook_disabled``: a test send or a resend to a disabled
    webhook endpoint. Enable the endpoint first.
    """


class RateLimitError(APIError):
    """429: rate limited and the retries were used up. ``retry_after`` is in seconds."""


class ServerError(APIError):
    """5xx: the server failed and the retries (if the request was retryable) were used up."""


class APIConnectionError(PurpleumeError):
    """No HTTP response was received (DNS, TCP, TLS, timeout)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="network_error")


class WebhookSignatureError(PurpleumeError):
    """A webhook delivery failed verification.

    ``reason`` is one of ``"format"`` (malformed signature header),
    ``"mismatch"`` (no ``v1`` matches the body and secret), ``"expired"``
    (timestamp outside the tolerance window, in either direction) or
    ``"payload"`` (signature fine, body is not an event object).
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message, code="webhook_" + reason)
        self.reason = reason
