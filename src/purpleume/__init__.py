"""purpleUMe SDK for Python.

For use on *your server* (never ship the API secret to a browser or a mobile
app):

* connection tokens signed locally: :class:`AccessToken`, :func:`create_token`
* the REST API: :class:`Client` (standard library only) and
  :class:`AsyncClient` (needs ``httpx``: ``pip install "purpleume[async]"``)
* webhooks: :func:`verify_webhook` and typed :class:`Event` objects
* taking part in rooms, for AI agents: :mod:`purpleume.rtc`, which is not
  imported here and needs ``pip install "purpleume[rtc]"`` and Python 3.11
"""

from __future__ import annotations

from ._version import __version__
from .async_client import AsyncClient
from .client import Client
from .errors import (
    APIConnectionError,
    APIError,
    AuthenticationError,
    ConflictError,
    ErrorCode,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
    PurpleumeError,
    RateLimitError,
    ServerError,
    ValidationError,
    WebhookSignatureError,
)
from .events import (
    EVENT_TYPES,
    Event,
    EventData,
    FreeTierThresholdData,
    ModerationAvailabilityData,
    ModerationFlaggedData,
    ModerationPausedData,
    ModerationResumedData,
    ParticipantEventData,
    RoomEventData,
    RoomUsage,
    TrackEventData,
    UnknownEventData,
    WebhookTestData,
    parse_event,
)
from .models import (
    FreeTier,
    ModerationIncident,
    ModerationSettings,
    Page,
    Participant,
    ParticipantRef,
    Region,
    RegionCore,
    RegionEdge,
    RegionModeration,
    Room,
    RoomRef,
    TokenResponse,
    TokensRevoked,
    Track,
    TrackLayer,
    TrackRef,
    UsagePeriod,
    UsageReport,
    UsageTotals,
    WebhookDelivery,
    WebhookEndpoint,
    WebhookEndpointWithSecret,
)
from .token import (
    AccessToken,
    DecodedToken,
    Grants,
    create_token,
    decode_token,
    derive_public_key,
    derive_signing_seed,
    derive_token_key_material,
    derive_verify_key,
    key_id_from_secret,
    sign_claims,
)
from .webhook import (
    DEFAULT_TOLERANCE,
    EVENT_ID_HEADER,
    SIGNATURE_HEADER,
    sign_webhook,
    verify_signature,
    verify_webhook,
    verify_webhook_request,
)

__all__ = [
    "__version__",
    # tokens
    "AccessToken",
    "Grants",
    "DecodedToken",
    "create_token",
    "decode_token",
    "sign_claims",
    "derive_token_key_material",
    "derive_verify_key",
    "derive_signing_seed",
    "derive_public_key",
    "key_id_from_secret",
    # REST
    "Client",
    "AsyncClient",
    "Page",
    "TokenResponse",
    "TokensRevoked",
    "Region",
    "RegionCore",
    "RegionEdge",
    "RegionModeration",
    "Room",
    "Participant",
    "Track",
    "TrackLayer",
    "UsageReport",
    "UsagePeriod",
    "UsageTotals",
    "FreeTier",
    "WebhookEndpoint",
    "WebhookEndpointWithSecret",
    "WebhookDelivery",
    "ModerationSettings",
    "ModerationIncident",
    "RoomRef",
    "ParticipantRef",
    "TrackRef",
    # webhooks
    "verify_webhook",
    "verify_webhook_request",
    "verify_signature",
    "sign_webhook",
    "SIGNATURE_HEADER",
    "EVENT_ID_HEADER",
    "DEFAULT_TOLERANCE",
    "Event",
    "EventData",
    "EVENT_TYPES",
    "RoomEventData",
    "RoomUsage",
    "ParticipantEventData",
    "TrackEventData",
    "ModerationFlaggedData",
    "ModerationAvailabilityData",
    "ModerationPausedData",
    "ModerationResumedData",
    "FreeTierThresholdData",
    "WebhookTestData",
    "UnknownEventData",
    "parse_event",
    # errors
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
