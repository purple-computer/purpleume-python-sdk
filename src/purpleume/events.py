"""Webhook events (``Event`` schema of ``api/openapi.yaml``) as frozen dataclasses.

One :class:`Event` class carries every event; ``event.data`` is the typed
payload. Branch on ``event.type`` or, for type checkers, on
``isinstance(event.data, ParticipantEventData)``.

Forward compatibility: an event type this SDK version does not know, or a
known type whose data does not have the documented shape, is returned with
``data`` as :class:`UnknownEventData` instead of raising.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Union

from . import models as _m
from .models import JSON, ParticipantRef, RoomRef, TrackRef

__all__ = [
    "EVENT_TYPES",
    "Event",
    "EventData",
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
]

EVENT_TYPES = (
    "room.started",
    "room.finished",
    "participant.joined",
    "participant.left",
    "track.published",
    "track.unpublished",
    "moderation.flagged",
    "moderation.unavailable",
    "moderation.recovered",
    "moderation.paused",
    "moderation.resumed",
    "usage.free_tier_threshold",
    "webhook.test",
)


@dataclass(frozen=True)
class RoomUsage:
    """Totals of a finished room session."""

    duration_seconds: Optional[int] = None
    participant_minutes: Optional[int] = None
    moderation_minutes: Optional[int] = None
    peak_participants: Optional[int] = None


@dataclass(frozen=True)
class RoomEventData:
    """``room.started`` / ``room.finished``. ``usage`` is present on ``room.finished``."""

    room: RoomRef
    usage: Optional[RoomUsage] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "RoomEventData":
        room = _m._obj(d, "room")
        _m._str(room, "name"), _m._str(room, "sid")
        usage = _m._opt_obj(d, "usage")
        return cls(
            room=RoomRef.from_dict(room),
            usage=None
            if usage is None
            else RoomUsage(
                duration_seconds=_m._opt_int(usage, "durationSeconds"),
                participant_minutes=_m._opt_int(usage, "participantMinutes"),
                moderation_minutes=_m._opt_int(usage, "moderationMinutes"),
                peak_participants=_m._opt_int(usage, "peakParticipants"),
            ),
        )


@dataclass(frozen=True)
class ParticipantEventData:
    """``participant.joined`` / ``participant.left``.

    ``reason`` (``left``, ``kicked``, ``banned``, ``replaced``, ``timeout``,
    ``room_closed``, ``account_suspended``, ``moderation``, ``server_restart``,
    ``free_allowance_exhausted``, ``spending_limit``; newer servers may send others) and ``duration_seconds`` are present on ``participant.left``.
    """

    room: RoomRef
    participant: ParticipantRef
    reason: Optional[str] = None
    duration_seconds: Optional[int] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "ParticipantEventData":
        room, participant = _m._obj(d, "room"), _m._obj(d, "participant")
        _m._str(room, "name"), _m._str(room, "sid")
        _m._str(participant, "sid"), _m._str(participant, "identity")
        return cls(
            room=RoomRef.from_dict(room),
            participant=ParticipantRef.from_dict(participant),
            reason=_m._opt_str(d, "reason"),
            duration_seconds=_m._opt_int(d, "durationSeconds"),
        )


@dataclass(frozen=True)
class TrackEventData:
    """``track.published`` / ``track.unpublished``."""

    room: RoomRef
    participant: ParticipantRef
    track: TrackRef

    @classmethod
    def from_dict(cls, d: JSON) -> "TrackEventData":
        track = _m._obj(d, "track")
        _m._str(track, "sid"), _m._str(track, "kind"), _m._str(track, "source")
        return cls(
            room=RoomRef.from_dict(_m._obj(d, "room")),
            participant=ParticipantRef.from_dict(_m._obj(d, "participant")),
            track=TrackRef.from_dict(track),
        )


@dataclass(frozen=True)
class ModerationFlaggedData:
    """``moderation.flagged``. ``category``: ``sexual`` / ``violence`` / ``dangerous``;
    ``action``: ``notify`` / ``blur`` / ``block`` / ``disconnect``; ``score`` is 0..1."""

    incident_id: str
    room: RoomRef
    participant: ParticipantRef
    track: TrackRef
    category: str
    score: float
    action: str
    processed_in: Optional[str] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "ModerationFlaggedData":
        return cls(
            incident_id=_m._str(d, "incidentId"),
            room=RoomRef.from_dict(_m._obj(d, "room")),
            participant=ParticipantRef.from_dict(_m._obj(d, "participant")),
            track=TrackRef.from_dict(_m._obj(d, "track")),
            category=_m._str(d, "category"),
            score=_m._float(d, "score"),
            action=_m._str(d, "action"),
            processed_in=_m._opt_str(d, "processedIn"),
        )


@dataclass(frozen=True)
class ModerationAvailabilityData:
    """``moderation.unavailable`` / ``moderation.recovered``. ``fail_mode``: ``open`` / ``closed``."""

    fail_mode: str
    affected_rooms: Optional[int] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "ModerationAvailabilityData":
        return cls(fail_mode=_m._str(d, "failMode"), affected_rooms=_m._opt_int(d, "affectedRooms"))


@dataclass(frozen=True)
class ModerationPausedData:
    """``moderation.paused``: the account's moderation stopped. Video keeps
    flowing and is not analysed.

    ``reason``: ``quota`` (a Free account has used the billing period's free
    moderation minutes or its free allowance) or ``review`` (its sign-up is
    being reviewed); newer servers may send others. ``room`` is the room the
    pause was noticed in, ``None`` for the account as a whole (a pause covers
    every room of the account). ``resumes_at`` (aware UTC) is when moderation
    resumes by itself, ``None`` when not known. ``used_minutes`` and
    ``limit_minutes`` are present when the reason is a limit of minutes.
    """

    account: str
    reason: str
    room: Optional[RoomRef] = None
    resumes_at: Optional[_dt.datetime] = None
    used_minutes: Optional[int] = None
    limit_minutes: Optional[int] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "ModerationPausedData":
        room = _m._opt_obj(d, "room")
        return cls(
            account=_m._str(d, "account"),
            reason=_m._str(d, "reason"),
            room=None if room is None else RoomRef.from_dict(room),
            resumes_at=_m._opt_time(d, "resumesAt"),
            used_minutes=_m._opt_int(d, "usedMinutes"),
            limit_minutes=_m._opt_int(d, "limitMinutes"),
        )


@dataclass(frozen=True)
class ModerationResumedData:
    """``moderation.resumed``. ``reason`` is the reason of the pause that
    ended; ``room`` is ``None`` for the account as a whole."""

    account: str
    reason: str
    room: Optional[RoomRef] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "ModerationResumedData":
        room = _m._opt_obj(d, "room")
        return cls(
            account=_m._str(d, "account"),
            reason=_m._str(d, "reason"),
            room=None if room is None else RoomRef.from_dict(room),
        )


@dataclass(frozen=True)
class FreeTierThresholdData:
    """``usage.free_tier_threshold``. ``meter``: ``free_allowance`` (the free
    tier, an amount: ``used`` / ``included`` in micro-dollars and
    ``used_usd`` / ``allowance_usd`` in dollars), ``spending_limit`` (Pro
    and Business plans: ``used`` is the billed usage and ``included`` the
    spending limit, in micro-dollars, with the same in dollars in
    ``used_usd`` / ``allowance_usd``) or a meter name;
    ``percent`` is 80 or 100. ``period_start`` (inclusive) and ``period_end``
    (exclusive) are the billing period the free tier is counted in, as aware
    UTC datetimes."""

    meter: str
    percent: int
    used: int
    included: int
    period_start: _dt.datetime
    period_end: _dt.datetime
    used_usd: Optional[str] = None
    allowance_usd: Optional[str] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "FreeTierThresholdData":
        return cls(
            meter=_m._str(d, "meter"),
            percent=_m._int(d, "percent"),
            used=_m._int(d, "used"),
            included=_m._int(d, "included"),
            period_start=_m._time(d, "periodStart"),
            period_end=_m._time(d, "periodEnd"),
            used_usd=_m._opt_str(d, "usedUsd"),
            allowance_usd=_m._opt_str(d, "allowanceUsd"),
        )


@dataclass(frozen=True)
class WebhookTestData:
    """``webhook.test``."""

    message: Optional[str] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "WebhookTestData":
        return cls(message=_m._opt_str(d, "message"))


@dataclass(frozen=True)
class UnknownEventData:
    """Data of an event this SDK version cannot type. ``raw`` is the JSON value as received."""

    raw: Any = None


EventData = Union[
    RoomEventData,
    ParticipantEventData,
    TrackEventData,
    ModerationFlaggedData,
    ModerationAvailabilityData,
    ModerationPausedData,
    ModerationResumedData,
    FreeTierThresholdData,
    WebhookTestData,
    UnknownEventData,
]

_DATA_PARSERS: Dict[str, Callable[[JSON], EventData]] = {
    "room.started": RoomEventData.from_dict,
    "room.finished": RoomEventData.from_dict,
    "participant.joined": ParticipantEventData.from_dict,
    "participant.left": ParticipantEventData.from_dict,
    "track.published": TrackEventData.from_dict,
    "track.unpublished": TrackEventData.from_dict,
    "moderation.flagged": ModerationFlaggedData.from_dict,
    "moderation.unavailable": ModerationAvailabilityData.from_dict,
    "moderation.recovered": ModerationAvailabilityData.from_dict,
    "moderation.paused": ModerationPausedData.from_dict,
    "moderation.resumed": ModerationResumedData.from_dict,
    "usage.free_tier_threshold": FreeTierThresholdData.from_dict,
    "webhook.test": WebhookTestData.from_dict,
}


@dataclass(frozen=True)
class Event:
    """One event, as delivered to a webhook endpoint or listed by ``GET /v1/events``.

    ``id`` is stable across redeliveries: de-duplicate on it. ``region`` is
    ``None`` for project-wide events. ``created`` is Unix seconds.
    """

    id: str
    type: str
    created: int
    region: Optional[str]
    project: str
    api_version: str
    data: EventData
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def created_at(self) -> _dt.datetime:
        """``created`` as an aware UTC ``datetime``."""
        return _dt.datetime.fromtimestamp(self.created, tz=_dt.timezone.utc)

    @classmethod
    def from_dict(cls, d: JSON) -> "Event":
        """Build an event from a decoded JSON object. Raises ``ValueError`` if the envelope is malformed."""
        try:
            return _event(d)
        except _m._Malformed as e:
            raise ValueError("not a purpleUMe event: %s" % e) from None


def _event(d: JSON) -> Event:
    d = _m.as_object(d, "event")
    type_ = _m._str(d, "type")
    data: EventData = UnknownEventData(raw=d.get("data"))
    parser = _DATA_PARSERS.get(type_)
    if parser is not None:
        try:
            data = parser(_m.as_object(d.get("data"), "data"))
        except _m._Malformed:
            pass  # keep UnknownEventData: a changed payload must not break receivers
    return Event(
        id=_m._str(d, "id"),
        type=type_,
        created=_m._int(d, "created"),
        region=_m._opt_str(d, "region"),
        project=_m._opt_str(d, "project") or "",
        api_version=_m._opt_str(d, "apiVersion") or "",
        data=data,
        raw=d,
    )


def parse_event(value: Mapping[str, Any]) -> Event:
    """Alias of :meth:`Event.from_dict`."""
    return Event.from_dict(value)
