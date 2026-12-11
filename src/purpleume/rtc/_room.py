"""Room: the session with the server, over as many connections as it takes."""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

from . import _turn
from ._audio import AudioSource, RemoteAudioTrack
from ._endpoint import API_URL, Endpoint, choose_endpoints, read_claims
from ._errors import RTCError, describe, wire_error
from ._messages import Messages
from ._peer import LocalTrack, Offer, Peer, Subscription, refused
from ._signal import CloseInfo, Connection, JoinError, dial_and_join
from ._types import (
    JSON,
    ConnectionStats,
    Disconnected,
    Event,
    LimitExceeded,
    Limits,
    Message,
    Moderation,
    ModerationChanged,
    ModerationStatus,
    ModerationStatusChanged,
    Participant,
    ParticipantJoined,
    ParticipantLeft,
    Permissions,
    Publication,
    RateLimited,
    Reconnected,
    Reconnecting,
    ReconnectPolicy,
    SentMessage,
    Source,
    SubscribeMode,
    SubscriptionFailed,
    TrackModerationChanged,
    TrackMuted,
    TrackPaused,
    TrackPublished,
    TrackSubscribed,
    TrackUnpublished,
    number,
    obj,
    objs,
    parse_action,
    parse_fail_mode,
    parse_layers,
    parse_limits,
    parse_moderation,
    parse_pause,
    parse_status,
    text,
)
from ._video import RemoteVideoTrack

log = logging.getLogger("purpleume.rtc")

OFFER_TIMEOUT = 10.0
SETTLE = 0.02  # several tracks often come together
HANDLER_TIMEOUT = 5.0
# When the server ends the media it also says why (kicked, for example), but the
# two take different ways. Who was sent away must not join again.
HANG_UP_WAIT = 1.0
MAX_PENDING_MUTES = 32
MESSAGE_INBOX = 1024

EventHandler = Callable[["Room", Event], Union[None, Awaitable[None]]]
MessageHandler = Callable[["Room", Message], Union[None, Awaitable[None]]]
GetToken = Callable[[], Awaitable[str]]


@dataclass
class _Ending:
    """Why a connection ended and what comes next.

    ``kind``: ``final`` (the session is over), ``resume`` (connect again and
    resume it), ``fresh`` (join as a new session), ``token`` (it was rejected:
    get a new one and try once), ``rate_limit`` (wait as long as the server
    says), ``capacity`` (no room now: be patient).
    """

    kind: str
    reason: str  # of the Disconnected event, when nothing may be tried again
    error: Optional[RTCError] = None
    now: bool = False  # the first attempt needs no delay


_FINAL = {
    1000: "unknown",
    4000: "kicked",
    4001: "room_closed",
    4003: "replaced",
    4400: "protocol_error",
    4403: "forbidden",
}
_AGAIN = {
    4002: ("fresh", "server_restart"),
    4401: ("token", "unauthorized"),
    4408: ("resume", "idle_timeout"),
    4429: ("rate_limit", "rate_limited"),
    4503: ("capacity", "region_at_capacity"),
}


def _kicked_code(reason: object) -> int:
    """The close code that follows a ``kicked`` notice with ``reason``. An
    unknown reason counts as ``kicked`` (4000)."""
    if reason == "room_closed":
        return 4001
    if reason == "replaced":
        return 4003
    if reason in ("account_suspended", "free_allowance_exhausted", "spending_limit"):
        return 4403
    return 4000


def classify(info: CloseInfo, error: Optional[RTCError] = None) -> _Ending:
    """What a close code asks for (docs/protocol.md, section 6)."""
    # After a kicked notice the server is done with this session, whatever
    # code the close then carries (a dropped socket gives 1006): the notice's
    # reason says which code it meant.
    if info.kicked is not None and _classify_code(info.code, None).kind != "final":
        info = CloseInfo(_kicked_code(info.kicked.get("reason")), fatal=info.fatal, kicked=info.kicked)
    return _classify_code(info.code, error or info.error("the connection was lost"))


def _classify_code(code: int, error: Optional[RTCError]) -> _Ending:
    if code in _FINAL:
        return _Ending("final", _FINAL[code], error)
    if code in _AGAIN:
        kind, reason = _AGAIN[code]
        return _Ending(kind, reason, error)
    if 4000 <= code <= 4999:
        return _Ending("final", "unknown", error)
    return _Ending("resume", "reconnect_failed", error)


def backoff(attempt: int, initial: float, limit: float) -> float:
    """Full jitter over an exponentially growing span."""
    return random.uniform(0, min(limit, initial * 2.0 ** min(attempt - 1, 20)))


def _delay(e: _Ending, attempt: int, p: ReconnectPolicy) -> float:
    if attempt == 1 and e.now:
        return 0.0
    if e.kind == "fresh":
        return random.uniform(0, 0.25)
    if e.kind == "capacity":
        return backoff(attempt, max(p.initial_delay, 2.0), max(p.max_delay, 30.0))
    if e.kind == "rate_limit":
        after = (e.error.retry_after if e.error else None) or 1.0
        return max(after, 1.0) + backoff(attempt, p.initial_delay, p.max_delay)
    return backoff(attempt, p.initial_delay, p.max_delay)


class _Dispatcher:
    """Calls a handler of the program for one thing at a time, in order."""

    def __init__(self, room: Room, handler: Any, limit: int = 0) -> None:
        self._room, self._handler = room, handler
        self._queue: asyncio.Queue[Any] = asyncio.Queue(limit)
        self.task = asyncio.get_running_loop().create_task(self._run()) if handler is not None else None

    def put(self, x: Any) -> None:
        if self.task is not None:
            self._queue.put_nowait(x)

    async def put_wait(self, x: Any) -> None:
        if self.task is not None:
            await self._queue.put(x)

    def end(self, drop: bool) -> None:
        """Ends after the last thing, or with ``drop`` after the current one."""
        while drop and not self._queue.empty():
            self._queue.get_nowait()
        self.put(None)

    async def _run(self) -> None:
        while True:
            x = await self._queue.get()
            if x is None:
                return
            try:
                r = self._handler(self._room, x)
                if inspect.isawaitable(r):
                    await r
            except Exception:
                log.exception("an event handler failed")


_TrackKey = Tuple[str, str, str]  # what a track is, whatever its id: identity, source, kind


class Room:
    """A joined room. Get one from :func:`connect`, end it with :meth:`close`
    or ``async with``.

    Everything happens on the event loop that ``connect`` was called on. Use
    the room and everything that belongs to it from there only.
    """

    def __init__(
        self,
        token: str,
        subscribe: str,
        get_token: Optional[GetToken],
        reconnect: Optional[ReconnectPolicy],
        url: Optional[str],
        edges: bool,
        api_url: str,
        relay_only: bool,
    ) -> None:
        """Not public: use :func:`connect`."""
        self._token, self._claims = token, read_claims(token)
        self._subscribe_mode, self._get_token, self._policy = subscribe, get_token, reconnect
        self._url, self._edges, self._api_url, self._relay_only = url, edges, api_url, relay_only
        self._endpoints: List[Endpoint] = []
        self._current = 0
        self._resume_token = ""
        self._resume_window = self._ping_interval = 0.0
        self._bad_turn: Set[str] = set()
        self._media_failures = 0  # in a row, without ever being connected

        self._state = "connected"
        self._conn: Optional[Connection] = None
        self._peer: Optional[Peer] = None
        self._name = self._sid = ""
        self._local = Participant("", "", True)
        self._perms, self._limits = Permissions(), Limits()
        self._parts: List[Participant] = []  # in the order they were seen
        self._locals: List[LocalTrack] = []
        self._subs: List[Subscription] = []  # in order of priority
        self._mod_status = ModerationStatus()
        self._pending_mutes: Dict[int, Tuple[LocalTrack, bool]] = {}
        self._error: Optional[RTCError] = None

        self._closing = asyncio.Event()
        self._ended = asyncio.Event()
        self._ending: asyncio.Future[_Ending]
        self._drain_timer: Optional[asyncio.TimerHandle] = None
        self._background: Set[asyncio.Future[Any]] = set()
        self._main: Optional[asyncio.Task[None]] = None
        self._events: _Dispatcher
        self._inbox: _Dispatcher
        self._msgs: Optional[Messages] = None

    # --- what is there ---

    @property
    def name(self) -> str:
        """The name of the room."""
        return self._name

    @property
    def sid(self) -> str:
        """The id of this session of the room."""
        return self._sid

    @property
    def state(self) -> str:
        """``connected``, ``reconnecting`` or ``disconnected``."""
        return self._state

    @property
    def error(self) -> Optional[RTCError]:
        """Why the room ended: None while it has not, and when it ended by ``close``."""
        return self._error

    @property
    def local_participant(self) -> Participant:
        """This program as a participant."""
        return self._local

    @property
    def participants(self) -> List[Participant]:
        """The others in the room."""
        return list(self._parts)

    def participant(self, identity: str) -> Optional[Participant]:
        """The other participant with an identity, or None."""
        return next((p for p in self._parts if p._identity == identity), None)

    @property
    def permissions(self) -> Permissions:
        """What the token allows."""
        return self._perms

    @property
    def limits(self) -> Limits:
        """What the server allows this participant."""
        return self._limits

    @property
    def moderation_status(self) -> ModerationStatus:
        """The state of the moderation service for this room."""
        return self._mod_status

    @property
    def messages_state(self) -> str:
        """``off`` (not asked for, or the room has ended), ``connecting``,
        ``open`` (sending works) or ``unavailable`` (the server does not offer
        messages for this session)."""
        return self._msgs.state if self._msgs is not None else "off"

    async def stats(self) -> Optional[ConnectionStats]:
        """The media connection at this moment, None without one."""
        return await self._peer.stats() if self._peer is not None else None

    # --- what the program wants ---

    async def publish(self, audio: AudioSource, source: Source = "microphone") -> Publication:
        """Makes ``audio`` a track of this participant and returns when the
        server has accepted it. While the room is reconnecting it waits for
        that too. If it is cancelled, the track is not published."""
        if self._state == "disconnected":
            raise RTCError("not_connected", "the room has ended")
        if source not in ("microphone", "screen"):
            raise RTCError("invalid_request", "an audio track is a microphone or the sound of a screen")
        if not self._perms.can_publish or source not in self._perms.sources:
            raise RTCError("forbidden", "the token does not allow publishing the %s" % source)
        if audio._in_use:
            raise RTCError("invalid_request", "the audio source is already published")
        if any(t.source == source for t in self._locals):
            raise RTCError("invalid_request", "a %s audio track is already published" % source)
        t = LocalTrack(audio, source)
        audio._in_use, audio._muted = True, False
        self._locals.append(t)
        self._changed()
        try:
            await asyncio.shield(t.settled)
        except asyncio.CancelledError:
            if t in self._locals:
                self._drop_local(t, RTCError("not_connected", "the track was unpublished"))
                self._changed()
            raise
        if t.pub is None:  # unpublished right behind the answer
            raise RTCError("not_connected", "the track was unpublished")
        return t.pub

    def unpublish(self, audio: AudioSource) -> None:
        """Ends the publication of ``audio``. It can be published again."""
        self._drop_local(self._own(audio), RTCError("not_connected", "the track was unpublished"))
        self._changed()

    def set_muted(self, audio: AudioSource, muted: bool) -> None:
        """Mutes or unmutes an own track. What is played while it is muted is
        not heard. A track that the server has muted can only be unmuted there:
        unmuting it raises ``forbidden`` and changes nothing. Muting works while
        the server mutes the track too, and the track then stays muted when the
        server lifts its mute (``Publication.muted_by_publisher``)."""
        t = self._own(audio)
        if t.server_muted and not muted:
            raise RTCError("forbidden", "the track was muted by the server")
        if t.muted == muted:
            return
        t.muted = muted
        self._apply_mute(t)
        if t.pub is not None and self._conn is not None:  # without a connection it is said again later
            n = self._conn.send({"type": "mute", "trackSid": t.pub._sid, "muted": muted})
            if len(self._pending_mutes) >= MAX_PENDING_MUTES:
                self._pending_mutes.clear()  # there is no reply on success
            self._pending_mutes[n] = (t, not muted)

    async def subscribe(self, publication: Publication) -> Union[RemoteAudioTrack, RemoteVideoTrack]:
        """Asks for the media of a publication and returns its track when the
        server has bound it. If it is subscribed already, that is its track."""
        pub = publication
        if pub._room is not self or pub._owner._is_local:
            raise RTCError("invalid_request", "not a track of another participant of this room")
        if self._state == "disconnected" or pub._gone:
            raise RTCError("not_connected", "the track is gone")
        if not self._perms.can_subscribe:
            raise RTCError("forbidden", "the token does not allow subscribing")
        sub = self._subscription(pub) or self._start_sub(pub)
        await asyncio.shield(sub.settled)
        return sub.track

    def unsubscribe(self, publication: Publication) -> None:
        """Stops receiving a publication. Its track ends."""
        if self._end_sub(publication, RTCError("not_connected", "the track was unsubscribed")):
            self._changed()

    async def send_message(
        self, payload: str, *, topic: Optional[str] = None, to: Optional[Sequence[str]] = None
    ) -> SentMessage:
        """Sends text of at most 4096 bytes to the others in the room, or to
        the identities ``to`` (at most 16). It needs ``connect(messages=True)``
        and returns when the server has accepted the message, which says
        nothing about who has read it. Messages are not stored: whoever is not
        connected does not get them. After an error with the code ``timeout``
        or ``connection_failed`` the message may have been delivered.

        Without an open connection for messages it raises ``not_connected``,
        with one exception: while the connection is being opened for the first
        time after joining, it waits for it, at most 10 seconds."""
        if self._msgs is None:
            raise RTCError("not_connected", "messages are off; connect with messages=True")
        return await self._msgs.send(payload, topic, to)

    async def close(self) -> None:
        """Leaves the room and waits until everything it has opened is closed.
        Everything published ends. It may be called more than once. Handlers
        that still run get five seconds to finish."""
        self._closing.set()
        self._end(_Ending("final", "client_initiated"))
        await self._ended.wait()
        handlers = {d.task for d in (self._events, self._inbox) if d.task is not None}
        if asyncio.current_task() in handlers or not handlers:
            return
        _, late = await asyncio.wait(handlers, timeout=HANDLER_TIMEOUT)
        for t in late:
            t.cancel()
        await asyncio.gather(*late, return_exceptions=True)

    async def wait_closed(self) -> None:
        """Returns when the room has ended, for whatever reason (``error``)."""
        await self._ended.wait()

    async def __aenter__(self) -> Room:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    # --- small helpers ---

    def _emit(self, ev: Event) -> None:
        self._events.put(ev)

    async def _deliver(self, m: Message) -> None:
        await self._inbox.put_wait(m)

    def _keep(self, task: asyncio.Future[Any]) -> None:
        """Remembers something that has to end before the room has."""
        self._background.add(task)

        def done(f: asyncio.Future[Any]) -> None:
            self._background.discard(f)
            if not f.cancelled() and f.exception() is not None:
                log.warning("closing: %s", describe(f.exception() or Exception()))

        task.add_done_callback(done)

    def _spawn(self, work: Any) -> None:
        self._keep(asyncio.get_running_loop().create_task(work))

    def _changed(self) -> None:
        if self._peer is not None:
            self._peer.wanted.set()

    def _own(self, audio: AudioSource) -> LocalTrack:
        for t in self._locals:
            if t.audio is audio:
                return t
        raise RTCError("invalid_request", "the audio source is not published in this room")

    def _drop_local(self, t: LocalTrack, error: RTCError) -> None:
        """Forgets a track; ``error`` is for a publish() that still waits."""
        self._locals.remove(t)
        self._forget_pub(t)
        if not t.settled.done():
            t.settled.set_exception(error)
        t.audio._muted = t.audio._in_use = False

    def _forget_pub(self, t: LocalTrack) -> None:
        if t.pub is not None:
            t.pub._gone = True
            self._local._pubs.remove(t.pub)
            t.pub = None

    def _apply_mute(self, t: LocalTrack) -> bool:
        """Makes an own track send, and its publication report, what the
        publisher's mute and the server's together call for. Returns whether
        the publication changed: muted, or who holds the mute."""
        muted = t.audio._muted = t.muted or t.server_muted
        pub = t.pub
        if pub is None:
            return False
        changed = (pub._muted, pub._muted_by_server, pub._muted_by_publisher) != (muted, t.server_muted, t.muted)
        pub._muted, pub._muted_by_server, pub._muted_by_publisher = muted, t.server_muted, t.muted
        return changed

    def _drop_server_mutes(self) -> None:
        """A new session: a mute by the server was about the old tracks, and is
        not the publisher's. The publisher's own mute stands and is said with
        the new publication."""
        for t in self._locals:
            t.server_muted = False
            self._apply_mute(t)

    def _subscription(self, pub: Publication) -> Optional[Subscription]:
        return next((s for s in self._subs if s.pub is pub), None)

    def _start_sub(self, pub: Publication) -> Subscription:
        s = Subscription(pub._owner, pub)
        self._subs.append(s)
        self._changed()
        return s

    def _end_sub(self, pub: Publication, error: RTCError) -> bool:
        s = self._subscription(pub)
        if s is None:
            return False
        self._subs.remove(s)
        pub._paused = False
        if self._peer is not None:
            self._peer.drop(s)
        s.track._end()
        if not s.settled.done():
            s.settled.set_exception(error)
        return True

    def _fail_sub(self, s: Subscription, error: RTCError) -> None:
        self._end_sub(s.pub, error)
        self._emit(SubscriptionFailed(s.part, s.pub, error))

    def _set_quality(self, pub: Publication, quality: str) -> None:
        if pub._gone or self._state == "disconnected":
            raise RTCError("not_connected", "the track is gone")
        pub._quality = quality
        s = self._subscription(pub)
        if s is not None:
            self._sync_quality(s)

    def _sync_quality(self, s: Subscription) -> None:
        """Tells the server a quality it does not know. Before the answer to the
        offer that binds the subscription it must not be told."""
        if not s.answered or s.sent_quality == s.pub._quality or self._conn is None or self._peer is None:
            return
        mid = self._peer.mid_of(s)
        if mid is not None:
            s.sent_quality = s.pub._quality
            self._conn.send({"type": "subscriptionQuality", "mid": mid, "quality": s.sent_quality})

    def _by_sid(self, sid: object) -> Optional[Participant]:
        if self._local._sid == sid:
            return self._local
        return next((p for p in self._parts if p._sid == sid), None)

    # --- the life of the room ---

    async def _start(
        self, on_event: Optional[EventHandler], on_message: Optional[MessageHandler], messages: bool
    ) -> None:
        self._endpoints = await choose_endpoints(
            self._claims.region, self._url, self._api_url, self._edges, room=self._claims.room
        )
        while True:
            try:
                conn, joined = await dial_and_join(self._endpoints[self._current].url, self._token, None)
                break
            except JoinError as e:
                if not e.unavailable or self._current + 1 >= len(self._endpoints):
                    raise e.error from None
                log.info("a server is unavailable, trying the next: %s", e.error.message)
                self._current += 1
        try:
            servers = await _turn.choose(objs(joined, "iceServers"))
        except BaseException:
            await conn.close(leave=True)
            raise
        self._events = _Dispatcher(self, on_event)
        self._inbox = _Dispatcher(self, on_message, MESSAGE_INBOX)
        if messages:
            self._msgs = Messages(self)
        self._adopt(conn, joined, False, servers)
        self._main = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        reason, error = "unknown", None
        try:
            while True:
                ending = await self._ending
                self._stop_drain()
                if self._closing.is_set():
                    reason = "client_initiated"
                    return
                if ending.kind == "final" or self._policy is None or (ending.kind == "token" and not self._get_token):
                    reason, error = ending.reason, ending.error
                    return
                failed = await self._reconnect(ending)
                if failed is not None:
                    reason, error = failed
                    return
        except asyncio.CancelledError:
            reason = "client_initiated"
            raise
        except Exception as e:
            log.error("the room has failed: %s", describe(e))
            error = RTCError("internal", "the room has failed (%s)" % type(e).__name__)
        finally:
            await self._finish(reason, error)

    def _end(self, ending: _Ending) -> None:
        """The current connection is over. The first word counts."""
        if not self._ending.done():
            self._ending.set_result(ending)

    def _stop_drain(self) -> None:
        if self._drain_timer is not None:
            self._drain_timer.cancel()
            self._drain_timer = None

    async def _reconnect(self, ending: _Ending) -> Optional[Tuple[str, Optional[RTCError]]]:
        """Brings the room back. Returns why not, when that is so."""
        self._state = "reconnecting"
        old, self._conn = self._conn, None
        if old is not None:
            old.detach()
        if self._msgs is not None:
            self._msgs.pause()
        loop = asyncio.get_running_loop()
        work = loop.create_task(self._reconnect_loop(ending))
        closing = loop.create_task(self._closing.wait())
        try:
            await asyncio.wait({work, closing}, return_when=asyncio.FIRST_COMPLETED)
            return work.result() if work.done() else ("client_initiated", None)
        finally:
            work.cancel()
            closing.cancel()
            await asyncio.gather(work, closing, return_exceptions=True)
            if old is not None:
                # It was kept until now so that the old media goes on while a
                # new session is made, which replaces the old one. Without any,
                # the server need not wait for this program to come back.
                self._spawn(old.close(leave=self._conn is None))

    async def _reconnect_loop(self, e: _Ending) -> Optional[Tuple[str, Optional[RTCError]]]:
        policy = self._policy
        assert policy is not None
        dropped_at = time.monotonic()
        token_retried = token_fetched = reselected = fresh = False
        following = 0
        # A core taken directly covers for edges that did not answer. When it is
        # lost the room may have moved to another core, and the edges may be
        # back: choose again and join as a new session. An edge follows the room
        # by itself.
        direct = self._endpoints[self._current].core
        # Only the media has to be made anew: the server is all right.
        stay = e.kind == "fresh" and e.reason != "server_restart" and not self._media_failures
        for attempt in range(1, policy.max_attempts + 1):
            delay = _delay(e, attempt, policy)
            if self._media_failures:
                delay = backoff(self._media_failures, policy.initial_delay, policy.max_delay)
            self._emit(Reconnecting(attempt, delay))
            await asyncio.sleep(delay)
            if e.kind == "fresh" or (direct and e.kind == "resume") or self._peer is None or self._peer.lost:
                fresh = True

            rejected = e.kind == "token"
            if rejected and (token_retried or self._get_token is None):
                return "unauthorized", e.error
            if self._get_token is not None and (rejected or self._claims.expired or (fresh and not token_fetched)):
                token_retried = token_retried or rejected
                try:
                    await self._renew_token(self._get_token)
                    token_fetched = True
                except Exception as x:
                    log.warning("get_token failed: %s", type(x).__name__)
                    error = RTCError("unauthorized", "get_token failed (%s)" % type(x).__name__)
                    error.__cause__ = x
                    if rejected:
                        return "unauthorized", error
                    e = _Ending("resume", "reconnect_failed", error)
                    continue
            if fresh and not reselected and not stay:
                reselected = True
                self._endpoints = await choose_endpoints(
                    self._claims.region,
                    self._url,
                    self._api_url,
                    self._edges,
                    self._endpoints[self._current].url,
                    self._claims.room,
                )
                self._current = following = 0

            resume: Optional[JSON] = None
            if not fresh and self._resume_token and time.monotonic() - dropped_at < self._resume_window:
                resume = {"participantSid": self._local._sid, "resumeToken": self._resume_token}
            try:
                conn, joined = await dial_and_join(self._endpoints[self._current].url, self._token, resume)
            except JoinError as x:
                log.info("could not reconnect (attempt %d): %s", attempt, x.error.message)
                if reselected and x.unavailable and following + 1 < len(self._endpoints):
                    following += 1
                    self._current = following
                stay = False
                e = classify(x.info, x.error)
                if e.kind == "final":
                    return e.reason, e.error
                continue
            servers: List[_turn.Server] = []
            resumed = resume is not None and joined.get("resumed") is True
            if not resumed:
                try:
                    servers = await _turn.choose(objs(joined, "iceServers"), self._bad_turn)
                except asyncio.CancelledError:
                    await conn.close(leave=True)
                    raise
            self._adopt(conn, joined, resumed, servers)
            return None
        return "reconnect_failed", e.error

    async def _renew_token(self, get_token: GetToken) -> None:
        token = await get_token()
        claims = read_claims(token)
        if claims.region != self._claims.region:
            self._endpoints = await choose_endpoints(claims.region, self._url, self._api_url, self._edges, room=claims.room)
            self._current = 0
        self._token, self._claims = token, claims

    async def _finish(self, reason: str, error: Optional[RTCError]) -> None:
        self._closing.set()
        self._stop_drain()
        if self._msgs is not None:
            self._msgs.stop()
        self._state, self._error = "disconnected", error
        conn, self._conn = self._conn, None
        gone = RTCError("not_connected", "the room has ended")
        for s in list(self._subs):
            self._end_sub(s.pub, gone)
        for t in list(self._locals):
            self._drop_local(t, gone)
        peer, self._peer = self._peer, None
        if conn is not None:
            self._spawn(conn.close(leave=True))
        if peer is not None:
            self._spawn(peer.close())
        try:
            while self._background:
                await asyncio.wait(set(self._background))
        finally:
            self._emit(Disconnected(reason, error))
            self._events.end(drop=False)
            self._inbox.end(drop=True)
            self._ended.set()

    # --- joined ---

    def _adopt(self, conn: Connection, m: JSON, resumed: bool, servers: List[_turn.Server]) -> None:
        """Makes ``conn`` the connection of the room and applies what ``joined`` says."""
        loop = asyncio.get_running_loop()
        me = obj(m, "participant")
        first = self._local._sid == ""
        self._resume_token = text(m, "resumeToken")
        self._resume_window = number(m, "resumeWindowMs") / 1000
        self._ping_interval = number(m, "pingIntervalMs") / 1000 or 10.0
        self._ending = loop.create_future()
        old = self._peer
        if not resumed:
            self._peer = self._new_peer(servers)
        self._pending_mutes = {}
        self._conn, self._state = conn, "connected"
        self._limits = parse_limits(obj(m, "limits"))
        grants = obj(me, "grants")
        sources = grants.get("sources")
        self._perms = Permissions(
            grants.get("publish") is True,
            grants.get("subscribe") is True,
            isinstance(m.get("data"), dict) and grants.get("message") is not False,
            tuple(s for s in sources if isinstance(s, str)) if isinstance(sources, list) else (),
        )
        before, self._mod_status = self._mod_status, parse_status(obj(m, "moderation"))
        self._local._name, self._local._metadata = text(me, "name"), text(me, "metadata")
        if resumed:
            self._apply_resumed(conn, m)
        else:
            self._apply_fresh(m)
        if not first:
            if before != self._mod_status:
                self._emit(ModerationStatusChanged(self._mod_status))
            self._emit(Reconnected(resumed))
        assert self._peer is not None
        conn.ended.add_done_callback(lambda _: self._conn_ended(conn))
        conn.start(lambda m: self._handle(conn, m), self._ping_interval)
        if resumed:
            # What has no answer yet is sent again as it was. What is different
            # by now follows in the next offer.
            if self._peer.offer is not None and not self._peer.offer.answer.done():
                self._post_offer(self._peer.offer)
        else:
            if old is not None:
                old.silence()
                self._spawn(old.close())
            self._peer.negotiator = loop.create_task(self._negotiate(self._peer))
        if self._msgs is not None:
            self._msgs.update(conn.url, self._local._sid, obj(m, "data"))
        if self._peer.lost:  # while the room was away
            self._end(self._fresh("the media connection broke"))
        if self._closing.is_set():
            self._end(_Ending("final", "client_initiated"))

    def _conn_ended(self, conn: Connection) -> None:
        if conn is self._conn:
            self._end(classify(conn.info))

    @staticmethod
    def _fresh(why: str, now: bool = False) -> _Ending:
        return _Ending("fresh", "reconnect_failed", RTCError("connection_failed", why), now=now)

    def _new_peer(self, servers: List[_turn.Server]) -> Peer:
        peer: Peer

        def connected() -> None:
            self._media_failures = 0
            self._bad_turn.clear()

        def lost(why: str) -> None:
            if peer is not self._peer:
                return
            log.info("%s", why)
            if not peer.connected:
                self._media_failures += 1
                if peer.turn:
                    self._bad_turn.add(peer.turn)
                if self._policy is not None and self._media_failures > self._policy.max_attempts:
                    self._end(_Ending("final", "reconnect_failed", RTCError("connection_failed", why)))
            conn, again = self._conn, self._fresh(why, now=peer.connected)
            if conn is None:
                return
            if not peer.hung_up:
                self._end(again)
                return

            def unexplained() -> None:
                if conn is self._conn:
                    self._end(again)

            asyncio.get_running_loop().call_later(HANG_UP_WAIT, unexplained)

        peer = Peer(servers, self._relay_only, connected, lost)
        return peer

    def _apply_fresh(self, m: JSON) -> None:
        """Sets up a new session: what the program had published and subscribed
        to is wanted again."""
        me = obj(m, "participant")
        self._local._sid, self._local._identity = text(me, "sid"), text(me, "identity")
        self._name, self._sid = text(obj(m, "room"), "name"), text(obj(m, "room"), "sid")
        others = [w for w in objs(m, "participants") if text(w, "sid") and text(w, "identity")]
        here = {w["identity"] for w in others}
        keep: Dict[_TrackKey, Tuple[bool, str]] = {}
        for part in list(self._parts):
            for pub in part._pubs:
                keep[part._identity, pub._source, pub._kind] = (self._subscription(pub) is not None, pub._quality)
            if part._identity not in here:
                self._remove_participant(part, "")
                continue
            for pub in list(part._pubs):
                self._remove_publication(part, pub)
        for t in self._locals:
            self._forget_pub(t)
        self._drop_server_mutes()
        for w in others:
            known = self.participant(w["identity"])
            if known is None:
                self._add_participant(w)
                continue
            known._sid, known._name, known._metadata = w["sid"], text(w, "name"), text(w, "metadata")
            for track in objs(w, "tracks"):
                self._add_publication(known, track, keep)
        self._changed()

    def _apply_resumed(self, conn: Connection, m: JSON) -> None:
        """Brings the room in line with what happened while the connection was
        away: events are not sent again."""
        for w in objs(obj(m, "participant"), "tracks"):
            self._reconcile_local(conn, w)
        others = [w for w in objs(m, "participants") if text(w, "sid") and text(w, "identity")]
        here = {w["sid"] for w in others}
        for part in list(self._parts):
            if part._sid not in here:
                self._remove_participant(part, "")
        for w in others:
            known = self._by_sid(w["sid"])
            if known is None:
                self._add_participant(w)
                continue
            known._name, known._metadata = text(w, "name"), text(w, "metadata")
            tracks = {text(t, "sid"): t for t in objs(w, "tracks")}
            for pub in list(known._pubs):
                t = tracks.get(pub._sid)
                if t is None:
                    self._remove_publication(known, pub)
                    continue
                if pub._muted != (t.get("muted") is True):
                    pub._muted = not pub._muted
                    self._emit(TrackMuted(known, pub, pub._muted))
                pub._layers, pub._mod = parse_layers(t), parse_moderation(t)
            for t in tracks.values():
                self._add_publication(known, t, {})  # leaves out the ones it knows
        # Nothing is paused unless the server says so again, right behind this.
        for s in self._subs:
            if s.pub._paused:
                s.pub._paused, s.unsure = False, True
        self._changed()

    def _reconcile_local(self, conn: Connection, w: JSON) -> None:
        """Applies what the server says about an own track after a resume."""
        t = next((t for t in self._locals if t.pub is not None and t.pub._sid == w.get("sid")), None)
        if t is None or t.pub is None:
            return
        # A mute by the server is the server's to lift; the publisher's own is
        # the program's to state, and is kept apart from the server's.
        muted = w.get("muted") is True
        if muted and w.get("mutedBy") == "server":
            t.server_muted = True
            # The server takes the publisher's mute while it mutes the track
            # too; ours may have been lost with the connection.
            if t.muted:
                conn.send({"type": "mute", "trackSid": t.pub._sid, "muted": True})
        else:
            # An unknown mutedBy counts as the publisher's. A server mute from
            # before the drop was lifted during it.
            t.server_muted = False
            if t.muted != muted:
                # Our last word was lost with the connection: say it again.
                conn.send({"type": "mute", "trackSid": t.pub._sid, "muted": t.muted})
        if self._apply_mute(t):
            self._emit(TrackMuted(self._local, t.pub, t.pub._muted))

    # --- participants and tracks ---

    def _add_participant(self, w: JSON) -> None:
        stale = self.participant(w["identity"])
        if stale is not None:
            self._remove_participant(stale, "")
        part = Participant(w["sid"], w["identity"], False)
        part._name, part._metadata = text(w, "name"), text(w, "metadata")
        self._parts.append(part)
        self._emit(ParticipantJoined(part))
        for t in objs(w, "tracks"):
            self._add_publication(part, t, {})

    def _remove_participant(self, part: Participant, reason: str) -> None:
        for pub in list(part._pubs):
            self._remove_publication(part, pub)
        self._parts.remove(part)
        self._emit(ParticipantLeft(part, reason))

    def _add_publication(self, part: Participant, t: JSON, keep: Dict[_TrackKey, Tuple[bool, str]]) -> None:
        sid, kind, source = text(t, "sid"), text(t, "kind"), text(t, "source")
        if not sid or not source or kind not in ("audio", "video") or part._find(sid) is not None:
            return
        pub = Publication(self, part, sid, kind, source)
        pub._muted, pub._layers, pub._mod = t.get("muted") is True, parse_layers(t), parse_moderation(t)
        wanted = self._subscribe_mode == "all" or (self._subscribe_mode == "audio" and kind == "audio")
        wanted, pub._quality = keep.get((part._identity, source, kind), (wanted, "auto"))
        part._pubs.append(pub)
        self._emit(TrackPublished(part, pub))
        if wanted and self._perms.can_subscribe:
            self._start_sub(pub)

    def _remove_publication(self, part: Participant, pub: Publication) -> None:
        pub._gone = True
        if self._end_sub(pub, RTCError("not_connected", "the track is gone")):
            self._changed()  # frees its section
        part._pubs.remove(pub)
        self._emit(TrackUnpublished(part, pub))

    # --- negotiation ---

    async def _negotiate(self, peer: Peer) -> None:
        """Offers what is wanted whenever that has changed, for as long as
        ``peer`` lives. One offer is out at a time."""
        try:
            while True:
                await peer.wanted.wait()
                await asyncio.sleep(SETTLE)
                peer.wanted.clear()
                offer = await peer.create_offer(list(self._locals), list(self._subs))
                if offer is None:
                    continue
                peer.offer = offer
                if self._conn is not None and peer is self._peer:
                    self._post_offer(offer)
                await peer.answer(await offer.answer)
                peer.offer = None
        except asyncio.CancelledError:
            raise
        except RTCError as e:
            log.warning("an offer was refused: %s", e.code)
            peer.lose("an offer was refused (%s)" % e.code)
        except Exception as e:
            log.warning("negotiation failed: %s", describe(e))
            peer.lose("the media connection could not be negotiated")

    def _post_offer(self, offer: Offer) -> None:
        conn = self._conn
        assert conn is not None
        pubs = [{"mid": s.tr.mid, "source": t.source} for s, t in offer.locals.items()]
        subs = []
        for s, sub in offer.subs.items():
            e: JSON = {"mid": s.tr.mid, "trackSid": sub.pub._sid}
            if sub.pub._quality != "auto":
                e["quality"] = sub.pub._quality
            sub.sent_quality = sub.pub._quality
            subs.append(e)
        offer.id = conn.send({"type": "offer", "sdp": offer.sdp, "publications": pubs, "subscriptions": subs})

        def late() -> None:
            if conn is self._conn:
                why = "the server did not answer an offer"
                log.warning(why)
                self._end(_Ending("resume", "reconnect_failed", RTCError("connection_failed", why)))

        offer.expire(OFFER_TIMEOUT, late)
        log.debug("offer %d: %d bytes, %d sent, %d received", offer.id, len(offer.sdp), len(pubs), len(subs))

    def _handle_answer(self, conn: Connection, peer: Peer, offer: Offer, m: JSON) -> None:
        if m["type"] == "error":
            e = wire_error(m)
            # Give up what the offer was to add. The rest goes on in a new session.
            for t in offer.locals.values():
                if t.pub is None and t in self._locals:
                    self._drop_local(t, e)
            for sub in offer.subs.values():
                if not sub.answered and sub in self._subs:
                    self._fail_sub(sub, e)
            offer.answer.set_exception(e)
            return
        log.debug("offer %d: answered", offer.id)
        accepted = {text(x, "mid"): text(x, "trackSid") for x in objs(m, "publications")}
        rejected = {text(x, "mid"): x for x in objs(m, "rejected")}
        for s, t in offer.locals.items():
            if t not in self._locals:
                continue  # unpublished meanwhile
            sid, refusal = accepted.get(s.tr.mid), rejected.get(s.tr.mid)
            if refusal is None and sid:
                self._establish(conn, t, sid)
                continue
            e = refused(refusal, "publishing the " + t.source, "publish_tracks")
            self._note_limit(e)
            self._drop_local(t, e)
            self._changed()
        for s, sub in offer.subs.items():
            if sub not in self._subs:
                continue
            refusal = rejected.get(s.tr.mid)
            if refusal is not None:
                e = refused(refusal, "the subscription", "subscribe_tracks")
                self._note_limit(e)
                self._fail_sub(sub, e)
                self._changed()
                continue
            if not sub.answered:
                sub.answered = True
                self._emit(TrackSubscribed(sub.part, sub.pub, sub.track))
                if not sub.settled.done():
                    sub.settled.set_result(None)
            self._sync_quality(sub)  # one set while the offer was out
        peer.bind(offer)
        # After a resume: what the server has not named as paused is not.
        for sub in self._subs:
            if sub.unsure:
                sub.unsure = False
                self._emit(TrackPaused(sub.part, sub.pub, False))
        offer.answer.set_result(text(m, "sdp"))

    def _establish(self, conn: Connection, t: LocalTrack, sid: str) -> None:
        """Makes ``t`` the track ``sid``."""
        if t.pub is not None and t.pub._sid == sid:
            return
        if t.pub is not None:
            # A mute by the server was about the old track; the server says so
            # again for the new one if it still holds one.
            t.server_muted = False
        self._forget_pub(t)
        t.pub = Publication(self, self._local, sid, t.kind, t.source)
        self._apply_mute(t)
        self._local._pubs.append(t.pub)
        if t.muted:  # the new session does not know
            conn.send({"type": "mute", "trackSid": sid, "muted": True})
        if not t.settled.done():
            t.settled.set_result(None)

    # --- messages of the server ---

    def _handle(self, conn: Connection, m: JSON) -> None:
        peer, kind = self._peer, m["type"]
        if conn is not self._conn or peer is None:
            return
        offer = peer.offer
        if kind in ("answer", "error") and offer is not None and m.get("replyTo") == offer.id:
            if not offer.answer.done():
                self._handle_answer(conn, peer, offer, m)
            return
        handler = self._HANDLERS.get(kind)
        if handler is not None:
            handler(self, peer, m)

    def _on_candidate(self, peer: Peer, m: JSON) -> None:
        self._spawn(peer.add_candidate(obj(m, "candidate")))

    def _on_negotiate(self, peer: Peer, m: JSON) -> None:
        # aiortc can neither restart ICE nor take new TURN credentials, and the
        # server cuts a relay when its credentials run out (after a day).
        if m.get("iceRestart") is True or (m.get("iceServers") and peer.relayed):
            if self._policy is not None:
                self._end(self._fresh("the server asked for a new media connection", now=True))
            return
        peer.wanted.set()

    def _on_server_restart(self, peer: Peer, m: JSON) -> None:
        if self._drain_timer is None and self._policy is not None:
            # Everybody moves at a moment of their own.
            self._drain_timer = asyncio.get_running_loop().call_later(
                random.uniform(0, number(m, "graceMs") / 2000),
                self._end,
                _Ending("fresh", "server_restart", now=True),
            )

    def _on_participant_joined(self, peer: Peer, m: JSON) -> None:
        w = obj(m, "participant")
        if text(w, "sid") and text(w, "identity") and self._by_sid(w["sid"]) is None:
            self._add_participant(w)

    def _on_participant_left(self, peer: Peer, m: JSON) -> None:
        part = self._by_sid(m.get("participantSid"))
        if part is not None and not part._is_local:
            self._remove_participant(part, text(m, "reason"))

    def _on_track_published(self, peer: Peer, m: JSON) -> None:
        part = self._by_sid(m.get("participantSid"))
        if part is not None and not part._is_local:
            self._add_publication(part, obj(m, "track"), {})

    def _find(self, m: JSON) -> Tuple[Optional[Participant], Optional[Publication]]:
        part = self._by_sid(m.get("participantSid"))
        return part, part._find(m.get("trackSid")) if part is not None else None

    def _on_track_unpublished(self, peer: Peer, m: JSON) -> None:
        part, pub = self._find(m)
        if part is not None and pub is not None and not part._is_local:
            self._remove_publication(part, pub)

    def _on_track_muted(self, peer: Peer, m: JSON) -> None:
        part, pub = self._find(m)
        if part is None or pub is None:
            return
        muted = m.get("muted") is True
        t = next((t for t in self._locals if t.pub is pub), None)
        if t is None:
            if pub._muted != muted:
                pub._muted = muted
                self._emit(TrackMuted(part, pub, muted))
            return
        # Only the server reports own tracks, and only when its own mute
        # changed; muted is the effective state. So a message while the server
        # mutes the track is the lift, even with muted true: the server then
        # still holds the publisher's mute.
        if not muted or t.server_muted:
            t.server_muted = False
            # The server still holds a mute of the publisher's that the program
            # has lifted since: what the program chose stands.
            if muted and not t.muted and self._conn is not None:
                self._conn.send({"type": "mute", "trackSid": pub._sid, "muted": False})
        else:
            t.server_muted = True
        if self._apply_mute(t):
            self._emit(TrackMuted(part, pub, pub._muted))

    def _on_paused(self, peer: Peer, m: JSON) -> None:
        paused = m["type"] == "subscriptionPaused"
        for s in self._subs:
            if s.pub._sid == m.get("trackSid"):
                was = s.pub._paused or s.unsure
                s.pub._paused, s.unsure = paused, False
                if was != paused:
                    self._emit(TrackPaused(s.part, s.pub, paused))

    def _on_moderation(self, peer: Peer, m: JSON) -> None:
        part, pub = self._find(m)
        state = text(m, "state")
        if part is None or pub is None:
            return
        if state in ("flagged", "clear"):
            action = parse_action(m, "action")
            pub._mod = Moderation(state, action if state == "flagged" else "")
            self._emit(ModerationChanged(part, pub, state, text(m, "category"), action, text(m, "incidentId")))
        elif state == "paused":
            # Not analysed: nothing to conceal here. With fail mode "open" the
            # video flows on; with "closed" the server holds it back.
            pause = parse_pause(m)
            pub._mod = Moderation(state, pause=pause)
            self._emit(ModerationChanged(part, pub, state, "", "", "", pause.reason, pause.resumes_at))
        elif state == "resumed":
            # A track that was flagged when the pause began stays flagged
            # until a verdict clears it.
            if pub._mod.state != "flagged":
                pub._mod = Moderation("clear")
            self._emit(ModerationChanged(part, pub, state, "", "", ""))

    def _on_moderation_status(self, peer: Peer, m: JSON) -> None:
        self._mod_status = parse_status(m)
        # A recovery covers every track. Those that are still not analysed for a
        # reason of their own are named again right behind this message.
        for part in self._parts:
            for pub in part._pubs:
                if not self._mod_status.available and pub._mod.state == "clear":
                    pub._mod = Moderation("unavailable")
                elif self._mod_status.available and pub._mod.state == "unavailable":
                    pub._mod = Moderation("clear")
        self._emit(ModerationStatusChanged(self._mod_status))

    def _on_track_status(self, peer: Peer, m: JSON) -> None:
        part, pub = self._find(m)
        state = text(m, "moderation")
        # "off": a change of the project's settings; the track is not moderated any more.
        if part is None or pub is None or pub._kind != "video":
            return
        if state not in ("unavailable", "clear", "flagged", "off"):
            return
        if state == "unavailable":
            pub._mod = Moderation(state, reason=text(m, "reason"), fail_mode=parse_fail_mode(m, "failMode"))
        else:  # the action comes with "moderation" only
            pub._mod = Moderation(state, pub._mod.action if state == "flagged" else "")
        self._emit(TrackModerationChanged(part, pub, pub._mod))

    def _on_error(self, peer: Peer, m: JSON) -> None:
        pending = self._pending_mutes.pop(m["replyTo"], None) if isinstance(m.get("replyTo"), int) else None
        if pending is not None:
            t, previous = pending
            if t in self._locals and t.muted != previous:
                t.muted = previous
                if self._apply_mute(t) and t.pub is not None:
                    self._emit(TrackMuted(self._local, t.pub, t.pub._muted))
        elif not m.get("fatal") and not self._note_pushback(m):
            log.info("server error: %s", text(m, "code"))

    def _note_pushback(self, m: JSON) -> bool:
        """Reports a non-fatal ``rate_limited`` or ``limit_exceeded`` that
        answers no request of this program as an event. False for other codes."""
        code = text(m, "code")
        if code == "rate_limited":
            self._emit(RateLimited(wire_error(m).retry_after))
        elif code == "limit_exceeded":
            self._emit(LimitExceeded(text(m, "limit") or "unknown", text(m, "message") or "a limit was exceeded"))
        else:
            return False
        return True

    def _note_limit(self, e: RTCError) -> None:
        """Reports a refusal for a limit as LimitExceeded as well."""
        if e.code == "limit_exceeded":
            self._emit(LimitExceeded(e.limit or "unknown", e.message))

    _HANDLERS: Dict[str, Callable[[Room, Peer, JSON], None]] = {
        "candidate": _on_candidate,
        "negotiate": _on_negotiate,
        "serverRestart": _on_server_restart,
        "participantJoined": _on_participant_joined,
        "participantLeft": _on_participant_left,
        "trackPublished": _on_track_published,
        "trackUnpublished": _on_track_unpublished,
        "trackMuted": _on_track_muted,
        "subscriptionPaused": _on_paused,
        "subscriptionResumed": _on_paused,
        "moderation": _on_moderation,
        "moderationStatus": _on_moderation_status,
        "trackModerationStatus": _on_track_status,
        "error": _on_error,
    }


async def connect(
    token: str,
    *,
    subscribe: SubscribeMode = "all",
    on_event: Optional[EventHandler] = None,
    messages: bool = False,
    on_message: Optional[MessageHandler] = None,
    get_token: Optional[GetToken] = None,
    reconnect: Optional[ReconnectPolicy] = ReconnectPolicy(),
    relay_only: bool = False,
    url: Optional[str] = None,
    edges: bool = True,
    api_url: str = API_URL,
) -> Room:
    """Joins the room that ``token`` is for and returns once the server has let
    the program in. Raises :class:`RTCError`.

    ``subscribe``
        Which tracks of others are received without being asked for: ``all``,
        ``audio`` or ``none`` (then call ``Room.subscribe``).
    ``on_event``
        ``on_event(room, event)`` is called for everything that happens in the
        room, one event at a time and in order; a function or a coroutine
        function. While it runs, later events wait: start a task for work that
        takes long. Participants and tracks that were there first are reported
        like new ones.
    ``messages``, ``on_message``
        Opens the connection for ``Room.send_message``;
        ``on_message(room, message)`` is called for every message received.
    ``get_token``
        A coroutine function that returns a fresh connection token for the same
        room and identity. It is called when the room has to connect again
        after the token has expired, and for a new session. Set it for a
        program that stays longer than its token is valid: without it such a
        session ends with ``unauthorized`` at the next interruption.
    ``reconnect``
        How a lost connection is tried again. None ends the room instead.
    ``relay_only``
        Sends all media through a TURN server.
    ``url``
        Overrides the server, for local development. By default it is the
        nearest one of the token's region, from the list at ``api_url``;
        ``edges=False`` skips that and uses the URL of the region.
    """
    if subscribe not in ("all", "audio", "none"):
        raise RTCError("invalid_request", "unknown subscribe mode %r" % (subscribe,))
    room = Room(token, subscribe, get_token, reconnect, url, edges, api_url, relay_only)
    await room._start(on_event, on_message, messages)
    return room
