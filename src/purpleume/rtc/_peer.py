"""The WebRTC connection of one session. aiortc types end here."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Union

from aiortc import (
    MediaStreamTrack,
    RTCBundlePolicy,
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError
from aiortc.rtcconfiguration import RTCIceTransportPolicy
from aiortc.sdp import candidate_from_sdp

from . import _aiortc
from ._audio import AudioSource, RemoteAudioTrack
from ._errors import RTCError
from ._turn import Server
from ._types import JSON, ConnectionStats, Participant, Publication, text
from ._video import RemoteVideoTrack

log = logging.getLogger("purpleume.rtc")

CONNECT_TIMEOUT = 20.0  # from the first answer until media flows


def _future() -> "asyncio.Future[None]":
    f: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
    f.add_done_callback(lambda f: f.cancelled() or f.exception())  # nobody has to wait for it
    return f


class LocalTrack:
    """One publication of an AudioSource, from publish to its end."""

    kind = "audio"

    def __init__(self, audio: AudioSource, source: str) -> None:
        self.audio, self.source = audio, source
        self.muted = self.server_muted = False
        self.pub: Optional[Publication] = None
        self.settled = _future()  # published, or failed


class Subscription:
    """A track that is received, or is going to be."""

    def __init__(self, part: Participant, pub: Publication) -> None:
        self.part, self.pub = part, pub
        self.track: Union[RemoteAudioTrack, RemoteVideoTrack]
        self.track = RemoteAudioTrack(pub) if pub.kind == "audio" else RemoteVideoTrack(pub)
        self.answered = False  # the server has bound it
        self.sent_quality = "auto"  # the quality the server knows
        self.unsure = False  # paused before a resume; the server has not said so again
        self.settled = _future()


class _Microphone(MediaStreamTrack):  # type: ignore[misc]
    """What one PeerConnection reads a source through: aiortc stops the track
    of a sender for good when the connection ends, but the source lives on."""

    kind = "audio"

    def __init__(self, audio: AudioSource) -> None:
        super().__init__()
        self._audio = audio

    async def recv(self) -> Any:
        if self.readyState != "live":
            raise MediaStreamError
        packet = await self._audio._packet()
        if self.readyState != "live":  # the source has a new reader by now
            raise MediaStreamError
        return packet


class Section:
    """One media section. Sections are reused: the protocol never removes one."""

    def __init__(self, transceiver: Any, kind: str, sending: bool) -> None:
        self.tr, self.kind, self.sending = transceiver, kind, sending
        self.local: Optional[LocalTrack] = None
        self.sub: Optional[Subscription] = None
        self.track: Any = None  # receives the media; set when the server has bound it
        # The server has seen it unused. One that only changes hands between two
        # offers would look like the same track as before.
        self.seen_idle = False
        if not sending:
            if kind == "audio":
                _aiortc.tap_audio(transceiver, self._audio)
            else:
                _aiortc.tap_video(transceiver, self._wanted, self._video)

    @property
    def idle(self) -> bool:
        return self.local is None and self.sub is None

    def _audio(self, rtp_time: int, data: bytes, lost: int) -> None:
        if self.track is not None:
            self.track._on_packet(rtp_time, data, lost)

    def _wanted(self) -> bool:
        return self.track is not None and bool(self.track._wants_media())

    def _video(self, codec: str, data: bytes, rtp_time: int, broken: bool) -> bool:
        return bool(self.track._on_frame(codec, data, rtp_time, broken))


@dataclass
class Offer:
    sdp: str
    idle: List[Section]
    locals: "Dict[Section, LocalTrack]" = field(default_factory=dict)
    subs: "Dict[Section, Subscription]" = field(default_factory=dict)
    id: int = 0  # of the message it was last sent with
    answer: "asyncio.Future[str]" = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    timer: Optional[asyncio.TimerHandle] = None

    def _answered(self, _: "asyncio.Future[str]") -> None:
        if self.timer is not None:
            self.timer.cancel()

    def expire(self, after: float, late: Callable[[], None]) -> None:
        """Calls ``late`` unless there is an answer by then."""
        if self.timer is None:
            self.answer.add_done_callback(self._answered)
        else:
            self.timer.cancel()
        self.timer = asyncio.get_running_loop().call_later(after, late)


class Peer:
    """``on_connected()`` and ``on_lost(reason)`` report the media connection.
    It cannot come back after ``on_lost``: aiortc has no ICE restart, so the
    room joins again."""

    def __init__(
        self, servers: List[Server], relay_only: bool, on_connected: Callable[[], None], on_lost: Callable[[str], None]
    ) -> None:
        self.turn = next((s.url for s in servers if s.url.startswith("turn")), "")
        self.wanted = asyncio.Event()  # what is wanted may differ from what was last offered
        self.offer: Optional[Offer] = None
        self.connected = self.lost = False
        self.hung_up = False  # the server has ended it
        self.negotiator: "Optional[asyncio.Task[None]]" = None
        self._on_connected, self._on_lost = on_connected, on_lost
        self._sections: List[Section] = []
        self._early: List[JSON] = []
        self._applying: "Optional[asyncio.Task[None]]" = None
        self._timer: Optional[asyncio.TimerHandle] = None
        self._closed = False
        self._pc = RTCPeerConnection(
            RTCConfiguration(
                iceServers=[RTCIceServer(s.url, s.username or None, s.credential or None) for s in servers],
                bundlePolicy=RTCBundlePolicy.MAX_BUNDLE,
                iceTransportPolicy=RTCIceTransportPolicy.RELAY if relay_only else RTCIceTransportPolicy.ALL,
            )
        )
        self._pc.on("connectionstatechange", self._state_changed)

    def _state_changed(self) -> None:
        state = self._pc.connectionState
        log.info("media connection: %s", state)
        if state == "connected" and not self.connected:
            self.connected = True
            if self._timer is not None:
                self._timer.cancel()
            self._on_connected()
        elif state in ("failed", "closed"):
            self.hung_up = self.connected and state == "closed"
            self.lose("the media connection " + ("broke" if self.connected else "could not be made"))

    def lose(self, why: str) -> None:
        """Nothing in this connection can be relied on any more."""
        if not self.lost and not self._closed:
            self.lost = True
            self._on_lost(why)

    # sections

    def _add(self, what: Any, kind: str, sending: bool) -> Section:
        tr = self._pc.addTransceiver(what, direction="sendonly" if sending else "recvonly")
        if not self._sections:  # one path for everything
            _aiortc.watch_path(tr, lambda: self.lose("the server cannot be reached any more"))
        s = Section(tr, kind, sending)
        self._sections.append(s)
        return s

    def _free(self, kind: str, sending: bool) -> Optional[Section]:
        return next(
            (s for s in self._sections if s.idle and s.seen_idle and s.kind == kind and s.sending == sending), None
        )

    def _release(self, s: Section) -> None:
        if s.sending:
            track = s.tr.sender.track
            s.tr.sender.replaceTrack(None)
            if track is not None:
                track.stop()
        s.local = s.sub = s.track = None
        s.tr.direction = "inactive"

    def drop(self, sub: Subscription) -> None:
        """Stops taking media at once; the section is freed by the next offer."""
        for s in self._sections:
            if s.sub is sub:
                s.track = None

    def mid_of(self, sub: Subscription) -> Optional[str]:
        return next((s.tr.mid for s in self._sections if s.sub is sub), None)

    # negotiation

    async def create_offer(self, locals: List[LocalTrack], subs: List[Subscription]) -> Optional[Offer]:
        """None when there is nothing to negotiate."""
        for s in self._sections:
            if (s.sub is not None and s.sub not in subs) or (s.local is not None and s.local not in locals):
                self._release(s)
        bound: List[Any] = [s.local or s.sub for s in self._sections]
        for t in locals:
            if t in bound:
                continue
            mic = _Microphone(t.audio)
            section = self._free("audio", True)
            if section is None:
                section = self._add(mic, "audio", True)
            else:
                section.tr.sender.replaceTrack(mic)
                section.tr.direction = "sendonly"
            section.local, section.seen_idle = t, False
        for sub in subs:
            if sub in bound:
                continue
            section = self._free(sub.pub.kind, False) or self._add(sub.pub.kind, sub.pub.kind, False)
            section.tr.direction = "recvonly"
            section.sub, section.seen_idle = sub, False
        if not self._sections:
            return None
        offer = Offer("", [s for s in self._sections if s.idle])
        offer.locals = {s: s.local for s in self._sections if s.local is not None}
        # The server serves subscriptions in the order given when bandwidth is short.
        order = {id(sub): i for i, sub in enumerate(subs)}
        offer.subs = {
            s: s.sub for s in sorted(self._sections, key=lambda s: order.get(id(s.sub), 0)) if s.sub is not None
        }
        started = time.monotonic()
        await self._apply(self._set_local())
        log.debug("offer: made in %.3f s", time.monotonic() - started)  # with the addresses of this machine
        offer.sdp = slim(self._pc.localDescription.sdp)
        return offer

    async def _set_local(self) -> None:
        await self._pc.setLocalDescription(await self._pc.createOffer())

    async def _apply(self, step: Any) -> None:
        """Runs a step to its end even if the caller is cancelled: cancelling
        aiortc in the middle of gathering leaves sockets behind."""
        self._applying = asyncio.ensure_future(step)
        await asyncio.shield(self._applying)

    def bind(self, offer: Offer) -> None:
        """The server has bound what ``offer`` named: let media through."""
        for s, sub in offer.subs.items():
            if s.sub is sub:
                s.track = None if sub.track.ended else sub.track
        for s in offer.idle:
            s.seen_idle = s.idle
        if self._timer is None and not self.connected:
            self._timer = asyncio.get_running_loop().call_later(
                CONNECT_TIMEOUT, self.lose, "the media connection could not be made"
            )

    async def answer(self, sdp: str) -> None:
        await self._apply(self._pc.setRemoteDescription(RTCSessionDescription(sdp, "answer")))
        early, self._early = self._early, []
        for c in early:
            await self._candidate(c)

    async def add_candidate(self, c: JSON) -> None:
        if self._pc.remoteDescription is None:
            self._early.append(c)
        else:
            await self._candidate(c)

    async def _candidate(self, c: JSON) -> None:
        line = text(c, "candidate")
        if not line or self._closed:
            return
        try:
            candidate = candidate_from_sdp(line.split(":", 1)[-1])
            candidate.sdpMid, candidate.sdpMLineIndex = c.get("sdpMid"), c.get("sdpMLineIndex")
            await self._pc.addIceCandidate(candidate)
        except Exception as e:
            log.info("a candidate of the server could not be used: %s", type(e).__name__)

    # the rest

    @property
    def relayed(self) -> bool:
        return bool(self._sections) and _aiortc.is_relayed(self._sections[0].tr)

    async def stats(self) -> ConnectionStats:
        rtt: Optional[float] = None
        sent = received = 0
        if self._sections:
            for s in (await self._sections[0].tr.sender.getStats()).values():
                if s.type == "candidate-pair" and s.nominated:
                    rtt = s.currentRoundTripTime
                elif s.type == "transport":
                    sent, received = s.bytesSent, s.bytesReceived
        return ConnectionStats(self.relayed, rtt, sent, received)

    def silence(self) -> None:
        """Stops reading the sources: another connection is about to."""
        for s in self._sections:
            if s.sending and s.tr.sender.track is not None:
                s.tr.sender.track.stop()
            s.track = None

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.silence()
        if self._timer is not None:
            self._timer.cancel()
        if self.negotiator is not None:
            self.negotiator.cancel()
            await asyncio.gather(self.negotiator, return_exceptions=True)
        if self._applying is not None:
            await asyncio.wait({self._applying}, timeout=6)
            if self._applying.done() and not self._applying.cancelled():
                self._applying.exception()
        await _aiortc.close_peer(self._pc)


_REPEATED = ("a=fingerprint:sha-384", "a=fingerprint:sha-512", "a=candidate:", "a=end-of-candidates")


def slim(sdp: str) -> str:
    """aiortc repeats every candidate and three fingerprints in each media
    section, 1.4 KB in all, and the offer grows by that much for every
    section. With BUNDLE the first section's candidates and one
    fingerprint are enough."""
    sections = sdp.split("\r\nm=")
    for i in range(1, len(sections)):
        unwanted = _REPEATED if i > 1 else _REPEATED[:2]
        sections[i] = "\r\n".join(x for x in sections[i].split("\r\n") if not x.startswith(unwanted))
    return "\r\nm=".join(sections)


def refused(rejection: Optional[JSON], what: str, limit: str) -> RTCError:
    if rejection is None:
        return RTCError("internal", "%s was not accepted" % what)
    from ._errors import public_code

    code = public_code(rejection.get("code"))
    return RTCError(
        code,
        "%s was refused (%s)" % (what, text(rejection, "code")),
        limit=(text(rejection, "limit") or limit) if code == "limit_exceeded" else None,
    )
