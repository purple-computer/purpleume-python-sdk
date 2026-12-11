"""Pictures from a room. Receiving only."""

from __future__ import annotations

import asyncio
import collections
import logging
import weakref
from typing import Any, Deque, Optional

import av

from ._types import Participant, Publication

log = logging.getLogger("purpleume.rtc")

CLOCK = 90000
_MAX_FRAMES = 15  # decoded frames a stream holds for a slow reader
_MAX_ENCODED = 60  # encoded frames that may wait for the decoder


class VideoFrame:
    """One decoded picture. ``timestamp`` is its position in the track in seconds."""

    def __init__(self, frame: Any, timestamp: float) -> None:
        self._frame = frame
        self.timestamp = timestamp

    @property
    def width(self) -> int:
        return int(self._frame.width)

    @property
    def height(self) -> int:
        return int(self._frame.height)

    def to_rgb(self) -> bytes:
        """The picture as 8-bit RGB: ``width * height * 3`` bytes, row by row."""
        return self._pack("rgb24", ((self.width * 3, self.height),))

    def to_i420(self) -> bytes:
        """The picture as planar YUV 4:2:0: all of Y, then U, then V."""
        w, h = (self.width + 1) // 2, (self.height + 1) // 2
        return self._pack("yuv420p", ((self.width, self.height), (w, h), (w, h)))

    def _pack(self, fmt: str, shapes: Any) -> bytes:
        frame = self._frame if self._frame.format.name == fmt else self._frame.reformat(format=fmt)
        out = bytearray()
        for plane, (width, height) in zip(frame.planes, shapes):
            data, stride = memoryview(plane), plane.line_size
            if stride == width:
                out += data[: width * height]
            else:
                for y in range(height):
                    out += data[y * stride : y * stride + width]
        return bytes(out)


class VideoStream:
    """The pictures of one track, for one reader: ``async for frame in stream``.
    It ends when the track does."""

    def __init__(self, track: "RemoteVideoTrack") -> None:
        self._track = track
        self._frames: Deque[VideoFrame] = collections.deque()
        self._wake = asyncio.Event()
        self._dropped = 0
        self._ended = False

    @property
    def dropped(self) -> int:
        """Pictures that were thrown away because the reader was too slow."""
        return self._dropped

    def close(self) -> None:
        """Stops decoding for this stream before the track ends."""
        self._track._streams.discard(self)
        self._end()

    def _put(self, frame: VideoFrame) -> None:
        if len(self._frames) >= _MAX_FRAMES:
            self._frames.popleft()
            self._dropped += 1
        self._frames.append(frame)
        self._wake.set()

    def _end(self) -> None:
        self._ended = True
        self._wake.set()

    def __aiter__(self) -> "VideoStream":
        return self

    async def __anext__(self) -> VideoFrame:
        while not self._frames:
            if self._ended:
                raise StopAsyncIteration
            self._wake.clear()
            await self._wake.wait()
        return self._frames.popleft()


class RemoteVideoTrack:
    """The pictures that another participant sends.

    They may be under moderation: see ``Publication.concealed``.
    """

    kind = "video"

    def __init__(self, publication: Publication) -> None:
        self._pub = publication
        self._streams: "weakref.WeakSet[VideoStream]" = weakref.WeakSet()
        self._ended = False
        self._encoded: Deque[Any] = collections.deque()  # (codec, data, RTP time)
        self._task: "Optional[asyncio.Task[None]]" = None
        self._need_key = True
        self._codec = ""
        self._decoder: Any = None
        self._ts: Optional[int] = None
        self._origin = 0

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

    def stream(self) -> VideoStream:
        """The pictures from the next keyframe on. Nothing is decoded while
        there is no stream."""
        s = VideoStream(self)
        if self._ended:
            s._end()
        else:
            if not self._streams:
                self._need_key = True
            self._streams.add(s)
        return s

    def _wants_media(self) -> bool:
        return bool(self._streams)

    def _on_frame(self, codec: str, data: bytes, rtp_time: int, broken: bool) -> bool:
        """An encoded frame; returns whether a keyframe has to be asked for."""
        if not data:
            # Only padding: the sender probes the bandwidth with RTP packets that
            # carry no media, on its highest layer (#241). An empty packet would
            # put the decoder into draining, and it would refuse every packet
            # after it.
            if broken:
                self._need_key = True
            return broken
        if self._need_key or broken:
            if not is_keyframe(codec, data):
                self._need_key = True
                return True
            self._need_key = False
        if len(self._encoded) >= _MAX_ENCODED:  # this machine cannot keep up
            self._encoded.clear()
            self._need_key = True
            return True
        self._encoded.append((codec, data, rtp_time))
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._decode())
        return False

    async def _decode(self) -> None:
        """Decodes what is there on a thread of the loop's pool, frame by frame."""
        loop = asyncio.get_running_loop()
        try:
            while self._encoded and self._streams and not self._ended:
                codec, data, rtp_time = self._encoded.popleft()
                if codec != self._codec:
                    self._codec = codec
                    self._decoder = av.CodecContext.create(codec, "r")
                    self._decoder.thread_type = "SLICE"  # frame threads would add a delay
                if self._ts is None:
                    self._ts = self._origin = rtp_time
                else:
                    self._ts += (rtp_time - self._ts + 2**31) % 2**32 - 2**31
                try:
                    frames = await loop.run_in_executor(None, self._decoder.decode, av.Packet(data))
                except av.FFmpegError:
                    # A decoder that failed may stay unusable: a new one starts
                    # at the next keyframe, and the frames before it go.
                    self._codec = ""
                    while self._encoded and not is_keyframe(*self._encoded[0][:2]):
                        self._encoded.popleft()
                    if not self._encoded:
                        self._need_key = True
                    continue
                for f in frames:
                    frame = VideoFrame(f, (self._ts - self._origin) / CLOCK)
                    for s in list(self._streams):
                        s._put(frame)
        finally:
            self._task = None

    def _end(self) -> None:
        self._ended = True
        self._encoded.clear()
        for s in list(self._streams):
            s._end()
        self._streams.clear()


def is_keyframe(codec: str, data: bytes) -> bool:
    if codec == "vp8":
        return bool(data) and not data[0] & 1
    at = data.find(b"\0\0\1")
    while 0 <= at < len(data) - 3:  # H.264: an IDR slice, or the parameters for one
        if data[at + 3] & 0x1F in (5, 7):
            return True
        at = data.find(b"\0\0\1", at + 3)
    return False
