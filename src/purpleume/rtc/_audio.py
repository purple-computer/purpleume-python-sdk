"""Speech in and out of a room: 16-bit mono PCM on this side, Opus on the other."""

from __future__ import annotations

import asyncio
import collections
import fractions
import logging
import time
import weakref
from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Optional, Tuple, Union

import av

from ._errors import RTCError
from ._types import Participant, Publication

log = logging.getLogger("purpleume.rtc")

RATE = 48000
FRAME = 960  # 20 ms
TIME_BASE = fractions.Fraction(1, RATE)
_BYTES = 2  # of a sample
_LATE = 0.1  # a source further behind than this skips ahead instead of sending a burst
_MAX_GAP = 2 * RATE  # a longer silence is left out instead of being filled in
_MAX_BUFFER = 10.0  # seconds a stream holds for a slow reader


def _check_rate(rate: int) -> int:
    if not isinstance(rate, int) or not 8000 <= rate <= RATE:
        raise RTCError("invalid_request", "the sample rate must be between 8000 and 48000")
    return rate


def _pcm_frame(pcm: Any, rate: int) -> Any:
    frame = av.AudioFrame(format="s16", layout="mono", samples=len(pcm) // _BYTES)
    frame.planes[0].update(pcm)
    frame.sample_rate = rate
    return frame


def _pcm_bytes(frame: Any) -> bytes:
    return bytes(frame.planes[0])[: frame.samples * _BYTES]


class AudioSource:
    """An audio track that the program feeds with 16-bit mono PCM (native byte
    order) and publishes with ``Room.publish``.

    Push speech as fast as it is synthesised: it is sent at the speed it is to
    be played, and silence while there is none. Use it from the event loop of
    the room only.
    """

    def __init__(self, sample_rate: int = RATE, *, bitrate: int = 32000, buffer: float = 10.0) -> None:
        """``bitrate`` is that of the Opus stream in bits per second, ``buffer``
        how many seconds of audio ``push`` takes before it waits."""
        self._rate = _check_rate(sample_rate)
        self._max = int(buffer * RATE) * _BYTES
        self._resampler = self._new_resampler()
        self._queue: Deque[bytes] = collections.deque()  # mono s16 at 48 kHz
        self._queued = 0  # bytes
        self._changed = asyncio.Event()  # the queue got shorter
        self._muted = False
        self._in_use = False
        self._pts = 0
        self._next: Optional[float] = None
        enc = self._encoder = av.CodecContext.create("libopus", "w")
        enc.bit_rate, enc.format, enc.layout, enc.sample_rate = bitrate, "s16", "mono", RATE
        enc.time_base = TIME_BASE
        enc.options = {"application": "voip"}

    @property
    def sample_rate(self) -> int:
        """The rate of the PCM that is pushed."""
        return self._rate

    @property
    def queued(self) -> float:
        """Seconds of audio that wait to be sent."""
        return self._queued / _BYTES / RATE

    async def push(self, pcm: Union[bytes, bytearray, memoryview]) -> None:
        """Queues audio of any length. Waits while the buffer is full."""
        if len(pcm) % _BYTES:
            raise RTCError("invalid_request", "16-bit audio has an even number of bytes")
        if not len(pcm):
            return
        size = len(pcm) * RATE // self._rate
        while self._queued and self._queued + size > self._max:
            await self._shorter()
        if self._resampler is None:
            data = bytes(pcm)
        else:
            data = b"".join(_pcm_bytes(f) for f in self._resampler.resample(_pcm_frame(pcm, self._rate)))
        if data:
            self._queue.append(data)
            self._queued += len(data)

    def clear(self) -> float:
        """Drops everything that was not sent yet, for example because the user
        has started to talk over the agent. Returns how many seconds that was.
        Cancel the task that pushes first: what it pushes later is played."""
        dropped = self.queued
        self._queue.clear()
        self._queued = 0
        self._resampler = self._new_resampler()
        self._changed.set()
        return dropped

    async def drain(self) -> None:
        """Waits until everything queued has been sent or cleared. While the
        source is not published, or the room is reconnecting, nothing is sent."""
        while self._queued:
            await self._shorter()

    async def _shorter(self) -> None:
        self._changed.clear()
        await self._changed.wait()

    def _new_resampler(self) -> Any:
        return None if self._rate == RATE else av.AudioResampler(format="s16", layout="mono", rate=RATE)

    def _take(self) -> bytes:
        need, parts = FRAME * _BYTES, []
        while need and self._queue:
            head = self._queue.popleft()
            if len(head) > need:
                self._queue.appendleft(head[need:])
                head = head[:need]
            parts.append(head)
            need -= len(head)
            self._queued -= len(head)
        if parts:
            self._changed.set()
        return b"".join(parts) + bytes(need)

    async def _packet(self) -> Any:
        """The next 20 ms as an encoded packet, when it is due."""
        while True:
            now = time.monotonic()
            if self._next is None:
                self._next = now
            self._next += FRAME / RATE
            behind = now - self._next
            if behind > _LATE:
                frames = int(behind * RATE / FRAME)
                self._next += frames * FRAME / RATE
                self._pts += frames * FRAME
            elif behind < 0:
                await asyncio.sleep(-behind)
            pcm = self._take()
            pts = self._pts
            self._pts += FRAME
            if self._muted:
                if behind >= 0:
                    await asyncio.sleep(0)
                continue
            frame = _pcm_frame(pcm, RATE)
            frame.time_base, frame.pts = TIME_BASE, pts
            packet = self._encoder.encode(frame)[0]
            packet.pts, packet.time_base = pts, TIME_BASE
            return packet


# --- receiving ----------------------------------------------------------------


class AudioJitterBuffer:
    """Puts RTP packets back in order and hands them to ``sink(packet, lost)``.

    A packet in order leaves at once; a missing one is given up after ``wait``
    newer ones. It is used in place of the jitter buffer of aiortc, which holds
    audio back for 80 ms, and for 320 ms after a single lost packet.
    """

    def __init__(self, sink: Any, wait: int = 3) -> None:
        self._sink, self._wait = sink, wait
        self._next: Optional[int] = None
        self._held: Dict[int, Any] = {}  # sequence number -> packet

    def add(self, packet: Any, retransmitted: bool = False) -> Tuple[bool, List[Any]]:
        seq = packet.sequence_number
        ahead = 0 if self._next is None else (seq - self._next) & 0xFFFF
        if ahead >= 0xFFFF - 100:
            return False, []  # too late
        if self._next is None or ahead > 1000:  # the first packet, or the source has changed
            self._held.clear()
            self._next = seq
        self._held[seq] = packet
        lost = 0
        while self._held:
            p = self._held.pop(self._next, None)
            if p is not None:
                self._sink(p, lost)
                lost = 0
            elif len(self._held) >= self._wait:
                lost += 1
            else:
                break
            self._next = (self._next + 1) & 0xFFFF
        return False, []  # nothing for aiortc to decode


@dataclass(frozen=True)
class AudioChunk:
    """A piece of sound, usually 20 ms.

    ``data`` is 16-bit mono PCM. ``timestamp`` is its position in the track in
    seconds; it jumps where the publisher sent nothing for longer than two
    seconds. ``lost`` marks silence in place of audio that did not arrive.
    """

    data: bytes
    sample_rate: int
    timestamp: float
    lost: bool = False

    @property
    def duration(self) -> float:
        return len(self.data) / _BYTES / self.sample_rate


class AudioStream:
    """The sound of one track, for one reader: ``async for chunk in stream``.
    It ends when the track does."""

    def __init__(self, track: "RemoteAudioTrack", sample_rate: int) -> None:
        self._track = track
        self._rate = _check_rate(sample_rate)
        self._resampler: Any = None
        if sample_rate != RATE:
            self._resampler = av.AudioResampler(format="s16", layout="mono", rate=sample_rate)
        self._chunks: Deque[AudioChunk] = collections.deque()
        self._seconds = 0.0
        self._wake = asyncio.Event()
        self._dropped = 0.0
        self._ended = False

    @property
    def sample_rate(self) -> int:
        return self._rate

    @property
    def dropped(self) -> float:
        """Seconds that were thrown away because nobody read them for 10 seconds."""
        return self._dropped

    def close(self) -> None:
        """Stops decoding for this stream before the track ends."""
        self._track._streams.discard(self)
        self._end()

    def _put(self, data: bytes, timestamp: float, lost: bool) -> None:
        chunk = AudioChunk(data, self._rate, timestamp, lost)
        self._chunks.append(chunk)
        self._seconds += chunk.duration
        while self._seconds > _MAX_BUFFER and len(self._chunks) > 1:
            old = self._chunks.popleft().duration
            self._seconds -= old
            self._dropped += old
        self._wake.set()

    def _feed(self, frame: Any, pcm: bytes, timestamp: float) -> None:
        if self._resampler is None:
            self._put(pcm, timestamp, False)
            return
        data = b"".join(_pcm_bytes(f) for f in self._resampler.resample(frame))
        if data:
            self._put(data, timestamp, False)

    def _silence(self, samples: int, timestamp: float, lost: bool) -> None:
        self._put(bytes(samples * self._rate // RATE * _BYTES), timestamp, lost)

    def _end(self) -> None:
        self._ended = True
        self._wake.set()

    def __aiter__(self) -> "AudioStream":
        return self

    async def __anext__(self) -> AudioChunk:
        while not self._chunks:
            if self._ended:
                raise StopAsyncIteration
            self._wake.clear()
            await self._wake.wait()
        chunk = self._chunks.popleft()
        self._seconds -= chunk.duration
        return chunk


class RemoteAudioTrack:
    """The sound that another participant sends."""

    kind = "audio"

    def __init__(self, publication: Publication) -> None:
        self._pub = publication
        self._streams: "weakref.WeakSet[AudioStream]" = weakref.WeakSet()
        self._ended = False
        dec = self._decoder = av.CodecContext.create("libopus", "r")
        dec.format, dec.layout, dec.sample_rate = "s16", "mono", RATE
        self._ts: Optional[int] = None  # RTP time of the last packet, without the 32-bit wrap
        self._origin = 0
        self._expected: Optional[int] = None  # position of the next sample

    @property
    def publication(self) -> Publication:
        return self._pub

    @property
    def participant(self) -> Participant:
        return self._pub.participant

    @property
    def ended(self) -> bool:
        """Whether it was unpublished or unsubscribed, its publisher left, or
        the room ended."""
        return self._ended

    def stream(self, sample_rate: int = RATE) -> AudioStream:
        """The sound from now on as 16-bit mono PCM at ``sample_rate`` (8000 to
        48000). Nothing is decoded while there is no stream."""
        s = AudioStream(self, sample_rate)
        if self._ended:
            s._end()
        else:
            self._streams.add(s)
        return s

    def _on_packet(self, rtp_time: int, data: bytes, lost: int) -> None:
        """An Opus packet, in order. Opus is cheap enough to be decoded right here
        on the event loop; a thread for each track costs more in switching."""
        if self._ts is None:
            self._ts = self._origin = rtp_time
        else:
            self._ts += (rtp_time - self._ts + 2**31) % 2**32 - 2**31
        at = self._ts - self._origin
        streams = list(self._streams)
        if not streams:
            self._expected = None
            return
        if not data:
            return
        try:
            frames = self._decoder.decode(av.Packet(data))
        except av.FFmpegError:
            return  # the gap is filled in by the next packet
        if self._expected is not None and 0 < at - self._expected <= _MAX_GAP:
            for s in streams:
                s._silence(at - self._expected, self._expected / RATE, lost > 0)
        for f in frames:
            pcm = _pcm_bytes(f)
            f.pts = None
            for s in streams:
                s._feed(f, pcm, at / RATE)
            at += f.samples
        self._expected = at

    def _end(self) -> None:
        self._ended = True
        for s in list(self._streams):
            s._end()
        self._streams.clear()
