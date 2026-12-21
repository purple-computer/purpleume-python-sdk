"""Typed results of the REST API (``api/openapi.yaml`` schemas) as frozen dataclasses.

Rules that hold for every model:

* Attribute names are snake_case versions of the JSON members.
* Members the schema marks required are plain types; optional ones are
  ``Optional[...]`` and ``None`` when absent.
* Enumerated values stay ``str`` so a value added by the server later does
  not break parsing.
* ``raw`` holds the decoded JSON object as received, including members this
  version of the SDK does not know.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Generic, List, Mapping, Optional, TypeVar

from .errors import APIError

__all__ = [
    "Page",
    "TokenResponse",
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
]

T = TypeVar("T")
JSON = Mapping[str, Any]


class _Malformed(Exception):
    """A decoded body does not have the documented shape."""


# --- field readers ---------------------------------------------------------


def as_object(value: Any, what: str = "value") -> JSON:
    if not isinstance(value, dict):
        raise _Malformed("%s is not an object" % what)
    return value


def _req(d: JSON, key: str) -> Any:
    if key not in d or d[key] is None:
        raise _Malformed("missing member %r" % key)
    return d[key]


def _str(d: JSON, key: str) -> str:
    v = _req(d, key)
    if not isinstance(v, str):
        raise _Malformed("member %r is not a string" % key)
    return v


def _opt_str(d: JSON, key: str) -> Optional[str]:
    return None if d.get(key) is None else _str(d, key)


def _int(d: JSON, key: str) -> int:
    v = _req(d, key)
    if isinstance(v, bool) or not isinstance(v, int):
        # Tolerate 3.0 from a JSON encoder that writes integers as floats.
        if isinstance(v, float) and v.is_integer():
            return int(v)
        raise _Malformed("member %r is not an integer" % key)
    return v


def _opt_int(d: JSON, key: str) -> Optional[int]:
    return None if d.get(key) is None else _int(d, key)


def _float(d: JSON, key: str) -> float:
    v = _req(d, key)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise _Malformed("member %r is not a number" % key)
    return float(v)


def _bool(d: JSON, key: str) -> bool:
    v = _req(d, key)
    if not isinstance(v, bool):
        raise _Malformed("member %r is not a boolean" % key)
    return v


def _obj(d: JSON, key: str) -> JSON:
    return as_object(_req(d, key), "member %r" % key)


def _opt_obj(d: JSON, key: str) -> Optional[JSON]:
    return None if d.get(key) is None else _obj(d, key)


def _list(d: JSON, key: str) -> List[Any]:
    v = _req(d, key)
    if not isinstance(v, list):
        raise _Malformed("member %r is not an array" % key)
    return v


def _str_list(d: JSON, key: str) -> List[str]:
    out = _list(d, key)
    if not all(isinstance(x, str) for x in out):
        raise _Malformed("member %r is not an array of strings" % key)
    return list(out)


_RFC3339 = re.compile(
    r"(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?([Zz]|[+-]\d{2}:\d{2})",
    re.ASCII,
)


def parse_datetime(value: str) -> _dt.datetime:
    """Parse an RFC 3339 timestamp into an aware ``datetime``.

    ``datetime.fromisoformat`` before Python 3.11 accepts neither ``Z`` nor
    fractions that are not 3 or 6 digits, so the string is normalised first.
    """
    m = _RFC3339.fullmatch(value)
    if m is None:
        raise _Malformed("not an RFC 3339 timestamp")
    day, clock, frac, zone = m.groups()
    frac = ((frac or "") + "000000")[:6]
    zone = "+00:00" if zone in ("Z", "z") else zone
    try:
        return _dt.datetime.fromisoformat("%sT%s.%s%s" % (day, clock, frac, zone))
    except ValueError:
        raise _Malformed("not an RFC 3339 timestamp") from None


def _time(d: JSON, key: str) -> _dt.datetime:
    return parse_datetime(_str(d, key))


def _opt_time(d: JSON, key: str) -> Optional[_dt.datetime]:
    return None if d.get(key) is None else _time(d, key)


def _date(d: JSON, key: str) -> _dt.date:
    try:
        return _dt.date.fromisoformat(_str(d, key))
    except ValueError:
        raise _Malformed("member %r is not a date" % key) from None


def parse_with(parser: Callable[[JSON], T], value: Any, what: str) -> T:
    """Run ``parser`` and turn a shape mismatch into an :class:`APIError`."""
    try:
        return parser(as_object(value, what))
    except _Malformed as e:
        raise APIError(
            "the API returned an unexpected %s: %s" % (what, e), code="invalid_response"
        ) from None


def _meters(d: JSON) -> Dict[str, int]:
    """The optional ``meters`` object of a usage row: meter id to minutes."""
    v = d.get("meters")
    if v is None:
        return {}
    if not isinstance(v, Mapping):
        raise _Malformed("member 'meters' is not an object")
    return {str(k): _int(v, k) for k in v}


def _raw() -> Any:
    return field(default_factory=dict, repr=False, compare=False)


# --- shared references -----------------------------------------------------


@dataclass(frozen=True)
class RoomRef:
    """A room as named inside events and incidents. Absent members are ``""`` / ``None``."""

    name: str = ""
    sid: str = ""
    created_at: Optional[_dt.datetime] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "RoomRef":
        return cls(name=_opt_str(d, "name") or "", sid=_opt_str(d, "sid") or "", created_at=_opt_time(d, "createdAt"))


@dataclass(frozen=True)
class ParticipantRef:
    """A participant as named inside events and incidents."""

    sid: str = ""
    identity: str = ""
    name: Optional[str] = None
    metadata: Optional[str] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "ParticipantRef":
        return cls(
            sid=_opt_str(d, "sid") or "",
            identity=_opt_str(d, "identity") or "",
            name=_opt_str(d, "name"),
            metadata=_opt_str(d, "metadata"),
        )


@dataclass(frozen=True)
class TrackRef:
    """A track as named inside events and incidents. ``kind`` is absent in moderation data."""

    sid: str = ""
    source: Optional[str] = None
    kind: Optional[str] = None

    @classmethod
    def from_dict(cls, d: JSON) -> "TrackRef":
        return cls(sid=_opt_str(d, "sid") or "", source=_opt_str(d, "source"), kind=_opt_str(d, "kind"))


# --- pagination ------------------------------------------------------------


@dataclass(frozen=True)
class Page(Generic[T]):
    """One page of a list. ``next_cursor`` is ``None`` on the last page."""

    data: List[T]
    next_cursor: Optional[str] = None


def parse_page(item: Callable[[JSON], T], what: str) -> Callable[[Any], Page[T]]:
    def parse(value: Any) -> Page[T]:
        def build(d: JSON) -> Page[T]:
            return Page(
                data=[item(as_object(x, what)) for x in _list(d, "data")],
                next_cursor=_opt_str(d, "nextCursor") or None,
            )

        return parse_with(build, value, "list of %s" % what)

    return parse


def parse_list(item: Callable[[JSON], T], what: str) -> Callable[[Any], List[T]]:
    def parse(value: Any) -> List[T]:
        return parse_with(
            lambda d: [item(as_object(x, what)) for x in _list(d, "data")], value, "list of %s" % what
        )

    return parse


def parse_one(item: Callable[[JSON], T], what: str) -> Callable[[Any], T]:
    def parse(value: Any) -> T:
        return parse_with(item, value, what)

    return parse


# --- tokens, regions -------------------------------------------------------


@dataclass(frozen=True)
class TokenResponse:
    """Result of ``POST /v1/tokens``. ``token`` is left out of ``repr``."""

    token: str = field(repr=False)
    expires_at: _dt.datetime
    region: str
    rtc_url: str
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "TokenResponse":
        return cls(
            token=_str(d, "token"),
            expires_at=_time(d, "expiresAt"),
            region=_str(d, "region"),
            rtc_url=_str(d, "rtcUrl"),
            raw=d,
        )


@dataclass(frozen=True)
class TokensRevoked:
    """Result of ``POST /v1/tokens/revoke-all``: a token whose ``iat`` is
    before ``tokens_valid_from`` is refused."""

    tokens_valid_from: _dt.datetime
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "TokensRevoked":
        return cls(tokens_valid_from=_time(d, "tokensValidFrom"), raw=d)


@dataclass(frozen=True)
class RegionModeration:
    """``mode`` is ``local``, ``remote`` (frames analysed in ``processed_in``) or ``none``."""

    mode: str
    processed_in: Optional[str] = None


@dataclass(frozen=True)
class RegionEdge:
    """An edge media node of a region. Users normally connect through an edge.

    ``pop`` is the edge's location (for example ``nrt``): edges with the same
    ``pop`` share the network path. Empty when the server does not say.
    """

    id: str
    name: str
    rtc_url: str
    ping_url: str
    pop: str = ""

    @classmethod
    def from_dict(cls, d: JSON) -> "RegionEdge":
        return cls(
            id=_str(d, "id"),
            name=_opt_str(d, "name") or "",
            rtc_url=_str(d, "rtcUrl"),
            ping_url=_str(d, "pingUrl"),
            pop=_opt_str(d, "pop") or "",
        )


@dataclass(frozen=True)
class RegionCore:
    """A core of a region (``global``: Fremont, Amsterdam), where rooms live.

    Users normally connect through an edge; client SDKs connect to a core
    directly only as a cover when no edge can be used. ``status`` is
    ``available``, ``degraded``, ``unavailable`` or ``planned``.
    """

    id: str
    name: str
    status: str
    rtc_url: str
    ping_url: str

    @classmethod
    def from_dict(cls, d: JSON) -> "RegionCore":
        return cls(
            id=_str(d, "id"),
            name=_opt_str(d, "name") or "",
            status=_opt_str(d, "status") or "available",
            rtc_url=_str(d, "rtcUrl"),
            ping_url=_str(d, "pingUrl"),
        )


@dataclass(frozen=True)
class Region:
    """``status`` is ``available``, ``degraded``, ``unavailable`` or ``planned``.

    ``edges`` are the edge media nodes users normally connect through.
    ``cores`` are the sites where rooms live (``global``: Fremont, Amsterdam),
    a cover for when no edge can be used; empty when the server lists none.
    """

    id: str
    name: str
    status: str
    rtc_url: str
    ping_url: str
    moderation: RegionModeration
    edges: List[RegionEdge] = field(default_factory=list)
    cores: List[RegionCore] = field(default_factory=list)
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "Region":
        mod = _obj(d, "moderation")
        return cls(
            id=_str(d, "id"),
            name=_str(d, "name"),
            status=_str(d, "status"),
            rtc_url=_str(d, "rtcUrl"),
            ping_url=_str(d, "pingUrl"),
            moderation=RegionModeration(mode=_str(mod, "mode"), processed_in=_opt_str(mod, "processedIn")),
            edges=[RegionEdge.from_dict(as_object(e, "edge")) for e in (_list(d, "edges") if d.get("edges") is not None else [])],
            cores=[RegionCore.from_dict(as_object(c, "core")) for c in (_list(d, "cores") if d.get("cores") is not None else [])],
            raw=d,
        )


# --- rooms -----------------------------------------------------------------


@dataclass(frozen=True)
class Room:
    """An active room. ``sid`` changes when a room empties and is joined again."""

    name: str
    region: str
    sid: str
    created_at: _dt.datetime
    participant_count: int
    moderated: bool
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "Room":
        return cls(
            name=_str(d, "name"),
            region=_str(d, "region"),
            sid=_str(d, "sid"),
            created_at=_time(d, "createdAt"),
            participant_count=_int(d, "participantCount"),
            moderated=_bool(d, "moderated"),
            raw=d,
        )


@dataclass(frozen=True)
class TrackLayer:
    """One simulcast layer of a video track.

    ``rid`` is ``q`` (quarter), ``h`` (half) or ``f`` (full resolution).
    ``width`` / ``height`` are pixels when known (the publisher's encoder may
    scale a layer down at any time). ``active``: the publisher is sending
    this layer now.
    """

    rid: str
    active: bool
    width: Optional[int] = None
    height: Optional[int] = None
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "TrackLayer":
        return cls(
            rid=_str(d, "rid"),
            active=_bool(d, "active"),
            width=_opt_int(d, "width"),
            height=_opt_int(d, "height"),
            raw=d,
        )


@dataclass(frozen=True)
class Track:
    """``kind``: ``audio`` / ``video``. ``moderation``: ``off``, ``clear``, ``flagged``, ``unavailable``.

    ``layers`` are the simulcast layers of a video track, lowest resolution
    first; ``None`` for audio, for video sent as a single layer (screen
    share, most WHIP encoders) and when the layers are not known.
    """

    sid: str
    kind: str
    source: str
    muted: bool
    moderation: Optional[str] = None
    layers: Optional[List[TrackLayer]] = None
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "Track":
        return cls(
            sid=_str(d, "sid"),
            kind=_str(d, "kind"),
            source=_str(d, "source"),
            muted=_bool(d, "muted"),
            moderation=_opt_str(d, "moderation"),
            layers=None
            if d.get("layers") is None
            else [TrackLayer.from_dict(as_object(x, "track layer")) for x in _list(d, "layers")],
            raw=d,
        )


@dataclass(frozen=True)
class Participant:
    """``connection`` is ``udp``, ``tcp`` or ``relay`` (via TURN) when known."""

    sid: str
    identity: str
    joined_at: _dt.datetime
    tracks: List[Track]
    name: Optional[str] = None
    metadata: Optional[str] = None
    connection: Optional[str] = None
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "Participant":
        return cls(
            sid=_str(d, "sid"),
            identity=_str(d, "identity"),
            joined_at=_time(d, "joinedAt"),
            tracks=[Track.from_dict(as_object(t, "track")) for t in _list(d, "tracks")],
            name=_opt_str(d, "name"),
            metadata=_opt_str(d, "metadata"),
            connection=_opt_str(d, "connection"),
            raw=d,
        )


# --- usage -----------------------------------------------------------------


@dataclass(frozen=True)
class UsagePeriod:
    """One row of a usage report. ``period`` is a day (``2026-11-15``) or a month."""

    period: str
    participant_minutes: int
    moderation_minutes: int
    #: Minutes by meter id, for the room classes and moderation modes
    #: (``participant_minutes``, ``participant_minutes_1080p``,
    #: ``participant_minutes_2160p``, ``participant_minutes_audio``,
    #: ``moderation_minutes``, ``moderation_fixed_minutes``). Meters without
    #: minutes are absent. They add up to ``participant_minutes`` and
    #: ``moderation_minutes``.
    meters: Dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class UsageTotals:
    participant_minutes: int
    moderation_minutes: int
    #: Minutes by meter id, for the room classes and moderation modes
    #: (``participant_minutes``, ``participant_minutes_1080p``,
    #: ``participant_minutes_2160p``, ``participant_minutes_audio``,
    #: ``moderation_minutes``, ``moderation_fixed_minutes``). Meters without
    #: minutes are absent. They add up to ``participant_minutes`` and
    #: ``moderation_minutes``.
    meters: Dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class FreeTier:
    """Free allowance of the account in its current billing period, all regions
    and all projects of the account.

    The billing period is the account's Stripe subscription period (before a
    subscription exists: monthly steps from the account's creation).
    ``period_start`` (inclusive) and ``period_end`` (exclusive) are aware UTC
    datetimes; the free tier resets at ``period_end``.
    """

    period_start: Optional[_dt.datetime] = None
    period_end: Optional[_dt.datetime] = None
    participant_minutes_included: Optional[int] = None
    participant_minutes_used: Optional[int] = None
    moderation_minutes_included: Optional[int] = None
    moderation_minutes_used: Optional[int] = None
    #: The period's usage at the published prices, US dollars with cents ("12.34").
    used_usd: Optional[str] = None
    #: The free allowance of the period: base_allowance_usd plus alpha_credit_usd ("300.00").
    allowance_usd: Optional[str] = None
    #: On the Free plan and used up (allowance and credits): new joins are refused until
    #: period_end, a new credit or a paid plan.
    allowance_exceeded: bool = False
    #: On a paid plan (Pro, Business or Enterprise): the allowance is not enforced (the
    #: spending limit is, on Pro and Business). The member keeps its earlier name.
    pro: bool = False
    #: The base free allowance of the period ("100.00").
    base_allowance_usd: Optional[str] = None
    #: The beta credit of the period ("200.00" for a period that starts during the beta, "0.00" after).
    alpha_credit_usd: Optional[str] = None
    #: What the account's valid credits (coupons, credits granted by purpleUMe) still hold now.
    credits_available_usd: Optional[str] = None
    #: What credits paid for in this period.
    credits_used_usd: Optional[str] = None
    #: Real-time estimate of the usage this period bills beyond the allowance, the plan credit and
    #: credits (paid plans; "0.00" on the Free plan). Plan fees are not included; the invoice is the authority.
    billable_usd: Optional[str] = None
    #: The spending limit of a Pro or Business account for the period; None when no limit applies.
    spending_limit_usd: Optional[str] = None
    #: The Pro or Business account reached its spending limit: new joins are refused until the
    #: next billing period or until the limit is raised.
    spending_limit_reached: bool = False
    #: ``free``, ``pro``, ``business`` or ``enterprise``; None when the server did not send it.
    plan: Optional[str] = None
    #: The usage the plan covers in this period ("200.00" on Business); None without a plan credit.
    plan_credit_usd: Optional[str] = None
    #: Real-time estimate of what the plan credit paid in this period; None without a plan credit.
    plan_credit_used_usd: Optional[str] = None


@dataclass(frozen=True)
class UsageReport:
    from_date: _dt.date
    to_date: _dt.date
    granularity: str
    data: List[UsagePeriod]
    totals: UsageTotals
    free_tier: Optional[FreeTier] = None
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "UsageReport":
        rows = [as_object(r, "usage row") for r in _list(d, "data")]
        totals = _obj(d, "totals")
        free = _opt_obj(d, "freeTier")
        return cls(
            from_date=_date(d, "from"),
            to_date=_date(d, "to"),
            granularity=_str(d, "granularity"),
            data=[
                UsagePeriod(
                    period=_str(r, "period"),
                    participant_minutes=_int(r, "participantMinutes"),
                    moderation_minutes=_int(r, "moderationMinutes"),
                    meters=_meters(r),
                )
                for r in rows
            ],
            totals=UsageTotals(
                participant_minutes=_int(totals, "participantMinutes"),
                moderation_minutes=_int(totals, "moderationMinutes"),
                meters=_meters(totals),
            ),
            free_tier=None
            if free is None
            else FreeTier(
                period_start=_opt_time(free, "periodStart"),
                period_end=_opt_time(free, "periodEnd"),
                participant_minutes_included=_opt_int(free, "participantMinutesIncluded"),
                participant_minutes_used=_opt_int(free, "participantMinutesUsed"),
                moderation_minutes_included=_opt_int(free, "moderationMinutesIncluded"),
                moderation_minutes_used=_opt_int(free, "moderationMinutesUsed"),
                used_usd=_opt_str(free, "usedUsd"),
                allowance_usd=_opt_str(free, "allowanceUsd"),
                allowance_exceeded=free.get("allowanceExceeded") is True,
                pro=free.get("pro") is True,
                base_allowance_usd=_opt_str(free, "baseAllowanceUsd"),
                alpha_credit_usd=_opt_str(free, "alphaCreditUsd"),
                credits_available_usd=_opt_str(free, "creditsAvailableUsd"),
                credits_used_usd=_opt_str(free, "creditsUsedUsd"),
                billable_usd=_opt_str(free, "billableUsd"),
                spending_limit_usd=_opt_str(free, "spendingLimitUsd"),
                spending_limit_reached=free.get("spendingLimitReached") is True,
                plan=_opt_str(free, "plan"),
                plan_credit_usd=_opt_str(free, "planCreditUsd"),
                plan_credit_used_usd=_opt_str(free, "planCreditUsedUsd"),
            ),
            raw=d,
        )


# --- webhooks --------------------------------------------------------------


@dataclass(frozen=True)
class WebhookEndpoint:
    """``events`` empty means every event type. ``disabled_reason``: ``manual`` / ``repeated_failures``."""

    id: str
    url: str
    events: List[str]
    enabled: bool
    created_at: _dt.datetime
    description: Optional[str] = None
    disabled_reason: Optional[str] = None
    last_success_at: Optional[_dt.datetime] = None
    last_failure_at: Optional[_dt.datetime] = None
    raw: JSON = _raw()

    @staticmethod
    def _fields(d: JSON) -> Dict[str, Any]:
        return dict(
            id=_str(d, "id"),
            url=_str(d, "url"),
            events=_str_list(d, "events"),
            enabled=_bool(d, "enabled"),
            created_at=_time(d, "createdAt"),
            description=_opt_str(d, "description"),
            disabled_reason=_opt_str(d, "disabledReason"),
            last_success_at=_opt_time(d, "lastSuccessAt"),
            last_failure_at=_opt_time(d, "lastFailureAt"),
        )

    @classmethod
    def from_dict(cls, d: JSON) -> "WebhookEndpoint":
        # raw would carry a secret if the server ever sent one here; drop it.
        return cls(raw={k: v for k, v in d.items() if k != "secret"}, **cls._fields(d))


@dataclass(frozen=True)
class WebhookEndpointWithSecret(WebhookEndpoint):
    """An endpoint with its signing secret (``whsec_...``), returned by create and rotate only.

    ``secret`` is shown once; it is left out of ``repr`` and of ``raw``.
    """

    secret: str = field(default="", repr=False)

    @classmethod
    def from_dict(cls, d: JSON) -> "WebhookEndpointWithSecret":
        return cls(
            raw={k: v for k, v in d.items() if k != "secret"},
            secret=_str(d, "secret"),
            **cls._fields(d),
        )


@dataclass(frozen=True)
class WebhookDelivery:
    """``status``: ``pending``, ``succeeded``, ``failed`` or ``retrying``."""

    id: str
    event_id: str
    event_type: str
    status: str
    attempts: int
    created_at: _dt.datetime
    response_status: Optional[int] = None
    duration_ms: Optional[int] = None
    error: Optional[str] = None
    next_attempt_at: Optional[_dt.datetime] = None
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "WebhookDelivery":
        return cls(
            id=_str(d, "id"),
            event_id=_str(d, "eventId"),
            event_type=_str(d, "eventType"),
            status=_str(d, "status"),
            attempts=_int(d, "attempts"),
            created_at=_time(d, "createdAt"),
            response_status=_opt_int(d, "responseStatus"),
            duration_ms=_opt_int(d, "durationMs"),
            error=_opt_str(d, "error"),
            next_attempt_at=_opt_time(d, "nextAttemptAt"),
            raw=d,
        )


# --- moderation ------------------------------------------------------------


def _str_map(d: JSON, key: str) -> Dict[str, str]:
    m = _opt_obj(d, key) or {}
    if not all(isinstance(v, str) for v in m.values()):
        raise _Malformed("member %r is not a map of strings" % key)
    return dict(m)


def _float_map(d: JSON, key: str) -> Dict[str, float]:
    m = _opt_obj(d, key) or {}
    return {k: _float(m, k) for k in m}


@dataclass(frozen=True)
class ModerationSettings:
    """Project moderation settings.

    ``actions`` maps a category (``sexual``, ``violence``, ``dangerous``) to
    ``notify``, ``blur``, ``block`` or ``disconnect``; ``thresholds`` maps a
    category to a score in 0.5..0.99. ``fail_mode`` is ``open`` or ``closed``.
    ``mode`` is the moderation mode of the project's rooms: ``auto`` (one
    frame every 1-5 seconds) or ``fixed`` (one frame every second).
    """

    enabled: bool
    actions: Dict[str, str]
    fail_mode: str
    allow_token_override: bool
    allow_remote_processing: bool
    thresholds: Dict[str, float] = field(default_factory=dict)
    #: Frames the first stage finds suspicious may go to the external moderation service of the second
    #: stage (default True; an older server does not send it).
    allow_external_processing: bool = True
    #: Embeddings (feature vectors, never images) derived from the project's video may train the
    #: first-stage classifier (default False; an older server does not send it).
    allow_distillation: bool = False
    sources: Optional[List[str]] = None
    #: ``auto`` or ``fixed`` (an older server does not send it: ``auto``).
    mode: str = "auto"
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "ModerationSettings":
        mode = d.get("mode")
        return cls(
            enabled=_bool(d, "enabled"),
            actions=_str_map(d, "actions"),
            fail_mode=_str(d, "failMode"),
            allow_token_override=_bool(d, "allowTokenOverride"),
            allow_remote_processing=_bool(d, "allowRemoteProcessing"),
            allow_external_processing=d.get("allowExternalProcessing") is not False,
            allow_distillation=d.get("allowDistillation") is True,
            thresholds=_float_map(d, "thresholds"),
            sources=None if d.get("sources") is None else _str_list(d, "sources"),
            mode=mode if isinstance(mode, str) else "auto",
            raw=d,
        )


@dataclass(frozen=True)
class ModerationIncident:
    """Metadata of one flagged track. purpleUMe stores no video frames."""

    id: str
    created_at: _dt.datetime
    region: str
    room: RoomRef
    participant: ParticipantRef
    track: TrackRef
    category: str
    score: float
    action: str
    processed_in: Optional[str] = None
    raw: JSON = _raw()

    @classmethod
    def from_dict(cls, d: JSON) -> "ModerationIncident":
        return cls(
            id=_str(d, "id"),
            created_at=_time(d, "createdAt"),
            region=_str(d, "region"),
            room=RoomRef.from_dict(_obj(d, "room")),
            participant=ParticipantRef.from_dict(_obj(d, "participant")),
            track=TrackRef.from_dict(_obj(d, "track")),
            category=_str(d, "category"),
            score=_float(d, "score"),
            action=_str(d, "action"),
            processed_in=_opt_str(d, "processedIn"),
            raw=d,
        )
