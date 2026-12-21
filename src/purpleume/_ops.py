"""Every operation of ``api/openapi.yaml`` as a function that builds an :class:`Op`.

The sync and async clients are thin wrappers around these, so paths, query
strings, bodies, validation and response typing exist exactly once.

Retry safety (``retry_safe``) says whether a call may be repeated after a 5xx
or a network failure: GET, DELETE and PATCH (set-style updates) may, as may
the two POSTs that have no lasting side effect when repeated (mint a token,
mute). Creating an endpoint, rotating a secret, sending a test event and
resending a delivery are never repeated automatically.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import models as m
from ._core import Op, Request, path_id, segment
from .errors import ValidationError
from .events import Event, _event
from .token import (
    Grants,
    grants_to_dict,
    validate_identity,
    validate_max_resolution,
    validate_moderation_mode,
    validate_metadata,
    validate_name,
    validate_region,
    validate_room,
    validate_sources,
    validate_ttl,
)

DateLike = Union[str, _dt.date]
TimeLike = Union[str, _dt.datetime]
Query = Tuple[Tuple[str, str], ...]


def _none(_: Any) -> None:
    return None


def _query(*pairs: Tuple[str, Optional[str]]) -> Query:
    return tuple((k, v) for k, v in pairs if v is not None)


def _region(region: Optional[str]) -> Optional[str]:
    return None if region is None else validate_region(region)


def _limit(limit: Optional[int], maximum: int = 200) -> Optional[str]:
    if limit is None:
        return None
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
        raise ValidationError("limit must be an integer between 1 and %d" % maximum)
    return str(limit)


def _cursor(cursor: Optional[str]) -> Optional[str]:
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise ValidationError("cursor must be a non-empty string")
    return cursor


def _date(value: DateLike, name: str) -> str:
    if isinstance(value, _dt.datetime):
        return value.date().isoformat()
    if isinstance(value, _dt.date):
        return value.isoformat()
    if isinstance(value, str) and value:
        return value
    raise ValidationError("%s must be a date or a YYYY-MM-DD string" % name)


def _time(value: Optional[TimeLike], name: str) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, _dt.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValidationError("%s must be a timezone-aware datetime" % name)
        return value.astimezone(_dt.timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, str) and value:
        return value
    raise ValidationError("%s must be an aware datetime or an RFC 3339 string" % name)


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError("%s must be a bool" % name)
    return value


def _str(value: object, name: str, limit: Optional[int] = None) -> str:
    if not isinstance(value, str) or (limit is not None and len(value) > limit):
        raise ValidationError(
            "%s must be a string" % name if limit is None else "%s must be a string of at most %d characters" % (name, limit)
        )
    return value


def _event_types(events: object) -> List[str]:
    # Not checked against the known list: the server may add types before the SDK does.
    if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
        raise ValidationError("events must be a list of event type strings")
    out = list(events)
    if not all(isinstance(e, str) and e for e in out):
        raise ValidationError("events must be a list of event type strings")
    return out


def _events_page(value: Any) -> m.Page[Event]:
    return m.parse_page(_event, "event")(value)


# --- tokens, regions -------------------------------------------------------


def create_token(
    *,
    room: str,
    identity: str,
    region: Optional[str] = None,
    name: Optional[str] = None,
    metadata: Optional[str] = None,
    ttl: Optional[int] = None,
    grants: Optional[Grants] = None,
    moderation: Optional[bool] = None,
    max_resolution: Optional[str] = None,
    moderation_mode: Optional[str] = None,
) -> Op[m.TokenResponse]:
    body: Dict[str, Any] = {"room": validate_room(room), "identity": validate_identity(identity)}
    if region is not None:
        body["region"] = validate_region(region)
    if name is not None:
        body["name"] = validate_name(name)
    if metadata is not None:
        body["metadata"] = validate_metadata(metadata)
    if ttl is not None:
        body["ttl"] = validate_ttl(ttl)
    if grants is not None:
        body["grants"] = grants_to_dict(grants)
    if moderation is not None:
        body["moderation"] = _bool(moderation, "moderation")
    # Like the Go SDK (omitempty), "" means "not set" and is left out.
    if max_resolution is not None and validate_max_resolution(max_resolution) != "":
        body["maxResolution"] = max_resolution
    if moderation_mode is not None and validate_moderation_mode(moderation_mode) != "":
        body["moderationMode"] = moderation_mode
    return Op(
        Request("POST", "/v1/tokens", body=body, retry_safe=True),
        m.parse_one(m.TokenResponse.from_dict, "token response"),
    )


def revoke_all_tokens() -> Op[m.TokensRevoked]:
    # Safe to repeat: a repeat only returns the same or a later instant.
    return Op(
        Request("POST", "/v1/tokens/revoke-all", retry_safe=True),
        m.parse_one(m.TokensRevoked.from_dict, "tokens revoked"),
    )


def list_regions() -> Op[List[m.Region]]:
    # Public endpoint (security: []): the secret is not sent.
    return Op(
        Request("GET", "/v1/regions", retry_safe=True, auth=False),
        m.parse_list(m.Region.from_dict, "region"),
    )


# --- rooms, participants ---------------------------------------------------


def list_rooms(
    *, region: Optional[str] = None, cursor: Optional[str] = None, limit: Optional[int] = None
) -> Op[m.Page[m.Room]]:
    q = _query(("region", _region(region)), ("cursor", _cursor(cursor)), ("limit", _limit(limit)))
    return Op(Request("GET", "/v1/rooms", query=q, retry_safe=True), m.parse_page(m.Room.from_dict, "room"))


def _room_path(room: str) -> str:
    return "/v1/rooms/" + segment(validate_room(room))


def get_room(room: str, *, region: Optional[str] = None) -> Op[m.Room]:
    return Op(
        Request("GET", _room_path(room), query=_query(("region", _region(region))), retry_safe=True),
        m.parse_one(m.Room.from_dict, "room"),
    )


def close_room(room: str, *, region: Optional[str] = None) -> Op[None]:
    return Op(
        Request("DELETE", _room_path(room), query=_query(("region", _region(region))), retry_safe=True, gone_is_done=True),
        _none,
    )


def send_message(
    room: str,
    payload: str,
    *,
    topic: Optional[str] = None,
    to: Optional[Sequence[str]] = None,
    region: Optional[str] = None,
) -> Op[None]:
    if not isinstance(payload, str) or not payload:
        raise ValidationError("payload must be a non-empty string")
    body: Dict[str, Any] = {"payload": payload}
    if topic is not None:
        if not isinstance(topic, str):
            raise ValidationError("topic must be a string")
        body["topic"] = topic
    if to is not None:
        if isinstance(to, str):
            raise ValidationError("to must be a sequence of identities, not a string")
        body["to"] = [validate_identity(i) for i in to]
    # Not repeated after a 5xx or a network error: it may have been delivered.
    return Op(Request("POST", _room_path(room) + "/messages", query=_query(("region", _region(region))), body=body), _none)


def list_participants(
    room: str, *, region: Optional[str] = None, cursor: Optional[str] = None, limit: Optional[int] = None
) -> Op[m.Page[m.Participant]]:
    # Participant pages are larger than the others: default 100, at most 500.
    q = _query(("region", _region(region)), ("cursor", _cursor(cursor)), ("limit", _limit(limit, 500)))
    return Op(
        Request("GET", _room_path(room) + "/participants", query=q, retry_safe=True),
        m.parse_page(m.Participant.from_dict, "participant"),
    )


def _participant_path(room: str, identity: str) -> str:
    return _room_path(room) + "/participants/" + segment(validate_identity(identity))


def remove_participant(room: str, identity: str, *, ban: bool = False, region: Optional[str] = None) -> Op[None]:
    banned = _bool(ban, "ban")
    q = _query(("region", _region(region)), ("ban", "true" if banned else None))
    # A 404 after an uncertain try means it did the kick, but not that a ban was
    # written: with ban=True the 404 is reported as it is.
    return Op(Request("DELETE", _participant_path(room, identity), query=q, retry_safe=True, gone_is_done=not banned), _none)


def mute_participant(
    room: str,
    identity: str,
    *,
    muted: bool = True,
    sources: Optional[Sequence[str]] = None,
    region: Optional[str] = None,
) -> Op[None]:
    body: Dict[str, Any] = {"muted": _bool(muted, "muted")}
    if sources is not None:
        body["sources"] = validate_sources(sources)
    return Op(
        Request(
            "POST",
            _participant_path(room, identity) + "/mute",
            query=_query(("region", _region(region))),
            body=body,
            retry_safe=True,
        ),
        _none,
    )


# --- usage -----------------------------------------------------------------


def get_usage(
    *,
    from_date: DateLike,
    to_date: DateLike,
    granularity: Optional[str] = None,
    region: Optional[str] = None,
) -> Op[m.UsageReport]:
    if granularity is not None and granularity not in ("day", "month"):
        raise ValidationError("granularity must be 'day' or 'month'")
    q = _query(
        ("from", _date(from_date, "from_date")),
        ("to", _date(to_date, "to_date")),
        ("granularity", granularity),
        ("region", _region(region)),
    )
    return Op(
        Request("GET", "/v1/usage", query=q, retry_safe=True), m.parse_one(m.UsageReport.from_dict, "usage report")
    )


# --- webhooks --------------------------------------------------------------


def _webhook_body(
    url: Optional[str],
    events: Optional[Sequence[str]],
    description: Optional[str],
    enabled: Optional[bool],
) -> Dict[str, Any]:
    body: Dict[str, Any] = {}
    if url is not None:
        if not isinstance(url, str) or not url:
            raise ValidationError("url must be a non-empty string")
        body["url"] = url
    if events is not None:
        body["events"] = _event_types(events)
    if description is not None:
        body["description"] = _str(description, "description", 256)
    if enabled is not None:
        body["enabled"] = _bool(enabled, "enabled")
    return body


def _webhook_path(webhook_id: str) -> str:
    return "/v1/webhooks/" + path_id(webhook_id, "webhook_id")


def list_webhooks() -> Op[List[m.WebhookEndpoint]]:
    return Op(
        Request("GET", "/v1/webhooks", retry_safe=True), m.parse_list(m.WebhookEndpoint.from_dict, "webhook endpoint")
    )


def create_webhook(
    *,
    url: str,
    events: Optional[Sequence[str]] = None,
    description: Optional[str] = None,
    enabled: Optional[bool] = None,
) -> Op[m.WebhookEndpointWithSecret]:
    if url is None:
        raise ValidationError("url is required")
    return Op(
        Request("POST", "/v1/webhooks", body=_webhook_body(url, events, description, enabled)),
        m.parse_one(m.WebhookEndpointWithSecret.from_dict, "webhook endpoint"),
    )


def get_webhook(webhook_id: str) -> Op[m.WebhookEndpoint]:
    return Op(
        Request("GET", _webhook_path(webhook_id), retry_safe=True),
        m.parse_one(m.WebhookEndpoint.from_dict, "webhook endpoint"),
    )


def update_webhook(
    webhook_id: str,
    *,
    url: Optional[str] = None,
    events: Optional[Sequence[str]] = None,
    description: Optional[str] = None,
    enabled: Optional[bool] = None,
) -> Op[m.WebhookEndpoint]:
    return Op(
        Request(
            "PATCH",
            _webhook_path(webhook_id),
            body=_webhook_body(url, events, description, enabled),
            retry_safe=True,
        ),
        m.parse_one(m.WebhookEndpoint.from_dict, "webhook endpoint"),
    )


def delete_webhook(webhook_id: str) -> Op[None]:
    return Op(Request("DELETE", _webhook_path(webhook_id), retry_safe=True, gone_is_done=True), _none)


def rotate_webhook_secret(webhook_id: str) -> Op[m.WebhookEndpointWithSecret]:
    return Op(
        Request("POST", _webhook_path(webhook_id) + "/rotate-secret"),
        m.parse_one(m.WebhookEndpointWithSecret.from_dict, "webhook endpoint"),
    )


def test_webhook(webhook_id: str) -> Op[m.WebhookDelivery]:
    return Op(
        Request("POST", _webhook_path(webhook_id) + "/test"),
        m.parse_one(m.WebhookDelivery.from_dict, "webhook delivery"),
    )


def list_webhook_deliveries(
    webhook_id: str,
    *,
    status: Optional[str] = None,
    cursor: Optional[str] = None,
    limit: Optional[int] = None,
) -> Op[m.Page[m.WebhookDelivery]]:
    if status is not None and (not isinstance(status, str) or not status):
        raise ValidationError("status must be 'pending', 'succeeded', 'failed' or 'retrying'")
    q = _query(("status", status), ("cursor", _cursor(cursor)), ("limit", _limit(limit)))
    return Op(
        Request("GET", _webhook_path(webhook_id) + "/deliveries", query=q, retry_safe=True),
        m.parse_page(m.WebhookDelivery.from_dict, "webhook delivery"),
    )


def resend_webhook_delivery(webhook_id: str, delivery_id: str) -> Op[m.WebhookDelivery]:
    path = _webhook_path(webhook_id) + "/deliveries/" + path_id(delivery_id, "delivery_id") + "/resend"
    return Op(Request("POST", path), m.parse_one(m.WebhookDelivery.from_dict, "webhook delivery"))


# --- events ----------------------------------------------------------------


def list_events(
    *,
    type: Optional[str] = None,
    since: Optional[TimeLike] = None,
    cursor: Optional[str] = None,
    limit: Optional[int] = None,
) -> Op[m.Page[Event]]:
    if type is not None and (not isinstance(type, str) or not type):
        raise ValidationError("type must be an event type string")
    q = _query(
        ("type", type), ("since", _time(since, "since")), ("cursor", _cursor(cursor)), ("limit", _limit(limit))
    )
    return Op(Request("GET", "/v1/events", query=q, retry_safe=True), _events_page)


# --- moderation ------------------------------------------------------------


def get_moderation_settings() -> Op[m.ModerationSettings]:
    return Op(
        Request("GET", "/v1/moderation/settings", retry_safe=True),
        m.parse_one(m.ModerationSettings.from_dict, "moderation settings"),
    )


def update_moderation_settings(
    *,
    enabled: Optional[bool] = None,
    actions: Optional[Mapping[str, str]] = None,
    thresholds: Optional[Mapping[str, float]] = None,
    sources: Optional[Sequence[str]] = None,
    fail_mode: Optional[str] = None,
    allow_token_override: Optional[bool] = None,
    allow_remote_processing: Optional[bool] = None,
    allow_external_processing: Optional[bool] = None,
    mode: Optional[str] = None,
    allow_distillation: Optional[bool] = None,
) -> Op[m.ModerationSettings]:
    body: Dict[str, Any] = {}
    if enabled is not None:
        body["enabled"] = _bool(enabled, "enabled")
    if actions is not None:
        if not isinstance(actions, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in actions.items()
        ):
            raise ValidationError("actions must map a category to an action string")
        body["actions"] = dict(actions)
    if thresholds is not None:
        if not isinstance(thresholds, Mapping) or not all(
            isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool) and 0.5 <= v <= 0.99
            for k, v in thresholds.items()
        ):
            raise ValidationError("thresholds must map a category to a number between 0.5 and 0.99")
        body["thresholds"] = dict(thresholds)
    if sources is not None:
        if isinstance(sources, (str, bytes)) or not all(s in ("camera", "screen") for s in sources):
            raise ValidationError("sources must be a list of 'camera' and/or 'screen'")
        body["sources"] = list(sources)
    if fail_mode is not None:
        if fail_mode not in ("open", "closed"):
            raise ValidationError("fail_mode must be 'open' or 'closed'")
        body["failMode"] = fail_mode
    if mode is not None:
        if mode not in ("auto", "fixed"):
            raise ValidationError("mode must be 'auto' or 'fixed'")
        body["mode"] = mode
    if allow_token_override is not None:
        body["allowTokenOverride"] = _bool(allow_token_override, "allow_token_override")
    if allow_remote_processing is not None:
        body["allowRemoteProcessing"] = _bool(allow_remote_processing, "allow_remote_processing")
    if allow_external_processing is not None:
        body["allowExternalProcessing"] = _bool(allow_external_processing, "allow_external_processing")
    if allow_distillation is not None:
        body["allowDistillation"] = _bool(allow_distillation, "allow_distillation")
    return Op(
        Request("PATCH", "/v1/moderation/settings", body=body, retry_safe=True),
        m.parse_one(m.ModerationSettings.from_dict, "moderation settings"),
    )


def list_moderation_incidents(
    *,
    region: Optional[str] = None,
    room: Optional[str] = None,
    since: Optional[TimeLike] = None,
    cursor: Optional[str] = None,
    limit: Optional[int] = None,
) -> Op[m.Page[m.ModerationIncident]]:
    q = _query(
        ("region", _region(region)),
        ("room", None if room is None else validate_room(room)),
        ("since", _time(since, "since")),
        ("cursor", _cursor(cursor)),
        ("limit", _limit(limit)),
    )
    return Op(
        Request("GET", "/v1/moderation/incidents", query=q, retry_safe=True),
        m.parse_page(m.ModerationIncident.from_dict, "moderation incident"),
    )
