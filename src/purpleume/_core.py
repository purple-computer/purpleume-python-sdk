"""Transport-independent request/response core shared by ``Client`` and ``AsyncClient``.

Nothing in here does I/O. A client asks the core to *prepare* a request,
sends it with its own transport, and hands the outcome back; the core decides
whether to retry (and after how long) and turns the final response into a
value or an exception.
"""

from __future__ import annotations

import email.utils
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


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]  # keys lowercased
    body: bytes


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


class Core:
    def __init__(
        self,
        api_secret: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        clock: Callable[[], float] = time.time,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self.key_id = key_id_from_secret(api_secret)  # also validates the secret's shape
        self._secret = api_secret
        if not isinstance(base_url, str):
            raise ValidationError("base_url must be a string")
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
            raise ValidationError("base_url must be an http(s) URL without query or fragment")
        self.base_url = base_url.rstrip("/")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValidationError("timeout must be a positive number of seconds")
        self.timeout = float(timeout)
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValidationError("max_retries must be an integer >= 0")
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
            if wait is None:
                return self._backoff(attempt)
            return None if wait > MAX_RETRY_AFTER else wait
        if response.status >= 500 and request.retry_safe:
            wait = self._retry_after(response)
            if wait is not None and wait > MAX_RETRY_AFTER:
                return None
            return max(wait or 0.0, self._backoff(attempt))
        return None

    def delay_after_failure(self, request: Request, attempt: int) -> Optional[float]:
        """Like :meth:`delay_after_response` for a send that produced no response."""
        if attempt >= self.max_retries or not request.retry_safe:
            return None
        return self._backoff(attempt)

    # -- incoming ---------------------------------------------------------

    def decode(self, response: Response) -> Any:
        """Return the decoded JSON body of a 2xx response (``None`` if empty) or raise."""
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
        # Only the exception type: its text can quote the URL or proxy credentials.
        return APIConnectionError("%s request failed without a response (%s)" % (method, type(cause).__name__))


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
