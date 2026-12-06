"""The error type of purpleume.rtc, and how wire errors become one."""

from __future__ import annotations

import os
import re
import traceback
from typing import Any, Mapping, Optional

from ..errors import PurpleumeError

#: Error codes. Codes the server adds later are passed through unchanged.
CODES = (
    "invalid_token",  # the token is not a connection token
    "invalid_request",  # an argument is not valid
    "unauthorized",  # the token was rejected or has expired
    "forbidden",  # the token or the server does not allow it
    "account_suspended",  # the purpleUMe account is suspended
    "limit_exceeded",  # see RTCError.limit
    "rate_limited",  # see RTCError.retry_after
    "region_at_capacity",  # no room for more participants now
    "not_connected",  # the room is not connected, or the track is gone
    "not_found",  # nobody a message was addressed to is in the room
    "connection_failed",  # the server could not be reached, or the connection broke
    "timeout",  # no reply in time
    "internal",  # a fault on the server or in this package
)


class RTCError(PurpleumeError):
    """Something went wrong in a room. ``code`` says what (see the README).

    ``reason`` refines ``code`` where the server gives one, ``limit`` names the
    limit that was hit (``limit_exceeded``) and ``retry_after`` is how many
    seconds the server asks to wait.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        reason: Optional[str] = None,
        limit: Optional[str] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(message, code=code, retry_after=retry_after)
        self.reason = reason
        self.limit = limit


_PUBLIC = {
    "token_expired": "unauthorized",
    "region_mismatch": "unauthorized",
    "banned": "forbidden",
    "not_found": "not_connected",
    "negotiation_failed": "connection_failed",
}
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def public_code(wire: object) -> str:
    """Folds the codes that exist only on the wire into public ones."""
    if not isinstance(wire, str) or not _CODE.fullmatch(wire):
        return "internal"
    return _PUBLIC.get(wire, wire)


def describe(e: BaseException) -> str:
    """An unexpected error for the log, without its text: that may quote a
    message or an SDP."""
    where = traceback.extract_tb(e.__traceback__)[-1:]
    return type(e).__name__ + "".join(" at %s:%s" % (os.path.basename(f.filename), f.lineno) for f in where)


def wire_error(m: Mapping[str, Any]) -> RTCError:
    def text(key: str) -> Optional[str]:
        v = m.get(key)
        return v if isinstance(v, str) and v else None

    after = m.get("retryAfter")
    return RTCError(
        public_code(m.get("code")),
        text("message") or "server error %s" % text("code"),
        reason=text("reason"),
        limit=text("limit"),
        retry_after=float(after) if isinstance(after, (int, float)) and after > 0 else None,
    )
