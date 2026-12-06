"""Webhook signature verification (``Purpleume-Signature``).

The header is ``t=<unix seconds>,v1=<hex>[,v1=<hex>...]`` where each ``v1`` is
``HMAC-SHA256(key=secret, message="<t>." + raw body)``. While a secret is being
rotated a delivery carries two ``v1`` values; any match is accepted.

Always pass the request body exactly as received (bytes). A body that was
parsed and re-encoded will not match.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from typing import List, Mapping, Optional, Sequence, Union

from .errors import ValidationError, WebhookSignatureError
from .events import Event

__all__ = [
    "SIGNATURE_HEADER",
    "EVENT_ID_HEADER",
    "DEFAULT_TOLERANCE",
    "verify_webhook",
    "verify_webhook_request",
    "verify_signature",
    "sign_webhook",
]

# The body types accepted: always the raw bytes of the request, never text.
BytesLike = Union[bytes, bytearray, memoryview]

SIGNATURE_HEADER = "Purpleume-Signature"
EVENT_ID_HEADER = "Purpleume-Event-Id"
DEFAULT_TOLERANCE = 300

# Cap on v1 values examined, so a hostile header cannot cause unbounded HMAC
# comparisons (same cap as the server's helper). Rotation produces two.
_MAX_SIGNATURES = 8
_INT_RE = re.compile(r"[+-]?[0-9]{1,19}")
_HEX_RE = re.compile(r"[0-9a-fA-F]{64}")


def _check_secret(secret: object) -> None:
    # An empty key would still "verify" a signature made with an empty key, so
    # a missing environment variable must fail loudly as a configuration
    # error (like the Go and Node SDKs), not as a bad delivery.
    if not isinstance(secret, str) or not secret:
        raise ValidationError("the webhook signing secret is empty")


def _mac(secret: str, timestamp: int, body: bytes) -> bytes:
    # The key is the whole secret string as shown to the customer ("whsec_...").
    h = hmac.new(secret.encode("utf-8"), digestmod=hashlib.sha256)
    h.update(b"%d." % timestamp)
    h.update(body)
    return h.digest()


def _body_bytes(raw_body: object) -> bytes:
    if isinstance(raw_body, (bytes, bytearray, memoryview)):
        return bytes(raw_body)
    raise TypeError(
        "raw_body must be the request body as bytes, exactly as received "
        "(a decoded or re-encoded body does not verify)"
    )


def sign_webhook(body: BytesLike, secrets: Union[str, Sequence[str]], timestamp: Optional[int] = None) -> str:
    """Return the ``Purpleume-Signature`` value for ``body``; one ``v1`` per secret.

    For testing your own receiver: the server is what signs real deliveries.
    """
    ts = int(time.time()) if timestamp is None else int(timestamp)
    data = _body_bytes(body)
    keys = [secrets] if isinstance(secrets, str) else list(secrets)
    return "t=%d" % ts + "".join(",v1=" + _mac(s, ts, data).hex() for s in keys)


def verify_signature(
    raw_body: BytesLike,
    signature_header: str,
    secret: str,
    tolerance: int = DEFAULT_TOLERANCE,
    now: Optional[float] = None,
) -> None:
    """Check the signature only; raise :class:`WebhookSignatureError` unless it is valid.

    ``tolerance`` is in seconds and applies in both directions (stale and
    future timestamps are rejected); a value <= 0 means the default of 300.
    An empty ``secret`` is a configuration error: :class:`ValidationError`.
    """
    _check_secret(secret)
    body = _body_bytes(raw_body)
    if not isinstance(signature_header, str):
        raise WebhookSignatureError("missing signature header", reason="format")
    if tolerance <= 0:
        tolerance = DEFAULT_TOLERANCE

    timestamp: Optional[int] = None
    candidates: List[bytes] = []
    for part in signature_header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            raise WebhookSignatureError("malformed signature header", reason="format")
        if key == "t":
            if timestamp is not None or not _INT_RE.fullmatch(value):
                raise WebhookSignatureError("malformed signature header", reason="format")
            timestamp = int(value)
        elif key == "v1":
            if not _HEX_RE.fullmatch(value):
                raise WebhookSignatureError("malformed signature header", reason="format")
            if len(candidates) < _MAX_SIGNATURES:
                candidates.append(bytes.fromhex(value))
        # Unknown keys (a future v2) are ignored so old receivers keep working.
    if timestamp is None or not candidates:
        raise WebhookSignatureError("malformed signature header", reason="format")

    want = _mac(secret, timestamp, body)
    matched = False
    for candidate in candidates:
        # No early exit: every candidate is compared in constant time.
        if hmac.compare_digest(candidate, want):
            matched = True
    if not matched:
        raise WebhookSignatureError("no matching signature", reason="mismatch")

    # Checked after the MAC so a caller without the secret learns nothing about our clock.
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance:
        raise WebhookSignatureError("signature timestamp outside the tolerance window", reason="expired")


def verify_webhook(
    raw_body: BytesLike,
    signature_header: str,
    secret: str,
    tolerance: int = DEFAULT_TOLERANCE,
    now: Optional[float] = None,
) -> Event:
    """Verify a delivery and return its event.

    ``raw_body`` is the request body as received, ``signature_header`` the
    value of ``Purpleume-Signature`` and ``secret`` the endpoint's signing
    secret (``whsec_...``). Raises :class:`WebhookSignatureError` (``reason``:
    ``format``, ``mismatch``, ``expired`` or ``payload``); an empty
    ``secret`` raises :class:`ValidationError`. Event types unknown
    to this SDK version are returned with ``data`` as ``UnknownEventData``.
    """
    verify_signature(raw_body, signature_header, secret, tolerance, now)
    try:
        return Event.from_dict(json.loads(_body_bytes(raw_body).decode("utf-8")))
    except ValueError:  # JSONDecodeError, UnicodeDecodeError, malformed envelope
        raise WebhookSignatureError("the signed body is not an event object", reason="payload") from None


def verify_webhook_request(
    raw_body: BytesLike,
    headers: Mapping[str, str],
    secret: str,
    tolerance: int = DEFAULT_TOLERANCE,
    now: Optional[float] = None,
) -> Event:
    """Like :func:`verify_webhook`, taking the request's header mapping (any letter case)."""
    _check_secret(secret)
    value: Optional[str] = None
    for name, v in headers.items():
        if isinstance(name, str) and name.lower() == "purpleume-signature":
            value = v
            break
    if value is None:
        raise WebhookSignatureError("the Purpleume-Signature header is missing", reason="format")
    return verify_webhook(raw_body, value, secret, tolerance, now)
