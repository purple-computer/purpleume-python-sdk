"""Transport-independent request/response core shared by ``Client`` and ``AsyncClient``.

Nothing in here does I/O. A client asks the core to *prepare* a request,
sends it with its own transport, and hands the outcome back; the core decides
whether to retry (and after how long) and turns the final response into a
value or an exception.
"""

from __future__ import annotations

import email.utils
import ipaddress
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Generic, Mapping, Optional, Tuple, TypeVar
from urllib.parse import quote, urlencode, urlsplit

from ._version import __version__
from .errors import (
    APIConnectionError,
    APIError,
    AuthenticationError,
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
    PurpleumeError,
    RateLimitError,
    ServerError,
    ValidationError,
)
from .token import key_id_from_secret

T = TypeVar("T")

DEFAULT_BASE_URL = "https://api.purpleume.com"
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 2
USER_AGENT = "purpleume-python/" + __version__

# Backoff before retry n (0-based): min(cap, base * 2**n), scaled by a random
# factor in [0.5, 1.0] so that clients that failed together do not retry together.
BACKOFF_BASE = 0.5
BACKOFF_CAP = 8.0
# A 429 that asks us to wait longer than this is returned to the caller
# instead of blocking the calling thread.
MAX_RETRY_AFTER = 60.0


@dataclass(frozen=True)
class Request:
    """One API call, before it is bound to a base URL and credentials."""

    method: str
    path: str  # already percent-encoded
    query: Tuple[Tuple[str, str], ...] = ()
    body: Optional[Mapping[str, Any]] = None
    # May the call be repeated after a 5xx or a network failure, when we cannot
    # know whether the server applied it? (A 429 is always safe to repeat.)
    retry_safe: bool = False
    auth: bool = True
    # A DELETE whose end state is "it is not there": a 404 after a try that may
    # have gone through (a 5xx, a network failure) means that try did it.
    gone_is_done: bool = False


@dataclass(frozen=True)
class Op(Generic[T]):
    """A request plus the function that types its decoded response body."""

    request: Request
    parse: Callable[[Any], T]


@dataclass(frozen=True)
class Prepared:
    """A request ready for a transport. ``headers`` contains the secret: never log it."""

    method: str
    url: str
    headers: Dict[str, str] = field(repr=False)
    body: Optional[bytes]


#: A response body larger than this is not read (the Go and Node SDKs stop at the same size).
MAX_RESPONSE_BYTES = 16 << 20


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]  # keys lowercased
    body: bytes
    #: The body was larger than :data:`MAX_RESPONSE_BYTES` and was not read (``body`` is empty).
    too_large: bool = False


def segment(value: str) -> str:
    """Percent-encode one path segment."""
    return quote(value, safe="")


def path_id(value: object, name: str) -> str:
    """A non-empty id used as a path segment, percent-encoded."""
    if not isinstance(value, str) or not value:
        raise ValidationError("%s must be a non-empty string" % name)
    return segment(value)


_STATUS_ERRORS: Dict[int, type] = {
    400: InvalidRequestError,
    401: AuthenticationError,
    403: PermissionDeniedError,
    404: NotFoundError,
    409: ConflictError,
    429: RateLimitError,
}
# Codes whose exception class does not follow from the status alone. Any other
# code, known or not, is kept as sent and the class comes from the status.
_CODE_ERRORS: Dict[str, type] = {
    "webhook_disabled": ConflictError,
}
_STATUS_CODES = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    429: "rate_limited",
}


#: The most ``max_retries`` may be (as in the Go and Node SDKs).
MAX_RETRIES_LIMIT = 10


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Core:
    def __init__(
        self,
        api_secret: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        allow_insecure_http: bool = False,
        clock: Callable[[], float] = time.time,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self.key_id = key_id_from_secret(api_secret)  # also validates the secret's shape
        self._secret = api_secret
        if not isinstance(base_url, str):
            raise ValidationError("base_url must be a string")
        parts = urlsplit(base_url)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.query
            or parts.fragment
            or "@" in parts.netloc
        ):
            raise ValidationError("base_url must be an absolute http(s) URL without query, fragment or credentials")
        # Like the Go and Node SDKs: plain http only to a loopback host, unless allowed explicitly.
        if parts.scheme == "http" and not allow_insecure_http and not _is_loopback(parts.hostname):
            raise ValidationError("base_url must use https (http is accepted for loopback hosts only)")
        self.base_url = base_url.rstrip("/")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValidationError("timeout must be a positive number of seconds")
        self.timeout = float(timeout)
        if (
            isinstance(max_retries, bool)
            or not isinstance(max_retries, int)
            or not 0 <= max_retries <= MAX_RETRIES_LIMIT
        ):
            raise ValidationError("max_retries must be an integer between 0 and %d" % MAX_RETRIES_LIMIT)
        self.max_retries = max_retries
        self._clock = clock
        self._rand = rand

    def __repr__(self) -> str:
        return "base_url=%r, key_id=%r, api_secret='pum_sk_***', timeout=%r, max_retries=%r" % (
            self.base_url,
            self.key_id,
            self.timeout,
            self.max_retries,
        )

    # -- outgoing ---------------------------------------------------------

    def prepare(self, request: Request) -> Prepared:
        url = self.base_url + request.path
        if request.query:
            url += "?" + urlencode(request.query)
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if request.auth:
            headers["Authorization"] = "Bearer " + self._secret
        body: Optional[bytes] = None
        if request.body is not None:
            body = json.dumps(request.body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        return Prepared(method=request.method, url=url, headers=headers, body=body)

    # -- retry decisions --------------------------------------------------

    def _backoff(self, attempt: int) -> float:
        return min(BACKOFF_CAP, BACKOFF_BASE * (2.0**attempt)) * (0.5 + 0.5 * self._rand())

    def _retry_after(self, response: Response) -> Optional[float]:
        """Seconds the server asked us to wait: the Retry-After header, else ``error.retryAfter``."""
        value = response.headers.get("retry-after", "").strip()
        if value:
            try:
                return max(0.0, float(int(value)))
            except ValueError:
                pass
            try:
                when = email.utils.parsedate_to_datetime(value)
                return max(0.0, when.timestamp() - self._clock())
            except (TypeError, ValueError, OverflowError):
                pass
        env = _error_envelope(response.body)
        ra = env.get("retryAfter")
        if isinstance(ra, (int, float)) and not isinstance(ra, bool) and ra >= 0:
            return float(ra)
        return None

    def delay_after_response(self, request: Request, attempt: int, response: Response) -> Optional[float]:
        """Seconds to wait before sending again, or ``None`` when the response is final.

        ``attempt`` counts the tries already made minus one (0 after the first).
        """
        if attempt >= self.max_retries:
            return None
        if response.status == 429:
            wait = self._retry_after(response)
            if wait is None or wait <= 0:
                # Retry-After: 0 (or a date in the past) would mean no wait at all; back off as Go and Node do.
                return self._backoff(attempt)
            return None if wait > MAX_RETRY_AFTER else wait
        if response.status >= 500 and request.retry_safe:
            wait = self._retry_after(response)
            if wait is not None and wait > MAX_RETRY_AFTER:
                return None
            return max(wait or 0.0, self._backoff(attempt))
        return None

    @staticmethod
    def done_if_gone(request: Request, uncertain: bool, response: Response) -> bool:
        """Whether a 404 is the success of an earlier try: ``uncertain`` is True
        when an earlier try ended in a 5xx or without a response, so the server
        may have done the work then."""
        return request.gone_is_done and uncertain and response.status == 404

    def delay_after_failure(self, request: Request, attempt: int) -> Optional[float]:
        """Like :meth:`delay_after_response` for a send that produced no response."""
        if attempt >= self.max_retries or not request.retry_safe:
            return None
        return self._backoff(attempt)

    # -- incoming ---------------------------------------------------------

    def decode(self, response: Response) -> Any:
        """Return the decoded JSON body of a 2xx response (``None`` if empty) or raise."""
        if response.too_large:
            raise APIError(
                "the API returned a body larger than %d bytes" % MAX_RESPONSE_BYTES,
                code="invalid_response",
                status=response.status,
                request_id=response.headers.get("x-request-id") or None,
            )
        if 200 <= response.status < 300:
            if response.status == 204 or not response.body.strip():
                return None
            try:
                return json.loads(response.body.decode("utf-8"))
            except ValueError:
                raise APIError(
                    "the API returned a body that is not JSON",
                    code="invalid_response",
                    status=response.status,
                    request_id=response.headers.get("x-request-id") or None,
                ) from None
        raise self.error_from(response)

    def error_from(self, response: Response) -> PurpleumeError:
        status = response.status
        env = _error_envelope(response.body)
        code = env.get("code")
        message = env.get("message")
        request_id = env.get("requestId") or response.headers.get("x-request-id")
        cls = (_CODE_ERRORS.get(code) if isinstance(code, str) else None) or _STATUS_ERRORS.get(
            status, ServerError if status >= 500 else APIError
        )
        err: PurpleumeError = cls(
            message if isinstance(message, str) and message else "HTTP %d from the purpleUMe API" % status,
            code=code
            if isinstance(code, str) and code
            else _STATUS_CODES.get(status, "internal" if status >= 500 else "unknown"),
            status=status,
            request_id=request_id if isinstance(request_id, str) and request_id else None,
            retry_after=self._retry_after(response) if status in (429, 503) else None,
        )
        return err

    @staticmethod
    def connection_error(method: str, cause: BaseException) -> APIConnectionError:
        """The error for a send that got no response; raise it ``from cause``.

        The message names the kind of failure and the exception type, never
        the exception's text, which can quote the URL or proxy credentials.
        The original exception stays available as ``__cause__``.
        """
        kind = failure_kind(cause)
        return APIConnectionError(
            "%s request failed without a response: %s (%s)" % (method, kind, type(cause).__name__)
        )


def _chain(err: BaseException) -> "list[BaseException]":
    """``err`` and what it wraps (``reason`` of a URLError, ``__cause__``, ``__context__``)."""
    seen: "list[BaseException]" = []
    todo: "list[Optional[BaseException]]" = [err]
    while todo and len(seen) < 16:
        e = todo.pop(0)
        if e is None or any(e is s for s in seen):
            continue
        seen.append(e)
        reason = getattr(e, "reason", None)
        todo.extend([reason if isinstance(reason, BaseException) else None, e.__cause__, e.__context__])
    return seen


def failure_kind(err: BaseException) -> str:
    """What kind of network failure ``err`` is, for the message of :class:`APIConnectionError`."""
    import socket
    import ssl

    chain = _chain(err)
    names = {type(e).__name__ for e in chain}
    for e in chain:
        if isinstance(e, ssl.SSLCertVerificationError):
            return "TLS certificate verification failed"
    if any("Proxy" in n for n in names):
        return "proxy error"
    for e in chain:
        if isinstance(e, socket.gaierror):
            return "DNS lookup failed"
    if any(isinstance(e, (socket.timeout, TimeoutError)) for e in chain) or any("Timeout" in n for n in names):
        return "timed out"
    for e in chain:
        if isinstance(e, ssl.SSLError):
            return "TLS error"
        if isinstance(e, ConnectionRefusedError):
            return "connection refused"
        if isinstance(e, ConnectionResetError):
            return "connection reset"
    return "network error"


def _error_envelope(body: bytes) -> Mapping[str, Any]:
    """The ``error`` object of an error body, or ``{}`` if the body is not the envelope."""
    try:
        doc = json.loads(body.decode("utf-8"))
    except ValueError:
        return {}
    if isinstance(doc, dict) and isinstance(doc.get("error"), dict):
        err: Dict[str, Any] = doc["error"]
        return err
    return {}
