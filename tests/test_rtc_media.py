"""Sound and pictures of purpleume.rtc without a connection."""

from __future__ import annotations

import array
import asyncio
import math
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Sequence, Tuple

import pytest

pytest.importorskip("aiortc")
pytest.importorskip("websockets")

import av

from purpleume import rtc
from purpleume.rtc import _audio, _peer, _turn, _video
from purpleume.rtc._types import Participant, Publication


def run(test: Callable[[], Awaitable[None]]) -> Callable[[], None]:
    def wrapped() -> None:
        asyncio.run(asyncio.wait_for(test(), 20))

    wrapped.__name__ = getattr(test, "__name__")
    return wrapped


def tone(seconds: float, rate: int, frequency: float = 440) -> bytes:
    samples = (int(12000 * math.sin(2 * math.pi * frequency * i / rate)) for i in range(int(seconds * rate)))
    return array.array("h", samples).tobytes()


def level(pcm: bytes) -> float:
    s = array.array("h", pcm)
    return math.sqrt(sum(x * x for x in s) / max(1, len(s)))


def publication(kind: str) -> Publication:
    room: Any = None
    return Publication(room, Participant("pa_1", "a", False), "tr_1", kind, "microphone" if kind == "audio" else "camera")


class Reader:
    """Plays a source the way a PeerConnection does."""

    def __init__(self, source: rtc.AudioSource) -> None:
        self.packets: List[Tuple[int, bytes]] = []
        self.times: List[float] = []
        self._source = source
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        while True:
            p = await self._source._packet()
            self.packets.append((p.pts, bytes(p)))
            self.times.append(time.monotonic())

    def stop(self) -> None:
        self._task.cancel()


# --- AudioSource ----------------------------------------------------------------


@run
async def test_source_plays_in_real_time() -> None:
    source = rtc.AudioSource(sample_rate=24000)
    await source.push(tone(0.5, 24000))
    assert 0.45 < source.queued <= 0.5
    reader = Reader(source)
    start = time.monotonic()
    await source.drain()
    assert 0.4 < time.monotonic() - start < 0.7 and source.queued == 0
    await asyncio.sleep(0.1)  # silence follows
    reader.stop()
    assert [p[0] for p in reader.packets] == [960 * i for i in range(len(reader.packets))]
    assert len(reader.packets) >= 27


@run
async def test_push_waits_while_the_buffer_is_full() -> None:
    source = rtc.AudioSource(sample_rate=16000, buffer=1.0)
    await source.push(tone(3, 16000))  # more than the buffer, but nothing is queued
    waiting = asyncio.get_running_loop().create_task(source.push(tone(0.5, 16000)))
    await asyncio.sleep(0.01)
    assert not waiting.done()
    assert 2.9 < source.clear() <= 3
    await waiting
    assert 0.45 < source.queued <= 0.5
    for bad in (b"\0", b"\0\0\0"):
        with pytest.raises(rtc.RTCError) as e:
            await source.push(bad)
        assert e.value.code == "invalid_request"
    await source.push(b"")
    for rate in (0, 7999, 96000, 16000.0):
        with pytest.raises(rtc.RTCError):
            rtc.AudioSource(sample_rate=rate)  # type: ignore[arg-type]


@run
async def test_small_pushes_lose_nothing() -> None:
    source = rtc.AudioSource(sample_rate=22050)
    pcm = tone(1.0, 22050)
    for i in range(0, len(pcm), 246):
        await source.push(memoryview(pcm)[i : i + 246])
    assert 0.99 < source.queued <= 1.0


@run
async def test_muted_source_sends_nothing() -> None:
    source = rtc.AudioSource()
    await source.push(tone(0.3, 48000))
    source._muted = True
    reader = Reader(source)
    await source.drain()  # it is played, and nobody hears it
    assert reader.packets == []
    source._muted = False
    await asyncio.sleep(0.1)
    reader.stop()
    assert reader.packets and reader.packets[0][0] >= 0.3 * 48000  # the time went on


@run
async def test_a_source_that_stood_still_sends_no_burst() -> None:
    source = rtc.AudioSource()
    reader = Reader(source)
    await asyncio.sleep(0.05)
    reader.stop()
    await asyncio.sleep(0.5)
    again = Reader(source)
    await asyncio.sleep(0.1)
    again.stop()
    assert len(again.packets) < 12
    assert again.packets[0][0] - reader.packets[-1][0] > 0.35 * 48000


# --- receiving sound --------------------------------------------------------------


def opus(seconds: float, channels: int = 1) -> List[bytes]:
    enc: Any = av.CodecContext.create("libopus", "w")
    enc.format, enc.layout, enc.sample_rate = "s16", "mono" if channels == 1 else "stereo", 48000
    pcm, out = tone(seconds, 48000), []
    if channels == 2:
        mono = array.array("h", pcm)
        pcm = array.array("h", [x for s in mono for x in (s, s)]).tobytes()
    for i in range(0, len(pcm), 1920 * channels):
        f: Any = av.AudioFrame(format="s16", layout=enc.layout.name, samples=960)
        f.planes[0].update(pcm[i : i + 1920 * channels])
        f.sample_rate = 48000
        out += [bytes(p) for p in enc.encode(f)]
    return out


def read(stream: rtc.AudioStream) -> List[rtc.AudioChunk]:
    out = list(stream._chunks)
    stream._chunks.clear()
    return out


@pytest.mark.parametrize("rate", [8000, 16000, 24000, 48000])
@pytest.mark.parametrize("channels", [1, 2])
def test_track_decodes(rate: int, channels: int) -> None:
    @run
    async def test() -> None:
        track = rtc.RemoteAudioTrack(publication("audio"))
        stream = track.stream(sample_rate=rate)
        start = 2**32 - 4800  # the RTP time wraps around on the way
        for i, p in enumerate(opus(1.0, channels)):
            track._on_packet((start + 960 * i) % 2**32, p, 0)
        chunks = read(stream)
        assert all(c.sample_rate == rate and not c.lost for c in chunks)
        assert 0.95 < sum(c.duration for c in chunks) < 1.0001
        assert chunks[0].timestamp == 0 and abs(chunks[-1].timestamp - 0.98) < 0.001
        assert 7000 < level(b"".join(c.data for c in chunks)) < 9500  # 12000 / sqrt(2)
        track._end()
        assert [c async for c in stream] == [] and track.ended
        assert [c async for c in track.stream()] == []

    test()


@run
async def test_gaps_are_filled_in() -> None:
    track = rtc.RemoteAudioTrack(publication("audio"))
    stream, packets = track.stream(16000), opus(0.2)
    track._on_packet(0, packets[0], 0)
    track._on_packet(960 * 3, packets[1], 2)  # two were lost
    track._on_packet(960 * 10, packets[2], 0)  # nothing was sent for a while
    track._on_packet(960 * 200, packets[3], 0)  # for longer than is filled in
    track._on_packet(960 * 201, b"", 0)
    track._on_packet(960 * 202, b"\xff\xff\xff", 0)
    chunks = read(stream)
    silent = [(round(c.timestamp, 3), round(c.duration, 3), c.lost) for c in chunks if not any(c.data)]
    assert (0.02, 0.04, True) in silent and (0.08, 0.12, False) in silent
    assert max(c.timestamp for c in chunks) >= 4.0 and sum(c.duration for c in chunks) < 0.4


@run
async def test_slow_reader_loses_the_oldest() -> None:
    track = rtc.RemoteAudioTrack(publication("audio"))
    stream, packets = track.stream(8000), opus(0.4)
    for i in range(600):
        track._on_packet(960 * i, packets[i % len(packets)], 0)
    assert 1.9 < stream.dropped < 2.1
    first = await stream.__anext__()
    assert 1.9 < first.timestamp < 2.1
    stream.close()
    track._on_packet(960 * 600, packets[0], 0)
    assert len([c async for c in stream]) < 501


class Rtp:
    def __init__(self, sequence_number: int) -> None:
        self.sequence_number = sequence_number


def test_jitter_buffer() -> None:
    def order(*numbers: int) -> List[Tuple[int, int]]:
        out: List[Tuple[int, int]] = []
        b = _audio.AudioJitterBuffer(lambda p, lost: out.append((p.sequence_number, lost)))
        for n in numbers:
            b.add(Rtp(n))
        return out

    assert order(1, 2, 3) == [(1, 0), (2, 0), (3, 0)]
    assert order(1, 3, 2, 4) == [(1, 0), (2, 0), (3, 0), (4, 0)]
    assert order(1, 3, 4, 5, 2) == [(1, 0), (3, 1), (4, 0), (5, 0)]  # 2 comes too late
    assert order(1, 5, 6, 7) == [(1, 0), (5, 3), (6, 0), (7, 0)]
    assert order(65534, 0, 65535, 1) == [(65534, 0), (65535, 0), (0, 0), (1, 0)]
    assert order(1, 1, 2) == [(1, 0), (2, 0)]
    assert order(1, 30000, 30001) == [(1, 0), (30000, 0), (30001, 0)]  # another source


# --- pictures ---------------------------------------------------------------------


def encode(codec: str, frames: int, width: int = 64, height: int = 48) -> List[bytes]:
    enc: Any = av.CodecContext.create("libvpx" if codec == "vp8" else "libx264", "w")
    enc.width, enc.height, enc.pix_fmt, enc.framerate = width, height, "yuv420p", 30
    enc.options = {"deadline": "realtime"} if codec == "vp8" else {"preset": "ultrafast", "tune": "zerolatency"}
    out: List[bytes] = []
    for i in range(frames + 1):
        f: Any = None
        if i < frames:
            f = av.VideoFrame(width, height, "yuv420p")
            for plane, value in zip(f.planes, (180, 100, 150)):
                plane.update(bytes([value]) * plane.buffer_size)
            f.pts = i
        out += [bytes(p) for p in enc.encode(f)]
    return out


@pytest.mark.parametrize("codec", ["vp8", "h264"])
def test_video(codec: str) -> None:
    @run
    async def test() -> None:
        data = encode(codec, 10, 66, 50)
        assert [_video.is_keyframe(codec, d) for d in data] == [True] + [False] * 9
        track = rtc.RemoteVideoTrack(publication("video"))
        assert not track._wants_media()
        stream = track.stream()
        assert track._wants_media()
        assert track._on_frame(codec, data[1], 0, False) is True  # it begins with a keyframe
        for i, d in enumerate(data):
            assert track._on_frame(codec, d, 3000 * i, False) is False
        frames = [await stream.__anext__() for _ in data]
        assert [round(f.timestamp * 30) for f in frames] == list(range(10))
        f = frames[-1]
        assert (f.width, f.height) == (66, 50)
        yuv, rgb = f.to_i420(), f.to_rgb()
        assert len(yuv) == 66 * 50 * 3 // 2 and len(rgb) == 66 * 50 * 3
        assert abs(yuv[0] - 180) < 5 and abs(yuv[66 * 50] - 100) < 5 and abs(yuv[-1] - 150) < 5
        # After a loss nothing is shown until the next keyframe.
        assert track._on_frame(codec, data[1], 3000 * 11, True) is True
        assert track._on_frame(codec, data[2], 3000 * 12, False) is True
        assert track._on_frame(codec, data[0], 3000 * 13, False) is False
        assert round((await stream.__anext__()).timestamp * 30) == 13
        # Padding (an empty frame) is skipped and does not stop the decoder (#241).
        assert track._on_frame(codec, b"", 3000 * 13, False) is False
        assert track._on_frame(codec, data[1], 3000 * 14, False) is False
        assert round((await stream.__anext__()).timestamp * 30) == 14
        assert track._on_frame(codec, b"", 3000 * 14, True) is True  # but a loss still counts
        assert track._on_frame(codec, data[2], 3000 * 15, False) is True
        # A decoder that failed is replaced at the next keyframe.
        track._decoder.decode(av.Packet(b""))  # what an empty packet did: draining for ever
        assert track._on_frame(codec, data[0], 3000 * 16, False) is False
        await asyncio.sleep(0.1)
        assert track._on_frame(codec, data[0], 3000 * 17, False) is False
        assert round((await stream.__anext__()).timestamp * 30) == 17
        # Data that cannot be decoded asks for one too.
        track._on_frame(codec, b"\0\0\0\1\x65garbage" if codec == "h264" else b"\0garbage", 3000 * 14, False)
        await asyncio.sleep(0.1)
        track._end()
        assert [f async for f in stream] == []

    test()


# --- negotiation ------------------------------------------------------------------


def test_slim() -> None:
    section = "\r\n".join(
        ["\r\nm=audio 9 UDP/TLS/RTP/SAVPF 96", "a=mid:%d", "a=candidate:1", "a=candidate:2", "a=end-of-candidates"]
        + ["a=ice-ufrag:x", "a=fingerprint:sha-256 A", "a=fingerprint:sha-384 B", "a=fingerprint:sha-512 C"]
    )
    out = _peer.slim("v=0\r\na=group:BUNDLE 0 1" + section % 0 + section % 1 + "\r\n")
    assert out.count("a=candidate:") == 2 and out.count("sha-256") == 2 and "sha-384" not in out and "sha-512" not in out
    assert [m[1] for m in re.finditer(r"a=mid:(\d)", out)] == ["0", "1"]
    assert out.index("a=candidate:2") < out.index("a=mid:1") and out.endswith("\r\n")


def test_turn_addresses() -> None:
    def parse(url: str) -> Any:
        a = _turn._parse(url)
        return None if a is None else (a.host, a.port, a.transport)

    assert parse("turn:t.example:80?transport=tcp") == ("t.example", 80, "tcp")
    assert parse("turn:t.example") == ("t.example", 3478, "udp")
    assert parse("turns:[::1]:443?transport=tcp") == ("::1", 443, "tls")
    assert parse("stun:t.example") == ("t.example", 3478, "udp")
    assert parse("http://t.example") is None and parse("turn:t.example?x=1") is None
    assert "secret" not in repr(_turn.Server("turn:x", "secret-user", "secret"))


def test_refusals() -> None:
    e = _peer.refused({"code": "limit_exceeded"}, "the subscription", "subscribe_tracks")
    assert (e.code, e.limit) == ("limit_exceeded", "subscribe_tracks")
    assert _peer.refused(None, "x", "y").code == "internal"
    assert _peer.refused({"code": "negotiation_failed"}, "x", "y").code == "connection_failed"


# --- what agents send -------------------------------------------------------------


class FakeRoom:
    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    async def send_message(self, payload: str, *, topic: str, to: Sequence[str]) -> rtc.SentMessage:
        self.sent.append({"payload": payload, "topic": topic, "to": to})
        return rtc.SentMessage(1)


@run
async def test_agent_messages() -> None:
    fake = FakeRoom()
    room: Any = fake
    await rtc.send_transcript(room, "はい", segment="1", final=True)
    await rtc.send_transcript(room, "x", segment="2", final=False, speaker="u", language="ja", to=["u"])
    await rtc.send_agent_state(room, "speaking")
    assert fake.sent == [
        {"payload": '{"segment":"1","text":"はい","final":true}', "topic": "transcript", "to": None},
        {
            "payload": '{"segment":"2","text":"x","final":false,"speaker":"u","language":"ja"}',
            "topic": "transcript",
            "to": ["u"],
        },
        {"payload": '{"state":"speaking"}', "topic": "agent.state", "to": None},
    ]
    with pytest.raises(rtc.RTCError):
        await rtc.send_transcript(room, "x", segment="", final=True)
    with pytest.raises(rtc.RTCError):
        await rtc.send_agent_state(room, "asleep")  # type: ignore[arg-type]


def test_concealed() -> None:
    from purpleume.rtc._types import Moderation, ModerationStatus

    class R:
        _mod_status = ModerationStatus(True, "open")

    p = publication("video")
    p._room = R()  # type: ignore[assignment]
    for mod, hidden in (
        (Moderation("off"), False),
        (Moderation("clear"), False),
        (Moderation("flagged", "notify"), False),
        (Moderation("flagged", "blur"), True),
        (Moderation("flagged", "block"), True),
        (Moderation("flagged", "disconnect"), True),
        (Moderation("unavailable"), False),
        (Moderation("unavailable", fail_mode="closed"), True),
    ):
        p._mod = mod
        assert p.concealed is hidden, mod
    R._mod_status = ModerationStatus(False, "closed")
    p._mod = Moderation("unavailable")
    assert p.concealed
