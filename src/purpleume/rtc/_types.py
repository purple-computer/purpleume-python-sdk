"""Participants, publications, events and options."""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Tuple, Union

from ..models import _Malformed, parse_datetime
from ._errors import RTCError

if TYPE_CHECKING:
    from ._audio import RemoteAudioTrack
    from ._room import Room
    from ._video import RemoteVideoTrack

    RemoteTrack = Union[RemoteAudioTrack, RemoteVideoTrack]

Kind = Literal["audio", "video"]
Source = Literal["camera", "microphone", "screen"]
Quality = Literal["auto", "low", "medium", "high"]
SubscribeMode = Literal["all", "audio", "none"]
State = Literal["connected", "reconnecting", "disconnected"]
MessagesState = Literal["off", "connecting", "open", "unavailable"]

QUALITIES: Tuple[str, ...] = ("auto", "low", "medium", "high")


@dataclass(frozen=True)
class ReconnectPolicy:
    """How a lost connection is tried again. Delays are in seconds and grow
    from ``initial_delay`` to ``max_delay``, with jitter."""

    max_attempts: int = 10
    initial_delay: float = 0.3
    max_delay: float = 5.0


@dataclass(frozen=True)
class Layer:
    """One simulcast layer of a video track."""

    rid: str
    width: int
    height: int


@dataclass(frozen=True)
class Limits:
    """What the server allows this participant. Bitrates are in bits per second."""

    max_publish_tracks: int = 0
    max_subscribe_tracks: int = 0
    max_participants: int = 0
    max_camera_bitrate: int = 0
    max_screen_bitrate: int = 0
    max_resolution: str = ""  # "audio", "720p", "1080p" or "2160p"
    max_message_bytes: int = 0  # the largest signaling message the server takes


@dataclass(frozen=True)
class Permissions:
    """What the connection token allows."""

    can_publish: bool = False
    can_subscribe: bool = False
    can_send_message: bool = False
    sources: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ModerationPause:
    """Why the account's moderation is paused.

    ``reason``: ``quota`` (a Free account has used the billing period's free
    moderation) or ``review`` (its sign-up is being reviewed); newer servers
    may send reasons this SDK does not know yet. ``resumes_at`` is when
    moderation is expected to resume (an aware UTC datetime, usually with
    ``quota``), ``None`` when not known.
    """

    reason: str = ""
    resumes_at: Optional[_dt.datetime] = None


@dataclass(frozen=True)
class Moderation:
    """The moderation state of one publication.

    ``state``: ``off``, ``clear``, ``flagged``, ``unavailable`` (not analysed
    now) or ``paused`` (the account's moderation is paused: the video flows
    unanalysed and is not concealed). ``action`` is what the project does
    while it is flagged: ``notify``, ``blur``, ``block`` or ``disconnect``.
    ``reason`` and ``fail_mode`` are set while this track, and not the
    service as a whole, is not analysed. ``pause`` is set exactly while the
    state is ``paused``.
    """

    state: str = "off"
    action: str = ""
    reason: str = ""
    fail_mode: str = ""
    pause: Optional[ModerationPause] = None


@dataclass(frozen=True)
class ModerationStatus:
    """The state of the moderation service for this room. ``fail_mode`` is
    ``open`` (unanalysed video keeps flowing) or ``closed`` (it is withheld)."""

    available: bool = True
    fail_mode: str = "open"
    processed_in: str = ""


@dataclass(frozen=True)
class ConnectionStats:
    """The media connection at this moment."""

    relayed: bool  # through a TURN server
    round_trip_time: Optional[float]  # seconds
    bytes_sent: int
    bytes_received: int


@dataclass(frozen=True)
class MessageSender:
    sid: str
    identity: str


@dataclass(frozen=True)
class Message:
    """A message from somebody in the room. ``sender`` is filled in by the
    server; it is None for a message from your own backend (the REST API)."""

    payload: str
    topic: str
    sender: Optional[MessageSender]
    sent_at: _dt.datetime


@dataclass(frozen=True)
class SentMessage:
    """The server's confirmation. ``recipients`` is how many participants the
    message is on its way to."""

    recipients: int


class Participant:
    """Somebody in the room. The program itself is one too
    (``Room.local_participant``)."""

    def __init__(self, sid: str, identity: str, is_local: bool) -> None:
        self._sid, self._identity, self._is_local = sid, identity, is_local
        self._name = self._metadata = ""
        self._pubs: List[Publication] = []

    @property
    def sid(self) -> str:
        """The id of this session. It changes when the participant joins again."""
        return self._sid

    @property
    def identity(self) -> str:
        """The identity from the connection token, unique in the room."""
        return self._identity

    @property
    def name(self) -> str:
        """The display name from the token, or an empty string."""
        return self._name

    @property
    def metadata(self) -> str:
        """The opaque string from the token, or an empty string."""
        return self._metadata

    @property
    def is_local(self) -> bool:
        """Whether this is the program itself."""
        return self._is_local

    @property
    def publications(self) -> List[Publication]:
        """The tracks the participant publishes now."""
        return list(self._pubs)

    def _find(self, sid: object) -> Optional[Publication]:
        return next((p for p in self._pubs if p._sid == sid), None)

    def __repr__(self) -> str:
        return "Participant(identity=%r, sid=%r)" % (self._identity, self._sid)


class Publication:
    """A track that a participant publishes."""

    def __init__(self, room: Room, owner: Participant, sid: str, kind: str, source: str) -> None:
        self._room, self._owner = room, owner
        self._sid, self._kind, self._source = sid, kind, source
        self._muted = self._paused = self._gone = False
        # own tracks only: who holds the mute
        self._muted_by_server = self._muted_by_publisher = False
        self._layers: Tuple[Layer, ...] = ()
        self._quality = "auto"
        self._mod = Moderation()

    @property
    def sid(self) -> str:
        """The id of the track."""
        return self._sid

    @property
    def kind(self) -> str:
        """``audio`` or ``video``."""
        return self._kind

    @property
    def source(self) -> str:
        """``camera``, ``microphone`` or ``screen`` (the picture and its sound)."""
        return self._source

    @property
    def participant(self) -> Participant:
        """Who publishes it."""
        return self._owner

    @property
    def muted(self) -> bool:
        """Whether it is muted, by its publisher or by the server."""
        return self._muted

    @property
    def muted_by_server(self) -> bool:
        """Whether the server has muted this own track (the REST API, for
        example a host muting a participant). Only the server can lift it:
        ``Room.set_muted(audio, False)`` raises ``forbidden`` meanwhile.
        ``muted`` is true as well. Always false for the tracks of others."""
        return self._muted_by_server

    @property
    def muted_by_publisher(self) -> bool:
        """Whether the program has muted this own track itself
        (``Room.set_muted``). It is kept apart from ``muted_by_server``: an own
        track the server has muted can be muted too, and then stays muted when
        the server lifts its mute. ``muted`` is ``muted_by_publisher or
        muted_by_server``. Always false for the tracks of others."""
        return self._muted_by_publisher

    @property
    def paused(self) -> bool:
        """Whether the server holds back this subscribed video because the
        connection of this program cannot carry it."""
        return self._paused

    @property
    def layers(self) -> Tuple[Layer, ...]:
        """The simulcast layers of a video track, lowest first; empty for a
        track with a single encoding."""
        return self._layers

    @property
    def moderation(self) -> Moderation:
        return self._mod

    @property
    def moderation_pause(self) -> Optional[ModerationPause]:
        """Why the account's moderation is paused; ``None`` unless
        ``moderation.state`` is ``paused``. A paused track is not analysed and
        not concealed: its video flows."""
        return self._mod.pause

    @property
    def concealed(self) -> bool:
        """Whether the picture must not be shown as it is now: it was flagged
        with an action other than ``notify``, or it is not analysed while the
        project wants unanalysed video held back.

        With ``blur`` the media keeps arriving, and whoever shows, records or
        forwards it has to hide it. A program that does so checks this for
        every frame.
        """
        if self._kind != "video":
            return False
        if self._mod.state == "flagged":
            return self._mod.action != "notify"
        if self._mod.state == "unavailable":
            return (self._mod.fail_mode or self._room._mod_status.fail_mode) == "closed"
        return False

    def set_quality(self, quality: Quality) -> None:
        """Sets the highest quality wanted of a video that is published in
        several layers. A lower one saves bandwidth and decoding."""
        if quality not in QUALITIES:
            raise RTCError("invalid_request", "unknown quality %r" % (quality,))
        self._room._set_quality(self, quality)

    def __repr__(self) -> str:
        return "Publication(sid=%r, kind=%r, source=%r)" % (self._sid, self._kind, self._source)


# --- events -------------------------------------------------------------------


class Event:
    """Something that happened in the room. More kinds may be added: ignore the
    ones you do not know."""


@dataclass(frozen=True)
class ParticipantJoined(Event):
    """Somebody entered, or was in the room first."""

    participant: Participant


@dataclass(frozen=True)
class ParticipantLeft(Event):
    """``reason`` is the server's word (left, kicked, timeout, ...), empty when
    the participant left while this room was reconnecting."""

    participant: Participant
    reason: str


@dataclass(frozen=True)
class TrackPublished(Event):
    """A new track of another participant."""

    participant: Participant
    publication: Publication


@dataclass(frozen=True)
class TrackUnpublished(Event):
    """A track of another participant has ended."""

    participant: Participant
    publication: Publication


@dataclass(frozen=True)
class TrackSubscribed(Event):
    """Media of a track will arrive on ``track``, a ``RemoteAudioTrack`` or a
    ``RemoteVideoTrack``. After a new session (``Reconnected.resumed`` is
    False) the old track ends and this event comes again with a new one."""

    participant: Participant
    publication: Publication
    track: RemoteTrack


@dataclass(frozen=True)
class SubscriptionFailed(Event):
    """The server refused a subscription, for example because
    ``Limits.max_subscribe_tracks`` was reached."""

    participant: Participant
    publication: Publication
    error: RTCError


@dataclass(frozen=True)
class TrackMuted(Event):
    """A mute or unmute, of others by anyone or of an own track by the server.
    For an own track it also comes when who holds the mute changes
    (``Publication.muted_by_server``, ``muted_by_publisher``) while ``muted``
    stays the same."""

    participant: Participant
    publication: Publication
    muted: bool


@dataclass(frozen=True)
class TrackPaused(Event):
    """The server stopped or resumed a subscribed video because the connection
    of this program cannot carry it."""

    participant: Participant
    publication: Publication
    paused: bool


@dataclass(frozen=True)
class ModerationChanged(Event):
    """A video track was flagged or cleared, or the account's moderation was
    paused or resumed for it (``state``: ``flagged``, ``clear``, ``paused``,
    ``resumed``). See ``Publication.concealed`` for what a program that shows
    or records video has to do.

    With ``paused`` the video is not analysed (with fail mode ``open`` it keeps
    flowing, with ``closed`` the server holds it back) and is not concealed; what to do with it (hold it back from public view, show a
    notice, or let it play) is the program's choice. ``reason`` (``quota``,
    ``review``, ...) and ``resumes_at`` (``None`` when not known) are set
    with ``paused`` only; ``category``, ``action`` and ``incident_id`` are
    empty with ``paused`` and ``resumed``. After ``resumed`` the track is
    ``clear`` again.
    """

    participant: Participant
    publication: Publication
    state: str
    category: str  # sexual, violence, dangerous
    action: str
    incident_id: str
    reason: Optional[str] = None
    resumes_at: Optional[_dt.datetime] = None


@dataclass(frozen=True)
class TrackModerationChanged(Event):
    """One video track is not analysed any more, or is again, or a change of
    the project's moderation settings made it moderated or no longer moderated
    (state ``off``)."""

    participant: Participant
    publication: Publication
    moderation: Moderation


@dataclass(frozen=True)
class ModerationStatusChanged(Event):
    """The moderation service changed."""

    status: ModerationStatus


@dataclass(frozen=True)
class Reconnecting(Event):
    """The connection was lost; attempt ``attempt`` starts after ``delay`` seconds."""

    attempt: int
    delay: float


@dataclass(frozen=True)
class Reconnected(Event):
    """The room is connected again. Own tracks keep working either way. Without
    ``resumed`` the server started a new session: subscribed tracks have ended
    and are subscribed again."""

    resumed: bool


@dataclass(frozen=True)
class MessagesStateChanged(Event):
    """The state of the connection for messages. Messages sent by others while
    it was not ``open`` are missed."""

    state: str


@dataclass(frozen=True)
class LimitExceeded(Event):
    """A limit of the plan or the room stopped something; the room stays
    connected. ``limit`` is the server's name for it: ``publish_tracks`` or
    ``subscribe_tracks`` when a publication or a subscription was refused,
    ``video_resolution`` or ``video_bitrate`` when the server does not forward
    all of a published video because the room's class does not allow it,
    ``unknown`` when the server names none. Treat other values as opaque."""

    limit: str
    message: str


@dataclass(frozen=True)
class RateLimited(Event):
    """The server dropped a request because this program sent too many; the
    room stays connected. ``retry_after`` is how many seconds the server asks
    to wait, or None."""

    retry_after: Optional[float]


@dataclass(frozen=True)
class Disconnected(Event):
    """The last event. ``error`` is None when the room ended on request. When
    the server removed this participant, ``error.reason`` is the server's word
    for why: ``kicked``, ``banned`` or ``moderation`` (reason ``kicked``),
    ``room_closed``, ``replaced``, ``account_suspended`` or
    ``free_allowance_exhausted``.

    ``reason``: ``client_initiated`` (``close()``), ``kicked``, ``room_closed``,
    ``replaced`` (the same identity joined somewhere else), ``unauthorized``,
    ``forbidden``, ``protocol_error``, ``reconnect_failed``, ``unknown``; with
    ``reconnect=None`` also ``rate_limited``, ``region_at_capacity``,
    ``server_restart`` and ``idle_timeout``.
    """

    reason: str
    error: Optional[RTCError]


# --- reading the wire ---------------------------------------------------------

JSON = Dict[str, Any]


def obj(d: JSON, key: str) -> JSON:
    """Members of a type this version does not expect count as absent."""
    v = d.get(key)
    return v if isinstance(v, dict) else {}


def objs(d: JSON, key: str) -> List[JSON]:
    v = d.get(key)
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def text(d: JSON, key: str) -> str:
    v = d.get(key)
    return v if isinstance(v, str) else ""


def number(d: JSON, key: str) -> float:
    v = d.get(key)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def parse_action(d: JSON, key: str) -> str:
    v = text(d, key)
    return v if v in ("blur", "block", "disconnect") else "notify"


def parse_fail_mode(d: JSON, key: str) -> str:
    return "closed" if text(d, key) == "closed" else "open"


def parse_time(d: JSON, key: str) -> Optional[_dt.datetime]:
    """An RFC 3339 member; ``None`` when absent or not a timestamp."""
    v = text(d, key)
    if not v:
        return None
    try:
        return parse_datetime(v)
    except (ValueError, _Malformed):
        return None


def parse_pause(d: JSON) -> ModerationPause:
    return ModerationPause(text(d, "reason"), parse_time(d, "resumesAt"))


def parse_moderation(track: JSON) -> Moderation:
    state = text(track, "moderation")
    if state == "flagged":
        return Moderation(state, parse_action(track, "moderationAction"))
    if state == "paused":
        return Moderation(state, pause=parse_pause(obj(track, "moderationPause")))
    return Moderation(state if state in ("clear", "unavailable") else "off")


def parse_status(d: JSON) -> ModerationStatus:
    return ModerationStatus(d.get("available") is not False, parse_fail_mode(d, "failMode"), text(d, "processedIn"))


def parse_layers(track: JSON) -> Tuple[Layer, ...]:
    return tuple(
        Layer(text(x, "rid"), int(number(x, "width")), int(number(x, "height"))) for x in objs(track, "layers")
    )


def parse_limits(d: JSON) -> Limits:
    return Limits(
        int(number(d, "maxPublishTracks")),
        int(number(d, "maxSubscribeTracks")),
        int(number(d, "maxParticipants")),
        int(number(d, "maxCameraBitrate")),
        int(number(d, "maxScreenBitrate")),
        text(d, "maxResolution"),
        int(number(d, "maxMessageBytes")),
    )
